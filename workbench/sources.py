"""本机文件的只读访问：列目录、读文件、按文本搜索。

出于安全考虑，私钥、cookie、各种服务凭据不进模型上下文，读取时直接拒绝（见 DENY）。
"""

import fnmatch
import os
import re
import subprocess
from pathlib import Path

MAX_READ = 60_000      # 单次读取返回的字符数上限
MAX_MATCHES = 80
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".next",
             "site-packages", "Cache", "cache", "GPUCache", "Code Cache", ".cache"}

# 这些是凭据或密钥文件，读进来会被发到模型接口，默认一律拒绝
DENY = ["**/id_rsa", "**/id_ed25519", "**/id_ecdsa", "**/*.pem", "**/*.key", "**/*.p12", "**/*.pfx",
        "**/.env", "**/.env.*", "**/account_keys.json", "**/config.toml", "**/webui.json",
        "**/onebot11_*.json", "**/passkey.json", "**/.credentials.json", "**/Cookies",
        "**/Login Data", "**/Local State", "**/key_info.db"]


class Denied(Exception):
    pass


def _denied(p: str) -> bool:
    norm = p.replace("\\", "/")
    return any(fnmatch.fnmatch(norm, pat.replace("**/", "*")) or fnmatch.fnmatch(norm, pat) for pat in DENY)


def _check(path: str) -> Path:
    p = Path(os.path.expandvars(os.path.expanduser(path))).resolve()
    if not p.exists():
        raise FileNotFoundError(f"没有这个路径：{path}")
    if _denied(str(p)):
        raise Denied(f"{p} 是凭据文件，不读取")
    return p


def list_dir(path: str, max_items: int = 200) -> str:
    p = _check(path)
    if p.is_file():
        return f"{p} 是文件，{p.stat().st_size} 字节"
    lines = []
    for child in sorted(p.iterdir(), key=lambda x: (x.is_file(), x.name.lower()))[:max_items]:
        if child.name in SKIP_DIRS:
            continue
        try:
            if child.is_dir():
                lines.append(f"{child.name}/")
            else:
                lines.append(f"{child.name}\t{child.stat().st_size}")
        except OSError:
            continue
    more = "（还有更多，未列出）" if len(lines) >= max_items else ""
    return f"{p}\n" + "\n".join(lines) + more


def read(path: str, start_line: int = 1, lines: int = 200) -> str:
    p = _check(path)
    if p.is_dir():
        raise IsADirectoryError(f"{p} 是目录，先用 local_list 看内容")
    if p.stat().st_size > 20_000_000:
        raise ValueError(f"{p} 超过 20 MB，请用 local_search 定位后按行读")
    text = p.read_text(encoding="utf-8", errors="replace")
    all_lines = text.splitlines()
    begin = max(0, int(start_line) - 1)
    chunk = all_lines[begin:begin + int(lines)]
    body = "\n".join(f"{begin + i + 1:>5}\t{line}" for i, line in enumerate(chunk))
    if len(body) > MAX_READ:
        body = body[:MAX_READ] + "\n……（截断）"
    tail = f"\n（共 {len(all_lines)} 行）" if begin + len(chunk) < len(all_lines) else ""
    return body + tail


def _rg() -> str | None:
    from shutil import which
    return which("rg")


def search(pattern: str, path: str = "", glob: str = "", max_matches: int = MAX_MATCHES) -> str:
    """按正则在一棵树里搜文本，返回 文件:行号:内容。优先用 ripgrep，没有就用 Python。"""
    root = _check(path or "C:/Users")
    root_s = str(root)
    rg = _rg()
    if rg:
        cmd = [rg, "--line-number", "--no-heading", "--color", "never", "-m", "3", "-g", "!*.pyc",
               "-g", "!*.exe", "-g", "!*.dll", "-g", "!*.db", "-g", "!*.png", "-g", "!*.jpg"]
        if glob:
            cmd += ["-g", glob]
        cmd += [pattern, root_s]
        try:
            out = subprocess.run(cmd, capture_output=True, timeout=60).stdout.decode("utf-8", "replace")
        except subprocess.TimeoutExpired:
            return "搜索超时，请缩小范围"
        lines = [l for l in out.splitlines() if l.strip()][:max_matches]
        return "\n".join(lines) or "没有匹配"
    # 兜底：纯 Python 遍历
    try:
        rx = re.compile(pattern)
    except re.error as e:
        raise ValueError(f"正则不合法：{e}")
    hits = []
    for dirpath, dirnames, filenames in os.walk(root_s):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for name in filenames:
            if _denied(str(Path(dirpath) / name)):
                continue
            if glob and not fnmatch.fnmatch(name, glob):
                continue
            fp = Path(dirpath) / name
            try:
                if fp.stat().st_size > 5_000_000:
                    continue
                for i, line in enumerate(fp.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                    if rx.search(line):
                        hits.append(f"{fp}:{i}:{line[:300]}")
                        break
            except OSError:
                continue
            if len(hits) >= max_matches:
                return "\n".join(hits) + "\n（达到上限，可能还有更多）"
    return "\n".join(hits) or "没有匹配"
