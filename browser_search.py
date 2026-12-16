# -*- coding: utf-8 -*-
"""离线浏览器搜图模块：Playwright 驱动本地 Chromium 搜图，图片下载到本地离线目录。

"离线"含义：图片素材下载到本地后，后续上传/使用不依赖浏览器在线；
浏览器仅用于抓取搜索结果页的图片地址。
"""
import os
import re
import json
import time
import hashlib
import urllib.parse
import urllib.request

import config

os.makedirs(config.MEMORY_DIR, exist_ok=True)
IMAGE_CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "image_cache")
os.makedirs(IMAGE_CACHE_DIR, exist_ok=True)


def _safe_name(url, idx):
    ext = ".jpg"
    m = re.search(r"\.(png|jpe?g|gif|webp)(\?|$)", url, re.I)
    if m:
        ext = "." + m.group(1).lower().replace("jpeg", "jpg")
    h = hashlib.md5(url.encode("utf-8")).hexdigest()[:10]
    return "img_%s_%s%s" % (idx, h, ext)


def download_image(url, dest_path, timeout=20):
    """下载单张图片到本地。返回 (ok, bytes_len, content_type)。"""
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36",
        "Referer": "https://www.bing.com/",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
            ctype = resp.headers.get("Content-Type", "image/jpeg")
        if not data or len(data) < 100:
            return False, 0, ctype
        with open(dest_path, "wb") as f:
            f.write(data)
        return True, len(data), ctype
    except Exception:
        return False, 0, ""


def search_images(query, max_count=9, engine="bing", headless=True, download=True):
    """用本地浏览器搜索图片。

    返回 {"success", "query", "items":[{"url","local_path","size","content_type"}], "count"}
    """
    from playwright.sync_api import sync_playwright

    if engine == "bing":
        search_url = "https://www.bing.com/images/search?q=" + urllib.parse.quote(query)
    elif engine == "baidu":
        search_url = "https://image.baidu.com/search/index?tn=baiduimage&word=" + urllib.parse.quote(query)
    else:
        return {"success": False, "error": "不支持的搜索引擎: %s" % engine}

    urls = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=headless)
            page = browser.new_page()
            try:
                page.set_extra_http_headers({
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"})
            except Exception:
                pass
            page.goto(search_url, timeout=30000, wait_until="domcontentloaded")
            try:
                page.wait_for_selector("a.iusc", timeout=10000)
            except Exception:
                pass
            # Bing: a.iusc 的 m 属性含 JSON，其中有 murl
            if engine == "bing":
                els = page.query_selector_all("a.iusc")
                for el in els[:max_count * 2]:
                    try:
                        m = json.loads(el.get_attribute("m") or "{}")
                        u = m.get("murl") or m.get("turl")
                        if u and u not in urls:
                            urls.append(u)
                    except Exception:
                        continue
            else:
                els = page.query_selector_all(".imgbox img, img[data-src], .main-img img")
                for el in els[:max_count * 2]:
                    u = el.get_attribute("data-src") or el.get_attribute("src")
                    if u and u.startswith("http") and u not in urls:
                        urls.append(u)
            browser.close()
    except Exception as e:
        return {"success": False, "error": "浏览器搜索失败: %s: %s" % (type(e).__name__, e)}

    items = []
    for i, u in enumerate(urls[:max_count]):
        item = {"url": u, "local_path": None, "size": 0, "content_type": ""}
        if download:
            dest = os.path.join(IMAGE_CACHE_DIR, _safe_name(u, i))
            ok, size, ctype = download_image(u, dest)
            if ok:
                item["local_path"] = dest
                item["size"] = size
                item["content_type"] = ctype
        items.append(item)
    return {"success": True, "query": query, "engine": engine,
            "items": items, "count": len(items),
            "downloaded": sum(1 for x in items if x["local_path"])}
