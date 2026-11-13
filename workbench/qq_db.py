"""QQ（NT 版）本地消息库的解密与读取。

QQ 的 nt_msg.db 是 SQLCipher 加密的，前面还有 1024 字节 QQ 自己的头部
（"SQLite header 3" 加 "QQ_NT DB" 标记，0x30 处是数据库标识，不是密钥）。
密钥每 16 字节，登录时向服务器换取，只存在 QQ 进程的内存里，本地不落盘，
所以需要用户在别处取到它并放到 data/qq_key.txt（或 config.toml 的 [chats.qq] 里填 key）。

拿到密钥后这里的流程是：剥掉 1024 字节头，解 SQLCipher 的每页，合并 WAL 里已提交的页，
写到 data/qq/<QQ号>/nt_msg.db，之后按普通 SQLite 读消息表。
消息正文是 protobuf，文本在字段 40800 里，见 text_of()。
"""

import hashlib
import hmac
import os
import re
import sqlite3
import struct
from pathlib import Path

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .config import DATA, Config

HDR = 1024              # QQ 自己加在文件前面的头部
PAGE = 4096
SALT = 16
OUT = DATA / "qq"

# SQLCipher 的几种常见参数组合：(KDF, 迭代次数, 每页末尾保留字节)。
# QQ NT 各版本用过不同的组合，逐个试，能解出 SQLite 头部的那组就是对的。
PARAMS = [("sha512", 4000, 80), ("sha1", 4000, 48), ("sha1", 64000, 48),
          ("sha512", 64000, 80), ("sha512", 256000, 80)]
MAGIC = b"SQLite format 3\x00"


class Error(Exception):
    pass


def _key(cfg: Config) -> bytes:
    c = cfg.chats.get("qq", {})
    raw = c.get("key") or ""
    if not raw and (DATA / "qq_key.txt").exists():
        raw = (DATA / "qq_key.txt").read_text(encoding="utf-8").strip()
    if not raw:
        raise Error("没有 QQ 的密钥：把取到的 16 位密钥写进 data/qq_key.txt，或在 config.toml 的 [chats.qq] 里填 key")
    return raw.encode()


def _derive(kind: str, key: bytes, salt: bytes, iters: int) -> tuple[bytes, bytes]:
    if kind == "sha1":
        enc = hashlib.pbkdf2_hmac("sha1", key, salt, iters, 32)
        return enc, enc
    enc = hashlib.pbkdf2_hmac("sha512", key, salt, iters, 32)
    mac = hashlib.pbkdf2_hmac("sha512", enc, bytes(b ^ 0x3A for b in salt), 2, 32)
    return enc, mac


def _valid(mac: bytes, raw: bytes, number: int, alg: str, reserve: int) -> bool:
    start = SALT if number == 1 else 0
    body_end = PAGE - reserve
    tag = hmac.new(mac, raw[start:body_end + 16] + struct.pack("<I", number),
                   hashlib.sha512 if alg == "sha512" else hashlib.sha1).digest()
    n = 64 if alg == "sha512" else 20
    # 页布局：密文（到 body_end）、16 字节 IV、HMAC 余下部分
    return hmac.compare_digest(tag[:n], raw[body_end + 16:PAGE][:n])


def _page_ok(raw: bytes, enc: bytes, reserve: int) -> bool:
    """解密后用 SQLite 页头做结构检查：合法的页在偏移 0 处是 B-tree 类型字节。"""
    try:
        iv = raw[PAGE - reserve:PAGE - reserve + 16]
        d = Cipher(algorithms.AES(enc), modes.CBC(iv)).decryptor()
        plain = d.update(raw[0:PAGE - reserve]) + d.finalize()
    except ValueError:  # 保留字节数和页大小对不上，这组参数不成立
        return False
    return plain[0] in (0x02, 0x05, 0x0A, 0x0D) and plain[1] == 0 and plain[2] == 0


def _params(key: bytes, body: bytes) -> tuple[str, int, int, bytes]:
    """试出加密参数：用第二页验证（首页的头部被盐覆盖，没法直接看 magic）。"""
    salt = body[:SALT]
    page2 = body[PAGE:2 * PAGE]
    for kind, iters, reserve in PARAMS:
        enc, mac = _derive(kind, key, salt, iters)
        if kind == "sha512" and not _valid(mac, page2, 2, kind, reserve):
            continue
        if _page_ok(page2, enc, reserve):
            return kind, iters, reserve, salt
    raise Error("密钥对不上，或者这个版本的 QQ 换了加密参数")


def _wal(wal: bytes, mac: bytes, alg: str, reserve: int) -> tuple[dict[int, bytes], int]:
    """WAL 里已提交的页。文件是预分配的，旧帧的盐和文件头不一致，遇到就停。"""
    if len(wal) < 32 or struct.unpack(">I", wal[:4])[0] not in (0x377F0682, 0x377F0683):
        return {}, 0
    salts, done, pending, size = wal[16:24], {}, {}, 0
    for pos in range(32, len(wal) - PAGE - 23, PAGE + 24):
        number, commit = struct.unpack(">II", wal[pos:pos + 8])
        raw = wal[pos + 24:pos + 24 + PAGE]
        if wal[pos + 8:pos + 16] != salts or number == 0 or not _valid(mac, raw, number, alg, reserve):
            break
        pending[number] = raw
        if commit:
            done.update(pending)
            pending.clear()
            size = commit
    return done, size


def decrypt(src: Path, dst: Path, key: bytes):
    data = src.read_bytes()
    if len(data) <= HDR + PAGE:
        raise Error(f"{src} 太小，不像有效的消息库")
    body = data[HDR:]
    kind, iters, reserve, salt = _params(key, body)
    enc, mac = _derive(kind, key, salt, iters)
    pages = {i + 1: body[i * PAGE:(i + 1) * PAGE] for i in range(len(body) // PAGE)}
    wal_path = src.with_name(src.name + "-wal")
    newer, size = _wal(wal_path.read_bytes(), mac, kind, reserve) if wal_path.exists() else ({}, 0)
    pages.update(newer)
    total = size or len(pages)
    out = bytearray(MAGIC)
    for number in range(1, total + 1):
        raw = pages.get(number)
        if raw is None or len(raw) < PAGE:
            raise Error(f"{src.name} 缺第 {number} 页，可能 QQ 正在写入，稍后再试")
        start = SALT if number == 1 else 0
        iv = raw[PAGE - reserve:PAGE - reserve + 16]
        d = Cipher(algorithms.AES(enc), modes.CBC(iv)).decryptor()
        plain = d.update(raw[start:PAGE - reserve]) + d.finalize()
        out += plain + b"\x00" * reserve
    tmp = dst.with_suffix(".tmp")
    tmp.write_bytes(bytes(out))
    os.replace(tmp, dst)


def refresh(cfg: Config) -> Path:
    """让 data/qq/<QQ号>/nt_msg.db 跟上 QQ 的实时库，返回解出来的库的路径。"""
    c = cfg.chats.get("qq", {})
    root = Path(c.get("storage") or r"D:\QQchat\Tencent Files")
    dbs = sorted(root.glob("*/nt_qq/nt_db/nt_msg.db"))
    if not dbs:
        raise Error(f"没有在 {root} 下找到 QQ 的消息库")
    src = max(dbs, key=lambda p: p.stat().st_mtime)  # 最近在写的那个就是当前登录的号
    uin = src.parents[2].parent.name
    out = OUT / uin
    out.mkdir(parents=True, exist_ok=True)
    state = out / ".state"
    wal = src.with_name(src.name + "-wal")
    sig = (src.stat().st_mtime, src.stat().st_size,
           wal.stat().st_mtime if wal.exists() else 0, wal.stat().st_size if wal.exists() else 0)
    target = out / "nt_msg.db"
    if not target.exists() or state.read_text() != repr(sig):
        decrypt(src, target, _key(cfg))
        state.write_text(repr(sig))
    return target


# ---------- 消息解析 ----------

def _varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = value = 0
    while i < len(buf):
        b = buf[i]
        value |= (b & 0x7F) << shift
        i += 1
        if not b & 0x80:
            return value, i
        shift += 7
        if shift > 63:
            break
    raise ValueError("varint 越界")


def _field(buf: bytes, want: int) -> bytes | None:
    """取 protobuf 里第一个编号为 want 的字段的原始值（长度型）。"""
    i = 0
    while i < len(buf):
        key, i = _varint(buf, i)
        num, wire = key >> 3, key & 7
        if wire == 0:
            _, i = _varint(buf, i)
        elif wire == 2:
            n, i = _varint(buf, i)
            if num == want:
                return buf[i:i + n]
            i += n
        elif wire == 5:
            i += 4
        elif wire == 1:
            i += 8
        else:
            return None
    return None


def text_of(blob) -> str:
    """从消息正文的 protobuf 里取出文本（字段 40800）。"""
    if not blob:
        return ""
    if isinstance(blob, str):
        return blob
    raw = bytes(blob)
    body = _field(raw, 40800)
    if body is None:
        return ""
    text = body.decode("utf-8", "replace")
    return re.sub(r"<[^>]{1,40}>", "", text).strip()
