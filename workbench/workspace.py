"""用户本机工作目录的布局，以及 research/ 下各科研项目的索引。

布局说明由用户自己维护（workdir-arrangement.md），这里每次直接读原文，不另抄一份。
research/ 下每个子文件夹（others/ 除外）是一个科研项目，核心文档是 determined.md，
文末按约定写着服务器和路径；others/ideas/ 下是还在尝试的项目，结构相同。
"""

import re
from datetime import datetime
from pathlib import Path

from .config import Config

DEFAULT_ROOT = Path.home() / "research"  # 只在 config 没设 root 时用
LAYOUT = "workdir-arrangement.md"
SERVER_PATH = re.compile(r"([a-zA-Z0-9_-]+)?[^`\n]{0,12}`?(/data\d?/[a-z_][a-z0-9_]*/[\w.\-/]+)")


def root(cfg: Config) -> Path:
    return Path(cfg.workspace.get("root") or DEFAULT_ROOT)


def layout_text(cfg: Config) -> str:
    p = Path(cfg.workspace.get("layout") or LAYOUT)
    if not p.is_absolute():  # 相对路径按工作目录算
        p = root(cfg) / p
    try:
        return p.read_text(encoding="utf-8")
    except OSError:
        return ""


def _summary(text: str) -> str:
    """determined.md 的概要：优先取 Method / Experiments 节的第一段，没有就取全文第一段。"""
    for head in ("Method", "Experiments"):
        m = re.search(r"(?m)^#\s*" + head + r"\s*$\n(.*?)(?=^#\s|\Z)", text, re.S)
        if m and m.group(1).strip():
            text = m.group(1)
            break
    for para in re.split(r"\n\s*\n", text):
        s = para.strip()
        if not s or s == "[TOC]" or s.startswith("#"):
            continue
        s = re.sub(r"^#+.*\n", "", s).strip().strip("=").strip()
        if s:
            return re.sub(r"\s+", " ", s)[:120]
    return ""


def research(cfg: Config) -> list[dict]:
    """research/ 下的项目：名字、阶段、determined.md 的大小和更新时间、提到的服务器路径。"""
    base = root(cfg) / "research"
    dirs = [(d, "在做") for d in sorted(base.iterdir()) if d.is_dir() and not d.name.startswith(".") and d.name != "others"]
    ideas = base / "others" / "ideas"
    if ideas.is_dir():
        dirs += [(d, "尝试中") for d in sorted(ideas.iterdir()) if d.is_dir() and not d.name.startswith(".")]
    out = []
    for d, stage in dirs:
        f = d / "determined.md"
        text = f.read_text(encoding="utf-8", errors="replace") if f.exists() else ""
        paths = []
        for m in SERVER_PATH.finditer(text):
            item = (m.group(1) or "") + ":" + m.group(2) if m.group(1) else m.group(2)
            if item not in paths:
                paths.append(item)
        out.append({"name": d.name, "dir": str(d), "stage": stage, "doc": str(f) if f.exists() else "",
                    "chars": len(text), "summary": _summary(text),
                    "updated": datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d") if f.exists() else "",
                    "paths": paths[:3]})
    return out


def doc_for(cfg: Config, project: dict) -> str:
    """登记项目对应的 determined.md：先看项目表里写明的 docs，再按同名或服务器路径匹配。"""
    if project.get("docs"):
        return project["docs"]
    items = research(cfg)
    for r in items:
        if r["doc"] and r["name"].lower() == project["name"].lower():
            return r["doc"]
    for r in items:
        if r["doc"] and project.get("path") and any(project["path"].rstrip("/") in p for p in r["paths"]):
            return r["doc"]
    return ""


def brief(cfg: Config, registered: set[str]) -> str:
    """给提示词用的 research 索引，每个项目一行。"""
    lines = []
    for r in research(cfg):
        mark = "（已建项目档案）" if r["name"] in registered else ""
        where = f"，代码在 {'、'.join(r['paths'])}" if r["paths"] else ""
        doc = f"determined.md {r['chars']} 字，{r['updated']} 改" if r["doc"] else "没有 determined.md"
        lines.append(f"- {r['name']}［{r['stage']}］{mark}：{doc}{where}。{r['summary']}")
    return "\n".join(lines)
