"""读 QQ 导出的聊天记录。

QQ 的消息管理器可以按会话导出成 txt 或 mht（html），手机上也能导出。这里把导出目录下的
文件解析成一条条消息，建索引后按会话、时间、关键词查。

导出文件的格式大致是：文件头写消息对象，之后每条消息占一段，首行是“2024-01-01 12:00:00 昵称(号码)”，
后面几行是内容，直到下一条消息的首行。mht 是带 html 的邮件格式，先取 html 再去标签。
"""

import email
import html
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from .config import DATA, Config

DB = DATA / "qq_export.db"
HEAD = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{1,2}:\d{2}(?::\d{2})?)\s+(.+?)\s*$")
RECORD = re.compile(r"^消息对象[:：]\s*(.+?)\s*$")
SUFFIXES = (".txt", ".mht", ".mht", ".html", ".htm", ".csv", ".md")
MAX_TEXT = 2000

SCHEMA = """
CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, mtime REAL, size INTEGER, chat TEXT, n INTEGER);
CREATE TABLE IF NOT EXISTS msgs(id INTEGER PRIMARY KEY, chat TEXT, ts TEXT, who TEXT, text TEXT, file TEXT);
CREATE INDEX IF NOT EXISTS msgs_ts ON msgs(ts);
CREATE INDEX IF NOT EXISTS msgs_chat ON msgs(chat);
"""


def folder(cfg: Config) -> Path:
    c = cfg.chats.get("qq", {})
    p = Path(c.get("export") or DATA / "qq_export")
    p.mkdir(parents=True, exist_ok=True)
    return p


def _decode(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _html_text(raw: bytes) -> str:
    """mht 或 html 取正文：mht 先按邮件解析出 html 部分，再去标签。"""
    if raw[:4] == b"\xd0\xcf\x11\xe0" or b"MIME-Version" in raw[:2000] or b"Content-Type: multipart" in raw[:2000]:
        msg = email.message_from_bytes(raw)
        parts = []
        for part in msg.walk():
            if part.get_content_type() in ("text/html", "text/plain"):
                payload = part.get_payload(decode=True) or b""
                parts.append(_decode(payload))
        text = "\n".join(parts)
    else:
        text = _decode(raw)
    text = re.sub(r"(?is)<(script|style).*?</\1>", "", text)
    text = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>", "\n", text)
    text = re.sub(r"(?s)<[^>]+>", "", text)
    return html.unescape(text)


def _split(text: str) -> tuple[str, list[dict]]:
    """把导出文件拆成（会话名，消息列表）。会话名优先取文件头里的“消息对象”。"""
    lines = [l.rstrip() for l in text.replace("\r\n", "\n").split("\n")]
    chat = ""
    for line in lines[:40]:
        m = RECORD.match(line.strip())
        if m:
            chat = m.group(1)
            break
    msgs: list[dict] = []
    cur: dict | None = None
    for line in lines:
        m = HEAD.match(line)
        if m and not line.lstrip().startswith("="):
            if cur:
                msgs.append(cur)
            ts, who = m.group(1), m.group(2).strip()
            cur = {"ts": ts, "who": who, "lines": []}
            continue
        if cur is not None:
            cur["lines"].append(line)
    if cur:
        msgs.append(cur)
    out = []
    for m in msgs:
        body = "\n".join(m["lines"]).strip()
        body = re.sub(r"^\s*=+\s*$", "", body).strip()
        if body:
            out.append({"ts": m["ts"], "who": m["who"], "text": body[:MAX_TEXT]})
    return chat, out


def _normalize_ts(ts: str) -> str:
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(ts, fmt).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    return ts


def _db() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB)
    con.executescript(SCHEMA)
    con.row_factory = sqlite3.Row
    return con


def sync(cfg: Config) -> str:
    """增量更新导出文件的索引。"""
    root = folder(cfg)
    con = _db()
    known = {r["path"]: (r["mtime"], r["size"]) for r in con.execute("SELECT path, mtime, size FROM files")}
    added_files = added_msgs = 0
    for f in sorted(root.rglob("*")):
        if f.suffix.lower() not in SUFFIXES or not f.is_file():
            continue
        st = f.stat()
        if known.get(str(f)) == (st.st_mtime, st.st_size):
            continue
        raw = f.read_bytes()
        if f.suffix.lower() in (".mht", ".html", ".htm"):
            text = _html_text(raw)
        else:
            text = _decode(raw)
        chat, msgs = _split(text)
        if not chat:
            chat = f.stem
        con.execute("DELETE FROM msgs WHERE file=?", (str(f),))
        con.executemany("INSERT INTO msgs(chat, ts, who, text, file) VALUES(?,?,?,?,?)",
                        [(chat, _normalize_ts(m["ts"]), m["who"], m["text"], str(f)) for m in msgs])
        con.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?)", (str(f), st.st_mtime, st.st_size, chat, len(msgs)))
        added_files += 1
        added_msgs += len(msgs)
    # 导出目录里已经删掉的文件，把它的消息也清掉
    files = {r["path"] for r in con.execute("SELECT path FROM files")}
    gone = [p for p in files if not Path(p).exists()]
    for p in gone:
        con.execute("DELETE FROM msgs WHERE file=?", (p,))
        con.execute("DELETE FROM files WHERE path=?", (p,))
    con.commit()
    total = con.execute("SELECT COUNT(*) FROM msgs").fetchone()[0]
    con.close()
    return f"导入了 {added_files} 个文件、{added_msgs} 条消息，共 {total} 条"


def chats(cfg: Config) -> str:
    """列出已导入的会话和每个会话的消息条数、时间范围。"""
    sync(cfg)
    con = _db()
    rows = con.execute("SELECT chat, COUNT(*) AS n, MIN(ts) AS a, MAX(ts) AS b FROM msgs "
                       "GROUP BY chat ORDER BY b DESC").fetchall()
    con.close()
    if not rows:
        return (f"{folder(cfg)} 里还没有可读的聊天记录。在 QQ 的消息管理器里选中会话，"
                "导出成 txt 或 mht，放进这个目录即可。")
    return "\n".join(f"{r['chat']}：{r['n']} 条，{r['a'][:16]} 到 {r['b'][:16]}" for r in rows)


def messages(cfg: Config, chat: str = "", days: int = 0, limit: int = 200, query: str = "") -> str:
    """读导出的消息。chat 按会话名子串匹配；days 只取最近几天；query 只留含它的消息。"""
    sync(cfg)
    con = _db()
    cond, args = ["1=1"], []
    if chat:
        cond.append("chat LIKE ?")
        args.append(f"%{chat}%")
    if days:
        cond.append("ts >= ?")
        args.append((datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S"))
    if query:
        cond.append("text LIKE ?")
        args.append(f"%{query}%")
    rows = con.execute(f"SELECT * FROM msgs WHERE {' AND '.join(cond)} ORDER BY ts DESC LIMIT ?",
                       args + [limit]).fetchall()
    con.close()
    if not rows:
        return "没有匹配的消息。" + ("目录里还没有导出文件。" if not chat else "")
    lines = []
    for r in reversed(rows):
        prefix = "" if chat else f"[{r['chat']}] "
        lines.append(f"{prefix}{r['ts'][:16]} {r['who']}：{r['text'][:500]}")
    return "\n".join(lines)
