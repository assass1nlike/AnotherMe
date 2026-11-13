"""提问机制：把档案里悬而未决的事变成排队的选择题，答过就写回档案。

问题有三个来源：项目档案和服务器档案的“待确认”一节、个人档案还空着的部分、对话里发现
但一时答不上的事。每个问题尽量带一组选项，点选比打字省事；选项由模型按问题生成，个人
档案的种子问题直接写死。答过的记进数据库，并在对应档案里留一条“已确认”。
"""

import json
import re
import sqlite3
from datetime import datetime, timedelta

from . import core, llm
from .config import DATA, Config

DB = DATA / "questions.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS questions(
  id INTEGER PRIMARY KEY, text TEXT NOT NULL, norm TEXT UNIQUE NOT NULL,
  target TEXT DEFAULT '', status TEXT DEFAULT 'open',
  options TEXT DEFAULT '', multi INTEGER DEFAULT 0,
  created TEXT, asked_ts TEXT DEFAULT '', asked_n INTEGER DEFAULT 0,
  answer TEXT DEFAULT '', answered_ts TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS q_status ON questions(status);
"""

# 个人档案空着时的种子问题：(节, 问题, 选项, 是否多选)
SEEDS = [
    ("身份与研究方向", "你现在的主研究领域是什么？", [
        "AI 安全 / 遗忘（machine unlearning）", "图像生成与扩散模型", "AI 科学家 / 自动化科研",
        "物理与 AI 交叉", "强化学习", "其他",
    ], 1),
    ("身份与研究方向", "你现在处在什么阶段？", [
        "本科", "硕士", "博士低年级（1-2 年级）", "博士高年级（3-5 年级）", "博士后", "其他",
    ], 0),
    ("身份与研究方向", "你今年的主要目标是什么？", [
        "完成毕业论文", "投出顶会论文（ICML/NeurIPS/CVPR 等）", "复现并改进别人的工作",
        "探索新方向", "工程与系统建设", "其他",
    ], 0),
    ("身份与研究方向", "除了主线，你还在做哪些方向？", [
        "AI scientist / 科研自动化", "遗忘与安全", "多模态生成", "Agent 与评测",
        "暂时没有副线", "其他",
    ], 1),
    ("身份与研究方向", "你常用的学术平台有哪些？", [
        "GitHub", "arXiv", "Google Scholar", "OpenReview", "Hugging Face", "其他",
    ], 1),
    ("工作习惯", "你一天里效率最高的时段是？", [
        "清晨（6-9 点）", "上午（9-12 点）", "下午（14-18 点）", "晚上（19-24 点）",
        "凌晨（0-4 点）", "不固定",
    ], 0),
    ("工作习惯", "你一般几点开始一天的工作？", [
        "8 点前", "8-10 点", "10-12 点", "12 点后", "不固定",
    ], 0),
    ("工作习惯", "你做一件事多久会开始腻？", [
        "半小时左右", "一到两小时", "半天", "一整天", "很少腻",
    ], 0),
    ("工作习惯", "开始一天工作时你的习惯是？", [
        "先看邮件和消息", "先看昨天的进度", "直接写代码或跑实验", "先列计划再动手",
        "先处理杂事",
    ], 1),
    ("工作习惯", "腻了的时候你一般怎么换？", [
        "换到另一个项目", "换到同一项目的另一件事", "休息一下", "刷会儿手机",
        "去散步或运动",
    ], 1),
    ("工作习惯", "你希望助手在什么时候主动提问？", [
        "开工时", "收工时", "随时，只要不超过一两句", "只在我说可以时", "尽量不要打断",
    ], 0),
    ("近期状态", "最近有没有在赶的截止时间？", [
        "有，两周内", "有，一个月内", "有，更远", "暂时没有",
    ], 0),
    ("近期状态", "最近的主要压力来自？", [
        "论文进度", "实验迟迟不出结果", "方向不确定", "合作与沟通", "生活与作息", "没有明显压力",
    ], 1),
    ("近期状态", "你更希望助手以什么方式帮你？", [
        "多替我规划和提醒", "多帮我整理和记录", "多帮我查资料和读代码",
        "多陪我讨论想法", "少干预，我自己来",
    ], 1),
]

OPTION_RULES = """你在为一个个人工作助手准备选择题。给定若干个关于用户的研究、工作和习惯的问题，为每个问题设计一组选项。
要求：
- 每问 4 到 8 个选项，覆盖常见情况和中间状态，用具体、可区分的说法，不要“其他情况”这种凑数项。
- 选项要短，一般不超过 18 个字。
- 能从选项直接读出用户的选择，不要含糊的“是的”“看情况”。
- 输出 JSON 对象，键是问题编号，值形如 {"options": ["..."], "multi": 0}。multi 为 1 表示这题适合多选。
- 只输出 JSON，不要解释。"""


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


# 服务器档案里的“待确认”全是机器上能查的技术疑点（空间在哪、为什么 0% 利用率），
# 该由助手自己去查，不进问题队列。
# 项目档案的“待确认”里混着研究上的决定，这些要问用户；技术性的词命中就跳过。
MACHINE = ("未采集", "未测体积", "未测", "未列出", "未勘察", "未细分", "体积未测", "内容未",
           "差额", "取错", "什么关系", "工作目录", "属于哪个", "是否真是", "nvidia-smi",
           "GPU 占用", "du ", "df ", "利用率", "显存", "进程", "目录", "缓存", "环境")


def harvest(cfg: Config) -> int:
    """扫描项目档案的“待确认”和空着的个人档案，新问题入库。返回新增条数。"""
    from . import memory
    rows: list[tuple[str, str]] = []
    for p in core.list_projects():
        for q in _bullets(_section(memory.read(p["name"]), "待确认")):
            rows.append((q, f"project:{p['name']}"))
    con = _db()
    added = 0
    for text, target in rows:
        if any(k in text for k in MACHINE):
            continue
        cur = con.execute("INSERT OR IGNORE INTO questions(text, norm, target, created) VALUES(?,?,?,?)",
                          (text, _norm(text), target, core.now()))
        added += cur.rowcount
    prof = core.read_profile()
    if "未建档" in prof:
        for sec, q, opts, multi in SEEDS:
            cur = con.execute(
                "INSERT OR IGNORE INTO questions(text, norm, target, options, multi, created) VALUES(?,?,?,?,?,?)",
                (q, _norm(q), f"profile#undefined#{sec}", json.dumps(opts, ensure_ascii=False), multi, core.now()))
            added += cur.rowcount
    # 服务器来的问题作废：那些该助手自己查
    con.execute("UPDATE questions SET status='gone' WHERE status='open' AND target LIKE 'server:%'")
    # 档案里已经删掉的问题（多半是已经答过并写进正文了）标为 gone，不再问
    live = {_norm(t) for t, _ in rows} | {_norm(q) for _, q, _, _ in SEEDS}
    for r in con.execute("SELECT id, norm FROM questions WHERE status='open'").fetchall():
        if r["norm"] not in live:
            con.execute("UPDATE questions SET status='gone' WHERE id=?", (r["id"],))
    con.commit()
    con.close()
    return added


def design(cfg: Config, rows: list[dict]) -> None:
    """给还没有选项的问题生成选项。"""
    todo = [r for r in rows if not r["options"]]
    if not todo:
        return
    prompt = "\n".join(f"#{r['id']}：{r['text']}" for r in todo[:10])
    try:
        out = llm.complete(cfg.model(cfg.sync_model), OPTION_RULES, prompt, max_tokens=3000)
        data = json.loads(re.sub(r"^```\w*\n|\n```$", "", out.strip()))
    except Exception:
        return
    con = _db()
    for k, v in data.items():
        qid = int(re.sub(r"\D", "", str(k)) or 0)
        opts = v.get("options") if isinstance(v, dict) else v
        if qid and isinstance(opts, list) and opts:
            con.execute("UPDATE questions SET options=?, multi=? WHERE id=?",
                        (json.dumps([str(o) for o in opts], ensure_ascii=False), int(bool(v.get("multi")) if isinstance(v, dict) else 0), qid))
    con.commit()
    con.close()


def _recent_limit(min_gap_hours: int = 20) -> str:
    return (datetime.now() - timedelta(hours=min_gap_hours)).strftime("%Y-%m-%d %H:%M:%S")


def pending(cfg: Config, limit: int = 5, mark: bool = True, options: bool = True) -> list[dict]:
    """取接下来要问的问题。先研究上的决定和个人习惯，服务器琐事垫后。"""
    harvest(cfg)
    con = _db()
    gap = _recent_limit()
    rows = con.execute(
        "SELECT * FROM questions WHERE status='open' AND (asked_ts='' OR asked_ts<?) "
        "ORDER BY asked_n, CASE WHEN target LIKE 'project:%' THEN 0 "
        "WHEN target LIKE 'profile#%' THEN 1 ELSE 2 END, id LIMIT ?", (gap, limit)).fetchall()
    out = [dict(r) for r in rows]
    con.close()
    if options and out:
        design(cfg, out)
        con = _db()
        out = [dict(r) for r in con.execute(
            f"SELECT * FROM questions WHERE id IN ({','.join('?' * len(out))})", [r["id"] for r in out]).fetchall()]
        order = {r["id"]: i for i, r in enumerate(rows)}
        out.sort(key=lambda r: order.get(r["id"], 99))
        con.close()
    if mark and out:
        con = _db()
        ts = core.now()
        for r in out:
            con.execute("UPDATE questions SET asked_ts=?, asked_n=asked_n+1 WHERE id=?", (ts, r["id"]))
        con.commit()
        con.close()
    for r in out:
        r["options"] = json.loads(r["options"]) if r.get("options") else []
    return out


def describe(rows: list[dict]) -> str:
    if not rows:
        return "没有待问的问题。"
    out = []
    for r in rows:
        opts = r.get("options") or []
        tail = "\n" + "；".join(f"{i}. {o}" for i, o in enumerate(opts, 1)) if opts else ""
        out.append(f"#{r['id']}（{r['target'].split(':')[0].split('#')[0]}）{r['text']}{tail}")
    return "\n".join(out)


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
        if bullet not in body:  # 同一个答案问两遍时不要重复写
            body.append(bullet)
        lines = lines[:idx + 1] + [""] + body + [""] + lines[j:]
    text = "\n".join(lines).rstrip() + "\n"
    # 每节的种子问题都答过之后，去掉“未建档”标记
    secs = {sec for sec, *_ in SEEDS}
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
