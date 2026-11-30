"""项目档案：每个项目一份 markdown，记录助手对这个项目的认识。

三个来源更新它：首次建档时通读服务器上的说明文档、提交历史、exps.md 和用户与 Codex 的对话；之后每次同步只读新增的提交、
exps.md 的改动和新的 Codex 对话；收工时从当天的对话和切换记录里沉淀。每次改写前把旧版本存进 .history，可以回退。
"""

import difflib
import json
import re
import threading
from datetime import datetime
from pathlib import Path

from . import core, llm, localrepo, remote
from .config import Config

CHUNK = 60_000  # 每次交给模型的材料字符数上限
CODEX_CHUNK = 100_000  # Codex 对话信息密度低一些，每段可以长一些

TEMPLATE = """# {name}

## 一句话

## 研究问题与假设

## 方法

## 目前的结论

## 正在跑的实验

## 卡点与待解决

## 决策记录

## 下一步

## 待确认

## 历史
"""

RULES = """你在维护一个科研项目的档案。档案是“第二个我”对这个项目的全部认识：之后用户每次开工、切换、做决定，助手都靠它了解项目，所以要具体到能直接指导下一步工作，而不是泛泛的概括。

各节的写法：
- 一句话：项目在做什么，现在处于哪个阶段。
- 研究问题与假设：要回答的问题、核心假设、和已有工作的区别。
- 方法：方法的关键设计、用到的模型和数据集、关键超参。
- 目前的结论：已经得到的实验结果和结论，带关键数字。每条注明出处，如（exps.md「某节标题」）、（commit a1b2c3d）、（2026-11-03 对话）。
- 正在跑的实验：在哪台机器、哪个目录或 tmux 会话、什么时候开始、预期产出。
- 卡点与待解决：没解决的问题、可疑的结果、已知 bug。
- 决策记录：日期、决定、理由。
- 下一步：具体到能直接动手的动作。
- 待确认：材料暗示研究问题、假设或方法可能要改，但还没定下来的事。
- 历史：被推翻或过时的内容，注明日期和被什么取代。

规则：
- 只写材料里有的，不推测，不编数字。
- 保留档案里已有的内容，除非新材料表明它过时了；过时的内容移到“历史”，不要直接删。
- 全文控制在 4000 字以内。超了就压缩较旧、较次要的内容，先压缩“历史”。
- 材料以 git diff 形式给出时，“+”开头的行是新增，“-”开头的行是删除。
- 材料是 determined.md 时：这是用户自己写、自己读的项目核心文档（故事骨架、方法、实验、想法），研究问题、方法、故事以它为准；和 exps.md 或 Codex 对话冲突时，以 determined.md 为用户的当前认识，把冲突写进“待确认”。出处写成（determined.md「节名」）。
- 材料是项目主会话（用户在桌面端 pin 的 Claude Code 会话）时：这是用户推进这个项目的主要场所，用户的话是决定、要求和判断，会话的话是进展汇报和结论。进展、正在跑的实验、卡点、下一步优先以它的最新内容为准。出处写成（主会话 2026-11-28）。
- 材料是用户与 Codex（在服务器上帮用户写代码、跑实验的编程助手）的对话时：用户的话反映意图、要求和决定，是决策记录和下一步的重要来源；Codex 的话是它的汇报，可能有误，数字优先以 exps.md 为准。出处写成（Codex 对话 2026-10-16）。Codex 的执行细节（改了哪个文件、修了什么小 bug）一般不用记，除非影响结论或后续工作。
- 修改一节时，没受新材料影响的条目保留原文，不要换说法、调格式。
- 输出格式：只输出需要修改的节，每节以“## 节名”开头，后面是该节修改后的完整内容。没有变化的节不要输出，程序会原样保留。节名必须是档案里已有的。没有任何需要修改的内容时，只输出“无变化”。不要任何解释。"""

CONSOLIDATE_RULES = RULES + """

这次的材料是用户今天和助手的对话及切换记录。额外规则：
- 不要改“一句话”“研究问题与假设”“方法”三节。如果对话表明它们需要改，把建议写进“待确认”。
- 只提取和这个项目有关的信息，比如结果、发现、决定、卡点、想法、下一步。和项目无关的闲聊忽略。
- 对话里没有这个项目的新信息时，只输出“无变化”。"""

_locks: dict[str, threading.Lock] = {}
jobs: dict[str, dict] = {}  # 项目名 -> {"state": running|done|error, "kind", "msg", "ts"}


def rename(old: str, new: str):
    """项目改名：档案、历史和缓存一起改名。"""
    import shutil
    core.rename_project(old, new)
    moves = [(path(old), path(new)), (_dir() / ".history" / _safe(old), _dir() / ".history" / _safe(new))]
    for kind in ("", "determined"):
        moves.append((_exps_cache(old, kind), _exps_cache(new, kind)))
    for a, b in moves:
        if a.exists() and not b.exists():
            shutil.move(str(a), str(b))
    text = read(new)
    write(new, re.sub(r"^# .*$", f"# {new}", text, count=1, flags=re.M))


def remove(name: str):
    """删掉项目和它的档案、缓存；档案的历史版本留在 .history 里。"""
    core.delete_project(name)
    for f in (path(name), _exps_cache(name), _exps_cache(name, "determined")):
        if f.exists():
            f.unlink()


def section_present(text: str, title: str) -> bool:
    """这一节有没有实际内容（去掉 HTML 注释和空行后）。"""
    body = re.sub(r"<!--.*?-->", "", section_text(text, title))
    return bool(body.strip())


def section_text(text: str, title: str) -> str:
    m = re.search(r"^## " + re.escape(title) + r"\s*\n(.*?)(?=^## |\Z)", text, re.S | re.M)
    return m.group(1) if m else ""


def mentioned_projects(profile: str) -> list[str]:
    """个人档案“在管理的项目”一节里列的名字。"""
    out = []
    for line in section_text(profile, "在管理的项目").splitlines():
        if line[:1] not in ("-", "*"):  # 缩进的子条目是同一个项目下的研究线，不算项目
            continue
        s = line.strip()
        if s.startswith(("- ", "* ")):
            name = re.split(r"（|\(|，|,|：|:", s[2:].strip())[0].strip()
            if name:
                out.append(name)
    return out


def index() -> list[dict]:
    """所有项目档案的概况：名字、一句话、同步时间、字数。"""
    out = []
    for p in core.list_projects():
        text = read(p["name"])
        out.append({"name": p["name"], "server": p["server"], "path": p["path"],
                    "one": section(p["name"], "一句话"), "synced": p["synced_ts"],
                    "commit": p["synced_commit"], "chars": len(text)})
    return out


def _safe(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "_", name)


def _dir():
    return core.DATA / "projects"


def path(name: str):
    return _dir() / f"{_safe(name)}.md"


def read(name: str) -> str:
    p = path(name)
    return p.read_text(encoding="utf-8") if p.exists() else TEMPLATE.format(name=name)


def write(name: str, content: str):
    _dir().mkdir(parents=True, exist_ok=True)
    p = path(name)
    if p.exists():
        hist = _dir() / ".history" / _safe(name)
        hist.mkdir(parents=True, exist_ok=True)
        (hist / f"{datetime.now():%Y%m%d-%H%M%S}.md").write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
    p.write_text(content.strip() + "\n", encoding="utf-8")


def section(name: str, title: str) -> str:
    m = re.search(rf"^## {re.escape(title)}\s*\n(.*?)(?=^## |\Z)", read(name), re.S | re.M)
    return m.group(1).strip() if m else ""


def _chunks(text: str, size: int = CHUNK, boundary: str = r"(?m)^(?=#{1,3} )") -> list[str]:
    """在 boundary 处切块（默认是 markdown 标题），每块不超过 size 字符。"""
    out, cur = [], ""
    for part in re.split(boundary, text):
        while len(part) > size:
            if cur:
                out.append(cur); cur = ""
            out.append(part[:size]); part = part[size:]
        if len(cur) + len(part) > size:
            out.append(cur); cur = ""
        cur += part
    if cur.strip():
        out.append(cur)
    return out


def _split(text: str) -> tuple[str, list[list[str]]]:
    """把档案拆成开头部分和 [节名, 内容] 列表。

    模型有时会在节前面加一段解释，或者把节放进代码块，这里都能认出来。
    """
    text = re.sub(r"^```\w*\n|\n```$", "", text.strip())
    # 模型有时按 JSON 返回：{"sections": [{"name": ..., "content": ...}]}
    if text.lstrip().startswith(("{", "[")):
        try:
            data = json.loads(text)
            if isinstance(data, dict) and not any(k in data for k in ("sections", "content", "body")):
                # {"一句话": "...", "方法": "..."} 这种按节名做键的形式
                data = [{"name": k, "content": v} for k, v in data.items()]
            raw = data.get("sections") if isinstance(data, dict) else data
            secs = [{"name": s.get("name") or s.get("title") or "", "content": s.get("content") or s.get("body") or ""}
                    for s in raw if isinstance(s, dict)]
            out = [[str(s["name"]).strip(), str(s["content"])] for s in secs if str(s["name"]).strip()]
            if out:
                return "", out
        except (ValueError, AttributeError, TypeError):
            pass
    marks = list(re.finditer(r"(?m)^#{1,4}\s*(.+?)\s*$", text))
    if not marks:
        return text, []
    head = text[:marks[0].start()]
    secs = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        secs.append([m.group(1).strip(), text[m.end():end]])
    return head, secs


def _update(cfg: Config, name: str, dossier: str, material: str, source: str, rules: str = RULES) -> str:
    """让模型只给出要改的节，再合并回档案，没提到的节保持原文。"""
    prompt = (f"当前档案：\n\n{dossier}\n\n---\n\n新材料（{source}）：\n\n{material}\n\n---\n\n"
              "按规则只输出需要修改的节。")
    out = llm.complete(cfg.model(cfg.sync_model), rules, prompt)
    out = re.sub(r"^```\w*\n|\n```$", "", out.strip())
    if out.strip() == "无变化":
        return dossier
    head, secs = _split(dossier)
    index = {sec[0]: sec for sec in secs}
    applied = 0
    for title, body in _split(out)[1]:
        if title in index:
            index[title][1] = body
            applied += 1
    if not applied:
        # 某一段模型没按格式给出节（常见于“这段没新东西”却没说“无变化”）。
        # 当这段没有变化继续往下走，不要让整次建档因为一段而失败。
        return dossier
    # 统一空行格式，避免每次合并都产生只有空行的改动
    return head.strip() + "\n\n" + "".join(f"## {t}\n\n{b.strip()}\n\n" if b.strip() else f"## {t}\n\n" for t, b in secs)


def _progress(name: str, msg: str):
    jobs[name] = {**jobs.get(name, {}), "msg": msg}


def _dialogue(rows: list[dict]) -> str:
    # 每条消息前空一行，切块时按消息边界切
    return "".join(f"\n\n[{r['ts']} {'用户' if r['role'] == 'user' else 'Codex'}] {r['text']}" for r in rows).strip()


def _read_codex(cfg: Config, name: str, p: dict, dossier: str, since: float) -> tuple[str, int]:
    """把上次同步以来、在这个项目目录里的 Codex 对话按时间顺序读进档案。"""
    if not cfg.codex:
        return dossier, 0
    _progress(name, "提取 Codex 对话记录")
    rows = _api(cfg, p["server"]).codex_dialogue(cfg, p["path"], since)
    chunks = _chunks(_dialogue(rows), CODEX_CHUNK, r"\n\n(?=\[\d{4}-\d\d-\d\d \d\d:\d\d (?:用户|Codex)\])")
    for i, ch in enumerate(chunks, 1):
        _progress(name, f"通读 Codex 对话，第 {i}/{len(chunks)} 段")
        dossier = _update(cfg, name, dossier, ch, f"用户与 Codex 的对话记录，第 {i}/{len(chunks)} 段，按时间顺序")
        write(name, dossier)
    return dossier, len(rows)


def _read_pinned(cfg: Config, name: str, p: dict, dossier: str, since: str) -> tuple[str, int]:
    """把用户在桌面端 pin 的这个项目主会话里、上次同步以来的对话读进档案。"""
    from . import ccsessions
    sess = [s for s in ccsessions.pinned(cfg) if ccsessions.project_of(cfg, s, [p]) == p["name"]]
    marker = _exps_cache(name, "pinned")
    if not marker.exists():
        since = ""  # 第一次关联主会话：读它当前这一段的全部对话（更早被压缩的部分，开头有摘要）
    rows = []
    for s in sess:
        rows += [t for t in ccsessions.turns(cfg, s) if t["ts"] >= since]
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(" ".join(s["cli"] for s in sess), encoding="utf-8")
    if not rows:
        return dossier, 0
    rows.sort(key=lambda t: t["ts"])
    text = "".join("\n\n[" + t["ts"] + " " + ("用户" if t["role"] == "user" else "会话") + "] " + t["text"]
                   for t in rows).strip()
    chunks = _chunks(text, CODEX_CHUNK, r"\n\n(?=\[\d{4}-\d\d-\d\d \d\d:\d\d (?:用户|会话)\])")
    for i, ch in enumerate(chunks, 1):
        _progress(name, f"通读主会话，第 {i}/{len(chunks)} 段")
        dossier = _update(cfg, name, dossier, ch,
                          f"用户在桌面端 pin 的项目主会话（用户和 Claude Code 的对话），第 {i}/{len(chunks)} 段，按时间顺序")
        write(name, dossier)
    return dossier, len(rows)


def _exps_cache(name: str, kind: str = ""):
    return _dir() / ".exps" / f"{_safe(name)}{'.' + kind if kind else ''}.md"


def _save_exps(name: str, text: str, kind: str = ""):
    _exps_cache(name, kind).parent.mkdir(parents=True, exist_ok=True)
    _exps_cache(name, kind).write_text(text, encoding="utf-8")


def _determined(cfg: Config, p: dict) -> tuple[str, str]:
    """项目对应的 determined.md：（路径，全文）。一个仓库下有几条研究线时可以对应多份，用分号隔开。"""
    from . import workspace
    paths = [x.strip() for x in workspace.doc_for(cfg, p).split(";") if x.strip()]
    texts = []
    for path in paths:
        try:
            body = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        head = f"# 《{Path(path).parent.name}/determined.md》\n\n"
        texts.append(body if len(paths) == 1 else head + body)
    return "；".join(paths), "\n\n".join(texts)


def _exps_diff(name: str, text: str, kind: str = "") -> str:
    """和上次读到的 exps.md 比较，只返回新的改动。不依赖 git，未提交的改动也只会被读一次。"""
    cache = _exps_cache(name, kind)
    if not cache.exists():  # 早于这个缓存机制建的档案：当作已读过，从现在开始比对
        return ""
    old = cache.read_text(encoding="utf-8")
    if old == text:
        return ""
    lines = difflib.unified_diff(old.splitlines(), text.splitlines(), "上次读到的 exps.md", "现在的 exps.md",
                                 lineterm="", n=2)
    return "\n".join(lines)


class _RemoteCtx:
    """把 remote 的函数绑定到一台服务器，签名和 localrepo 一致。"""

    def __init__(self, cfg: Config, server: str):
        self.cfg, self.server = cfg, server

    def head_commit(self, cfg, path):
        return remote.head_commit(self.cfg, self.server, path)

    def has_commit(self, cfg, path, commit):
        return remote.has_commit(self.cfg, self.server, path, commit)

    def overview(self, cfg, path):
        return remote.overview(self.cfg, self.server, path)

    def read_whole(self, cfg, path):
        return remote.read_whole(self.cfg, self.server, path)

    def changes_since(self, cfg, path, commit):
        return remote.changes_since(self.cfg, self.server, path, commit)

    def codex_dialogue(self, cfg, path, since=0, words=None):
        return remote.codex_dialogue(self.cfg, self.server, path, since, words)


def _api(cfg: Config, server: str | None):
    """服务器上的项目走 ssh，本机的项目直接读写。两边签名一致。"""
    return localrepo if localrepo.is_local(server) else _RemoteCtx(cfg, server)


def build(cfg: Config, name: str):
    """首次建档：通读说明文档、提交历史、整份 exps.md 和全部 Codex 对话。"""
    p = core.get_project(name)
    if not p["path"]:
        raise core.Error(f"项目 {name} 没有设置路径")
    r = _api(cfg, p["server"])
    started = core.now()
    commit = r.head_commit(cfg, p["path"])
    dossier = read(name)
    _progress(name, "读取说明文档和提交历史")
    dossier = _update(cfg, name, dossier, r.overview(cfg, p["path"]), "项目目录、说明文档和提交历史")
    write(name, dossier)
    doc_path, doc = _determined(cfg, p)
    if doc.strip():
        parts = _chunks(doc)
        for i, ch in enumerate(parts, 1):
            _progress(name, f"通读 determined.md，第 {i}/{len(parts)} 段")
            dossier = _update(cfg, name, dossier, ch, f"用户写的 determined.md 第 {i}/{len(parts)} 段（{doc_path}）")
            write(name, dossier)
        _save_exps(name, doc, "determined")
    exps = r.read_whole(cfg, p["path"] + ("" if localrepo.is_local(p["server"]) else "/exps.md"))
    chunks = _chunks(exps)
    for i, ch in enumerate(chunks, 1):
        _progress(name, f"通读 exps.md，第 {i}/{len(chunks)} 段")
        dossier = _update(cfg, name, dossier, ch, f"exps.md 第 {i}/{len(chunks)} 段，按时间顺序")
        write(name, dossier)
    _save_exps(name, exps)
    dossier, n = _read_codex(cfg, name, p, dossier, 0)
    dossier, m = _read_pinned(cfg, name, p, dossier, "")
    core.mark_synced(name, commit, started)
    return f"建档完成，读了说明文档、提交历史、{len(chunks)} 段 exps.md、{n} 条 Codex 对话和 {m} 条主会话发言"


def sync(cfg: Config, name: str) -> str:
    """增量同步：只读上次同步以来的新提交、exps.md 的改动和新的 Codex 对话。从没同步过、或历史被改写时改为完整建档。"""
    p = core.get_project(name)
    if not p["path"]:
        raise core.Error(f"项目 {name} 没有设置路径")
    r = _api(cfg, p["server"])
    if not p["synced_commit"] or not r.has_commit(cfg, p["path"], p["synced_commit"]):
        return build(cfg, name)
    started = core.now()
    commit = r.head_commit(cfg, p["path"])
    _progress(name, "读取新的提交和 exps.md 改动")
    log_and_stat = r.changes_since(cfg, p["path"], p["synced_commit"])
    log = log_and_stat.split("## 改动文件统计", 1)[0].replace("## 新提交", "").strip()
    exps = r.read_whole(cfg, p["path"] + ("" if localrepo.is_local(p["server"]) else "/exps.md"))
    exps_diff = _exps_diff(name, exps)
    doc_path, doc = _determined(cfg, p)
    if doc and not _exps_cache(name, "determined").exists():
        doc_diff = doc  # 第一次关联上 determined.md：整份读一遍
    else:
        doc_diff = _exps_diff(name, doc, "determined") if doc else ""
    dossier = read(name)
    if log or exps_diff or doc_diff:
        material = ((f"## determined.md 的改动（用户自己写的项目文档，{doc_path}）\n{doc_diff}\n\n" if doc_diff else "")
                    + (log_and_stat if log else "")
                    + (f"\n\n## exps.md 的改动\n{exps_diff}" if exps_diff else ""))
        chunks = _chunks(material)
        for i, ch in enumerate(chunks, 1):
            _progress(name, f"整理改动，第 {i}/{len(chunks)} 段")
            dossier = _update(cfg, name, dossier, ch, f"上次同步以来的变化，第 {i}/{len(chunks)} 段")
        write(name, dossier)
    _save_exps(name, exps)
    if doc:
        _save_exps(name, doc, "determined")
    since = datetime.strptime(p["synced_ts"], "%Y-%m-%d %H:%M:%S").timestamp() if p["synced_ts"] else 0
    dossier, n = _read_codex(cfg, name, p, dossier, since)
    dossier, m = _read_pinned(cfg, name, p, dossier, (p["synced_ts"] or "")[:16])
    core.mark_synced(name, commit, started)
    if not (log or exps_diff or doc_diff or n or m):
        return "没有新的提交、文档改动或 Codex 对话，档案不变"
    commits = len([l for l in log.splitlines() if l.strip()])
    return (f"同步完成：{commits} 个新提交" + ("，exps.md 有改动" if exps_diff else "")
            + ("，determined.md 有改动" if doc_diff else "") + f"，{n} 条新的 Codex 对话，{m} 条主会话新发言")


def consolidate(cfg: Config, name: str, material: str) -> str:
    before = read(name)
    after = _update(cfg, name, before, material, "今天的对话和切换记录", CONSOLIDATE_RULES)
    if after.strip() != before.strip():
        write(name, after)
        return "已更新"
    return "无变化"


def run_job(cfg: Config, name: str, kind: str, fn, *args) -> bool:
    """在后台线程跑档案任务。同一项目同时只跑一个，已在跑时返回 False。"""
    lock = _locks.setdefault(name, threading.Lock())
    if not lock.acquire(blocking=False):
        return False
    jobs[name] = {"state": "running", "kind": kind, "msg": "开始", "ts": core.now()}

    def work():
        try:
            jobs[name] = {**jobs[name], "state": "done", "msg": fn(cfg, name, *args), "ts": core.now()}
        except Exception as e:
            jobs[name] = {**jobs[name], "state": "error", "msg": str(e)[:300], "ts": core.now()}
        finally:
            lock.release()

    threading.Thread(target=work, daemon=True).start()
    return True


def running() -> list[str]:
    """还在后台跑的档案任务。"""
    return [n for n, j in jobs.items() if j.get("state") == "running"]


def wait(timeout: float = 120) -> str:
    """等后台任务收尾。退出前调用，免得把收工的沉淀掐断。"""
    import time as _t
    end = _t.time() + timeout
    while running() and _t.time() < end:
        _t.sleep(2)
    left = running()
    return f"还有 {len(left)} 个项目在更新：{'、'.join(left)}" if left else "档案都更新完了"


def run_now(cfg: Config, name: str, fn, *args) -> str:
    """在当前线程跑，供需要等结果的场合（如开工前同步今天要做的项目）。"""
    lock = _locks.setdefault(name, threading.Lock())
    if not lock.acquire(blocking=False):
        return "这个项目的档案正在后台更新，稍后再看"
    jobs[name] = {"state": "running", "kind": fn.__name__, "msg": "开始", "ts": core.now()}
    try:
        msg = fn(cfg, name, *args)
        jobs[name] = {**jobs[name], "state": "done", "msg": msg, "ts": core.now()}
        return msg
    except Exception as e:
        jobs[name] = {**jobs[name], "state": "error", "msg": str(e)[:300], "ts": core.now()}
        raise
    finally:
        lock.release()


def day_material(day_id: int, project: str) -> str:
    """收工沉淀用：当天的对话全文，以及这个项目相关任务的切换记录。"""
    s = core.day_stats(day_id)
    ids = {t["id"]: t for t in s["tasks"] if t["project"] == project}
    lines = [f"工作日：{s['day']['start_ts'][:16]} 开工", "", "## 切换记录"]
    for e in s["events"]:
        if e["from_task"] in ids:
            lines.append(f"- {e['ts']} 离开「{ids[e['from_task']]['title']}」：停在 {e['stop_at']}；下一步 {e['next_step']}；"
                         f"原因 {e['reason']} {e['reason_text']}")
    lines.append("\n## 今天的对话")
    for m in core.messages(since=s["day"]["start_ts"], limit=400):
        lines.append(f"[{m['ts'][:16]} {m['role']}] {m['content']}")
    return "\n".join(lines)


def projects_touched(day_id: int) -> list[str]:
    s = core.day_stats(day_id)
    names = {t["project"] for t in s["tasks"] if t["project"]}
    text = "\n".join(m["content"] for m in core.messages(since=s["day"]["start_ts"], limit=400))
    names |= {p["name"] for p in core.list_projects() if p["name"] in text}
    return sorted(names)


def consolidate_day(cfg: Config, day_id: int):
    """收工后在后台把当天的信息沉淀进每个涉及的项目档案。"""
    for name in projects_touched(day_id):
        run_job(cfg, name, "consolidate", lambda c, n: consolidate(c, n, day_material(day_id, n)))
