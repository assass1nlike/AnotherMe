"""启动 AnotherMe：开一个应用窗口，关窗口时缩到托盘，右键托盘图标退出。

服务跑在子进程里（workbench.serve）。窗口进程盯着 workbench/ 和 web/ 下的文件：
改了网页文件只刷新页面；改了 Python 代码就重启服务再刷新页面。窗口和托盘一直不动。

`python -m workbench --browser` 仍按老办法在浏览器里打开，不带自动重启。
"""

import json
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

from . import config
from .config import DATA, ROOT

TITLE = "AnotherMe"
LOG = DATA / "workbench.log"
SHOW_FLAG = DATA / ".show"  # 再次运行 start.bat 时写这个文件，已在运行的窗口看到就把自己拿出来
WATCH = [ROOT / "workbench", ROOT / "web"]
NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def _running(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _post(port: int, path: str, body: dict, timeout: float = 5) -> bool:
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=timeout)
        return True
    except OSError:
        return False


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
    """用 pythonw 启动时没有控制台，把输出写进日志。"""
    if sys.stdout is None or sys.stderr is None:
        DATA.mkdir(parents=True, exist_ok=True)
        f = open(LOG, "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stdout or f
        sys.stderr = sys.stderr or f


def _snapshot() -> dict[str, float]:
    out = {}
    for d in WATCH:
        for f in d.rglob("*"):
            if f.suffix in (".py", ".js", ".html", ".css") and "__pycache__" not in f.parts:
                try:
                    out[str(f)] = f.stat().st_mtime
                except OSError:
                    pass
    return out


class Service:
    """服务子进程：启动、正常退出（跑退出收尾）、快速重启（代码改动时）。"""

    def __init__(self, port: int):
        self.port = port
        self.proc: subprocess.Popen | None = None

    def start(self, wait: float = 30) -> bool:
        log = open(LOG, "a", encoding="utf-8")
        exe = Path(sys.executable)
        if exe.name.lower() == "pythonw.exe":  # 子进程也不要控制台窗口
            exe = exe.with_name("python.exe")
        self.proc = subprocess.Popen([str(exe), "-m", "workbench.serve", str(self.port)], cwd=ROOT,
                                     stdout=log, stderr=log, creationflags=NO_WINDOW)
        end = time.time() + wait
        while time.time() < end:
            if self.proc.poll() is not None:
                return False  # 起不来（多半是代码有语法错误），错误在日志里
            if _running(self.port):
                return True
            time.sleep(0.2)
        return False

    def stop(self, quick: bool, wait: float = 300):
        if not self.proc or self.proc.poll() is not None:
            return
        _post(self.port, "/api/shutdown", {"quick": quick})
        try:
            self.proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def run_browser(port: int):
    import uvicorn
    webbrowser.open(f"http://127.0.0.1:{port}")
    uvicorn.run("workbench.server:app", host="127.0.0.1", port=port)


def _dpi_scale() -> float:
    """声明按显示器 DPI 渲染，并返回缩放比例。

    不声明的话 Windows 会把整个窗口当位图放大（200% 缩放下界面就发虚），
    声明之后 WebView2 按物理像素渲染，字和线条是原生分辨率。
    """
    if sys.platform != "win32":
        return 1.0
    import ctypes
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # per-monitor aware
    except OSError:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except OSError:
            return 1.0
    try:
        return max(1.0, ctypes.windll.user32.GetDpiForSystem() / 96.0)
    except OSError:
        return 1.0


def run_app(port: int):
    import pystray
    import webview

    _dpi_scale()  # 只做声明，尺寸换算交给 pywebview
    svc = Service(port)
    svc.start()
    url = f"http://127.0.0.1:{port}"
    state = {"quitting": False}
    # pywebview 自己按 DPI 换算尺寸，这里给逻辑尺寸即可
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
        svc.stop(quick=False)  # 正常退出：等档案同步、整理个人记忆
        icon.stop()
        win.destroy()

    def watch():
        """盯文件改动；再次运行 start.bat 时把窗口拿出来。"""
        before = _snapshot()
        while not state["quitting"]:
            time.sleep(1)
            if SHOW_FLAG.exists():
                SHOW_FLAG.unlink(missing_ok=True)
                show()
            now = _snapshot()
            changed = [f for f in now if now[f] != before.get(f)]
            if not changed:
                continue
            time.sleep(0.8)  # 一次保存常常连着写几个文件，等它写完
            now = _snapshot()
            changed = [f for f in now if now[f] != before.get(f)]
            before = now
            if any(f.endswith(".py") for f in changed):
                svc.stop(quick=True, wait=30)
                svc.start()
            try:
                win.evaluate_js("location.reload()")
            except Exception:
                pass

    win.events.closing += on_closing
    icon = pystray.Icon("AnotherMe", _icon_image(), TITLE, menu=pystray.Menu(
        pystray.MenuItem("打开 AnotherMe", show, default=True),
        pystray.MenuItem("退出", quit_app),
    ))
    icon.run_detached()
    threading.Thread(target=watch, daemon=True).start()
    webview.start()
    if not state["quitting"]:  # 窗口意外没了（比如系统关机）：也走一遍收尾
        quit_app(icon)


def main():
    _quiet_console()
    port = config.load().port
    if "--browser" in sys.argv:
        run_browser(port)
        return
    if _running(port):  # 已经开着：让它把窗口拿出来
        DATA.mkdir(parents=True, exist_ok=True)
        SHOW_FLAG.write_text("", encoding="utf-8")
        return
    run_app(port)


if __name__ == "__main__":
    main()
