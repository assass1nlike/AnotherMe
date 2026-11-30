"""对话内核：Claude 模型走 Claude Code（Agent SDK），GPT 模型走 Codex CLI。

两边都通过主程序自己的 /mcp 端点调 AnotherMe 的工具，自带工具全部开放。
一段对话对应一个引擎会话（会话 id 存在 data/context.json），压缩和缓存交给引擎；
点“新对话”就丢掉会话 id，下一轮开新会话。

每轮通过 on_event 往外报流式事件：
  {"type": "text", "delta": str}
  {"type": "tool", "name": str, "args": dict}
  {"type": "tool_done", "name": str, "error": bool}
"""

import asyncio
import glob
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

from .config import DATA, Config, ModelCfg

NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
MCP = "anotherme"
# 桌面端给子进程设的环境变量，带着它们 CLI 会以为自己由桌面端托管
from .ccsessions import HOSTED_ENV  # noqa: E402


def kind(m: ModelCfg) -> str:
    """按模型配置决定用哪个引擎：provider 为 gemini 的走 Antigravity，其余按 协议名 推。"""
    if m.provider == "gemini":
        return "gemini"
    return "claude" if m.provider == "anthropic" else "codex"


def _mcp_url(cfg: Config) -> str:
    return f"http://127.0.0.1:{cfg.port}/mcp/"


def _clean_env() -> dict:
    return {k: v for k, v in os.environ.items() if k not in HOSTED_ENV}


class Stop:
    """前端点停止时置位；引擎各自用它中断。"""

    def __init__(self):
        self.ev = threading.Event()
        self.hooks: list = []

    def set(self):
        self.ev.set()
        for h in list(self.hooks):
            try:
                h()
            except Exception as e:
                print(f"[stop] 钩子出错：{type(e).__name__}: {e}", flush=True)

    def __bool__(self):
        return self.ev.is_set()


# ---------- Claude Code ----------

def _claude_settings(m: ModelCfg) -> Path:
    """~/.claude/settings.json 的 env 会覆盖环境变量（用户在那里配过别的中转），
    用 --settings 指定接口，它的优先级更高。凭据写在 data/ 下，不出现在命令行里。"""
    env = {"ANTHROPIC_AUTH_TOKEN": m.key()}
    if m.base_url:
        env["ANTHROPIC_BASE_URL"] = m.base_url
    f = DATA / "engine_claude_settings.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"env": env}), encoding="utf-8")
    return f


def claude_turn(cfg: Config, m: ModelCfg, system: str, prompt: str, session: str, effort: str,
                cwd: str, on_event, stop: Stop) -> tuple[str, str]:
    """跑一轮，返回 (回复, 会话 id)。"""
    from claude_agent_sdk import (AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, ResultMessage,
                                  StreamEvent, TextBlock, ToolResultBlock, ToolUseBlock, UserMessage)
    sysfile = DATA / "engine_system.md"
    sysfile.write_text(system, encoding="utf-8")
    env = _clean_env()
    env.pop("ANTHROPIC_API_KEY", None)
    env["ANTHROPIC_AUTH_TOKEN"] = m.key()
    if m.base_url:
        env["ANTHROPIC_BASE_URL"] = m.base_url
    opts = ClaudeAgentOptions(
        system_prompt={"type": "preset", "preset": "claude_code"},
        # 提示词有两三万字，走文件，避开 Windows 命令行长度上限
        extra_args={"append-system-prompt-file": str(sysfile)},
        mcp_servers={MCP: {"type": "http", "url": _mcp_url(cfg)}},
        permission_mode="bypassPermissions",
        resume=session or None,
        model=m.model,
        effort=effort or None,
        cwd=cwd,
        env=env,
        settings=str(_claude_settings(m)),
        setting_sources=[],  # 不读用户自己的 Claude Code 配置和 CLAUDE.md，AnotherMe 用自己的规则
        include_partial_messages=True,
    )
    out = {"texts": [], "result": "", "sid": session, "names": {}, "err": ""}

    async def run():
        async with ClaudeSDKClient(options=opts) as client:
            loop = asyncio.get_running_loop()
            hook = lambda: asyncio.run_coroutine_threadsafe(client.interrupt(), loop)  # noqa: E731
            stop.hooks.append(hook)
            try:
                await client.query(prompt)
                async for msg in client.receive_response():
                    if stop:  # 点了停止：不等 SDK 回收尾消息，直接退出，退出时会关掉 Claude Code 子进程
                        break
                    if isinstance(msg, StreamEvent):
                        e = msg.event
                        if e.get("type") == "content_block_delta" and e.get("delta", {}).get("type") == "text_delta":
                            out["partial"] = out.get("partial", "") + e["delta"]["text"]
                            on_event({"type": "text", "delta": e["delta"]["text"]})
                    elif isinstance(msg, AssistantMessage):
                        for b in msg.content:
                            if isinstance(b, TextBlock):
                                out["texts"].append(b.text)
                            elif isinstance(b, ToolUseBlock):
                                out["names"][b.id] = b.name
                                on_event({"type": "tool", "name": _short(b.name), "args": b.input})
                    elif isinstance(msg, UserMessage) and isinstance(msg.content, list):
                        for b in msg.content:
                            if isinstance(b, ToolResultBlock):
                                on_event({"type": "tool_done", "name": _short(out["names"].get(b.tool_use_id, "")),
                                          "error": bool(b.is_error)})
                    elif isinstance(msg, ResultMessage):
                        out["sid"] = msg.session_id or out["sid"]
                        out["result"] = msg.result or ""
                        if msg.is_error:
                            out["err"] = msg.result or msg.subtype
            finally:
                stop.hooks.remove(hook)

    asyncio.run(run())
    reply = out["result"] or "\n\n".join(out["texts"]) or (out.get("partial", "") if stop else "")
    if stop:
        reply = (reply + "\n\n" if reply else "") + "（已停止）"
    elif out["err"] and not out["texts"]:
        reply = f"调用模型失败：{out['err']}"
    return reply, out["sid"]


def _short(name: str) -> str:
    """mcp__anotherme__get_state 显示成 get_state。"""
    return name.split("__", 2)[-1] if name.startswith(f"mcp__{MCP}__") else name


# ---------- Codex ----------

def _codex_exe() -> list[str]:
    """npm 装的 codex 是个 .cmd，经它转发时 cmd.exe 会搅乱长参数里的换行和引号，直接找原生 exe。"""
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", "")) / "npm" / "node_modules" / "@openai" / "codex"
        hits = glob.glob(str(base / "node_modules" / "@openai" / "codex-win32-*" / "vendor" / "*" / "bin" / "codex.exe"))
        if hits:
            return [hits[0]]
    return ["codex"]


def codex_turn(cfg: Config, m: ModelCfg, system: str, prompt: str, session: str, effort: str,
               cwd: str, on_event, stop: Stop) -> tuple[str, str]:
    eff = {"max": "xhigh"}.get(effort, effort)
    toml = lambda s: json.dumps(s, ensure_ascii=False)  # noqa: E731  JSON 字符串也是合法的 TOML 字符串
    opts = ["--json", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox",
            "-c", f"developer_instructions={toml(system)}",
            "-c", f"mcp_servers.{MCP}.url={toml(_mcp_url(cfg))}"]
    if m.model:
        opts += ["-m", m.model]
    if eff:
        opts += ["-c", f"model_reasoning_effort={toml(eff)}"]
    args = _codex_exe() + ["exec"] + (["resume"] + opts + [session, "-"] if session else opts + ["-C", cwd, "-"])
    p = subprocess.Popen(args, cwd=cwd, env=_clean_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, creationflags=NO_WINDOW)
    stop.hooks.append(p.kill)
    err_lines: list[str] = []
    threading.Thread(target=lambda: err_lines.extend(p.stderr.read().decode("utf-8", "replace").splitlines()),
                     daemon=True).start()
    try:
        p.stdin.write(prompt.encode("utf-8"))
        p.stdin.close()
        sid, texts, err = session, [], ""
        for raw in p.stdout:
            try:
                o = json.loads(raw)
            except ValueError:
                continue
            t, item = o.get("type", ""), o.get("item") or {}
            it = item.get("type", "")
            if t == "thread.started":
                sid = o.get("thread_id") or sid
            elif t == "item.started" and it in ("mcp_tool_call", "command_execution", "web_search", "file_change"):
                on_event({"type": "tool", "name": _codex_tool(item), "args": item.get("arguments") or {}})
            elif t == "item.completed":
                if it == "agent_message":
                    texts.append(item.get("text", ""))
                    on_event({"type": "text", "delta": item.get("text", "") + "\n\n"})
                elif it in ("mcp_tool_call", "command_execution", "web_search", "file_change"):
                    on_event({"type": "tool_done", "name": _codex_tool(item),
                              "error": item.get("status") == "failed" or bool(item.get("error"))})
            elif t in ("error", "turn.failed"):
                err = str(o.get("message") or (o.get("error") or {}).get("message") or o)[:400]
        p.wait()
    finally:
        stop.hooks.remove(p.kill)
    reply = "\n\n".join(x for x in texts if x)
    if not reply:
        reply = "（已停止）" if stop else f"调用模型失败：{err or ' '.join(err_lines[-5:])[:400]}"
    return reply, sid


def _codex_tool(item: dict) -> str:
    match item.get("type"):
        case "mcp_tool_call": return item.get("tool", "")
        case "command_execution": return "shell"
        case "web_search": return "web_search"
        case _: return "edit"


def gemini_turn(cfg: Config, m: ModelCfg, system: str, prompt: str, session: str, effort: str,
                cwd: str, on_event, stop: Stop, use_mcp: bool = True) -> tuple[str, str]:
    """Gemini 走 Antigravity 的 agentapi。它没有系统提示词入口，规则只能并进这条消息里。
    use_mcp 为真时，只在建这一轮会话的瞬间挂上 AnotherMe 的 MCP，用完立刻还原。"""
    from . import gemini
    text = prompt if session else f"{system}\n\n---\n\n{prompt}"
    cid, reply = gemini.turn(session, text, m.model, on_event, lambda: bool(stop),
                             port=cfg.port if use_mcp else 0)
    return reply, cid


def run(cfg: Config, m: ModelCfg, system: str, prompt: str, session: str, effort: str, cwd: str,
        on_event, stop: Stop, use_mcp: bool = True) -> tuple[str, str]:
    if kind(m) == "gemini":
        return gemini_turn(cfg, m, system, prompt, session, effort, cwd, on_event, stop, use_mcp)
    fn = claude_turn if kind(m) == "claude" else codex_turn
    return fn(cfg, m, system, prompt, session, effort, cwd, on_event, stop)
