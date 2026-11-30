"""只跑服务、不开窗口：由应用窗口进程作为子进程拉起，代码改了就被它重启。

`python -m workbench.serve <端口>`
"""

import sys

import uvicorn

from . import config


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else config.load().port
    from . import server as srv
    server = uvicorn.Server(uvicorn.Config(srv.app, host="127.0.0.1", port=port, log_level="warning"))
    srv.app.state.server = server  # /api/shutdown 通过它让服务正常退出，跑完退出收尾
    server.run()


if __name__ == "__main__":
    main()
