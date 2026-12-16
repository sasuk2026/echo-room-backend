# -*- coding: utf-8 -*-
"""Agentic 读取：默认给 AI 50 条记录；AI 可自主调用工具读取更多。

工具 read_more_records：让 AI 指定 limit/offset/sheet_id 读取任意记录。
循环：AI → 工具调用 → 把结果喂回 AI → 直到 AI 给出最终答案或达上限。
"""
import json
import urllib.request
import urllib.error

import config
import ai_client
from backend import EchoBackend

backend = EchoBackend()

DEFAULT_LIMIT = 50        # 默认给 AI 的记录数
MAX_ROUNDS = 6            # 最多工具调用轮数，防止死循环
MAX_TOTAL_RECORDS = 3000  # 单次任务最多读取的记录数上限

# 工具定义（OpenAI function calling 格式）
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "read_more_records",
            "description": (
                "读取多维表记录。当已有信息不足以回答问题时调用，可指定读取条数和起始位置，"
                "支持任意数据表。返回记录的所有字段（账号、昵称、话题、消息、身份、附件、链接、时间等）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "本次读取的记录条数，1-1000"},
                    "offset": {"type": "integer", "description": "从第几条开始读（0 表示第一条）"},
                    "sheet_id": {"type": "integer", "description": "数据表ID，1=回声室；不填默认1"},
                },
                "required": ["limit"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_records",
            "description": "按关键词全文搜索记录。当你想找特定内容（某人的消息、某个词）时调用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索关键词"},
                    "sheet_id": {"type": "integer", "description": "数据表ID，不填则搜默认表"},
                    "limit": {"type": "integer", "description": "返回条数"},
                },
                "required": ["query"],
            },
        },
    },
]


def _fmt_value(v):
    if v is None or v == "":
        return ""
    if isinstance(v, dict):
        for k in ("nickName", "name", "value", "address", "text", "content"):
            if k in v:
                return str(v[k])
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, list):
        return "、".join(_fmt_value(x) for x in v)
    return str(v)


def _render_rows(sheet_id, rows):
    lines = []
    for i, rec in enumerate(rows):
        f = rec.get("fields", {})
        parts = ["%s=%s" % (k, _fmt_value(v)) for k, v in f.items() if _fmt_value(v)]
        lines.append("[%d] %s" % (i, " | ".join(parts)))
    return "\n".join(lines)


def _execute_tool(name, args, state):
    """执行工具，返回文本结果。"""
    args = args or {}
    if name == "read_more_records":
        sid = int(args.get("sheet_id") or 1)
        limit = max(1, min(1000, int(args.get("limit") or 50)))
        offset = max(0, int(args.get("offset") or 0))
        if state["total_read"] + limit > MAX_TOTAL_RECORDS:
            limit = max(1, MAX_TOTAL_RECORDS - state["total_read"])
        got = backend.list_rows(sid, limit=limit, offset=offset, force=False)
        if not got.get("success"):
            return "读取失败: " + str(got.get("error", ""))
        rows = got.get("rows", [])
        state["total_read"] += len(rows)
        state["calls"].append({"tool": name, "sheet_id": sid, "limit": limit,
                               "offset": offset, "got": len(rows)})
        return "【表%d 第%d-%d条，共%d条记录】\n%s" % (
            sid, offset, offset + len(rows), got.get("total", 0), _render_rows(sid, rows))
    if name == "search_records":
        q = str(args.get("query") or "")
        sid = args.get("sheet_id")
        sids = [int(sid)] if sid else None
        limit = max(1, min(100, int(args.get("limit") or 20)))
        res = backend.search(q, sheet_ids=sids, limit=limit)
        hits = res.get("results", [])
        state["calls"].append({"tool": name, "query": q, "got": len(hits)})
        lines = ["[命中%d] %s" % (h["score"], _fmt_value(h["fields"])) for h in hits]
        return "【搜索「%s」命中%d条】\n%s" % (q, len(hits), "\n".join(lines))
    return "未知工具: " + name


def _chat_with_tools(messages, max_tokens=1500):
    """发起带工具的 chat 请求，返回完整 message（可能含 tool_calls）。"""
    url = config.APIHUB_BASE.rstrip("/") + "/chat/completions"
    body = {
        "model": config.APIHUB_DEFAULT_MODEL,
        "messages": messages,
        "tools": TOOLS,
        "tool_choice": "auto",
        "max_tokens": max_tokens,
    }
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={
        "Content-Type": "application/json",
        "Authorization": "Bearer " + config.APIHUB_KEY,
    })
    with urllib.request.urlopen(req, timeout=config.AI_TIMEOUT) as r:
        result = json.loads(r.read().decode("utf-8"))
    return result["choices"][0]["message"]


def distill_to_memory(context_text, question, final_answer, sheet_id=1, total=0):
    """让 AI 从读取到的信息中自己提炼要点，写入后端记忆库（云端持久）。

    提炼内容：活跃用户、话题分布、关键事件、值得记住的事实等。
    """
    prompt = (
        "你刚才阅读了一张数据表（共%d条记录，本次读取了部分），以下是你看到的记录：\n"
        "%s\n\n用户的问题是：%s\n你的回答是：%s\n\n"
        "请从这些信息里提炼出值得长期记住的关键事实，用简洁的条目列出，"
        "例如：活跃用户是谁、常见话题、重要事件、特殊账号、群内规则等。"
        "只输出提炼出的要点，不要复述原始记录。"
    ) % (total, context_text[:15000], question, final_answer[:1500])
    res = ai_client.apihub_chat(
        [{"role": "user", "content": prompt}], max_tokens=800)
    if res.get("success"):
        distilled = res.get("text", "")[:2000]
        # 写入记忆库（memory_store 会自动同步到云端多维表 sheet 19）
        import ai_client as _ac
        _ac.memory.write("assistant", "【AI自动提炼·表%d】\n%s" % (sheet_id, distilled),
                         {"provider": "agentic-distill", "sheet_id": sheet_id,
                          "question": question[:200]})
        return {"success": True, "distilled": distilled}
    return {"success": False, "error": res.get("error", "")}


def run(question, sheet_id=1, initial_limit=None, nickname="", account="", image_url=None,
        distill=True):
    """主入口：默认读 50 条给 AI，AI 自主决定读更多。

    返回 {success, answer, rounds, tool_calls, records_loaded}
    """
    initial_limit = initial_limit or DEFAULT_LIMIT
    state = {"total_read": 0, "calls": []}

    # 1) 先读默认 50 条
    got = backend.list_rows(sheet_id, limit=initial_limit, offset=0, force=True)
    if not got.get("success"):
        return {"success": False, "error": got.get("error")}
    rows = got.get("rows", [])
    state["total_read"] += len(rows)
    context_text = _render_rows(sheet_id, rows)
    total_in_sheet = got.get("total", 0)

    # 2) 组装初始消息
    user_text = (
        "你有工具 read_more_records（读更多记录）和 search_records（搜索）。\n"
        "当前数据表共有 %d 条记录，先提供给你前 %d 条（含账号、昵称、话题、聊天消息、身份、附件、超链接、时间等所有字段）：\n"
        "%s\n\n"
    ) % (total_in_sheet, len(rows), context_text)
    if nickname or account:
        user_text += "触发者：昵称=%s，账号=%s\n" % (nickname, account)
    user_text += "请回答：%s" % question

    messages = [{"role": "user", "content": user_text}]
    # 配图则额外走识图（作为附加上下文文本）
    if image_url and str(image_url).startswith(("http", "data:")):
        vis = ai_client.see_image(str(image_url), question="描述这张图片内容")
        if vis.get("success"):
            messages.insert(0, {"role": "system", "content": "附图描述：" + vis.get("text", "")[:1000]})

    # 3) Agentic 循环
    final_answer = ""
    for round_i in range(MAX_ROUNDS):
        msg = _chat_with_tools(messages, max_tokens=2000)
        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            final_answer = msg.get("content") or ""
            break
        # AI 决定调用工具：把 assistant 的 tool_calls 原样加入历史
        messages.append(msg)
        for tc in tool_calls:
            fn = tc.get("function", {})
            name = fn.get("name", "")
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except Exception:
                args = {}
            result_text = _execute_tool(name, args, state)
            messages.append({
                "role": "tool",
                "tool_call_id": tc.get("id"),
                "content": result_text[:20000],
            })
    else:
        # 达到轮数上限，强制要一个总结
        try:
            messages.append({"role": "user", "content": "工具调用次数已达上限，请直接基于已有信息给出最终答案。"})
            msg = _chat_with_tools(messages, max_tokens=2000)
            final_answer = msg.get("content") or ""
        except Exception as e:
            final_answer = "（达到工具调用上限）" + str(e)[:100]

    # 4) 写记忆（问答本身）
    ai_client.memory.add("user", question, {"provider": "agentic", "sheet_id": sheet_id})
    ai_client.memory.add("assistant", final_answer[:2000], {"provider": "agentic"})

    # 5) AI 自己提炼信息 → 写入记忆库（云端持久）
    distill_info = {"success": False, "skipped": True}
    if distill:
        # 汇总所有读取到的记录文本（初始 + 工具调用读到的）
        all_context = context_text + "\n" + "\n".join(
            m.get("content", "")[:3000] for m in messages if m.get("role") == "tool")
        distill_info = distill_to_memory(
            all_context, question, final_answer, sheet_id=sheet_id, total=total_in_sheet)

    return {
        "success": True,
        "answer": final_answer,
        "rounds": round_i + 1,
        "tool_calls": state["calls"],
        "records_loaded": state["total_read"],
        "records_in_sheet": total_in_sheet,
        "initial_limit": initial_limit,
        "distill": distill_info,
    }
