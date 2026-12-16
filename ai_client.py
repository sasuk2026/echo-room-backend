# -*- coding: utf-8 -*-
"""AI 客户端：调用 OpenAI 兼容的 AI 接口，每次调用自动写入记忆库。

支持两个提供方：
  - freeai (免费聚合网关，文字)
  - apihub (agnes 多模态，文字 + 识图 + 视频)
并支持网页抓取与联网搜索。
"""
import json
import re
import urllib.request
import urllib.error
import urllib.parse

import config
from memory_store import MemoryStore

memory = MemoryStore()


def _chat(url, key, body, timeout):
    """通用 OpenAI 兼容 chat 请求，返回 (ok, text/error, raw)。"""
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            result = json.loads(resp.read().decode("utf-8"))
        return True, result["choices"][0]["message"]["content"], result
    except urllib.error.HTTPError as e:
        return False, "HTTP %s: %s" % (e.code, e.read().decode("utf-8", "ignore")[:300]), None
    except Exception as e:
        return False, "%s: %s" % (type(e).__name__, e), None


def call(messages, model=None, extra_memory=True, temperature=None, max_tokens=None, timeout=None):
    """调用 AI 并返回文本。

    extra_memory=True 时：把历史记忆上下文拼到请求前面，调用成功后把本轮问答写回记忆。
    """
    model = model or config.AI_MODEL
    timeout = timeout or config.AI_TIMEOUT
    full_messages = []
    if extra_memory:
        hist = memory.recent(config.MEMORY_MAX_CONTEXT)
        if hist:
            full_messages.append({
                "role": "system",
                "content": "以下是之前的对话记忆，供参考：\n" + "\n".join(
                    "- %s: %s" % (m.get("role"), str(m.get("content", ""))[:300]) for m in hist),
            })
    full_messages.extend(messages)

    body = {"model": model, "messages": full_messages}
    if temperature is not None:
        body["temperature"] = temperature
    if max_tokens is not None:
        body["max_tokens"] = max_tokens

    url = config.AI_BASE_URL.rstrip("/") + "/chat/completions"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            result = json.loads(resp.read().decode("utf-8"))
        text = result["choices"][0]["message"]["content"]
        # 写记忆：用户最后一条 + 助手回复
        if extra_memory:
            user_msgs = [m["content"] for m in messages if m.get("role") == "user"]
            memory.add("user", user_msgs[-1] if user_msgs else "")
            memory.add("assistant", text)
        return {"success": True, "text": text, "model": model, "raw": result}
    except urllib.error.HTTPError as e:
        err = e.read().decode("utf-8", "ignore")[:500]
        return {"success": False, "error": "HTTP %s: %s" % (e.code, err)}
    except Exception as e:
        return {"success": False, "error": "%s: %s" % (type(e).__name__, e)}


def ask(prompt, model=None, extra_memory=True):
    """便捷方法：单轮提问。"""
    return call([{"role": "user", "content": prompt}], model=model, extra_memory=extra_memory)


# ============ APIHub 多模态 ===========
def apihub_chat(messages, model=None, max_tokens=512, timeout=None):
    """调用 apihub（agnes），支持文字与识图（image_url）。每次调用自动写记忆。"""
    model = model or config.APIHUB_DEFAULT_MODEL
    timeout = timeout or config.AI_TIMEOUT
    url = config.APIHUB_BASE.rstrip("/") + "/chat/completions"
    ok, text, raw = _chat(url, config.APIHUB_KEY,
                          {"model": model, "messages": messages, "max_tokens": max_tokens}, timeout)
    if ok:
        user_txt = ""
        for m in messages:
            c = m.get("content")
            if isinstance(c, str):
                user_txt = c
            elif isinstance(c, list):
                for part in c:
                    if part.get("type") == "text":
                        user_txt = part.get("text", "")
        memory.add("user", user_txt, {"provider": "apihub", "model": model, "vision": True})
        memory.add("assistant", text, {"provider": "apihub", "model": model})
        return {"success": True, "text": text, "model": model, "provider": "apihub", "raw": raw}
    return {"success": False, "error": text, "provider": "apihub"}


def see_image(image_url, question="描述这张图片", model=None):
    """识图：把图片 URL 发给 AI 看。"""
    messages = [{"role": "user", "content": [
        {"type": "text", "text": question},
        {"type": "image_url", "image_url": {"url": image_url}},
    ]}]
    return apihub_chat(messages, model=model or config.APIHUB_DEFAULT_MODEL)


def see_local_image(path, question="描述这张图片", model=None):
    """识图：本地图片先转 data URL 再发给 AI。"""
    import base64
    with open(path, "rb") as f:
        b64 = base64.b64encode(f.read()).decode()
    ext = path.lower().rsplit(".", 1)[-1]
    mime = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
            "gif": "image/gif", "webp": "image/webp"}.get(ext, "image/jpeg")
    return see_image("data:%s;base64,%s" % (mime, b64), question, model)


# ============ 网页访问与查资料 ===========
def fetch_url(url, max_chars=8000):
    """抓取网页正文（纯文本），用于查资料。"""
    if not re.match(r"^https?://", url):
        return {"success": False, "error": "仅支持 http(s) 网址"}
    req = urllib.request.Request(url, headers={"User-Agent": config.USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=config.WEB_FETCH_TIMEOUT) as resp:
            html = resp.read(2_000_000).decode("utf-8", "ignore")
            final_url = resp.geturl()
    except Exception as e:
        return {"success": False, "error": "%s: %s" % (type(e).__name__, e)}
    # 粗暴去标签
    text = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", "", html, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"&nbsp;|&#160;", " ", text)
    text = re.sub(r"&amp;", "&", text)
    text = re.sub(r"\s+", " ", text).strip()
    return {"success": True, "url": final_url, "length": len(text),
            "text": text[:max_chars]}


def _decode_bing_url(url):
    """把 Bing 的 /ck/a 跳转链接解码成真实目标 URL。"""
    if not url:
        return url
    import html as _html
    url = _html.unescape(url)  # 先反转义 &amp; 等 HTML 实体
    if "bing.com/ck/a" not in url:
        return url
    try:
        import base64
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        raw = qs.get("u", [""])[0]
        if raw.startswith("a1"):
            s = raw[2:].replace("-", "+").replace("_", "/")
            s += "=" * (-len(s) % 4)
            return base64.b64decode(s).decode("utf-8", "ignore")
    except Exception:
        pass
    return url


def web_search(query, max_results=5):
    """联网搜索（Bing HTML 结果页），返回标题/链接/摘要（真实 URL）。"""
    url = "https://www.bing.com/search?q=" + urllib.parse.quote(query)
    req = urllib.request.Request(url, headers={"User-Agent": config.USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=config.WEB_FETCH_TIMEOUT) as resp:
            html = resp.read(2_000_000).decode("utf-8", "ignore")
    except Exception as e:
        return {"success": False, "error": "%s: %s" % (type(e).__name__, e)}
    results = []
    # Bing 结果块：<li class="b_algo" ...>，className 可能带额外属性
    blocks = re.findall(r'<li[^>]*class="[^"]*b_algo[^"]*"[\s\S]*?</li>', html)
    for block in blocks:
        m = re.search(r'<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>([\s\S]*?)</a>', block)
        if not m:
            continue
        link = _decode_bing_url(m.group(1))
        title = re.sub(r"<[^>]+>", "", m.group(2)).strip()
        p = re.search(r'<p[^>]*>([\s\S]*?)</p>', block)
        snippet = re.sub(r"<[^>]+>", "", p.group(1)).strip() if p else ""
        results.append({"title": title, "url": link, "snippet": snippet[:300]})
        if len(results) >= max_results:
            break
    return {"success": True, "query": query, "count": len(results), "results": results}


def web_answer(question, max_results=5):
    """联网查资料并让 AI 基于搜索结果作答（带记忆）。"""
    s = web_search(question, max_results=max_results)
    if not s.get("success"):
        return s
    refs = "\n\n".join("[%d] %s\n%s" % (i + 1, r["title"], r["snippet"])
                        for i, r in enumerate(s["results"]))
    messages = [{"role": "user", "content":
                 "以下是联网搜索结果：\n%s\n\n问题：%s\n请基于以上资料回答，并标注引用编号。" % (refs, question)}]
    res = apihub_chat(messages)
    res["sources"] = s["results"]
    return res
