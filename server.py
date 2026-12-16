# -*- coding: utf-8 -*-
"""回音室后端 HTTP 服务（零第三方依赖，Python 标准库 http.server）。

启动：python3 server.py   然后访问 http://127.0.0.1:8650/
"""
import json
import os
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import config
from backend import EchoBackend
from memory_store import MemoryStore
import ai_client
import mention_watcher

backend = EchoBackend()
memory = ai_client.memory


def _first(d, *keys):
    """从字典里取第一个非空值（兼容多种字段名）。"""
    for k in keys:
        v = d.get(k)
        if v not in (None, "", [], {}):
            return v
    return ""


def _format_value(v):
    """把任意字段值格式化成可读文本。"""
    if v is None or v == "":
        return ""
    if isinstance(v, dict):
        # 账号/Contact 等结构化字段
        for k in ("nickName", "name", "value", "address", "text"):
            if k in v:
                return str(v[k])
        return json.dumps(v, ensure_ascii=False)
    if isinstance(v, list):
        return "、".join(_format_value(x) for x in v)
    return str(v)


def read_sheet_all(sheet_id=1, limit=100):
    """读取指定表的所有记录、所有字段（含账号/昵称/身份/附件/链接/时间等）。

    返回 {"total", "fields", "rows":[{字段:值, ...}], "text":组装好的全文}
    """
    got = backend.list_rows_full(sheet_id, limit=limit, force=True)
    if not got.get("success"):
        return {"success": False, "error": got.get("error")}
    rows = got.get("rows", [])
    meta = config.TABLES.get(sheet_id, {})
    all_fields = got.get("all_fields") or list(meta.get("fields", {}).keys())
    text_rows = []
    for i, r in enumerate(rows):
        f = r.get("fields", {})
        parts = ["%s=%s" % (k, _format_value(v)) for k, v in f.items()
                 if _format_value(v)]
        text_rows.append("[%d] %s" % (i + 1, " | ".join(parts)))
    text = "\n".join(text_rows)
    return {"success": True, "total": got.get("total"), "fields": all_fields,
            "rows": [r.get("fields", {}) for r in rows], "text": text}


def automation_hook(payload):
    """WPS 多维表自动化专用：读取回音室所有字段信息 + 触发字段 → 全部发给 AI。

    行为：
      1. 读取指定表（默认回声室 sheet 1）的全部记录、全部字段
      2. 把整表信息作为上下文，连同触发字段/问题一起发给 AI
      3. 若有配图则同时识图
      4. 返回扁平结构，方便自动化第3步「新增记录」直接引用映射
    """
    received = dict(payload or {})
    sheet_id = to_int(_first(payload, "sheet_id", "表", "sheet"), 1) or 1
    limit = to_int(_first(payload, "limit", "条数"), 50) or 50  # 默认50条
    text = _first(payload, "聊天消息", "消息", "内容", "message", "text", "正文", "问题", "question")
    nickname = _first(payload, "昵称", "nickname", "nickName", "名字")
    account = _first(payload, "账号", "account", "创建人", "用户")
    image_url = _first(payload, "图片", "附件", "image", "image_url", "url")
    mode = str(_first(payload, "mode", "模式") or "summary")

    if isinstance(account, dict):
        account = account.get("nickName") or account.get("name") or str(account)
    if isinstance(nickname, list):
        nickname = nickname[0] if nickname else ""
    if isinstance(text, list):
        text = " ".join(str(x) for x in text)

    # 主动读取整表所有字段信息
    sheet_data = read_sheet_all(sheet_id, limit)
    sheet_text = sheet_data.get("text", "") if sheet_data.get("success") else ("读取失败:" + str(sheet_data.get("error", "")))

    # 组装发给 AI 的完整内容
    question = str(text or "请总结这些信息")
    if mode == "all":
        question = "以下是数据表全部信息（含账号、昵称、话题、消息、身份、附件、链接、时间等所有字段）：\n" + sheet_text + "\n\n请完整阅读并回答：" + question
    else:
        question = "以下是数据表信息（含账号、昵称、话题、消息、身份、附件、链接、时间等所有字段）：\n" + sheet_text[:12000] + "\n\n请回答：" + question

    # 交给 agentic 引擎：默认50条，AI 自主调用工具读更多，并自动提炼信息到记忆库
    import agentic
    original_q = str(text or "请总结这些信息")
    agent = agentic.run(
        original_q, sheet_id=sheet_id,
        initial_limit=limit, nickname=nickname, account=account,
        image_url=image_url)
    reply = agent.get("answer", "") if agent.get("success") else ("AI失败:" + agent.get("error", "")[:100])
    used = "agentic(auto-tools+distill)"

    return {
        "success": True,
        "reply": reply,
        "昵称": nickname,
        "账号": account,
        "消息": text,
        "处理方式": used,
        "读取记录数": sheet_data.get("total", 0),
        "读取字段": sheet_data.get("fields", []),
        "表信息摘要": sheet_text[:2000],
        "工具调用": agent.get("tool_calls", []),
        "实际读取记录数": agent.get("records_loaded", 0),
        "AI轮数": agent.get("rounds", 0),
        "记忆提炼": agent.get("distill", {}),
        "收到字段数": len(received),
        "收到字段": list(received.keys()),
    }


def to_int(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Handler(BaseHTTPRequestHandler):
    server_version = "EchoRoomBackend/1.0"

    # ---------- 响应工具 ----------
    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,PUT,DELETE,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        length = to_int(self.headers.get("Content-Length"), 0) or 0
        if length == 0:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return {}

    def do_OPTIONS(self):
        self._send(200, {"ok": True})

    def log_message(self, fmt, *args):
        print("[HTTP] %s - %s" % (self.address_string(), fmt % args))

    # ---------- 路由分发 ----------
    def _route(self, method):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        q = parse_qs(parsed.query)

        def one(key, default=None):
            return q.get(key, [default])[0]

        try:
            # 首页 / 健康检查
            if path in ("/", "/health"):
                return self._send(200, {
                    "ok": True, "service": "回音室后端", "version": "1.0",
                    "target": config.TABLE_URL, "endpoints": [
                        "GET /tables", "GET /stats", "GET /search?q=关键词",
                        "GET /rows?sheet_id=1", "POST /rows", "PUT /rows", "DELETE /rows",
                        "POST /message", "POST /wall", "POST /profile", "POST /cache/clear",
                        "GET /rows-full?sheet_id=1", "GET /record?sheet_id=1&record_id=xxx",
                        "POST /upload-image", "POST /message-images", "POST /message-link",
                        "POST /search-images-post", "POST /ai", "GET /memory", "POST /memory/clear",
                        "GET /ai/models", "POST /see-image", "POST /see-local-image",
                        "GET /fetch-url?url=...", "POST /web-search", "POST /web-answer",
                        "POST /watch-mentions", "POST /automation/hook",
                    ],
                })

            # 表结构
            if path == "/tables" and method == "GET":
                return self._send(200, backend.tables())

            # 统计
            if path == "/stats" and method == "GET":
                return self._send(200, backend.stats())

            # 完整读取（含账号/昵称等所有字段）
            if path == "/rows-full" and method == "GET":
                res = backend.list_rows_full(
                    to_int(one("sheet_id"), 1),
                    limit=to_int(one("limit"), 100),
                    offset=to_int(one("offset"), 0),
                    force=one("force", "0") in ("1", "true", "yes"))
                return self._send(200 if res.get("success") else 400, res)

            # 单条完整记录
            if path == "/record" and method == "GET":
                res = backend.get_record_full(to_int(one("sheet_id"), 1), one("record_id"))
                return self._send(200 if res.get("success") else 400, res)

            # 上传图片 → 返回可直接写入附件的对象
            if path == "/upload-image" and method == "POST":
                b = self._body()
                res = backend.build_attachment(b.get("source", ""), b.get("file_name"))
                return self._send(200 if res.get("success") else 400, res)

            # 发带图片附件的消息
            if path == "/message-images" and method == "POST":
                b = self._body()
                res = backend.post_with_images(
                    b.get("message", ""), b.get("images", []),
                    identity=b.get("identity", "主身份"), link=b.get("link"),
                    for_who=b.get("for_who"))
                return self._send(200 if res.get("success") else 400, res)

            # 发带网址链接的消息
            if path == "/message-link" and method == "POST":
                b = self._body()
                res = backend.post_link(
                    b.get("message", ""), b.get("url", ""),
                    identity=b.get("identity", "主身份"), for_who=b.get("for_who"))
                return self._send(200 if res.get("success") else 400, res)

            # 搜图 → 上传 → 发帖（端到端）
            if path == "/search-images-post" and method == "POST":
                b = self._body()
                res = backend.search_and_post_images(
                    b.get("query", ""), message=b.get("message"),
                    max_count=to_int(b.get("max_count"), 3),
                    identity=b.get("identity", "主身份"),
                    engine=b.get("engine", "bing"))
                return self._send(200 if res.get("success") else 400, res)

            # AI 对话（每次调用自动写记忆）
            if path == "/ai" and method == "POST":
                b = self._body()
                res = ai_client.call(
                    b.get("messages", []), model=b.get("model"),
                    extra_memory=b.get("extra_memory", True),
                    max_tokens=to_int(b.get("max_tokens")),
                    timeout=to_int(b.get("timeout")))
                return self._send(200 if res.get("success") else 400, res)

            # AI 可用模型列表
            if path == "/ai/models" and method == "GET":
                return self._send(200, {"success": True, "models": config.AI_MODELS,
                                        "base": config.AI_BASE_URL, "default": config.AI_MODEL})

            # 记忆库查询/清空
            if path == "/memory" and method == "GET":
                if one("view") == "stats":
                    return self._send(200, memory.stats())
                return self._send(200, {"success": True, "count": len(memory.all()),
                                        "entries": memory.recent(to_int(one("limit"), 50))})
            if path == "/memory/clear" and method == "POST":
                return self._send(200, memory.clear())

            # AI 识图（图片 URL）
            if path == "/see-image" and method == "POST":
                b = self._body()
                res = ai_client.see_image(b.get("image_url", ""),
                                          question=b.get("question", "描述这张图片"),
                                          model=b.get("model"))
                return self._send(200 if res.get("success") else 400, res)

            # AI 识图（本地图片路径）
            if path == "/see-local-image" and method == "POST":
                b = self._body()
                src = b.get("path", "")
                if not os.path.isfile(src):
                    return self._send(400, {"success": False, "error": "本地图片不存在: %s" % src})
                res = ai_client.see_local_image(src, b.get("question", "描述这张图片"), b.get("model"))
                return self._send(200 if res.get("success") else 400, res)

            # 抓取网页正文
            if path == "/fetch-url" and method == "GET":
                res = ai_client.fetch_url(one("url", ""), max_chars=to_int(one("max_chars"), 8000))
                return self._send(200 if res.get("success") else 400, res)

            # 联网搜索
            if path == "/web-search" and method == "POST":
                b = self._body()
                res = ai_client.web_search(b.get("query", ""),
                                           max_results=to_int(b.get("max_results"), 5))
                return self._send(200 if res.get("success") else 400, res)

            # 联网查资料并作答
            if path == "/web-answer" and method == "POST":
                b = self._body()
                res = ai_client.web_answer(b.get("question", ""),
                                           max_results=to_int(b.get("max_results"), 5))
                return self._send(200 if res.get("success") else 400, res)

            # WPS 多维表自动化专用 webhook
            if path == "/automation/hook" and method == "POST":
                b = self._body()
                res = automation_hook(b)
                return self._send(200, res)

            # @喵团 + 配图 值守识图
            if path == "/watch-mentions" and method == "POST":
                b = self._body()
                res = mention_watcher.check_and_reply(
                    limit=to_int(b.get("limit"), 30),
                    auto_reply=b.get("auto_reply", True), debug=b.get("debug", False))
                return self._send(200 if res.get("success") else 400, res)

            # 全文搜索（核心功能）
            if path == "/search" and method == "GET":
                sheet_ids = one("sheet_id")
                sid_list = None
                if sheet_ids:
                    sid_list = [to_int(x) for x in sheet_ids.split(",") if to_int(x) is not None]
                res = backend.search(
                    query=one("q", ""),
                    sheet_ids=sid_list,
                    field=one("field"),
                    mode=one("mode", "contains"),
                    case_sensitive=one("case_sensitive", "0") in ("1", "true", "yes"),
                    limit=to_int(one("limit"), 50),
                    offset=to_int(one("offset"), 0),
                    identity=one("identity"),
                    nickname=one("nickname"),
                    topic=one("topic"),
                    date_from=one("date_from"),
                    date_to=one("date_to"),
                )
                return self._send(200, res)

            # 读记录
            if path == "/rows" and method == "GET":
                sid = to_int(one("sheet_id"), 1)
                res = backend.list_rows(
                    sid, limit=to_int(one("limit"), 100),
                    offset=to_int(one("offset"), 0),
                    force=one("force", "0") in ("1", "true", "yes"),
                )
                return self._send(200 if res.get("success") else 400, res)

            # 新增记录（通用）
            if path == "/rows" and method == "POST":
                b = self._body()
                res = backend.add_row(to_int(b.get("sheet_id"), 1), b.get("fields", {}))
                return self._send(200 if res.get("success") else 400, res)

            # 更新记录
            if path == "/rows" and method in ("PUT", "PATCH"):
                b = self._body()
                res = backend.update_row(
                    to_int(b.get("sheet_id"), 1), b.get("record_id"), b.get("fields", {}))
                return self._send(200 if res.get("success") else 400, res)

            # 删除记录
            if path == "/rows" and method == "DELETE":
                b = self._body()
                if not b:
                    b = {k: one(k) for k in ("sheet_id", "record_ids")}
                res = backend.delete_rows(to_int(b.get("sheet_id"), 1), b.get("record_ids", []))
                return self._send(200 if res.get("success") else 400, res)

            # 业务快捷接口
            if path == "/message" and method == "POST":
                b = self._body()
                res = backend.post_message(
                    b.get("message", ""), b.get("identity", "主身份"),
                    b.get("link"), b.get("for_who"))
                return self._send(200 if res.get("success") else 400, res)

            if path == "/wall" and method == "POST":
                b = self._body()
                res = backend.post_to_wall(
                    b.get("bottle", ""), b.get("echo"), b.get("answer"))
                return self._send(200 if res.get("success") else 400, res)

            if path == "/profile" and method == "POST":
                b = self._body()
                res = backend.upsert_profile(
                    b.get("nickname", ""), b.get("identities"), b.get("topic"))
                return self._send(200 if res.get("success") else 400, res)

            # 清空搜索缓存
            if path == "/cache/clear" and method == "POST":
                backend.invalidate()
                return self._send(200, {"success": True, "message": "缓存已清空"})

            return self._send(404, {"success": False, "error": "未找到接口: %s %s" % (method, path)})
        except Exception:
            return self._send(500, {"success": False, "error": "服务端异常",
                                    "trace": traceback.format_exc()[-1500:]})

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_PUT(self):
        self._route("PUT")

    def do_PATCH(self):
        self._route("PATCH")

    def do_DELETE(self):
        self._route("DELETE")


def main():
    httpd = ThreadingHTTPServer((config.SERVER_HOST, config.SERVER_PORT), Handler)
    print("=" * 56)
    print("  回音室后端已启动")
    print("  目标多维表: %s" % config.TABLE_URL)
    print("  服务地址: http://127.0.0.1:%d/" % config.SERVER_PORT)
    print("  搜索示例: curl 'http://127.0.0.1:%d/search?q=辣条'" % config.SERVER_PORT)
    print("=" * 56)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
        httpd.shutdown()


if __name__ == "__main__":
    main()
