"""提问机制：把档案里悬而未决的事变成排队的问题，答过就写回档案。

问题有三个来源：项目档案和服务器档案的“待确认”一节、个人档案的空节、助手在对话里发现
但一时答不上的事。答过的记进数据库，并在对应档案里留一条“已确认”，下次勘察或同步时
助手会把它并进正文。
"""

import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from . import core
from .config import DATA, Config

DB = DATA / "questions.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS questions(
  id INTEGER PRIMARY KEY, text TEXT NOT NULL, norm TEXT UNIQUE NOT NULL,
  target TEXT DEFAULT '', status TEXT DEFAULT 'open',
  created TEXT, asked_ts TEXT DEFAULT '', asked_n INTEGER DEFAULT 0,
  answer TEXT DEFAULT '', answered_ts TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS q_status ON questions(status);
"""

# 个人档案还空着时，从这几条问起。target 是 profile 里的节名。
SEEDS = [
    ("身份与研究方向", "你现在的研究方向是什么，处在什么阶段（读博几年级、在做什么课题）？"),
    ("身份与研究方向", "除了主线，还有哪些在做的副线或长期想做的方向？"),
    ("身份与研究方向", "常用的学术身份和平台有哪些（GitHub、邮箱、常投的会议或期刊）？"),
    ("工作习惯", "一天里你通常什么时候效率最高，什么时候容易累？"),
    ("工作习惯", "开始一天工作时你有什么固定的仪式或习惯？"),
    ("工作习惯", "你希望助手在什么时候主动提问，什么时候别打扰？"),
    ("近期状态", "最近有什么长期的压力、盘算或变化（毕业、投稿、合作）？"),
]


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", text).lower()[:200]


def _db() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB)
    con.executescript(SCHEMA)
    con.row_factory = sqlite3.Row
    return con


def _bullets(text: str) -> list[str]:
    """取 markdown 里的一级条目，续行并入上一条。"""
    out: list[str] = []
    for line in text.splitlines():
        if line.startswith("- "):
            out.append(line[2:].strip())
        elif line.startswith("  ") and out and line.strip():
            out[-1] += " " + line.strip()
    return [b for b in out if b]


def _section(text: str, title: str) -> str:
    m = re.search(rf"^## {re.escape(title)}\s*\n(.*?)(?=^## |\Z)", text, re.S | re.M)
    return m.group(1) if m else ""


# 这些说法表明问题能从机器上查到答案，不该拿去问用户，交给勘察脚本补。
# 只匹配技术性的说法；研究内容里的“已停止”“是否重启未定”这类是要用户定的，不能滤掉。
MACHINE = ("未采集", "未测体积", "未测", "未列出", "未勘察", "未细分", "体积未测", "内容未",
           "差额", "取错", "什么关系", "工作目录", "属于哪个", "是否真是")


def harvest(cfg: Config) -> int:
    """扫描各档案的“待确认”和空着的个人档案，新问题入库。返回新增条数。"""
    rows: list[tuple[str, str]] = []
    from . import memory, survey
    for p in core.list_projects():
        for q in _bullets(_section(memory.read(p["name"]), "待确认")):
            rows.append((q, f"project:{p['name']}"))
    for s in cfg.servers:
        for q in _bullets(_section(survey.read(s.name), "待确认")):
            rows.append((q, f"server:{s.name}"))
    prof = core.read_profile()
    if "未建档" in prof:
        for sec, q in SEEDS:
            rows.append((q, f"profile#undefined#{sec}"))
    con = _db()
    added = 0
    for text, target in rows:
        if any(k in text for k in MACHINE):
            continue
        cur = con.execute("INSERT OR IGNORE INTO questions(text, norm, target, created) VALUES(?,?,?,?)",
                          (text, _norm(text), target, core.now()))
        added += cur.rowcount
    # 档案里已经删掉的问题（多半是已经答过并写进正文了）标为 gone，不再问
    live = {_norm(t) for t, _ in rows}
    for r in con.execute("SELECT id, norm FROM questions WHERE status='open'").fetchall():
        if r["norm"] not in live:
            con.execute("UPDATE questions SET status='gone' WHERE id=?", (r["id"],))
    con.commit()
    con.close()
    return added


def _recent_limit(min_gap_hours: int = 20) -> str:
    return (datetime.now() - timedelta(hours=min_gap_hours)).strftime("%Y-%m-%d %H:%M:%S")


def pending(cfg: Config, limit: int = 5, mark: bool = True) -> list[dict]:
    """取接下来要问的问题。新问题优先，问过的至少隔一天再问。"""
    harvest(cfg)
    con = _db()
    gap = _recent_limit()
    # 先问研究方向和个人习惯，服务器上的琐事垫后，那些多半该由勘察脚本自己查
    rows = con.execute(
        "SELECT * FROM questions WHERE status='open' AND (asked_ts='' OR asked_ts<?) "
        "ORDER BY asked_n, CASE WHEN target LIKE 'project:%' THEN 0 "
        "WHEN target LIKE 'profile#%' THEN 1 ELSE 2 END, id LIMIT ?", (gap, limit)).fetchall()
    out = [dict(r) for r in rows]
    if mark and out:
        ts = core.now()
        for r in out:
            con.execute("UPDATE questions SET asked_ts=?, asked_n=asked_n+1 WHERE id=?", (ts, r["id"]))
        con.commit()
    con.close()
    return out


def describe(rows: list[dict]) -> str:
    if not rows:
        return "没有待问的问题。"
    return "\n".join(f"#{r['id']}（{r['target'].split(':')[0].split('#')[0]}）{r['text']}" for r in rows)


def add(text: str, target: str = "") -> int:
    con = _db()
    cur = con.execute("INSERT OR IGNORE INTO questions(text, norm, target, created) VALUES(?,?,?,?)",
                      (text.strip(), _norm(text), target, core.now()))
    rid = cur.lastrowid
    con.commit()
    con.close()
    return rid


def _answer_profile(section: str, question: str, answer: str) -> None:
    prof = core.read_profile()
    lines = prof.splitlines()
    head = f"## {section}"
    idx = next((i for i, l in enumerate(lines) if l.strip() == head), None)
    bullet = f"- {answer.strip()}"
    if idx is None:
        lines += ["", head, "", bullet]
    else:
        j = idx + 1
        while j < len(lines) and not lines[j].startswith("## "):
            j += 1
        body = [l for l in lines[idx + 1:j] if l.strip()]
        body.append(bullet)
        lines = lines[:idx + 1] + [""] + body + [""] + lines[j:]
    text = "\n".join(lines).rstrip() + "\n"
    # 每节的种子问题都答过之后，去掉“未建档”标记
    secs = {sec for sec, _ in SEEDS}
    if "未建档" in text and all(_section(text, s).strip() for s in secs):
        text = text.replace("<!-- 未建档 -->\n", "")
    core.write_profile(text)


def _answer_dossier(target: str, question: str, answer: str) -> str:
    """把答案记到档案里的“已确认”一节；没有这一节就在末尾加一节。"""
    from . import memory, survey
    kind, name = target.split(":", 1)
    read, write = (memory.read, memory.write) if kind == "project" else (survey.read, survey.write)
    text = read(name)
    when = datetime.now().strftime("%Y-%m-%d")
    line = f"- {when}：{question.rstrip('？?')} → {answer.strip()}"
    if re.search(r"(?m)^## 已确认\s*$", text):
        text = re.sub(r"(?m)^## 已确认\s*\n", f"## 已确认\n\n{line}\n", text, count=1)
    else:
        text = text.rstrip() + f"\n\n## 已确认\n\n{line}\n"
    write(name, text)
    return f"已记入 {name} 的“已确认”"


def answer(cfg: Config, qid: int, text: str) -> str:
    con = _db()
    r = con.execute("SELECT * FROM questions WHERE id=?", (qid,)).fetchone()
    if not r:
        con.close()
        raise core.Error(f"没有编号为 {qid} 的问题")
    con.execute("UPDATE questions SET status='answered', answer=?, answered_ts=? WHERE id=?",
                (text.strip(), core.now(), qid))
    con.commit()
    con.close()
    target, question = r["target"], r["text"]
    if target.startswith("profile#undefined#"):
        sec = target.split("#")[-1]
        _answer_profile(sec, question, text)
        return f"已写进个人档案的“{sec}”"
    if target.startswith(("project:", "server:")):
        return _answer_dossier(target, question, text) + "，之后同步时会并进正文"
    add(f"{question}（答案：{text.strip()}）", target)
    return "已记下这条问答，之后整理时会用上"


def stats(cfg: Config) -> str:
    harvest(cfg)
    con = _db()
    n = con.execute("SELECT COUNT(*) FROM questions WHERE status='open'").fetchone()[0]
    con.close()
    unbuilt = "（个人档案还没建档）" if "未建档" in core.read_profile() else ""
    return f"待问 {n} 条{unbuilt}" if n else "没有待问的问题"
