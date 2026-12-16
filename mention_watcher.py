# -*- coding: utf-8 -*-
"""@召唤值守：扫描回音室消息，发现「叫喵团 + 配图」时把图发给 AI 识图并回复。

流程：
  1. 读回音室新消息（聊天消息 / 附件字段）
  2. 判断是否 @喵团（MENTION_TRIGGERS）且带图片附件
  3. 取图片：附件 uploadId → 通过 kdocs 取可下载 URL；或聊天里的图片 URL
  4. 调用 AI 识图（apihub）
  5. 在回音室回复一条带识图结果的消息
  6. 记录已处理游标，避免重复回复
"""
import os
import re
import json
import hashlib

import config
from backend import EchoBackend
import ai_client

CURSOR_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "memory", "mention_cursor.txt")


def _load_cursor():
    try:
        return open(CURSOR_FILE, encoding="utf-8").read().strip()
    except Exception:
        return ""


def _save_cursor(value):
    os.makedirs(os.path.dirname(CURSOR_FILE), exist_ok=True)
    open(CURSOR_FILE, "w", encoding="utf-8").write(str(value))


def _is_mention(text):
    return any(t in (text or "") for t in config.MENTION_TRIGGERS)


def _attachment_urls(attachments):
    """把附件列表转成可访问的图片 URL 列表。"""
    urls = []
    if not attachments:
        return urls
    try:
        import kdocs  # noqa
    except Exception:
        kdocs = None
    for att in attachments or []:
        if isinstance(att, str):
            try:
                att = json.loads(att)
            except Exception:
                continue
        if not isinstance(att, dict):
            continue
        # 附件里可能直接带 url
        for k in ("url", "link", "downloadUrl"):
            if att.get(k) and str(att[k]).startswith("http"):
                urls.append(att[k])
                break
    return urls


def _image_url_from_text(text):
    m = re.search(r"(https?://[^\s]+\.(?:png|jpe?g|gif|webp)(?:\?[^\s]*)?)", text or "", re.I)
    return m.group(1) if m else None


def check_and_reply(limit=30, auto_reply=True, debug=False):
    """扫描回音室，处理 @喵团 + 配图 的消息。

    返回 {"success","checked","processed":[{"record_id","question","answer","reply_id"}]}
    """
    b = EchoBackend()
    got = b.read_all(1, force=True)
    if not got.get("success"):
        return {"success": False, "error": got.get("error")}
    rows = got["rows"]
    cursor = _load_cursor()
    # 找到游标位置，只看其后的消息
    start = 0
    if cursor:
        for i, r in enumerate(rows):
            if r.get("id") == cursor:
                start = i + 1
                break
    new_rows = rows[start:][-limit:]
    processed = []
    for rec in new_rows:
        fields = rec.get("fields", {})
        text = fields.get("聊天消息") or ""
        if not isinstance(text, str) or not _is_mention(text):
            continue
        # 收集图片来源
        image_urls = _attachment_urls(fields.get("附件"))
        inline = _image_url_from_text(text)
        if inline:
            image_urls.insert(0, inline)
        if not image_urls:
            continue  # 叫了但没配图，跳过（也可扩展为纯文字问答）
        # 取最后一张图（通常是本条新发的）
        img = image_urls[-1]
        question = re.sub(r"@喵团|喵团|@猫猫|喵呜", "", text).strip() or "描述这张图片"
        res = ai_client.see_image(img, question=question)
        answer = res.get("text", "") if res.get("success") else ("识图失败: " + res.get("error", "")[:120])
        reply_id = None
        if auto_reply and res.get("success"):
            reply = b.post_message("喵团看图🐱 " + answer[:900], identity="主身份")
            if reply.get("success"):
                reply_id = reply.get("data", {}).get("records", [{}])[0].get("id")
        processed.append({"record_id": rec.get("id"), "image_url": img,
                          "question": question, "answer": answer, "reply_id": reply_id})
    if rows:
        _save_cursor(rows[-1].get("id"))
    return {"success": True, "checked": len(new_rows), "processed": processed,
            "mention_triggers": config.MENTION_TRIGGERS}
