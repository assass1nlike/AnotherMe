"""微信和 QQ 聊天记录的只读访问。

微信的库是加密的，每次查询前由 wechat_db.py 把有变化的库解到 data/wechat/<微信号>/，这里读解出来的副本。
解不了时（比如密钥失效）退回 WeChatDataAnalysis 以前解出的旧副本，并在返回里说明记录只到什么时候。

库的结构：会话列表在 session.db 的 SessionTable，联系人名字在 contact.db，
消息在 message_0.db、message_1.db…… 里按会话分表，表名是 Msg_ 加会话 id 的 md5，较长的内容用 zstd 压缩。
"""

import hashlib
import os
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import zstandard

from . import wechat_db
from .config import Config

# 消息类型的低 32 位：1 文本，3 图片，34 语音，43 视频，47 表情，49 链接、文件、引用等，10000 系统提示
KINDS = {3: "图片", 34: "语音", 42: "名片", 43: "视频", 47: "表情", 48: "位置", 10000: "系统提示"}
PLACEHOLDERS = ("@placeholder_foldgroup", "brandsessionholder")
_zstd = zstandard.ZstdDecompressor()


class Unavailable(Exception):
    pass


def _source(cfg: Config) -> tuple[Path, str]:
    """返回（明文库所在目录，要放在结果最前面的说明）。读到的是最新记录时说明为空。"""
    custom = cfg.chats.get("wechat", {}).get("db")
    if custom:
        return Path(custom), ""
    try:
        return wechat_db.refresh(cfg), ""
    except (wechat_db.Error, OSError) as e:
        reason = str(e)
    root = Path(os.environ.get("APPDATA", "")) / "wechat-data-analysis-desktop" / "output" / "databases"
    found = [p for p in root.glob("*") if (p / "session.db").exists()] if root.is_dir() else []
    if not found:
        raise Unavailable(f"读不了微信：{reason}")
    d = max(found, key=lambda p: (p / "session.db").stat().st_mtime)
    t = datetime.fromtimestamp((d / "message_0.db").stat().st_mtime)
    return d, f"（最新的微信记录解密失败：{reason}。下面是旧副本，只到 {t:%Y-%m-%d %H:%M}）\n"


def _open(d: Path, name: str) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{(d / name).as_posix()}?mode=ro&immutable=1", uri=True)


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
    d, note = _source(cfg)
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
        summary = re.sub(r"^[A-Za-z0-9_@.-]+:\n", "", summary or "").replace("\n", " ")  # 群消息前的发送者 id
        lines.append(f"{datetime.fromtimestamp(ts):%m-%d %H:%M} {names.get(username, username)}（{username}）"
                     + (f"，{unread} 条未读" if unread else "") + f"：{summary[:80]}")
    return note + ("\n".join(lines) or f"最近 {days} 天没有消息")


def messages(cfg: Config, chat: str, days: int = 7, limit: int = 200, query: str = "") -> str:
    """读一个会话的消息。chat 是联系人或群的名字（子串匹配）或微信 id；query 只留包含它的消息。"""
    d, note = _source(cfg)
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
    table = "Msg_" + hashlib.md5(target.encode()).hexdigest()
    cutoff = (datetime.now() - timedelta(days=days)).timestamp()
    rows = []  # 一个会话的消息可能分散在几个 message 库里，发送者编号是每个库各自的
    for f in sorted(d.glob("message_[0-9]*.db")):
        con = _open(d, f.name)
        if con.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
            senders = dict(con.execute("SELECT rowid, user_name FROM Name2Id"))
            found = con.execute(f'SELECT create_time, real_sender_id, local_type, WCDB_CT_message_content, '
                                f'message_content FROM "{table}" WHERE create_time >= ?', (cutoff,))
            rows += [(ts, senders.get(sender, ""), kind, compressed, content)
                     for ts, sender, kind, compressed, content in found]
        con.close()
    rows.sort(key=lambda r: r[0], reverse=True)
    lines = []
    for ts, who, kind, compressed, content in rows:
        text = re.sub(r"^[A-Za-z0-9_@.-]+:\n", "", _text(kind, compressed, content))  # 群消息正文前的发送者 id
        if query and query.lower() not in text.lower():
            continue
        label = "我" if who == me else names.get(who, who)
        lines.append(f"{datetime.fromtimestamp(ts):%m-%d %H:%M} {label}：{text[:500]}")
        if len(lines) >= limit:
            break
    head = f"{names.get(target, target)}，最近 {days} 天" + (f"含“{query}”的" if query else "")
    head += f" {len(lines)} 条消息，旧的在前。"
    return note + head + "\n" + "\n".join(reversed(lines))


# ---------- QQ ----------
# QQ 的消息库是 SQLCipher 加密的，本机没有它的密钥；这里走 NapCat 的 OneBot HTTP 接口，只看最近会话。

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
        return ("QQ 没有配置。QQ 的消息库是加密的，目前只能通过 NapCat 的 OneBot 接口读："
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


def _segments(message) -> str:
    """OneBot 的消息段数组转成一行文字。"""
    if isinstance(message, str):
        return message
    out = []
    for seg in message or []:
        t, d = seg.get("type"), seg.get("data") or {}
        if t == "text":
            out.append(d.get("text", ""))
        elif t == "image":
            out.append("[图片]")
        elif t == "face":
            out.append("[表情]")
        elif t == "record":
            out.append("[语音]")
        elif t == "video":
            out.append("[视频]")
        elif t == "file":
            out.append(f"[文件] {d.get('file', '')}")
        elif t == "at":
            out.append(f"@{d.get('name', d.get('qq', ''))}")
        elif t in ("reply", "json", "mface", "forward"):
            continue
        else:
            out.append(f"[{t}]")
    return "".join(out).strip()


def qq_history(cfg: Config, chat: str, count: int = 100, seq: int = 0) -> str:
    """读一个 QQ 会话的历史消息。chat 是群号或好友 QQ 号；seq 给上一条的 message_seq 往前翻。"""
    from datetime import datetime
    c = cfg.chats.get("qq", {})
    if not c.get("address"):
        return qq_chats(cfg)
    chat = str(chat).strip()
    if not chat.isdigit():
        return "请给群号或好友的 QQ 号；不知道的话先用 qq_chats 看最近会话"
    attempts = [("get_group_msg_history", "group_id"), ("get_friend_msg_history", "user_id")]
    last = None
    for action, key in attempts:
        try:
            data = _onebot(cfg, action, {key: int(chat), "message_seq": int(seq), "count": int(count)})
        except Exception as e:
            last = e
            continue
        msgs = (data.get("data") or {}).get("messages") or []
        if not msgs and last is None and action == "get_group_msg_history":
            continue  # 不是群，试试好友
        lines = []
        for m in msgs:
            sender = m.get("sender") or {}
            who = sender.get("card") or sender.get("nickname") or str(sender.get("user_id", ""))
            body = _segments(m.get("message"))
            if not body:
                continue
            t = datetime.fromtimestamp(m.get("time", 0)).strftime("%m-%d %H:%M")
            lines.append(f"{t} {who}：{body[:500]}")
        if not lines:
            return f"{chat} 没有取到消息（可能是消息已过期，或这个号没有加入该群）"
        return "\n".join(lines)
    return f"取 QQ 历史消息失败：{last}"
