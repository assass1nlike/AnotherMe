"""本机上的项目：和 remote.py 提供同一组只读操作，供项目档案使用。

项目表里 server 留空或写成 local 就表示在本地。这里在本机直接跑 git、读文件，
不经过 ssh。
"""

import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from .config import Config

NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def is_local(server: str | None) -> bool:
    return not server or server.strip().lower() in ("local", "本机", ".")


def _run(path: str, args: list[str], timeout: int = 60) -> str:
    try:
        p = subprocess.run(["git", "-C", path] + args, capture_output=True, timeout=timeout,
                           creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"git 出错：{e}")
    return p.stdout.decode("utf-8", "replace")


def head_commit(cfg: Config, path: str) -> str:
    return _run(path, ["rev-parse", "HEAD"]).strip()


def has_commit(cfg: Config, path: str, commit: str) -> bool:
    return _run(path, ["cat-file", "-t", commit]).strip() == "commit"


def read_whole(cfg: Config, path: str) -> str:
    p = Path(path)
    if p.is_dir():
        p = p / "exps.md"
    try:
        return p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def overview(cfg: Config, path: str) -> str:
    """首次建档用：目录、说明文档开头、完整的提交历史。"""
    root = Path(path)
    lines = ["## 顶层目录"]
    try:
        lines += [x.name + ("/" if x.is_dir() else "") for x in sorted(root.iterdir())[:60]]
    except OSError as e:
        lines.append(f"读不了：{e}")
    for name in ("README.md", "AGENTS.md", "CLAUDE.md"):
        f = root / name
        if f.exists():
            lines += ["", f"## {name}（开头）"]
            lines += f.read_text(encoding="utf-8", errors="replace").splitlines()[:120]
    lines += ["", "## 提交历史（新到旧）"]
    # 本机项目常是大仓库里的一个子目录，只看这个目录下的提交
    lines += _run(path, ["log", "--format=%h %ci %s", "-n", "300", "--", "."]).splitlines()
    return "\n".join(lines)


def changes_since(cfg: Config, path: str, commit: str) -> str:
    log = _run(path, ["log", f"{commit}..HEAD", "--format=%h %ci %s", "-n", "200", "--", "."])
    stat = _run(path, ["diff", "--stat=160", commit, "--", ".", ":(exclude)exps.md"])
    return f"## 新提交\n{log}\n## 改动文件统计\n{stat}"


def codex_dialogue(cfg: Config, path: str, since: float = 0, words: list[str] | None = None) -> list[dict]:
    """本机 Codex 会话里、在项目目录下开的那些，只取用户和 Codex 的正式对话。

    这里不重写提取逻辑，交给和服务器同一份 codex_extract.py 在本机跑。
    """
    script = (Path(__file__).parent / "codex_extract.py").read_bytes()
    try:
        p = subprocess.run([sys.executable, "-", path, str(int(since))] + (words or []),
                           input=script, capture_output=True, timeout=600, creationflags=NO_WINDOW)
    except (OSError, subprocess.TimeoutExpired):
        return []
    rows = []
    for line in p.stdout.decode("utf-8", "replace").splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            pass
    for r in rows:
        r["ts"] = datetime.fromisoformat(r["ts"].replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")
    return rows
