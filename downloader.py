# -*- coding: utf-8 -*-
"""武当休闲山庄图片下载器（输入版块/帖子链接，自动下载正文图片并按内容去重）。

用法：
  双击 start_downloader.bat 打开界面，粘贴链接即可；
  或命令行：python downloader.py "https://jvcxp.live/thread-htm-fid-487.html"
"""
import os
import re
import sys
import json
import time
import hashlib
import threading
import urllib.parse
import urllib.request
from playwright.sync_api import sync_playwright

PROFILE = os.path.expanduser("~/.workbuddy/skills/playwright-browser-agent/.browser_profile")
DEFAULT_OUT = r"E:\武当休闲山庄\下载图片"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Referer": "https://jvcxp.live/",
}
IMG_RE = re.compile(r"\.(jpg|jpeg|png|webp)(\?|$)", re.I)


def safe_name(s):
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", s).strip(" ._")
    return s[:90] or "untitled"


def parse_pages(spec, url=""):
    """解析页码范围：空/None -> 链接自带页码或第1页；支持 3、1-3、1-3,5、2,4。"""
    if not spec or not str(spec).strip():
        m = re.search(r"-page-(\d+)\.html", url)
        return [int(m.group(1))] if m else [1]
    pages = []
    for part in re.split(r"[,，\s]+", str(spec).strip()):
        if not part:
            continue
        m = re.fullmatch(r"(\d+)\s*[-~]\s*(\d+)", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a < 1 or b < a or b - a > 200:
                raise ValueError("页码范围无效：" + part)
            pages.extend(range(a, b + 1))
        elif part.isdigit() and int(part) >= 1:
            pages.append(int(part))
        else:
            raise ValueError("页码格式无效：" + part)
    return sorted(set(pages))


def forum_page_url(url, page):
    """生成版块指定页链接：thread-htm-fid-<fid>-page-<n>.html"""
    m = re.search(r"thread-htm-fid-(\d+)", url)
    if not m:
        return url
    fid = m.group(1)
    return f"https://jvcxp.live/thread-htm-fid-{fid}-page-{page}.html" if page > 1 \
        else f"https://jvcxp.live/thread-htm-fid-{fid}.html"


def parse_target(url):
    """识别链接类型：forum / thread / image。"""
    url = url.strip()
    if not url.startswith("http"):
        raise ValueError("请输入完整的 http(s) 链接")
    if IMG_RE.search(urllib.parse.urlparse(url).path) and "pic.wdsz.my" in url:
        return ("image", "", url)
    m = re.search(r"fid-(\d+)", url)
    if "thread-htm-fid-" in url or ("fid-" in url and "read-htm-tid-" not in url):
        return ("forum", m.group(1) if m else "", url)
    if re.search(r"tid-(\d+)", url):
        return ("thread", re.search(r"tid-(\d+)", url).group(1), url)
    raise ValueError("未识别的链接：需要版块页(thread-htm-fid-)、帖子页(read-htm-tid-)或图片直链")


def build_index(out_root):
    """扫描输出目录已有图片，按内容哈希建立去重索引（兼容旧文件）。"""
    idx_path = os.path.join(out_root, ".dedup_index.json")
    index = {}
    if os.path.exists(idx_path):
        try:
            with open(idx_path, "r", encoding="utf-8") as f:
                index = json.load(f)
        except Exception:
            index = {}
    for root, _, files in os.walk(out_root):
        for fn in files:
            if not IMG_RE.search(fn) or fn.startswith("."):
                continue
            p = os.path.join(root, fn)
            rel = os.path.relpath(p, out_root).replace("\\", "/")
            if rel not in index.values():
                try:
                    with open(p, "rb") as f:
                        index[hashlib.sha256(f.read()).hexdigest()] = rel
                except Exception:
                    pass
    return index, idx_path


def fetch_bytes(src):
    req = urllib.request.Request(src, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=25) as resp:
        ct = resp.headers.get("Content-Type", "")
        data = resp.read()
    if not ct.startswith("image/") or len(data) < 1000:
        return None
    return data


def run_job(url, out_root=None, dedup=True, per_topic=True, pages_spec=None, limit=0, log=print):
    """主流程：解析链接 -> 收集图片 -> 下载 -> 内容去重 -> 写报告。"""
    out_root = out_root or DEFAULT_OUT
    os.makedirs(out_root, exist_ok=True)
    kind, key, clean_url = parse_target(url)
    pages = parse_pages(pages_spec, clean_url) if kind == "forum" else []
    index, idx_path = build_index(out_root)
    log(f"链接类型：{kind}  {clean_url}")
    if kind == "forum":
        log(f"页码范围：{pages_spec or '默认'} -> 第 {pages} 页")
    log(f"保存目录：{out_root}   去重：{'开' if dedup else '关'}")

    topics = []  # [(page, title, post_url, [img_urls])]
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            PROFILE, headless=True,
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/161.0.0.0 Safari/537.36"),
            args=["--disable-blink-features=AutomationControlled"])
        ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', {get:()=>false});")
        page = ctx.new_page()
        try:
            if kind == "image":
                topics.append((0, "单张图片", clean_url, [clean_url]))
            elif kind == "thread":
                page.goto(clean_url, wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(500)
                info = page.evaluate("""() => {
                    const box = document.getElementById('read_tpc') || document.body;
                    const imgs = Array.from(box.querySelectorAll('img'))
                        .map(i => i.getAttribute('src') || '')
                        .filter(s => s.includes('/attachment/') || s.includes('pic.wdsz.my'));
                    const crumb = (document.querySelector('#breadCrumb')||{}).innerText || '';
                    return {crumb: crumb.trim(), imgs: [...new Set(imgs)]};
                }""")
                m = re.search(r"([^>]+)>\s*([^>]+)$", info["crumb"], re.S)
                title = (m.group(2).strip() if m else key).split("\n")[0].strip()
                topics.append((0, title or key, clean_url, info["imgs"]))
            else:
                for pg in pages:
                    list_url = forum_page_url(clean_url, pg)
                    page.goto(list_url, wait_until="domcontentloaded", timeout=45000)
                    page.wait_for_timeout(700)
                    entries = page.evaluate("""() => Array.from(document.querySelectorAll('#threadlist a.subject_t'))
                        .map(a => ({title: a.textContent.trim(), href: a.href}))""")
                    log(f"第 {pg} 页：{len(entries)} 个主题")
                    if limit:
                        entries = entries[:limit]
                    for e in entries:
                        post_url = urllib.parse.urljoin(list_url, e["href"])
                        page.goto(post_url, wait_until="domcontentloaded", timeout=45000)
                        page.wait_for_timeout(350)
                        imgs = page.evaluate("""() => {
                            const box = document.getElementById('read_tpc') || document.body;
                            return [...new Set(Array.from(box.querySelectorAll('img'))
                                .map(i => i.getAttribute('src') || '')
                                .filter(s => s.includes('/attachment/') || s.includes('pic.wdsz.my')))];
                        }""")
                        topics.append((pg, e["title"] or key, post_url, imgs))
                        log(f"  解析：{e['title'][:50]} -> {len(imgs)} 张")
        finally:
            ctx.close()

    saved = dup = failed = 0
    report = []
    for i, (pg, title, post_url, imgs) in enumerate(topics, 1):
        folder = out_root if not per_topic else os.path.join(out_root, f"{i:02d}_{safe_name(title)}")
        os.makedirs(folder, exist_ok=True)
        n_saved = n_dup = 0
        for j, src in enumerate(imgs, 1):
            if src.startswith("//"):
                src = "https:" + src
            elif src.startswith("/"):
                src = "https://jvcxp.live" + src
            ext = ".jpg"
            me = IMG_RE.search(urllib.parse.urlparse(src).path)
            if me:
                ext = "." + me.group(1).lower()
            try:
                data = fetch_bytes(src)
                if data is None:
                    failed += 1
                    continue
                h = hashlib.sha256(data).hexdigest()
                if dedup and h in index:
                    n_dup += 1
                    dup += 1
                    continue
                dest = os.path.join(folder, f"{j:02d}{ext}")
                with open(dest, "wb") as f:
                    f.write(data)
                if dedup:
                    index[h] = os.path.relpath(dest, out_root).replace("\\", "/")
                n_saved += 1
                saved += 1
                time.sleep(0.1)
            except Exception as e:
                failed += 1
                log(f"  下载失败：{src[:80]} ({e})")
        report.append({"page": pg, "title": title, "url": post_url, "found": len(imgs),
                       "saved": n_saved, "duplicates": n_dup, "folder": folder})
        log(f"完成 [{i}/{len(topics)}] {title[:50]}：新增 {n_saved}，重复跳过 {n_dup}")

    if dedup:
        with open(idx_path, "w", encoding="utf-8") as f:
            json.dump(index, f, ensure_ascii=False)
    with open(os.path.join(out_root, "download_report.json"), "w", encoding="utf-8") as f:
        json.dump({"source": clean_url, "pages": pages, "saved": saved, "duplicates": dup,
                   "failed": failed, "topics": report}, f, ensure_ascii=False, indent=2)
    log(f"全部完成：新增 {saved} 张，去重跳过 {dup} 张，失败 {failed} 张")
    return {"saved": saved, "duplicates": dup, "failed": failed, "topics": len(topics)}


def main_cli():
    if len(sys.argv) < 2:
        print("用法：python downloader.py <链接> [输出目录] [页码范围，如 1-3 或 2,4]")
        print("      python downloader.py --retry [输出目录]   # 重新下载未正常下载的图片")
        return
    import engine
    if sys.argv[1] == "--retry":
        out = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else DEFAULT_OUT
        engine.migrate_failed_items(out)
        print(engine.retry_failures(out))
        return
    out = sys.argv[2] if len(sys.argv) > 2 and sys.argv[2] else DEFAULT_OUT
    pages_spec = sys.argv[3] if len(sys.argv) > 3 else None
    # 命令行也走断点续传 + 低流量去重引擎
    engine.run_job({"url": sys.argv[1], "out": out, "pages": pages_spec or ""})


def main_gui():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    class App(tk.Tk):
        def __init__(self):
            super().__init__()
            self.title("图片下载器 · 自动去重")
            self.geometry("760x520")
            self.minsize(640, 440)
            frm = ttk.Frame(self, padding=12)
            frm.pack(fill="both", expand=True)
            frm.columnconfigure(1, weight=1)

            ttk.Label(frm, text="版块 / 帖子 / 图片链接：").grid(row=0, column=0, sticky="w", pady=4)
            self.url = tk.StringVar()
            ttk.Entry(frm, textvariable=self.url).grid(row=0, column=1, columnspan=2, sticky="ew", pady=4)

            ttk.Label(frm, text="页码范围（仅版块链接）：").grid(row=1, column=0, sticky="w", pady=4)
            self.pages = tk.StringVar()
            ttk.Entry(frm, textvariable=self.pages).grid(row=1, column=1, columnspan=2, sticky="ew", pady=4)
            ttk.Label(frm, text="如 1-3、2、1-3,5；留空默认为第 1 页").grid(row=2, column=1, columnspan=2, sticky="w")

            ttk.Label(frm, text="保存目录：").grid(row=3, column=0, sticky="w", pady=4)
            self.out = tk.StringVar(value=DEFAULT_OUT)
            ttk.Entry(frm, textvariable=self.out).grid(row=3, column=1, sticky="ew", pady=4)
            ttk.Button(frm, text="选择…", command=self.choose_dir).grid(row=3, column=2, padx=6, pady=4)

            self.dedup = tk.BooleanVar(value=True)
            self.per_topic = tk.BooleanVar(value=True)
            ttk.Checkbutton(frm, text="按图片内容去重（SHA256，跨文件夹、跨批次生效）",
                            variable=self.dedup).grid(row=4, column=0, columnspan=3, sticky="w")
            ttk.Checkbutton(frm, text="每个主题单独建文件夹",
                            variable=self.per_topic).grid(row=5, column=0, columnspan=3, sticky="w")

            bar = ttk.Frame(frm)
            bar.grid(row=6, column=0, columnspan=3, pady=8, sticky="ew")
            self.btn = ttk.Button(bar, text="开始下载", command=self.start)
            self.btn.pack(side="left")
            ttk.Button(bar, text="打开保存目录", command=self.open_dir).pack(side="left", padx=8)
            ttk.Button(bar, text="清空日志", command=lambda: self.log_box.delete("1.0", "end")).pack(side="left")

            self.log_box = tk.Text(frm, wrap="word", height=15)
            self.log_box.grid(row=7, column=0, columnspan=3, sticky="nsew")
            sb = ttk.Scrollbar(frm, command=self.log_box.yview)
            sb.grid(row=7, column=3, sticky="ns")
            self.log_box.configure(yscrollcommand=sb.set)
            ttk.Label(frm, text="仅用于下载公开合法的图片资料；付费隐藏内容不会购买。",
                      foreground="#666").grid(row=8, column=0, columnspan=3, sticky="w", pady=(6, 0))

        def choose_dir(self):
            d = filedialog.askdirectory(initialdir=self.out.get() or DEFAULT_OUT)
            if d:
                self.out.set(d)

        def open_dir(self):
            os.startfile(self.out.get() or DEFAULT_OUT)

        def log(self, msg):
            self.after(0, lambda: (self.log_box.insert("end", str(msg) + "\n"),
                                   self.log_box.see("end")))

        def start(self):
            url = self.url.get().strip()
            if not url:
                messagebox.showwarning("提示", "请先输入链接")
                return
            self.btn.configure(state="disabled")
            def work():
                try:
                    import engine
                    engine.run_job(
                        {"url": url, "out": self.out.get().strip() or DEFAULT_OUT,
                         "pages": self.pages.get().strip(), "dedup": self.dedup.get()},
                        log=self.log)
                except Exception as e:
                    self.log("错误：" + str(e))
                    messagebox.showerror("错误", str(e))
                finally:
                    self.after(0, lambda: self.btn.configure(state="normal"))
            threading.Thread(target=work, daemon=True).start()

    App().mainloop()


if __name__ == "__main__":
    if len(sys.argv) > 1:
        main_cli()
    else:
        main_gui()
