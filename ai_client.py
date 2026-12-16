# -*- coding: utf-8 -*-
"""AI 客户端：调用 OpenAI 兼容的 AI 接口，每次调用自动写入记忆库。"""
import json
import urllib.request
import urllib.error

import config
from memory_store import MemoryStore

memory = MemoryStore()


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
