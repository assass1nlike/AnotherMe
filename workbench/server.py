import threading
import time

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import ask, config, core, engines, jobs, mcptools, memlearn, memory, models, remote
from .agent import Agent

cfg = config.load()
models.with_discovered(cfg)
core.init()
agent = Agent(cfg)
app = FastAPI(title="AnotherMe")
WEB = config.ROOT / "web"
app.mount("/static", StaticFiles(directory=WEB), name="static")


@app.middleware("http")
async def _no_cache_static(request: Request, call_next):
    """窗口会缓存页面脚本，改了前端却还跑旧代码，静态文件一律不缓存。"""
    resp = await call_next(request)
    if request.url.path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp
mcptools.mount(app, agent)  # 引擎通过 /mcp 调 AnotherMe 的工具
_running: dict = {}  # 正在跑的那一轮的 Stop，供停止按钮用


@app.exception_handler(core.Error)
async def _biz_error(_: Request, e: core.Error):
    return JSONResponse({"error": str(e)}, status_code=400)


@app.get("/")
def index():
    return FileResponse(WEB / "index.html")


@app.on_event("shutdown")
def _flush_memory():
    """退出前先把后台的档案任务跑完，再把这段对话整理进个人档案。
    来不及的，下次启动接着补。代码改动触发的重启不做这些，留给真正退出时。"""
    if getattr(app.state, "quick_exit", False):
        return
    try:
        memory.wait(120)
    except Exception:
        pass
    try:
        memlearn.finish(cfg)
    except Exception:
        pass


class ShutdownIn(BaseModel):
    quick: bool = False


@app.post("/api/shutdown")
def shutdown(b: ShutdownIn, request: Request):
    """窗口进程用来关掉服务。quick=true 时是代码改动后的重启，跳过退出收尾。"""
    if request.client and request.client.host not in ("127.0.0.1", "::1", "localhost", "testclient"):
        raise core.Error("只接受本机的请求")
    srv = getattr(app.state, "server", None)
    if not srv:
        return {"ok": False}
    app.state.quick_exit = b.quick
    srv.should_exit = True
    return {"ok": True}


@app.get("/api/state")
def state():
    st = core.state()
    for p in st["projects"]:
        p["summary"] = memory.section(p["name"], "一句话")
        p["job"] = memory.jobs.get(p["name"])
    return {**st, "models": [{"name": m.name, "label": f"{m.name} · {m.model}", "model": m.model}
                             for m in cfg.models], "default_model": cfg.default_model,
            "servers": [s.name for s in cfg.servers]}


@app.get("/api/project/{pid}/dossier")
def get_dossier(pid: int):
    p = core.get_project(pid)
    return {**p, "content": memory.read(p["name"]), "job": memory.jobs.get(p["name"])}


class DossierIn(BaseModel):
    content: str


@app.post("/api/project/{pid}/dossier")
def save_dossier(pid: int, b: DossierIn):
    p = core.get_project(pid)
    memory.write(p["name"], b.content)
    return {"ok": True}


class ProjectIn(BaseModel):
    name: str
    server: str
    path: str


@app.post("/api/project")
def add_project(b: ProjectIn):
    cfg.server(b.server)
    p = core.upsert_project(b.name.strip(), b.server, b.path.strip().rstrip("/"))
    memory.run_job(cfg, p["name"], "build", memory.build)
    core.add_message("note", f"添加项目 {p['name']}（{b.server}:{p['path']}），开始建档")
    return p


class SyncIn(BaseModel):
    full: bool = False


@app.post("/api/project/{pid}/sync")
def sync_project(pid: int, b: SyncIn):
    p = core.get_project(pid)
    if b.full or not p["synced_commit"]:
        started = memory.run_job(cfg, p["name"], "build", memory.build)
    else:
        started = memory.run_job(cfg, p["name"], "sync", memory.sync)
    if not started:
        raise core.Error("这个项目的档案已经在更新了")
    return {"ok": True}


class SwitchIn(BaseModel):
    to_task: int | None = None
    stop_at: str = ""
    next_step: str = ""
    reason: str = ""
    reason_text: str = ""


@app.post("/api/switch")
def switch(b: SwitchIn):
    target = core.switch(b.to_task, b.stop_at, b.next_step, b.reason, b.reason_text)
    to = f"切到 #{target['id']} {target['title']}" if target else "暂停"
    core.add_message("note", f"{to}。停在：{b.stop_at or '未填'}；下一步：{b.next_step or '未填'}；"
                             f"原因：{b.reason or '未填'} {b.reason_text}".strip())
    return {"target": target}


class TaskIn(BaseModel):
    title: str
    project: str | None = None
    done_when: str = ""
    estimate_min: int | None = None
    plan: bool = False


@app.post("/api/task")
def add_task(b: TaskIn):
    t = core.add_task(b.title, b.project, b.done_when, b.estimate_min)
    if b.plan and (d := core.active_day()):
        st = core.day_stats(d["id"])
        core.set_plan([x["id"] for x in st["tasks"] if x["planned"]] + [t["id"]])
    core.add_message("note", f"新建任务 #{t['id']} [{t['project']}] {t['title']}" + ("，加入今日计划" if b.plan else ""))
    return t


class TaskPatch(BaseModel):
    status: str | None = None
    title: str | None = None


@app.post("/api/task/{task_id}")
def update_task(task_id: int, b: TaskPatch):
    t = core.update_task(task_id, **b.model_dump())
    if b.status:
        core.add_message("note", f"任务 #{task_id} {t['title']} 标为 {b.status}")
    return t


class InboxIn(BaseModel):
    text: str


@app.post("/api/inbox")
def add_inbox(b: InboxIn):
    return core.add_inbox(b.text)


@app.post("/api/inbox/{item_id}/close")
def close_inbox(item_id: int):
    core.close_inbox(item_id)
    return {"ok": True}


class ChatIn(BaseModel):
    text: str
    model: str | None = None
    effort: str = ""
    use_mcp: bool = True


@app.post("/api/chat")
def chat(b: ChatIn):
    return agent.chat(b.text, b.model, b.effort, use_mcp=b.use_mcp)


@app.post("/api/chat/stream")
def chat_stream(b: ChatIn):
    """同 /api/chat，但边跑边以 SSE 推送文字和工具调用，最后一条是 {"type": "done", ...}。"""
    import json
    import queue
    q: queue.Queue = queue.Queue()
    stop = engines.Stop()

    def work():
        _running["stop"] = stop
        try:
            res = agent.chat(b.text, b.model, b.effort, on_event=q.put, stop=stop, use_mcp=b.use_mcp)
            q.put({"type": "done", **res})
        except Exception as e:
            q.put({"type": "done", "reply": f"出错：{e}", "tools": []})
        finally:
            if _running.get("stop") is stop:
                _running.pop("stop", None)

    threading.Thread(target=work, daemon=True).start()

    def gen():
        while True:
            try:
                e = q.get(timeout=15)
            except queue.Empty:
                yield ": keep-alive\n\n"
                continue
            yield "data: " + json.dumps(e, ensure_ascii=False, default=str) + "\n\n"
            if e["type"] == "done":
                return

    return StreamingResponse(gen(), media_type="text/event-stream")


@app.post("/api/chat/stop")
def chat_stop():
    s = _running.get("stop")
    if s is not None:  # Stop 的 __bool__ 表示“已被停止”，不能直接当存在判断
        s.set()
    return {"ok": s is not None}


@app.post("/api/models/refresh")
def refresh_models():
    global cfg, agent
    msg = models.refresh(cfg)
    cfg = models.with_discovered(config.load())
    agent = Agent(cfg)
    return {"result": msg, "count": len(cfg.models)}


@app.post("/api/flush")
def flush_memory():
    return {"result": memlearn.finish(cfg, timeout=120)}


@app.get("/api/questions")
def questions():
    rows = ask.pending(cfg, 6, mark=False)
    return {"items": [{"id": r["id"], "text": r["text"], "target": r["target"],
                       "options": r.get("options") or [], "multi": bool(r.get("multi"))} for r in rows],
            "total": ask.stats(cfg)}


class AnswerIn(BaseModel):
    text: str


@app.post("/api/questions/{qid}/answer")
def answer_question(qid: int, b: AnswerIn):
    return {"result": ask.answer(cfg, qid, b.text)}


class RewindIn(BaseModel):
    message_id: int


@app.post("/api/rewind")
def rewind(b: RewindIn):
    return {"deleted": core.rewind(b.message_id)}


@app.get("/api/messages")
def messages():
    return core.messages(limit=80)


@app.get("/api/context")
def context():
    return {"after_id": core.context_start()}


@app.post("/api/context/new")
def new_context():
    return {"after_id": core.new_context()}


_job_cache: dict[str, tuple[float, dict]] = {}
_job_lock = threading.Lock()
JOB_TTL = 15  # 秒。前端会轮询，同一个结果别重复去采集


def _server_jobs(s, fresh: bool = False):
    """一台机器的 GPU 和任务。短时间内的重复请求复用上次结果，避免叠加 ssh。"""
    with _job_lock:
        hit = _job_cache.get(s.name)
        if hit and not fresh and time.time() - hit[0] < JOB_TTL:
            return hit[1]
    res = _collect_jobs(s, fresh)
    with _job_lock:
        _job_cache[s.name] = (time.time(), res)
    return res


def _collect_jobs(s, fresh: bool = False):
    st = remote.status(cfg, s.name, max_age=0 if fresh else 30)
    if not st.get("ok"):
        return st
    try:
        raw = remote.sample(cfg, s.name)
        got = jobs.group(cfg, s.name, raw)
        st["task_gpus"] = got["gpus"]
        st["tasks"] = got["tasks"]
        st["pid_task"] = got.get("pid_task", {})
    except Exception as e:
        st["task_error"] = str(e)[:200]
    return st


@app.get("/api/gpus/{name}")
def gpu_detail(name: str):
    try:
        d = remote.gpu_detail(cfg, name)
    except remote.RemoteError as e:
        raise core.Error(str(e))
    hit = _job_cache.get(name)  # 进程属于用户的哪个任务：用最近一次采集的结果
    owners = (hit[1].get("pid_task") or {}) if hit else {}
    for g in d["gpus"]:
        for pr in g["procs"]:
            t = owners.get(pr["pid"]) or owners.get(str(pr["pid"]))
            pr["task"], pr["color"] = (t["name"], t["color"]) if t else ("", "")
    return {"server": name, "ts": time.strftime("%H:%M:%S"), **d}


@app.get("/api/servers")
def servers(fresh: bool = False):
    # 一台一台来。tstar_002 通过 tstar_out 那台跳板机，两台并发会撞上跳板的连接限流
    return [_server_jobs(s, fresh) for s in cfg.servers]


@app.get("/api/disk/{name}")
def disk_usage(name: str):
    """读取服务器磁盘用量，60s 缓存。"""
    try:
        d = remote.disk_usage(cfg, name)
    except remote.RemoteError as e:
        raise core.Error(str(e))
    return d


@app.get("/api/days")
def days():
    return core.recent_days(14)
