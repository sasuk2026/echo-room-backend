# -*- coding: utf-8 -*-
"""AI 记忆库（云端持久化版）。

存储策略：
  1. 主存储：多维表「AI记忆库」(sheet 19)，云端持久，容器重启不丢失
  2. 本地缓存：memory/ai_memory.jsonl（加速读取，云端不可用时兜底）
  3. 每次写入同时落两处；读取时以云端为准并与本地合并去重

线程安全。
"""
import os
import json
import time
import threading
from datetime import datetime

import config

try:
    _sys_path = config.DBSHEET_SCRIPT_DIR
    import sys
    if _sys_path not in sys.path:
        sys.path.insert(0, _sys_path)
    import dbsheet
except Exception:  # pragma: no cover
    dbsheet = None

# 持久表名 / sheet_id（可用环境变量覆盖）
CLOUD_SHEET = int(os.environ.get("ECHO_MEMORY_SHEET", "19"))
RECORD_LIMIT = 2000  # 云端最多保留的记忆条数


class MemoryStore:
    def __init__(self, path=None, sync_sheet=None):
        self.path = path or config.MEMORY_FILE
        self.sync_sheet = CLOUD_SHEET if sync_sheet is None else sync_sheet
        self._lock = threading.RLock()
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        if not os.path.exists(self.path):
            open(self.path, "w", encoding="utf-8").close()

    # ---------- 写入 ----------
    def write(self, role, content, meta=None):
        """追加一条记忆：先写本地缓存，再写云端多维表。"""
        entry = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "role": role,
            "content": content,
            "meta": meta or {},
        }
        # 1) 本地缓存（总是写）
        with self._lock:
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        # 2) 云端持久化
        self._sync(entry)
        return entry

    def config_path(self):
        return self.path

    def _sync(self, entry):
        """把记忆写入多维表「AI记忆库」sheet。角色并入来源字段。"""
        if not dbsheet or not self.sync_sheet:
            return
        src = "%s | %s" % (entry.get("role", ""), (entry.get("meta") or {}).get("provider", ""))
        content = str(entry.get("content", ""))[:1500]
        payload = {"角色": entry.get("role", ""), "内容": content, "来源": src[:200]}
        try:
            dbsheet.create_records(config.FILE_ID, self.sync_sheet, [payload])
        except Exception as e:
            print("[memory] 云端写入失败(本地已存):", str(e)[:120])

    # ---------- 读取 ----------
    def _cloud_rows(self):
        """从云端多维表读取所有记忆。"""
        if not dbsheet or not self.sync_sheet:
            return []
        rows, page_token = [], None
        try:
            while True:
                kw = {"file_id": config.FILE_ID, "sheet_id": self.sync_sheet, "page_size": 1000}
                if page_token:
                    kw["page_token"] = page_token
                resp = dbsheet.list_records(**kw)
                if not resp.get("success"):
                    break
                data = resp.get("data", {})
                rows.extend(data.get("records", []))
                page_token = data.get("page_token")
                if not page_token:
                    break
        except Exception:
            pass
        # 转成统一 entry 结构
        entries = []
        for r in rows:
            f = r.get("fields", {})
            content = f.get("内容", "")
            if not content:
                continue
            role = str(f.get("角色") or "user")
            src = str(f.get("来源") or "")
            ts = str(f.get("时间") or "")
            entries.append({"ts": ts, "role": role, "content": content,
                            "meta": {"provider": src, "cloud": True, "rid": r.get("id")}})
        return entries[-RECORD_LIMIT:]

    def _local_rows(self):
        rows = []
        with self._lock:
            try:
                with open(self.path, encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line:
                            rows.append(json.loads(line))
            except FileNotFoundError:
                pass
        return rows

    def all(self):
        """读取全部记忆：以云端为主，本地为补充，按内容去重。"""
        cloud = self._cloud_rows()
        local = self._local_rows()
        seen, merged = set(), []
        # 云端优先
        for e in cloud:
            key = (e.get("role"), e.get("content", "")[:200])
            if key not in seen:
                seen.add(key)
                merged.append(e)
        # 本地补充（只加云端没有的）
        for e in local:
            key = (e.get("role"), e.get("content", "")[:200])
            if key not in seen:
                seen.add(key)
                merged.append(e)
        return merged

    def context(self, limit=None):
        limit = limit or config.MEMORY_MAX_CONTEXT
        rows = self.all()[-limit:]
        return [{"role": r["role"] if r.get("role") in ("user", "assistant", "system") else "user",
                 "content": r["content"]} for r in rows]

    def clear(self):
        """清空本地缓存与云端记忆表的所有记录。"""
        with self._lock:
            open(self.path, "w", encoding="utf-8").close()
        deleted_cloud = 0
        if dbsheet and self.sync_sheet:
            try:
                rows, page_token = [], None
                while True:
                    kw = {"file_id": config.FILE_ID, "sheet_id": self.sync_sheet, "page_size": 1000}
                    if page_token:
                        kw["page_token"] = page_token
                    resp = dbsheet.list_records(**kw)
                    if not resp.get("success"):
                        break
                    data = resp.get("data", {})
                    rows.extend([r["id"] for r in data.get("records", [])])
                    page_token = data.get("page_token")
                    if not page_token:
                        break
                if rows:
                    dbsheet.delete_records(config.FILE_ID, self.sync_sheet, rows)
                    deleted_cloud = len(rows)
            except Exception:
                pass
        return {"success": True, "message": "记忆库已清空", "deleted_cloud": deleted_cloud}

    # 别名（兼容 ai_client 调用）
    def add(self, role, content, meta=None):
        return self.write(role, content, meta)

    def recent(self, limit=None):
        limit = limit or config.MEMORY_MAX_CONTEXT
        return self.all()[-limit:]

    def stats(self):
        rows = self.all()
        cloud_count = sum(1 for r in rows if (r.get("meta") or {}).get("cloud"))
        return {"success": True, "count": len(rows), "cloud_count": cloud_count,
                "cloud_sheet": self.sync_sheet, "local_file": self.path}
