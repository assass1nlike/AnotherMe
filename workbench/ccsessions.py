"""桌面端 Claude Code 的会话：找到用户 pin 的项目主会话，读它们的进展，并能给它们发话。

桌面端在本机为每个会话存一份元数据（标题、是否 pin、工作目录、对应的 CLI 会话 id、
最近一轮的状态摘要；SSH 会话还有主机和服务器上的记录路径）。对话记录本身是 CLI 写的
jsonl：本机会话在 ~/.claude/projects 下，SSH 会话在服务器的 ~/.claude/projects 下。

发话用 `claude -p --resume <CLI 会话 id>`：在原会话上接着跑一轮，回复追加进同一份记录。
桌面端正开着这个会话时，它手里的进程不知道这一轮，所以会话最近几分钟有活动时不发。
"""

import json
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from . import remote
from .config import Config

NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
TAGGED = re.compile(r"^<[a-z_-]+[\s>]")
BUSY_SECONDS = 180  # 这么久内有活动的会话不发，免得和桌面端正在跑的进程冲突
# 桌面端给子进程设的环境变量，带着它们 CLI 会以为自己由桌面端托管、去等桌面端发凭据
HOSTED_ENV = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST",
              "CLAUDE_CODE_HOST_AUTH_ENV_VAR", "CLAUDE_CODE_SDK_HAS_HOST_AUTH_REFRESH",
              "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDE_CODE_CHILD_SESSION",
              "CLAUDE_CODE_HOST_SESSION_ID", "CLAUDE_CODE_SESSION_ID")


def _meta_dirs(cfg: Config) -> list[Path]:
    custom = cfg.claude_code.get("sessions_dir")
    if custom:
        return [Path(custom)]
    base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    return [d for d in (base / "Claude-3p" / "claude-code-sessions", base / "Claude" / "claude-code-sessions") if d.exists()]


def _ms(v) -> str:
    try:
        return datetime.fromtimestamp(int(v) / 1000).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return ""


def all_sessions(cfg: Config) -> list[dict]:
    out = []
    for root in _meta_dirs(cfg):
        for f in root.rglob("local_*.json"):
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if d.get("isArchived"):
                continue
            ssh = d.get("sshConfig") or {}
            summary = d.get("postTurnSummary") or {}
            out.append({
                "id": d.get("sessionId", f.stem), "title": d.get("title", ""), "pinned": bool(d.get("isStarred")),
                "cwd": d.get("cwd", ""), "cli": d.get("cliSessionId", ""),
                "prior": d.get("priorRemoteCliSessionIds" if ssh else "priorCliSessionIds") or [],
                "host": ssh.get("sshHost", ""), "remote_path": d.get("sshRemoteTranscriptPath", ""),
                "last": int(d.get("lastActivityAt") or 0), "last_str": _ms(d.get("lastActivityAt")),
                "status": summary.get("status_detail", ""), "needs": summary.get("needs_action", ""),
                "mode": d.get("permissionMode", "default"), "model": d.get("model", ""),
            })
    out.sort(key=lambda s: -s["last"])
    return out


def pinned(cfg: Config) -> list[dict]:
    return [s for s in all_sessions(cfg) if s["pinned"]]


def project_of(cfg: Config, s: dict, projects: list[dict]) -> str:
    """会话属于哪个项目：工作目录是 research 下的项目目录，或者就是项目在服务器上的路径。"""
    cwd = s["cwd"].replace("\\", "/").rstrip("/")
    for p in projects:
        if s["host"]:
            if p["path"].rstrip("/") == cwd:
                return p["name"]
        elif cwd.split("/")[-1].lower() == p["name"].lower() or (p["path"] and p["path"].replace("\\", "/").rstrip("/") == cwd):
            return p["name"]
    return ""


def find(cfg: Config, key: str) -> dict:
    """按会话 id、标题或项目名找会话；多个匹配时优先 pin 的。"""
    from . import core
    key = key.strip()
    items = all_sessions(cfg)
    projects = core.list_projects()
    for s in items:
        if key in (s["id"], s["id"].removeprefix("local_"), s["cli"]):
            return s
    hits = [s for s in items if key.lower() in s["title"].lower() or key.lower() == project_of(cfg, s, projects).lower()]
    hits.sort(key=lambda s: (not s["pinned"], -s["last"]))
    if not hits:
        raise ValueError(f"找不到会话：{key}")
    return hits[0]


# ---------- 读 ----------

def _parse(lines) -> list[dict]:
    turns = []
    for line in lines:
        if '"message"' not in line:
            continue
        try:
            o = json.loads(line)
        except ValueError:
            continue
        if o.get("type") not in ("user", "assistant") or o.get("isSidechain"):
            continue
        m = o.get("message") or {}
        c = m.get("content")
        text = c if isinstance(c, str) else "\n".join(
            b.get("text", "") for b in (c or []) if isinstance(b, dict) and b.get("type") == "text")
        text = text.strip()
        if not text or (m.get("role") == "user" and (TAGGED.match(text) or (o.get("origin") or {}).get("kind", "human") != "human")):
            continue
        ts = o.get("timestamp", "")
        try:
            ts = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")
        except ValueError:
            pass
        turns.append({"ts": ts, "role": m.get("role"), "text": text})
    return turns


def _local_file(cli: str) -> Path | None:
    hits = list((Path.home() / ".claude" / "projects").glob(f"*/{cli}.jsonl"))
    return hits[0] if hits else None


def turns(cfg: Config, s: dict, include_prior: bool = False) -> list[dict]:
    """会话的对话（只有用户和助手的文字，不含工具调用）。"""
    ids = (s["prior"] if include_prior else []) + [s["cli"]]
    out = []
    for cli in ids:
        if not cli:
            continue
        if s["host"]:
            path = s["remote_path"] if cli == s["cli"] else re.sub(r"[^/]+\.jsonl$", f"{cli}.jsonl", s["remote_path"])
            try:
                text = remote.run(cfg, s["host"], f"cat {shlex.quote(path)} 2>/dev/null", timeout=120)
            except remote.RemoteError:
                continue
            out += _parse(text.splitlines())
        else:
            f = _local_file(cli)
            if f:
                with f.open(encoding="utf-8", errors="replace") as fh:
                    out += _parse(fh)
    return out


def read(cfg: Config, key: str, limit: int = 30, since: str = "") -> str:
    s = find(cfg, key)
    ts = [t for t in turns(cfg, s, include_prior=bool(since)) if not since or t["ts"] >= since]
    head = (f"{s['title']}（{s['host'] + ':' if s['host'] else ''}{s['cwd']}，最近活动 {s['last_str']}）"
            + (f"\n最近一轮的状态：{s['status']}" if s["status"] else "")
            + (f"\n等用户处理：{s['needs']}" if s["needs"] else ""))
    body = "\n\n".join(f"[{t['ts']} {'用户' if t['role'] == 'user' else '会话'}] {t['text'][:3000]}" for t in ts[-limit:])
    return head + "\n\n" + (body or "（没有读到对话）")


def overview(cfg: Config) -> str:
    """每个 pin 会话一行：属于哪个项目、最近活动、最近一轮的状态摘要。"""
    from . import core
    projects = core.list_projects()
    lines = []
    for s in pinned(cfg):
        proj = project_of(cfg, s, projects) or "未对应项目"
        status = f"：{s['status'][:120]}" if s["status"] else ""
        need = f"（等你处理：{s['needs'][:60]}）" if s["needs"] else ""
        lines.append(f"- {proj} ← 「{s['title']}」，{s['last_str']} 最后活动{status}{need}")
    return "\n".join(lines) or "没有 pin 的会话"


# ---------- 发 ----------

def _env(cfg: Config) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in HOSTED_ENV}
    cc = cfg.claude_code
    if cc.get("base_url"):
        env["ANTHROPIC_BASE_URL"] = cc["base_url"]
    if cc.get("token"):
        env["ANTHROPIC_AUTH_TOKEN"] = cc["token"]
        env.pop("ANTHROPIC_API_KEY", None)
    return env


def _settings_file(cfg: Config) -> Path:
    from .config import DATA
    cc = cfg.claude_code
    env = {"ANTHROPIC_AUTH_TOKEN": cc.get("token", "")}
    if cc.get("base_url"):
        env["ANTHROPIC_BASE_URL"] = cc["base_url"]
    f = DATA / "claude_code_settings.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"env": env}), encoding="utf-8")
    return f


def send(cfg: Config, key: str, text: str, timeout: int = 0) -> str:
    """在会话上接着跑一轮，返回它的回复。"""
    s = find(cfg, key)
    if not s["cli"]:
        raise ValueError("这个会话还没有对应的 CLI 会话，没法续上")
    if not s["host"] and not cfg.claude_code.get("token"):
        raise ValueError("还没配置给 Claude Code 用的接口 token（config.toml 的 [claude_code] token），本机会话发不出去")
    idle = time.time() - s["last"] / 1000
    if idle < BUSY_SECONDS:
        raise ValueError(f"「{s['title']}」{int(idle)} 秒前还有活动，可能正开着或在跑，先不发，免得和桌面端冲突")
    timeout = timeout or int(cfg.claude_code.get("timeout", 900))
    mode = s["mode"] if s["mode"] in ("default", "acceptEdits", "bypassPermissions", "plan") else "default"
    args = ["-p", "--resume", s["cli"], "--output-format", "json", "--permission-mode", mode]
    model = cfg.claude_code.get("model") or s["model"]
    if model:
        args += ["--model", model]
    if not s["host"]:
        # ~/.claude/settings.json 里的 env 会覆盖环境变量（用户在那里配过别的中转），
        # 用 --settings 指定接口，它的优先级更高。凭据写进 data/ 下的文件，不出现在命令行里
        args += ["--settings", str(_settings_file(cfg))]
    size = _size(cfg, s)
    if s["host"]:
        remote_cmd = f"cd {shlex.quote(s['cwd'])} && claude {' '.join(shlex.quote(a) for a in args)} {shlex.quote(text)}"
        out = remote.run(cfg, s["host"], remote_cmd, timeout=timeout)
    else:
        exe = cfg.claude_code.get("cli") or "claude"
        p = subprocess.run([exe] + args + [text], cwd=s["cwd"], env=_env(cfg), capture_output=True,
                           timeout=timeout, creationflags=NO_WINDOW, shell=sys.platform == "win32" and exe == "claude")
        out = p.stdout.decode("utf-8", "replace") or p.stderr.decode("utf-8", "replace")
    try:
        d = json.loads(out.strip().splitlines()[-1])
    except (ValueError, IndexError):
        d = {"is_error": True, "result": out[-500:]}
    if d.get("is_error"):
        # 没跑起来（鉴权、额度、网络）时 CLI 仍会把这句话和报错写进会话记录，截回发送前的长度
        rolled = _truncate(cfg, s, size)
        return f"会话出错，没有执行：{d.get('result', '')}" + ("（已从会话记录里撤掉这一轮）" if rolled else "")
    return d.get("result", "")


def _file(s: dict) -> str:
    if s["host"]:
        return s["remote_path"]
    f = _local_file(s["cli"])
    return str(f) if f else ""


def _size(cfg: Config, s: dict) -> int:
    f = _file(s)
    if not f:
        return -1
    if s["host"]:
        try:
            return int(remote.run(cfg, s["host"], f"stat -c %s {shlex.quote(f)}").strip())
        except (remote.RemoteError, ValueError):
            return -1
    return Path(f).stat().st_size


def _truncate(cfg: Config, s: dict, size: int) -> bool:
    f = _file(s)
    if size < 0 or not f:
        return False
    if s["host"]:
        try:
            remote.run(cfg, s["host"], f"truncate -s {int(size)} {shlex.quote(f)}")
            return True
        except remote.RemoteError:
            return False
    with open(f, "r+b") as fh:
        fh.truncate(size)
    return True
