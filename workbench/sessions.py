"""本机会话记录：把 Claude Code 和 Codex 的对话抽出来建索引，供助手按关键词、目录和日期查。

只收用户和助手说的话，跳过工具调用、工具输出、推理过程和自动注入的上下文。
索引存在 data/sessions.db。每次查询前按文件的修改时间和大小增量更新，没变的文件不重复解析。
"""

import json
import re
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path

from .config import DATA

DB = DATA / "sessions.db"
MAX_TURN = 4000  # 单条发言保留的字符数上限
_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS files(app TEXT, path TEXT PRIMARY KEY, mtime REAL, size INTEGER, session TEXT);
CREATE TABLE IF NOT EXISTS turns(
  id INTEGER PRIMARY KEY, app TEXT, session TEXT, cwd TEXT, ts TEXT, role TEXT, text TEXT);
CREATE INDEX IF NOT EXISTS turns_ts ON turns(ts);
CREATE INDEX IF NOT EXISTS turns_session ON turns(session);
"""

CODEX_INJECTED = ("<environment_context>", "<user_instructions>", "<permissions", "# AGENTS.md",
                  "<turn_aborted>", "<subagent_notification>", "<user_shell_command>")
TAGGED = re.compile(r"^<[a-z_-]+[\s>]")  # 以标签开头的用户消息是系统注入的，不是用户打的字


def homes() -> list[tuple[str, Path]]:
    cands = [("claude", Path.home() / ".claude" / "projects"), ("codex", Path.home() / ".codex" / "sessions")]
    return [(app, p) for app, p in cands if p.is_dir()]


def _db() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB)
    con.executescript(SCHEMA)
    con.row_factory = sqlite3.Row
    return con


def _local(ts: str) -> str:
    """记录里是 UTC，换成本机时间。"""
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return ts


def _claude_turns(path: Path) -> tuple[str, str, list[dict]]:
    """一条 Claude Code 会话：用户的输入和助手的文字回复。"""
    sid, cwd, turns = path.stem, "", []
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if '"message"' not in line:
                continue
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if o.get("type") not in ("user", "assistant") or o.get("isSidechain"):
                continue
            m = o.get("message") or {}
            role, content = m.get("role"), m.get("content")
            cwd = cwd or o.get("cwd", "")
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                text = "\n".join(b.get("text", "") for b in content
                                 if isinstance(b, dict) and b.get("type") == "text")
            else:
                continue
            text = text.strip()
            injected = role == "user" and (TAGGED.match(text) or o.get("origin", {}).get("kind", "human") != "human")
            if not text or injected:
                continue
            turns.append({"ts": _local(o.get("timestamp", "")), "role": role, "text": text[:MAX_TURN]})
    return sid, cwd, turns


def _codex_turns(path: Path) -> tuple[str, str, list[dict]]:
    """一条 Codex 会话：只留用户发言和正式回复，跳过干活时的过程旁白。"""
    sid, cwd, turns = path.stem, "", []
    with path.open(encoding="utf-8", errors="replace") as fh:
        meta = _load(fh.readline())
        if not meta or meta.get("type") != "session_meta":
            return sid, cwd, turns
        sid = meta["payload"].get("id", sid)
        cwd = meta["payload"].get("cwd", "")
        for line in fh:
            if '"message"' not in line:
                continue
            o = _load(line)
            if not o:
                continue
            p = o.get("payload", {})
            if o.get("type") != "response_item" or p.get("type") != "message":
                continue
            role = p.get("role")
            if role not in ("user", "assistant") or p.get("phase") == "commentary":
                continue
            text = "\n".join(x.get("text", "") for x in p.get("content", []) if isinstance(x, dict)).strip()
            if not text or text.startswith(CODEX_INJECTED) or (role == "user" and TAGGED.match(text)):
                continue
            turns.append({"ts": _local(o.get("timestamp", "")), "role": role, "text": text[:MAX_TURN]})
    return sid, cwd, turns


def _load(line: str) -> dict | None:
    try:
        return json.loads(line)
    except ValueError:
        return None


def sync() -> str:
    """增量更新索引，返回一句话说明做了什么。"""
    with _lock:
        con = _db()
        known = {r["path"]: (r["mtime"], r["size"]) for r in con.execute("SELECT path, mtime, size FROM files")}
        files = added = 0
        for app, root in homes():
            for path in root.rglob("*.jsonl"):
                try:
                    st = path.stat()
                    if known.get(str(path)) == (st.st_mtime, st.st_size):
                        continue
                    sid, cwd, turns = (_claude_turns if app == "claude" else _codex_turns)(path)
                except (OSError, ValueError, KeyError):
                    continue
                con.execute("DELETE FROM turns WHERE session=?", (sid,))
                con.executemany("INSERT INTO turns(app, session, cwd, ts, role, text) VALUES(?,?,?,?,?,?)",
                                [(app, sid, cwd, t["ts"], t["role"], t["text"]) for t in turns])
                con.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?)",
                            (app, str(path), st.st_mtime, st.st_size, sid))
                files += 1
                added += len(turns)
        con.commit()
        total = con.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
        con.close()
    return f"更新了 {files} 个会话文件、{added} 条发言，索引共 {total} 条"


def _who(r) -> str:
    return "我" if r["role"] == "user" else ("Claude" if r["app"] == "claude" else "Codex")


def search(query: str, since: str = "", cwd: str = "", limit: int = 30) -> str:
    """按关键词查对话原文。多个关键词用空格分开，需同时出现；cwd 限定工作目录（子串匹配），since 是起始日期。"""
    words = [w for w in query.split() if w]
    if not words:
        return "请给关键词"
    sync()
    cond = " AND ".join(["text LIKE ?"] * len(words)) + " AND ts >= ? AND cwd LIKE ?"
    con = _db()
    rows = con.execute(f"SELECT * FROM turns WHERE {cond} ORDER BY ts DESC LIMIT ?",
                       [f"%{w}%" for w in words] + [since, f"%{cwd}%", limit]).fetchall()
    con.close()
    out = []
    for r in rows:
        i = max(0, r["text"].lower().find(words[0].lower()) - 150)
        out.append(f"[{r['ts'][:16]} {_who(r)}，{r['app']} 会话 {r['session'][:8]}，目录 {r['cwd']}]\n"
                   f"{r['text'][i:i + 600]}")
    return "\n\n".join(out) or "没有匹配的对话"


def recent(days: int = 7, cwd: str = "", limit: int = 40) -> str:
    """最近几天的会话：最后活动时间、工作目录、发言条数和用户的第一句话。"""
    sync()
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    con = _db()
    rows = con.execute(
        "SELECT session, app, cwd, MAX(ts) AS last, COUNT(*) AS n FROM turns WHERE cwd LIKE ?"
        " GROUP BY session HAVING last >= ? ORDER BY last DESC LIMIT ?", (f"%{cwd}%", cutoff, limit)).fetchall()
    out = []
    for r in rows:
        first = con.execute("SELECT text FROM turns WHERE session=? AND role='user' ORDER BY ts, id LIMIT 1",
                            (r["session"],)).fetchone()
        head = first["text"][:100].replace("\n", " ") if first else ""
        out.append(f"[{r['last'][:16]}] {r['app']} 会话 {r['session'][:8]}，目录 {r['cwd']}，{r['n']} 条，开头：{head}")
    con.close()
    return "\n".join(out) or f"最近 {days} 天没有会话"


def read(session: str, limit: int = 80) -> str:
    """读一个会话的对话原文，session 给 id 的前几位。"""
    sync()
    con = _db()
    rows = con.execute("SELECT * FROM turns WHERE session LIKE ? ORDER BY ts DESC, id DESC LIMIT ?",
                       (session + "%", limit)).fetchall()
    con.close()
    return ("\n\n".join(f"[{r['ts'][:16]} {_who(r)}] {r['text']}" for r in reversed(rows))
            or f"没有会话 {session}")
