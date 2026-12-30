"""通过本机 ssh 只读地查看服务器：GPU、tmux 会话、项目的 git 记录和实验记录。"""

import base64
import json
import posixpath
import queue
import shlex
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from .config import Config

_cache: dict[str, tuple[float, dict]] = {}
NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


class RemoteError(Exception):
    pass


# 服务器偶尔会主动断开（负载高或 sshd 限流），这些报错值得再试一次
TRANSIENT = ("connection closed", "connection reset", "kex_exchange", "banner exchange",
             "broken pipe", "connection timed out", "connection refused")


def _log_fail(msg: str):
    """断连记到日志，事后能看频率和当时的情况。"""
    try:
        from .config import DATA
        DATA.mkdir(parents=True, exist_ok=True)
        with open(DATA / "workbench.log", "a", encoding="utf-8") as f:
            f.write(f"[ssh] {datetime.now():%Y-%m-%d %H:%M:%S} {msg}\n")
    except OSError:
        pass


# 远端驱动：从 stdin 读请求（每行一个 JSON：token、命令、base64 的 stdin），每条命令在一个线程里
# 用用户的 shell 执行，stdout 以 "\x1e<token> <rc> <base64 stdout> <base64 stderr>\n" 一行写回。
# 并发请求各自成行返回，靠 token 对应，所以一条 ssh 连接可以同时服务多个查询。
_DRIVER = r'''
import base64, json, os, subprocess, sys, threading
SHELL = os.environ.get("SHELL") or "/bin/bash"
W = sys.stdout.buffer
WLOCK = threading.Lock()

def work(req):
    data = base64.b64decode(req.get("i") or "")
    kw = {"input": data} if data else {"stdin": subprocess.DEVNULL}
    try:
        p = subprocess.run([SHELL, "-c", req["c"]], stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)
        rc, out, err = p.returncode, p.stdout, p.stderr
    except Exception as e:
        rc, out, err = 255, b"", str(e).encode()
    if rc != 255:
        err = b""
    line = b"\x1e%s %d %s %s\n" % (req["t"].encode(), rc, base64.b64encode(out), base64.b64encode(err))
    with WLOCK:
        try:
            W.write(line)
            W.flush()
        except OSError:
            os._exit(0)

for raw in sys.stdin.buffer:
    raw = raw.strip()
    if not raw:
        continue
    try:
        req = json.loads(raw)
    except ValueError:
        continue
    threading.Thread(target=work, args=(req,), daemon=True).start()
'''


class _Dead(Exception):
    pass


class _Timeout(Exception):
    pass


class _Session:
    """到一台服务器的一条常驻 ssh 连接。"""

    def __init__(self, ssh: str, host: str):
        self.host = host
        self.lock = threading.Lock()      # 保护 pending / dead
        self.wlock = threading.Lock()     # 串行写 stdin
        self.pending: dict[str, queue.Queue] = {}
        self.dead = False
        self._err: list[str] = []
        args = [ssh, "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
                "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3",
                host, f"python3 -c {shlex.quote(_DRIVER)}"]
        self.proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, creationflags=NO_WINDOW)
        self._err_thread = threading.Thread(target=self._read_err, daemon=True)
        self._err_thread.start()
        threading.Thread(target=self._read_out, daemon=True).start()

    def _read_err(self):
        try:
            for line in self.proc.stderr:
                self._err.append(line.decode("utf-8", "replace"))
                if len(self._err) > 20:
                    del self._err[:10]
        except (OSError, ValueError):
            pass

    def _read_out(self):
        try:
            for line in self.proc.stdout:
                i = line.rfind(b"\x1e")
                if i < 0:
                    continue
                parts = line[i + 1:].rstrip(b"\n").split(b" ", 3)
                if len(parts) < 4:
                    continue
                try:
                    rc = int(parts[1])
                    out = base64.b64decode(parts[2]).decode("utf-8", "replace")
                    err = base64.b64decode(parts[3]).decode("utf-8", "replace") if parts[3] else ""
                except ValueError:
                    continue
                with self.lock:
                    q = self.pending.pop(parts[0].decode(), None)
                if q is not None:
                    q.put((rc, out, err))
        except (OSError, ValueError):
            pass
        with self.lock:
            self.dead = True
            waiters = list(self.pending.values())
            self.pending.clear()
        for q in waiters:
            q.put(None)

    def stderr_text(self) -> str:
        self._err_thread.join(timeout=0.5)
        return "".join(self._err).strip()

    def request(self, cmd: str, timeout: float, stdin: bytes | None):
        tok = uuid.uuid4().hex
        q: queue.Queue = queue.Queue(maxsize=1)
        with self.lock:
            if self.dead or self.proc.poll() is not None:
                raise _Dead()
            self.pending[tok] = q
        body = json.dumps({"t": tok, "c": cmd, "i": base64.b64encode(stdin).decode() if stdin else ""})
        try:
            with self.wlock:
                self.proc.stdin.write(body.encode() + b"\n")
                self.proc.stdin.flush()
        except (OSError, ValueError):
            with self.lock:
                self.pending.pop(tok, None)
            self.close()
            raise _Dead()
        try:
            res = q.get(timeout=timeout)
        except queue.Empty:
            with self.lock:
                self.pending.pop(tok, None)
            self.close()
            raise _Timeout()
        if res is None:
            raise _Dead()
        return res

    def close(self):
        with self.lock:
            self.dead = True
        try:
            self.proc.kill()
        except OSError:
            pass


_sessions: dict[tuple[str, str], _Session] = {}
_sessions_lock = threading.Lock()


def _session(ssh: str, host: str) -> _Session:
    key = (ssh, host)
    with _sessions_lock:
        s = _sessions.get(key)
        if s is not None and (s.dead or s.proc.poll() is not None):
            s.close()
            s = None
        if s is None:
            s = _Session(ssh, host)
            _sessions[key] = s
        return s


def run(cfg: Config, server: str, cmd: str, timeout: int = 40, stdin: bytes | None = None) -> str:
    host = cfg.server(server).host
    err = ""
    for attempt in (1, 2):
        try:
            sess = _session(cfg.ssh, host)
            rc, out, serr = sess.request(cmd, timeout, stdin)
        except _Timeout:
            err = f"{server} 连接超时"
        except _Dead:
            err = f"{server} 连接失败：{sess.stderr_text()[:200] or '连接中断'}"
        else:
            if rc != 255:
                if attempt == 2:
                    _log_fail(f"{server} 重试后成功：{err}")
                return out
            err = f"{server} 连接失败：{serr.strip()[:200]}"
        transient = any(k in err.lower() for k in TRANSIENT)
        if attempt == 1 and transient:
            time.sleep(1.5)
            continue
        _log_fail(err)
        raise RemoteError(err)
    raise RemoteError(err)


SEP = "\x1e"


def parse_dmon(text: str) -> dict[int, int]:
    """dmon -c 1 -s u 的每个 GPU 的 SM 利用率：前缀两行是表头。"""
    out = {}
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        f = s.split()
        if len(f) >= 2 and f[0].isdigit() and f[1].isdigit():
            out.setdefault(int(f[0]), int(f[1]))
    return out


def parse_pmon(text: str) -> dict[str, int]:
    """pmon -c 1 -s um 的每进程 SM 利用率，键是 'gpu:pid'。
    同一个 pid 可以同时占多张卡、每张卡占用不同，所以不能只按 pid 记。"""
    out = {}
    for line in text.splitlines():
        f = line.split()
        if len(f) >= 5 and f[0].isdigit() and f[1].isdigit() and f[2] == "C":
            try:
                out[f"{int(f[0])}:{int(f[1])}"] = int(f[3])
            except ValueError:
                pass
    return out


def gpu_utils(sm: dict[str, int], dmon: dict[int, int], inst: dict[int, int]) -> dict[int, int]:
    """每张卡的利用率（%）。优先取同一秒 pmon 的进程 SM 之和，这样和明细里的进程行对得上；
    dmon 和 query-gpu 的瞬时值在这几台共享卡上会整体跳变，只在 pmon 读不到时兜底。"""
    sums: dict[int, int] = {}
    for k, v in sm.items():
        gi = int(k.split(":", 1)[0])
        sums[gi] = sums.get(gi, 0) + v
    out = {}
    for gi in set(inst) | set(dmon) | set(sums):
        total = min(100, sums.get(gi, 0))
        out[gi] = total if total > 0 else dmon.get(gi, inst.get(gi, 0))
    return out


def status(cfg: Config, server: str, max_age: float = 30) -> dict:
    hit = _cache.get(server)
    if hit and time.time() - hit[0] < max_age:
        return hit[1]
    # utilization.gpu 是一次瞬时采样，在共享卡上会在 0 和 100 之间跳；
    # dmon 取 1 秒平均值，更接近人看到的“这张卡现在忙不忙”
    cmd = (
        f"nvidia-smi --query-gpu=index,utilization.gpu,memory.used,memory.total --format=csv,noheader,nounits 2>/dev/null;"
        f"echo '{SEP}';"
        "D=$(mktemp); P=$(mktemp); "
        "nvidia-smi dmon -c 1 -s u > $D 2>/dev/null & nvidia-smi pmon -c 1 -s um > $P 2>/dev/null & wait; "
        "cat $D; rm -f $D; echo '@@PMON'; cat $P; rm -f $P;"
        f"echo '{SEP}';"
        "tmux list-panes -a -F '#{session_name}\t#{pane_current_path}\t#{pane_current_command}\t#{session_activity}' 2>/dev/null"
    )
    try:
        out = run(cfg, server, cmd)
    except RemoteError as e:
        res = {"server": server, "ok": False, "error": str(e), "checked": time.time()}
        _cache[server] = (time.time(), res)
        return res
    gpu_txt, _, rest = out.partition(SEP)
    util_txt, _, tmux_txt = rest.partition(SEP)
    util_txt, _, pmon_txt = util_txt.partition("\n@@PMON\n")
    sm = parse_pmon(pmon_txt)
    dmon = parse_dmon(util_txt)
    gpus, inst = [], {}
    for line in gpu_txt.strip().splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) == 4:
            idx = int(parts[0])
            inst[idx] = int(parts[1]) if parts[1].isdigit() else 0
            gpus.append({"index": idx, "util": 0, "mem": int(parts[2]), "total": int(parts[3])})
    utils = gpu_utils(sm, dmon, inst)
    for g in gpus:
        g["util"] = utils.get(g["index"], 0)
    sessions, seen = [], set()
    for line in tmux_txt.strip().splitlines():
        parts = line.split("\t")
        if len(parts) == 4 and parts[0] not in seen:
            seen.add(parts[0])
            sessions.append({"name": parts[0], "path": parts[1], "command": parts[2],
                             "activity": int(parts[3]) if parts[3].isdigit() else None})
    res = {"server": server, "ok": True, "gpus": gpus, "tmux": sessions, "checked": time.time()}
    _cache[server] = (time.time(), res)
    return res


SAMPLE = r"""
D=$(mktemp); P=$(mktemp)
nvidia-smi dmon -c 1 -s u > $D 2>/dev/null &
nvidia-smi pmon -c 1 -s um > $P 2>/dev/null &
wait
echo '## gpu'
nvidia-smi --query-gpu=index,uuid,utilization.gpu,memory.used,memory.total --format=csv,noheader,nounits 2>/dev/null
echo '## apps'
nvidia-smi --query-compute-apps=pid,gpu_uuid,used_memory --format=csv,noheader,nounits 2>/dev/null
echo '## dmon'; cat $D
echo '## sm'; cat $P
rm -f $D $P
echo '## procs'
ps -u $(whoami) -o pid=,ppid=,etimes=,pcpu=,comm=,args= --sort=-pcpu 2>/dev/null | cut -c1-300
echo '## cwd'
for pid in $(ps -u $(whoami) -o pid= 2>/dev/null); do
  c=$(readlink /proc/$pid/cwd 2>/dev/null) && echo "$pid|$c"
done
echo '## panes'
tmux list-panes -a -F '#{pane_pid}|#{session_name}' 2>/dev/null
echo '## tails'
tmux list-panes -a -F '#{pane_pid} #{pane_id}' 2>/dev/null | while read p id; do
  echo "@@$p"
  tmux capture-pane -p -t "$id" -S -12 2>/dev/null | sed '/^$/d' | tail -n 6
done
"""


def sample(cfg: Config, server: str) -> dict:
    """一次采集 GPU 和进程的原始数据，交给 jobs 归成任务。"""
    out = run(cfg, server, SAMPLE, timeout=90)
    raw: dict = {"gpus": [], "apps": [], "sm": {}, "procs": [], "panes": {}, "tails": {}}
    dmon: dict[int, int] = {}
    part = ""
    for line in out.splitlines():
        if line.startswith("## "):
            part = line[3:].strip()
            continue
        s = line.strip()
        if not s:
            continue
        if part == "gpu":
            f = [x.strip() for x in s.split(",")]
            if len(f) == 5:
                raw["gpus"].append({"index": int(f[0]), "uuid": f[1],
                                    "util": int(f[2]) if f[2].isdigit() else 0,
                                    "mem": int(f[3]), "total": int(f[4])})
        elif part == "apps":
            f = [x.strip() for x in s.split(",")]
            if len(f) == 3:
                raw["apps"].append({"pid": int(f[0]), "gpu": f[1], "mem": int(f[2])})
        elif part == "dmon":
            dmon.update(parse_dmon(s))
        elif part == "sm":
            raw["sm"].update(parse_pmon(s))
        elif part == "procs":
            f = s.split(None, 5)
            if len(f) >= 6 and f[0].isdigit():
                raw["procs"].append({"pid": int(f[0]), "ppid": int(f[1]), "etimes": int(float(f[2])),
                                     "pcpu": float(f[3]), "comm": f[4], "args": f[5], "cwd": ""})
        elif part == "panes" and "|" in s:
            pid, name = s.split("|", 1)
            if pid.isdigit():
                raw["panes"][int(pid)] = name
        elif part == "tails":
            if s.startswith("@@"):
                raw["_tp"] = int(s[2:]) if s[2:].isdigit() else 0
            elif raw.get("_tp"):
                prev = raw["tails"].get(raw["_tp"], "")
                raw["tails"][raw["_tp"]] = (prev + s + "\n").strip()
        elif part == "cwd" and "|" in s:
            pid, c = s.split("|", 1)
            if pid.isdigit():
                for p in raw["procs"]:
                    if p["pid"] == int(pid):
                        p["cwd"] = c
                        break
    inst = {g["index"]: g["util"] for g in raw["gpus"]}
    utils = gpu_utils(raw["sm"], dmon, inst)
    for g in raw["gpus"]:
        g["util"] = utils.get(g["index"], g["util"])
    return raw


def scan_projects(cfg: Config, server: str) -> list[dict]:
    """在配置的 roots 下找 git 仓库，排除隐藏目录、第三方代码和缓存。"""
    roots = " ".join(shlex.quote(r) for r in cfg.server(server).roots)
    cmd = (
        f"find {roots} -maxdepth 4 -name .git "
        "-not -path '*/.*/*' -not -path '*/third_party/*' -not -path '*/upstream/*' "
        "-not -path '*/node_modules/*' -not -path '*/miniconda3/*' 2>/dev/null | while read g; do "
        "r=$(dirname \"$g\"); "
        f"printf '%s\\t%s\\t%s\\n' \"$r\" \"$(git -C \"$r\" log -1 --format='%ci\t%s' 2>/dev/null)\" "
        "\"$(test -f \"$r/exps.md\" && echo 1 || echo 0)\"; done"
    )
    out = run(cfg, server, cmd, timeout=90)
    res = []
    for line in out.strip().splitlines():
        parts = line.split("\t")
        if len(parts) >= 4:
            res.append({"path": parts[0], "last_commit": parts[1][:16], "subject": parts[2][:100],
                        "has_exps": parts[-1] == "1"})
    res.sort(key=lambda x: x["last_commit"], reverse=True)
    return res


def project_activity(cfg: Config, server: str, path: str, since: str = "3 days ago") -> str:
    p = shlex.quote(path)
    cmd = (
        f"cd {p} || exit 1; echo '## git log since {since}'; "
        f"git log --since={shlex.quote(since)} --format='%ci %s' 2>/dev/null | head -40; "
        "echo; echo '## 未提交的改动'; git status --short 2>/dev/null | head -20; "
        "echo; echo '## exps.md 末尾'; test -f exps.md && tail -n 60 exps.md"
    )
    return run(cfg, server, cmd, timeout=60)


def read_file(cfg: Config, server: str, path: str, lines: int = 120, from_end: bool = False,
              start_line: int | None = None) -> str:
    p = shlex.quote(path)
    if start_line:
        return run(cfg, server, f"sed -n '{int(start_line)},{int(start_line) + int(lines) - 1}p' {p}")
    tool = "tail" if from_end else "head"
    return run(cfg, server, f"{tool} -n {int(lines)} {p}")


def grep(cfg: Config, server: str, path: str, pattern: str, glob: str = "", max_lines: int = 150) -> str:
    """在项目里搜文本，带行号。git 仓库用 git grep（会包含未提交的改动），否则用 grep -r。"""
    p, pat = shlex.quote(path), shlex.quote(pattern)
    spec = f" -- {shlex.quote(glob)}" if glob else ""
    inc = f" --include={shlex.quote(glob)}" if glob else ""
    cmd = (f"cd {p} && (git rev-parse --git-dir >/dev/null 2>&1 && git grep -n -I -E {pat}{spec} "
           f"|| grep -rn -I -E {pat}{inc} --exclude-dir=.git .) 2>/dev/null | cut -c1-300 | head -n {int(max_lines)}")
    return run(cfg, server, cmd, timeout=60) or "没有匹配"


# ---------- 项目档案同步用 ----------

def git(cfg: Config, server: str, path: str, args: str, timeout: int = 60) -> str:
    return run(cfg, server, f"cd {shlex.quote(path)} && git {args}", timeout=timeout)


def head_commit(cfg: Config, server: str, path: str) -> str:
    return git(cfg, server, path, "rev-parse HEAD 2>/dev/null").strip()


def has_commit(cfg: Config, server: str, path: str, commit: str) -> bool:
    return git(cfg, server, path, f"cat-file -t {shlex.quote(commit)} 2>/dev/null").strip() == "commit"


def overview(cfg: Config, server: str, path: str) -> str:
    """首次建档用：目录、说明文档开头、完整的提交历史。"""
    p = shlex.quote(path)
    cmd = (
        f"cd {p} || exit 1; echo '## 顶层目录'; ls; "
        "for f in README.md AGENTS.md CLAUDE.md; do test -f $f && { echo; echo \"## $f（开头）\"; head -n 120 $f; }; done; "
        "echo; echo '## 提交历史（新到旧）'; git log --format='%h %ci %s' 2>/dev/null | head -n 300"
    )
    return run(cfg, server, cmd, timeout=90)


def read_whole(cfg: Config, server: str, path: str) -> str:
    return run(cfg, server, f"cat {shlex.quote(path)} 2>/dev/null", timeout=120)


def changes_since(cfg: Config, server: str, path: str, commit: str) -> str:
    """增量同步用：自上次同步以来的提交和改动文件统计。exps.md 的改动另外在本地比对。"""
    c = shlex.quote(commit)
    cmd = (
        f"cd {shlex.quote(path)} || exit 1; "
        f"echo '## 新提交'; git log {c}..HEAD --format='%h %ci %s' | head -n 200; "
        f"echo; echo '## 改动文件统计'; git diff --stat=160 {c} -- . ':(exclude)exps.md' | tail -n 60"
    )
    return run(cfg, server, cmd, timeout=120)


def codex_dialogue(cfg: Config, server: str, path: str, since: float = 0, words: list[str] | None = None) -> list[dict]:
    """服务器上在这个项目目录里开的 Codex 会话中，用户和 Codex 的对话（不含工具输出和过程旁白）。"""
    script = (Path(__file__).parent / "codex_extract.py").read_bytes()
    args = " ".join(shlex.quote(a) for a in [path, str(int(since))] + (words or []))
    out = run(cfg, server, f"python3 - {args}", timeout=300, stdin=script)
    rows = []
    for line in out.splitlines():
        try:
            rows.append(json.loads(line))
        except ValueError:
            pass
    for r in rows:  # 记录里是 UTC，换成本机时间
        r["ts"] = datetime.fromisoformat(r["ts"].replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")
    return rows


def tmux_tail(cfg: Config, server: str, session: str, lines: int = 40) -> str:
    return run(cfg, server, f"tmux capture-pane -p -t {shlex.quote(session)} -S -{int(lines)} | sed '/^$/d' | tail -n {int(lines)}")


def tmux_send(cfg: Config, server: str, session: str, text: str, enter: bool = True) -> str:
    """往 tmux 里的会话发一段话，类似人在那个窗口里打字。enter=false 时只填不回车。"""
    if not session:
        raise RemoteError("要给会话名")
    s = shlex.quote(session)
    exists = run(cfg, server, f"tmux has-session -t {s} 2>/dev/null && echo ok")
    if "ok" not in exists:
        raise RemoteError(f"{server} 上没有名为 {session} 的 tmux 会话")
    before = tmux_tail(cfg, server, session, 6)
    # -l 逐字原样发送，避免正文里的分号、引号被 tmux 当命令解析；换行单独发
    run(cfg, server, f"tmux send-keys -t {s} -l -- {shlex.quote(text)}", timeout=30)
    if enter:
        run(cfg, server, f"tmux send-keys -t {s} Enter", timeout=30)
    time.sleep(1.5)
    after = tmux_tail(cfg, server, session, 12)
    changed = after != before
    return f"已发送到 {server}:{session}" + ("，会话有新的输出" if changed else "，会话暂时没有新输出") + f"：\n\n{after}"


GPU_DETAIL = r"""
D=$(mktemp); P=$(mktemp)
nvidia-smi dmon -c 1 -s u > $D 2>/dev/null &
nvidia-smi pmon -c 1 -s um > $P 2>/dev/null &
wait
echo '## gpu'
nvidia-smi --query-gpu=index,uuid,name,utilization.gpu,memory.used,memory.total,temperature.gpu --format=csv,noheader,nounits 2>/dev/null
echo '## apps'
nvidia-smi --query-compute-apps=pid,gpu_uuid,used_memory --format=csv,noheader,nounits 2>/dev/null
echo '## dmon'; cat $D
echo '## sm'; cat $P
rm -f $D $P
echo '## ps'
P=$(nvidia-smi --query-compute-apps=pid --format=csv,noheader 2>/dev/null | tr -d ' ' | paste -sd, -)
[ -n "$P" ] && ps -o pid=,user=,etimes=,args= -p "$P" 2>/dev/null | cut -c1-400
echo '## cgroup'
# /proc 挂 hidepid 后 ps 看不到别人的进程，从 cgroup 的 user-<uid>.slice 反查用户；
# 容器里的进程在 system.slice/docker-*.scope 下，拿不到是谁起的，只标成容器
T=$(mktemp)
nvidia-smi --query-compute-apps=pid --format=csv,noheader 2>/dev/null | tr -d ' ' | sed '/^$/d' > $T
find /sys/fs/cgroup/user.slice -maxdepth 4 -name cgroup.procs 2>/dev/null | xargs -r grep -HwF -f $T 2>/dev/null | while IFS=: read -r f pid; do
  u=$(echo "$f" | sed -n 's|.*/user-\([0-9]*\)\.slice/.*|\1|p')
  [ -n "$u" ] && echo "$pid $(getent passwd $u | cut -d: -f1)"
done
find /sys/fs/cgroup/system.slice -maxdepth 2 -path '*/docker-*.scope/cgroup.procs' 2>/dev/null | xargs -r grep -HwF -f $T 2>/dev/null | while IFS=: read -r f pid; do
  echo "$pid 容器"
done
rm -f $T
"""


def disk_usage(cfg: Config, server: str, max_age: float = 60) -> dict:
    """每个数据盘的容量、各用户占用，以及我自己在各盘上的项目占用。

    盘从该服务器配置的 roots 推出来（/data1/yourname → /data1），换机器不用改代码。
    大盘上 du 要跑几分钟，所以采集在服务器后台做、结果存成快照文件，
    这个接口只读快照，永远秒回；快照超过 6 小时才在后台补一次新的，数据变化慢，不频繁扫盘。
    """
    cache_key = f"disk_{server}"
    hit = _cache.get(cache_key)
    if hit and time.time() - hit[0] < max_age:
        return hit[1]

    me = cfg.server(server).roots
    disks = sorted({posixpath.dirname(r.rstrip("/")) for r in me})  # 远端是 Linux 路径，不能用 Path
    if not disks:
        return {"server": server, "ok": False, "error": "这台服务器没配 roots", "disks": []}

    # 大盘上 du 很吃 IO：降到最低优先级，拆成小任务并行（每路最多 3 个），边算边写。
    # 项目和"其他用户"两路同时跑，各写各的文件，一个慢目录不会堵住另一边。
    skip = " ".join(f'[ "$u" = "{r.rstrip("/")}/" ] && continue;' for r in me)
    proj = []
    for r in me:
        proj += [f'for p in "{r}"/*/; do',
                 '  [ -d "$p" ] && { low_du_s "$p" >> p.txt 2>/dev/null & '
                 'while [ $(jobs -r | wc -l) -ge 3 ]; do sleep 2; done; }',
                 'done', 'wait']
    users = []
    for d in disks:
        users += [f'for u in "{d}"/*/; do',
                  f'  {skip}',
                  '  [ -d "$u" ] && { low_du_s "$u" >> u.txt 2>/dev/null & '
                  'while [ $(jobs -r | wc -l) -ge 3 ]; do sleep 2; done; }',
                  'done', 'wait']
    quoted = " ".join(f'"{x}"' for x in disks + me)
    df_line = "df --output=target,size,used,avail -BM " + quoted
    script = [
        'low_du_s() { nice -n 19 ionice -c 3 du -x -s --block-size=M "$1"; }',
        "echo '##df' > df.txt",
        df_line + " >> df.txt 2>/dev/null",
        ": > p.txt", ": > u.txt",
    ]
    script += ["( " + chr(10).join(proj) + " ) &"]
    script += ["( " + chr(10).join(users) + " ) &"]
    script += ["wait",
               "cat df.txt > data.tmp",
               "echo '##projects' >> data.tmp", "cat p.txt >> data.tmp",
               "echo '##users' >> data.tmp", "cat u.txt >> data.tmp",
               "mv -f data.tmp data"]

    # 脚本只在要开新采集时写，避免覆盖正在运行的那一份
    cmd = f"""DIR=/tmp/anotherme-disk
mkdir -p $DIR
# 配置里的 roots 换了而快照还是旧目录的，就作废旧快照重扫
if [ -f $DIR/run.sh ] && ! grep -qF '{df_line}' $DIR/run.sh; then
  tmux kill-session -t anotherme-disk 2>/dev/null
  rm -f $DIR/data $DIR/df.txt $DIR/p.txt $DIR/u.txt
fi
if [ -f $DIR/data ]; then age=$(( $(date +%s) - $(stat -c %Y $DIR/data) )); else age=999999; fi
if [ $age -gt 21600 ] && ! tmux has-session -t anotherme-disk 2>/dev/null; then
  cat > $DIR/run.sh <<'EOS'
{chr(10).join(script)}
EOS
  tmux new-session -d -s anotherme-disk 'cd /tmp/anotherme-disk && bash run.sh'
fi
tmux has-session -t anotherme-disk 2>/dev/null && scanning=1 || scanning=0
if [ -f $DIR/data ]; then echo '##meta'; stat -c %Y $DIR/data; echo 1; echo $scanning; cat $DIR/data
else
  echo '##meta'
  stamp=$(stat -c %Y $DIR/df.txt $DIR/p.txt $DIR/u.txt 2>/dev/null | sort -n | tail -1)
  echo ${{stamp:-0}}
  echo 0
  echo $scanning
  echo '##df'; cat $DIR/df.txt 2>/dev/null
  echo '##projects'; cat $DIR/p.txt 2>/dev/null
  echo '##users'; cat $DIR/u.txt 2>/dev/null
fi
"""
    try:
        out = run(cfg, server, cmd, timeout=60)
    except RemoteError as e:
        res = {"server": server, "ok": False, "error": str(e), "disks": []}
        _cache[cache_key] = (time.time(), res)
        return res

    def mb(v: str) -> int | None:
        """df/du 带单位后缀的数值（7266783M、12G），统一换成整数 MB。"""
        v = v.strip()
        mul = 1
        if v.endswith("M"):
            v = v[:-1]
        elif v.endswith("G"):
            v, mul = v[:-1], 1024
        try:
            return int(float(v) * mul)
        except ValueError:
            return None

    cap, per_disk = {}, {d: {"users": [], "projects": []} for d in disks}
    section, snap, final, scanning, meta_n = None, 0, False, False, 0
    for line in out.splitlines():
        if line.startswith("##"):
            section = line[2:].strip()
            continue
        if section == "meta":
            meta_n += 1
            if meta_n == 1 and line.strip().isdigit():
                snap = int(line.strip())
            elif meta_n == 2:
                final = line.strip() == "1"
            elif meta_n == 3:
                scanning = line.strip() == "1"
            continue
        if section == "df":
            # target size used avail（单位 M）
            f = line.split()
            if len(f) >= 4 and mb(f[1]) is not None:
                total, used, free = mb(f[1]), mb(f[2]), mb(f[3])
                cap[f[0]] = {"total_gb": round(total / 1024, 1),
                             "used_gb": round(used / 1024, 1),
                             "free_gb": round(free / 1024, 1)}
            continue
        f = line.split(None, 1)
        if len(f) != 2 or mb(f[0]) is None:
            continue
        path = f[1].rstrip("/")
        if path in disks or path in me:  # du 给出的目录自己的合计，容量另有 df
            continue
        size = round(mb(f[0]) / 1024, 1)

        def child_of(parents):
            """path 是否是某个 parent 的直接子目录，是则返回 (parent, 子目录名)。"""
            for p in parents:
                if path.startswith(p + "/"):
                    name = path[len(p) + 1:]
                    if "/" not in name:
                        return p, name
            return None, None

        if section == "users":
            disk, name = child_of(disks)
            if disk:
                per_disk[disk]["users"].append({"user": name, "size_gb": size})
        elif section == "projects":
            root, name = child_of(me)
            if root:
                disk = posixpath.dirname(root)
                per_disk[disk]["projects"].append({"project": name, "size_gb": size, "path": path})

    # 自己的目录没单独扫，用名下项目的加和当总量
    for r in me:
        disk = posixpath.dirname(r)
        name = posixpath.basename(r.rstrip("/"))
        rows = per_disk[disk]["users"]
        if not any(u["user"] == name for u in rows):
            total = sum(x["size_gb"] for x in per_disk[disk]["projects"] if x["path"].startswith(r + "/"))
            rows.append({"user": name, "size_gb": round(total, 1)})
    for d in per_disk.values():
        d["users"].sort(key=lambda x: -x["size_gb"])
        d["projects"].sort(key=lambda x: -x["size_gb"])

    res = {"server": server, "ok": True, "checked": snap or time.time(),
           "pending": (not final) or scanning,  # 没扫完，或旧快照还在等后台更新
           "disks": [{"mount": d, **cap.get(d, {}), "users": per_disk[d]["users"],
                      "projects": per_disk[d]["projects"]} for d in disks]}
    if not res["pending"]:
        _cache[cache_key] = (time.time(), res)
    return res


def gpu_detail(cfg: Config, server: str) -> dict:
    """每张卡的利用率、显存、温度，以及卡上每个进程的用户、显存、SM 占用、运行时长和命令。"""
    out = run(cfg, server, GPU_DETAIL, timeout=60)
    gpus, apps, sm, dmon, procs, owners, part = [], [], {}, {}, {}, {}, ""
    for line in out.splitlines():
        if line.startswith("## "):
            part = line[3:].strip()
            continue
        s = line.strip()
        if not s:
            continue
        if part == "gpu":
            f = [x.strip() for x in s.split(",")]
            if len(f) == 7:
                gpus.append({"index": int(f[0]), "uuid": f[1], "name": f[2].replace("NVIDIA ", "").replace("GeForce ", ""),
                             "util": int(f[3]) if f[3].isdigit() else 0, "mem": int(f[4]), "total": int(f[5]),
                             "temp": int(f[6]) if f[6].isdigit() else None, "procs": []})
        elif part == "apps":
            f = [x.strip() for x in s.split(",")]
            if len(f) == 3 and f[0].isdigit():
                apps.append((int(f[0]), f[1], int(f[2]) if f[2].isdigit() else 0))
        elif part == "dmon":
            dmon.update(parse_dmon(s))
        elif part == "sm":
            sm.update(parse_pmon(s))
        elif part == "ps":
            f = s.split(None, 3)
            if len(f) >= 3 and f[0].isdigit():
                procs[int(f[0])] = {"user": f[1], "etimes": int(f[2]) if f[2].isdigit() else 0,
                                    "cmd": f[3] if len(f) > 3 else ""}
        elif part == "cgroup":
            f = s.split()
            if len(f) >= 2 and f[0].isdigit():
                owners[int(f[0])] = f[1]
    by_uuid = {g["uuid"]: g for g in gpus}
    utils = gpu_utils(sm, dmon, {g["index"]: g["util"] for g in gpus})
    for g in gpus:
        g["util"] = utils.get(g["index"], g["util"])
    for pid, uuid, mem in apps:
        g = by_uuid.get(uuid)
        if not g:
            continue
        info = procs.get(pid, {})
        user = info.get("user")
        if not user or user == "?":
            user = owners.get(pid, "?")
        g["procs"].append({"pid": pid, "mem": mem, "sm": sm.get(f"{g['index']}:{pid}"), "user": user,
                           "etimes": info.get("etimes", 0), "cmd": info.get("cmd", "")})
    for g in gpus:
        g.pop("uuid", None)
        g["procs"].sort(key=lambda x: -x["mem"])
    return {"gpus": gpus}
