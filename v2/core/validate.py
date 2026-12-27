# -*- coding: utf-8 -*-
"""校验层：判定“链接是否有效”与“是不是大图贴图”。

判定顺序：
  1. 能不能按图片解码（看文件头魔数 + 解析宽高）——失败 = 无效链接（提示页/错误页），舍弃；
  2. 短边 >= min_side、文件 >= min_kb —— 失败 = 小图/图标/logo，过滤；
  3. 通过 = 大图，可以保存。
"""
import struct


def sniff_ext(data):
    """按文件头识别图片格式，返回扩展名或 None。"""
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


def _jpeg_size(d):
    i, n = 2, len(d)
    while i + 9 < n:
        if d[i] != 0xFF:
            i += 1
            continue
        m = d[i + 1]
        if m == 0xFF:
            i += 1
            continue
        if m in (0xD8, 0x01) or 0xD0 <= m <= 0xD7:
            i += 2
            continue
        if m == 0xD9:
            break
        seg = int.from_bytes(d[i + 2:i + 4], "big")
        if seg < 2:
            break
        if 0xC0 <= m <= 0xCF and m not in (0xC4, 0xC8, 0xCC):
            h = int.from_bytes(d[i + 5:i + 7], "big")
            w = int.from_bytes(d[i + 7:i + 9], "big")
            return w, h
        i += 2 + seg
    return None


def dimensions(data):
    """不依赖第三方库解析图片宽高，返回 (w, h) 或 None。"""
    ext = sniff_ext(data)
    try:
        if ext == "jpeg" or ext == "jpg":
            return _jpeg_size(data)
        if ext == "png":
            return struct.unpack(">II", data[16:24])
        if ext == "gif":
            return struct.unpack("<HH", data[6:10])
        if ext == "bmp":
            w, h = struct.unpack("<ii", data[18:26])
            return abs(w), abs(h)
        if ext == "webp":
            chunk = data[12:16]
            if chunk == b"VP8 ":
                w = int.from_bytes(data[26:28], "little") & 0x3FFF
                h = int.from_bytes(data[28:30], "little") & 0x3FFF
                return w, h
            if chunk == b"VP8L":
                bits = int.from_bytes(data[21:25], "little")
                return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
            if chunk == b"VP8X":
                w = 1 + int.from_bytes(data[24:27], "little")
                h = 1 + int.from_bytes(data[27:30], "little")
                return w, h
    except Exception:
        return None
    return None


def judge(data, min_side=400, min_kb=30):
    """对一份响应体做判定。返回 dict(ok, reason, ext, w, h, kb)。

    reason: ok / invalid（不是图片，链接无效） / small（小图，过滤）
    """
    kb = round(len(data) / 1024, 1) if data else 0
    ext = sniff_ext(data)
    if not ext:
        return {"ok": False, "reason": "invalid", "ext": None, "w": 0, "h": 0, "kb": kb}
    dim = dimensions(data)
    if not dim or dim[0] <= 0 or dim[1] <= 0:
        return {"ok": False, "reason": "invalid", "ext": ext, "w": 0, "h": 0, "kb": kb}
    w, h = dim
    if min(w, h) < int(min_side) or len(data) < int(min_kb) * 1024:
        return {"ok": False, "reason": "small", "ext": ext, "w": w, "h": h, "kb": kb}
    return {"ok": True, "reason": "ok", "ext": ext, "w": w, "h": h, "kb": kb}