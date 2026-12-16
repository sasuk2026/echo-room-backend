# -*- coding: utf-8 -*-
"""回音室后端核心：适配多维表所有字段类型，提供全文搜索与 CRUD。

依赖：仅 wps-docs 技能的 dbsheet 模块（系统内置），无第三方框架。
"""
import sys
import os
import re
import json
import time
import threading
from datetime import datetime

import config

# 让 dbsheet / ap 模块可导入
if config.DBSHEET_SCRIPT_DIR not in sys.path:
    sys.path.insert(0, config.DBSHEET_SCRIPT_DIR)
import dbsheet  # noqa: E402

AP_SCRIPT_DIR = os.path.join(config.SKILL_PATH, "wps-docs", "ap", "scripts")
if AP_SCRIPT_DIR not in sys.path:
    sys.path.insert(0, AP_SCRIPT_DIR)
try:
    import ap  # noqa: E402
except Exception:
    ap = None

MULTI_SELECT_TYPES = {"multipleselect", "link", "onewaylink", "multiplelink"}
CHECKBOX_TYPES = {"checkbox"}
NUMBER_TYPES = {"number", "currency", "percent", "rating"}
CONTACT_TYPES = {"contact", "member", "createdby", "lastmodifiedby"}


def _guess_image_type(path):
    """根据文件头猜测图片 MIME 类型。"""
    with open(path, "rb") as f:
        head = f.read(16)
    if head.startswith(b"\x89PNG"):
        return "image/png"
    if head.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if head.startswith(b"GIF8"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


def _flatten(value):
    """把任意字段值拍平成可搜索的文本片段列表。"""
    out = []
    if value is None:
        return out
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, (int, float, bool)):
        out.append(str(value))
    elif isinstance(value, dict):
        for k in ("nickName", "name", "text", "value", "link", "id", "content"):
            if k in value:
                out.extend(_flatten(value[k]))
    elif isinstance(value, (list, tuple)):
        for item in value:
            out.extend(_flatten(item))
    return out


class EchoBackend:
    """回音室多维表后端。线程安全，带内存搜索索引与 TTL 缓存。"""

    def __init__(self, file_id=None, ttl=20):
        self.file_id = file_id or config.FILE_ID
        self.ttl = ttl
        self._cache = {}          # sheet_id -> (timestamp, rows)
        self._lock = threading.RLock()

    # ---------- schema 与元数据 ----------
    def schema(self):
        return dbsheet.get_schema(self.file_id)

    def tables(self):
        """列出所有数据表（id、名称、字段），供前端/调用方发现结构。"""
        result = []
        for sid, meta in config.TABLES.items():
            result.append({
                "sheet_id": sid,
                "name": meta["name"],
                "icon": meta.get("icon", ""),
                "fields": [
                    {"name": n, "id": f["id"], "type": f["type"], "writable": f["writable"]}
                    for n, f in meta["fields"].items()
                ],
                "search_fields": list(meta.get("search_fields", {}).keys()),
            })
        return {"success": True, "file_id": self.file_id, "url": config.TABLE_URL, "tables": result}

    # ---------- 字段适配 ----------
    def adapt_for_write(self, sheet_id, payload):
        """把调用方的松散 payload 转成可按 schema 写入的字段字典。

        - 丢弃只读字段（CreatedBy/CreatedTime/Lookup/Button 等）
        - MultipleSelect / Link：字符串用 ; 拆分为 list
        - Number：转数字
        - Checkbox：转 bool
        - 校验 SingleSelect 合法选项（允许新增的除外）
        """
        meta = config.TABLES.get(sheet_id)
        if not meta:
            return {"success": False, "error": "未知 sheet_id: %s" % sheet_id}
        adapted = {}
        notes = []
        for name, raw in payload.items():
            field = meta["fields"].get(name)
            if field is None:
                notes.append("忽略未知字段: %s" % name)
                continue
            if not field["writable"]:
                notes.append("忽略只读字段: %s (%s)" % (name, field["type"]))
                continue
            ftype = field["type"].lower()
            ftype_norm = ftype
            # MultipleSelect
            if ftype_norm in MULTI_SELECT_TYPES:
                if isinstance(raw, str):
                    vals = [v.strip() for v in raw.split(";") if v.strip()]
                elif isinstance(raw, (list, tuple)):
                    vals = list(raw)
                elif raw in (None, ""):
                    vals = []
                else:
                    vals = [raw]
                adapted[name] = vals
            # Number
            elif ftype_norm in NUMBER_TYPES:
                try:
                    adapted[name] = float(raw) if raw not in ("", None) else None
                except (TypeError, ValueError):
                    return {"success": False, "error": "字段 %s 需要数字，收到 %r" % (name, raw)}
            # Checkbox
            elif ftype_norm in CHECKBOX_TYPES:
                adapted[name] = raw if isinstance(raw, bool) else str(raw).strip().lower() in ("1", "true", "yes", "y")
            # Link/Lookup 值字典（Contact/Attachment）原样透传（可为 dict/str）
            else:
                adapted[name] = raw
            # SingleSelect 选项校验（仅提示，云端 allowAddItem 可新增）
            options = field.get("options")
            if ftype_norm == "singleselect" and options and raw not in options:
                notes.append("字段 %s 的值 %r 不在预设选项中（云端可能允许新增）" % (name, raw))
        if not adapted:
            return {"success": False, "error": "没有可写入的字段", "notes": notes}
        return {"success": True, "data": adapted, "notes": notes}

    # ---------- 读取与缓存 ----------
    def read_all(self, sheet_id, force=False):
        """分页拉取整张表的所有记录，带 TTL 缓存。"""
        with self._lock:
            cached = self._cache.get(sheet_id)
            if (not force and cached and time.time() - cached[0] < self.ttl):
                rows = cached[1]
                return {"success": True, "rows": rows, "count": len(rows)}
        rows, page_token = [], None
        while True:
            kw = {"file_id": self.file_id, "sheet_id": sheet_id, "page_size": 1000}
            if page_token:
                kw["page_token"] = page_token
            resp = dbsheet.list_records(**kw)
            if not resp.get("success"):
                return {"success": False, "error": resp.get("error", "读取失败")}
            data = resp.get("data", {})
            rows.extend(data.get("records", []))
            page_token = data.get("page_token")
            if not page_token:
                break
        with self._lock:
            self._cache[sheet_id] = (time.time(), rows)
        return {"success": True, "rows": rows, "count": len(rows)}

    def invalidate(self, sheet_id=None):
        with self._lock:
            if sheet_id is None:
                self._cache.clear()
            else:
                self._cache.pop(sheet_id, None)

    # ---------- 全文搜索 ----------
    def search(self, query, sheet_ids=None, field=None, mode="contains",
               case_sensitive=False, limit=50, offset=0, identity=None,
               nickname=None, topic=None, date_from=None, date_to=None):
        """跨表全文搜索。

        query      : 关键词（支持空格分词 AND；mode=regex 时为正则）
        sheet_ids  : 限定表；None 表示默认表集合 [1,10,4]
        field      : 限定字段名；None 表示搜索该表全部 search_fields
        mode       : contains | exact | regex
        过滤参数   : identity / nickname / topic / date_from / date_to
        返回按相关度降序排列，含 record_id、sheet、字段命中详情。
        """
        if query is None:
            query = ""
        sheet_ids = sheet_ids or config.DEFAULT_SEARCH_TABLES
        if isinstance(sheet_ids, (int, str)):
            sheet_ids = [int(sheet_ids)]
        tokens = [t for t in str(query).split() if t] if mode != "regex" else [str(query)]

        def match_one(text):
            if mode == "regex":
                try:
                    return bool(re.search(query, text, 0 if case_sensitive else re.I))
                except re.error:
                    return False
            hay = text if case_sensitive else text.lower()
            toks = tokens if case_sensitive else [t.lower() for t in tokens]
            if not toks:
                return True
            if mode == "exact":
                return any(t == hay.strip() for t in toks)
            return all(t in hay for t in toks)  # 空格分词 AND

        hits = []
        for sid in sheet_ids:
            meta = config.TABLES.get(sid)
            if not meta:
                continue
            got = self.read_all(sid)
            if not got.get("success"):
                continue
            search_fields = meta.get("search_fields", {})
            target_fields = [field] if field else list(search_fields.keys())
            for rec in got["rows"]:
                fields = rec.get("fields", {})
                # ---- 结构化过滤 ----
                if nickname and not match_filter(fields.get("昵称"), nickname):
                    continue
                if identity and not match_filter(fields.get("身份"), identity):
                    continue
                if topic and not match_filter(fields.get("话题") or fields.get("想要讨论的话题"), topic):
                    continue
                tf = meta.get("time_field")
                if (date_from or date_to) and tf:
                    ts = str(fields.get(tf, ""))
                    if date_from and ts < date_from:
                        continue
                    if date_to and ts > date_to:
                        continue
                # ---- 相关性评分 ----
                score, matched = 0.0, {}
                for fname in target_fields:
                    weight = search_fields.get(fname, 1.0)
                    texts = _flatten(fields.get(fname))
                    for text in texts:
                        if match_one(text):
                            score += weight
                            matched.setdefault(fname, []).append(text[:200])
                            break
                if score > 0 or (not tokens and mode != "regex"):
                    hits.append({
                        "record_id": rec.get("id"),
                        "sheet_id": sid,
                        "sheet_name": meta["name"],
                        "score": round(score, 2),
                        "fields": fields,
                        "matched": matched,
                    })
        hits.sort(key=lambda x: (-x["score"], x["sheet_id"]))
        total = len(hits)
        page = hits[offset:offset + limit]
        return {"success": True, "query": query, "mode": mode, "total": total,
                "offset": offset, "limit": limit, "results": page}

    # ---------- CRUD ----------
    def list_rows(self, sheet_id, limit=100, offset=0, force=False):
        got = self.read_all(sheet_id, force=force)
        if not got.get("success"):
            return got
        rows = got["rows"]
        return {"success": True, "sheet_id": sheet_id,
                "sheet_name": config.TABLES.get(sheet_id, {}).get("name", ""),
                "total": len(rows), "offset": offset, "limit": limit,
                "rows": rows[offset:offset + limit]}

    def add_row(self, sheet_id, payload):
        adapted = self.adapt_for_write(sheet_id, payload)
        if not adapted.get("success"):
            return adapted
        resp = dbsheet.create_records(self.file_id, sheet_id, [adapted["data"]])
        if resp.get("success"):
            self.invalidate(sheet_id)
        resp["notes"] = adapted.get("notes", [])
        return resp

    def update_row(self, sheet_id, record_id, payload):
        adapted = self.adapt_for_write(sheet_id, payload)
        if not adapted.get("success"):
            return adapted
        resp = dbsheet.update_records(
            self.file_id, sheet_id,
            [{"id": record_id, "fields_value": adapted["data"]}])
        if resp.get("success"):
            self.invalidate(sheet_id)
        return resp

    def delete_rows(self, sheet_id, record_ids):
        if isinstance(record_ids, str):
            record_ids = [r for r in record_ids.split(",") if r]
        resp = dbsheet.delete_records(self.file_id, sheet_id, record_ids)
        if resp.get("success"):
            self.invalidate(sheet_id)
        return resp

    # ---------- 业务快捷方法 ----------
    def post_message(self, message, identity="主身份", link=None, for_who=None):
        """发一条消息到回声室（sheet 1）。昵称/话题由云端 Lookup 自动带出。"""
        payload = {"聊天消息": message, "身份": identity}
        if link:
            payload[" 超链接"] = link
        if for_who:
            payload["for who"] = for_who
        return self.add_row(1, payload)

    def post_to_wall(self, bottle, echo=None, answer=None):
        """往回音墙投递漂流瓶/回声。"""
        payload = {"偷偷写の漂流瓶": bottle}
        if echo is not None:
            payload["回声"] = echo
        if answer is not None:
            payload["回答你的人（可不留名）"] = answer
        return self.add_row(10, payload)

    def upsert_profile(self, nickname, identities=None, topic=None):
        """登记/更新个人档案（sheet 4）。"""
        payload = {"昵称": nickname}
        if identities:
            payload["身份"] = identities
        if topic:
            payload["想要讨论的话题"] = topic
        return self.add_row(4, payload)

    # ---------- 图片/附件 ----------
    def upload_image(self, image_source):
        """把本地路径或图片 URL 上传到云端，返回 attachment_id。

        image_source: 工作区内的本地文件路径，或 http(s) 图片地址。
        """
        if ap is None:
            return {"success": False, "error": "ap 模块不可用"}
        return ap.upload_image(self.file_id, image_source)

    def build_attachment(self, image_source, file_name=None):
        """上传图片并构造 dbsheet 附件字段值。

        返回 {"success", "attachment": {fileName,size,source,type,uploadId}}
        """
        up = self.upload_image(image_source)
        if not up.get("success"):
            return up
        aid = up["data"]["attachment_id"]
        # 推断文件名和类型
        ctype = "image/png"
        fname = file_name or "image.png"
        local = image_source
        if os.path.isfile(image_source):
            fname = file_name or os.path.basename(image_source)
            try:
                ctype = _guess_image_type(image_source)
            except Exception:
                pass
        else:
            m = re.search(r"\.(png|jpe?g|gif|webp)(\?|$)", image_source, re.I)
            if m:
                ext = m.group(1).lower().replace("jpeg", "jpg")
                ctype = "image/jpeg" if ext == "jpg" else "image/" + ext
                fname = file_name or ("image." + ext)
        size = os.path.getsize(image_source) if os.path.isfile(image_source) else 0
        attachment = {
            "fileName": fname, "size": size,
            "source": "upload_ks3", "type": ctype, "uploadId": aid,
        }
        return {"success": True, "attachment": attachment, "attachment_id": aid}

    def post_with_images(self, message, image_sources, identity="主身份", link=None,
                         for_who=None):
        """发一条带图片附件的消息到回声室。

        image_sources: 本地路径或 URL 列表。
        """
        attachments = []
        errs = []
        for src in image_sources:
            r = self.build_attachment(src)
            if r.get("success"):
                attachments.append(r["attachment"])
            else:
                errs.append({"source": src, "error": r.get("error")})
        payload = {"聊天消息": message, "身份": identity}
        if attachments:
            payload["附件"] = attachments
        if link:
            payload[" 超链接"] = link
        if for_who:
            payload["for who"] = for_who
        res = self.add_row(1, payload)
        res["image_errors"] = errs
        res["uploaded_count"] = len(attachments)
        return res

    def post_link(self, message, url, identity="主身份", for_who=None):
        """发一条带网址到『超链接』字段的消息。"""
        payload = {"聊天消息": message, " 超链接": url, "身份": identity}
        if for_who:
            payload["for who"] = for_who
        return self.add_row(1, payload)

    def search_and_post_images(self, query, message=None, max_count=3,
                               identity="主身份", engine="bing"):
        """端到端：浏览器搜图 → 下载 → 上传附件 → 发到回声室。"""
        import browser_search
        s = browser_search.search_images(query, max_count=max_count,
                                         engine=engine, download=True)
        if not s.get("success"):
            return s
        paths = [x["local_path"] for x in s["items"] if x.get("local_path")]
        if not paths:
            return {"success": False, "error": "没有成功下载到图片", "search": s}
        msg = message or ("搜图：%s" % query)
        res = self.post_with_images(msg, paths, identity=identity)
        res["search"] = {"query": query, "downloaded": len(paths),
                          "items": [{"url": x["url"], "local_path": x["local_path"]} for x in s["items"]]}
        return res

    # ---------- 完整读取 ----------
    def get_record_full(self, sheet_id, record_id):
        """读取单条记录的全部字段（含账号/昵称等只读字段原样返回）。"""
        return dbsheet.get_record(self.file_id, sheet_id, record_id)

    def list_rows_full(self, sheet_id, limit=100, offset=0, force=False):
        """读取记录并补全字段中文说明，确保所有字段（账号、昵称、身份等）都可见。"""
        got = self.list_rows(sheet_id, limit=limit, offset=offset, force=force)
        if not got.get("success"):
            return got
        meta = config.TABLES.get(sheet_id, {})
        enriched = []
        for rec in got["rows"]:
            fields = rec.get("fields", {})
            # 归一化账号昵称：CreatedBy / Lookup 嵌套对象拍平展示
            view = {}
            for name, val in fields.items():
                view[name] = val
            enriched.append({"record_id": rec.get("id"), "fields": fields, "view": view})
        got["rows"] = enriched
        got["sheet_name"] = meta.get("name", "")
        got["all_fields"] = list(meta.get("fields", {}).keys())
        return got

    def stats(self):
        """各表记录数统计。"""
        out = {}
        for sid, meta in config.TABLES.items():
            got = self.read_all(sid)
            out[meta["name"]] = got.get("count", 0) if got.get("success") else -1
        return {"success": True, "stats": out}


def match_filter(value, expected):
    """结构化字段过滤：支持子串匹配（不区分大小写）。"""
    texts = _flatten(value)
    if not texts:
        return False
    exp = str(expected).lower()
    return any(exp in str(t).lower() for t in texts)
