"""Gemini 模型的对话内核：借 Antigravity 自己的 agentapi 发话，结果从它写的会话库里读。

为什么不直接调接口：micuapi 的网关会拒绝非 Antigravity 客户端的请求（返回 403，要求用
官方 agy 客户端），所以只能让 Antigravity 自己去发。agentapi 只是把这一轮投递进去，
立刻返回，真正的运行在 Antigravity 里；轮询会话状态（RUNNING → IDLE）和步骤数判断一轮结束，
再从步骤里取出助手的文字和它调用的工具。

需要 Antigravity 开着（语言服务在跑）。会话 id 就是 Antigravity 的会话 id。
"""

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
APP = lambda: Path.home() / ".gemini" / "antigravity"  # noqa: E731


def _server() -> tuple[dict, str]:
    """正在运行的语言服务的 hub 信息和可执行文件路径。"""
    hubs = sorted((APP() / "daemon").glob("hub_*.json"), key=lambda p: -p.stat().st_mtime)
    for f in hubs:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        out = subprocess.run(["tasklist", "/FI", f"PID eq {d['pid']}"], capture_output=True,
                             timeout=15, creationflags=NO_WINDOW).stdout.decode("gbk", "replace")
        if str(d["pid"]) not in out:
            continue
        exe = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "antigravity" / "resources" / "bin" / "language_server.exe"
        if not exe.exists():
            exe = APP() / "bin" / "agentapi.bat"
        return d, str(exe)
    raise ValueError("Antigravity 没在运行，先把 Antigravity 打开（Gemini 模型靠它发请求）")


def _cli(args: list[str], timeout: int = 60) -> dict:
    d, exe = _server()
    env = {**os.environ, "ANTIGRAVITY_LS_ADDRESS": f"127.0.0.1:{d['httpPort']}",
           "ANTIGRAVITY_CSRF_TOKEN": d.get("csrfToken", "")}
    p = subprocess.run([exe, "agentapi", *args], env=env, capture_output=True, timeout=timeout,
                       creationflags=NO_WINDOW)
    out = (p.stdout or p.stderr).decode("utf-8", "replace").strip()
    try:
        return json.loads(out)
    except ValueError:
        raise ValueError(f"agentapi 没有返回可读的结果：{out[-400:]}")


# ---------- MCP：只在 Gemini 这一轮临时挂上 ----------

CONFIG = lambda: Path.home() / ".gemini" / "config" / "mcp_config.json"  # noqa: E731
MCP_NAME = "anotherme"


def mcp_attached() -> bool:
    try:
        d = json.loads(CONFIG().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return MCP_NAME in (d.get("mcpServers") or {})


def attach_mcp(port: int):
    """把 AnotherMe 的工具挂进 Antigravity 的全局 MCP 配置。

    Antigravity 每开一个新会话就重读这个文件，所以挂上之后新会话才有工具；
    用完立刻还原，用户自己在 Antigravity 里开的会话就不会被这些工具占上下文。
    返回一个还原函数。
    """
    f = CONFIG()
    try:
        before = f.read_text(encoding="utf-8")
    except OSError:
        before = ""
    try:
        d = json.loads(before) if before.strip() else {}
    except ValueError:
        d = {}
    d.setdefault("mcpServers", {})[MCP_NAME] = {"url": f"http://127.0.0.1:{port}/mcp"}
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")

    restored = {"done": False}

    def restore():
        if restored["done"]:
            return
        restored["done"] = True
        try:
            if before.strip():
                f.write_text(before, encoding="utf-8")
            else:
                f.write_text(json.dumps({"mcpServers": {}}, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    return restore


def _summary(cid: str) -> tuple[str, int]:
    """会话状态和步骤数；会话还没出现时返回空。"""
    db = APP() / "conversation_summaries.db"
    if not db.exists():
        return "", 0
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        row = con.execute("select status, step_count from conversation_summaries where conversation_id=?",
                          (cid,)).fetchone()
    finally:
        con.close()
    return (row[0] or "", row[1] or 0) if row else ("", 0)


# ---------- 从会话库里取这一轮的产物 ----------

def _varint(b: bytes, i: int) -> tuple[int, int]:
    n = shift = 0
    while i < len(b):
        v = b[i]; i += 1
        n |= (v & 0x7F) << shift
        if not v & 0x80:
            return n, i
        shift += 7
    return n, i


def _fields(b: bytes, path: tuple = (), depth: int = 0) -> list[tuple[tuple, object]]:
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
                out.append((path + (f,), chunk))
                out += _fields(chunk, path + (f,), depth + 1) if depth < 10 else []
            else:
                break
    except (IndexError, ValueError):
        pass
    return out


def _steps(cid: str, after: int) -> list[tuple[int, int, bytes, bytes]]:
    db = APP() / "conversations" / f"{cid}.db"
    if not db.exists():
        return []
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return [(i, t, p or b"", m or b"") for i, t, p, m in con.execute(
            "select idx, step_type, step_payload, metadata from steps where idx>=? order by idx", (after,))]
    finally:
        con.close()


def _step_info(typ: int, payload: bytes, meta: bytes) -> dict | None:
    """一步的内容：助手文字、工具调用或用户消息，其余返回 None。"""
    fs = _fields(payload)
    if typ == 15:  # 模型的文字
        t = next((v for p, v in fs if p == (20, 1) or p == (20, 8)), b"")
        if isinstance(t, bytes) and t:
            return {"kind": "text", "text": t.decode("utf-8", "replace")}
    elif typ == 132:  # 工具调用
        mfs = _fields(meta)
        name = next((v for p, v in mfs if isinstance(v, bytes) and re.fullmatch(rb"[a-z_]{3,40}", v)), b"")
        args = b""
        for p, v in mfs:
            if isinstance(v, bytes) and v.strip().startswith(b"{"):
                args = v; break
        out = {"kind": "tool", "name": name.decode("ascii", "replace"), "args": {}}
        if args:
            try:
                out["args"] = json.loads(args.decode("utf-8", "replace"))
            except ValueError:
                pass
        if out["name"] in ("update_focus", "update_steps", "manage_task", "schedule"):
            return None  # 过程性动作，不当作工具报给用户
        # 它调工具前会先读自己的工具描述，当内部动作略过
        if out["name"] == "read_file" and ".gemini" in str(out["args"].get("Path", "")) and "mcp" in str(out["args"].get("Path", "")):
            return None
        # Antigravity 对所有 MCP 工具都走 call_mcp_tool，换成真正的工具名，参数也展开一层
        if out["name"] == "call_mcp_tool":
            a = out["args"]
            out["name"] = a.get("ToolName") or "mcp"
            if isinstance(a.get("Arguments"), dict):
                out["args"] = a["Arguments"]
        return out
    return None


def turn(cid: str, text: str, model: str, on_event, stop, timeout: int = 1800,
         poll: float = 1.5, port: int = 0) -> tuple[str, str]:
    """发一轮，等它跑完，返回 (会话 id, 助手的回复)。cid 为空时新开一个会话。

    port 非 0 时，只在建会话/投递这一瞬间把 AnotherMe 的 MCP 挂上，紧接着还原，
    这样这一轮的会话能用 AnotherMe 的工具，而用户自己开的会话不受影响。
    """
    restore = attach_mcp(port) if port else None
    try:
        if cid:
            before = _summary(cid)[1]
            _cli(["send-message", cid, text])
        else:
            args = ["new-conversation"]
            if model:
                args.append(f"--model={model}")
            args += ["--title=AnotherMe", text]
            cid = _cli(args)["response"]["newConversation"]["conversationId"]
            before = 0
    finally:
        # Antigravity 建会话之后才去连 MCP，立刻还原会让它连不到，等它把工具清单建起来再还原
        if restore:
            deadline = time.time() + 25
            while time.time() < deadline and not (APP() / "mcp" / MCP_NAME).is_dir():
                time.sleep(0.3)
            time.sleep(1.0)
            restore()

    start = time.time()
    seen = before
    while True:
        if stop and stop():
            return cid, "（已停止）"
        if time.time() - start > timeout:
            return cid, "（Antigravity 这一轮超时，没有返回结果）"
        time.sleep(poll)
        status, count = _summary(cid)
        # 增量取出这段时间里的步骤
        got = 0
        for idx, typ, payload, meta in _steps(cid, seen + 1 if seen else 0):
            if idx <= seen:
                continue
            seen = idx
            got += 1
            info = _step_info(typ, payload, meta)
            if not info:
                continue
            if info["kind"] == "text":
                on_event({"type": "text", "delta": info["text"]})
            else:
                on_event({"type": "tool", "name": info["name"], "args": info["args"]})
                on_event({"type": "tool_done", "name": info["name"], "error": False})
        # 一轮结束：状态回到空闲，且已经空闲过至少一次轮询、没有再冒出新步骤
        if status == "CASCADE_RUN_STATUS_IDLE" and seen > before:
            if not got:
                break
        if not seen and status == "" and time.time() - start > 20:
            return cid, "（没能在 Antigravity 里建起会话，检查它是否开着）"
    return cid, _last_text(cid, before + 1)


def _last_text(cid: str, after: int) -> str:
    texts = []
    for idx, typ, payload, meta in _steps(cid, after):
        info = _step_info(typ, payload, meta)
        if info and info["kind"] == "text":
            texts.append(info["text"])
    return "\n\n".join(t for t in texts if t).strip()
