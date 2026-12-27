# -*- coding: utf-8 -*-
"""图片下载器本地服务：提供 HTML 界面并调用 engine 执行可断点续传的下载任务。"""
import os
import sys
import json
import time
import threading
import webbrowser
from urllib.parse import urlparse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
import engine  # noqa: E402

STATE = {"running": False, "logs": [], "result": None, "current": None,
         "pause_reason": "", "progress": None}
LOCK = threading.RLock()
CONTROL = None
LAST_JOB_FILE = os.path.join(ROOT, ".last_job.json")
JOBS_FILE = os.path.join(ROOT, ".last_jobs.json")
LAST_INPUT_FILE = os.path.join(ROOT, ".last_input.json")


def remember_job(out, job_id):
    if not out:
        return
    try:
        with open(LAST_JOB_FILE, "w", encoding="utf-8") as f:
            json.dump({"out": out, "job_id": job_id}, f, ensure_ascii=False)
        known = []
        if os.path.isfile(JOBS_FILE):
            with open(JOBS_FILE, "r", encoding="utf-8") as f:
                known = json.load(f)
        known = [x for x in known if x != out]
        known.insert(0, out)
        with open(JOBS_FILE, "w", encoding="utf-8") as f:
            json.dump(known[:20], f, ensure_ascii=False)
    except Exception:
        pass


def known_outs():
    outs = []
    try:
        with open(JOBS_FILE, "r", encoding="utf-8") as f:
            outs = list(json.load(f))
    except Exception:
        pass
    p = last_job()
    if p.get("out") and p["out"] not in outs:
        outs.append(p["out"])
    if not outs:
        outs.append(engine.DEFAULT_OUT)
    return outs


def last_job():
    try:
        with open(LAST_JOB_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def load_input():
    """读取上次提交的表单输入（链接、页码范围、保存目录、选项）。"""
    try:
        with open(LAST_INPUT_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_input(data):
    """原子持久化当前任务输入，服务/浏览器重启后自动回填。"""
    try:
        tmp = LAST_INPUT_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, LAST_INPUT_FILE)
    except Exception:
        pass


def job_form_values(params):
    """从任务参数/断点记录中还原用户原始输入。"""
    url = str(params.get("url") or "").strip()
    pages = str(params.get("pages") or "").strip()
    out = str(params.get("out") or "").strip()
    dedup = bool(params.get("dedup", True))
    per_topic = bool(params.get("per_topic", True))
    jid = params.get("resume_job_id")
    if jid and out and os.path.isfile(os.path.join(out, ".downloader_state.sqlite")):
        db = engine.StateDB(out, init_schema=False, load_memory=False, busy_timeout=1.5)
        try:
            job = db.get_job(int(jid))
            if job:
                src = job.get("source") or ""
                if src.startswith(("http://", "https://")):
                    url = url or src
                out = job.get("out") or out
                try:
                    opts = json.loads(job.get("options") or "{}")
                except Exception:
                    opts = {}
                if not pages:
                    pages = str(opts.get("pages") or "").strip()
                dedup = bool(opts.get("dedup", dedup))
                per_topic = bool(opts.get("per_topic", per_topic))
        finally:
            db.close()
    prev = load_input()
    if not url.startswith(("http://", "https://")):
        # 重下失败图片等内部任务没有真实链接，沿用上次的链接
        url = prev.get("url", "") if not url else ""
    if not pages and url and url == prev.get("url"):
        pages = str(prev.get("pages") or "")
    return {"url": url, "pages": pages, "out": out,
            "dedup": dedup, "per_topic": per_topic,
            "ts": int(time.time() * 1000)}


def add_log(msg):
    with LOCK:
        STATE["logs"].append(str(msg))
        if len(STATE["logs"]) > 1500:
            STATE["logs"] = STATE["logs"][-1500:]


def find_resumable():
    """在最近使用的输出目录中查找可恢复任务。"""
    p = last_job()
    out = p.get("out") or engine.DEFAULT_OUT
    if not os.path.isfile(os.path.join(out, ".downloader_state.sqlite")):
        return None
    db = engine.StateDB(out, init_schema=False, load_memory=False, busy_timeout=1.5)
    try:
        job = db.resumable_job()
        if job:
            job["stats"] = db.job_stats(job["id"])
            job["out"] = out
            return job
    finally:
        db.close()
    return None


def job_progress(out, job_id):
    if not job_id or not out or not os.path.isfile(os.path.join(out, ".downloader_state.sqlite")):
        return None
    db = engine.StateDB(out, init_schema=False, load_memory=False, busy_timeout=1.5)
    try:
        job = db.get_job(int(job_id))
        stats = db.job_stats(int(job_id))
        if not job:
            return None
        try:
            pages = json.loads(job.get("pages_json") or "[]")
        except Exception:
            pages = []
        return {"job_id": job["id"], "status": job["status"], "source": job["source"],
                "out": job["out"], "note": job["note"], "current_title": job["current_title"],
                "pages": pages, "done_pages": job["done_pages"],
                "topics_done": job["topics_done"], "stats": stats}
    finally:
        db.close()


def resumable_info():
    job = find_resumable()
    if not job:
        return None
    return {"job_id": job["id"], "source": job["source"], "out": job["out"],
            "status": job["status"], "note": job["note"],
            "pages": json.loads(job.get("pages_json") or "[]"),
            "done_pages": job["done_pages"], "topics_done": job["topics_done"],
            "stats": job["stats"]}


def active_out():
    with LOCK:
        if STATE["current"] and STATE["current"].get("out"):
            return STATE["current"]["out"]
    return (load_input().get("out") or last_job().get("out") or engine.DEFAULT_OUT)


def failure_info(out=None):
    out = out or active_out()
    if not out or not os.path.isdir(out):
        return {"out": out or "", "count": 0, "file": "", "items": []}
    try:
        return engine.failure_summary(out)
    except Exception:
        return {"out": out, "count": 0, "file": "", "items": []}


def worker(params, control):
    global CONTROL
    res = None
    try:
        if params.get("_mode") == "retry":
            res = engine.retry_failures(params.get("out") or engine.DEFAULT_OUT,
                                        log=add_log, control=control)
        else:
            res = engine.run_job(params, log=add_log, control=control)
        with LOCK:
            STATE["result"] = res
            STATE["pause_reason"] = res.get("pause_reason", "")
            if res.get("status") == "paused":
                STATE["progress"] = job_progress(res.get("out") or params.get("out"),
                                                 res.get("job_id"))
        remember_job(res.get("out") or params.get("out", ""), res.get("job_id"))
    except BaseException as e:
        import traceback
        detail = str(e) or type(e).__name__
        add_log("错误：" + detail)
        try:
            with open(os.path.join(ROOT, ".server_error.log"), "a", encoding="utf-8") as f:
                f.write("\n[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), detail))
                traceback.print_exc(file=f)
        except Exception:
            pass
        with LOCK:
            STATE["result"] = {"error": detail, "status": "error"}
    finally:
        with LOCK:
            STATE["running"] = False
        CONTROL = None


def start_worker(params):
    global CONTROL
    control = engine.Control()
    CONTROL = control
    with LOCK:
        STATE["running"] = True
        STATE["logs"] = []
        STATE["result"] = None
        STATE["current"] = params
        STATE["pause_reason"] = ""
        STATE["progress"] = None
    remember_job(params.get("out", ""), params.get("resume_job_id") or "")
    save_input(job_form_values(params))
    threading.Thread(target=worker, args=(params, control), daemon=True).start()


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

    def _body(self):
        n = int(self.headers.get("Content-Length", "0") or 0)
        return json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html", "/ui.html"):
            with open(os.path.join(ROOT, "ui.html"), "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return
        if path == "/api/status":
            with LOCK:
                progress = STATE["progress"]
                if STATE["running"] and CONTROL and CONTROL.job_id:
                    progress = job_progress(CONTROL.out, CONTROL.job_id) or progress
                out = {"running": STATE["running"],
                       "paused": bool(CONTROL and CONTROL.paused),
                       "pause_reason": STATE["pause_reason"] or (CONTROL.pause_reason if CONTROL else ""),
                       "logs": STATE["logs"], "result": STATE["result"],
                       "current": STATE["current"], "progress": progress,
                       "last_input": load_input(),
                       "default_out": engine.DEFAULT_OUT,
                       "shortcuts": [r"E:\武当休闲山庄\下载图片",
                                     r"E:\武当休闲山庄\国艺经典",
                                     r"E:\武当休闲山庄\道友相册"]}
            out["resumable"] = None if out["running"] else resumable_info()
            out["failed"] = failure_info()
            self._send(out)
            return
        self._send({"ok": False, "error": "404"}, 404)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            data = self._body()
        except Exception as e:
            self._send({"ok": False, "error": "请求格式错误：" + str(e)}, 400)
            return
        with LOCK:
            running = STATE["running"]
        if path == "/api/start":
            if running:
                self._send({"ok": False, "error": "已有任务正在运行，请先暂停或停止"})
                return
            url = str(data.get("url", "")).strip()
            out = str(data.get("out", "")).strip() or engine.DEFAULT_OUT
            pages = str(data.get("pages", "")).strip()
            try:
                if url:
                    engine.parse_target(url)
                if pages:
                    engine.parse_page_spec(pages, 200)
            except Exception as e:
                self._send({"ok": False, "error": str(e)})
                return
            params = {"url": url, "out": out, "pages": pages,
                      "dedup": bool(data.get("dedup", True)),
                      "per_topic": bool(data.get("per_topic", True)),
                      "prefer_original": bool(data.get("prefer_original", False)),
                      "show_browser": bool(data.get("show_browser", False))}
            start_worker(params)
            self._send({"ok": True})
            return
        if path == "/api/resume":
            if running:
                # 任务处于暂停态时，点「继续」直接唤醒等待中的工作线程
                if CONTROL and (CONTROL.paused or CONTROL.pause_flag):
                    CONTROL.resume()
                    with LOCK:
                        STATE["pause_reason"] = ""
                    self._send({"ok": True, "continued": True})
                else:
                    self._send({"ok": False, "error": "任务正在运行"})
                return
            job = find_resumable()
            if not job:
                self._send({"ok": False, "error": "没有可恢复的断点"})
                return
            params = {"url": job["source"], "out": job["out"],
                      "resume_job_id": job["id"],
                      "retry_failed": bool(data.get("retry_failed", False)),
                      "show_browser": bool(data.get("show_browser", False))}
            start_worker(params)
            remember_job(job["out"], job["id"])
            self._send({"ok": True, "job_id": job["id"]})
            return
        if path == "/api/failed":
            out = str(data.get("out") or "").strip() or active_out()
            engine.migrate_failed_items(out)
            self._send({"ok": True, "failed": failure_info(out)})
            return
        if path == "/api/retry_failed":
            if running:
                self._send({"ok": False, "error": "任务正在运行"})
                return
            out = str(data.get("out") or "").strip() or active_out()
            engine.migrate_failed_items(out)
            info = engine.failure_summary(out, limit=1)
            if not info["count"]:
                self._send({"ok": False, "error": "没有未正常下载的图片"})
                return
            params = {"_mode": "retry", "url": "", "out": out, "pages": "",
                      "dedup": True, "per_topic": True,
                      "show_browser": bool(data.get("show_browser", False))}
            start_worker(params)
            self._send({"ok": True, "count": info["count"], "out": out})
            return
        if path == "/api/pause":
            with LOCK:
                if STATE["running"] and CONTROL:
                    CONTROL.pause("手动暂停")
                    STATE["pause_reason"] = CONTROL.pause_reason
                    self._send({"ok": True, "pause_reason": CONTROL.pause_reason})
                else:
                    self._send({"ok": False, "error": "当前没有运行中的任务"})
            return
        if path == "/api/cancel":
            with LOCK:
                if STATE["running"] and CONTROL:
                    CONTROL.stop()
                    self._send({"ok": True})
                else:
                    self._send({"ok": False, "error": "当前没有运行中的任务"})
            return
        if path == "/api/discard":
            if running:
                self._send({"ok": False, "error": "请先停止当前任务"})
                return
            job = find_resumable()
            if job:
                db = engine.StateDB(job["out"], load_memory=False)
                try:
                    db.discard_job(job["id"])
                finally:
                    db.close()
            self._send({"ok": True})
            return
        if path == "/api/open":
            d = str(data.get("path", "")).strip()
            if d and (os.path.isdir(d) or os.path.isfile(d)):
                os.startfile(d)
                self._send({"ok": True})
            else:
                self._send({"ok": False, "error": "路径不存在"})
            return
        self._send({"ok": False, "error": "404"}, 404)


def main():
    # 卡顿时自动记录线程栈，便于定位（每 20 秒一次，不影响正常运行）
    try:
        import faulthandler
        _fh = open(os.path.join(ROOT, ".stack_dump.log"), "a", encoding="utf-8")
        faulthandler.dump_traceback_later(20, repeat=True, file=_fh)
    except Exception:
        pass
    # 服务重启后把各输出目录中未结束的任务标记为「可从断点继续」
    for out in known_outs():
        if not os.path.isfile(os.path.join(out, ".downloader_state.sqlite")):
            continue
        db = engine.StateDB(out, init_schema=False, load_memory=False, busy_timeout=1.5)
        try:
            db.mark_interrupted()
        finally:
            db.close()
        engine.migrate_failed_items(out)
    server = None
    for port in range(18765, 18786):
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
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print("图片下载器已启动：" + url)
    threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    server.serve_forever()


if __name__ == "__main__":
    main()
