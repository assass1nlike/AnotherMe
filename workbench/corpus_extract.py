"""把 Claude Code 和 Codex 的会话记录清洗成纯对话文本，每个会话一个文件。只用标准库，本机和服务器上都能跑。

用法：python3 corpus_extract.py <输出目录> <起始日期 YYYY-MM-DD> [标签]
输出：<输出目录>/<标签>/<app>__<项目>__<会话前8位>.txt，以及 stats.tsv（每个会话的轮数和字数）。
只留用户亲手打的话和 AI 的文字回复；工具调用、工具输出、推理过程、系统注入的内容都丢掉。
用户发言完整保留（上限 6000 字），AI 回复只留开头（上限 900 字），因为要看的主要是用户怎么判断和纠正。
"""

import glob
import json
import os
import re
import sys
from datetime import datetime

OUT, SINCE = sys.argv[1], sys.argv[2]
TAG = sys.argv[3] if len(sys.argv) > 3 else "local"
cut = datetime.strptime(SINCE, "%Y-%m-%d").timestamp()
USER_MAX, AI_MAX = 6000, 900
INJECT = re.compile(r"^\s*<(system-reminder|command-|local-command|environment_context|user_instructions|permissions|"
                    r"turn_aborted|subagent_notification|user_shell_command|ide_|task-notification|"
                    r"side-sessions-event|ci-monitor-event|cross-session)|^\s*# AGENTS\.md|^\[Request interrupted|"
                    r"^Caveat: The messages below", re.S)
REM = re.compile(r"<system-reminder>.*?</system-reminder>|<oai-mem-citation>.*?</oai-mem-citation>", re.S)


def texts(content):
    """从 content（字符串或块列表）里取出文字块，跳过工具相关的块。"""
    if isinstance(content, str):
        return [content]
    out = []
    for b in content or []:
        if isinstance(b, dict) and b.get("type") in ("text", "input_text", "output_text") and b.get("text"):
            out.append(b["text"])
    return out


def turns_of(path):
    """逐条产出 (角色, 文字, 时间戳)。"""
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                o = json.loads(line)
            except ValueError:
                continue
            ts = o.get("timestamp", "")
            if o.get("type") in ("user", "assistant") and isinstance(o.get("message"), dict):  # Claude Code
                if o.get("isMeta") or o.get("isSidechain"):
                    continue
                role, content = o["message"].get("role"), o["message"].get("content")
            elif o.get("type") == "response_item" and (o.get("payload") or {}).get("type") == "message":  # Codex
                role, content = o["payload"].get("role"), o["payload"].get("content")
            else:
                continue
            if role not in ("user", "assistant"):
                continue
            for t in texts(content):
                t = REM.sub("", t).strip()
                if not t or (role == "user" and INJECT.match(t)):
                    continue
                yield role, t, ts


def project_of(app, path):
    if app == "claude":
        return os.path.basename(os.path.dirname(path)).replace("--", "-")[-60:]
    return "codex"


def main():
    home = os.path.expanduser("~")
    roots = [("claude", home + "/.claude/projects/*/*.jsonl"), ("codex", home + "/.codex/sessions/**/*.jsonl")]
    for extra in glob.glob("/data*/" + os.environ.get("USER", "*") + "/.codex"):
        roots.append(("codex", extra + "/sessions/**/*.jsonl"))
    d = os.path.join(OUT, TAG)
    os.makedirs(d, exist_ok=True)
    rows, seen = [], set()
    for app, pat in roots:
        for p in glob.glob(pat, recursive=True):
            rp = os.path.realpath(p)
            if rp in seen or os.path.getmtime(p) < cut:
                continue
            seen.add(rp)
            ts_list, buf, cwd = [], [], ""
            nu = 0
            for role, t, ts in turns_of(p):
                if ts:
                    ts_list.append(ts)
                if role == "user":
                    nu += 1
                    buf.append(f"\n【我】{t[:USER_MAX]}")
                else:
                    buf.append(f"\n【AI】{t[:AI_MAX]}")
            if nu == 0 or not ts_list or ts_list[0][:10] < SINCE:
                continue
            proj = project_of(app, p)
            sid = os.path.basename(p).replace(".jsonl", "")[-8:]
            name = f"{app}__{proj}__{sid}.txt"
            body = "".join(buf)
            with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                f.write(f"# {app} {proj} {ts_list[0][:16]} ~ {ts_list[-1][:16]} 用户发言 {nu} 条\n{body}\n")
            rows.append((app, proj, ts_list[0][:10], nu, len(body), name))
    with open(os.path.join(d, "stats.tsv"), "w", encoding="utf-8") as f:
        f.write("app\tproject\tstart\tuser_turns\tchars\tfile\n")
        for r in sorted(rows, key=lambda r: (r[0], r[1], r[2])):
            f.write("\t".join(map(str, r)) + "\n")
    print(f"{TAG}: {len(rows)} 个会话，{sum(r[4] for r in rows)} 字，用户发言 {sum(r[3] for r in rows)} 条")


main()
