"""
dbsheet.py — WPS 365 V7 多维表（DbSheet）API。

本模块作为库使用，由 AI 生成代码后 import 顶层函数即可（内部单例，无需也不应实例化类）：

    import sys, os
    sys.path.insert(0, os.path.join(os.getenv('SKILL_PATH'), 'wps-docs', 'scripts'))
    import dbsheet

    result = dbsheet.get_schema("abc123")
    print(result)
"""

import json
from typing import Any, List, Optional

import sys as _sys
import os as _os

_shared = _os.path.normpath(
    _os.path.join(_os.path.dirname(__file__), "..", "..", "scripts")
)
if _shared not in _sys.path:
    _sys.path.insert(0, _shared)
from wps_http import BaseClient, path_segment, _resolve_v7_base, _request_with_redirect_guard
from wps_http import _capture_response_meta
from kdocs import _encode_query_value, _append_link_params, _resolve_target_folder, _get as _kdocs_get
from wps_diagnostics import (
    attach_diagnostics,
    exception_diagnostics,
    failure_diagnostics,
)


def _wrap(resp: Any) -> dict:
    return dict(resp) if isinstance(resp, dict) else {}


def _make_result(
    success: bool,
    data: Any = None,
    message: str = "",
    error: str = "",
    *,
    diagnostics: Optional[dict] = None,
) -> dict:
    r: dict = {"success": success}
    if data is not None:
        r["data"] = data
    if message:
        r["message"] = message
    if error:
        r["error"] = error
    return attach_diagnostics(r, diagnostics)


def _cleanup_detail(prefix: str, failed: dict) -> str:
    """把清理失败的诊断压进一行告警文本。

    清理是创建成功之后的附带步骤，沿用既有的 `cleanup_warnings` 字符串通道
    传递即可，不新增响应结构。诊断字段有值才拼，避免出现空括号。
    """
    parts = [str(failed.get("error") or "未知错误")]
    for key, label in (
        ("stage", "stage"),
        ("http_status", "http"),
        ("upstream_code", "code"),
        ("upstream_errno", "errno"),
        ("upstream_result", "result"),
        ("upstream_message", "msg"),
    ):
        value = failed.get(key)
        if value is not None and value != "":
            parts.append(f"{label}={value}")
    return f"{prefix}: {', '.join(parts)}"


def _ok(
    resp: dict, message: str = "", *, stage: str = "", response_meta: Optional[dict] = None
) -> dict:
    """响应 code==0 时提取 data 并包装为成功结果。

    失败时把上游的 code / message / 响应正文片段一并输出，避免只剩泛化文案。
    DbSheet 端点不套 KBE 码表（此处为 v7 dbsheet 业务码）。
    """
    # 与基线一致：只有响应**显式给出** `code == 0` 才算成功。
    # 缺省值必须是 -1（失败），否则非 JSON / 空体 / 无 code 的响应会被报成成功。
    code = resp.get("code", -1)
    if code == 0:
        return _make_result(True, data=resp.get("data"), message=message)
    # 来源判定与字段提取统一交给共享模块：非 JSON 回退体只报实测状态，
    # 不冒充上游字段、不回传网关正文。
    diagnostics, detail = failure_diagnostics(
        resp, response_meta=response_meta, stage=stage or None
    )
    if (response_meta or {}).get("no_upstream_fields"):
        return _make_result(False, error=detail or "请求失败", diagnostics=diagnostics)
    err = detail or "未知错误"
    body = resp.get("text")
    if body and str(body) not in str(err):
        # 附带服务端响应正文，5xx（如 InternalServerError）才有可诊断信息
        err = f"{err}：{body}"
    return _make_result(False, error=err, diagnostics=diagnostics)


def _records_failure(
    resp: dict, response_meta: Optional[dict], *, stage: str
) -> dict:
    """直连 /v7/dbsheet 接口的失败出口：统一按来源给诊断。

    这些端点不套 KBE 码表（此处是 v7 dbsheet 业务码）。非 JSON 响应只报阶段、
    实测状态与请求 ID，不把本地占位体当成上游字段。
    """
    diagnostics, detail = failure_diagnostics(
        resp, response_meta=response_meta, stage=stage
    )
    return _make_result(False, error=detail or "未知错误", diagnostics=diagnostics)


def _parse_fields(rec: dict) -> dict:
    """将记录的 fields 字段从 JSON 字符串原地解析为 dict，返回修改后的记录副本。"""
    raw = rec.get("fields")
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            rec = dict(rec)
            rec["fields"] = parsed if isinstance(parsed, dict) else {}
        except (json.JSONDecodeError, ValueError):
            rec = dict(rec)
            rec["fields"] = {}
    elif not isinstance(raw, dict):
        rec = dict(rec)
        rec["fields"] = {}
    return rec


def _parse_records(data: Optional[dict]) -> Optional[dict]:
    """将 data.records 或 data.record 中的 fields JSON 字符串统一解析为 dict。

    fields_schema（视图可见字段及列顺序，随 show_fields_info 返回）原样保留。
    """
    if not isinstance(data, dict):
        return data
    if "records" in data:
        data = dict(data)
        data["records"] = [_parse_fields(r) for r in (data["records"] or [])]
    if "record" in data:
        data = dict(data)
        data["record"] = _parse_fields(data["record"] or {})
    return data


def _normalize_view_detail(resp: Any) -> dict:
    """归一化 get-view 响应：补齐 view.type，并把 view_config 摊平到稳定键。

    v7 视图响应的形态在不同视图/版本上不一致：视图类型字段可能是 type 或
    view_type；列顺序/显隐/排序/筛选/分组在 view_config 里，字段名为
    field_order/fields/sort/group/filter。这里统一成调用方无需分支判断的结构。
    错误响应（code != 0）原样返回，由 _ok 取 msg/text 生成可诊断错误。
    """
    if not isinstance(resp, dict):
        return _wrap(resp)
    resp = dict(resp)
    if resp.get("code", -1) != 0:
        return resp
    data = resp.get("data")
    if not isinstance(data, dict):
        return resp
    data = dict(data)

    view = data.get("view")
    if not isinstance(view, dict):
        view = {}
    else:
        view = dict(view)
    if not view.get("type"):
        view["type"] = view.get("view_type", "")

    config = data.get("view_config")
    if isinstance(config, dict):
        field_order = config.get("field_order") or config.get("fields") or []
        hidden = {
            item["field"]
            for item in (config.get("fields_attribute") or [])
            if isinstance(item, dict) and item.get("hidden") and item.get("field")
        }
        hidden |= set(config.get("hidden_fields") or [])
        view.setdefault("field_order", field_order)
        view.setdefault("sort", config.get("sort") or [])
        view.setdefault("filter", config.get("filter") or [])
        view.setdefault("group", config.get("group") or [])
        view.setdefault(
            "fields_attribute",
            [{"field": f, "hidden": f in hidden} for f in field_order],
        )

    data["view"] = view
    resp["data"] = data
    return resp


_TEXT_TYPE_ALIASES = frozenset({
    "text",
    "singlelinetext",
    "singletext",
    "plaintext",
    "fieldtext",
    "singleline",
    "string",
    "tag",
})


def _collect_type_warnings(requested: list, returned: list) -> list:
    """比对请求 type 与落库 type，返回不一致提示。

    服务端会对部分类型做归一化，最典型的是文本类型：API 只有 MultiLineText
    一种文本类型，请求 SingleLineText/Text 等会落库为 MultiLineText。请求值与
    落库值不一致时给出警告，避免调用方把服务端的确定性行为当成异常。
    """
    if not isinstance(requested, list) or not isinstance(returned, list):
        return []
    by_id = {
        f.get("id"): f
        for f in returned
        if isinstance(f, dict) and f.get("id")
    }
    warnings: list[str] = []
    for i, req in enumerate(requested):
        if not isinstance(req, dict):
            continue
        req_type = req.get("type") or req.get("field_type")
        if not req_type:
            continue
        target = by_id.get(req.get("id"))
        if target is None and i < len(returned) and isinstance(returned[i], dict):
            target = returned[i]
        if not isinstance(target, dict):
            continue
        actual = target.get("type") or target.get("field_type")
        # 大小写不敏感比较：服务端枚举大小写不完全固定（如 tag vs Tag）
        req_norm = str(req_type).strip().lower()
        if not actual or str(actual).strip().lower() == req_norm:
            continue
        name = target.get("name") or req.get("name") or req.get("id") or "?"
        msg = f"字段 {name!r} 请求类型 {req_type}，落库为 {actual}"
        if req_norm in _TEXT_TYPE_ALIASES:
            msg += "（文本类型仅支持 MultiLineText，已归一化）"
        warnings.append(msg)
    return warnings


class _DbSheetClient(BaseClient):
    """WPS 365 V7 多维表 API 客户端。认证读取环境变量 wps_sid / WPS_SID / TMP_LX_UUID。"""
    _DBSHEET_REFERER = "https://365.kdocs.cn/woa/im/messages"

    def __init__(self, base_url: Optional[str] = None):
        base = _resolve_v7_base(base_url)
        super().__init__(
            session_base=base,
            extra_headers={"Referer": self._DBSHEET_REFERER},
        )

    # ── 创建多维表文档 ─────────────────────────────────────────────────────────

    def _get_private_drive_id(self) -> str:
        return _kdocs_get()._resolve_drive_id("private")

    def create_file(self, file_name: str, folder_id: Optional[str] = None, location: Optional[str] = None) -> dict:
        """POST /v7/drives/{drive_id}/files/{parent_id}/create
        在指定文件夹创建多维表文档，云盘自动选取私有盘。
        folder_id: 目标文件夹的 file_id；传 "0" 表示根目录。
                   与 location 均未传时使用当前会话目录。
                   如需按名称查找，先通过 CLI 调用
                   `drive find-folder-by-path --path "文件夹名"` 获取 folder_id。
        location: 目标文件夹路径（如 "工作/项目A"）；folder_id 优先。
        返回 data.id（file_id）、data.link_id、data.link_url、data.name。
        创建成功后自动：① 删除服务端预置的默认字段（主字段保留，不可删）；
                        ② 删除预置的空白行；
                        ③ 在 data.primary_fields 中返回各数据表主字段信息及不可删原因。
        """
        try:
            pid = _resolve_target_folder(folder_id=folder_id, location=location)
            did = _kdocs_get()._resolve_folder_drive_id(pid)
            body = {
                "file_type": "file",
                "name": file_name,
                "on_name_conflict": "rename",
            }
            create_meta: dict = {}
            resp = _wrap(
                self._s.post(
                    f"/v7/drives/{path_segment(did, name='drive_id')}/files/{path_segment(pid, name='parent_id')}/create",
                    body=body,
                    response_meta=create_meta,
                )
            )
            if resp.get("code", -1) == 0:
                d = resp.get("data") or {}
                fid = d.get("id", "")
                primary_fields_info: list = []
                cleanup_warnings: list = []
                # 删除服务端预置的默认字段（主字段不可删）和空白行
                try:
                    schema = self.get_schema(fid)
                    if not schema.get("success"):
                        cleanup_warnings.append(
                            _cleanup_detail("获取 schema 失败", schema)
                        )
                    else:
                        for sheet in (schema.get("data") or {}).get("sheets") or []:
                            sid = sheet["id"]
                            primary = sheet.get("primary_field_id", "")
                            # 删除非主字段
                            ids_to_del = [
                                f["id"]
                                for f in sheet.get("fields") or []
                                if f.get("id") and f["id"] != primary
                            ]
                            if ids_to_del:
                                del_r = self.delete_fields(fid, sid, ids_to_del)
                                if not del_r.get("success"):
                                    cleanup_warnings.append(
                                        _cleanup_detail(
                                            f"sheet={sid} 删除预置字段失败", del_r
                                        )
                                    )
                            # 删除预置空白行
                            empty_r = self.delete_empty_records(fid, sid)
                            if not empty_r.get("success"):
                                cleanup_warnings.append(
                                    _cleanup_detail(
                                        f"sheet={sid} 删除预置空行失败", empty_r
                                    )
                                )
                            # 记录主字段信息
                            for f in sheet.get("fields") or []:
                                if f.get("id") == primary:
                                    primary_fields_info.append(
                                        {
                                            "sheet_id": sid,
                                            "sheet_name": sheet.get("name", ""),
                                            "field_id": f["id"],
                                            "field_name": f.get("name", ""),
                                            "field_type": f.get("field_type", ""),
                                            "undeletable_reason": "主字段（primary field）是数据表的唯一标识列，不支持删除。若主字段在业务中有对应用途，必须先调用 update_fields 将其重命名为目标字段名称，再继续后续操作，禁止跳过或新建替代。",
                                        }
                                    )
                except Exception as e:
                    cleanup_warnings.append(f"清理预置内容失败: {e}")
                d["primary_fields"] = primary_fields_info
                d["cleanup_ok"] = not cleanup_warnings
                if cleanup_warnings:
                    d["cleanup_warnings"] = cleanup_warnings
                if d.get("link_url"):
                    d["link_url"] = _append_link_params(d["link_url"], d.get("name", file_name))
                message = f"已创建：{d.get('name', file_name)}，file_id={fid}"
                if cleanup_warnings:
                    message += (
                        f"；警告：预置内容清理未完成（cleanup_ok=false），"
                        f"请先检查 schema 再写入: {'; '.join(cleanup_warnings[:3])}"
                    )
                return _make_result(True, data=d, message=message)
            diagnostics, detail = failure_diagnostics(
                resp, response_meta=create_meta, stage="dbsheet create"
            )
            return _make_result(
                False,
                error=detail or "创建多维表失败",
                diagnostics=diagnostics,
            )
        except Exception as e:
            return _make_result(
                False, error=str(e), diagnostics=exception_diagnostics(e)
            )

    # ── Schema ────────────────────────────────────────────────────────────────

    def get_schema(self, file_id: str) -> dict:
        """GET /v7/dbsheet/{file_id}/schema
        返回 data.sheets（含 id/name/views/fields/records_count）。
        每个 field 注入 type（field_type 的别名，两者均可用）。
        """
        schema_meta: dict = {}
        try:
            result = _ok(
                _wrap(
                    self._s.get(
                        f"/v7/dbsheet/{path_segment(file_id, name='file_id')}/schema",
                        response_meta=schema_meta,
                    )
                ),
                "获取 Schema 成功",
                stage="dbsheet schema",
                response_meta=schema_meta,
            )
            if result["success"]:
                for sheet in (result.get("data") or {}).get("sheets") or []:
                    for field in sheet.get("fields") or []:
                        field.setdefault("type", field.get("field_type", ""))
            return result
        except Exception as e:
            return _make_result(
                False,
                error=str(e),
                diagnostics=exception_diagnostics(e, schema_meta or None),
            )

    def _kdocs_execute(self, file_id: str, command: str, param: dict) -> dict:
        """调用 kdocs core/execute 接口，返回解析后的 body 或错误结果。"""
        try:
            safe_id = path_segment(file_id, name="file_id")
        except ValueError as e:
            return _make_result(False, error=str(e))
        url = f"https://www.kdocs.cn/api/v3/office/file/{safe_id}/core/execute"
        # 走会话 Cookie + redirect guard；临时附加 weboffice_branch
        self._s._http.cookies.set(
            "weboffice_branch",
            "kdocs-amd-func-dbsheet-openapi-err",
            domain=".kdocs.cn",
            path="/",
        )
        resp = _request_with_redirect_guard(
            self._s._http,
            "POST",
            url,
            headers={
                "Content-Type": "application/json",
                "Origin": "https://www.kdocs.cn",
            },
            json={"command": command, "param": param},
            timeout=30,
        )
        # 先采集传输事实：正文可能不是 JSON，resp.json() 会先抛异常，
        # 那时就再也拿不到实测状态与请求 ID 了。
        meta: dict = {}
        body = _capture_response_meta(resp, meta)
        if body is None and not resp.content:
            body = {}
        if not isinstance(body, dict):
            # 非 JSON 正文（常见于网关 5xx 的 HTML 页）：不伪造 upstream_*，
            # 也不回传正文，只给阶段、实测状态与请求 ID。
            return _make_result(
                False,
                error=f"HTTP {resp.status_code}",
                diagnostics={
                    "stage": "core/execute",
                    "http_status": meta.get("http_status"),
                    "request_id": meta.get("request_id"),
                },
            )
        if resp.status_code != 200 or body.get("result") != "ok":
            # 复用共享提取：code/errno/result/msg/hint 与实测状态、请求 ID 一次取全，
            # 不再手写字段清单（此前漏掉 hint）。
            diagnostics, detail = failure_diagnostics(
                body, response_meta=meta, stage="core/execute"
            )
            msg = detail or f"HTTP {resp.status_code}"
            extra = []
            if body.get("result"):
                extra.append(f"result={body.get('result')}")
            if body.get("errno") is not None:
                extra.append(f"errno={body.get('errno')}")
            if extra:
                msg = f"{msg} ({', '.join(extra)})"
            return _make_result(False, error=msg, diagnostics=diagnostics)
        return _make_result(True, data=body.get("detail") or {})

    def create_fields(self, file_id: str, sheet_id: int, fields: List[dict]) -> dict:
        """POST kdocs core/execute，command: http.db.createFields
        批量新建字段。每个字段至少含 name 和 type，选项字段可附带 items。

        常用 type：MultiLineText / Number / Date / Checkbox / SingleSelect /
                   MultipleSelect / Rating / Attachment / Member
        （文本类型只有 MultiLineText；多选须写
          MultipleSelect，MultiSelect 非法。非法枚举会被归一化或报 Unknown enum）
        选项字段示例：{"name": "状态", "type": "SingleSelect",
                      "items": [{"value": "未开始"}, {"value": "进行中"}]}
        返回 data.fields：已创建字段列表（含 id/name/type）。
        """
        try:
            result = self._kdocs_execute(
                file_id,
                "http.db.createFields",
                {"sheetId": sheet_id, "fields": fields},
            )
            if not result["success"]:
                return result
            created = (result.get("data") or {}).get("fields") or []
            out = _make_result(
                True, data={"fields": created}, message=f"已创建 {len(created)} 个字段"
            )
            warnings = _collect_type_warnings(fields, created)
            if warnings:
                out["data"]["warnings"] = warnings
            return out
        except Exception as e:
            return _make_result(False, error=str(e))

    def delete_fields(self, file_id: str, sheet_id: int, field_ids: List[str]) -> dict:
        """POST kdocs core/execute，command: http.db.deleteFields
        按字段 id 批量删除字段。
        返回 data.fields：每项含 id 和 deleted（bool）。
        """
        try:
            result = self._kdocs_execute(
                file_id,
                "http.db.deleteFields",
                {"sheetId": sheet_id, "fields": [{"id": fid} for fid in field_ids]},
            )
            if not result["success"]:
                return result
            deleted = (result.get("data") or {}).get("fields") or []
            return _make_result(
                True, data={"fields": deleted}, message=f"已删除 {len(deleted)} 个字段"
            )
        except Exception as e:
            return _make_result(False, error=str(e))

    def update_fields(
        self,
        file_id: str,
        sheet_id: int,
        fields: List[dict],
        omit_failure: bool = False,
    ) -> dict:
        """POST kdocs core/execute，command: http.db.updateFields
        批量更新字段属性。每项必须含 id，其余属性（name/items/max 等）选填，只修改提供的部分。

        修改选项示例：
          {"id": "E", "items": [{"id": "B", "value": "未开始"},  # 修改已有选项
                                 {"value": "待定"}]}             # 新增选项
        返回 data.fields：更新后的字段列表。
        """
        try:
            result = self._kdocs_execute(
                file_id,
                "http.db.updateFields",
                {"sheetId": sheet_id, "fields": fields, "omitFailure": omit_failure},
            )
            if not result["success"]:
                return result
            updated = (result.get("data") or {}).get("fields") or []
            out = _make_result(
                True, data={"fields": updated}, message=f"已更新 {len(updated)} 个字段"
            )
            warnings = _collect_type_warnings(fields, updated)
            if warnings:
                out["data"]["warnings"] = warnings
            return out
        except Exception as e:
            return _make_result(False, error=str(e))

    # ── 记录操作 ──────────────────────────────────────────────────────────────

    def _resolve_default_view_id(self, file_id: str, sheet_id: int) -> Optional[str]:
        """解析该数据表的默认视图 id，使 list-records 按视图顺序返回记录。

        指定视图后从该视图获取用户所见记录；不指定则从工作表获取，会丢失视图顺序。
        优先取 Grid（表格）视图；无 Grid 时取首个非 Form 视图。
        视图类型大小写不敏感（服务端响应 Grid/grid 两种形态均出现过）。
        解析失败（无 views / 无可用视图 / 异常）返回 None，调用方回退为不传 view_id。
        """
        try:
            result = self.get_schema(file_id)
            if not result.get("success"):
                return None
            for sheet in (result.get("data") or {}).get("sheets") or []:
                try:
                    if int(sheet.get("id", -1)) != int(sheet_id):
                        continue
                except (TypeError, ValueError):
                    continue
                views = [
                    v
                    for v in (sheet.get("views") or [])
                    if isinstance(v, dict) and v.get("id")
                ]
                for view in views:
                    vtype = str(view.get("type") or view.get("view_type") or "")
                    if vtype.strip().lower() == "grid":
                        return str(view["id"])
                for view in views:
                    vtype = str(view.get("type") or view.get("view_type") or "")
                    if vtype.strip().lower() != "form":
                        return str(view["id"])
                return None
        except Exception:
            return None
        return None

    def list_records(
        self,
        file_id: str,
        sheet_id: int,
        page_size: Optional[int] = None,
        page_token: Optional[str] = None,
        filter_body: Optional[dict] = None,
        view_id: Optional[str] = None,
        fields: Optional[List[str]] = None,
        max_records: Optional[int] = None,
        text_value: Optional[str] = None,
    ) -> dict:
        """POST /v7/dbsheet/{file_id}/sheets/{sheet_id}/records
        filter_body 格式：{"mode":"AND","criteria":[{"field":"字段名","operator":"Equals","values":["值"]}]}
        operator：Equals/NotEqu/Contains/Empty/NotEmpty/Greater/Less 等。
        view_id：指定视图 id，填写后将从被指定的视图获取该用户所见到的记录；
                 若不填写则从工作表获取记录。未显式传入时自动取该表默认视图。
        """
        try:
            body: dict = {}
            if page_size is not None:
                body["page_size"] = min(1000, max(1, page_size))
            if page_token:
                body["page_token"] = page_token
            if filter_body is not None:
                body["filter"] = filter_body
            if not view_id:
                view_id = self._resolve_default_view_id(file_id, sheet_id)
            if view_id:
                body["view_id"] = view_id
                # 指定视图时必须同时开 show_fields_info，否则返回的是工作表
                # 全部字段（按定义顺序），拿不到视图的可见字段与列左右顺序。
                body["show_fields_info"] = True
            if fields is not None:
                body["fields"] = fields
            if max_records is not None:
                body["max_records"] = max_records
            if text_value:
                body["text_value"] = text_value
            records_meta: dict = {}
            resp = _wrap(
                self._s.post(
                    f"/v7/dbsheet/{path_segment(file_id, name='file_id')}/sheets/{path_segment(sheet_id, name='sheet_id')}/records",
                    body=body,
                    response_meta=records_meta,
                )
            )
            if resp.get("code", -1) == 0:
                return _make_result(
                    True, data=_parse_records(resp.get("data")), message="获取记录成功"
                )
            return _records_failure(resp, records_meta, stage="dbsheet list records")
        except Exception as e:
            return _make_result(False, error=str(e))

    def get_record(self, file_id: str, sheet_id: int, record_id: str) -> dict:
        """GET /v7/dbsheet/{file_id}/sheets/{sheet_id}/records/{record_id}"""
        try:
            record_meta: dict = {}
            resp = _wrap(
                self._s.get(
                    f"/v7/dbsheet/{path_segment(file_id, name='file_id')}/sheets/{path_segment(sheet_id, name='sheet_id')}/records/{path_segment(record_id, name='record_id')}",
                    response_meta=record_meta,
                )
            )
            if resp.get("code", -1) == 0:
                return _make_result(
                    True, data=_parse_records(resp.get("data")), message="获取记录成功"
                )
            return _records_failure(resp, record_meta, stage="dbsheet get record")
        except Exception as e:
            return _make_result(False, error=str(e))

    def search_records(
        self, file_id: str, sheet_id: int, record_ids: List[str]
    ) -> dict:
        """POST /v7/dbsheet/{file_id}/sheets/{sheet_id}/records/search（按 ID 精确查询）"""
        try:
            search_meta: dict = {}
            resp = _wrap(
                self._s.post(
                    f"/v7/dbsheet/{path_segment(file_id, name='file_id')}/sheets/{path_segment(sheet_id, name='sheet_id')}/records/search",
                    body={"records": list(record_ids)},
                    response_meta=search_meta,
                )
            )
            if resp.get("code", -1) == 0:
                return _make_result(
                    True, data=_parse_records(resp.get("data")), message="检索记录成功"
                )
            return _records_failure(resp, search_meta, stage="dbsheet search records")
        except Exception as e:
            return _make_result(False, error=str(e))

    def create_records(self, file_id: str, sheet_id: int, records: List[dict]) -> dict:
        """POST /v7/dbsheet/{file_id}/sheets/{sheet_id}/records/batch_create
        records 支持直接传字段对象（{"名称":"任务A"}）或 {"fields_value":"..."} 格式，自动转换。
        """
        try:
            items = []
            for r in records:
                if isinstance(r, dict) and "fields_value" in r:
                    items.append(r)
                elif isinstance(r, dict):
                    items.append({"fields_value": json.dumps(r, ensure_ascii=False)})
                else:
                    items.append({"fields_value": str(r)})
            create_meta: dict = {}
            resp = _wrap(
                self._s.post(
                    f"/v7/dbsheet/{path_segment(file_id, name='file_id')}/sheets/{path_segment(sheet_id, name='sheet_id')}/records/batch_create",
                    body={"records": items},
                    response_meta=create_meta,
                )
            )
            if resp.get("code", -1) == 0:
                n = len((resp.get("data") or {}).get("records", []))
                return _make_result(
                    True,
                    data=_parse_records(resp.get("data")),
                    message=f"已创建 {n} 条记录",
                )
            return _records_failure(resp, create_meta, stage="dbsheet create records")
        except Exception as e:
            # 传输异常（连接失败、读响应超时）到这里时，本地的 code 判错分支没
            # 走到，原先只剩异常文本，无法区分“预检失败、未发出写请求”和
            # “写请求已发出、等响应超时”。补上与响应失败一致的阶段名；
            # 异常在现场已带 stage 时保留现场值。
            # 未收到响应时 create_meta 为空，不输出该次请求的 http_status /
            # request_id，也不沿用前一步 schema 查询的值。
            diagnostics = exception_diagnostics(e)
            diagnostics.setdefault("stage", "dbsheet create records")
            return _make_result(False, error=str(e), diagnostics=diagnostics)

    def update_records(self, file_id: str, sheet_id: int, records: List[dict]) -> dict:
        """POST /v7/dbsheet/{file_id}/sheets/{sheet_id}/records/batch_update
        records 格式：[{"id":"记录ID","fields_value":{"字段名":新值}}]
        fields_value 传 dict 或 JSON 字符串均可，自动转换为接口所需的 JSON 字符串格式。
        """
        try:
            items = []
            for r in records:
                if (
                    isinstance(r, dict)
                    and "fields_value" in r
                    and isinstance(r["fields_value"], dict)
                ):
                    r = dict(r)
                    r["fields_value"] = json.dumps(
                        r["fields_value"], ensure_ascii=False
                    )
                items.append(r)
            update_meta: dict = {}
            resp = _wrap(
                self._s.post(
                    f"/v7/dbsheet/{path_segment(file_id, name='file_id')}/sheets/{path_segment(sheet_id, name='sheet_id')}/records/batch_update",
                    body={"records": items},
                    response_meta=update_meta,
                )
            )
            if resp.get("code", -1) == 0:
                n = len((resp.get("data") or {}).get("records", []))
                return _make_result(
                    True,
                    data=_parse_records(resp.get("data")),
                    message=f"已更新 {n} 条记录",
                )
            return _records_failure(resp, update_meta, stage="dbsheet update records")
        except Exception as e:
            return _make_result(False, error=str(e))

    def delete_records(
        self, file_id: str, sheet_id: int, record_ids: List[str]
    ) -> dict:
        """POST /v7/dbsheet/{file_id}/sheets/{sheet_id}/records/batch_delete"""
        try:
            delete_meta: dict = {}
            resp = _wrap(
                self._s.post(
                    f"/v7/dbsheet/{path_segment(file_id, name='file_id')}/sheets/{path_segment(sheet_id, name='sheet_id')}/records/batch_delete",
                    body={"records": list(record_ids)},
                    response_meta=delete_meta,
                )
            )
            if resp.get("code", -1) == 0:
                return _make_result(
                    True,
                    data=_parse_records(resp.get("data")),
                    message=f"已删除 {len(record_ids)} 条记录",
                )
            return _records_failure(resp, delete_meta, stage="dbsheet delete records")
        except Exception as e:
            return _make_result(False, error=str(e))

    def delete_empty_records(self, file_id: str, sheet_id: int) -> dict:
        """删除表中所有空记录（fields 为空或 {}），翻页遍历、每批 50 条删除。
        新建 .dbt 服务端预置约 18 行空记录，建议新建后立即调用。
        """
        try:
            empty_ids: List[str] = []
            page_token: Optional[str] = None
            while True:
                body: dict = {"page_size": 100}
                if page_token:
                    body["page_token"] = page_token
                page_meta: dict = {}
                resp = _wrap(
                    self._s.post(
                        f"/v7/dbsheet/{path_segment(file_id, name='file_id')}/sheets/{path_segment(sheet_id, name='sheet_id')}/records",
                        body=body,
                        response_meta=page_meta,
                    )
                )
                if resp.get("code", -1) != 0:
                    # 诊断取自实际失败的那一次分页请求。
                    return _records_failure(
                        resp, page_meta, stage="dbsheet list records"
                    )
                data = resp.get("data") or {}
                for rec in data.get("records", []):
                    fs = rec.get("fields")
                    if isinstance(fs, str):
                        try:
                            empty = not json.loads(
                                fs
                            )  # 解析失败视为非空（跳过），避免误删
                        except (json.JSONDecodeError, ValueError):
                            empty = False
                    else:
                        empty = not _parse_fields(rec).get("fields")
                    if empty:
                        rid = rec.get("id")
                        if rid:
                            empty_ids.append(rid)
                page_token = data.get("page_token") or ""
                if not page_token:
                    break
            if not empty_ids:
                return _make_result(
                    True,
                    data={"deleted_count": 0, "record_ids": []},
                    message="未发现空记录",
                )
            deleted = 0
            for i in range(0, len(empty_ids), 50):
                chunk = empty_ids[i : i + 50]
                chunk_meta: dict = {}
                r = _wrap(
                    self._s.post(
                        f"/v7/dbsheet/{path_segment(file_id, name='file_id')}/sheets/{path_segment(sheet_id, name='sheet_id')}/records/batch_delete",
                        body={"records": chunk},
                        response_meta=chunk_meta,
                    )
                )
                if r.get("code", -1) != 0:
                    # 诊断取自实际失败的那一批删除请求。
                    return _records_failure(
                        r, chunk_meta, stage="dbsheet delete records"
                    )
                deleted += len(chunk)
            return _make_result(
                True,
                data={"deleted_count": deleted, "record_ids": empty_ids},
                message=f"已删除 {deleted} 条空记录",
            )
        except Exception as e:
            return _make_result(False, error=str(e))

    # ── 数据表管理 ────────────────────────────────────────────────────────────

    def create_sheet(
        self,
        file_id: str,
        name: Optional[str] = None,
        fields: Optional[List[dict]] = None,
        views: Optional[List[dict]] = None,
        position: Optional[dict] = None,
    ) -> dict:
        """POST /v7/dbsheet/{file_id}/sheets/create
        fields 每项：{"name":"字段名","field_type":"MultiLineText/Number/Date/SingleSelect/..."}
        返回 data.sheet（含 id、name）。
        """
        try:
            body: dict = {}
            if name is not None:
                body["name"] = name
            if fields is not None:
                body["fields"] = fields
            # API 强制要求至少传一个视图，否则返回 CoreExecutionFailed
            body["views"] = (
                views
                if views is not None
                else [{"name": "表格视图", "view_type": "Grid"}]
            )
            if position is not None:
                body["position"] = position
            sheet_meta: dict = {}
            resp = _wrap(
                self._s.post(
                    f"/v7/dbsheet/{path_segment(file_id, name='file_id')}/sheets/create",
                    body=body,
                    response_meta=sheet_meta,
                )
            )
            if resp.get("code", -1) == 0:
                sheet = (resp.get("data") or {}).get("sheet", {})
                return _make_result(
                    True,
                    data=resp.get("data"),
                    message=f"已创建数据表：{sheet.get('name', '')}",
                )
            return _records_failure(resp, sheet_meta, stage="dbsheet create sheet")
        except Exception as e:
            return _make_result(False, error=str(e))

    def update_sheet(self, file_id: str, sheet_id: int, name: str) -> dict:
        """POST /v7/dbsheet/{file_id}/sheets/{sheet_id}/update"""
        try:
            create_meta: dict = {}
            return _ok(
                _wrap(
                    self._s.post(
                        f"/v7/dbsheet/{path_segment(file_id, name='file_id')}/sheets/{path_segment(sheet_id, name='sheet_id')}/update",
                        body={"name": name},
                        response_meta=create_meta,
                    )
                ),
                f"数据表名已更新为：{name}",
                stage="dbsheet sheet update",
                response_meta=create_meta,
            )
        except Exception as e:
            return _make_result(False, error=str(e))

    def delete_sheet(self, file_id: str, sheet_id: int) -> dict:
        """POST /v7/dbsheet/{file_id}/sheets/{sheet_id}/delete"""
        try:
            del_sheet_meta: dict = {}
            resp = _wrap(
                self._s.post(
                    f"/v7/dbsheet/{path_segment(file_id, name='file_id')}/sheets/{path_segment(sheet_id, name='sheet_id')}/delete",
                    response_meta=del_sheet_meta,
                )
            )
            if resp.get("code", -1) == 0:
                return _make_result(True, message=f"数据表 {sheet_id} 已删除")
            return _records_failure(resp, del_sheet_meta, stage="dbsheet delete sheet")
        except Exception as e:
            return _make_result(False, error=str(e))

    # ── 视图管理 ──────────────────────────────────────────────────────────────

    def create_view(
        self,
        file_id: str,
        sheet_id: int,
        name: Optional[str] = None,
        view_type: str = "Grid",
    ) -> dict:
        """POST /v7/dbsheet/{file_id}/sheets/{sheet_id}/views
        view_type：Grid/Kanban/Gallery/Form/Gantt/Query/Calendar。
        返回 data.view（含 id/name/view_type）。
        """
        try:
            body: dict = {"view_type": view_type}
            if name is not None:
                body["name"] = name
            view_meta: dict = {}
            return _ok(
                _wrap(
                    self._s.post(
                        f"/v7/dbsheet/{path_segment(file_id, name='file_id')}/sheets/{path_segment(sheet_id, name='sheet_id')}/views",
                        body=body,
                        response_meta=view_meta,
                    )
                ),
                "视图创建成功",
                stage="dbsheet view create",
                response_meta=view_meta,
            )
        except Exception as e:
            return _make_result(False, error=str(e))

    def delete_view(self, file_id: str, sheet_id: int, view_id: str) -> dict:
        """POST kdocs core/execute，command: http.db.deleteView
        删除指定视图。
        返回 data.view（通常含被删除视图 id）。
        """
        try:
            result = self._kdocs_execute(
                file_id,
                "http.db.deleteView",
                {"sheetId": sheet_id, "id": view_id},
            )
            if not result["success"]:
                return result
            return _make_result(
                True,
                data={
                    "view": (result.get("data") or {}).get("view") or {"id": view_id}
                },
                message=f"视图 {view_id} 已删除",
            )
        except Exception as e:
            return _make_result(False, error=str(e))

    def update_view(
        self,
        file_id: str,
        sheet_id: int,
        view_id: str,
        name: Optional[str] = None,
        prefer_id: bool = False,
        order_fields: Optional[List[str]] = None,
        fields_attribute: Optional[List[dict]] = None,
        height: Optional[int] = None,
        widths: Optional[List[dict]] = None,
        cover_field: Optional[str] = None,
        begin_field: Optional[str] = None,
        end_field: Optional[str] = None,
    ) -> dict:
        """POST kdocs core/execute，command: http.db.updateView
        更新视图属性（重命名、字段顺序、隐藏、宽高等）。

        参数说明：
          order_fields     : 字段名列表（非字段ID），需与表中所有字段一一对应
          fields_attribute : [{"field": "字段名", "hidden": True}] 控制显隐
          height           : Grid 视图记录行高
          widths           : [{"field": "字段名", "width": 1600}] Grid 字段列宽
          cover_field      : Kanban/Gallery 封面字段名
          begin_field      : Gantt 起始字段名
          end_field        : Gantt 结束字段名
          prefer_id        : True 时用字段 id 标识字段与选项，默认 False 用字段名

        返回 data.view（含 id/name/type）。
        """
        try:
            param: dict = {"sheetId": sheet_id, "id": view_id}
            if prefer_id:
                param["preferId"] = True
            if name is not None:
                param["name"] = name
            if order_fields is not None:
                param["orderFields"] = order_fields
            if fields_attribute is not None:
                param["fieldsAttribute"] = fields_attribute
            if height is not None:
                param["height"] = height
            if widths is not None:
                param["widths"] = widths
            if cover_field is not None:
                param["coverField"] = cover_field
            if begin_field is not None:
                param["beginField"] = begin_field
            if end_field is not None:
                param["endField"] = end_field
            result = self._kdocs_execute(file_id, "http.db.updateView", param)
            if not result["success"]:
                return result
            return _make_result(
                True,
                data={
                    "view": (result.get("data") or {}).get("view") or {"id": view_id}
                },
                message=f"视图 {view_id} 已更新",
            )
        except Exception as e:
            return _make_result(False, error=str(e))


    def get_view(self, file_id: str, sheet_id: int, view_id: str) -> dict:
        """GET /v7/dbsheet/{file_id}/sheets/{sheet_id}/views/{view_id}
        获取单个视图详情，含 field_order（列顺序）、sort、group、filter 等配置。

        返回 data.view / data.view_config / data.fields 及归一化视图：
          - view.type 取 type 或 view_type（两字段在服务端响应中可能出现）
          - sort/filter/group 来自 view_config，列表形式（无则为 []）
          - fields_attribute 由 view_config.field_order + fields(隐藏项) 推导
        5xx（如 InternalServerError）会把 HTTP status 与响应正文回显到 error，
        便于定位是服务端不确定错误还是参数问题。
        """
        try:
            view_meta: dict = {}
            return _ok(
                _wrap(
                    _normalize_view_detail(
                        self._s.get(
                            f"/v7/dbsheet/{path_segment(file_id, name='file_id')}/sheets/{path_segment(sheet_id, name='sheet_id')}/views/{path_segment(view_id, name='view_id')}",
                            response_meta=view_meta,
                        )
                    )
                ),
                "获取视图成功",
                stage="dbsheet view detail",
                response_meta=view_meta,
            )
        except Exception as e:
            return _make_result(False, error=str(e))

    def get_form_meta(self, file_id: str, sheet_id: int, view_id: str) -> dict:
        """GET /v7/dbsheet/{file_id}/sheets/{sheet_id}/forms/{view_id}/meta"""
        try:
            form_meta: dict = {}
            return _ok(
                _wrap(
                    self._s.get(
                        f"/v7/dbsheet/{path_segment(file_id, name='file_id')}/sheets/{path_segment(sheet_id, name='sheet_id')}/forms/{path_segment(view_id, name='view_id')}/meta",
                        response_meta=form_meta,
                    )
                ),
                "获取表单元数据成功",
                stage="dbsheet form meta",
                response_meta=form_meta,
            )
        except Exception as e:
            return _make_result(False, error=str(e))

    def update_form_meta(
        self,
        file_id: str,
        sheet_id: int,
        view_id: str,
        name: Optional[str] = None,
        description: Optional[str] = None,
    ) -> dict:
        """POST /v7/dbsheet/{file_id}/sheets/{sheet_id}/forms/{view_id}/meta"""
        try:
            body: dict = {}
            if name is not None:
                body["name"] = name
            if description is not None:
                body["description"] = description
            if not body:
                return _make_result(False, error="请至少提供 name 或 description")
            form_meta: dict = {}
            return _ok(
                _wrap(
                    self._s.post(
                        f"/v7/dbsheet/{path_segment(file_id, name='file_id')}/sheets/{path_segment(sheet_id, name='sheet_id')}/forms/{path_segment(view_id, name='view_id')}/meta",
                        body=body,
                        response_meta=form_meta,
                    )
                ),
                "表单元数据已更新",
                stage="dbsheet form meta",
                response_meta=form_meta,
            )
        except Exception as e:
            return _make_result(False, error=str(e))


# ── 模块级 API（对外仅暴露函数，内部单例）─────────────────────────

_client: Optional[_DbSheetClient] = None


def _get_client() -> _DbSheetClient:
    global _client
    if _client is None:
        _client = _DbSheetClient()
    return _client


def create_file(file_name: str, folder_id: Optional[str] = None, location: Optional[str] = None) -> dict:
    return _get_client().create_file(file_name, folder_id=folder_id, location=location)


def get_schema(file_id: str) -> dict:
    return _get_client().get_schema(file_id)


def create_fields(file_id: str, sheet_id: int, fields: List[dict]) -> dict:
    return _get_client().create_fields(file_id, sheet_id, fields)


def delete_fields(file_id: str, sheet_id: int, field_ids: List[str]) -> dict:
    return _get_client().delete_fields(file_id, sheet_id, field_ids)


def update_fields(
    file_id: str,
    sheet_id: int,
    fields: List[dict],
    omit_failure: bool = False,
) -> dict:
    return _get_client().update_fields(
        file_id, sheet_id, fields, omit_failure=omit_failure
    )


def list_records(
    file_id: str,
    sheet_id: int,
    page_size: Optional[int] = None,
    page_token: Optional[str] = None,
    filter_body: Optional[dict] = None,
    view_id: Optional[str] = None,
    fields: Optional[List[str]] = None,
    max_records: Optional[int] = None,
    text_value: Optional[str] = None,
) -> dict:
    return _get_client().list_records(
        file_id,
        sheet_id,
        page_size=page_size,
        page_token=page_token,
        filter_body=filter_body,
        view_id=view_id,
        fields=fields,
        max_records=max_records,
        text_value=text_value,
    )


def get_record(file_id: str, sheet_id: int, record_id: str) -> dict:
    return _get_client().get_record(file_id, sheet_id, record_id)


def search_records(file_id: str, sheet_id: int, record_ids: List[str]) -> dict:
    return _get_client().search_records(file_id, sheet_id, record_ids)


def create_records(file_id: str, sheet_id: int, records: List[dict]) -> dict:
    return _get_client().create_records(file_id, sheet_id, records)


def update_records(file_id: str, sheet_id: int, records: List[dict]) -> dict:
    return _get_client().update_records(file_id, sheet_id, records)


def delete_records(file_id: str, sheet_id: int, record_ids: List[str]) -> dict:
    return _get_client().delete_records(file_id, sheet_id, record_ids)


def delete_empty_records(file_id: str, sheet_id: int) -> dict:
    return _get_client().delete_empty_records(file_id, sheet_id)


def create_sheet(
    file_id: str,
    name: Optional[str] = None,
    fields: Optional[List[dict]] = None,
    views: Optional[List[dict]] = None,
    position: Optional[dict] = None,
) -> dict:
    return _get_client().create_sheet(
        file_id, name=name, fields=fields, views=views, position=position
    )


def update_sheet(file_id: str, sheet_id: int, name: str) -> dict:
    return _get_client().update_sheet(file_id, sheet_id, name)


def delete_sheet(file_id: str, sheet_id: int) -> dict:
    return _get_client().delete_sheet(file_id, sheet_id)


def create_view(
    file_id: str,
    sheet_id: int,
    name: Optional[str] = None,
    view_type: str = "Grid",
) -> dict:
    return _get_client().create_view(file_id, sheet_id, name=name, view_type=view_type)


def delete_view(file_id: str, sheet_id: int, view_id: str) -> dict:
    return _get_client().delete_view(file_id, sheet_id, view_id)


def update_view(
    file_id: str,
    sheet_id: int,
    view_id: str,
    name: Optional[str] = None,
    prefer_id: bool = False,
    order_fields: Optional[List[str]] = None,
    fields_attribute: Optional[List[dict]] = None,
    height: Optional[int] = None,
    widths: Optional[List[dict]] = None,
    cover_field: Optional[str] = None,
    begin_field: Optional[str] = None,
    end_field: Optional[str] = None,
) -> dict:
    return _get_client().update_view(
        file_id,
        sheet_id,
        view_id,
        name=name,
        prefer_id=prefer_id,
        order_fields=order_fields,
        fields_attribute=fields_attribute,
        height=height,
        widths=widths,
        cover_field=cover_field,
        begin_field=begin_field,
        end_field=end_field,
    )


def get_view(file_id: str, sheet_id: int, view_id: str) -> dict:
    return _get_client().get_view(file_id, sheet_id, view_id)


def get_form_meta(file_id: str, sheet_id: int, view_id: str) -> dict:
    return _get_client().get_form_meta(file_id, sheet_id, view_id)


def update_form_meta(
    file_id: str,
    sheet_id: int,
    view_id: str,
    name: Optional[str] = None,
    description: Optional[str] = None,
) -> dict:
    return _get_client().update_form_meta(
        file_id, sheet_id, view_id, name=name, description=description
    )


__all__ = [
    "create_file",
    "get_schema",
    "create_fields",
    "delete_fields",
    "update_fields",
    "list_records",
    "get_record",
    "search_records",
    "create_records",
    "update_records",
    "delete_records",
    "delete_empty_records",
    "create_sheet",
    "update_sheet",
    "delete_sheet",
    "create_view",
    "delete_view",
    "update_view",
    "get_view",
    "get_form_meta",
    "update_form_meta",
]
