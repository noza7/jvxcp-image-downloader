# -*- coding: utf-8 -*-
"""下载器服务守护：服务进程意外崩溃后自动拉起并恢复中断的任务。

运行方式：
  "C:\\Users\\Administrator\\.workbuddy\\binaries\\python\\envs\\default\\Scripts\\pythonw.exe" watchdog.py
"""
import json
import os
import socket
import sqlite3
import subprocess
import time
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
PYTHONW = r"C:\Users\Administrator\.workbuddy\binaries\python\envs\default\Scripts\pythonw.exe"
SERVER = os.path.join(BASE, "server.py")
PORT = 18765
URL = "http://127.0.0.1:%d" % PORT


def port_open():
    try:
        with socket.create_connection(("127.0.0.1", PORT), 0.5):
            return True
    except OSError:
        return False


def api(path, data=None, timeout=4):
    body = None if data is None else json.dumps(data).encode("utf-8")
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = urllib.request.Request(URL + path, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def has_crashed_job():
    """仅当最近输出目录有崩溃残留的 running/interrupted 且仍有 pending 时恢复。"""
    try:
        with open(os.path.join(BASE, ".last_job.json"), "r", encoding="utf-8") as f:
            out = json.load(f).get("out") or ""
    except Exception:
        out = ""
    if not out:
        return False
    db = os.path.join(out, ".downloader_state.sqlite")
    if not os.path.isfile(db):
        return False
    try:
        c = sqlite3.connect(db, timeout=2)
        try:
            row = c.execute(
                "SELECT id FROM jobs WHERE status IN ('running','interrupted') "
                "ORDER BY id DESC LIMIT 1").fetchone()
            if not row:
                return False
            pending = c.execute(
                "SELECT COUNT(*) FROM items WHERE job_id=? AND status='pending'", row).fetchone()[0]
            return pending > 0
        finally:
            c.close()
    except Exception:
        return False


def main():
    log_path = os.path.join(BASE, ".watchdog.log")
    out_log = os.path.join(BASE, ".service_stdout.log")

    def note(msg):
        try:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
        except Exception:
            pass

    note("watchdog started")
    proc = None
    while True:
        try:
            if not port_open():
                note("service down, restarting")
                if proc and proc.poll() is None:
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                with open(out_log, "ab") as f:
                    proc = subprocess.Popen([PYTHONW, SERVER], cwd=BASE,
                                            stdout=f, stderr=subprocess.STDOUT)
                for _ in range(40):
                    if port_open():
                        break
                    time.sleep(0.5)
                else:
                    note("service failed to come up")
                    time.sleep(3)
                    continue
                note("service up (pid=%s)" % proc.pid)
                if has_crashed_job():
                    try:
                        note("auto resume: %s" % api("/api/resume", {}))
                    except Exception as e:
                        note("auto resume failed: %s" % e)
        except Exception as e:
            note("watchdog error: %s" % e)
        time.sleep(3)


if __name__ == "__main__":
    main()
