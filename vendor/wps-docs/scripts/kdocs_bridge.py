"""wps-docs drive 命令到 kdocs-cli 的薄适配层。"""

from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from wps_diagnostics import (
    UpstreamRuntimeError,
    UpstreamValueError,
    attach_diagnostics,
    failure_diagnostics,
    redact_free_text_urls,
    v7_metadata_error_type,
)

_drive_id_cache: dict[str, str] = {}
def _detect_os() -> str:
    system = platform.system().lower()
    return {"darwin": "darwin", "windows": "windows", "linux": "linux"}.get(
        system, system
    )


def _serverdir() -> Path:
    home = Path.home()
    if _detect_os() == "windows":
        return home / "AppData" / "Roaming" / "WPS 灵犀" / "serverdir"
    if _detect_os() == "darwin":
        return home / "Library" / "Application Support" / "WPS 灵犀" / "serverdir"
    raise RuntimeError("当前暂不支持该平台")


def _serverdir_cli_path() -> Path:
    name = "kdocs-cli.exe" if _detect_os() == "windows" else "kdocs-cli"
    return _serverdir() / name


def _ensure_kdocs_cli() -> Path:
    """返回宿主配置的 CLI；旧客户端兼容查找 serverdir 中已有的 CLI。"""
    configured = (os.environ.get("KDOCS_CLI_PATH") or "").strip()
    if configured:
        cli = Path(configured).expanduser().resolve()
        if not cli.is_file():
            raise RuntimeError(f"kdocs-cli 未找到: {cli}")
        return cli
    cli = _serverdir_cli_path()
    if not cli.is_file():
        raise RuntimeError(f"kdocs-cli 未找到: {cli}；请设置 KDOCS_CLI_PATH")
    return cli


def _failure(error: Any, data: Any, *, diagnostics: Optional[dict] = None) -> dict:
    """返回失败结果，并附上可用诊断。

    不再按文案判定权限：kdocs-cli 的错误文案会随版本变化，且“权限”字样也会
    出现在与文档 ACL 无关的失败里。诊断只透传实际拿到的码、消息和阶段。

    已解析的业务报文（msg/message/hint/data）**原样保留**：它们是有效诊断信息，
    从中推断哪些是签名并改写会误伤普通业务链接。子进程原始自由文本在
    `_run_kdocs_cli` 的进程失败分支处理一次。
    """
    result: dict[str, Any] = {"success": False, "error": str(error), "data": data}
    return attach_diagnostics(result, diagnostics)


_STATUS_KEYS = ("code", "errno", "success", "error")


def _cli_diagnostics(
    layer: dict[str, Any], *, stage: str = "kdocs-cli", exit_code: Optional[int] = None
) -> dict:
    """从实际失败的那一层提取诊断字段。

    kdocs-cli 各工具的失败体不完全统一，常见变体有 code/errno/result 与
    msg/message/hint。这里原样取用，不猜测码的来源，也不做跨层拼接。

    exit_code 是**子进程实际退出码**，由调用方单独传入，绝不从响应体字段读取：
    响应体里的同名字段只是普通数据，不能冒充进程退出状态。
    """
    code = layer.get("code")
    diagnostics = {
        "stage": stage,
        "exit_code": exit_code,
        "upstream_code": code,
        "upstream_errno": layer.get("errno"),
        "upstream_result": layer.get("result"),
        "upstream_message": layer.get("msg") or layer.get("message"),
        "hint": layer.get("hint"),
    }
    # kdocs-cli 文档明确 429001 是限频，补上标准类型。其余码（含 400001、
    # 来源未确认的九位码）没有可靠语义，原样透传，不做猜测性归类。
    if code in (429001, "429001"):
        diagnostics["upstream_error_type"] = "RateLimiter"
    return diagnostics


def _has_status_wrapper(raw: dict) -> bool:
    """输出是否带状态字段（即 CLI 用 code/msg 包装了一层）。

    kdocs-cli 2.9.9 成功时直接输出工具结果对象，如 {"file_id": ..., "name": ...}；
    旧版则在外面多包一层 {"code": 0, "msg": ..., "data": {...}}。

    判定只用状态键 code / errno / success / error；不用 msg / message——
    工具结果本身可能带 message 字段，拿它判定会误把结果当成包装层。
    """
    return any(key in raw for key in _STATUS_KEYS)


def _response_error(raw: dict) -> Optional[str]:
    """按 kdocs-cli 的成功约定返回失败原因；无错误返回 None。

    成功约定：无 error，success 不为 false，code 与 errno（若存在）都为 0。
    """
    if raw.get("error"):
        return str(raw.get("error"))
    if raw.get("success") is False:
        return str(raw.get("msg") or raw.get("message") or "kdocs-cli 返回失败")
    # code 与 errno 同时存在时两者都要检查；只看其一会漏判。
    for key in ("code", "errno"):
        value = raw.get(key)
        if value not in (None, 0, "0"):
            return str(raw.get("msg") or raw.get("message") or f"错误码 {value}")
    return None


def _exit_code_failure(*, exit_code: int, stderr: str, data: Any) -> dict:
    """退出码非 0 时的失败结果。

    stderr 是自由文本，可能带子进程自己请求的下载地址（含 token/expires），
    输出前先脱敏；只有真要输出它时才扫描，成功路径不付这份开销。
    """
    safe_stderr = redact_free_text_urls(stderr)
    return _failure(
        safe_stderr or f"kdocs-cli 退出码 {exit_code}",
        data,
        diagnostics={
            "stage": "kdocs-cli process",
            "exit_code": exit_code,
            "upstream_message": safe_stderr or None,
        },
    )


def _unwrap_and_check(raw: dict, *, exit_code: int = 0, stderr: str = "") -> dict:
    """逐层剥 data，并在每一层先判失败。

    CLI 可能把结果包多层（如 data 里再包一层 HTTP 结果），任何一层的
    error / success:false / 非零 code|errno 都必须判失败，否则会漏掉中间层错误。
    kdocs-cli 2.9.9 直接输出工具结果对象时没有状态字段，整体即结果。
    """
    if not _has_status_wrapper(raw):
        # 输出即工具结果对象本身，不解包。
        if exit_code != 0:
            return _exit_code_failure(exit_code=exit_code, stderr=stderr, data=raw)
        return {"success": True, "data": raw, "message": "成功"}

    current: Any = raw
    for _ in range(12):
        if not isinstance(current, dict):
            break
        error = _response_error(current)
        if error is not None:
            return _failure(
                error,
                current.get("data"),
                diagnostics=_cli_diagnostics(current, exit_code=exit_code),
            )
        if "data" not in current:
            break
        current = current["data"]

    message = raw.get("msg") or raw.get("message") or ""
    # 退出码非 0 时响应声称成功也不算成功。
    if exit_code != 0:
        return _exit_code_failure(exit_code=exit_code, stderr=stderr, data=current)
    return {"success": True, "data": current, "message": message or "成功"}


def normalize_response(
    raw: dict, *, exit_code: int = 0, stderr: str = ""
) -> dict:
    return _unwrap_and_check(raw, exit_code=exit_code, stderr=stderr)


def _run_kdocs_cli(
    service: str, action: str, payload: Optional[dict] = None, *, timeout: int = 60
) -> tuple[dict, int, str]:
    """执行 kdocs-cli，返回 (stdout 解析后的 JSON, 退出码, stderr)。

    退出码非 0 但 stdout 是合法 JSON 时不在这里抛错：交给 normalize_response
    归一化，以保留原始 data；只有 stdout 为空或非 JSON 才抛错。

    stderr 原样返回，由真正要输出它的失败分支脱敏——成功响应与结构化 JSON
    失败不必为用不到的自由文本付出正文扫描开销。
    """
    cmd = [str(_ensure_kdocs_cli()), service, action]
    tmp_path: Optional[str] = None
    try:
        if payload is not None:
            with tempfile.NamedTemporaryFile(
                mode="w", suffix=".json", delete=False, encoding="utf-8"
            ) as handle:
                json.dump(payload, handle, ensure_ascii=False)
                tmp_path = handle.name
            cmd.extend(["--file", tmp_path])
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    finally:
        if tmp_path:
            Path(tmp_path).unlink(missing_ok=True)
    stdout, stderr = (result.stdout or "").strip(), (result.stderr or "").strip()

    def _process_failure(detail: str, *, safe_stderr: Any) -> UpstreamRuntimeError:
        """构造进程失败异常。

        子进程原始输出是自由文本，可能带它自己请求的下载地址（含 token/expires）。
        这类处理只在确实要输出原始文本的失败分支做一次；成功响应与结构化
        JSON 失败不走这里，避免为用不到的结果付出正文扫描开销。
        """
        return UpstreamRuntimeError(
            detail,
            {
                "stage": "kdocs-cli process",
                "exit_code": result.returncode,
                "upstream_message": safe_stderr or None,
            },
        )

    if not stdout:
        safe_stderr = redact_free_text_urls(stderr)
        raise _process_failure(
            safe_stderr or f"kdocs-cli 退出码 {result.returncode}",
            safe_stderr=safe_stderr,
        )
    try:
        raw = json.loads(stdout)
    except json.JSONDecodeError as e:
        # 先处理完整自由文本再截断：若先截断，切点可能落在 userinfo 的 `@`
        # 之前或 URL 中间，脱敏识别不出完整地址，用户信息会被当成主机名。
        safe_stderr = redact_free_text_urls(stderr)
        safe_stdout = redact_free_text_urls(stdout)[:500]
        detail = f"\nstderr: {safe_stderr}" if safe_stderr else ""
        raise _process_failure(
            f"kdocs-cli 输出非 JSON: {safe_stdout}{detail}",
            safe_stderr=safe_stderr,
        ) from e
    if not isinstance(raw, dict):
        # 解析成功但不是对象：同样只能按自由文本输出，先脱敏再截断。
        safe_stderr = redact_free_text_urls(stderr)
        raise _process_failure(
            f"kdocs-cli 输出非 JSON 对象: {redact_free_text_urls(stdout)[:500]}",
            safe_stderr=safe_stderr,
        )
    # 响应体原样返回；退出码作为独立返回值交给失败出口。
    # 响应体是上游数据，混入本地事实会让「退出码 0 + 伪造字段」蒙混过去。
    return raw, result.returncode, stderr


def _resolve_sid() -> str:
    for key in ("TMP_LX_UUID", "WPS_SID"):
        if value := os.environ.get(key):
            return value
    raise ValueError("缺少认证凭证：请设置环境变量 TMP_LX_UUID 或 WPS_SID")


def _is_numeric_id(file_id: str) -> bool:
    """纯数字 ID 属 v5 体系，v7 接口不认。"""
    try:
        int(str(file_id).strip())
        return True
    except (TypeError, ValueError):
        return False


def _resolve_v7_id_from_v5(file_id: str) -> tuple[str, str]:
    """v5 数字 ID → (v7 真实文件 ID, drive_id)。

    v5 的 fileinfo 换不出 v7 字符串 ID，但会给 link_id，
    可经 /v7/links/{id}/meta 换出。

    返回值按两段各自独立降级，调用方据需要判断：
      - 换出文件 ID → (file_id, drive_id or "")，盘 ID 可继续用 v5 groupid 兜底；
      - 换不出文件 ID → ("", drive_id or "")，调用方必须按失败处理。
    失败不等于“没有盘 ID”，两件事不在此处合并。
    """
    from kdocs import _get

    client = _get()
    try:
        drive_id, meta = client._find_meta_v5(file_id)
    except Exception:
        return "", ""
    link_id = str((meta or {}).get("link_id") or "")
    if not link_id:
        return "", drive_id or ""
    try:
        from wps_http import WpsSession

        base = (os.environ.get("WPS_API_BASE") or "https://api.wps.cn").rstrip("/")
        response = WpsSession(_resolve_sid()).get(
            f"{base}/v7/links/{link_id}/meta"
        )
    except Exception:
        return "", drive_id or ""
    if response.get("code") != 0:
        return "", drive_id or ""
    data = response.get("data") or {}
    v7_file_id = str(data.get("file_id") or "")
    v7_drive_id = str(data.get("drive_id") or "")
    return v7_file_id, (v7_drive_id or drive_id or "")


def _resolve_drive_id(folder_id: str) -> str:
    """解析目录所在盘 ID（仅限非数字 ID）。

    数字目录的转换在 `list_folder_files` 入口完成，到这里时 folder_id 已是
    v7 文件 ID（或根本就不是数字 ID），不再重复走 v5 分流。
    """
    if folder_id in _drive_id_cache:
        return _drive_id_cache[folder_id]
    if folder_id == "0":
        from kdocs import _get

        drive_id = _get()._resolve_drive_id("private")
    else:
        from wps_http import WpsSession

        base = (os.environ.get("WPS_API_BASE") or "https://api.wps.cn").rstrip("/")
        meta: dict = {}
        response = WpsSession(_resolve_sid()).get(
            f"{base}/v7/files/{folder_id}/meta", response_meta=meta
        )
        if response.get("code") == 0:
            drive_id = (response.get("data") or {}).get("drive_id", "")
        else:
            # 预检失败时保留上游原因：写死“请确认 folder_id 正确且有访问权限”
            # 会把限频、登录失效和网关故障都说成权限问题。
            # 该分支在 master 上抛 ValueError，调用方可能按 ValueError 捕获；
            # 换基类会改变既有契约，这里沿用 UpstreamValueError。
            # 失败字段（含 hint）与非 JSON 判定都交给共享提取器。
            diagnostics, detail = failure_diagnostics(
                response, response_meta=meta, stage="v7 folder meta"
            )
            # 与 drive get-file-info 共用同一个端点已确认的映射。
            permission_type = v7_metadata_error_type(response.get("code"))
            if permission_type:
                diagnostics["upstream_error_type"] = permission_type
            raise UpstreamValueError(
                f"无法获取 folder_id={folder_id} 的元数据: "
                + (detail or f"错误码 {response.get('code')}"),
                diagnostics,
            )
        if not drive_id:
            # 调用成功但响应缺项，与“请求失败”是两回事，分开口径。
            raise UpstreamValueError(
                f"folder_id={folder_id} 的元数据响应缺少 drive_id",
                {
                    "stage": "v7 folder meta",
                    "http_status": meta.get("http_status"),
                    "request_id": meta.get("request_id"),
                },
            )
    _drive_id_cache[folder_id] = drive_id
    return drive_id


def _payload(**kwargs: Any) -> dict:
    return {key: value for key, value in kwargs.items() if value is not None}


def _call(
    service: str, action: str, payload: dict, *, message: Optional[str] = None
) -> dict:
    raw, exit_code, stderr = _run_kdocs_cli(service, action, payload)
    result = normalize_response(raw, exit_code=exit_code, stderr=stderr)
    if result["success"] and message:
        result["message"] = message
    return result


def _time(value: Any) -> Optional[str]:
    try:
        timestamp = int(value)
    except (TypeError, ValueError):
        return value if isinstance(value, str) and value else None
    if timestamp <= 0:
        return None
    if timestamp > 10**12:
        timestamp //= 1000
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _item(
    item: dict, *, include_parent: bool = True, prefer_real_file_id: bool = False
) -> dict:
    from kdocs import _append_link_params

    row = dict(item)
    if isinstance(row.get("file"), dict):
        for key, value in row.pop("file").items():
            row.setdefault(key, value)
    if prefer_real_file_id:
        # v7 原始条目用 `id` 表示真实 ID，`link_id` 是分享 ID；取后者列目录会失败。
        file_id = row.get("id") or row.get("file_id")
    else:
        # 其余命令保持既有取值顺序，不改变旧返回。
        file_id = row.get("file_id") or row.get("link_id") or row.get("id")
    name = row.get("name") or ""
    result = {
        key: value
        for key, value in (
            ("file_id", file_id),
            ("name", name),
            ("type", row.get("type")),
            ("drive_id", row.get("drive_id")),
        )
        if value not in (None, "")
    }
    if include_parent and row.get("parent_id") not in (None, ""):
        result["parent_id"] = row["parent_id"]
    link_url = _append_link_params(str(row.get("link_url") or ""), name)
    if link_url:
        result["link_url"] = link_url
    for key in ("ctime", "mtime", "otime"):
        if value := _time(row.get(key)):
            result[key] = value
    for key in ("file_src", "highlights"):
        if row.get(key) is not None:
            result[key] = row[key]
    return result


def _items(
    data: Any, *, latest: bool = False, prefer_real_file_id: bool = False
) -> Any:
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return data
    result: dict[str, Any] = {
        "items": [
            _item(
                item,
                include_parent=not latest,
                prefer_real_file_id=prefer_real_file_id,
            )
            if isinstance(item, dict)
            else item
            for item in data["items"]
        ],
        "next_page_token": data.get("next_page_token", ""),
    }
    if "total" in data:
        result["total"] = data["total"]
    return result


def list_folder_files(
    folder_id: str,
    drive_id: Optional[str] = None,
    page_size: int = 100,
    page_token: Optional[str] = None,
    filter_type: Optional[str] = None,
    order: Optional[str] = None,
    order_by: Optional[str] = None,
    with_permission: Optional[bool] = None,
) -> dict:
    # 数字目录的唯一转换入口。`_resolve_drive_id` 不再处理数字 ID，
    # 避免两处各自判断 real_id / drive_id 而给出不一致的失败口径。
    # "0" 是根目录，不属 v5 数字 ID 体系。
    if folder_id != "0" and _is_numeric_id(folder_id):
        real_id, resolved_drive_id = _resolve_v7_id_from_v5(folder_id)
        if not real_id:
            return {
                "success": False,
                "error": (
                    f"文件夹 {folder_id} 是数字形态 ID，无法换出真实文件 ID，"
                    "因此不能直接列目录。"
                    "请改用真实文件 ID：前端引用应传 v7 file_id；"
                    "或先 drive search-files --keyword <文件夹名> --file-type folder 查找。"
                ),
            }
        folder_id = real_id
        # 调用方显式传入的盘 ID 优先；否则用换出的 v7 盘 ID，
        # 再退回 v5 的 groupid（企业目录常只有后者）。
        drive_id = drive_id or resolved_drive_id

    result = _call(
        "drive",
        "list-files",
        _payload(
            drive_id=drive_id or _resolve_drive_id(folder_id),
            parent_id=folder_id,
            page_size=page_size,
            page_token=page_token,
            filter_type=filter_type,
            order=order,
            order_by=order_by,
            with_permission=with_permission,
        ),
    )
    if result["success"] and result.get("data"):
        # 目录条目会被模型直接用作 --folder-id / --parent-ids / --file-id，
        # 因此文件和文件夹都取真实 ID，不返回分享 link_id。
        result["data"] = _items(result["data"], prefer_real_file_id=True)
        result["message"] = (
            f"获取到 {len((result['data'] or {}).get('items') or [])} 个文件"
        )
    return result


def list_latest_items(
    page_size: int = 20,
    page_token: Optional[str] = None,
    with_permission: Optional[bool] = None,
    with_link: Optional[bool] = None,
    include_exts: Optional[str] = None,
    exclude_exts: Optional[str] = None,
    include_creators: Optional[str] = None,
    exclude_creators: Optional[str] = None,
) -> dict:
    result = _call(
        "drive",
        "list-latest-items",
        _payload(
            page_size=page_size,
            page_token=page_token,
            with_permission=with_permission,
            with_link=with_link,
            include_exts=include_exts,
            exclude_exts=exclude_exts,
            include_creators=include_creators,
            exclude_creators=exclude_creators,
        ),
    )
    if result["success"] and result.get("data"):
        result["data"] = _items(result["data"], latest=True)
        result["message"] = (
            f"获取到 {len((result['data'] or {}).get('items') or [])} 条最近记录"
        )
    return result


def search_files(
    type: str = "all",
    page_size: int = 20,
    keyword: Optional[str] = None,
    page_token: Optional[str] = None,
    file_type: Optional[str] = None,
    file_exts: Optional[Any] = None,
    drive_ids: Optional[Any] = None,
    parent_ids: Optional[Any] = None,
    creator_ids: Optional[Any] = None,
    time_type: Optional[str] = None,
    start_time: Optional[int] = None,
    end_time: Optional[int] = None,
    with_permission: Optional[bool] = None,
    with_link: Optional[bool] = None,
    with_total: Optional[bool] = None,
    order: Optional[str] = None,
    order_by: Optional[str] = None,
    scope: Optional[Any] = None,
) -> dict:
    result = _call(
        "drive",
        "search-files",
        _payload(
            type=type,
            page_size=page_size,
            keyword=keyword,
            page_token=page_token,
            file_type=file_type,
            file_exts=file_exts,
            drive_ids=drive_ids,
            parent_ids=parent_ids,
            creator_ids=creator_ids,
            time_type=time_type,
            start_time=start_time,
            end_time=end_time,
            with_permission=with_permission,
            with_link=with_link,
            with_total=with_total,
            order=order,
            order_by=order_by,
            scope=scope,
        ),
    )
    if result["success"]:
        # 搜索结果同样会被模型用于下钻或读取，文件和文件夹都取真实 ID。
        result["data"] = _items(result["data"], prefer_real_file_id=True)
        result["message"] = (
            f"搜索到 {len((result['data'] or {}).get('items') or [])} 个结果"
        )
    return result


def rename_file(file_id: str, dst_name: str, drive_id: Optional[str] = None) -> dict:
    return _call(
        "drive",
        "rename-file",
        _payload(file_id=file_id, dst_name=dst_name, drive_id=drive_id),
        message=f"已重命名为 {dst_name}",
    )


def copy_file(
    file_id: str,
    dst_parent_id: str,
    dst_drive_id: Optional[str] = None,
    drive_id: Optional[str] = None,
) -> dict:
    """复制文件到指定目录。

    ``dst_parent_id`` 为必填，``dst_drive_id`` 放到它之后并给默认值：原先
    ``dst_drive_id`` 虽标注 ``Optional`` 却无默认值，仍是必填位置参数，省略即
    ``TypeError``。现省略时由上游按 ``dst_parent_id`` 解析；``dst_parent_id="0"``
    为盘根、上游无法推断盘，由 CLI 层先校验拒绝。
    """
    return _call(
        "drive",
        "copy-file",
        _payload(
            file_id=file_id,
            dst_drive_id=dst_drive_id,
            dst_parent_id=dst_parent_id,
            drive_id=drive_id,
        ),
        message="文件复制成功",
    )


def save_as_file(
    file_id: str,
    dst_drive_id: str,
    dst_parent_id: str,
    drive_id: Optional[str] = None,
    name: Optional[str] = None,
    on_name_conflict: Optional[str] = None,
) -> dict:
    return _call(
        "drive",
        "save-as-file",
        _payload(
            file_id=file_id,
            dst_drive_id=dst_drive_id,
            dst_parent_id=dst_parent_id,
            drive_id=drive_id,
            name=name,
            on_name_conflict=on_name_conflict,
        ),
        message="另存为成功",
    )


def list_my_files(
    page_size: int = 50,
    page_token: Optional[str] = None,
) -> dict:
    """浏览我的云文档根目录。根目录不要用 list-files + parent_id="0"。"""
    result = _call(
        "drive",
        "list-my-files",
        _payload(page_size=page_size, page_token=page_token),
    )
    if result["success"] and result.get("data"):
        result["data"] = _items(result["data"])
        result["message"] = (
            f"获取到 {len((result['data'] or {}).get('items') or [])} 个文件"
        )
    return result


def list_deleted_files(
    page_size: int = 20,
    page_token: Optional[str] = None,
) -> dict:
    """获取回收站文件列表。items[].file_id 用于 restore_deleted_file 的 file_id，
    勿与 get_file_info 的 id 混用。"""
    result = _call(
        "drive",
        "list-deleted-files",
        _payload(page_size=page_size, page_token=page_token),
    )
    if result["success"] and result.get("data"):
        result["data"] = _items(result["data"])
        result["message"] = (
            f"获取到 {len((result['data'] or {}).get('items') or [])} 条回收站记录"
        )
    return result


def restore_deleted_file(file_id: str) -> dict:
    """将回收站文件还原到删除前的位置。file_id 须取自 list-deleted-files 的 items[].file_id。"""
    return _call(
        "drive",
        "restore-deleted-file",
        _payload(file_id=file_id),
        message="文件已还原到删除前的位置",
    )


def _main(argv: list[str]) -> int:
    if argv != ["--print-cli-path"]:
        print("用法: kdocs_bridge.py --print-cli-path", file=sys.stderr)
        return 2
    try:
        print(_ensure_kdocs_cli())
    except (RuntimeError, OSError) as e:
        print(f"kdocs-cli 解析失败: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
