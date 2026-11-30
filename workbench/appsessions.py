"""Codex 桌面端和 Antigravity 里的项目会话：列出来、读对话、发话。

Codex 桌面端把项目和会话记在 ~/.codex/state_5.sqlite：每个项目一行（名字和根目录），
每个会话（thread）一行，带工作目录、标题、最近更新时间和它自己的记录文件路径。
对话记录是 rollout-*.jsonl，和 sessions.py 解析的是同一种。

Antigravity 把会话分成两份：~/.gemini/antigravity/conversation_summaries.db 记每个会话的
标题、工作目录、状态和时间，conversations/<id>.db 里按 step 存对话（protobuf）。发话用
它自带的 agentapi，需要正在运行的语言服务的地址和 CSRF 令牌，从 daemon/hub_*.json 里取。
"""

import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from . import sessions as cc
from .config import Config

NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
UNC = "\\\\?\\"  # Windows 的扩展长度路径前缀


# ---------- Codex ----------

def _codex_db() -> Path:
    return Path.home() / ".codex" / "state_5.sqlite"


def codex_threads(cfg: Config) -> list[dict]:
    db = _codex_db()
    if not db.exists():
        return []
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        roots = {r["project_id"]: r["path"] for r in con.execute("select * from project_roots order by position")}
        names = {r["id"]: r["name"] for r in con.execute("select id, name from projects")}
        rows = con.execute(
            "select id, title, cwd, updated_at, archived, source, project_id, rollout_path, "
            "model, reasoning_effort, first_user_message from threads order by updated_at desc").fetchall()
    finally:
        con.close()
    out = []
    for r in rows:
        if (r["source"] or "").startswith("{"):  # subagent 线程，不是用户的主会话
            continue
        upd = r["updated_at"] or 0
        cwd = (roots.get(r["project_id"]) or r["cwd"] or "").lstrip(UNC)
        proj = names.get(r["project_id"], "") or _project_by_path(cfg, cwd)
        if not proj:
            continue  # 不属于任何一个项目的杂项会话
        out.append({"app": "codex", "id": r["id"], "title": (r["title"] or r["first_user_message"] or "")[:80],
                    "cwd": cwd, "project": proj, "last": upd * 1000,
                    "last_str": datetime.fromtimestamp(upd).strftime("%Y-%m-%d %H:%M") if upd else "",
                    "archived": bool(r["archived"]), "path": (r["rollout_path"] or "").lstrip(UNC),
                    "model": r["model"], "pinned": False})
    return out


def _project_by_path(cfg: Config, cwd: str) -> str:
    """按工作目录找项目：取最长匹配的项目目录名。

    项目表里本机项目的 path 可能指向别处（如 DimensionBench 在 research 下），所以除了
    path 还要试 research/<名字> 和 research/others/ideas/<名字>。
    """
    from . import core, workspace
    norm = cwd.replace("\\", "/").rstrip("/").lower()
    best, best_len = "", 0
    for p in core.list_projects():
        cands = [p["path"] or ""]
        base = workspace.root(cfg) / "research"
        cands += [str(base / p["name"]), str(base / "others" / "ideas" / p["name"])]
        for c in cands:
            b = c.replace("\\", "/").rstrip("/").lower()
            if b and (norm == b or norm.startswith(b + "/")) and len(b) > best_len:
                best, best_len = p["name"], len(b)
    return best


def codex_read(cfg: Config, s: dict, limit: int = 30, since: str = "") -> list[dict]:
    p = Path(s["path"])
    if not p.exists():
        return []
    _, _, turns = cc._codex_turns(p)
    return [t for t in turns if not since or t["ts"] >= since][-limit:]


def codex_send(cfg: Config, s: dict, text: str, timeout: int = 0) -> str:
    timeout = timeout or int(cfg.claude_code.get("timeout", 900))
    f = Path(s["path"])
    size = f.stat().st_size if f.exists() else -1
    args = ["codex", "exec", "resume", s["id"], "--json", "--skip-git-repo-check"]
    p = subprocess.run(args + [text], cwd=s["cwd"] or None, capture_output=True, timeout=timeout,
                       creationflags=NO_WINDOW, shell=True)
    out = p.stdout.decode("utf-8", "replace")
    reply, err = "", ""
    for line in out.splitlines():
        try:
            o = json.loads(line)
        except ValueError:
            continue
        item = o.get("item") or o.get("msg") or {}
        if o.get("type") in ("item.completed", "item_updated") and item.get("type") == "agent_message":
            reply = item.get("text", reply)
        elif o.get("type") == "error" or o.get("msg", {}).get("type") == "error":
            err = str(o.get("message") or o.get("error") or o)[:300]
    if not reply:
        if size >= 0 and f.exists():  # 没跑起来时把这一轮截掉
            with open(f, "r+b") as fh:
                fh.truncate(size)
        return f"会话出错，没有执行：{err or out[-400:] or p.stderr.decode('utf-8', 'replace')[-400:]}"
    return reply


# ---------- Antigravity ----------

def _agy_app_root() -> Path:
    return Path.home() / ".gemini" / "antigravity"


def _agy_summaries() -> Path:
    return _agy_app_root() / "conversation_summaries.db"


def antigravity_conversations(cfg: Config) -> list[dict]:
    db = _agy_summaries()
    if not db.exists():
        return []
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("select conversation_id, title, workspace_uris, status, last_modified_time, "
                           "step_count, parent_conversation_id, nesting_depth from conversation_summaries "
                           "order by last_modified_time desc").fetchall()
    finally:
        con.close()
    out = []
    for r in rows:
        if r["parent_conversation_id"] or (r["nesting_depth"] or 0) > 0:
            continue  # 子会话，不是用户开的那个
        try:
            uris = json.loads(r["workspace_uris"] or "[]")
        except ValueError:
            uris = []
        ws = (uris[0] if uris else "").replace("file:///", "").replace("%3A", ":")
        try:
            ts = datetime.fromisoformat(str(r["last_modified_time"])[:26]).timestamp()
        except ValueError:
            ts = 0
        out.append({"app": "antigravity", "id": r["conversation_id"], "title": r["title"] or "",
                    "cwd": ws, "project": Path(ws).name if ws else "", "last": ts * 1000,
                    "last_str": datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "",
                    "status": r["status"] or "", "steps": r["step_count"], "pinned": False})
    return out


def _varint(b: bytes, i: int) -> tuple[int, int]:
    r = s = 0
    while True:
        x = b[i]; i += 1
        r |= (x & 0x7f) << s; s += 7
        if not x & 0x80:
            return r, i


def _looks_text(b: bytes) -> bool:
    try:
        s = b.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return bool(s.strip()) and sum(c.isprintable() or c in "\n\t" for c in s) / len(s) > 0.9


def _fields(b: bytes, path: tuple = (), depth: int = 0) -> list[tuple[tuple, object]]:
    """把 protobuf 解成 (字段路径, 值) 列表，值要么是 int（长度或 varint）要么是 bytes。"""
    out, i = [], 0
    try:
        while i < len(b):
            key, i = _varint(b, i)
            f, wt = key >> 3, key & 7
            if wt == 0:
                v, i = _varint(b, i)
                out.append((path + (f,), v))
            elif wt in (1, 5):
                i += 8 if wt == 1 else 4
            elif wt == 2:
                n, i = _varint(b, i)
                chunk = b[i:i + n]; i += n
                sub = _fields(chunk, path + (f,), depth + 1) if depth < 10 else []
                if sub:
                    out.extend(sub)
                else:
                    out.append((path + (f,), chunk))
            else:
                break
    except (IndexError, ValueError):
        pass
    return out


def antigravity_read(cfg: Config, s: dict, limit: int = 30, since: str = "") -> list[dict]:
    db = _agy_app_root() / "conversations" / f"{s['id']}.db"
    if not db.exists():
        return []
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    turns = []
    try:
        for idx, typ, payload, meta in con.execute(
                "select idx, step_type, step_payload, metadata from steps order by idx"):
            if typ not in (14, 15) or not payload:
                continue
            fs = _fields(payload)
            micros = next((v for _, v in _fields(meta or b"") if isinstance(v, int) and v > 1e15), 0)
            ts = datetime.fromtimestamp(micros / 1e6).strftime("%Y-%m-%d %H:%M") if micros > 1e15 else ""
            if typ == 14:
                txt = next((v for p, v in fs if p[-2:] == (19, 2)), b"")
                role = "user"
            else:
                txt = next((v for p, v in fs if p == (20, 1) or p == (20, 8)), b"")
                role = "assistant"
            if isinstance(txt, bytes) and txt:
                t = txt.decode("utf-8", "replace").strip()
                if t and (not since or ts >= since):
                    turns.append({"ts": ts, "role": role, "text": t})
    finally:
        con.close()
    return turns[-limit:]


def _agy_server(cfg: Config) -> tuple[str, str]:
    """正在运行的语言服务的地址和 CSRF 令牌。"""
    best = None
    for f in sorted((_agy_app_root() / "daemon").glob("hub_*.json"), key=lambda p: -p.stat().st_mtime):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if os.name == "nt":
            try:
                out = subprocess.run(["tasklist", "/FI", f"PID eq {d['pid']}"], capture_output=True,
                                     timeout=15, creationflags=NO_WINDOW).stdout.decode("gbk", "replace")
            except (OSError, subprocess.TimeoutExpired):
                continue
            if str(d["pid"]) not in out:
                continue
        best = (f"127.0.0.1:{d['httpPort']}", d.get("csrfToken", ""))
        break
    if not best:
        raise ValueError("没有正在运行的 Antigravity 语言服务（先把 Antigravity 打开）")
    return best


def _agy_cli(cfg: Config) -> str:
    custom = cfg.claude_code.get("antigravity_cli")
    if custom:
        return custom
    return str(Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "antigravity" / "resources" / "bin" / "language_server.exe")


def antigravity_send(cfg: Config, s: dict, text: str, timeout: int = 0) -> str:
    addr, token = _agy_server(cfg)
    env = {**os.environ, "ANTIGRAVITY_LS_ADDRESS": addr, "ANTIGRAVITY_CSRF_TOKEN": token}
    p = subprocess.run([_agy_cli(cfg), "agentapi", "send-message", s["id"], text], env=env,
                       capture_output=True, timeout=timeout or 300, creationflags=NO_WINDOW)
    out = (p.stdout or p.stderr).decode("utf-8", "replace")
    try:
        d = json.loads(out)
    except ValueError:
        return f"会话没有返回可读的结果：{out[-400:]}"
    if d.get("error"):
        return f"会话出错：{d['error']}"
    return json.dumps(d.get("response", d), ensure_ascii=False)[:2000]


# ---------- 三个客户端统一 ----------

def sessions(cfg: Config) -> list[dict]:
    """三个客户端里属于用户项目的会话，按最后活动时间排序。"""
    from . import ccsessions, core
    projects = core.list_projects()
    out = []
    for s in ccsessions.all_sessions(cfg):
        out.append({**s, "app": "claude", "project": ccsessions.project_of(cfg, s, projects)})
    out += [s for s in codex_threads(cfg) if not s["archived"]]
    out += antigravity_conversations(cfg)
    out.sort(key=lambda s: -s["last"])
    return out


def find(cfg: Config, key: str) -> dict:
    """按 id、标题、项目名找会话；"app:项目名" 可以指定客户端。"""
    key = key.strip()
    items = sessions(cfg)
    app, _, rest = key.partition(":")
    if rest and app in ("claude", "codex", "antigravity"):
        items = [s for s in items if s["app"] == app]
        key = rest
    for s in items:
        if key in (s["id"], s["id"].removeprefix("local_"), s.get("cli", "")):
            return s
    hits = [s for s in items if key.lower() in (s["title"] or "").lower() or key.lower() == (s["project"] or "").lower()]
    if not hits:
        raise ValueError(f"找不到会话：{key}")
    hits.sort(key=lambda s: -s["last"])
    return hits[0]


def read(cfg: Config, key: str, limit: int = 30, since: str = "") -> str:
    from . import ccsessions
    s = find(cfg, key)
    if s["app"] == "claude":
        return ccsessions.read(cfg, s["id"], limit, since)
    turns = (codex_read if s["app"] == "codex" else antigravity_read)(cfg, s, limit, since)
    head = (f"{s['app']} · {s['title']}（{s['project'] or s['cwd']}，最近活动 {s['last_str']}）")
    body = "\n\n".join(f"[{t['ts']} {'用户' if t['role'] == 'user' else '会话'}] {t['text'][:3000]}" for t in turns)
    return head + "\n\n" + (body or "（没有读到对话）")


def send(cfg: Config, key: str, text: str, timeout: int = 0) -> str:
    from . import ccsessions
    s = find(cfg, key)
    if s["app"] == "claude":
        return ccsessions.send(cfg, s["id"], text, timeout)
    if s["app"] == "codex":
        return codex_send(cfg, s, text, timeout)
    return antigravity_send(cfg, s, text, timeout)


def turns_of(cfg: Config, s: dict, since: str = "", limit: int = 5000) -> list[dict]:
    """一个会话的全部对话（用户和助手的文字），按时间顺序。"""
    from . import ccsessions
    if s["app"] == "claude":
        rows = ccsessions.turns(cfg, s)
    elif s["app"] == "codex":
        rows = codex_read(cfg, s, limit)
    else:
        rows = antigravity_read(cfg, s, limit)
    rows = [r for r in rows if not since or (r["ts"] and r["ts"] >= since)]
    rows.sort(key=lambda r: r["ts"])
    return rows


def by_project(cfg: Config, project: str) -> list[dict]:
    """某个项目在各个客户端里的主会话，每个客户端取最近的一个。"""
    best: dict[str, dict] = {}
    for s in sessions(cfg):
        if s.get("project") != project:
            continue
        if s["app"] == "claude" and not s.get("pinned"):
            continue  # Claude 只认 pin 的
        if s["app"] not in best or s["last"] > best[s["app"]]["last"]:
            best[s["app"]] = s
    return list(best.values())


def overview(cfg: Config) -> str:
    """按项目列出各客户端的主会话。"""
    out = []
    for s in sessions(cfg):
        if s["app"] == "claude" and not s.get("pinned"):
            continue
        out.append(f"- {s['project'] or '未对应项目'} ← {s['app']}「{s['title']}」，{s['last_str']}")
    return "\n".join(out) or "没有找到项目会话"
