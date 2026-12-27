"""认出服务器上正在跑的任务，并按任务给 GPU 用量上色。

一个任务是一棵进程树：从 shell、claude、codex 里启动的顶层进程和它的全部子进程。
名字让模型按启动命令起，结果按命令缓存，同一个实验重启后名字和颜色都不变。
GPU 显存按进程归属到任务；整卡利用率取 dmon 的 1 秒平均值，利用率条在各任务间按 pmon 的每进程 SM 占用分摊，没有时按显存占比分摊。
别人的进程统一算作“其他”，用一个不属于任何任务的颜色。
"""

import json
import re
import threading
from pathlib import Path

from . import llm
from .config import DATA, Config

STATE = DATA / "tasks.json"
OTHER = "#4a5261"
PALETTE = ["#7fa6d6", "#d0a86a", "#86b89a", "#b597c9", "#c98f9f", "#8fb8c0", "#c7a6d0", "#9db27a"]
SHELLS = {"bash", "sh", "zsh", "dash", "fish", "tmux", "tmux: server", "screen"}
AGENTS = {"claude", "codex", "node", "code", "code-c4453f8ea4", "sshd", "systemd", "pidof", "sleep",
          "docker-init", "mihomo", "pipewire", "dbus-daemon", "Xorg", "MainThread"}
SHORT = 90  # 活不到这么久的进程不算任务
NOISE = ("openclaw", "code", "node", "tailscale", "ssh", "docker", "containerd", "mihomo", "pipewire")
RUNNER = re.compile(r"(^|/)(python[\d.]*|accelerate|torchrun|tune|bash|sh)(\s|$)")

NAMING = """你在给服务器上跑着的程序起中文名字，用于界面上区分这些任务。
看到的是若干进程的启动命令和工作目录，同一个实验可能有多个进程（主进程、dataloader、编译 worker）。
为每一组起一个简短的名字，写法是“研究对象的简称 + 在做什么”，不超过 16 个字，例如：
- research/train.py --data diverse → diverse 集训练
- tune run lora_dpo_single_device → LoRA DPO 训练
- research/train.py --mode cache → plain 集补缓存
不要用“任务1”这类空名字，不要编造命令里没有的信息。
输入是 JSON：{"k1": {"cwd": "...", "cmd": "...", "hint": "..."}, ...}
hint 是这个进程所在 tmux 面板末尾的屏幕内容，可能为空。命令本身看不出在干什么时（例如 python -、python3 -），根据 hint 里的脚本内容、输出、报错判断它在做什么，名字要具体到研究对象。
只输出 JSON：{"k1": "名字", ...}"""

_lock = threading.Lock()


def _clean(s: str) -> str:
    """去掉孤立代理字符（模型输出偶尔会带），它们写进 JSON 会让别处读不出。"""
    return "".join(c for c in s if not 0xD800 <= ord(c) <= 0xDFFF).strip()


def _load() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save(d: dict):
    DATA.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(d, ensure_ascii=False, indent=0), encoding="utf-8")


def _color(d: dict, key: str) -> str:
    """按发现顺序分配颜色，同一任务永远同一个颜色。"""
    used = {v.get("color") for k, v in d.items() if k != key}
    if key in d and d[key].get("color"):
        return d[key]["color"]
    for c in PALETTE:
        if c not in used:
            return c
    return PALETTE[len(d) % len(PALETTE)]


def _fallback(cmd: str, cwd: str) -> str:
    """模型还没起名时的临时名字：脚本名加第一个像参数的词。"""
    parts = cmd.split()
    script = next((p for p in parts if not p.startswith("-") and ("/" in p or "." in p)), parts[0] if parts else "")
    script = script.rsplit("/", 1)[-1][:24]
    arg = next((p for p in parts[1:] if not p.startswith("-") and len(p) <= 24), "")
    base = " ".join(x for x in (script, arg) if x)
    return base or cwd.rsplit("/", 1)[-1]


_pending: set[str] = set()


def _name_async(cfg: Config, keys: dict[str, dict]):
    """后台让模型起名。锁只保护读写状态，模型调用放在锁外。"""
    def work():
        with _lock:
            todo = {k: v for k, v in keys.items() if k not in _pending}
            _pending.update(todo)
        if not todo:
            return
        try:
            out = llm.complete(cfg.model(cfg.sync_model), NAMING,
                               json.dumps(todo, ensure_ascii=False), max_tokens=1500)
            names = json.loads(re.sub(r"^```\w*\n|\n```$", "", out.strip()))
        except Exception:
            names = {}
        with _lock:
            d = _load()
            for k, v in names.items():
                if isinstance(v, str) and v.strip() and k in todo:
                    d.setdefault(k, {})["name"] = _clean(v)[:24]
            _save(d)
            _pending.difference_update(todo)

    threading.Thread(target=work, daemon=True).start()


def group(cfg: Config, server: str, raw: dict) -> dict:
    """把一次采集的原始数据变成任务列表和每张 GPU 的分段。"""
    procs = {p["pid"]: p for p in raw.get("procs", [])}
    gpus = raw.get("gpus", [])
    apps = raw.get("apps", [])
    sm = raw.get("sm", {})

    # 进程 -> 顶层任务进程
    def root_of(pid: int) -> int:
        cur = pid
        for _ in range(40):
            p = procs.get(cur)
            if not p:
                return cur
            parent = procs.get(p["ppid"])
            # 父进程是 shell 或 agent（或者不是用户自己的进程）时，当前进程就是任务的顶层。
            # 多卡训练的各个 worker 共享同一个启动器父进程，会一起归到它下面
            if not parent or parent["comm"] in SHELLS | AGENTS:
                return cur
            cur = parent["pid"]
        return cur

    on_gpu = {a["pid"] for a in apps}
    roots = {}
    for p in raw.get("procs", []):
        r = root_of(p["pid"])
        roots.setdefault(r, []).append(p)
    # 留下：占着 GPU 的；或者是脚本解释器、跑得够久、确实在吃 CPU 的
    keep = {}
    for rid, members in roots.items():
        head = next((m for m in members if m["pid"] == rid), members[0])
        gpu = any(m["pid"] in on_gpu for m in members)
        if gpu:
            keep[rid] = members
            continue
        if head["comm"] in SHELLS | AGENTS or head["comm"].startswith(NOISE):
            continue
        busy = sum(m["pcpu"] for m in members) >= 20
        if busy and head["etimes"] >= SHORT and RUNNER.search(head["args"] or ""):
            keep[rid] = members
    roots = keep

    panes = raw.get("panes", {}) or {}
    tails = raw.get("tails", {}) or {}

    def pane_of(pid: int) -> int:
        """进程往上找，看它是不是在某个 tmux 面板里。"""
        cur = pid
        for _ in range(40):
            if cur in panes:
                return cur
            p = procs.get(cur)
            if not p or p["ppid"] <= 1:
                return 0
            cur = p["ppid"]
        return 0

    with _lock:
        d = _load()
    tasks, new = {}, {}
    for rid, members in roots.items():
        head = next((m for m in members if m["pid"] == rid), members[0])
        cmd = head["args"] or head["comm"]
        key = f"{server}|{head['cwd']}|{' '.join(cmd.split()[:6])}"
        color = _color(d, key)
        name = _clean((d.get(key) or {}).get("name") or "") or _fallback(cmd, head["cwd"])
        if key not in d:
            # 命令看不出在做什么时（比如 python -），把所在面板末尾的输出给起名用
            hint = ""
            if (d.get(key) or {}).get("hint") is None:
                pane = pane_of(rid)
                hint = tails.get(pane, "")[:500] if pane else ""
            new[key] = {"cwd": head["cwd"], "cmd": cmd, "hint": hint}
            d[key] = {"color": color}  # 立刻占住这个颜色，下一个新任务才会取别的
        if key in tasks:  # 命令完全相同的另一棵进程树（比如同一脚本起了多份），合在一起
            t0 = tasks[key]
            t0["pids"] |= {m["pid"] for m in members}
            t0["cpu"] += sum(m["pcpu"] for m in members)
            t0["elapsed"] = max(t0["elapsed"], max(m["etimes"] for m in members))
            continue
        tasks[key] = {"key": key, "server": server, "name": name, "color": color,
                      "cwd": head["cwd"], "cmd": cmd[:300], "pids": {m["pid"] for m in members},
                      "cpu": sum(m["pcpu"] for m in members),
                      "elapsed": max(m["etimes"] for m in members),
                      "gpu": {}, "mem": 0}
    with _lock:
        cur = _load()
        for k, v in d.items():
            cur.setdefault(k, {}).setdefault("color", v.get("color"))
        _save(cur)
    if new:
        _name_async(cfg, new)

    pid2task = {}
    for k, v in tasks.items():
        for pid in v["pids"]:
            pid2task[pid] = k

    idx_of = {g["uuid"]: g["index"] for g in gpus}
    segs: dict[int, list] = {g["index"]: [] for g in gpus}
    for a in apps:
        gi = idx_of.get(a["gpu"])
        if gi is None:
            continue
        owner = pid2task.get(a["pid"]) or pid2task.get(root_of(a["pid"]))
        share_sm = sm.get(f"{gi}:{a['pid']}")
        if owner:
            t = tasks[owner]
            t["mem"] += a["mem"]
            t["gpu"][gi] = t["gpu"].get(gi, 0) + a["mem"]
            segs[gi].append({"task": owner, "mem": a["mem"], "sm": share_sm})
        else:
            segs[gi].append({"task": None, "mem": a["mem"], "sm": share_sm})

    # 每张卡的分段：显存按字节，利用率按百分比
    gpu_view = []
    task_util: dict[str, list[float]] = {}
    for g in gpus:
        own = segs.get(g["index"], [])
        # 显存按字节，利用率按百分比。进程显存之和偶尔比整卡读数大几 MB（两次查询之间显存刚释放），
        # 这时按进程之和归一，避免分段高度溢出条框
        used = max(g["mem"] or 0, sum(s["mem"] for s in own)) or 1
        total_sm = sum(s["sm"] or 0 for s in own)
        out = []
        # 利用率条的总高度要等于整卡的实际利用率，各段只负责在其中分配
        util_total = (g["util"] or 0) / 100
        per_task: dict[str, float] = {}
        for s in own:
            frac_mem = s["mem"] / used
            frac_sm = (s["sm"] or 0) / total_sm if total_sm else frac_mem
            u = frac_sm * util_total
            out.append({"task": s["task"], "color": tasks[s["task"]]["color"] if s["task"] else OTHER,
                        "mem_gb": round(s["mem"] / 1024, 1), "mem_frac": round(frac_mem, 3),
                        "util_frac": round(u, 3)})
            if s["task"]:
                per_task[s["task"]] = per_task.get(s["task"], 0) + u
        for k, v in per_task.items():
            task_util.setdefault(k, []).append(min(1.0, v) * 100)
        unattr = max(0, g["mem"] - sum(s["mem"] for s in own))
        if unattr > 100:
            out.append({"task": None, "color": OTHER, "mem_gb": round(unattr / 1024, 1),
                        "mem_frac": round(unattr / max(g["mem"], 1), 3), "util_frac": 0})
        gpu_view.append({**g, "segs": out})

    for k, t in tasks.items():
        vals = task_util.get(k, [])
        # 跨多卡的任务取各卡它的 SM 占比的平均，0 表示只占显存没在算
        t["util"] = round(sum(vals) / len(vals)) if vals else 0

    for t in tasks.values():
        t["name"] = _clean(t["name"])  # 起名线程可能刚写进来，出口再洗一遍
    ordered = sorted(tasks.values(), key=lambda t: (-t["mem"], -t["cpu"]))
    for t in ordered:
        t.pop("pids", None)
        t["gpu"] = sorted(t["gpu"])
    owners = {a["pid"]: (pid2task.get(a["pid"]) or pid2task.get(root_of(a["pid"]))) for a in apps}
    return {"gpus": gpu_view, "tasks": ordered,
            "pid_task": {pid: {"name": tasks[k]["name"], "color": tasks[k]["color"]} for pid, k in owners.items() if k}}
