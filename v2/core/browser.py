# -*- coding: utf-8 -*-
"""浏览器会话层：复用本机已登录的 Playwright 配置目录，页面抓取与 HTTP 下载共用同一份 Cookie。"""
from playwright.sync_api import sync_playwright

from . import site


class Session:
    def __init__(self, profile=None, headless=False):
        self.profile = profile or site.PROFILE
        self.headless = headless
        self._pw = None
        self.ctx = None
        self.page = None

    def __enter__(self):
        self._pw = sync_playwright().start()
        self.ctx = self._pw.chromium.launch_persistent_context(self.profile, headless=self.headless)
        self.page = self.ctx.new_page()
        return self

    def __exit__(self, *exc):
        try:
            if self.ctx:
                self.ctx.close()
        finally:
            if self._pw:
                self._pw.stop()

    def open(self, url, wait_ms=700):
        """打开页面并返回 HTML。"""
        self.page.goto(url, wait_until="domcontentloaded", timeout=45000)
        if wait_ms:
            self.page.wait_for_timeout(wait_ms)
        return self.page.content()

    def http_get(self, url, timeout=30000):
        """带登录态 GET 一个资源，返回 (status, content_type, body_bytes, final_url)。"""
        r = self.ctx.request.get(url, headers={"Referer": site.BASE + "/"}, timeout=timeout, max_redirects=5)
        try:
            body = r.body()
        except Exception:
            body = b""
        return r.status, (r.headers.get("content-type") or ""), body, r.url