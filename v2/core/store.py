# -*- coding: utf-8 -*-
"""存储层：目录/文件命名、SHA256 内容去重索引、报告落盘。"""
import os
import re
import json
import time
import hashlib

_ILLEGAL = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def safe_name(s, limit=90):
    s = _ILLEGAL.sub("_", str(s or "")).strip(" ._")
    return s[:limit] or "untitled"


class Store:
    def __init__(self, out_root, dedup=True):
        self.out_root = out_root
        self.dedup = dedup
        self.index_path = os.path.join(out_root, ".v2_dedup_index.json")
        self.index = {}  # sha256 -> 相对路径
        os.makedirs(out_root, exist_ok=True)
        self._load()

    def _load(self):
        if os.path.exists(self.index_path):
            try:
                with open(self.index_path, "r", encoding="utf-8") as f:
                    self.index = json.load(f)
            except Exception:
                self.index = {}
        known = set(self.index.values())
        for root, _, files in os.walk(self.out_root):
            for fn in files:
                if fn.startswith(".") or not re.search(r"\.(jpe?g|png|gif|webp|bmp)$", fn, re.I):
                    continue
                p = os.path.join(root, fn)
                rel = os.path.relpath(p, self.out_root).replace("\\", "/")
                if rel in known:
                    continue
                try:
                    with open(p, "rb") as f:
                        h = hashlib.sha256(f.read()).hexdigest()
                    self.index[h] = rel
                    known.add(rel)
                except Exception:
                    pass

    def folder_for_thread(self, tid, title):
        d = os.path.join(self.out_root, f"{tid}_{safe_name(title, 60)}")
        os.makedirs(d, exist_ok=True)
        return d

    def folder_for_single(self):
        d = os.path.join(self.out_root, "单图")
        os.makedirs(d, exist_ok=True)
        return d

    @staticmethod
    def sha256(data):
        return hashlib.sha256(data).hexdigest()

    def is_dup(self, h):
        return self.dedup and h in self.index

    def save(self, folder, base_name, ext, data, h):
        """把图片写入文件夹，返回保存路径。base_name 不含扩展名。"""
        name = safe_name(base_name)
        if not name.lower().endswith("." + ext.lower()):
            name = f"{name}.{ext}"
        dest = os.path.join(folder, name)
        k = 2
        while os.path.exists(dest):
            stem = name[: -(len(ext) + 1)]
            dest = os.path.join(folder, f"{stem}_{k}.{ext}")
            k += 1
        with open(dest, "wb") as f:
            f.write(data)
        if self.dedup:
            self.index[h] = os.path.relpath(dest, self.out_root).replace("\\", "/")
        return dest

    def flush(self):
        with open(self.index_path, "w", encoding="utf-8") as f:
            json.dump(self.index, f, ensure_ascii=False)


def write_report(out_root, report):
    path = os.path.join(out_root, "v2_download_report.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    return path