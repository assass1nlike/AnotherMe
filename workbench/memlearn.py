"""记忆整理：把对话里关于用户本人的稳定信息写进个人档案。

不按关键词或句式规则匹配，交给模型判断：这段对话里有没有关于用户的、以后仍然成立的
信息（身份、偏好、习惯、作息、关系、长期目标、做事方式、状态的变化），有就写进个人档案
对应的节，重复或冲突的替换掉；没有就什么都不做。另外把对话里暴露出的、值得追问的事攒进
问题队列。

每轮对话结束后在后台跑，开工时补上漏掉的。已经处理到哪条消息记在 data/memlearn.json。
"""

import json
import re
import threading
from datetime import datetime
from pathlib import Path

from . import ask, core, llm
from .config import DATA, Config

STATE = DATA / "memlearn.json"
CHUNK = 40          # 每次最多交给模型多少条消息
MAX_CHARS = 30_000  # 或多少字符，先到为准
_lock = threading.Lock()

RULES = """你是个人助手的记忆整理层。给一段用户和助手的对话，以及用户档案的现状，判断这段对话里有哪些应该长期记住的东西。

值得记的：用户的身份与处境、研究方向和进展的表述、偏好和口味、工作习惯和作息、与别人的关系、长期目标与顾虑、明显反复出现的状态。判断标准是“过一段时间再看依然成立、并且会影响助手怎么帮用户”。
不值得记的：一次性的任务和安排、助手自己的话、客套、当天具体做了什么、对话里的技术细节和代码。

写法：
- 每条一句话，陈述式，不带“用户说”这类前缀，比如“偏好先把实验跑起来再写代码”。
- 已经有同样或相近的条目时不要重复写；新信息推翻旧条目时，在 replaces 里写旧条目的开头几个字。
- 涉及的节从这四节里选：身份与研究方向、工作习惯、近期状态、历史（被推翻的旧事实加到历史）。
- 不确定要不要记的，宁可不记。

另外，对话里如果有只有用户才知道、值得之后问的事（方向、偏好、打算、对人的关系、状态），写进 questions，每条不超过 30 字，最多两条。机器上查得到的技术问题（磁盘、进程、目录、GPU）不要写进 questions。

只输出 JSON：
{"facts": [{"section": "工作习惯", "text": "…", "replaces": ""}], "questions": ["…"]}
没有可记的内容时输出 {"facts": [], "questions": []}。不要解释。"""

FALLBACK_SECTION = "近期状态"


def _load_last() -> tuple[str, int]:
    """上次处理到的位置。按时间和编号一起比，编号被重用也不会漏。"""
    try:
        d = json.loads(STATE.read_text(encoding="utf-8"))
        return d.get("last_ts", ""), int(d.get("last_id", 0))
    except Exception:
        return "", 0


def _save_last(ts: str, mid: int) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps({"last_ts": ts, "last_id": mid}), encoding="utf-8")


def _section(text: str, title: str) -> str:
    m = re.search(rf"^## {re.escape(title)}\s*\n(.*?)(?=^## |\Z)", text, re.S | re.M)
    return m.group(1) if m else ""


def _append(lines: list[str], sect: str, bullet: str) -> list[str]:
    idx = next((i for i, l in enumerate(lines) if l.strip() == f"## {sect}"), None)
    if idx is None:
        return lines + ["", f"## {sect}", "", bullet]
    j = idx + 1
    while j < len(lines) and not lines[j].startswith("## "):
        j += 1
    body = [l for l in lines[idx + 1:j] if l.strip()] + [bullet]
    return lines[:idx + 1] + [""] + body + [""] + lines[j:]


def _apply(profile: str, facts: list[dict]) -> str:
    lines = profile.splitlines()
    today = datetime.now().strftime("%Y-%m-%d")
    for f in facts:
        sec_name = f.get("section") or FALLBACK_SECTION
        text = (f.get("text") or "").strip().rstrip("。")
        if not text:
            continue
        if not re.search(rf"(?m)^## {re.escape(sec_name)}\s*$", profile):
            sec_name = FALLBACK_SECTION
            if not re.search(rf"(?m)^## {re.escape(sec_name)}\s*$", profile):
                sec_name = "近期状态"
        # 被推翻的旧条目移进“历史”，不直接删
        old = (f.get("replaces") or "").strip()
        if old:
            gone = [l for l in lines if l.startswith("- ") and old in l]
            lines = [l for l in lines if l not in gone]
            for g in gone:
                lines = _append(lines, "历史", f"- {today}：{g[2:]}（已过时）")
        idx = next((i for i, l in enumerate(lines) if l.strip() == f"## {sec_name}"), None)
        if idx is None:
            lines += ["", f"## {sec_name}", ""]
            idx = len(lines) - 2
        j = idx + 1
        while j < len(lines) and not lines[j].startswith("## "):
            j += 1
        body = [l for l in lines[idx + 1:j] if l.strip()]
        if any(text in b for b in body):
            continue
        body.append(f"- {text}")
        lines = lines[:idx + 1] + [""] + body + [""] + lines[j:]
    text = "\n".join(lines).rstrip() + "\n"
    if "未建档" in text and all(_section(text, s).strip() for s in ("身份与研究方向", "工作习惯", "近期状态")):
        text = text.replace("<!-- 未建档 -->\n", "")
    return text


def _one(cfg: Config, rows: list[dict]) -> None:
    profile = core.read_profile()
    dialogue = "\n".join(f"[{r['role']}] {r['content']}" for r in rows)
    prompt = f"用户档案的现状：\n\n{profile}\n\n---\n\n对话：\n\n{dialogue}\n\n---\n\n按规则输出 JSON。"
    out = llm.complete(cfg.model(cfg.sync_model), RULES, prompt, max_tokens=1500)
    out = re.sub(r"^```\w*\n|\n```$", "", out.strip())
    try:
        data = json.loads(out)
    except ValueError:
        return
    facts = [f for f in data.get("facts", []) if isinstance(f, dict)]
    if facts:
        core.write_profile(_apply(profile, facts))
    for q in data.get("questions", [])[:2]:
        if isinstance(q, str) and q.strip():
            ask.add(q.strip(), "profile#undefined#近期状态")


def catch_up(cfg: Config) -> str:
    """把上次处理后新增的对话消化进个人档案。"""
    if not _lock.acquire(blocking=False):
        return "正在整理"
    try:
        last_ts, last_id = _load_last()
        rows = [m for m in core.messages(limit=2000)
                if (m["ts"], m["id"]) > (last_ts, last_id) and m["role"] in ("user", "assistant")]
        if not rows:
            return "没有新对话"
        n = 0
        while rows:
            batch, size = [], 0
            while rows and len(batch) < CHUNK and size < MAX_CHARS:
                r = rows.pop(0)
                batch.append(r)
                size += len(r["content"])
            _one(cfg, batch)
            n += 1
            _save_last(batch[-1]["ts"], max(r["id"] for r in batch))
        _pending.clear()
        return f"整理完成，{n} 段"
    finally:
        _lock.release()


_pending = threading.Event()


def note(cfg: Config, **_):
    """对话有更新时记一笔，真正整理放到退出时。"""
    _pending.set()


def finish(cfg: Config, timeout: float = 180) -> str:
    """退出前把没整理的对话整理掉。超时就不等了，下次启动接着补。"""
    if not (_pending.is_set() or has_new()):
        return "没有新对话"
    box: list[str] = []
    th = threading.Thread(target=lambda: box.append(catch_up(cfg)), daemon=True)
    th.start()
    th.join(timeout)
    if th.is_alive():
        return "整理还没完成，下次启动时接着来"
    return box[0] if box else "整理结束"


def has_new() -> bool:
    """上次整理之后有没有新的对话。看库里的消息，不依赖进程内的标记，服务重启过也不会漏。"""
    last_ts, last_id = _load_last()
    rows = core.messages(limit=5)
    return any((m["ts"], m["id"]) > (last_ts, last_id) and m["role"] in ("user", "assistant") for m in rows)


def pending() -> bool:
    return _pending.is_set()


def clear_pending():
    _pending.clear()
