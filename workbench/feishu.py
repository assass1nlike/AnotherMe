"""飞书：日程只读查询，走本机的 lark-cli。

先在终端运行一次 `lark-cli auth login` 完成授权；日历还需要 calendar:calendar.event:read 权限，
用 `lark-cli auth login --scope "calendar:calendar.event:read"` 补上。
lark-cli 不在 PATH 里时，在 config.toml 的 [feishu] 里填 lark 的完整路径。
"""

import json
import os
import shutil
import subprocess


def _cli() -> str:
    from . import config
    c = getattr(config.load(), "feishu", {}) or {}
    exe = c.get("lark") or shutil.which("lark-cli") or shutil.which("lark")
    if not exe:
        raise RuntimeError("找不到 lark-cli，请安装后用 `lark-cli auth login` 登录，"
                           "或在 config.toml 的 [feishu] 里填 lark = \"完整路径\"")
    return exe


def _run(args: list[str], timeout: int = 30) -> dict:
    p = subprocess.run([_cli(), *args], capture_output=True, timeout=timeout,
                       creationflags=0x08000000 if os.name == "nt" else 0)
    out = p.stdout.decode("utf-8", "replace").strip()
    try:
        data = json.loads(out)
    except ValueError:
        err = p.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError((err or out or "lark-cli 没有输出")[:400])
    if isinstance(data, dict) and data.get("ok") is False:
        e = data.get("error") or {}
        msg = e.get("message") or str(e)
        hint = e.get("hint")
        raise RuntimeError(msg + (f"\n{hint}" if hint else ""))
    return data


def _events(items: list[dict]) -> list[str]:
    lines = []
    for it in items:
        start = (it.get("start_time") or {})
        s = start.get("datetime") or start.get("date") or ""
        s = s.replace("T", " ")[:16]
        end = (it.get("end_time") or {})
        e = (end.get("datetime") or end.get("date") or "").replace("T", " ")[:16]
        loc = it.get("location", {}).get("name") if isinstance(it.get("location"), dict) else ""
        title = it.get("summary") or "（无标题）"
        lines.append(f"{s} 到 {e}  {title}" + (f"  @{loc}" if loc else ""))
    return lines


def agenda(start: str = "", end: str = "") -> str:
    """查日程。start/end 给 ISO 日期或时间，如 2026-11-13、2026-11-13T14:00:00+08:00。"""
    args = ["calendar", "+agenda", "--format", "json"]
    if start:
        args += ["--start", start]
    if end:
        args += ["--end", end]
    data = _run(args, timeout=45)
    items = data.get("data", {}).get("items") if isinstance(data.get("data"), dict) else data.get("items")
    items = items or []
    return "\n".join(_events(items)) or "这段时间没有日程"


def search(keyword: str, start: str = "", end: str = "") -> str:
    args = ["calendar", "+search-event", "--query", keyword, "--format", "json"]
    if start:
        args += ["--start", start]
    if end:
        args += ["--end", end]
    data = _run(args, timeout=45)
    items = data.get("data", {}).get("items") if isinstance(data.get("data"), dict) else data.get("items")
    items = items or []
    return "\n".join(_events(items)) or f"没有和“{keyword}”有关的日程"


def upcoming(days: int = 7) -> str:
    from datetime import date, timedelta
    today = date.today()
    return agenda(today.isoformat(), (today + timedelta(days=days)).isoformat())
