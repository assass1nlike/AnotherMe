"""服务器勘察：一次登录收齐一台机器的硬件、存储、目录、仓库、在跑的进程，整理成一份服务器档案。

档案在 data/servers/<服务器>.md，和项目档案一样是累积的：之后每次勘察只让模型改写受影响的节，
旧版本进 .history。项目档案回答“这个项目做到哪了”，服务器档案回答“这台机器上有什么、哪些还在动、
哪些是死的”。
"""

import re
import time
from datetime import datetime

from . import llm, remote
from .config import DATA, Config

BIG = 12_000  # 每个目录最多列多少条目
TEMPLATE = """# {name}

## 一句话

## 机器

## 存储

## 目录与内容

## 活跃的工作

## 环境与工具

## 可能是废弃的

## 待确认

## 勘察记录
"""

RULES = """你在维护一台远程服务器的档案。这台机器是用户做科研用的，之后助手要根据这份档案回答“这台机器上有什么”“哪个项目还在动”“哪些东西可以删”。所以每一节都要具体到路径和数字。

各节写法：
- 一句话：这台机器是干什么用的，现在还有多少东西在跑。
- 机器：主机名、GPU 型号和数量、CPU 核数、内存、系统盘余量。
- 存储：挂载点和用量；各目录占多少空间，按大小排。数字要带单位。
- 目录与内容：按目录写它是什么、里面有什么。项目目录要写清是哪个方向的研究、是否 git 仓库、最近一次提交的日期和主题。散落的文档、离线导出的数据、缓存目录也要点出来。
- 活跃的工作：最近两周内有改动或仍在 tmux 里跑的目录、进程、实验。写清在哪、在跑什么、跑了多久。
- 环境与工具：conda 环境、CUDA 版本、装了什么特殊的工具（比如 paratera 客户端、docker）。
- 可能是废弃的：很久没动的目录、重复的数据、明显的临时产物。只列事实（最后修改时间、体积），不要替用户决定删什么。
- 待确认：机器上有看不懂用途的东西，写出来，等用户解释。
- 勘察记录：每次勘察追加一行，日期和这次看到的主要变化。这一节只追加，不改写。

规则：
- 只写材料里有的，不推测用途。
- 目录体积要连隐藏目录（.cache、.local、.nvm、.conda 等）一起算。只算可见目录时常和总量对不上，别写成“空间不知去哪了”。
- 保留已有条目，除非新材料表明它过时了。过时的（目录被删了）从“目录与内容”移走，在“勘察记录”里提一句。
- 全文控制在 3000 字以内。
- 输出格式：只输出需要修改的节，每节以“## 节名”开头。没有变化的节不要输出。没有任何需要修改的内容时只输出“无变化”。不要解释。"""

_cache: dict[str, dict] = {}


def _dir():
    return DATA / "servers"


def path(server: str):
    return _dir() / f"{re.sub(r'[\\\\/:*?\"<>|]', '_', server)}.md"


def read(server: str) -> str:
    p = path(server)
    return p.read_text(encoding="utf-8") if p.exists() else TEMPLATE.format(name=server)


def section(server: str, title: str) -> str:
    m = re.search(rf"^## {re.escape(title)}\s*\n(.*?)(?=^## |\Z)", read(server), re.S | re.M)
    return m.group(1).strip() if m else ""


def write(server: str, content: str):
    _dir().mkdir(parents=True, exist_ok=True)
    p = path(server)
    if p.exists():
        hist = _dir() / ".history" / re.sub(r'[\\\\/:*?\"<>|]', "_", server)
        hist.mkdir(parents=True, exist_ok=True)
        (hist / f"{datetime.now():%Y%m%d-%H%M%S}.md").write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
    p.write_text(content.strip() + "\n", encoding="utf-8")


SNAP = r"""
echo '## who'; hostname; uname -r; nproc; awk '/MemTotal/{printf "内存 %.0f GB\n",$2/1048576}' /proc/meminfo
echo '## date'; date '+%F %T'
echo '## gpu'; nvidia-smi --query-gpu=index,name,memory.total,utilization.gpu --format=csv,noheader 2>/dev/null | awk -F', ' '{print "GPU"$1" "$2" "$3" 占用"$4}'
echo '## df'; df -hT 2>/dev/null | grep -vE 'tmpfs|overlay|udev'
echo '## roots'
for r in __ROOTS__; do
  echo "### $r"
  timeout 25 du -sh "$r"/* 2>/dev/null | sort -h | tail -25
  echo "### $r（含隐藏项）"
  timeout 15 du -sh "$r"/.[!.]* 2>/dev/null | sort -h | tail -12
done
echo '## dirs'
for r in __ROOTS__; do
  echo "### $r"
  find "$r" -maxdepth 3 -mindepth 1 -not -path '*/.*' -not -path '*node_modules*' \
    -not -path '*miniconda3*' -not -path '*/third_party/*' -printf '%TY-%Tm-%Td\t%y\t%p\n' 2>/dev/null | sort -r | head -90
done
echo '## repos'
for r in __ROOTS__; do
  find "$r" -maxdepth 4 -name .git -not -path '*/.*/*' -not -path '*/third_party/*' -not -path '*node_modules*' 2>/dev/null | while read g; do
    d=$(dirname "$g")
    printf '%s\t%s\t%s\t%s\n' "$d" "$(git -C "$d" log -1 --format='%ci' 2>/dev/null | cut -c1-16)" \
      "$(git -C "$d" log -1 --format='%s' 2>/dev/null | cut -c1-70)" "$(test -f "$d/exps.md" && echo exps)"
  done
done
echo '## tmux'
tmux list-panes -a -F '#{session_name}|#{pane_current_path}|#{pane_current_command}|#{session_created}|#{session_activity}' 2>/dev/null | sort -u
echo '## procs'
echo '## siblings'
for r in __ROOTS__; do echo "### $(dirname $r)"; ls -la "$(dirname $r)" 2>/dev/null | head -25; done
echo '## root-du'
timeout 25 du -x -d1 / 2>/dev/null | sort -h | tail -10
timeout 25 du -x -d1 /home 2>/dev/null | sort -h | tail -6
echo '## proc-cmd'
ps -eo user,etime,pcpu,args --sort=-pcpu 2>/dev/null | grep -vE 'ps -eo|grep' | head -18 | cut -c1-180
echo '## proc-cwd'
for pid in $(ps -u $(whoami) -o pid= 2>/dev/null); do
  cmd=$(tr '\0' ' ' < /proc/$pid/cmdline 2>/dev/null | cut -c1-90)
  case "$cmd" in *python*|*train*|*eval*|*vllm*|*VLLM*)
    echo "$pid $(readlink /proc/$pid/cwd 2>/dev/null) | $cmd";; esac
done | head -25
echo '## recent'
for r in __ROOTS__; do find "$r" -maxdepth 3 -type f -mtime -14 -not -path '*/.*' -not -path '*miniconda3*' \
  -printf '%TY-%Tm-%Td %TH:%TM\t%p\n' 2>/dev/null; done | sort -r | head -40
echo '## envs'
for d in /data1/zangyihe/miniconda3/envs /data2/zangyihe/miniconda3/envs /data3/zangyihe/miniconda3/envs          /data1/zangyihe/envs /data2/zangyihe/envs /data3/zangyihe/envs ~/miniconda3/envs ~/anaconda3/envs; do
  test -d "$d" && { echo "### $d"; ls "$d" 2>/dev/null | head -20; }
done
echo '### ~'
ls ~ 2>/dev/null | head -20
echo '## home-du'
timeout 20 du -sh ~/* ~/.[!.]* 2>/dev/null | sort -h | tail -14
"""


def snapshot(cfg: Config, server: str) -> str:
    """一次登录收齐这台机器的现状。"""
    import shlex
    s = cfg.server(server)
    roots = " ".join(shlex.quote(r) for r in s.roots)
    cmd = SNAP.replace("__ROOTS__", roots)
    out = remote.run(cfg, server, cmd, timeout=180)
    _cache[server] = {"ts": time.time(), "text": out}
    return out


def _merge(dossier: str, out: str) -> str:
    from .memory import _split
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
        raise RuntimeError("模型返回的内容里没有可识别的节，已保留原档案")
    return head.strip() + "\n\n" + "".join(f"## {t}\n\n{b.strip()}\n\n" if b.strip() else f"## {t}\n\n" for t, b in secs)


def survey(cfg: Config, server: str, note: str = "") -> str:
    """勘察一台服务器并更新档案。note 是用户这次交代的额外关注点。"""
    snap = snapshot(cfg, server)
    if not snap.strip():
        raise remote.RemoteError(f"{server} 没有返回内容")
    dossier = read(server)
    today = datetime.now().strftime("%Y-%m-%d")
    prompt = (f"当前档案：\n\n{dossier}\n\n---\n\n今天（{today}）的勘察结果：\n\n{snap[:58000]}\n\n---\n"
              + (f"\n用户这次特别关注：{note}\n" if note else "")
              + "\n按规则只输出需要修改的节。勘察记录一节追加今天这一行。")
    out = llm.complete(cfg.model(cfg.sync_model), RULES, prompt, max_tokens=12000)
    write(server, _merge(dossier, out))
    return f"{server} 勘察完成，档案在 {path(server)}"


def stale(server: str, days: int = 7) -> bool:
    """档案超过 days 天没勘察过，或者根本没有档案。"""
    if not path(server).exists():
        return True
    ts = path(server).stat().st_mtime
    return time.time() - ts > days * 86400


def refresh_stale(cfg: Config, days: int = 7):
    """开工时在后台把过期的服务器档案勘察一遍。"""
    import threading

    def work():
        for s in cfg.servers:
            if stale(s.name, days):
                try:
                    survey(cfg, s.name)
                except Exception as e:
                    _cache[s.name] = {"error": str(e)}

    threading.Thread(target=work, daemon=True).start()


def listing(cfg: Config) -> str:
    """给提示词用的简短摘要：每台机器一句话和最后一次勘察时间。"""
    lines = []
    for s in cfg.servers:
        one = section(s.name, "一句话").split("\n\n")[0]
        one = " ".join(l.lstrip("- ").strip() for l in one.splitlines())
        if len(one) > 60:
            cut = max(one.find("。", 0, 60), one.find("；", 0, 60))
            one = one[:cut + 1] if cut > 15 else one[:60] + "……"
        rec = [l.strip() for l in section(s.name, "勘察记录").splitlines() if re.match(r"^- \d{4}-\d\d-\d\d", l.strip())]
        when = rec[-1][2:12] if rec else "还没勘察"
        lines.append(f"- {s.name}（{', '.join(s.roots)}）：{one or '还没勘察'} [{when}]")
    return "\n".join(lines) or "没有配置服务器"
