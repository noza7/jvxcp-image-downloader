# -*- coding: utf-8 -*-
"""本地服务：提供新架构版界面与接口，调用 core.pipeline 执行任务。"""
import os
import sys
import json
import threading
import webbrowser
from urllib.parse import urlparse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from core import site, pipeline  # noqa: E402

STATE = {"running": False, "logs": [], "result": None, "cancel": False}
LOCK = threading.Lock()


def add_log(msg):
    with LOCK:
        STATE["logs"].append(str(msg))
        if len(STATE["logs"]) > 1500:
            STATE["logs"] = STATE["logs"][-1500:]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path, ctype):
        with open(path, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length", "0") or 0)
        return json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html", "/ui.html"):
            self._send_file(os.path.join(ROOT, "web", "ui.html"), "text/html; charset=utf-8")
            return
        if path == "/api/status":
            with LOCK:
                self._send({"running": STATE["running"], "logs": STATE["logs"],
                            "result": STATE["result"], "default_out": pipeline.DEFAULT_OUT,
                            "shortcuts": [pipeline.DEFAULT_OUT,
                                          r"E:\武当休闲山庄\道友相册",
                                          r"E:\武当休闲山庄\国艺经典"]})
            return
        self._send({"ok": False, "error": "404"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            data = self._body()
        except Exception as e:
            self._send({"ok": False, "error": "请求格式错误：" + str(e)}, 400)
            return
        if path == "/api/start":
            with LOCK:
                if STATE["running"]:
                    self._send({"ok": False, "error": "已有任务正在运行，请稍候"})
                    return
            try:
                site.parse_target(str(data.get("url", "")))
                if str(data.get("pages", "")).strip():
                    site.parse_page_spec(data.get("pages"))
                int(data.get("expand_before") or 0)
                int(data.get("expand_after") or 0)
                int(data.get("min_side") or 400)
                int(data.get("min_kb") or 30)
            except Exception as e:
                self._send({"ok": False, "error": str(e)})
                return
            with LOCK:
                STATE["running"] = True
                STATE["logs"] = []
                STATE["result"] = None
                STATE["cancel"] = False
            threading.Thread(target=worker, args=(data,), daemon=True).start()
            self._send({"ok": True})
            return
        if path == "/api/cancel":
            with LOCK:
                if STATE["running"]:
                    STATE["cancel"] = True
                    self._send({"ok": True})
                else:
                    self._send({"ok": False, "error": "当前没有运行中的任务"})
            return
        if path == "/api/open":
            d = str(data.get("path", "")).strip()
            if d and os.path.isdir(d):
                os.startfile(d)
                self._send({"ok": True})
            else:
                self._send({"ok": False, "error": "目录不存在"})
            return
        self._send({"ok": False, "error": "404"}, 404)


def worker(params):
    try:
        res = pipeline.run_job(params, log=add_log, cancel=lambda: STATE["cancel"])
        STATE["result"] = res
    except Exception as e:
        add_log("错误：" + str(e))
        STATE["result"] = {"error": str(e)}
    finally:
        STATE["running"] = False


def main():
    server = None
    for port in range(18790, 18811):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if server is None:
        print("无法启动本地服务：端口均被占用")
        return
    with open(os.path.join(ROOT, ".port"), "w", encoding="ascii") as f:
        f.write(str(server.server_address[1]))
    with open(os.path.join(ROOT, ".pid"), "w", encoding="ascii") as f:
        f.write(str(os.getpid()))
    url = "http://127.0.0.1:%d/" % server.server_address[1]
    print("新版图片下载器已启动：" + url)
    threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    server.serve_forever()


if __name__ == "__main__":
    main()