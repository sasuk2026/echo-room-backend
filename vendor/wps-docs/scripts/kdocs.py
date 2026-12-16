"""
kdocs.py

WPS 365 V7 API 封装模块，提供 Drive（云文档）能力。
认证通过环境变量注入，无需额外配置。

用法示例：
    import kdocs

    result = kdocs.download_file(file_id="xxx", save_dir="/tmp")


"""

import hashlib
import inspect
import json
import logging
import os
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import requests

from wps_http import (
    BaseClient,
    path_segment,
    request_id_from_headers,
    _resolve_v5_base,
    _primary_workspace,
    resolve_workspace_path,
    safe_join_dir,
    safe_local_filename,
)
from wps_diagnostics import (
    UpstreamRuntimeError,
    UpstreamValueError,
    failure_diagnostics,
    v7_metadata_error_type,
    storage_error_code,
    attach_diagnostics,
    exception_diagnostics,
)


SESSION_DOC_LOCATION = "应用/WPS灵犀"
# 账号未配置时的默认存储路径（PRD 4.1）。
# 注意：比 SESSION_DOC_LOCATION 少一层「应用」——PRD V1.2 调整了默认路径，
# 旧版本产物仍在「应用/WPS灵犀」下，新版本写入「WPS灵犀」。
_DEFAULT_CLOUD_OUTPUT_PATH = "我的云文档/WPS灵犀"
_LINGXI_API_BASE_URL = "https://lingxi.wps.cn"
_SESSION_TITLE_PLACEHOLDERS = frozenset({"", "新任务", "未命名对话", "未命名任务", "未命名会话", "新对话"})
_V7_FILE_NOT_FOUND_CODE = 400000004
_V7_FOLDER_NOT_FOUND_CODES = (400008009, "400008009")

# 个人「我的云文档」：公网 source=special，私网 source=private
_CLOUD_DOC_SOURCES = ("special", "private")
# 仅支持「我的云文档」。刻意移除「我的企业文档」——
# _pick_drive_id 先按 source 匹配、再按名字兜底，企业账号下可能落到企业盘，
# 导致产物进错空间。PRD 4.1 明确只支持个人空间，找不到时应当报错。
_CLOUD_DOC_NAMES = frozenset({"我的云文档"})


# ──────────────────────────────────────────────────────────────────────────────
# 时间工具
# ──────────────────────────────────────────────────────────────────────────────

_TIME_FIELDS = frozenset(
    (
        "ctime",
        "mtime",
        "create_time",
        "update_time",
        "start_time",
        "end_time",
        "regtime",
    )
)


def _ts_to_iso(ts: Any) -> Optional[str]:
    """秒级或毫秒级时间戳 → UTC ISO 8601 字符串。"""
    if ts is None:
        return None
    try:
        t = int(ts)
    except (TypeError, ValueError):
        return None
    if t <= 0:
        return None
    if t > 1e12:
        t = t / 1000.0
    dt = datetime.fromtimestamp(t, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_to_ts(iso: Optional[str]) -> Optional[int]:
    """ISO 8601 字符串 → 秒级时间戳，无时区按 UTC 处理。"""
    if not iso or not isinstance(iso, str):
        return None
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except (ValueError, TypeError):
        return None


def _format_time_china(iso_time: str) -> str:
    """
    将 UTC ISO 8601 时间转换为中国时区（UTC+8）的可读格式。

    Args:
        iso_time: UTC ISO 8601 时间字符串，如 "2026-03-12T13:39:57Z"

    Returns:
        中国时区时间字符串，如 "2026-03-12 21:39:57"
    """
    if not iso_time:
        return ""

    try:
        # 解析 UTC 时间
        dt = datetime.fromisoformat(iso_time.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)

        china_tz = timezone(timedelta(hours=8))
        dt_china = dt.astimezone(china_tz)

        # 格式化为易读格式
        return dt_china.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return iso_time  # 如果转换失败，返回原始字符串


def _normalize_times(data: Any) -> Any:
    """递归将响应中已知时间字段由时间戳转为 ISO 8601。"""
    if isinstance(data, dict):
        for k, v in list(data.items()):
            if k in _TIME_FIELDS and v is not None:
                try:
                    data[k] = _ts_to_iso(v)
                except Exception:
                    pass
            else:
                data[k] = _normalize_times(v)
    elif isinstance(data, list):
        for i, item in enumerate(data):
            data[i] = _normalize_times(item)
    return data


def _wrap(resp: Any) -> dict:
    """统一响应结构，对 data 字段做时间字段转换。"""
    if not isinstance(resp, dict):
        return {}
    out = dict(resp)
    if out.get("data") is not None:
        out["data"] = _normalize_times(out["data"])
    return out


def _format_size(size_bytes: int) -> str:
    """
    格式化文件大小为人类可读的格式。

    Args:
        size_bytes: 文件大小（字节）

    Returns:
        格式化后的字符串，如 "1.23 MB", "456.78 KB", "123 B"
    """
    if size_bytes < 0:
        return "0 B"

    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        size_kb = size_bytes / 1024
        return f"{size_kb:.2f} KB"
    elif size_bytes < 1024 * 1024 * 1024:
        size_mb = size_bytes / (1024 * 1024)
        return f"{size_mb:.2f} MB"
    else:
        size_gb = size_bytes / (1024 * 1024 * 1024)
        return f"{size_gb:.2f} GB"


def _encode_query_value(s: str) -> str:
    """对 query 参数值做最小化编码：只转义会破坏 URL 结构的 ASCII 特殊字符，保留中文等非 ASCII 字符可读性。"""
    _must_encode = set(' \t\n\r&=?#%+;,<>[]{}|\\^`"\'')
    return "".join(
        urllib.parse.quote(c, safe="") if (c.isascii() and c in _must_encode) else c
        for c in s
    )


def _append_link_params(url: str, file_name: str) -> str:
    """在云文档 URL 后拼接 lingxi_file_name query 参数。"""
    if not url or not file_name:
        return url
    sep = "&" if "?" in url else "?"
    return url + sep + f"lingxi_file_name={_encode_query_value(file_name)}"


def _make_result(
    success: bool,
    data: Any = None,
    message: str = "",
    error: str = "",
    *,
    diagnostics: Optional[dict] = None,
) -> dict:
    """
    创建统一的返回结果格式。
    空值字段将被移除，只返回有实际内容的字段。

    Args:
        success: 是否成功
        data: 返回的数据
        message: 成功消息
        error: 错误消息
        diagnostics: 失败诊断字段（stage / http_status / 上游原始值等），可选

    Returns:
        {
            "success": bool,
            "data": Any (如果不为 None),
            "message": str (如果不为空),
            "error": str (如果不为空),
            ...diagnostics (只包含有值的项)
        }
    """
    result = {"success": success}

    # 只添加非空值
    if data is not None:
        result["data"] = data
    if message:
        result["message"] = message
    if error:
        result["error"] = error

    return attach_diagnostics(result, diagnostics)


def _extract_data(resp: dict, error_prefix: str = "操作失败") -> dict:
    """
    从 API 响应中提取数据，返回友好的结果格式。

    Args:
        resp: API 原始响应 {code, msg, data}
        error_prefix: 错误消息前缀

    Returns:
        友好的结果格式
    """
    if not isinstance(resp, dict):
        return _make_result(False, error=f"{error_prefix}: 无效响应")

    code = resp.get("code", -1)
    if code == 0:
        return _make_result(True, data=resp.get("data"), message="操作成功")
    else:
        error_msg = resp.get("msg", "未知错误")
        return _make_result(False, error=f"{error_prefix}: {error_msg}")


def _pick_drive_id(items: Any, *, sources: tuple[str, ...], names: frozenset[str]) -> Optional[str]:
    """
    从盘列表中选取目标盘。

    匹配顺序：**先名称、后 source**。

    反过来的话，企业账号下 `sources=special` 可能返回「我的企业文档」，
    导致产物进错空间。名称是语义最明确的依据，优先使用；
    source 只作为兜底（兼容名称本地化的情况）。
    """
    if not isinstance(items, list):
        return None
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("name") in names:
            did = item.get("id")
            if did:
                return str(did)
    source_set = set(sources)
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("source") in source_set:
            did = item.get("id")
            if did:
                return str(did)
    return None


def _list_user_drive_items(
    get_drives, source: str, *, response_meta: Optional[dict] = None
) -> tuple[list, Optional[str], dict]:
    """列出指定 source 的个人盘。

    返回 (items, api_error, resp)。resp 是本次原始响应，失败时交给调用方
    原样提取诊断字段（不要在这里重造占位体，否则 upstream_code 会变成 -1）。

    response_meta 由调用方提供，用于接收本次请求的实测状态与请求 ID，
    使「两次探测均失败」的出口也能带上传输层事实。
    """
    params = {"allotee_type": "user", "page_size": 10, "sources": source}
    if _accepts_response_meta(get_drives):
        resp = get_drives(params, response_meta=response_meta)
    else:
        # 旧回调只接受 params 一个参数，不能传关键字，也不能丢失传输事实。
        resp = get_drives(params)
    resp = resp if isinstance(resp, dict) else {}
    if resp.get("code") != 0:
        msg = resp.get("msg") or "获取云盘列表失败"
        return [], str(msg), resp
    items = (resp.get("data") or {}).get("items") or []
    return (items if isinstance(items, list) else []), None, resp


def _accepts_response_meta(get_drives) -> bool:
    """回调是否接受 response_meta 关键字。

    本函数只兼容旧调用方式，不改变 ``*args/**kwargs`` 形式的回调：
    它们本就接受关键字，能拿到诊断。
    """
    try:
        params = inspect.signature(get_drives).parameters
    except (TypeError, ValueError):
        # 内置函数或 C 扩展拿不到签名，按能接受关键字处理（保持原行为）。
        return True
    for param in params.values():
        if param.kind is param.VAR_KEYWORD:
            return True
    return "response_meta" in params


def resolve_user_drive_id(get_drives, drive_id: str) -> str:
    """按公私网 source 探测个人盘 ID。drive_id 为 private 时解析「我的云文档」。"""
    if drive_id != "private":
        raise ValueError(f"未找到云盘: {drive_id}")
    last_api_error: Optional[str] = None
    # 保留最后一次失败响应与其传输元数据：两次探测都失败时，
    # 只回一句「请登录」会丢掉实测状态、请求 ID、业务码与 hint。
    last_failed: Optional[tuple[dict, dict]] = None
    saw_success = False
    for source in _CLOUD_DOC_SOURCES:
        meta: dict = {}
        items, api_error, resp = _list_user_drive_items(
            get_drives, source, response_meta=meta
        )
        if api_error:
            last_api_error = api_error
            last_failed = (resp, meta)
            continue
        saw_success = True
        did = _pick_drive_id(items, sources=_CLOUD_DOC_SOURCES, names=_CLOUD_DOC_NAMES)
        if did:
            return did
    if not saw_success and last_api_error:
        # 结构与 _list_user_drive_items 的失败分支一致，交给共享提取器补诊断。
        resp, meta = last_failed or ({}, {})
        diagnostics, detail = failure_diagnostics(
            resp, response_meta=meta, stage="v7 drives precheck"
        )
        raise UpstreamValueError(
            detail or last_api_error, diagnostics
        )
    raise ValueError(f"未找到云盘: {drive_id}")


# ──────────────────────────────────────────────────────────────────────────────
# WpsClient
# ──────────────────────────────────────────────────────────────────────────────


class WpsClient(BaseClient):
    """
    WPS 365 V7 API 统一客户端。
    HTTP 请求层由内部 WpsSession 对象统一管理，Cookie / Header 集中注入。

    能力：
      Drive（云文档）：下载文件、上传文件、获取文件内容详情
    """

    _instance: Optional["WpsClient"] = None

    def __new__(cls, base_url: Optional[str] = None):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    # v5 接口 base（纯数字 ID 文件）
    _V5_BASE = "https://365.kdocs.cn/3rd/drive"
    # v7 接口 base（非纯数字 ID 文件，默认）
    _V7_BASE = "https://api.wps.cn"

    def __init__(self, base_url: Optional[str] = None):
        if hasattr(self, "_session"):
            return
        super().__init__(base_url)
        self._session = self._s
        self._v7_base = self._v7
        self._v5_base = _resolve_v5_base()

    # ──────────────────────────────────────────────────────────────────────────
    # Drive：云文档
    # ──────────────────────────────────────────────────────────────────────────

    def _extract_file_info(self, meta: dict, file_id: str, drive_id: str) -> dict:
        """
        从 API 返回的元数据中提取关键文件信息，返回统一格式的字典。

        `file_id` 优先取元数据里的真实 ID（v5 路径由 `_find_meta_v5` 从
        fileinfo 取出），入参仅作兜底。
        """
        size_bytes = meta.get("size", 0)
        name = meta.get("name", "")
        resolved_id = str(meta.get("file_id") or file_id)
        file_info = {
            "file_id": resolved_id,
            "drive_id": drive_id or meta.get("drive_id", ""),
            "name": name,
            "link_url": _append_link_params(meta.get("link_url", ""), name),
            "size": _format_size(size_bytes),
            "ctime": meta.get("ctime", ""),
        }
        # 入参与真实 ID 不同时保留原值，便于调用方重新定位。
        if resolved_id != file_id:
            file_info["requested_file_id"] = file_id

        # 提取创建者信息
        created_by = meta.get("created_by", {})
        if created_by:
            file_info["created_by"] = {
                "id": created_by.get("id", ""),
                "name": created_by.get("name", ""),
            }

        return file_info

    def _resolve_drive_id(self, drive_id: str) -> str:
        """将 private 解析为「我的云文档」drive_id；已是 ID 则原样返回。"""
        if drive_id != "private":
            return drive_id

        def get_drives(params: dict, *, response_meta: Optional[dict] = None) -> dict:
            return self._session.get(
                f"{self._v7_base}/v7/drives",
                params=params,
                response_meta=response_meta,
            )

        return resolve_user_drive_id(get_drives, drive_id)

    def _resolve_folder_drive_id(self, folder_id: str, *, stage: Optional[str] = None) -> str:
        """folder_id 为 "0" 时解析私人云盘；否则查文件夹 meta。"""
        if folder_id == "0":
            return self._resolve_drive_id("private")
        # 目标文件夹与源文件都查 /meta，失败时靠 stage 区分。
        did, _ = self._find_meta_v7(folder_id, stage=stage or "v7 folder meta")
        if not did:
            raise ValueError("无法自动获取 drive_id")
        return did

    def create_folder(self, folder_name: str, parent_id: str = "0", drive_id: Optional[str] = None) -> dict:
        """
        在云端创建文件夹。

        folder_name: 文件夹名称。
        parent_id: 父文件夹 ID，默认 "0" 表示根目录。
        drive_id: 云盘 ID，不传时使用私人云盘。
        """
        try:
            did = drive_id or self._resolve_drive_id("private")
            resp = _wrap(
                self._session.post(
                    f"{self._v7_base}/v7/drives/{path_segment(did, name='drive_id')}/files/{path_segment(parent_id, name='parent_id')}/create",
                    {"name": folder_name, "file_type": "folder"},
                )
            )
            if resp.get("code") != 0:
                return _make_result(False, error=f"创建文件夹失败: {resp.get('msg', '未知错误')}")
            raw = resp.get("data") or {}
            folder_id = str(raw.get("id") or "")
            if not folder_id:
                return _make_result(False, error="创建文件夹成功但未返回 id")
            return _make_result(True, data=folder_id, message=f"文件夹「{folder_name}」创建成功，file_id: {folder_id}")
        except Exception as e:
            return _make_result(False, error=f"创建文件夹失败: {str(e)}")

    def find_folder_by_path(self, folder_path: str, drive_id: Optional[str] = None) -> str:
        """
        按名称或路径查找文件夹，返回其 file_id。

        folder_path:
          - 单层名称，如 "lingxiClaw" → 在根目录下查找该名称的文件夹
          - 多层路径（用"/"分隔），如 "工作/项目A" → 从根目录逐层查找

        drive_id 不传时自动使用私人云盘。
        找不到时抛出 ValueError。
        """
        did = drive_id or self._resolve_drive_id("private")
        parts = [p.strip() for p in folder_path.split("/") if p.strip()]
        if not parts:
            raise ValueError("folder_path 不能为空")

        current_id = "0"
        for part in parts:
            found = None
            page_token = None
            while True:
                params: dict = {"page_size": 500, "filter_type": "folder"}
                if page_token:
                    params["page_token"] = page_token
                resp = _wrap(
                    self._session.get(
                        f"{self._v7_base}/v7/drives/{path_segment(did, name='drive_id')}/files/{path_segment(current_id, name='current_id')}/children",
                        params=params,
                    )
                )
                if resp.get("code") != 0:
                    raise ValueError(f"查询文件夹失败: {resp.get('msg', '未知错误')}")
                data = resp.get("data") or {}
                for item in data.get("items") or []:
                    if item.get("name") == part and item.get("type") == "folder":
                        found = item["id"]
                        break
                if found:
                    break
                page_token = data.get("next_page_token")
                if not page_token:
                    break

            if not found:
                raise ValueError(
                    f"未找到文件夹「{part}」（路径: {folder_path}）。"
                )
            current_id = found

        return current_id

    def _ensure_folder_by_path(self, folder_path: str, drive_id: Optional[str] = None) -> str:
        """
        内部接口：按路径查找文件夹，缺失的中间层级静默创建，返回最终 folder_id。
        仅供当前会话默认目录的创建和恢复调用。

        folder_path: 多层路径（用"/"分隔），如 "应用/WPS灵犀/session-id"
        drive_id 不传时使用私人云盘。
        """
        did = drive_id or self._resolve_drive_id("private")
        parts = [p.strip() for p in folder_path.split("/") if p.strip()]
        if not parts:
            raise ValueError("folder_path 不能为空")

        current_id = "0"
        for part in parts:
            found = None
            page_token = None
            while True:
                params: dict = {"page_size": 500, "filter_type": "folder"}
                if page_token:
                    params["page_token"] = page_token
                resp = _wrap(
                    self._session.get(
                        f"{self._v7_base}/v7/drives/{path_segment(did, name='drive_id')}/files/{path_segment(current_id, name='current_id')}/children",
                        params=params,
                    )
                )
                if resp.get("code") != 0:
                    raise ValueError(f"查询文件夹失败: {resp.get('msg', '未知错误')}")
                data = resp.get("data") or {}
                for item in data.get("items") or []:
                    if item.get("name") == part and item.get("type") == "folder":
                        found = item["id"]
                        break
                if found:
                    break
                page_token = data.get("next_page_token")
                if not page_token:
                    break

            if not found:
                create_resp = self.create_folder(part, parent_id=current_id, drive_id=did)
                if not create_resp.get("success"):
                    raise ValueError(
                        create_resp.get("error")
                        or f"创建文件夹「{part}」失败（路径: {folder_path}）"
                    )
                found = create_resp["data"]
            current_id = found

        return current_id

    def _resolve_target_folder(self, folder_id: Optional[str] = None, location: Optional[str] = None) -> str:
        """
        解析创建/上传目标文件夹 ID。

        优先级：
          1. folder_id 非空（含 "0" 表示根目录）→ 直接使用
          2. location → find_folder_by_path（仅查找，不存在则抛 ValueError）
          3. 以上均未指定 → 解析当前会话的默认目录
        """
        if folder_id is not None and folder_id != "":
            return str(folder_id)
        if location:
            return self.find_folder_by_path(location)
        return self._resolve_session_target_folder()

    @staticmethod
    def _lingxi_api_url(path: str) -> str:
        url = f"{_LINGXI_API_BASE_URL}{path}"
        region = os.environ.get("CC_REGION", "").strip()
        if not region or region.lower() == "prod":
            return url
        query = urllib.parse.urlencode({"x_cc_region": region})
        return f"{url}?{query}"

    def _session_api_url(self, session_id: str, suffix: str) -> str:
        return self._lingxi_api_url(
            "/api/aioffice/v1/sessions/"
            f"{path_segment(session_id, name='session_id')}{suffix}"
        )

    @staticmethod
    def _session_api_succeeded(response: dict) -> bool:
        if not isinstance(response, dict):
            return False
        if "code" in response:
            return response.get("code") == 0
        return response.get("result") == "ok" or response.get("v7code") == 0

    @staticmethod
    def _require_session_api_data(response: dict, operation: str) -> dict:
        if not WpsClient._session_api_succeeded(response):
            message = response.get("msg") or response.get("hint") or "未知错误"
            raise ValueError(f"{operation}失败: {message}")
        data = response.get("data")
        if not isinstance(data, dict):
            raise ValueError(f"{operation}失败: 响应 data 非对象")
        return data

    # deprecated: 新链路无状态，不再读写会话绑定。
    # 保留以兼容可能的外部引用，后续版本删除。
    def _get_session_drive_folder(self, session_id: str) -> Optional[str]:
        data = self._require_session_api_data(
            self._session.get(self._session_api_url(session_id, "/drive_folder")),
            "查询会话云盘目录",
        )
        if not data.get("bound"):
            return None
        folder_id = str(data.get("folder_id") or "").strip()
        if not folder_id:
            raise ValueError("查询会话云盘目录失败: 已绑定目录缺少 folder_id")
        return folder_id

    # deprecated: 见 _get_session_drive_folder。
    def _put_session_drive_folder(self, session_id: str, folder_id: str) -> None:
        data = self._require_session_api_data(
            self._session.put(
                self._session_api_url(session_id, "/drive_folder"),
                {"folder_id": folder_id},
            ),
            "绑定会话云盘目录",
        )
        if not data.get("bound") or str(data.get("folder_id") or "").strip() != folder_id:
            raise ValueError("绑定会话云盘目录失败: 服务端未返回写入的 folder_id")

    def _get_session_title(self, session_id: str) -> str:
        data = self._require_session_api_data(
            self._session.get(self._session_api_url(session_id, "/title")),
            "读取会话标题",
        )
        return str(data.get("title") or "").strip()

    @staticmethod
    def _session_folder_name(title: str, session_id: str) -> str:
        title = title.strip()
        if title in _SESSION_TITLE_PLACEHOLDERS:
            return session_id
        return title or session_id

    def _wait_for_session_folder_name(self, session_id: str) -> str:
        for delay in (0, 1, 2, 3):
            if delay:
                time.sleep(delay)
            folder_name = self._session_folder_name(self._get_session_title(session_id), session_id)
            if folder_name != session_id:
                return folder_name
        return session_id

    # deprecated: 见 _get_session_drive_folder。
    def _create_session_folder(self, folder_name: str, session_id: str) -> str:
        if folder_name == session_id:
            return self._ensure_folder_by_path(f"{SESSION_DOC_LOCATION}/{session_id}")

        parent_id = self._ensure_folder_by_path(SESSION_DOC_LOCATION)
        result = self.create_folder(folder_name, parent_id=parent_id)
        if not result.get("success"):
            raise ValueError(result.get("error") or f"创建会话目录「{folder_name}」失败")
        folder_id = str(result.get("data") or "").strip()
        if not folder_id:
            raise ValueError(f"创建会话目录「{folder_name}」失败: 未返回 folder_id")
        return folder_id

    # deprecated: 见 _get_session_drive_folder。
    def _resolve_bound_session_folder(self, folder_id: str, session_id: str) -> str:
        try:
            self._resolve_folder_drive_id(folder_id)
        except FileNotFoundError:
            return self._ensure_folder_by_path(f"{SESSION_DOC_LOCATION}/{session_id}")
        return folder_id

    def _get_cloud_output_location(self) -> tuple[str, str]:
        """
        查询账号配置的云端存储路径。

        返回 (path, folder_id)。folder_id 可能为空（从未实际使用过）。

        发布约束：服务端必须先于 skill 上线本接口（先发服务端、再发 skill）。
        服务端回滚时需同步回滚 skill，否则这里会报错——刻意不做静默降级，
        避免产物落到非预期目录。
        """
        url = self._lingxi_api_url("/api/public/v1/cloud_output_location")
        try:
            resp = self._session.get(url)
        except Exception as exc:
            raise ValueError(f"查询云端存储位置失败: {exc}") from exc

        data = self._require_session_api_data(resp, "查询云端存储位置")
        path = str(data.get("path") or "").strip()
        folder_id = str(data.get("folder_id") or "").strip()
        if not path:
            return _DEFAULT_CLOUD_OUTPUT_PATH, ""
        return path, folder_id

    def _repair_cloud_output_folder_id(self, path: str, old_folder_id: str, folder_id: str) -> None:
        if folder_id == old_folder_id:
            return
        url = self._lingxi_api_url("/api/public/v1/cloud_output_location/repair")
        try:
            response = self._session.post(
                url, {"path": path, "old_folder_id": old_folder_id, "folder_id": folder_id},
            )
            self._require_session_api_data(response, "回写云端存储目录 ID")
        except Exception:
            logging.getLogger(__name__).warning("云端存储目录 ID 回写未生效，继续使用本次恢复的目录")

    def _strip_drive_name(self, path: str) -> str:
        """
        去掉「我的云文档」盘名前缀，返回相对路径。

        "我的云文档/工作/报告" -> "工作/报告"
        "我的云文档"           -> ""
        "工作/报告"            -> "工作/报告"（未带盘名，视为相对路径）
        """
        for name in _CLOUD_DOC_NAMES:
            if path == name:
                return ""
            if path.startswith(name + "/"):
                return path[len(name) + 1:]
        return path

    def _ensure_child_folder(self, parent_id: str, name: str, drive_id: str) -> str:
        """在 parent 下确保 name 文件夹存在，返回其 ID。已存在则复用。"""
        params: dict = {"page_size": 500, "filter_type": "folder"}
        page_token = None
        while True:
            if page_token:
                params["page_token"] = page_token
            resp = _wrap(
                self._session.get(
                    f"{self._v7_base}/v7/drives/{path_segment(drive_id, name='drive_id')}"
                    f"/files/{path_segment(parent_id, name='parent_id')}/children",
                    params=params,
                )
            )
            if resp.get("code") != 0:
                raise ValueError(f"查询会话目录失败: {resp.get('msg', '未知错误')}")
            data = resp.get("data") or {}
            for item in data.get("items") or []:
                if item.get("name") == name and item.get("type") == "folder":
                    return str(item["id"])
            page_token = data.get("next_page_token")
            if not page_token:
                break

        result = self.create_folder(name, parent_id=parent_id, drive_id=drive_id)
        if not result.get("success"):
            raise ValueError(result.get("error") or f"创建会话目录「{name}」失败")
        new_id = str(result.get("data") or "").strip()
        if not new_id:
            raise ValueError(f"创建会话目录「{name}」失败: 未返回 folder_id")
        return new_id

    def _resolve_session_target_folder(self) -> str:
        """
        解析默认会话目录：{账号配置路径}/{会话标题}。

        无状态：不读写 chat_session_drive_folder，每次调用重新解析。
        配置改动后新产物立即跟随，历史产物不迁移。
        """
        session_id = os.environ.get("SESSION_ID", "").strip()
        if not session_id:
            raise ValueError("缺少 SESSION_ID，无法确定默认会话云盘目录")

        path, root_folder_id = self._get_cloud_output_location()
        folder_path = self._strip_drive_name(path)
        drive_id = self._resolve_drive_id("private")

        root_id = "0"
        if folder_path:
            if root_folder_id:
                try:
                    self._resolve_folder_drive_id(root_folder_id)
                    root_id = root_folder_id
                except (FileNotFoundError, UpstreamValueError) as exc:
                    if isinstance(exc, UpstreamValueError) and (
                        exception_diagnostics(exc).get("upstream_code") not in _V7_FOLDER_NOT_FOUND_CODES
                    ):
                        raise
                    # 配置目录不存在，按原路径恢复并回写新 ID。
                    root_id = self._ensure_folder_by_path(folder_path, drive_id=drive_id)
                    self._repair_cloud_output_folder_id(path, root_folder_id, root_id)
            else:
                # 从未配置：按默认 path 建
                root_id = self._ensure_folder_by_path(folder_path, drive_id=drive_id)

        folder_name = self._wait_for_session_folder_name(session_id)
        return self._ensure_child_folder(root_id, folder_name, drive_id)

    def move_file(self, file_id: str, dst_parent_id: str, dst_drive_id: Optional[str] = None) -> dict:
        """
        移动文件到目标文件夹。

        file_id: 源文件 ID
        dst_parent_id: 目标文件夹 ID；"0" 表示私人云盘根目录
        dst_drive_id: 目标云盘 ID；不传时按 dst_parent_id 自动解析
        """
        # 传输异常（连接失败、读超时）发生在哪一步，决定能说什么结论：
        # 源文件预检超时尚且没发出移动请求，可说明“本次尚未移动”；
        # 移动请求已发出后等响应超时，服务端可能已经移动，只能说明结果待确认。
        # 两条路径的异常文本相同，只能靠 stage 区分，因此在每个阶段边界更新它。
        stage = "v7 metadata"
        try:
            src_drive_id, _ = self._find_meta_v7(file_id)
            if not src_drive_id:
                return _make_result(False, error="无法获取源文件所在云盘")

            if dst_drive_id:
                did_dst = dst_drive_id
            else:
                # 目标目录盘 ID 的解析分两种：根目录走 /drives 探测个人盘，
                # 具体目录走 /meta。两者都在移动之前，但失败时要能说清查的是什么。
                stage = (
                    "v7 drives precheck"
                    if str(dst_parent_id) == "0"
                    else "v7 folder meta"
                )
                did_dst = self._resolve_folder_drive_id(dst_parent_id)

            stage = "v7 move"
            move_meta: dict[str, Any] = {}
            resp = _wrap(
                self._session.post(
                    f"{self._v7_base}/v7/drives/{path_segment(src_drive_id, name='src_drive_id')}/files/{path_segment(file_id, name='file_id')}/move",
                    {
                        "dst_parent_id": dst_parent_id,
                        "dst_drive_id": did_dst,
                    },
                    response_meta=move_meta,
                )
            )
            if resp.get("code") != 0:
                diagnostics, detail = failure_diagnostics(
                    resp, response_meta=move_meta, stage="v7 move"
                )
                return _make_result(
                    False,
                    error=f"移动文件失败: {detail or '未知错误'}",
                    diagnostics=diagnostics,
                )
            raw = resp.get("data") or {}
            fid = raw.get("link_id") or raw.get("id") or file_id
            file_info = self._extract_file_info(raw, fid, did_dst)
            return _make_result(
                True,
                data=file_info,
                message=f"文件已移动到文件夹 {dst_parent_id}",
            )
        except Exception as e:
            # 保留元数据/分片解析失败时的原始诊断（含 400000004 等）。
            # stage 只作兜底：异常在失败现场已带 stage（如上游响应失败）时，
            # 以现场值为准，不用这里的阶段覆盖。
            # 未收到响应时 meta 为空，因此不会带出该次请求的 http_status /
            # request_id，也不会窜用前一步成功 GET 的值。
            diagnostics = exception_diagnostics(e)
            diagnostics.setdefault("stage", stage)
            return _make_result(
                False,
                error=f"移动文件失败: {str(e)}",
                diagnostics=diagnostics,
            )

    def delete_file(self, file_id: str, drive_id: Optional[str] = None) -> dict:
        """
        将文件移入回收站。

        file_id: 文件 ID
        drive_id: 文件所在云盘 ID；不传时自动解析

        仅支持单个文件；文件夹/复合文件需批量删除接口（当前 spec 未提供）。
        误删后可用 restore-deleted-file 找回。
        """
        try:
            if drive_id:
                did = drive_id
            else:
                did, _ = self._find_meta_v7(file_id)
            if not did:
                return _make_result(False, error="无法获取文件所在云盘")

            delete_meta: dict[str, Any] = {}
            resp = _wrap(
                self._session.post(
                    f"{self._v7_base}/v7/drives/{path_segment(did, name='drive_id')}/files/{path_segment(file_id, name='file_id')}/delete",
                    response_meta=delete_meta,
                )
            )
            if resp.get("code") != 0:
                diagnostics, detail = failure_diagnostics(
                    resp, response_meta=delete_meta, stage="v7 delete"
                )
                return _make_result(
                    False,
                    error=f"删除文件失败: {detail or '未知错误'}",
                    diagnostics=diagnostics,
                )
            return _make_result(
                True,
                message=f"文件已移入回收站: {file_id}（可用 restore-deleted-file 找回）",
            )
        except Exception as e:
            return _make_result(
                False,
                error=f"删除文件失败: {str(e)}",
                diagnostics=exception_diagnostics(e),
            )

    # 直接走二进制下载接口的后缀（Office 格式）
    _DIRECT_DOWNLOAD_EXTS = frozenset((".docx", ".pptx", ".xlsx", ".doc", ".ppt", ".xls", ".pdf"))
    # ksheet 专属后缀
    _KSHEET_EXT = ".ksheet"
    # 智能文档后缀
    _OTL_EXT = ".otl"
    _KDOCS_BASE = "https://365.kdocs.cn"

    def get_file_info(self, file_id: str) -> dict:
        """
        获取云文档文件信息（元数据）。
        file_id: 文件ID（内部自动查找所在云盘）
        返回格式：
        {
            "success": True/False,
            "data": {
                "file_id": "文件ID",
                "drive_id": "云盘ID",
                "name": "文件名",
                "link_url": "云文档链接",
                "size": "文件大小（如 '1.23 MB', '456.78 KB', '123 B'）",
                "ctime": "创建时间(ISO 8601)",
                "created_by": {
                    "id": "创建者ID",
                    "name": "创建者名称"
                }
            },
            "message": "成功获取文件信息: xxx.ksheet",
            "error": ""
        }
        """
        try:
            file_info, meta, did = self._read_file_info(file_id)
            return _make_result(True, data=file_info, message=f"成功获取文件信息: {file_info['name']}")
        except Exception as e:
            # 不再按「权限」「403」文案判定文档 ACL 拒绝。失败的原始码、状态与消息
            # 由 _find_meta_v5 / _find_meta_v7 放入诊断，这里只负责透传。
            return _make_result(
                False,
                error=f"获取文件信息失败: {e}",
                diagnostics=exception_diagnostics(e),
            )

    def download_file(
        self,
        file_id: str,
        save_dir: Optional[str] = None,
    ) -> dict:
        """
        下载云文档文件到本地，根据文件后缀自动选择下载策略：
          - .docx / .pptx / .xlsx 等 Office 格式：直接下载
          - .otl 智能文档：自动转换为 .md 文件
          - .ksheet 金山表格：自动转换为 .xlsx 文件
        返回格式：
        {
            "success": True/False,
            "data": {
                "file_id": "文件ID",
                "name": "云端文件名",
                "link_url": "云文档链接",
                "size": "文件大小（如 '1.23 MB', '456.78 KB'）",
                "ctime": "创建时间",
                "created_by": {"id": "创建者ID", "name": "创建者名称"}
            },
            "message": "下载成功，保存路径为: /path/to/file.xlsx，由于 .ksheet 格式无法直接下载，已自动转换为 .xlsx 格式",
            "error": ""
        }
        """
        try:
            # 获取文件元数据并解析出展示字段
            file_info, meta, did = self._read_file_info(file_id)

            file_name = safe_local_filename(file_info["name"] or file_id, fallback=str(file_id))
            ext = os.path.splitext(file_name)[1].lower()

            save_dir = resolve_workspace_path(save_dir or _primary_workspace())
            os.makedirs(save_dir, exist_ok=True)

            # 根据文件类型选择下载策略
            if ext in self._DIRECT_DOWNLOAD_EXTS:
                result = self._download_direct(did, file_id, file_name, save_dir, strategy="direct", meta=meta)
                local_path = result["file_path"]
                local_name = result["name"]
                local_size = result["size"]
                converted_msg = ""
            elif ext == self._OTL_EXT:
                return _make_result(
                    False,
                    error="智能文档（.otl）请使用 AP 模块的 ap.download_otl(file_id) 进行下载",
                )
            elif ext == self._KSHEET_EXT:
                result = self._download_ksheet(file_id, file_name, save_dir)
                local_path = result["file_path"]
                local_name = result["name"]
                local_size = result["size"]
                converted_msg = f"，由于 .ksheet 格式无法直接下载，已自动转换为 .xlsx 格式"
            else:
                # 未知格式，尝试直接下载
                result = self._download_direct(did, file_id, file_name, save_dir, strategy="direct_fallback", meta=meta)
                local_path = result["file_path"]
                local_name = result["name"]
                local_size = result["size"]
                converted_msg = ""

            # 格式化文件大小
            size_mb = local_size / (1024 * 1024)
            size_str = f"{size_mb:.2f} MB" if size_mb >= 1 else f"{local_size / 1024:.2f} KB"

            # 根据本地文件后缀名生成处理建议
            local_ext = os.path.splitext(local_name)[1].lower()
            if local_ext == ".md":
                read_suggestion = "。可调用 `python_cell_exec` 工具读取文档内容"
            elif local_ext in (".xlsx", ".xls"):
                read_suggestion = "。可读取 xlsx skill 明确处理 Excel 文档的方式"
            else:
                read_suggestion = ""

            # 构建消息
            message = f"下载成功，保存路径为: {local_path}{converted_msg}{read_suggestion}"

            return _make_result(True, data=file_info, message=message)
        except Exception as e:
            # 下载失败不按文案判定权限（“403”在网络/存储错误里也可能出现）。
            return _make_result(
                False,
                error=f"下载失败: {e}",
                diagnostics=exception_diagnostics(e),
            )

    @staticmethod
    def _is_numeric_id(file_id: str) -> bool:
        """判断 file_id 是否为纯数字（对应旧版 v5 接口）。"""
        try:
            int(file_id)
            return True
        except (TypeError, ValueError):
            return False

    def _read_file_info(self, file_id: str) -> tuple:
        """读取元数据并解析成展示字段，返回 (file_info, meta, drive_id)。

        只读调用点（get-file-info / download-file）专用。这里把「上游失败」和
        「上游成功、本地解析失败」分开：

        - 元数据查询失败：由 _find_meta_* 抛出带诊断的异常，原样上抛。
        - 元数据已返回、_extract_file_info 抛异常：本层生成解析阶段诊断，
          保留同一次 GET 的实测状态与请求 ID，并说明上游并未报错。

        诊断只用解析阶段名与传输事实；成功响应的 code/result 不是上游失败，
        不写成 upstream_*。异常类型与可读原因沿用原样，调用方的捕获行为不变。
        """
        meta_fields: dict[str, Any] = {}
        did, meta = self._find_drive_and_meta(file_id, response_meta=meta_fields)
        try:
            return self._extract_file_info(meta, file_id, did), meta, did
        except Exception as e:
            phase = "v5 metadata parse" if self._is_numeric_id(file_id) else "v7 metadata parse"
            diagnostics = {
                "stage": phase,
                "http_status": meta_fields.get("http_status"),
                "request_id": meta_fields.get("request_id"),
            }
            err = UpstreamValueError(
                f"文件元数据已返回，但本地解析失败: {e}", diagnostics
            )
            raise err from e

    def _find_drive_and_meta(
        self,
        file_id: str,
        *,
        response_meta: Optional[dict] = None,
        stage: Optional[str] = None,
    ) -> tuple:
        """
        给定 file_id，自动选择接口获取文件元数据，返回 (drive_id, meta_dict)。
          - 纯数字 ID：使用 v5 接口 GET /api/v5/files/{file_id}/metadata
          - 非纯数字 ID：使用 v7 接口 GET /v7/files/{file_id}/meta

        response_meta: 传入 dict 时，把本次 GET 的实测状态与请求 ID 写入其中。
        只读调用点解析元数据失败时可用它保留传输事实；其他调用点不传，
        返回结构与行为不变。
        stage: 失败时的阶段名，不传时用各接口的默认值。
        """
        if self._is_numeric_id(file_id):
            return self._find_meta_v5(
                file_id, response_meta=response_meta, stage=stage
            )
        return self._find_meta_v7(file_id, response_meta=response_meta, stage=stage)

    def _find_meta_v5(
        self,
        file_id: str,
        *,
        response_meta: Optional[dict] = None,
        stage: Optional[str] = None,
    ) -> tuple:
        """
        通过 v5 接口获取纯数字 ID 文件的元数据，返回 (drive_id, meta_dict)。

        v5 响应：{result:"ok", fileinfo:{fname,fsize,link_id,link_url,ctime,mtime,groupid,...}}
        统一映射为与 v7 兼容的字段格式。v5 的 groupid 是盘 ID，即 v7 的 drive_id；
        目录转换和列目录都依赖它，缺盘 ID 时上层拿不到所在盘。

        失败时抛 UpstreamValueError（ValueError 子类，保持原有异常契约）；
        原始 result/errno/msg 与实测 HTTP 状态放在 diagnostics 里，
        由失败出口决定是否输出。

        response_meta: 传入 dict 时写入本次 GET 的实测状态与请求 ID。
        """
        stage = stage or "v5 metadata"
        meta_fields: dict[str, Any] = response_meta if response_meta is not None else {}
        resp = self._session.get(
            f"{self._v5_base}/api/v5/files/{path_segment(file_id, name='file_id')}/metadata",
            params={"with_link": "true"},
            response_meta=meta_fields,
        )
        if resp.get("result") != "ok":
            result_code = resp.get("result")
            errno = resp.get("errno")
            # 字段提取交给共享实现：非 JSON 时只报实测状态与请求 ID，
            # 否则照抄上游 result/errno/msg/hint。
            diagnostics, detail = failure_diagnostics(
                resp, response_meta=meta_fields, stage=stage
            )
            # 可读消息只用上游原文或真正触发失败的字段，不拼接“请确认 file_id
            # 正确且有访问权限”之类的推测性归因。
            if not detail and result_code:
                detail = result_code
            raise UpstreamValueError(
                f"v5 接口无法获取文件元数据: {detail or '未知错误'}"
                f"（file_id={file_id}）",
                diagnostics,
            )
        fi = resp.get("fileinfo") or {}
        drive_id = str(fi.get("groupid", "") or "")
        # v5 可能同时给出真实文件 ID，取不到时保持入参。
        real_file_id = str(
            fi.get("fileid") or fi.get("file_id") or fi.get("id") or file_id
        )
        # 用户 ID 只取显式用户字段，不回落到 groupid（那是盘 ID）。
        user_id = str(fi.get("userid") or fi.get("user_id") or fi.get("uid") or "")
        meta = {
            "file_id": real_file_id,
            "drive_id": drive_id,
            "name": fi.get("fname", ""),
            "size": fi.get("fsize", 0),
            "link_url": fi.get("link_url", ""),
            "link_id": fi.get("link_id", ""),
            "ctime": _ts_to_iso(fi.get("ctime")),
            "mtime": _ts_to_iso(fi.get("mtime")),
            "created_by": {
                "id": user_id,
                "name": fi.get("user_nickname", ""),
            },
            "modified_by": {
                "id": user_id,
                "name": fi.get("user_nickname", ""),
            },
        }
        return drive_id, meta

    def _find_meta_v7(
        self,
        file_id: str,
        *,
        response_meta: Optional[dict] = None,
        stage: Optional[str] = None,
    ) -> tuple:
        """通过 v7 接口获取非纯数字 ID 文件的元数据，返回 (drive_id, meta_dict)。

        失败时抛 UpstreamValueError（ValueError 子类，保留 v7 码、消息、实测状态）。
        例外：400000004 仍抛 FileNotFoundError，已绑定会话目录恢复依赖这个
        异常类型；该分支同样保留完整诊断。

        本端点的 v7 码直接来自 WPS365 文件接口，按接口自身的契约解释，不套 KBE
        码表。v7 码与项目类型不是一对一（例如 403000001 在 register.go 里同时
        对应十多个业务类型），所以只在本端点明确对应通用权限拒绝时才附加类型。

        response_meta: 传入 dict 时写入本次 GET 的实测状态与请求 ID。
        stage: 本次查询在调用方语境里的阶段名。源文件与目标文件夹都走本函数，
        失败时靠它区分查的是哪一个；不传时按源文件处理。
        """
        stage = stage or "v7 metadata"
        meta_fields: dict[str, Any] = response_meta if response_meta is not None else {}
        resp = _wrap(
            self._session.get(
                f"{self._v7_base}/v7/files/{path_segment(file_id, name='file_id')}/meta",
                response_meta=meta_fields,
            )
        )
        if resp.get("code") == 0 and resp.get("data"):
            meta = resp["data"]
            drive_id = meta.get("drive_id", "")
            return drive_id, meta
        code = resp.get("code")
        message = resp.get("msg") or resp.get("message")
        # 字段提取交给共享实现：非 JSON 时只报实测状态与请求 ID，不冒充上游字段。
        diagnostics, detail = failure_diagnostics(
            resp, response_meta=meta_fields, stage=stage
        )
        # 403000001 按 WPS365 文件接口语义即通用权限拒绝（映射细节见共享模块）。
        # 不写 error_type="permission"：能否断定为“当前文件的 ACL 拒绝”需要
        # 接口契约或对照样本，不能由单个数字证明。
        permission_type = v7_metadata_error_type(code)
        if permission_type:
            diagnostics["upstream_error_type"] = permission_type
        if code == _V7_FILE_NOT_FOUND_CODE:
            # 该码在 v7 文件接口里实际含义是“请求参数不支持”，但对已绑定会话
            # 目录来说，它同时是恢复分支依赖的“目录已不可用”信号。
            # 这里保留 FileNotFoundError 作为内部恢复信号，但对外不谎称“文件
            # 不存在”：消息与诊断一律使用上游原始原因。
            err = FileNotFoundError(
                f"v7 接口无法获取文件元数据: "
                f"{message or f'code={code}'}（file_id={file_id}）"
            )
            err.diagnostics = diagnostics
            raise err
        # detail 已由共享提取器按来源给出：非 JSON 时是 "HTTP <状态>"，
        # 否则是上游 msg；两者都不回传网关正文。
        raise UpstreamValueError(
            f"v7 接口无法获取文件元数据: {detail or f'code={code}'}"
            f"（file_id={file_id}）",
            diagnostics,
        )

    def _save_bytes(self, content: bytes, save_dir: str, file_name: str) -> str:
        """将字节写入 save_dir 下的安全文件名，返回完整路径（防路径穿越）。"""
        save_path = safe_join_dir(save_dir, file_name)
        os.makedirs(os.path.dirname(save_path) or save_dir, exist_ok=True)
        with open(save_path, "wb") as f:
            f.write(content)
        return save_path

    def _download_direct(
        self, drive_id: str, file_id: str, file_name: str, save_dir: str, strategy: str,
        meta: Optional[dict] = None,
    ) -> dict:
        """
        获取临时下载 URL 后下载二进制文件。
          - 纯数字 ID：v5 接口 GET /api/v5/files/{file_id}/download，响应 {result:"ok", url:...}
            若 v5 无 url（如分享文件），自动通过 meta 中的 link_id fallback 到 v7
          - 非纯数字 ID：v7 接口 GET /v7/drives/{drive_id}/files/{file_id}/download，响应 {code:0, data:{url:...}}
        """
        url = None

        if self._is_numeric_id(file_id):
            url_meta: dict[str, Any] = {}
            url_resp = self._session.get(
                f"{self._v5_base}/api/v5/files/{path_segment(file_id, name='file_id')}/download",
                params={"with_link": "true"},
                response_meta=url_meta,
            )
            if url_resp.get("result") != "ok":
                diagnostics, detail = failure_diagnostics(
                    url_resp,
                    response_meta=url_meta,
                    stage=f"{strategy} download url",
                )
                raise UpstreamValueError(
                    detail or "v5 获取下载地址失败", diagnostics
                )
            url = url_resp.get("url") or url_resp.get("download_url")

            if not url:
                link_id = (meta or {}).get("link_id", "")
                if link_id and not self._is_numeric_id(link_id):
                    v7_did, _ = self._find_meta_v7(link_id)
                    url = self._get_v7_download_url(v7_did, link_id)
        else:
            url = self._get_v7_download_url(drive_id, file_id)

        if not url:
            raise UpstreamValueError(
                "获取下载地址失败：响应中无 url 字段",
                {"stage": f"{strategy} download url"},
            )

        try:
            r = self._session.download(url)
        except ValueError as e:
            # 共享层自己生成的重定向上限异常：文案是本地产物、不含地址，
            # 原样透出，不要压成类名。
            raise UpstreamRuntimeError(
                str(e), {"stage": f"{strategy} transport"}
            ) from None
        except Exception as e:
            # 已知本次请求的是外部预签名地址，异常原文会带出完整 URL
            # （含相对路径形式，如 "Max retries exceeded with url: /x?signature=…"）。
            # 与 ksheet 导出保持一致：只给阶段与异常类型，不回传原文。
            raise UpstreamRuntimeError(
                f"{type(e).__name__}",
                {"stage": f"{strategy} transport"},
            ) from None
        if r.status_code >= 400:
            # 对象存储的失败正文常回显签名串（S3 XML 的 SignatureProvided、
            # StringToSign 等），任何形式的消息原文都可能泄漏凭证。
            # 已知这是对象存储故障，只取阶段、实测状态、请求 ID 与业务码。
            raise UpstreamRuntimeError(
                f"下载文件内容失败: HTTP {r.status_code}",
                {
                    "stage": f"{strategy} object storage",
                    "http_status": r.status_code,
                    "request_id": request_id_from_headers(r.headers),
                    "upstream_code": storage_error_code(r),
                },
            )
        save_path = self._save_bytes(r.content, save_dir, file_name)
        return {
            "file_path": save_path,
            "name": file_name,
            "size": len(r.content),
            "strategy": strategy,
        }

    def _get_v7_download_url(self, drive_id: str, file_id: str) -> Optional[str]:
        """通过 v7 接口获取文件下载 URL。

        失败时抛 UpstreamValueError（沿用原有 ValueError 契约），并带上 v7 码、
        消息与实测 HTTP 状态。响应体里的预签名地址不写入诊断。
        """
        meta: dict[str, Any] = {}
        url_resp = _wrap(
            self._session.get(
                f"{self._v7_base}/v7/drives/{path_segment(drive_id, name='drive_id')}"
                f"/files/{path_segment(file_id, name='file_id')}/download",
                response_meta=meta,
            )
        )
        if url_resp.get("code") != 0:
            diagnostics, detail = failure_diagnostics(
                url_resp, response_meta=meta, stage="v7 download url"
            )
            raise UpstreamValueError(detail or "v7 获取下载地址失败", diagnostics)
        return (url_resp.get("data") or {}).get("url") or (url_resp.get("data") or {}).get("download_url")

    def _download_ksheet(self, file_id: str, file_name: str, save_dir: str) -> dict:
        """
        ksheet 异步导出：
          1. POST /api/v3/office/file/{file_id}/export/ksheet/async-export  创建导出任务
          2. GET  /api/v3/office/file/{file_id}/export/ksheet/export-progress  轮询获取下载链接
          3. 下载二进制内容
        """
        import time

        export_url = f"{self._KDOCS_BASE}/api/v3/office/file/{path_segment(file_id, name='file_id')}/export/ksheet/async-export"
        progress_url = f"{self._KDOCS_BASE}/api/v3/office/file/{path_segment(file_id, name='file_id')}/export/ksheet/export-progress"

        # 步骤一：创建导出任务
        task_meta: dict[str, Any] = {}
        task_resp = self._session.post(export_url, response_meta=task_meta)
        if task_resp.get("result") != "ok":
            diagnostics, detail = failure_diagnostics(
                task_resp, response_meta=task_meta, stage="ksheet export task"
            )
            raise UpstreamValueError(
                f"创建 ksheet 导出任务失败: {detail or '未知错误'}", diagnostics
            )

        task_key = (task_resp.get("data") or {}).get("key")
        download_url = (task_resp.get("data") or {}).get("url")

        # 步骤二：若首次响应已含 url 则直接使用，否则轮询进度
        if not download_url:
            progress_meta: dict[str, Any] = {}
            for _ in range(20):
                time.sleep(2)
                progress_meta = {}
                progress_resp = self._session.get(
                    progress_url,
                    params={"key": task_key} if task_key else None,
                    response_meta=progress_meta,
                )
                download_url = (progress_resp.get("data") or {}).get("url")
                if download_url:
                    break
            else:
                # 轮询耗尽：附最后一轮的阶段 / 实测状态 / 请求 ID，
                # 便于判断是上游一直没出链接，还是本地终止条件有误。
                # 这是本地判定，最后一轮响应本身可能是成功的，
                # 因此不抄 upstream_*，避免把 result="ok" 报成上游失败。
                diagnostics: dict[str, Any] = {"stage": "ksheet export progress"}
                if progress_meta.get("http_status") is not None:
                    diagnostics["http_status"] = progress_meta["http_status"]
                if progress_meta.get("request_id"):
                    diagnostics["request_id"] = progress_meta["request_id"]
                raise UpstreamValueError(
                    "ksheet 导出超时，未获取到下载链接", diagnostics
                )

        # 步骤三：下载文件
        try:
            r = self._session.download(download_url)
        except Exception as e:
            # 导出下载地址是对象存储预签名 URL，连接异常的原文会带出完整地址。
            # 这里已知该 URL 含签名，直接抛阶段与异常类型，不回传原文。
            raise UpstreamRuntimeError(
                f"下载导出文件失败: {type(e).__name__}",
                {"stage": "ksheet export transport"},
            ) from None
        if r.status_code >= 400:
            # 导出下载地址同样是对象存储预签名 URL，失败时不透传正文与地址。
            raise UpstreamRuntimeError(
                f"下载导出文件失败: HTTP {r.status_code}",
                {
                    "stage": "ksheet export object storage",
                    "http_status": r.status_code,
                    "request_id": request_id_from_headers(r.headers),
                    # 与普通下载一致：只提取业务码，不回传正文与地址。
                    "upstream_code": storage_error_code(r),
                },
            )
        # 导出后文件格式为 xlsx（先净化文件名，避免路径成分进入本地路径）
        stem = os.path.splitext(safe_local_filename(file_name, fallback=str(file_id)))[0]
        xlsx_name = (stem or "export") + ".xlsx"
        save_path = self._save_bytes(r.content, save_dir, xlsx_name)
        return {
            "file_path": save_path,
            "name": xlsx_name,
            "size": len(r.content),
            "strategy": "ksheet_export",
        }

    def _upload_md_as_otl(self, file_path: str, folder_id: Optional[str] = None) -> dict:
        """
        将本地 .md 文件转换为 .otl 智能文档上传到云端。
        流程：
          1. 在云端云盘指定文件夹新建同名 .otl 文件
             （folder_id 未传时与 upload_file 一致，使用当前会话的默认目录）
          2. 读取本地 .md 内容，通过 core/execute insertContent 接口写入

        folder_id: 已解析的目标文件夹 ID；亦可传 None 由 _resolve_target_folder 处理。
                   通常由 upload_file 先解析后传入。
        """
        with open(file_path, "r", encoding="utf-8") as f:
            md_content = f.read()

        base_name = os.path.splitext(os.path.basename(file_path))[0]
        otl_name = base_name + ".otl"
        pid = self._resolve_target_folder(folder_id=folder_id)
        did = self._resolve_folder_drive_id(pid)

        # 新建 .otl 文件
        create_resp = _wrap(
            self._session.post(
                f"{self._v7_base}/v7/drives/{path_segment(did, name='drive_id')}/files/{path_segment(pid, name='parent_id')}/create",
                {"name": otl_name, "file_type": "file"},
            )
        )
        if create_resp.get("code") != 0:
            return _make_result(False, error=f"新建 .otl 文件失败: {create_resp.get('msg', '未知错误')}")

        raw_data = create_resp.get("data") or {}

        link_id = raw_data.get("link_id", "")
        if not link_id:
            file_id_v7 = raw_data.get("id", "")
            if not file_id_v7:
                return _make_result(False, error="新建 .otl 文件响应中未找到 id 或 link_id")
            _, meta = self._find_meta_v7(file_id_v7)
            link_id = meta.get("link_id", "")
            raw_data = meta
        if not link_id:
            return _make_result(False, error="未找到 link_id，无法写入内容")

        # 通过 core/execute 将 markdown 内容写入 .otl 文件
        execute_resp = self._session.post(
            f"{self._KDOCS_BASE}/api/v3/office/file/{path_segment(link_id, name='link_id')}/core/execute",
            {
                "command": "http.otl.exec",
                "param": {
                    "subtype": "insertContent",
                    "params": {
                        "title": base_name,
                        "content": md_content,
                        "pos": "end",
                    },
                },
            },
        )

        exec_result = execute_resp.get("result")
        exec_code = execute_resp.get("code")
        if exec_result not in (None, "ok") or (exec_code is not None and exec_code != 0):
            return _make_result(
                False,
                error=f"写入 .otl 内容失败: {execute_resp.get('msg') or exec_result or '未知错误'}",
            )

        file_info = self._extract_file_info(raw_data, link_id, did)
        file_info["name"] = otl_name
        link_url = file_info.get("link_url", "")
        message = f"上传成功，云文档文件名为: {otl_name}，链接为: {link_url}"
        return _make_result(True, data=file_info, message=message)

    def upload_file(self, file_path: str, folder_id: Optional[str] = None, location: Optional[str] = None) -> dict:
        """
        上传本地文件到云文档。
        file_path:  本地文件路径
        folder_id:  目标文件夹的 file_id；传 "0" 表示根目录。与 location 均未传时使用当前会话默认目录
        location:   目标文件夹路径（如 "工作/项目A"）；仅查找已有路径，不自动创建；folder_id 优先
        返回格式：
        {
            "success": True/False,
            "data": {
                "file_id": "文件ID",
                "name": "文件名",
                "drive_id": "云盘ID",
                "link_url": "云文档链接",
                "size": "文件大小（如 '1.23 MB'）",
                "ctime": "创建时间(ISO 8601)",
                "mtime": "修改时间(ISO 8601)",
                "created_by": {
                    "id": "创建者ID",
                    "name": "创建者名称"
                },
                "modified_by": {
                    "id": "修改者ID",
                    "name": "修改者名称"
                }
            },
            "message": "上传成功，云文档文件名为: report.docx，链接为: https://www.kdocs.cn/l/xxxxx",
            "error": ""
        }
        """
        try:
            if not os.path.exists(file_path):
                return _make_result(False, error=f"文件不存在: {file_path}")

            pid = self._resolve_target_folder(folder_id=folder_id, location=location)
            did = self._resolve_folder_drive_id(pid)

            # .md 文件转换为 .otl 智能文档上传
            if os.path.splitext(file_path)[1].lower() == ".md":
                return self._upload_md_as_otl(file_path, folder_id=pid)

            file_size = os.path.getsize(file_path)
            cloud_name = os.path.basename(file_path)

            # 计算 SHA256
            sha256 = hashlib.sha256()
            with open(file_path, "rb") as f:
                for block in iter(lambda: f.read(65536), b""):
                    sha256.update(block)

            # 步骤一：申请上传地址
            req_body: dict = {
                "name": cloud_name,
                "size": file_size,
                "mode": "sequential",
                "hashes": [{"type": "sha256", "sum": sha256.hexdigest()}],
            }

            request_meta: dict[str, Any] = {}
            req_resp = _wrap(
                self._session.post(
                    f"{self._v7_base}/v7/drives/{path_segment(did, name='drive_id')}/files/{path_segment(pid, name='parent_id')}/request_upload",
                    req_body,
                    response_meta=request_meta,
                )
            )
            if req_resp.get("code") != 0:
                diagnostics, detail = failure_diagnostics(
                    req_resp, response_meta=request_meta, stage="request upload"
                )
                # 可读错误与 upstream_message 取自同一份提取结果，
                # 避免上游只给 message 时 error 显示「未知错误」。
                return _make_result(
                    False,
                    error=f"申请上传地址失败: {detail or '未知错误'}",
                    diagnostics=diagnostics,
                )

            rdata = req_resp.get("data") or {}
            upload_id = rdata.get("upload_id")
            store_request = rdata.get("store_request") or {}
            upload_url = store_request.get("url")
            method = store_request.get("method", "PUT")

            if not upload_id or not upload_url:
                return _make_result(False, error=f"申请上传地址响应异常")

            # 步骤二：上传文件字节
            with open(file_path, "rb") as f:
                file_bytes = f.read()

            try:
                r = self._session.upload(upload_url, file_bytes, method)
            except Exception as e:
                # 已知直传地址是外部预签名 URL，异常原文会带出完整地址。
                # 与下载侧一致：只给阶段与异常类型，不回传原文。
                return _make_result(
                    False,
                    error=f"上传文件失败: {type(e).__name__}",
                    diagnostics={"stage": "direct upload transport"},
                )
            if r.status_code != 200:
                # 存储失败正文常回显签名串（S3 XML 的 SignatureProvided 等）。
                # 只取阶段、实测状态、请求 ID 与业务码，不回传正文。
                return _make_result(
                    False,
                    error=f"上传文件失败，状态码: {r.status_code}",
                    diagnostics={
                        "stage": "direct upload object storage",
                        "http_status": r.status_code,
                        "request_id": request_id_from_headers(r.headers),
                        "upstream_code": storage_error_code(r),
                    },
                )

            # 步骤三：确认上传
            store_key = urllib.parse.urlparse(upload_url).path.split("/")[-1]
            commit_meta: dict[str, Any] = {}
            commit_resp = _wrap(
                self._session.post(
                    f"{self._v7_base}/v7/drives/{path_segment(did, name='drive_id')}/files/{path_segment(pid, name='parent_id')}/commit_upload",
                    {
                        "upload_id": upload_id,
                        "file_name": cloud_name,
                        "size": file_size,
                        "file": {"key": store_key},
                    },
                    response_meta=commit_meta,
                )
            )

            if commit_resp.get("code") == 0:
                raw_data = commit_resp.get("data", {})

                # 提取并格式化文件信息（与 get_file_info 一致）
                file_info = self._extract_file_info(raw_data, raw_data.get("link_id", ""), did)

                # 使用云文档的实际名称
                cloud_doc_name = file_info.get("name", cloud_name)
                link_url = file_info.get("link_url", "")

                if link_url:
                    message = f"上传成功，云文档文件名为: {cloud_doc_name}，链接为: {link_url}"
                else:
                    message = f"上传成功，云文档文件名为: {cloud_doc_name}"

                return _make_result(True, data=file_info, message=message)
            else:
                diagnostics, detail = failure_diagnostics(
                    commit_resp, response_meta=commit_meta, stage="commit upload"
                )
                # 同申请上传：error 与 upstream_message 同源。
                return _make_result(
                    False,
                    error=f"确认上传失败: {detail or '未知错误'}",
                    diagnostics=diagnostics,
                )

        except Exception as e:
            # 目录预检失败时异常自带诊断（如 v7 meta 的权限码），
            # 与基线一致地保留可读原文，诊断另以结构化字段透传。
            # 预签名地址的泄漏在直传分支内部就已收敛，走不到这里。
            diagnostics = exception_diagnostics(e)
            diagnostics.setdefault("stage", "upload file")
            return _make_result(
                False,
                error=f"上传失败: {e}",
                diagnostics=diagnostics,
            )


def _get() -> WpsClient:
    return WpsClient()


def get_file_info(*args, **kwargs):
    return _get().get_file_info(*args, **kwargs)


def download_file(*args, **kwargs):
    return _get().download_file(*args, **kwargs)


def upload_file(*args, **kwargs):
    return _get().upload_file(*args, **kwargs)


def find_folder_by_path(*args, **kwargs):
    return _get().find_folder_by_path(*args, **kwargs)


def _resolve_target_folder(*args, **kwargs):
    return _get()._resolve_target_folder(*args, **kwargs)


def move_file(*args, **kwargs):
    return _get().move_file(*args, **kwargs)


def delete_file(*args, **kwargs):
    return _get().delete_file(*args, **kwargs)


def create_folder(*args, **kwargs):
    return _get().create_folder(*args, **kwargs)
