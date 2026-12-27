# -*- coding: utf-8 -*-
"""编排层：采集 -> 构造候选链接 -> 校验 -> 保存 -> 报告。

输入可以是：帖子链接 / 版块链接 / 图片直链（含附件下载链接）。
"""
import os
import time

from . import site, builder, validate
from .browser import Session
from .collect import collect_thread_page, collect_forum_page
from .store import Store, write_report, safe_name

DEFAULT_OUT = r"E:\武当休闲山庄\下载图片"


def _new_stats():
    return {"threads": 0, "candidates": 0, "saved": 0, "duplicates": 0,
            "filtered_small": 0, "invalid": 0, "failed": 0, "bytes": 0}


def _process(sess, store, folder, cands, opts, stats, log, cancel):
    """逐条尝试候选链接：有效且大图 -> 保存；小图 -> 过滤；无效 -> 舍弃。"""
    saved_items = []
    min_side, min_kb = opts["min_side"], opts["min_kb"]
    prefer_original = opts["prefer_original"]
    for idx, c in enumerate(cands, 1):
        if cancel and cancel():
            log("  已手动取消")
            break
        attempts = c["attempts"]
        if not prefer_original:
            attempts = [a for a in attempts if a[0] != "original"] or attempts
        good, last_err = None, ""
        for kind, url in attempts:
            try:
                status, ct, data, _ = sess.http_get(url)
            except Exception as e:
                last_err = "请求异常：%s" % e
                continue
            v = validate.judge(data, min_side, min_kb)
            if v["reason"] == "invalid":
                last_err = "HTTP %s，非图片响应（%s）" % (status, (ct or "无类型").split(";")[0])
                continue
            good = (v, data, url, kind)
            break
        tag = "aid=%s" % c["aid"] if c.get("aid") else c.get("name", "")
        if good is None:
            stats["invalid"] += 1
            log("  舍弃[无效]  %s  %s  %s" % (c["source"], tag, last_err))
            continue
        v, data, url, kind = good
        if not v["ok"]:
            stats["filtered_small"] += 1
            log("  过滤[小图]  %s  %s  %sx%s %sKB" % (c["source"], tag, v["w"], v["h"], v["kb"]))
            continue
        h = store.sha256(data)
        if store.is_dup(h):
            stats["duplicates"] += 1
            log("  跳过[重复]  %s  %s  %sx%s" % (c["source"], tag, v["w"], v["h"]))
            continue
        base = c["name"] or (("aid%s" % c["aid"]) if c.get("aid") else ("img%02d" % idx))
        stem = os.path.splitext(base)[0] or base
        dest = store.save(folder, "%02d_%s" % (idx, stem), v["ext"], data, h)
        stats["saved"] += 1
        stats["bytes"] += len(data)
        saved_items.append({"aid": c.get("aid"), "source": c["source"], "url": url,
                            "via": kind, "file": dest, "w": v["w"], "h": v["h"], "kb": v["kb"]})
        log("  保存  [%s]  %s  -> %s  (%sx%s, %sKB)" % (c["source"], tag,
                                                  os.path.basename(dest), v["w"], v["h"], v["kb"]))
        time.sleep(0.12)
    return saved_items


def _run_thread(sess, store, tid, title_hint, opts, stats, log, cancel, report):
    page_spec = opts["pages"]
    url1 = site.thread_url(tid, 1)
    meta, atts = collect_thread_page(sess, url1)
    title = meta["title"] or title_hint or ("帖子%s" % tid)
    page_max = meta["page_max"]
    if (page_spec or "").strip().lower() in ("all", "全部", "*"):
        pages = list(range(1, page_max + 1))
    else:
        pages = site.parse_page_spec(page_spec, page_max)
        pages = [p for p in pages if p <= page_max] or [1]

    records = list(atts)
    for pg in pages:
        if pg == 1:
            continue
        _, more = collect_thread_page(sess, site.thread_url(tid, pg))
        records.extend(more)

    n_img = len({r["aid"] for r in records if r["kind"] == "image"})
    n_file = len({r["aid"] for r in records if r["kind"] != "image"})
    log("帖子《%s》 tid=%s：共 %s 页，读取第 %s 页；页面附件：贴图 %d 张，其它附件 %d 个"
        % (title[:40], tid, page_max, pages, n_img, n_file))

    cands = builder.build_from_attachments(records, opts["expand_before"], opts["expand_after"])
    by_src = {}
    for c in cands:
        by_src[c["source"]] = by_src.get(c["source"], 0) + 1
    stats["threads"] += 1
    stats["candidates"] += len(cands)
    log("  构造候选链接 %d 条：%s" % (len(cands), "，".join("%s %d" % kv for kv in by_src.items()) or "无"))

    folder = store.folder_for_thread(tid, title)
    before = dict(stats)
    items = _process(sess, store, folder, cands, opts, stats, log, cancel)
    report.append({
        "tid": tid, "title": title, "url": url1, "pages": pages,
        "page_max": page_max, "attachments": atts,
        "candidates": len(cands), "by_source": by_src,
        "saved": stats["saved"] - before["saved"],
        "duplicates": stats["duplicates"] - before["duplicates"],
        "filtered_small": stats["filtered_small"] - before["filtered_small"],
        "invalid": stats["invalid"] - before["invalid"],
        "folder": folder, "files": items,
    })
    log("  —— 帖子汇总：新增 %d，去重 %d，小图过滤 %d，无效舍弃 %d"
        % (stats["saved"] - before["saved"], stats["duplicates"] - before["duplicates"],
           stats["filtered_small"] - before["filtered_small"], stats["invalid"] - before["invalid"]))


def run_job(params, log=print, cancel=None):
    """执行一次下载任务。params 见 server.py 的 /api/start。"""
    url = (params.get("url") or "").strip()
    out = (params.get("out") or "").strip() or DEFAULT_OUT
    opts = {
        "pages": str(params.get("pages") or "").strip(),
        "expand_before": max(0, int(params.get("expand_before") or 0)),
        "expand_after": max(0, int(params.get("expand_after") or 0)),
        "min_side": max(1, int(params.get("min_side") or 400)),
        "min_kb": max(1, int(params.get("min_kb") or 30)),
        "prefer_original": bool(params.get("prefer_original", True)),
        "dedup": bool(params.get("dedup", True)),
    }
    target = site.parse_target(url)
    stats = _new_stats()
    report = []
    store = Store(out, dedup=opts["dedup"])
    log("链接类型：%s   保存目录：%s   去重：%s" % (target["kind"], out, "开" if opts["dedup"] else "关"))
    log("规则：最小短边 %dpx、最小 %dKB；%s" % (opts["min_side"], opts["min_kb"],
                                             "优先原图（附件下载接口）" if opts["prefer_original"] else "使用页面显示图"))

    with Session() as sess:
        kind = target["kind"]
        if kind == "image":
            cands = builder.build_from_image_url(target["url"])
            stats["candidates"] += len(cands)
            items = _process(sess, store, store.folder_for_single(), cands, opts, stats, log, cancel)
            report.append({"url": target["url"], "candidates": len(cands), "files": items})
        elif kind == "thread":
            _run_thread(sess, store, target["key"], "", opts, stats, log, cancel, report)
        elif kind == "forum":
            fid = target["key"]
            html = sess.open(site.forum_url(fid, 1))
            total = site.parse_page_count(html)
            pages = site.parse_page_spec(opts["pages"], total)
            log("版块 fid=%s：共 %s 页，读取第 %s 页" % (fid, total, pages))
            for pg in pages:
                entries = collect_forum_page(sess, site.forum_url(fid, pg))
                log("第 %s 页：%s 个主题" % (pg, len(entries)))
                for e in entries:
                    if cancel and cancel():
                        break
                    try:
                        _run_thread(sess, store, e["tid"], e["title"], opts, stats, log, cancel, report)
                    except Exception as ex:
                        stats["failed"] += 1
                        log("  帖子 %s 处理失败：%s" % (e["tid"], ex))

    store.flush()
    res = {k: stats[k] for k in ("threads", "candidates", "saved", "duplicates",
                                 "filtered_small", "invalid", "failed")}
    res["bytes"] = stats["bytes"]
    write_report(out, {"source": url, "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                       "options": opts, "result": res, "threads": report})
    log("全部完成：新增大图 %d 张（%.1f MB），去重跳过 %d，小图过滤 %d，无效舍弃 %d，失败 %d"
        % (stats["saved"], stats["bytes"] / 1048576.0, stats["duplicates"],
           stats["filtered_small"], stats["invalid"], stats["failed"]))
    return res