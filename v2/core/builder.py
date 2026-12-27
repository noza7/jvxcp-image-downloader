# -*- coding: utf-8 -*-
"""候选构造层：把页面上能看到的附件，扩展成“可尝试的链接清单”。

构造规则（全部来自页面/网络上的真实信息，不猜随机文件名）：
  R1 页面附件：每个图片附件 -> 原图链接 job.php?action=download&aid=<aid>（首选）
                               -> 显示图链接 pic.wdsz.my/...（兜底）
  R2 区间补洞：同一帖子的附件 aid 是连续整数，[最小aid, 最大aid] 内页面没列出的 aid
               -> 构造原图链接（可能是被隐藏/折叠/未展示的附件）
  R3 邻接试探：在帖子 aid 区间前后各扩 N 个 aid -> 构造原图链接
               （属于别的帖子，有效则收录，无效则舍弃）
  R4 直链输入：单个图片直链原样作为候选
所有构造出的链接都要经过校验层：是图片且是大图才保存，其它一律舍弃。
"""
from . import site


def build_from_attachments(records, expand_before=0, expand_after=0):
    """records: 按页面出现顺序排列的附件列表 [{aid, kind, name, display_url}]。

    返回 candidates: [{aid, name, source, attempts:[(kind, url)]}]
    """
    seen = {}
    ordered = []
    for r in records:
        aid = int(r["aid"])
        if aid in seen:
            continue
        seen[aid] = r
        ordered.append(r)
    if not ordered:
        return []

    cands = []
    for r in ordered:
        if r["kind"] != "image":
            continue  # zip/rar 等非图片附件不下载
        cands.append({
            "aid": int(r["aid"]),
            "name": r.get("name") or "",
            "source": "页面附件",
            "attempts": [("original", site.attachment_download_url(r["aid"])),
                         ("display", r["display_url"])] if r.get("display_url")
                        else [("original", site.attachment_download_url(r["aid"]))],
        })

    lo = min(seen)
    hi = max(seen)
    for aid in range(lo, hi + 1):
        if aid not in seen:
            cands.append({
                "aid": aid, "name": "", "source": "区间补洞",
                "attempts": [("original", site.attachment_download_url(aid))],
            })

    n_before = max(0, int(expand_before or 0))
    n_after = max(0, int(expand_after or 0))
    for aid in range(max(1, lo - n_before), lo):
        cands.append({
            "aid": aid, "name": "", "source": "前向试探",
            "attempts": [("original", site.attachment_download_url(aid))],
        })
    for aid in range(hi + 1, hi + 1 + n_after):
        cands.append({
            "aid": aid, "name": "", "source": "后向试探",
            "attempts": [("original", site.attachment_download_url(aid))],
        })
    return cands


def build_from_image_url(url):
    name = url.split("?")[0].rstrip("/").rsplit("/", 1)[-1]
    return [{"aid": None, "name": name, "source": "图片直链", "attempts": [("direct", url)]}]