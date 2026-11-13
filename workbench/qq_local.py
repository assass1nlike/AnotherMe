"""读解密后的 QQ 本地消息库：先摸清表结构，再按结构取最近的会话和消息。

QQ NT 的消息库结构随版本变动，表名和列名都是数字编号（如 c2c_msg_table 的 40001 存时间、
40020 存发送者、40800 存正文），所以这里不写死，先看库里的表和列，再按常见的编号猜，
猜不到就把表结构原样报出来，便于继续适配。
"""

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from . import qq_db
from .config import Config

# 常见列编号：时间、发送者、正文、会话标识。不同版本有出入，找到哪个用哪个。
COL_TIME = ("40001", "40050", "40058", "msgTime", "time")
COL_TEXT = ("40800", "40900", "msgContent", "content")
COL_SENDER = ("40020", "40021", "40033", "senderUid", "sender")
COL_PEER = ("40021", "40030", "40033", "peerUid", "chatId", "peer")


def _open(cfg: Config) -> sqlite3.Connection:
    path = qq_db.refresh(cfg)
    return sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)


def schema(cfg: Config) -> str:
    """列出解密后库里的表和主要列，用来确认版本结构。"""
    con = _open(cfg)
    try:
        rows = con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name").fetchall()
        out = [f"共 {len(rows)} 张表"]
        for (name,) in rows[:40]:
            cols = [r[1] for r in con.execute(f'PRAGMA table_info("{name}")')][:24]
            out.append(f"{name}: {', '.join(cols)}")
        return "\n".join(out)
    finally:
        con.close()


def _pick(cols: list[str], wanted: tuple[str, ...]) -> str | None:
    return next((c for c in wanted if c in cols), None)


def _msg_tables(con) -> list[str]:
    """消息表：名字里带 msg 的，通常按会话分片。"""
    rows = con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    return [r[0] for r in rows if "msg" in r[0].lower() and "fts" not in r[0].lower()]


def messages(cfg: Config, days: int = 3, limit: int = 100, peer: str = "") -> str:
    """最近的 QQ 消息。peer 给 QQ 号或群号时只取那个会话。"""
    con = _open(cfg)
    try:
        tables = _msg_tables(con)
        if not tables:
            return "解密后的库里没有消息表，结构可能变了，用 qq_schema 看表名"
        cutoff = int((datetime.now() - timedelta(days=days)).timestamp())
        lines: list[tuple[int, str]] = []
        for t in tables:
            cols = [r[1] for r in con.execute(f'PRAGMA table_info("{t}")')]
            ct, cs = _pick(cols, COL_TEXT), _pick(cols, COL_SENDER)
            ctime = _pick(cols, COL_TIME)
            cpeer = _pick(cols, COL_PEER)
            if not ct or not ctime:
                continue
            where, args = f'WHERE "{ctime}" >= ?', [cutoff]
            if peer and cpeer:
                where += f' AND CAST("{cpeer}" AS TEXT) LIKE ?'
                args.append(f"%{peer}%")
            sel = f'"{ctime}", "{ct}"' + (f', "{cs}"' if cs else "") + (f', "{cpeer}"' if cpeer else "")
            for row in con.execute(f'SELECT {sel} FROM "{t}" {where} ORDER BY "{ctime}" DESC LIMIT ?',
                                   args + [limit]):
                ts, body = row[0], row[1]
                who = row[2] if cs else ""
                text = qq_db.text_of(body)
                if not text:
                    continue
                when = datetime.fromtimestamp(ts or 0).strftime("%m-%d %H:%M")
                lines.append((ts or 0, f"{when} [{t}] {who or '?'}: {text[:400]}"))
        lines.sort(reverse=True)
        return "\n".join(l for _, l in lines[:limit]) or f"最近 {days} 天没有取到消息"
    finally:
        con.close()
