# -*- coding: utf-8 -*-
"""站点规则：链接识别、页面地址拼装、附件下载地址构造。

站内结构（phpwind 8.7）：
  - 主题帖：  /read-htm-tid-<tid>.html ，分页 /read-htm-tid-<tid>-page-<n>.html
  - 版块页：  /thread-htm-fid-<fid>.html，分页 /thread-htm-fid-<fid>-page-<n>.html
  - 显示图：  https://pic.wdsz.my/attachment/Mon_<年月>/<fid>_<uid>_<随机串>.jpg?<随机数>
              （文件名随机串不可枚举，无法由文件名推导其它图片）
  - 附件原图：/job.php?action=download&aid=<aid>
              （aid 为全站递增整数，同一帖子内连续；有效 aid 返回 image/*，
                不存在/无权限时返回 HTTP 200 的 text/html 提示页）
"""
import os
import re
from urllib.parse import urlparse

BASE = "https://jvcxp.live"
PIC_HOST = "pic.wdsz.my"
PROFILE = os.path.expanduser("~/.workbuddy/skills/playwright-browser-agent/.browser_profile")
IMG_EXT_RE = re.compile(r"\.(jpe?g|png|webp|bmp|gif)$", re.I)


def parse_target(url):
    """识别输入链接，返回 dict(kind, key, url)。

    kind: thread（帖子） / forum（版块） / image（图片直链或附件下载链接）
    """
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        raise ValueError("请输入完整的 http(s) 链接")
    p = urlparse(url)

    m = re.search(r"[?&]aid=(\d+)", url)
    if "job.php" in p.path and m:
        return {"kind": "image", "key": m.group(1), "url": url}

    if p.netloc.lower().endswith(PIC_HOST) or (IMG_EXT_RE.search(p.path) and "attachment" in p.path):
        return {"kind": "image", "key": os.path.basename(p.path), "url": url}

    m = re.search(r"tid-(\d+)", url) or re.search(r"[?&]tid=(\d+)", url)
    if m:
        return {"kind": "thread", "key": m.group(1), "url": url}

    m = re.search(r"fid-(\d+)", url) or re.search(r"[?&]fid=(\d+)", url)
    if m:
        return {"kind": "forum", "key": m.group(1), "url": url}

    raise ValueError("未识别的链接：支持帖子页(read-htm-tid-)、版块页(thread-htm-fid-)、图片直链或附件下载链接")


def thread_url(tid, page=1):
    if page and page > 1:
        return f"{BASE}/read-htm-tid-{tid}-page-{page}.html"
    return f"{BASE}/read-htm-tid-{tid}.html"


def forum_url(fid, page=1):
    if page and page > 1:
        return f"{BASE}/thread-htm-fid-{fid}-page-{page}.html"
    return f"{BASE}/thread-htm-fid-{fid}.html"


def attachment_download_url(aid):
    """构造附件原图下载链接（有效则返回图片，无效返回提示页，由校验层判定）。"""
    return f"{BASE}/job.php?action=download&aid={aid}"


def parse_page_count(html):
    """从页面 HTML 中推断最大页码。"""
    nums = [int(x) for x in re.findall(r"page-(\d+)\.html", html)]
    m = re.search(r"共\s*(\d+)\s*页", html)
    if m:
        nums.append(int(m.group(1)))
    return max(nums) if nums else 1


def parse_page_spec(spec, total=1):
    """解析页码范围：空 -> 第 1 页；all -> 1..total；支持 3、1-3、1-3,5。"""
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