"""把 AnotherMe 的工具做成 MCP 服务，挂在主程序端口的 /mcp 上。

Claude Code 和 Codex 都通过它调这些工具，两边共用一套工具、一份状态。
工具执行是同步的（很多要走 ssh），放到线程里跑，不堵事件循环。
"""

from contextlib import AsyncExitStack

import anyio
import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

from . import agent as agent_mod

NAME = "anotherme"


def build(agent) -> StreamableHTTPSessionManager:
    tools = [types.Tool(name=t["name"], description=t["description"], input_schema=t["parameters"])
             for t in agent_mod.TOOLS]

    async def list_tools(ctx, params):
        return types.ListToolsResult(tools=tools)

    async def call_tool(ctx, params):
        name, args = params.name, dict(params.arguments or {})
        try:
            out = await anyio.to_thread.run_sync(lambda: agent.execute(name, args))
            err = False
        except Exception as e:
            out, err = f"出错：{type(e).__name__}: {e}", True
        return types.CallToolResult(content=[types.TextContent(type="text", text=out)], is_error=err)

    srv = Server(NAME, on_list_tools=list_tools, on_call_tool=call_tool)
    return StreamableHTTPSessionManager(srv, stateless=True, json_response=True)


def mount(app, agent):
    """在 FastAPI 上挂 /mcp。会话管理器要在服务的生命周期里跑着。"""
    mgr = build(agent)
    stack = AsyncExitStack()

    @app.on_event("startup")
    async def _start():
        await stack.enter_async_context(mgr.run())

    @app.on_event("shutdown")
    async def _stop():
        await stack.aclose()

    async def asgi(scope, receive, send):
        await mgr.handle_request(scope, receive, send)

    app.mount("/mcp", asgi)
