"""微信聊天记录的只读访问。

微信自己的库是加密的，这里读的是 WeChatDataAnalysis 解密出来的副本
（默认在 %APPDATA%\\wechat-data-analysis-desktop\\output\\databases\\<微信号>）。副本只到上次用它解密的时间，
之后的消息要重新解密才有，所以每次返回都带上副本的时间。

库的结构：会话列表在 session.db 的 SessionTable，联系人名字在 contact.db，
消息在 message_0.db 里按会话分表，表名是 Msg_ 加会话 id 的 md5，较长的内容用 zstd 压缩。
"""

import hashlib
import os
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import zstandard

from .config import Config

# 消息类型的低 32 位：1 文本，3 图片，34 语音，43 视频，47 表情，49 链接、文件、引用等，10000 系统提示
KINDS = {3: "图片", 34: "语音", 42: "名片", 43: "视频", 47: "表情", 48: "位置", 10000: "系统提示"}
PLACEHOLDERS = ("@placeholder_foldgroup", "brandsessionholder")
_zstd = zstandard.ZstdDecompressor()


class Unavailable(Exception):
    pass


def _dir(cfg: Config) -> Path:
    custom = cfg.chats.get("wechat", {}).get("db")
    if custom:
        return Path(custom)
    root = Path(os.environ.get("APPDATA", "")) / "wechat-data-analysis-desktop" / "output" / "databases"
    found = [p for p in root.glob("*") if (p / "session.db").exists()] if root.is_dir() else []
    if not found:
        raise Unavailable("没有找到微信的解密副本。先用 WeChatDataAnalysis 解密一次，"
                          "或在 config.toml 的 [chats.wechat] 里用 db 指明解密后的目录")
    return max(found, key=lambda p: (p / "session.db").stat().st_mtime)


def _open(d: Path, name: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{(d / name).as_posix()}?mode=ro&immutable=1", uri=True)


def _stamp(d: Path) -> str:
    t = datetime.fromtimestamp((d / "message_0.db").stat().st_mtime)
    return f"（微信记录只到 {t:%Y-%m-%d %H:%M}，之后的消息要重新解密才能看到）"


def _names(d: Path) -> dict[str, str]:
    """微信 id -> 显示名（优先备注）。"""
    con = _open(d, "contact.db")
    out = {u: (remark or nick or u)
           for u, remark, nick in con.execute("SELECT username, remark, nick_name FROM contact")}
    con.close()
    return out


def _aliases(d: Path) -> dict[str, list[str]]:
    """微信 id -> 所有可能叫它的名字（备注、昵称），用来匹配用户说的名字。"""
    con = _open(d, "contact.db")
    out = {u: [x for x in (remark, nick) if x]
           for u, remark, nick in con.execute("SELECT username, remark, nick_name FROM contact")}
    con.close()
    return out


def _text(kind: int, compressed, content) -> str:
    """把一条消息变成一行可读的文字。"""
    if isinstance(content, bytes):
        if compressed == 4:
            try:
                content = _zstd.decompress(content)
            except zstandard.ZstdError:
                return "[无法解压的内容]"
        content = content.decode("utf-8", "replace")
    content = content or ""
    kind &= 0xFFFFFFFF
    if kind == 1:
        return content
    if kind == 49:
        m = re.search(r"<title>(.*?)</title>", content, re.S)
        return f"[链接或文件] {m.group(1).strip()}" if m else "[链接或文件]"
    return f"[{KINDS.get(kind, f'类型 {kind}')}]"


def chats(cfg: Config, days: int = 7, limit: int = 40) -> str:
    """最近 days 天有消息的会话，新的在前。"""
    d = _dir(cfg)
    names = _names(d)
    cutoff = (datetime.now() - timedelta(days=days)).timestamp()
    con = _open(d, "session.db")
    rows = con.execute("SELECT username, last_timestamp, summary, unread_count FROM SessionTable "
                       "WHERE last_timestamp >= ? ORDER BY last_timestamp DESC LIMIT ?",
                       (cutoff, limit)).fetchall()
    con.close()
    lines = []
    for username, ts, summary, unread in rows:
        if username in PLACEHOLDERS:
            continue
        line = (f"{datetime.fromtimestamp(ts):%m-%d %H:%M} {names.get(username, username)}（{username}）"
                + (f"，{unread} 条未读" if unread else "")
                + f"：{(summary or '').replace(chr(10), ' ')[:80]}")
        lines.append(line)
    return _stamp(d) + "\n" + ("\n".join(lines) or f"最近 {days} 天没有消息")


def messages(cfg: Config, chat: str, days: int = 7, limit: int = 200, query: str = "") -> str:
    """读一个会话的消息。chat 是联系人或群的名字（子串匹配）或微信 id；query 只留包含它的消息。"""
    d = _dir(cfg)
    names = _names(d)
    aliases = _aliases(d)
    me = d.name
    con = _open(d, "session.db")
    sessions = [u for (u,) in con.execute("SELECT username FROM SessionTable ORDER BY last_timestamp DESC")]
    con.close()
    hits = [u for u in sessions if u == chat] or [
        u for u in sessions if chat.lower() in names.get(u, u).lower()
        or any(chat.lower() in a.lower() for a in aliases.get(u, []))]
    if not hits:
        raise Unavailable(f"没有找到名字里带“{chat}”的会话")
    if len(hits) > 1:
        return "有多个会话匹配，请指明：" + "；".join(f"{names.get(u, u)}（{u}）" for u in hits[:10])
    target = hits[0]
    con = _open(d, "message_0.db")
    table = "Msg_" + hashlib.md5(target.encode()).hexdigest()
    exists = con.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone()
    if not exists:
        con.close()
        return _stamp(d) + f"\n{names.get(target, target)} 在副本里没有消息"
    senders = dict(con.execute("SELECT rowid, user_name FROM Name2Id"))
    cutoff = (datetime.now() - timedelta(days=days)).timestamp()
    rows = con.execute(f'SELECT create_time, real_sender_id, local_type, WCDB_CT_message_content, '
                       f'message_content FROM "{table}" WHERE create_time >= ? '
                       f'ORDER BY create_time DESC', (cutoff,)).fetchall()
    con.close()
    lines = []
    for ts, sender, kind, compressed, content in rows:
        text = re.sub(r"^[A-Za-z0-9_@.-]+:\n", "", _text(kind, compressed, content))  # 群消息正文前的发送者 id
        if query and query.lower() not in text.lower():
            continue
        who = senders.get(sender, "")
        label = "我" if who == me else names.get(who, who)
        lines.append(f"{datetime.fromtimestamp(ts):%m-%d %H:%M} {label}：{text[:500]}")
        if len(lines) >= limit:
            break
    head = f"{names.get(target, target)}，最近 {days} 天" + (f"含“{query}”的" if query else "")
    head += f" {len(lines)} 条消息，旧的在前。"
    return _stamp(d) + "\n" + head + "\n" + "\n".join(reversed(lines))


# ---------- QQ ----------
# QQ 的消息库是 SQLCipher 加密的，读不了；这里走 NapCat 的 OneBot HTTP 接口，只能看最近会话，没有历史消息。

def _onebot(cfg: Config, action: str, params: dict) -> dict:
    import json
    import urllib.request
    c = cfg.chats.get("qq", {})
    req = urllib.request.Request((c.get("address") or "").rstrip("/") + f"/{action}",
                                 data=json.dumps(params).encode(),
                                 headers={"Content-Type": "application/json"})
    if c.get("token"):
        req.add_header("Authorization", f"Bearer {c['token']}")
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


def qq_chats(cfg: Config, limit: int = 30) -> str:
    c = cfg.chats.get("qq", {})
    if not c.get("address"):
        return ("QQ 没有配置。QQ 的消息库是加密的，只能通过 NapCat 的 OneBot 接口读："
                "在 NapCat 的 WebUI 里开一个 HTTP 服务，把地址和 token 填到 config.toml 的 [chats.qq]")
    try:
        data = _onebot(cfg, "get_recent_contact", {"count": limit})
    except Exception as e:
        return f"QQ 接口连不上（{c['address']}）：{e}"
    lines = []
    for r in data.get("data") or []:
        kind = "群" if r.get("chatType") == 2 else "私聊"
        lines.append(f"{kind} {r.get('peerUin')} {r.get('remark') or ''}：{(r.get('lastMsg') or '')[:60]}")
    return "\n".join(lines) or "QQ 没有最近的会话"
