# -*- coding: utf-8 -*-
"""AI 记忆库：每次 AI 调用都写入一条记忆，并可为后续调用注入上下文。

- 本地 JSONL 持久化（默认）：memory/ai_memory.jsonl
- 可选同步到多维表（config.MEMORY_SYNC_SHEET，需表内有对应字段）
- 线程安全
"""
import os
import json
import time
import threading
from datetime import datetime

import config

try:
    sys_path = config.DBSHEET_SCRIPT_DIR
    import sys
    if sys_path not in sys.path:
        sys.path.insert(0, sys_path)
    import dbsheet
except Exception:  # pragma: no cover
    dbsheet = None


class MemoryStore:
    def __init__(self, path=None, sync_sheet=None):
        self.path = path or config.MEMORY_FILE
        self.sync_sheet = config.MEMORY_SYNC_SHEET if sync_sheet is None else sync_sheet
        self._lock = threading.RLock()
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        if not os.path.exists(self.path):
            open(self.path, "w", encoding="utf-8").close()

    # ---------- 写入 ----------
    def write(self, role, content, meta=None):
        """追加一条记忆。role 如 user/assistant/system/tool:xxx。"""
        entry = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "role": role,
            "content": content,
            "meta": meta or {},
        }
        with self._lock:
            with open(self.config_path(), "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        if self.sync_sheet:
            self._sync(entry)
        return entry

    def config_path(self):
        return self.path

    def _sync(self, entry):
        """可选：把记忆同步到多维表的指定 sheet（需存在'聊天消息'等字段）。"""
        if not dbsheet:
            return
        payload = {"聊天消息": "[记忆] %s: %s" % (entry["role"], entry["content"][:500])}
        try:
            dbsheet.create_records(config.FILE_ID, self.sync_sheet, [payload])
        except Exception:
            pass

    # ---------- 读取 ----------
    def all(self):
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

    def context(self, limit=None):
        """取最近 N 条作为 AI 上下文（返回 OpenAI messages 格式）。"""
        limit = limit or config.MEMORY_MAX_CONTEXT
        rows = self.all()[-limit:]
        return [{"role": r["role"] if r.get("role") in ("user", "assistant", "system") else "user",
                 "content": r["content"]} for r in rows]

    def clear(self):
        with self._lock:
            open(self.path, "w", encoding="utf-8").close()
        return {"success": True, "message": "记忆库已清空"}

    # 别名（兼容 ai_client 调用）
    def add(self, role, content, meta=None):
        return self.write(role, content, meta)

    def recent(self, limit=None):
        limit = limit or config.MEMORY_MAX_CONTEXT
        return self.all()[-limit:]

    def stats(self):
        rows = self.all()
        return {"success": True, "count": len(rows), "file": self.path}
