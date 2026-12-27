# -*- coding: utf-8 -*-
"""可断点续传、低流量去重的图片下载引擎。

核心设计：
  1. SQLite 检查点（<输出目录>/.downloader_state.sqlite）：任务、逐图状态、
     URL->本地文件缓存、本地文件指纹全部持久化，重启浏览器/服务后从断点继续。
  2. 零流量去重：
     - url_cache 命中且本地文件存在 -> 直接跳过（0 字节）
     - HEAD + Range 取前 16KB 与本地文件指纹比对 -> 命中跳过（约 16KB）
     - 流式下载时边下边比对前 16KB，命中立即断开连接（早停，约 16KB）
     - 只有真正的新图才完整下载；完整下载后按 SHA256 去重并写入缓存
  3. 兼容旧版 .dedup_index.json：首次运行扫描本地图片建立「大小 + 头部指纹」索引，
     旧目录里已下载的 4000+ 张图无需重下即可判重。
  4. 暂停/继续：在图片边界挂起并保留浏览器会话与 .part 临时文件；断网自动暂停。
"""
import os
import re
import io
import sys
import json
import time
import math
import hashlib
import sqlite3
import threading
import http.client
import http.cookiejar
import urllib.parse
import urllib.request
from collections import defaultdict
from playwright.sync_api import sync_playwright

PROFILE = os.path.expanduser("~/.workbuddy/skills/playwright-browser-agent/.browser_profile")
DEFAULT_OUT = r"E:\武当休闲山庄\下载图片"
BASE = "https://jvcxp.live"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Referer": BASE + "/",
    "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}
IMG_EXT_RE = re.compile(r"\.(jpe?g|png|webp|bmp|gif)(\?|$)", re.I)
HEAD_BYTES = 16384
CHUNK = 16384
MAX_ATTEMPTS = 3          # 普通错误的最大尝试次数
MAX_NET_ATTEMPTS = 2      # 网络异常最多尝试次数（避免握手超时反复等待）
NET_FAIL_PAUSE = 0        # 0=不自动暂停：网络异常只记入失败清单并继续处理其它图片
NET_HOST_COOLDOWN = 90    # 同一站点出现握手超时/连接重置后的快速跳过冷却（秒）
HEAD_TIMEOUT = 4          # HEAD 探测超时（秒）
RANGE_TIMEOUT = 6         # Range 前 16KB 指纹探测超时（秒）
IMG_TIMEOUT = 8           # 单张图片流式下载整体超时（秒）
FULL_TIMEOUT = 10         # 兜底完整请求超时（秒）


class InterruptError(Exception):
    """暂停或停止时中断当前下载，保留 .part 文件。"""


class HostCooldownError(Exception):
    """目标站点处于网络故障冷却期，直接快速跳过，不再发起请求。"""


def safe_name(s, limit=90):
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(s or "")).strip(" ._")
    return s[:limit] or "untitled"


def now_str():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def short_err(e):
    s = str(e).replace("\n", " ").strip()
    return s[:120]


def is_network_error(e):
    s = str(e).lower()
    return any(k in s for k in ("timed out", "timeout", "connection", "network",
                                "unreachable", "reset", "broken pipe", "remote closed",
                                "temporary failure", "dns", "ssl", "eof", "10054", "10053",
                                "站点暂不可用", "快速跳过"))


def is_fatal_network_error(e):
    """建连/TLS 握手超时或连接被强制关闭：多为站点或链路整体不可用，宜快速熔断。"""
    s = str(e).lower()
    return any(k in s for k in ("handshake operation timed out", "_ssl.c",
                                "10054", "10053", "connection reset",
                                "forcibly closed", "remote host closed",
                                "name or service not known", "err_internet_disconnected",
                                "timed out", "timeout", "unexpected_eof"))


def url_key(url):
    """归一化 URL 作为缓存键：忽略 pic.wdsz.my 图片上的纯数字缓存参数。"""
    p = urllib.parse.urlparse(url)
    if "job.php" in p.path:
        m = re.search(r"[?&]aid=(\d+)", url)
        if m:
            return "aid:" + m.group(1)
    q = p.query
    if q and re.fullmatch(r"\d+", q):
        q = ""
    return urllib.parse.urlunparse((p.scheme, p.netloc.lower(), p.path, "", q, ""))


def sniff_ext(data):
    if not data or len(data) < 16:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:2] == b"BM":
        return "bmp"
    return None


def head_sig(data):
    return hashlib.sha256(data[:HEAD_BYTES]).hexdigest()


def file_head_sig(path):
    with open(path, "rb") as f:
        return head_sig(f.read(HEAD_BYTES))


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(262144)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def parse_page_spec(spec, total=1):
    s = (spec or "").strip().lower()
    if not s:
        return [1]
    if s in ("all", "全部", "*"):
        return list(range(1, max(1, total) + 1))
    pages = []
    for part in re.split(r"[,，\s]+", s):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)\s*[-~]\s*(\d+)", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a < 1 or b < a or b - a > 500:
                raise ValueError("页码范围无效：" + part)
            pages.extend(range(a, b + 1))
        elif part.isdigit() and int(part) >= 1:
            pages.append(int(part))
        else:
            raise ValueError("页码格式无效：" + part)
    return sorted(set(pages))


def parse_page_count(html):
    nums = [int(x) for x in re.findall(r"page-(\d+)\.html", html)]
    m = re.search(r"共\s*(\d+)\s*页", html)
    if m:
        nums.append(int(m.group(1)))
    return max(nums) if nums else 1


def parse_target(url):
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        raise ValueError("请输入完整的 http(s) 链接")
    p = urllib.parse.urlparse(url)
    m = re.search(r"[?&]aid=(\d+)", url)
    if "job.php" in p.path and m:
        return {"kind": "image", "key": m.group(1), "url": url}
    if p.netloc.lower().endswith("pic.wdsz.my") or (IMG_EXT_RE.search(p.path) and "attachment" in p.path):
        return {"kind": "image", "key": os.path.basename(p.path), "url": url}
    m = re.search(r"tid-(\d+)", url) or re.search(r"[?&]tid=(\d+)", url)
    if m:
        return {"kind": "thread", "key": m.group(1), "url": url}
    m = re.search(r"fid-(\d+)", url) or re.search(r"[?&]fid=(\d+)", url)
    if m:
        return {"kind": "forum", "key": m.group(1), "url": url}
    raise ValueError("未识别的链接：支持帖子页(read-htm-tid-)、版块页(thread-htm-fid-)、图片直链")


def forum_url(fid, page=1):
    return ("%s/thread-htm-fid-%s-page-%d.html" % (BASE, fid, page)) if page > 1 \
        else ("%s/thread-htm-fid-%s.html" % (BASE, fid))


def thread_url(tid, page=1):
    return ("%s/read-htm-tid-%s-page-%d.html" % (BASE, tid, page)) if page > 1 \
        else ("%s/read-htm-tid-%s.html" % (BASE, tid))


def attachment_url(aid):
    return "%s/job.php?action=download&aid=%s" % (BASE, aid)


# ------------------------- 控制：暂停 / 继续 / 停止 -------------------------

class Control:
    def __init__(self):
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self.pause_flag = False
        self.stop_flag = False
        self.paused_flag = False
        self.pause_reason = ""
        self.job_id = None
        self.out = ""

    def pause(self, reason="手动暂停"):
        with self._lock:
            self.pause_flag = True
            self.pause_reason = reason
            self._wake.set()

    def resume(self):
        with self._lock:
            self.pause_flag = False
            self.paused_flag = False
            self.pause_reason = ""
            self._wake.set()

    def stop(self):
        with self._lock:
            self.stop_flag = True
            self._wake.set()

    @property
    def paused(self):
        return self.paused_flag

    def check(self):
        """在安全点调用：暂停时挂起等待继续；返回 'stop' 或 'go'。"""
        while True:
            with self._lock:
                if self.stop_flag:
                    return "stop"
                if self.pause_flag:
                    self.paused_flag = True
                    self._wake.clear()
                else:
                    self.paused_flag = False
                    return "go"
            self._wake.wait(0.5)

    def interrupted(self):
        return self.pause_flag or self.stop_flag


# ------------------------- 持久化状态库 -------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source TEXT, out TEXT, options TEXT, status TEXT,
  pages_json TEXT DEFAULT '[]', done_pages INTEGER DEFAULT 0,
  topics_done INTEGER DEFAULT 0, current_title TEXT DEFAULT '',
  bytes_downloaded INTEGER DEFAULT 0, note TEXT DEFAULT '',
  created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id INTEGER NOT NULL, seq INTEGER NOT NULL,
  page INTEGER DEFAULT 0, topic_seq INTEGER DEFAULT 0,
  tid TEXT DEFAULT '', topic_title TEXT DEFAULT '', topic_url TEXT DEFAULT '',
  folder TEXT DEFAULT '', img_seq INTEGER DEFAULT 0,
  url TEXT, url_key TEXT, fallback_url TEXT DEFAULT '',
  status TEXT DEFAULT 'pending', file_rel TEXT DEFAULT '',
  sha256 TEXT DEFAULT '', size INTEGER DEFAULT 0, etag TEXT DEFAULT '',
  head_sig TEXT DEFAULT '', note TEXT DEFAULT '', error TEXT DEFAULT '',
  attempts INTEGER DEFAULT 0, updated_at TEXT,
  UNIQUE(job_id, url_key)
);
CREATE INDEX IF NOT EXISTS idx_items_job ON items(job_id, seq);
CREATE INDEX IF NOT EXISTS idx_items_status ON items(job_id, status);
CREATE TABLE IF NOT EXISTS url_cache (
  url_key TEXT PRIMARY KEY, sha256 TEXT, relpath TEXT, size INTEGER,
  etag TEXT DEFAULT '', head_sig TEXT DEFAULT '', updated_at TEXT
);
CREATE TABLE IF NOT EXISTS file_index (
  sha256 TEXT PRIMARY KEY, relpath TEXT, size INTEGER,
  head_sig TEXT DEFAULT '', updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_file_size ON file_index(size);
CREATE INDEX IF NOT EXISTS idx_file_head ON file_index(head_sig);
CREATE TABLE IF NOT EXISTS done_threads (
  job_id INTEGER NOT NULL, tid TEXT NOT NULL, title TEXT DEFAULT '',
  PRIMARY KEY(job_id, tid)
);
CREATE TABLE IF NOT EXISTS failures (
  url_key TEXT PRIMARY KEY,
  url TEXT DEFAULT '', fallback_url TEXT DEFAULT '',
  folder TEXT DEFAULT '', img_seq INTEGER DEFAULT 0,
  tid TEXT DEFAULT '', topic_title TEXT DEFAULT '', topic_url TEXT DEFAULT '',
  reason TEXT DEFAULT '', attempts INTEGER DEFAULT 0,
  first_at TEXT DEFAULT '', last_at TEXT DEFAULT '',
  retry_count INTEGER DEFAULT 0, status TEXT DEFAULT 'open'
);
CREATE INDEX IF NOT EXISTS idx_failures_status ON failures(status);
"""


class StateDB:
    def __init__(self, out_root, init_schema=True, load_memory=True, busy_timeout=15.0):
        self.out_root = out_root
        os.makedirs(out_root, exist_ok=True)
        self.path = os.path.join(out_root, ".downloader_state.sqlite")
        self.parts_dir = os.path.join(out_root, ".parts")
        os.makedirs(self.parts_dir, exist_ok=True)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, timeout=busy_timeout, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        if init_schema:
            with self.lock:
                self.conn.executescript(SCHEMA)
                self.conn.commit()
        self.by_hash = {}
        self.by_size = defaultdict(list)
        self.by_head = defaultdict(list)
        self.url_cache = {}
        self._last_failures_file = 0.0
        if load_memory:
            self._load_memory()

    def close(self):
        with self.lock:
            self.conn.close()

    def _load_memory(self):
        with self.lock:
            self.by_hash.clear()
            self.by_size.clear()
            self.by_head.clear()
            self.url_cache.clear()
            for r in self.conn.execute("SELECT * FROM file_index"):
                rec = dict(r)
                if not os.path.isfile(os.path.join(self.out_root, rec["relpath"])):
                    continue
                self._mem_file(rec)
            for r in self.conn.execute("SELECT * FROM url_cache"):
                self.url_cache[r["url_key"]] = dict(r)

    def _mem_file(self, rec):
        self.by_hash[rec["sha256"]] = rec
        self.by_size[rec["size"]].append(rec)
        if rec.get("head_sig"):
            self.by_head[rec["head_sig"]].append(rec)

    def seed_legacy_index(self, log=print):
        """把旧版 .dedup_index.json / .v2_dedup_index.json 与磁盘图片导入指纹库。"""
        added = 0
        t0 = time.time()
        legacy = {}
        for fn in (".dedup_index.json", ".v2_dedup_index.json"):
            p = os.path.join(self.out_root, fn)
            if os.path.isfile(p):
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        legacy.update(json.load(f))
                except Exception:
                    pass
        for sha, rel in legacy.items():
            if sha in self.by_hash:
                continue
            full = os.path.join(self.out_root, rel)
            if not os.path.isfile(full) or not re.search(r"\.(jpe?g|png|webp|bmp|gif)$", rel, re.I):
                continue
            try:
                size = os.path.getsize(full)
                hs = file_head_sig(full)
                self.put_file(sha, rel, size, hs)
                added += 1
            except Exception:
                pass
        # 再扫描磁盘上未被索引收录的图片（已收录路径集合只构建一次，避免 O(N²)）
        known_rels = {r["relpath"] for r in self.by_hash.values()}
        for root, _, files in os.walk(self.out_root):
            if os.path.basename(root) == ".parts":
                continue
            for fn in files:
                if fn.startswith(".") or not re.search(r"\.(jpe?g|png|webp|bmp|gif)$", fn, re.I):
                    continue
                full = os.path.join(root, fn)
                rel = os.path.relpath(full, self.out_root).replace("\\", "/")
                if rel in known_rels:
                    continue
                try:
                    size = os.path.getsize(full)
                    sha = file_sha256(full)
                    if sha not in self.by_hash:
                        self.put_file(sha, rel, size, file_head_sig(full))
                        known_rels.add(rel)
                        added += 1
                except Exception:
                    pass
        self.sync_legacy_index()
        if added:
            log("本地图片指纹库已就绪：共 %d 张（本次新增索引 %d 张，耗时 %.1fs）"
                % (len(self.by_hash), added, time.time() - t0))
        else:
            log("本地图片指纹库已就绪：共 %d 张" % len(self.by_hash))

    def put_file(self, sha, rel, size, hs):
        rec = {"sha256": sha, "relpath": rel, "size": size,
               "head_sig": hs, "updated_at": now_str()}
        with self.lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO file_index(sha256,relpath,size,head_sig,updated_at) "
                "VALUES(?,?,?,?,?)", (sha, rel, size, hs, rec["updated_at"]))
            self.conn.commit()
            self._mem_file(rec)

    def put_url_cache(self, key, sha, rel, size, etag="", hs=""):
        with self.lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO url_cache(url_key,sha256,relpath,size,etag,head_sig,updated_at) "
                "VALUES(?,?,?,?,?,?,?)", (key, sha, rel, size, etag or "", hs or "", now_str()))
            self.conn.commit()
            self.url_cache[key] = {"url_key": key, "sha256": sha, "relpath": rel,
                                   "size": size, "etag": etag or "", "head_sig": hs or ""}

    def del_url_cache(self, key):
        with self.lock:
            self.conn.execute("DELETE FROM url_cache WHERE url_key=?", (key,))
            self.conn.commit()
            self.url_cache.pop(key, None)

    def sync_legacy_index(self):
        """回写旧版去重索引，保证旧脚本/新版 v2 也能识别新下载的图片。"""
        with self.lock:
            idx = {sha: rec["relpath"] for sha, rec in self.by_hash.items()}
        p = os.path.join(self.out_root, ".dedup_index.json")
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(idx, f, ensure_ascii=False)
        os.replace(tmp, p)

    def mark_interrupted(self):
        with self.lock:
            self.conn.execute(
                "UPDATE jobs SET status='interrupted', note='服务重启，可从断点继续' "
                "WHERE status IN ('running','paused')")
            self.conn.commit()

    def create_job(self, source, out, options, pages=None):
        with self.lock:
            cur = self.conn.execute(
                "INSERT INTO jobs(source,out,options,status,pages_json,created_at,updated_at) "
                "VALUES(?,?,?,'running',?,?,?)",
                (source, out, json.dumps(options, ensure_ascii=False),
                 json.dumps(pages or [], ensure_ascii=False), now_str(), now_str()))
            self.conn.commit()
            return cur.lastrowid

    def get_job(self, job_id):
        with self.lock:
            r = self.conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
            return dict(r) if r else None

    def update_job(self, job_id, **fields):
        if not fields:
            return
        fields["updated_at"] = now_str()
        cols = ",".join("%s=?" % k for k in fields)
        with self.lock:
            self.conn.execute("UPDATE jobs SET %s WHERE id=?" % cols,
                              tuple(fields.values()) + (job_id,))
            self.conn.commit()

    def resumable_job(self):
        with self.lock:
            r = self.conn.execute(
                "SELECT * FROM jobs WHERE status IN ('paused','interrupted','running') "
                "ORDER BY id DESC LIMIT 1").fetchone()
            return dict(r) if r else None

    def add_item(self, job_id, **fields):
        fields.setdefault("updated_at", now_str())
        cols = ",".join(fields.keys())
        marks = ",".join("?" for _ in fields)
        with self.lock:
            self.conn.execute("INSERT OR IGNORE INTO items(job_id,%s) VALUES(?,%s)" % (cols, marks),
                              (job_id,) + tuple(fields.values()))
            self.conn.commit()

    def next_seq(self, job_id):
        with self.lock:
            r = self.conn.execute("SELECT COALESCE(MAX(seq),0)+1 FROM items WHERE job_id=?",
                                  (job_id,)).fetchone()
            return int(r[0])

    def update_item(self, item_id, **fields):
        fields["updated_at"] = now_str()
        cols = ",".join("%s=?" % k for k in fields)
        with self.lock:
            self.conn.execute("UPDATE items SET %s WHERE id=?" % cols,
                              tuple(fields.values()) + (item_id,))
            self.conn.commit()

    def existing_item(self, job_id, url_key_):
        with self.lock:
            r = self.conn.execute("SELECT * FROM items WHERE job_id=? AND url_key=?",
                                  (job_id, url_key_)).fetchone()
            return dict(r) if r else None

    def pending_items(self, job_id, include_failed=True):
        statuses = ("pending", "failed") if include_failed else ("pending",)
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM items WHERE job_id=? AND status IN (%s) ORDER BY seq"
                % ",".join("?" * len(statuses)), (job_id,) + statuses).fetchall()
            return [dict(r) for r in rows]

    def thread_items(self, job_id, tid):
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM items WHERE job_id=? AND tid=? ORDER BY seq",
                (job_id, tid)).fetchall()
            return [dict(r) for r in rows]

    def job_stats(self, job_id):
        with self.lock:
            rows = self.conn.execute(
                "SELECT status, COUNT(*) n, COALESCE(SUM(size),0) bytes FROM items "
                "WHERE job_id=? GROUP BY status", (job_id,)).fetchall()
            out = {r["status"]: {"count": r["n"], "bytes": r["bytes"]} for r in rows}
            total = sum(v["count"] for v in out.values())
            done = total - out.get("pending", {}).get("count", 0)
            return {"total": total, "done": done, "by_status": out}

    def reset_failed(self, job_id):
        with self.lock:
            cur = self.conn.execute(
                "UPDATE items SET status='pending', error='', attempts=0, updated_at=? "
                "WHERE job_id=? AND status='failed'", (now_str(), job_id))
            self.conn.commit()
            return cur.rowcount

    def discard_job(self, job_id):
        with self.lock:
            self.conn.execute("UPDATE jobs SET status='discarded' WHERE id=?", (job_id,))
            self.conn.execute("DELETE FROM items WHERE job_id=?", (job_id,))
            self.conn.execute("DELETE FROM done_threads WHERE job_id=?", (job_id,))
            self.conn.commit()

    def mark_done_thread(self, job_id, tid, title=""):
        with self.lock:
            self.conn.execute("INSERT OR REPLACE INTO done_threads(job_id,tid,title) VALUES(?,?,?)",
                              (job_id, tid, title))
            self.conn.commit()

    def is_done_thread(self, job_id, tid):
        with self.lock:
            r = self.conn.execute("SELECT 1 FROM done_threads WHERE job_id=? AND tid=?",
                                  (job_id, tid)).fetchone()
            return bool(r)

    def record_failure(self, item, reason, attempts=1):
        """把未正常下载的图片记入独立失败清单（不受放弃断点影响）。"""
        key = item["url_key"]
        now = now_str()
        with self.lock:
            self.conn.execute("""
                INSERT INTO failures(url_key,url,fallback_url,folder,img_seq,tid,topic_title,topic_url,
                                     reason,attempts,first_at,last_at,retry_count,status)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,0,'open')
                ON CONFLICT(url_key) DO UPDATE SET
                  url=excluded.url, fallback_url=excluded.fallback_url,
                  folder=excluded.folder, img_seq=excluded.img_seq,
                  tid=excluded.tid, topic_title=excluded.topic_title,
                  topic_url=excluded.topic_url, reason=excluded.reason,
                  attempts=excluded.attempts, last_at=excluded.last_at,
                  retry_count=failures.retry_count+1, status='open'
            """, (key, item.get("url") or "", item.get("fallback_url") or "",
                  item.get("folder") or "", int(item.get("img_seq") or 0),
                  item.get("tid") or "", item.get("topic_title") or "",
                  item.get("topic_url") or "", str(reason or "未知错误"),
                  int(attempts or 1), now, now))
            self.conn.commit()
        self.write_failures_file()

    def resolve_failure(self, url_key):
        with self.lock:
            cur = self.conn.execute(
                "UPDATE failures SET status='resolved', last_at=? WHERE url_key=? AND status='open'",
                (now_str(), url_key))
            changed = cur.rowcount
            self.conn.commit()
        if changed:
            self.write_failures_file()

    def open_failures(self):
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM failures WHERE status='open' ORDER BY last_at DESC").fetchall()
            return [dict(r) for r in rows]

    def write_failures_file(self, force=False):
        """同步一份人类可读清单到输出目录；高频失败时最多每 5 秒重写一次。"""
        if not force and time.time() - self._last_failures_file < 5:
            return
        path = os.path.join(self.out_root, "未下载图片清单.txt")
        rows = self.open_failures()
        try:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write("未正常下载图片清单（共 %d 张）  更新：%s\n" % (len(rows), now_str()))
                f.write("网络恢复后，可在界面点「重新下载这些图片」，或运行：python downloader.py --retry\n\n")
                if not rows:
                    f.write("当前没有未正常下载的图片。\n")
                for i, r in enumerate(rows, 1):
                    f.write("%d. [%s] 第%s张  %s  %s\n" % (
                        i, r.get("topic_title") or "未分类", r.get("img_seq") or "?",
                        r.get("reason") or "未知错误", r.get("url") or ""))
            os.replace(tmp, path)
            self._last_failures_file = time.time()
        except Exception:
            pass


def import_legacy_report(out_root, report_path=None, log=print):
    """把旧版 download_report.json 中「全部已判重、无新增」的主题导入断点，避免重爬。"""
    report_path = report_path or os.path.join(out_root, "download_report.json")
    if not os.path.isfile(report_path):
        return None
    try:
        with open(report_path, "r", encoding="utf-8") as f:
            rep = json.load(f)
    except Exception:
        return None
    topics = rep.get("topics") or []
    if not topics:
        return None
    db = StateDB(out_root, init_schema=False, load_memory=False, busy_timeout=1.5)
    try:
        if db.resumable_job():
            return None
        pages = rep.get("pages") or []
        jid = db.create_job(rep.get("source") or "", out_root,
                            {"pages": "", "dedup": True}, pages)
        best = {}
        for t in topics:
            m = re.search(r"tid-(\d+)", t.get("url") or "")
            if not m:
                continue
            tid = m.group(1)
            score = (t.get("duplicates", 0), t.get("saved", 0))
            if tid not in best or score > best[tid][0]:
                best[tid] = (score, t.get("title") or "")
        skipped = 0
        for tid, (score, title) in best.items():
            if score[0] > 0 and score[1] == 0:
                db.mark_done_thread(jid, tid, title)
                skipped += 1
        db.update_job(jid, status="paused", topics_done=skipped,
                      note="从旧版报告导入断点：%d 个主题已全部去重完成" % skipped)
        log("已从旧版报告导入断点：%d 个主题可直接跳过，其余 %d 个主题继续处理"
            % (skipped, len(topics) - skipped))
        return jid
    finally:
        db.close()


# ------------------------- 带登录态的 HTTP 客户端 -------------------------

class HttpClient:
    def __init__(self, ctx, log=print):
        self.ctx = ctx
        self.log = log
        self.bad_hosts = {}   # host -> 冷却截止时间戳
        self.refresh()

    def refresh(self):
        jar = http.cookiejar.CookieJar()
        try:
            for c in self.ctx.cookies():
                domain = c.get("domain") or ""
                path = c.get("path") or "/"
                ck = http.cookiejar.Cookie(
                    version=0, name=c["name"], value=c.get("value") or "",
                    port=None, port_specified=False, domain=domain,
                    domain_specified=bool(domain), domain_initial_dot=domain.startswith("."),
                    path=path, path_specified=bool(path), secure=bool(c.get("secure")),
                    expires=c.get("expires"), discard=True, comment=None,
                    comment_url=None, rest={}, rfc2109=False)
                jar.set_cookie(ck)
        except Exception:
            pass
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

    @staticmethod
    def _host(url):
        return (urllib.parse.urlparse(url).hostname or "").lower()

    def is_host_blocked(self, url):
        until = self.bad_hosts.get(self._host(url), 0)
        if time.time() < until:
            return True
        if until:
            self.bad_hosts.pop(self._host(url), None)
        return False

    def mark_host_bad(self, url, e=None):
        """站点级网络故障熔断：短期内快速跳过同主机的其它图片。"""
        host = self._host(url)
        if not host:
            return
        was_bad = time.time() < self.bad_hosts.get(host, 0)
        self.bad_hosts[host] = time.time() + NET_HOST_COOLDOWN
        if not was_bad:
            self.log("  网络异常，%s 将在 %ds 内快速跳过%s"
                     % (host, NET_HOST_COOLDOWN,
                        ("（%s）" % short_err(e)) if e else ""))

    def check_host(self, url):
        if self.is_host_blocked(url):
            raise HostCooldownError("站点暂不可用，快速跳过(%s)" % self._host(url))

    def note_net_error(self, url, e):
        if is_fatal_network_error(e):
            self.mark_host_bad(url, e)

    def head(self, url, timeout=HEAD_TIMEOUT):
        """HEAD 探测，返回 (size, etag, accept_ranges)；失败返回 (None,'','')。"""
        self.check_host(url)
        try:
            r = self.ctx.request.head(url, headers=req_headers(url),
                                      timeout=timeout * 1000, max_redirects=5)
            if r.status >= 400:
                return None, "", ""
            cl = r.headers.get("content-length")
            size = int(cl) if cl and cl.isdigit() else None
            return size, (r.headers.get("etag") or ""), (r.headers.get("accept-ranges") or "")
        except HostCooldownError:
            raise
        except Exception as e:
            self.note_net_error(url, e)
            return None, "", ""

    def range_head(self, url, n=HEAD_BYTES, timeout=RANGE_TIMEOUT):
        """取响应前 n 字节，返回 (data, status, content_length, content_range)；仅用于指纹比对。"""
        self.check_host(url)
        try:
            h = req_headers(url)
            h["Range"] = "bytes=0-%d" % (n - 1)
            r = self.ctx.request.get(url, headers=h,
                                     timeout=timeout * 1000, max_redirects=5)
            data = r.body()
            cl = r.headers.get("content-length")
            full = int(cl) if cl and cl.isdigit() else None
            return data, r.status, full, (r.headers.get("content-range") or "")
        except HostCooldownError:
            raise
        except Exception as e:
            self.note_net_error(url, e)
            return b"", 0, None, ""

    def stream_open(self, url, start=0, timeout=IMG_TIMEOUT):
        self.check_host(url)
        headers = req_headers(url)
        if start:
            headers["Range"] = "bytes=%d-" % start
        req = urllib.request.Request(url, headers=headers)
        try:
            return self.opener.open(req, timeout=timeout)
        except HostCooldownError:
            raise
        except Exception as e:
            self.note_net_error(url, e)
            raise

    def fetch_full(self, url, timeout=FULL_TIMEOUT):
        """兜底：用浏览器请求上下文取完整响应（带登录态）。"""
        self.check_host(url)
        try:
            r = self.ctx.request.get(url, headers=req_headers(url),
                                     timeout=timeout * 1000, max_redirects=5)
            return (r.headers.get("content-type") or ""), r.body()
        except HostCooldownError:
            raise
        except Exception as e:
            self.note_net_error(url, e)
            raise


# ------------------------- 页面解析 -------------------------

_JS_THREAD = r"""
() => {
  const atts = [];
  document.querySelectorAll('[id^=att_]').forEach(sp => {
    const aid = (sp.id || '').replace('att_', '');
    if (!/^\d+$/.test(aid)) return;
    const img = sp.querySelector('img[src]');
    const menu = sp.querySelector('[id^=menu_att]');
    let tip = menu ? (menu.innerText || '').trim() : '';
    tip = tip.replace(/^图片[:：]\s*/, '').trim();
    atts.push({aid: aid, img: img ? (img.getAttribute('src') || '') : '', tip: tip});
  });
  const crumb = ((document.querySelector('#breadCrumb') || {}).innerText || '').trim();
  let title = '';
  const parts = crumb.split(/[>》]/).map(s => s.trim()).filter(Boolean);
  if (parts.length) title = parts[parts.length - 1];
  if (!title) {
    title = (document.title || '').replace(/\s*-\s*第\d+页.*$/, '')
        .replace(/\s*-\s*武当休闲山庄.*$/, '').trim();
  }
  return {title: title, atts: atts, href: location.href};
}
"""

_JS_THREAD_FALLBACK = r"""
() => {
  const box = document.getElementById('read_tpc') || document.body;
  const imgs = Array.from(box.querySelectorAll('img')).map(i => {
    const src = i.getAttribute('src') || i.getAttribute('data-src') || i.getAttribute('data-original') || '';
    return {src: src, name: ((i.getAttribute('alt') || i.getAttribute('title') || '').trim())};
  }).filter(o => o.src && /^https?:\/\//i.test(o.src) &&
      !/^\/\/(images|u\/images|hack|static|w\/images|html\/images)\//i.test(o.src));
  const crumb = ((document.querySelector('#breadCrumb') || {}).innerText || '').trim();
  const parts = crumb.split(/[>》]/).map(s => s.trim()).filter(Boolean);
  return {title: parts.length ? parts[parts.length-1] : (document.title || ''),
          imgs: imgs};
}
"""

_JS_FORUM = r"""
() => Array.from(document.querySelectorAll('#threadlist a.subject_t'))
        .map(a => ({title: (a.textContent || '').trim(), href: a.href}))
"""


def norm_img_url(src):
    src = (src or "").strip()
    if src.startswith("//"):
        return "https:" + src
    if src.startswith("/"):
        return BASE + src
    return src


def is_content_img(src):
    """过滤站内图标/表情/头像，只保留正文图片地址。"""
    if not src or not src.lower().startswith(("http://", "https://")):
        return False
    p = urllib.parse.urlparse(src)
    host = (p.hostname or "").lower()
    if host in ("jvcxp.live", "www.jvcxp.live"):
        return False
    path = p.path.lower()
    if any(k in path for k in ("/emotions/", "/smilies/", "/face/", "/icon/",
                               "none.gif", "logo.gif", "dl.gif", "loading.gif")):
        return False
    return bool(IMG_EXT_RE.search(path))


def req_headers(url):
    """站内图片带论坛 Referer（登录态/防盗链），外链图片不带 Referer。"""
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    h = dict(HEADERS)
    if host in ("jvcxp.live", "www.jvcxp.live", "pic.wdsz.my", "blog.wdsz.win"):
        h["Referer"] = BASE + "/"
    else:
        h.pop("Referer", None)
    return h


def collect_thread(sess, url):
    """返回 (title, page_max, [(img_url, fallback_url, name)])。"""
    for attempt in range(3):
        html = sess.open(url)
        if not is_notice_page(html):
            break
        if attempt < 2:
            time.sleep(1.5 * (attempt + 1))
    info = sess.page.evaluate(_JS_THREAD)
    title = (info.get("title") or "").strip()
    page_max = parse_page_count(html)
    imgs = []
    for a in info.get("atts") or []:
        src = norm_img_url(a.get("img") or "")
        if not src or not IMG_EXT_RE.search(urllib.parse.urlparse(src).path):
            continue
        aid = a.get("aid") or ""
        imgs.append((src, attachment_url(aid) if aid.isdigit() else "",
                     (a.get("tip") or "").strip()))
    # 正文外链图（fid-74 等版块直接使用外部图床，没有 att_ 附件块）
    fb = sess.page.evaluate(_JS_THREAD_FALLBACK)
    if not title:
        title = (fb.get("title") or "").strip()
    for o in fb.get("imgs") or []:
        src = norm_img_url(o.get("src") if isinstance(o, dict) else o)
        if is_content_img(src):
            imgs.append((src, "", (o.get("name") or "").strip() if isinstance(o, dict) else ""))
    # 去重保留顺序
    seen, uniq = set(), []
    for t in imgs:
        k = url_key(t[0])
        if k not in seen:
            seen.add(k)
            uniq.append(t)
    return title, page_max, uniq


def is_notice_page(html):
    """站点限流/提示页特征。"""
    head = (html or "")[:3000]
    return "提示信息" in head or ("刷新过快" in (html or "")) or ("操作太频繁" in (html or ""))


def collect_forum_page(sess, url):
    for attempt in range(3):
        html = sess.open(url)
        entries = sess.page.evaluate(_JS_FORUM)
        res = []
        for e in entries or []:
            m = re.search(r"tid-(\d+)", e.get("href") or "")
            if m:
                res.append({"title": (e.get("title") or "").strip(),
                            "href": e.get("href"), "tid": m.group(1)})
        if res:
            return res
        if attempt < 2:
            # 站点频繁访问时可能短暂返回提示页，退避后重试
            time.sleep(1.5 * (attempt + 1))
    return []


# 无头模式下 Chromium 默认 UA 带 HeadlessChrome，会被站点风控判为未登录；
# 伪装成常规 Chrome 后与有头模式访问结果一致，且不会弹出可见窗口。
CHROME_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/161.0.0.0 Safari/537.36")


class BrowserSession:
    def __init__(self, profile=None, headless=True):
        self.profile = profile or PROFILE
        self.headless = headless
        self._pw = None
        self.ctx = None
        self.page = None

    def __enter__(self):
        self._pw = sync_playwright().start()
        kw = {}
        if self.headless:
            kw["user_agent"] = CHROME_UA
            kw["args"] = ["--disable-blink-features=AutomationControlled"]
        self.ctx = self._pw.chromium.launch_persistent_context(
            self.profile, headless=self.headless, **kw)
        if self.headless:
            try:
                self.ctx.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get:()=>false});")
            except Exception:
                pass
        self.page = self.ctx.new_page()
        return self

    def __exit__(self, *exc):
        try:
            if self.ctx:
                self.ctx.close()
        finally:
            if self._pw:
                self._pw.stop()

    def open(self, url, wait_ms=700, timeout=20000):
        time.sleep(0.35)  # 轻微限速，避免论坛反爬提示页
        self.page.goto(url, wait_until="domcontentloaded", timeout=timeout)
        if wait_ms:
            self.page.wait_for_timeout(wait_ms)
        return self.page.content()


# ------------------------- 主流程 -------------------------

class JobRunner:
    def __init__(self, params, log=print, control=None):
        self.params = params
        self.log = log
        self.control = control or Control()
        self.out = (params.get("out") or "").strip() or DEFAULT_OUT
        self.db = StateDB(self.out)
        self.stats = {"saved": 0, "duplicates": 0, "zero_traffic": 0,
                      "early_abort": 0, "invalid": 0, "failed": 0,
                      "bytes_downloaded": 0, "bytes_saved": 0, "topics": 0}
        self.consec_net = 0
        self.thread_errors = 0
        self.skipped_threads = 0
        self.saves_since_sync = 0
        self.saved_pages = []
        self.sess = None
        self.http = None
        self.opts = {}
        self.job_id = None

    def _check(self):
        return self.control.check()

    def _part_path(self, key):
        # 单槽复用：下载是串行的，复用同一个临时文件避免每张图产生删除操作
        return os.path.join(self.db.parts_dir, "active.part")

    def _clear_part(self, part_path, meta_path=None):
        """清空断点槽（覆盖写而非删除，避免触发系统批量删除保护）。"""
        if part_path:
            try:
                with open(part_path, "wb"):
                    pass
            except Exception:
                pass
        if meta_path:
            try:
                with open(meta_path, "w", encoding="utf-8") as f:
                    f.write("{}")
            except Exception:
                pass

    def _find_existing_folder(self, title):
        suffix = "_" + safe_name(title)
        try:
            for name in os.listdir(self.out):
                if name.endswith(suffix) and os.path.isdir(os.path.join(self.out, name)):
                    return os.path.join(self.out, name)
        except Exception:
            pass
        return None

    def _resolve_folder(self, job_id, tid, title, topic_seq):
        rows = self.db.thread_items(job_id, tid)
        if rows and rows[0].get("folder"):
            return rows[0]["folder"], rows[0]["topic_seq"]
        folder = self._find_existing_folder(title)
        if not folder:
            folder = os.path.join(self.out, "%02d_%s" % (topic_seq, safe_name(title)))
        return folder, topic_seq

    def _next_topic_seq(self, job_id):
        with self.db.lock:
            r = self.db.conn.execute(
                "SELECT COALESCE(MAX(topic_seq),0)+1 FROM items WHERE job_id=?", (job_id,)).fetchone()
            return int(r[0])

    def _handle_duplicate(self, rec, key, etag, note, bytes_used):
        self.db.put_url_cache(key, rec["sha256"], rec["relpath"], rec["size"], etag, rec.get("head_sig", ""))
        self.stats["duplicates"] += 1
        self.stats["bytes_saved"] += max(0, (rec["size"] or 0) - bytes_used)
        if bytes_used == 0:
            self.stats["zero_traffic"] += 1
        elif bytes_used <= HEAD_BYTES * 2:
            self.stats["early_abort"] += 1
        return {"status": "duplicate", "file_rel": rec["relpath"], "sha256": rec["sha256"],
                "size": rec["size"], "etag": etag, "head_sig": rec.get("head_sig", ""),
                "note": note}

    def _try_url(self, url, key, item, folder, opts):
        """尝试单个 URL，返回 outcome dict 或抛异常。"""
        dedup = opts.get("dedup", True)
        # 1) URL 缓存命中 -> 零流量
        cached = self.db.url_cache.get(key) if dedup else None
        if cached:
            rel = cached["relpath"]
            if os.path.isfile(os.path.join(self.out, rel)):
                return self._handle_duplicate(cached, key, cached.get("etag", ""),
                                              "缓存命中(零流量)", 0)
            self.db.del_url_cache(key)

        # 2) HEAD 探测 + 大小匹配 -> 只取前 16KB 指纹比对
        size_hint, etag, _ = self.http.head(url)
        cands = self.db.by_size.get(size_hint, []) if (size_hint and dedup) else []
        if cands:
            part, status, cl, crange = self.http.range_head(url, HEAD_BYTES)
            if part and len(part) >= 512:
                hs = head_sig(part)
                for rec in cands:
                    if rec.get("head_sig") == hs:
                        return self._handle_duplicate(rec, key, etag,
                                                      "指纹命中(仅%.0fKB)" % (len(part) / 1024.0),
                                                      len(part))
                # 服务器忽略 Range 直接返回了完整图片：复用这份数据，不再二次请求
                if (status == 200 and not crange and sniff_ext(part)
                        and len(part) >= (cl or size_hint or 0) * 0.95):
                    return self._evaluate_bytes(part, key, item, folder, opts, etag, "已取回")

        # 3) .part 断点续传 + 流式早停去重
        part_path = self._part_path(key)
        meta_path = part_path + ".json"
        start = 0
        if os.path.isfile(part_path) and os.path.isfile(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    meta = json.load(f)
                if meta.get("url_key") == key:
                    off = os.path.getsize(part_path)
                    if (not size_hint or off <= size_hint) and (not etag or not meta.get("etag")
                                                                or meta["etag"] == etag):
                        start = off
            except Exception:
                pass
        if not start:
            self._clear_part(part_path, meta_path)
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump({"url_key": key, "etag": etag, "size": size_hint}, f)
        try:
            resp = self.http.stream_open(url, start=start)
        except Exception as e:
            if isinstance(e, urllib.error.HTTPError) and e.code in (403, 429, 404, 410):
                ct, data = self.http.fetch_full(url)
                return self._evaluate_bytes(data, key, item, folder, opts, etag, "浏览器请求")
            raise
        with resp:
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            cl = resp.headers.get("Content-Length")
            total_hint = int(cl) if cl and cl.isdigit() else size_hint
            status_code = getattr(resp, "status", 0)
            if status_code == 206:
                m = re.search(r"/(\d+)$", resp.headers.get("Content-Range") or "")
                if m:
                    total_hint = int(m.group(1))
                elif total_hint is not None:
                    total_hint += start  # 206 的 Content-Length 只是剩余字节数
            mode = "ab" if (start and status_code == 206) else "wb"
            if mode == "wb":
                start = 0
            first = b""
            if start and mode == "ab":
                with open(part_path, "rb") as f:
                    first = f.read(HEAD_BYTES)
            read_since = 0
            with open(part_path, mode) as f:
                while True:
                    if self.control.interrupted():
                        raise InterruptError()
                    try:
                        chunk = resp.read(CHUNK)
                    except http.client.IncompleteRead as e:
                        # 断网时已收到的部分数据仍要落盘，供下次 Range 续传
                        if e.partial:
                            f.write(e.partial)
                        raise
                    if not chunk:
                        break
                    f.write(chunk)
                    read_since += len(chunk)
                    if len(first) < HEAD_BYTES:
                        first += chunk[:HEAD_BYTES - len(first)]
                        if len(first) >= 4096 and dedup:
                            # 早停判断：前 16KB 与本地任一文件指纹一致即立刻停
                            hs = head_sig(first)
                            for rec in self.db.by_head.get(hs, []):
                                f.close()
                                self._clear_part(part_path, meta_path)
                                return self._handle_duplicate(
                                    rec, key, etag, "早停去重(仅%.0fKB)" % (len(first) / 1024.0),
                                    len(first))
                    if total_hint and os.path.getsize(part_path) >= total_hint:
                        break
            got = os.path.getsize(part_path)
            if total_hint and got < total_hint:
                raise IOError("下载不完整(%d/%d bytes)，已保留断点" % (got, total_hint))
            if ctype and not ctype.startswith("image/") and not sniff_ext(first):
                self._clear_part(part_path, meta_path)
                return {"status": "invalid", "note": "非图片响应(%s)" % ctype}
            if not sniff_ext(first):
                self._clear_part(part_path, meta_path)
                return {"status": "invalid", "note": "非图片文件头"}
            with open(part_path, "rb") as f:
                data = f.read()
        return self._evaluate_bytes(data, key, item, folder, opts, etag, "下载",
                                    part_path=part_path, meta_path=meta_path)

    def _evaluate_bytes(self, data, key, item, folder, opts, etag, note,
                        part_path=None, meta_path=None):
        ext = sniff_ext(data)
        if not ext or len(data) < 1000:
            self._clear_part(part_path, meta_path)
            return {"status": "invalid", "note": "非图片或文件过小"}
        sha = hashlib.sha256(data).hexdigest()
        hs = head_sig(data)
        rec = self.db.by_hash.get(sha) if opts.get("dedup", True) else None
        if rec and os.path.isfile(os.path.join(self.out, rec["relpath"])):
            self._clear_part(part_path, meta_path)
            return self._handle_duplicate(rec, key, etag, "SHA256重复(整图)", len(data))
        os.makedirs(folder, exist_ok=True)
        img_seq = int(item.get("img_seq") or 1)
        dest = os.path.join(folder, "%02d.%s" % (img_seq, ext))
        k = 2
        while os.path.exists(dest):
            dest = os.path.join(folder, "%02d_%d.%s" % (img_seq, k, ext))
            k += 1
        with open(dest, "wb") as f:
            f.write(data)
        self._clear_part(part_path, meta_path)
        rel = os.path.relpath(dest, self.out).replace("\\", "/")
        self.db.put_file(sha, rel, len(data), hs)
        self.db.put_url_cache(key, sha, rel, len(data), etag, hs)
        self.stats["saved"] += 1
        self.stats["bytes_downloaded"] += len(data)
        self.saves_since_sync += 1
        if self.saves_since_sync >= 40:
            self.db.sync_legacy_index()
            self.saves_since_sync = 0
        return {"status": "saved", "file_rel": rel, "sha256": sha, "size": len(data),
                "etag": etag, "head_sig": hs, "note": note}

    def _process_item(self, item, folder, opts):
        key = item["url_key"]
        urls = [item["url"]]
        if item.get("fallback_url"):
            urls.append(item["fallback_url"])
        last_err = ""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            if self.control.interrupted():
                raise InterruptError()
            try:
                for ui, url in enumerate(urls):
                    if self.http.is_host_blocked(url):
                        last_err = "站点暂不可用，快速跳过(%s)" % self.http._host(url)
                        if ui + 1 < len(urls):
                            continue
                        raise HostCooldownError(last_err)
                    try:
                        out = self._try_url(url, key, item, folder, opts)
                    except InterruptError:
                        raise
                    except HostCooldownError:
                        raise
                    except Exception as e:
                        last_err = short_err(e)
                        if is_fatal_network_error(e):
                            self.http.mark_host_bad(url, e)
                        if ui + 1 < len(urls):
                            continue
                        raise
                    if out["status"] == "invalid" and ui + 1 < len(urls):
                        last_err = out.get("note", "无效响应")
                        continue
                    out["attempts"] = attempt
                    return out
                return {"status": "invalid", "note": last_err or "全部候选无效", "attempts": attempt}
            except HostCooldownError as e:
                self.consec_net += 1
                return {"status": "failed", "note": short_err(e), "attempts": 1}
            except InterruptError:
                raise
            except Exception as e:
                last_err = short_err(e)
                net = is_network_error(e)
                if net:
                    self.consec_net += 1
                # 网络异常最多试 MAX_NET_ATTEMPTS 次；站点已熔断则立即放弃，不再等待
                if (net and attempt >= MAX_NET_ATTEMPTS) or all(
                        self.http.is_host_blocked(u) for u in urls):
                    return {"status": "failed", "note": last_err, "attempts": attempt}
                if attempt < MAX_ATTEMPTS:
                    self.log("  请求异常(%d/%d)%s：%s" % (attempt, MAX_ATTEMPTS,
                                                     " [网络]" if net else "", last_err))
                    try:
                        self.http.refresh()
                    except Exception:
                        pass
                    time.sleep(0.2 if net else min(2 ** attempt, 6))
                else:
                    return {"status": "failed", "note": last_err, "attempts": attempt}
        return {"status": "failed", "note": last_err, "attempts": MAX_ATTEMPTS}

    def _run_items(self, job_id, items, folder, opts):
        for item in items:
            c = self._check()
            if c == "stop":
                return False
            # NET_FAIL_PAUSE=0 时不做自动暂停，故障站点由熔断机制快速跳过并记入失败清单
            if NET_FAIL_PAUSE and self.consec_net >= NET_FAIL_PAUSE:
                self.control.pause("连续网络异常，已自动暂停并保存断点；网络恢复后点「继续」")
                self.log("检测到网络中断，已快速暂停并保存断点（%s）" % self.control.pause_reason)
                self._check()
                self.consec_net = 0
            fld = item.get("folder") or folder or self.out
            if not os.path.isabs(fld):
                fld = os.path.join(self.out, fld)
            try:
                out = self._process_item(item, fld, opts)
            except InterruptError:
                return self._check() != "stop"
            st = out["status"]
            # 仅成功/无效响应才重置连续计数，连续失败（含熔断跳过）才可达到自动暂停阈值
            if st in ("saved", "duplicate", "invalid"):
                self.consec_net = 0
            fields = {"status": st, "note": out.get("note", ""),
                      "error": out.get("note", "") if st in ("failed", "invalid") else "",
                      "attempts": out.get("attempts", 1), "file_rel": out.get("file_rel", ""),
                      "sha256": out.get("sha256", ""), "size": out.get("size", 0),
                      "etag": out.get("etag", ""), "head_sig": out.get("head_sig", "")}
            self.db.update_item(item["id"], **fields)
            tag = item["url_key"][:60]
            if st in ("saved", "duplicate"):
                self.db.resolve_failure(item["url_key"])
            else:
                self.db.record_failure(item, out.get("note", ""), out.get("attempts", 1))
            if st == "saved":
                self.log("  保存  [%s] -> %s (%s)" % (tag, out["file_rel"], out.get("note", "")))
            elif st == "duplicate":
                self.log("  跳过[重复] %s  %s" % (tag, out.get("note", "")))
            elif st == "invalid":
                self.stats["invalid"] += 1
                self.log("  舍弃[无效] %s  %s" % (tag, out.get("note", "")))
            else:
                self.stats["failed"] += 1
                self.log("  失败  %s  %s" % (tag, out.get("note", "")))
        return True

    def _run_thread(self, job_id, tid, title_hint, url1, opts, page_spec):
        with self.db.lock:
            r = self.db.conn.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
        if r and r[0] == "discarded":
            return False
        if self.db.is_done_thread(job_id, tid):
            self.skipped_threads += 1
            return True
        title, page_max, imgs = collect_thread(self.sess, url1)
        title = title or title_hint or ("帖子%s" % tid)
        if (page_spec or "").strip().lower() in ("all", "全部", "*"):
            pages = list(range(1, page_max + 1))
        else:
            pages = [p for p in parse_page_spec(page_spec, page_max) if p <= page_max] or [1]
        records = list(imgs)
        for pg in pages:
            if pg == 1:
                continue
            if self._check() == "stop":
                return False
            _, _, more = collect_thread(self.sess, thread_url(tid, pg))
            records.extend(more)
        self.db.update_job(job_id, current_title=title[:120], topics_done=self.db.get_job(job_id)["topics_done"] + 1)
        self.stats["topics"] += 1
        self.log("帖子《%s》 tid=%s：%d 页，贴图 %d 张" % (title[:40], tid, len(pages), len(records)))
        if not records:
            return True
        existing = self.db.thread_items(job_id, tid)
        if existing and all(x["status"] != "pending" for x in existing):
            return True
        topic_seq = existing[0]["topic_seq"] if existing else self._next_topic_seq(job_id)
        folder, _ = self._resolve_folder(job_id, tid, title, topic_seq)
        seq = self.db.next_seq(job_id)
        for i, (src, fb, name) in enumerate(records, 1):
            self.db.add_item(job_id, seq=seq + i - 1, page=pages[0], topic_seq=topic_seq,
                             tid=tid, topic_title=title, topic_url=url1, folder=folder,
                             img_seq=i, url=src, url_key=url_key(src), fallback_url=fb,
                             status="pending")
        pending = self.db.pending_items(job_id, include_failed=True)
        pending = [x for x in pending if x["tid"] == tid]
        ok = self._run_items(job_id, pending, folder, opts)
        if ok and not any(x["status"] == "pending" for x in self.db.thread_items(job_id, tid)):
            self.db.mark_done_thread(job_id, tid, title)
        return ok

    def run(self):
        params = self.params
        url = (params.get("url") or "").strip()
        resume_id = params.get("resume_job_id")
        retry_failed = bool(params.get("retry_failed"))
        opts = {
            "pages": str(params.get("pages") or "").strip(),
            "min_bytes": max(1000, int(params.get("min_kb") or 1) * 1024),
            "prefer_original": bool(params.get("prefer_original", False)),
            "dedup": bool(params.get("dedup", True)),
        }
        self.opts = opts
        try:
            target = parse_target(url) if url else {"kind": "", "key": "", "url": ""}
        except Exception:
            target = {"kind": "", "key": "", "url": ""}
        if resume_id is True:
            rj = self.db.resumable_job()
            resume_id = rj["id"] if rj else None
        res_job = self.db.get_job(int(resume_id)) if resume_id else None
        if res_job and res_job["status"] in ("paused", "interrupted", "running"):
            job_id = res_job["id"]
            self.out = res_job["out"]
            self.db.close()
            self.db = StateDB(self.out)
            try:
                opts = json.loads(res_job["options"])
            except Exception:
                pass
            self.opts = opts
            if retry_failed:
                n = self.db.reset_failed(job_id)
                self.log("已重置 %d 条失败记录，准备重试" % n)
            self.db.update_job(job_id, status="running", note="")
            self.stats["topics"] = self.db.get_job(job_id)["topics_done"]
            try:
                self.saved_pages = json.loads(res_job.get("pages_json") or "[]")
            except Exception:
                self.saved_pages = []
            self.log("从断点继续任务 #%d：%s" % (job_id, res_job["source"]))
        else:
            pages = []
            if target["kind"] == "forum":
                pages = parse_page_spec(opts["pages"], 200)
            job_id = self.db.create_job(url or res_job["source"], self.out, opts, pages)
            self.log("新建任务 #%d  %s  保存目录：%s" % (job_id, url or "(断点)", self.out))

        self.job_id = job_id
        self.control.job_id = job_id
        self.control.out = self.out
        self.db.seed_legacy_index(self.log)
        try:
            with BrowserSession(headless=not bool(self.params.get("show_browser"))) as sess:
                self.sess = sess
                self.http = HttpClient(sess.ctx, log=self.log)
                kind = target["kind"]
                if kind == "image":
                    key = url_key(url)
                    seq = self.db.next_seq(job_id)
                    self.db.add_item(job_id, seq=seq, page=0, topic_seq=1,
                                     tid="", topic_title="单图", topic_url=url,
                                     folder=self.out, img_seq=1, url=url, url_key=key,
                                     status="pending")
                    folder = self.out
                    self._run_items(job_id, self.db.pending_items(job_id), folder, opts)
                elif kind == "thread":
                    tid = target["key"]
                    self._run_thread(job_id, tid, "", thread_url(tid, 1), opts, opts["pages"])
                elif kind == "forum":
                    fid = target["key"]
                    for attempt in range(3):
                        html = sess.open(forum_url(fid, 1))
                        if not is_notice_page(html):
                            break
                        if attempt < 2:
                            time.sleep(1.5 * (attempt + 1))
                    total = parse_page_count(html)
                    if self.saved_pages:
                        pages = self.saved_pages
                        done_pages = self.db.get_job(job_id)["done_pages"] or 0
                        start_i = max(0, min(done_pages - 1, len(pages))) if done_pages else 0
                        pages = pages[start_i:]
                        base_pi = start_i
                    else:
                        pages = parse_page_spec(opts["pages"], total)
                        self.db.update_job(job_id, pages_json=json.dumps(pages))
                        base_pi = 0
                    valid = [p for p in pages if p <= total]
                    out_of_range = [p for p in pages if p > total]
                    if out_of_range:
                        self.log("提示：版块 fid=%s 实际只有 %d 页，页码 %s 超出范围，已忽略"
                                 % (fid, total, out_of_range[:12]))
                    pages = valid
                    if not pages:
                        self.log("没有有效页码可处理；该范围的图片如已下载过，不会产生新下载")
                        self.db.update_job(job_id, done_pages=max(base_pi, 0))
                    self.log("版块 fid=%s：共 %s 页，本次读取第 %s 页" % (fid, total, pages))
                    for pi, pg in enumerate(pages, base_pi + 1):
                        c = self._check()
                        if c == "stop":
                            break
                        entries = collect_forum_page(sess, forum_url(fid, pg))
                        self.log("第 %s 页：%s 个主题（%d/%d）" % (pg, len(entries), pi, len(pages)))
                        for e in entries:
                            c = self._check()
                            if c == "stop":
                                break
                            if self.db.is_done_thread(job_id, e["tid"]):
                                continue
                            old = self.db.thread_items(job_id, e["tid"])
                            if old and not any(x["status"] == "pending" for x in old) and not retry_failed:
                                continue
                            try:
                                ok = self._run_thread(job_id, e["tid"], e["title"],
                                                      thread_url(e["tid"], 1), opts, "")
                                if not ok:
                                    break
                            except Exception as ex:
                                self.thread_errors += 1
                                self.log("  帖子 %s 处理失败：%s" % (e["tid"], short_err(ex)))
                        self.db.update_job(job_id, done_pages=pi)
                        if self.control.interrupted():
                            break
                else:
                    # 仅恢复断点（无 URL）
                    pend = self.db.pending_items(job_id)
                    if pend:
                        self._run_items(job_id, pend, self.out, opts)
        except InterruptError:
            pass
        except Exception:
            self.db.update_job(job_id, status="interrupted", note="任务异常中断，可从断点继续")
            self.db.close()
            raise
        self.db.sync_legacy_index()
        stats = self.db.job_stats(job_id)
        job = self.db.get_job(job_id) or {}
        if self.control.stop_flag:
            status = "cancelled"
        elif self.control.paused or self.control.pause_flag:
            status = "paused"
        elif any(k in stats["by_status"] for k in ("pending", "failed")):
            status = "paused"
        else:
            status = "completed"
        self.db.update_job(job_id, status=status,
                           note=self.control.pause_reason if status == "paused" else "")
        res = {
            "job_id": job_id, "status": status,
            "threads": self.stats["topics"] or job.get("topics_done", 0),
            "candidates": stats["total"],
            "saved": self.stats["saved"],
            "duplicates": self.stats["duplicates"],
            "zero_traffic": self.stats["zero_traffic"],
            "early_abort": self.stats["early_abort"],
            "invalid": self.stats["invalid"],
            "failed": self.thread_errors + stats["by_status"].get("failed", {}).get("count", 0),
            "bytes_downloaded": self.stats["bytes_downloaded"],
            "bytes_saved": self.stats["bytes_saved"],
            "pending": stats["by_status"].get("pending", {}).get("count", 0),
            "skipped_threads": self.skipped_threads,
            "pause_reason": self.control.pause_reason,
        }
        self.log("本次结束：新增 %d 张，去重跳过 %d（其中零流量 %d、早停 %d），"
                 "跳过已完成主题 %d 个，下载 %.1f MB，省下 %.1f MB，失败 %d；状态：%s"
                 % (res["saved"], res["duplicates"], res["zero_traffic"], res["early_abort"],
                    self.skipped_threads, res["bytes_downloaded"] / 1048576.0,
                    res["bytes_saved"] / 1048576.0, res["failed"], status))
        self.db.close()
        return res


def migrate_failed_items(out):
    """把旧任务中已记录的 failed/invalid 图片补进独立失败清单（幂等）。"""
    if not os.path.isfile(os.path.join(out, ".downloader_state.sqlite")):
        return 0
    db = StateDB(out, init_schema=False, load_memory=False, busy_timeout=1.5)
    try:
        rows = db.conn.execute("""
            SELECT i.* FROM items i JOIN jobs j ON j.id=i.job_id
            WHERE i.status IN ('failed','invalid') AND j.status != 'discarded'
            ORDER BY i.id DESC
        """).fetchall()
        seen, added = set(), 0
        for r in rows:
            d = dict(r)
            k = d.get("url_key")
            if not k or k in seen:
                continue
            seen.add(k)
            with db.lock:
                exists = db.conn.execute("SELECT status FROM failures WHERE url_key=?", (k,)).fetchone()
            if not exists or exists[0] != "open":
                db.record_failure(d, d.get("error") or d.get("note") or "历史失败",
                                  d.get("attempts") or 1)
                added += 1
        return added
    finally:
        db.close()


def failure_summary(out, limit=30):
    """返回某输出目录未正常下载图片的统计与最近明细。"""
    db = StateDB(out, init_schema=False, load_memory=False, busy_timeout=1.5)
    try:
        rows = db.open_failures()
        return {"out": out, "count": len(rows),
                "file": os.path.join(out, "未下载图片清单.txt"),
                "items": [{"url": r.get("url") or "", "topic_title": r.get("topic_title") or "",
                           "img_seq": r.get("img_seq") or 0, "reason": r.get("reason") or "",
                           "last_at": r.get("last_at") or "", "retry_count": r.get("retry_count") or 0}
                          for r in rows[:limit]]}
    finally:
        db.close()


def retry_failures(out, log=print, control=None):
    """将记录下来的未正常下载图片打包为独立任务，只重下这些图片（不重爬版块）。"""
    db = StateDB(out, init_schema=False, load_memory=False, busy_timeout=1.5)
    try:
        rows = db.open_failures()
        if not rows:
            return {"ok": False, "error": "当前没有未正常下载的图片"}
        opts = {"pages": "", "min_bytes": 1024, "prefer_original": False,
                "dedup": True, "retry_only": True}
        jid = db.create_job("重下未正常下载的图片", out, opts, [])
        for i, r in enumerate(rows, 1):
            db.add_item(jid, seq=i, page=0, topic_seq=0,
                        tid=r.get("tid") or "", topic_title=r.get("topic_title") or "未下载图片",
                        topic_url=r.get("topic_url") or "", folder=r.get("folder") or out,
                        img_seq=r.get("img_seq") or i, url=r.get("url") or "",
                        url_key=r["url_key"], fallback_url=r.get("fallback_url") or "",
                        status="pending")
        log("建立失败图片重下任务 #%d：共 %d 张" % (jid, len(rows)))
    finally:
        db.close()
    return run_job({"url": "", "out": out, "resume_job_id": jid, "retry_only": True},
                   log=log, control=control)


def run_job(params, log=print, control=None):
    runner = JobRunner(params, log=log, control=control)
    try:
        return runner.run()
    finally:
        try:
            runner.db.write_failures_file(force=True)
        except Exception:
            pass
        try:
            runner.db.close()
        except Exception:
            pass


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("用法：python engine.py <链接> [页码] [输出目录] [--resume]")
        sys.exit(1)
    p = {"url": sys.argv[1], "pages": sys.argv[2] if len(sys.argv) > 2 else "",
         "out": sys.argv[3] if len(sys.argv) > 3 and not sys.argv[3].startswith("--") else DEFAULT_OUT}
    if "--resume" in sys.argv:
        p["resume_job_id"] = True
    print(run_job(p))
