"""启动 AnotherMe：后台起服务，前台开一个应用窗口，关窗口时缩到托盘，右键托盘图标退出。

`python -m workbench --browser` 仍按老办法在浏览器里打开。
"""

import json
import socket
import sys
import threading
import time
import urllib.request
import webbrowser

import uvicorn

from . import config
from .config import DATA

TITLE = "AnotherMe"
LOG = DATA / "workbench.log"


def _running(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _poke(port: int) -> None:
    """已经有一个在跑：让它把窗口拿出来。"""
    try:
        urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{port}/api/show", data=b"{}",
                                                      headers={"Content-Type": "application/json"}), timeout=5)
    except OSError:
        pass


def _icon_image():
    from PIL import Image, ImageDraw, ImageFont
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((2, 2, 62, 62), radius=14, fill=(32, 37, 47, 255), outline=(159, 192, 234, 255), width=3)
    try:
        font = ImageFont.truetype("segoeuib.ttf", 40)
    except OSError:
        font = ImageFont.load_default()
    d.text((32, 33), "A", font=font, fill=(217, 222, 231, 255), anchor="mm")
    return img


def _quiet_console():
    """用 pythonw 启动时没有控制台，把输出写进日志，免得 uvicorn 往 None 里写报错。"""
    if sys.stdout is None or sys.stderr is None:
        DATA.mkdir(parents=True, exist_ok=True)
        f = open(LOG, "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stdout or f
        sys.stderr = sys.stderr or f


def run_browser(port: int):
    webbrowser.open(f"http://127.0.0.1:{port}")
    uvicorn.run("workbench.server:app", host="127.0.0.1", port=port)


def run_app(port: int):
    import pystray
    import webview

    from . import server as srv

    url = f"http://127.0.0.1:{port}"
    server = uvicorn.Server(uvicorn.Config(srv.app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)

    state = {"quitting": False}
    win = webview.create_window(TITLE, url, width=1360, height=860, min_size=(900, 600))

    def show(*_):
        win.show()
        win.restore()

    def on_closing():
        if state["quitting"]:
            return True
        win.hide()  # 点叉只是收起来，后台继续跑
        return False

    def quit_app(icon, _item=None):
        if state["quitting"]:
            return
        state["quitting"] = True
        icon.title = f"{TITLE}：正在整理记忆后退出…"
        win.hide()
        server.should_exit = True  # 触发服务的退出收尾：等档案同步、整理个人记忆
        thread.join(timeout=300)
        icon.stop()
        win.destroy()

    win.events.closing += on_closing
    srv.app.state.show = show  # 再次运行 start.bat 时，由 /api/show 把窗口拿出来

    icon = pystray.Icon("AnotherMe", _icon_image(), TITLE, menu=pystray.Menu(
        pystray.MenuItem("打开 AnotherMe", show, default=True),
        pystray.MenuItem("退出", quit_app),
    ))
    icon.run_detached()
    webview.start()
    if not state["quitting"]:  # 窗口意外没了（比如系统关机）：也走一遍收尾
        quit_app(icon)


def main():
    _quiet_console()
    port = config.load().port
    if _running(port):
        _poke(port)
        return
    if "--browser" in sys.argv:
        run_browser(port)
    else:
        run_app(port)


if __name__ == "__main__":
    main()
