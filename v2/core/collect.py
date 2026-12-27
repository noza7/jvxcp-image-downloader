# -*- coding: utf-8 -*-
"""页面解析层：从论坛页面提取“贴图附件”元数据（aid、原文件名、显示图地址）。

只信任帖子正文容器内的附件块（span[id^=att_]），页面其它位置的头像、等级图标、
勋章、广告横幅、表情等一律不进入候选。
"""
import re
from urllib.parse import urljoin

from . import site

_JS_THREAD = r"""
() => {
    const atts = [];
    document.querySelectorAll('[id^=att_]').forEach(sp => {
        const aid = (sp.id || '').replace('att_', '');
        if (!/^\d+$/.test(aid)) return;
        const img = sp.querySelector('span.J_attImg img, img[src*="/attachment/"], img[src*="pic.wdsz.my"]');
        const a = sp.querySelector('a[href*="aid="]');
        const menu = sp.querySelector('[id^=menu_att]');
        let tip = menu ? (menu.innerText || '').trim() : '';
        tip = tip.replace(/^图片[:：]\s*/, '').trim();
        const txt = (sp.innerText || '').trim();
        atts.push({
            aid: aid,
            img: img ? (img.getAttribute('src') || '') : '',
            href: a ? (a.getAttribute('href') || '') : '',
            tip: tip,
            txt: txt.slice(0, 200)
        });
    });
    const crumb = ((document.querySelector('#breadCrumb') || {}).innerText || '').trim();
    return {title: document.title || '', crumb: crumb, atts: atts, href: location.href};
}
"""

_JS_FORUM = r"""
() => Array.from(document.querySelectorAll('#threadlist a.subject_t'))
        .map(a => ({title: (a.textContent || '').trim(), href: a.href}))
"""


def _thread_title(crumb, doc_title, tid):
    parts = [p.strip() for p in re.split(r"[>》]", crumb or "") if p.strip()]
    if parts:
        return parts[-1]
    t = re.sub(r"\s*-\s*第\d+页.*$", "", doc_title or "")
    t = re.sub(r"\s*-\s*武当休闲山庄.*$", "", t).strip()
    return t or f"帖子{tid}"


def collect_thread_page(sess, url, log=None):
    """解析一个帖子页，返回 (meta, attachments)。

    attachment = {aid:int, kind:'image'|'file', name:原文件名, display_url:显示图地址}
    """
    html = sess.open(url)
    info = sess.page.evaluate(_JS_THREAD)
    tid_m = re.search(r"tid-(\d+)", url)
    tid = tid_m.group(1) if tid_m else ""
    meta = {
        "title": _thread_title(info.get("crumb"), info.get("title"), tid),
        "page_max": site.parse_page_count(html),
        "url": url,
    }
    out = []
    for a in info.get("atts", []):
        aid = int(a["aid"])
        img = (a.get("img") or "").strip()
        if img.startswith("//"):
            img = "https:" + img
        elif img.startswith("/"):
            img = site.BASE + img
        name = a.get("tip") or ""
        if not name:
            # 非图片附件（zip/rar 等）：文本形如 “xxx.zip (2253 K) 下载次数:437”
            m = re.match(r"(.+?\.(?:zip|rar|7z|txt|pdf|docx?|xlsx?))\s*\(", a.get("txt") or "", re.I)
            name = m.group(1).strip() if m else ""
        kind = "image" if img else "file"
        out.append({"aid": aid, "kind": kind, "name": name, "display_url": img if kind == "image" else ""})
    return meta, out


def collect_forum_page(sess, url):
    """解析版块列表页，返回 [{title, href, tid}]。"""
    sess.open(url)
    entries = sess.page.evaluate(_JS_FORUM)
    res = []
    for e in entries or []:
        m = re.search(r"tid-(\d+)", e.get("href") or "")
        if m:
            res.append({"title": (e.get("title") or "").strip(), "href": e.get("href"), "tid": m.group(1)})
    return res