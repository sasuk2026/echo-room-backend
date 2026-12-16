"""
wps_diagnostics.py — 失败诊断字段的承载与搬运。

只定义「诊断字段有哪些、怎么放进去」，不判断成败、不产出文案、不做码映射。
"""

from __future__ import annotations

import re
import urllib.parse
from typing import Any, Optional

# CLI 失败输出的诊断字段及固定顺序。未取到值的字段一律省略，不补默认值。
DIAGNOSTIC_FIELDS = (
    "stage",
    "http_status",
    "request_id",
    "upstream_code",
    "upstream_errno",
    "upstream_result",
    "upstream_message",
    "upstream_error_type",
    "hint",
    "exit_code",
)


class _Diagnosed:
    """给异常附加结构化诊断的公共部分。

    诊断放在 attributes 里，不塞进异常消息，由失败出口决定是否输出。
    """

    diagnostics: dict[str, Any]

    def _init_diagnostics(self, diagnostics: Optional[dict]) -> None:
        self.diagnostics = diagnostics or {}


class UpstreamValueError(ValueError, _Diagnosed):
    """携带诊断的 ValueError 子类，保持调用方原有的捕获契约。"""

    def __init__(self, message: str, diagnostics: Optional[dict] = None):
        super().__init__(message)
        self._init_diagnostics(diagnostics)


class UpstreamRuntimeError(RuntimeError, _Diagnosed):
    """携带诊断的 RuntimeError 子类，保持调用方原有的捕获契约。

    这些位置常有 `except RuntimeError` 的降级分支（如创建文档后清理空段落），
    换成别的基类会把「告警」升格为「整体失败」。
    """

    def __init__(self, message: str, diagnostics: Optional[dict] = None):
        super().__init__(message)
        self._init_diagnostics(diagnostics)


# 处理子进程自由文本里的绝对 HTTP(S) 地址：kdocs-cli 的报错堆栈会带出它自己
# 请求的 URL，下载地址可能含 token/expires。这些文本没有结构化字段可依，只能按
# URL 形态处理，一律只保留主机与路径。
#
# 终止符排除单引号、方括号、圆括号，因为它们在合法 URL 里会出现（IPv6 字面量、
# 文件名含撇号）；若按单引号断开，query 里的凭证会漏出。双引号必须断开，否则紧凑
# JSON 日志（{"url":"…","reason":"…"}）会把 reason 一起吃进去。
_ABSOLUTE_URL = re.compile(r"""https?://[^\s<>"`，。；：、）】]+""", re.I)


def _split_safely(url: str):
    """解析 URL；畸形输入返回 None。

    `.port` 在端口非数字时会抛 ValueError。脱敏本身绝不能吞掉失败结果。
    """
    try:
        return urllib.parse.urlsplit(url)
    except ValueError:
        return None


def redact_free_text_urls(text: Any) -> Any:
    """隐去自由文本中绝对 HTTP(S) URL 的 userinfo、query 与 fragment。

    只用于子进程原始输出（stderr、非 JSON stdout）。保留主机与路径，便于定位
    失败资源；畸形输入原样返回，绝不因处理本身抛异常吞掉失败结果。
    """
    if not isinstance(text, str) or "http" not in text.lower():
        return text

    def _strip(match):
        raw = match.group(0)
        tail = ""
        # 剥掉尾部标点与包裹引号，只剥最后一个字符，保留 O'Brien 这类内部撇号。
        while raw and raw[-1] in ".,;:!?'」』":
            tail = raw[-1] + tail
            raw = raw[:-1]
        parsed = _split_safely(raw)
        if parsed is None or not parsed.scheme or not parsed.netloc:
            return "[已隐去的外部地址]" + tail
        try:
            host = parsed.hostname or ""
            port = parsed.port
        except ValueError:
            return "[已隐去的外部地址]" + tail
        if not host:
            return "[已隐去的外部地址]" + tail
        # IPv6 字面量在 hostname 里已去方括号，重建时必须补回。
        if ":" in host:
            host = f"[{host}]"
        netloc = f"{host}:{port}" if port else host
        return f"{parsed.scheme}://{netloc}{parsed.path or '/'}" + tail

    return _ABSOLUTE_URL.sub(_strip, text)


_XML_CODE = re.compile(r"<Code>\s*([^<\s]+)\s*</Code>")


_UNSET: Any = object()


def storage_error_code(response: Any, payload: Any = _UNSET) -> Optional[int | str]:
    """从对象存储失败响应里提取业务码，取不到返回 None。

    只取码不取消息：S3 兼容存储的正文里，`<Message>` / `message` 常含
    StringToSign 与签名字串，回传即泄凭证。

    返回值保留上游类型（数字/字符串）。布尔、对象、数组一律不返回。

    payload: 调用点已解析的 JSON。显式传入（即使为 None）表示调用方已解析过，
    不再二次 json()；只有未传参时才自行解析。
    """
    if response is None:
        return None
    if payload is _UNSET:
        try:
            payload = response.json()
        except Exception:
            payload = None
    if isinstance(payload, dict):
        for key in ("Code", "code"):
            value = payload.get(key)
            # bool 是 int 的子类，必须显式排除，否则 True 会被当成错误码 1。
            if isinstance(value, bool):
                continue
            if isinstance(value, int) or (isinstance(value, str) and value):
                return value
        return None
    text = getattr(response, "text", "") or ""
    match = _XML_CODE.search(text)
    return match.group(1) if match else None


# v7 文件接口的通用权限拒绝码。只补标准类型，不写 error_type="permission"
# （后者需要文件 ACL 的证据）。
V7_COMMON_NO_PERMISSION_CODE = 403000001
V7_PERMISSION_ERROR_TYPE = "PermissionDenied"


def v7_metadata_error_type(code: Any) -> Optional[str]:
    """把 v7 接口的 403000001 映射成通用权限拒绝类型，其余返回 None。"""
    if code == V7_COMMON_NO_PERMISSION_CODE and not isinstance(code, bool):
        return V7_PERMISSION_ERROR_TYPE
    return None


# 对外序列化异常类型时使用的基类名：内部子类只携带诊断，不改变对外契约。
UPSTREAM_PUBLIC_BASE = {
    UpstreamValueError: "ValueError",
    UpstreamRuntimeError: "RuntimeError",
}

# 仅供模块间传递的内部控制键，不属于 CLI 输出契约。
_INTERNAL_KEYS = frozenset({"_no_upstream_fields", "no_upstream_fields", "_http_status"})


def failure_diagnostics(
    resp: dict,
    *,
    response_meta: Optional[dict] = None,
    stage: Optional[str] = None,
) -> tuple[dict, Optional[str]]:
    """按响应来源组装失败诊断，返回 (diagnostics, 可读错误)。

    - `response_meta["no_upstream_fields"]`：响应体不是 JSON，只输出阶段、
      HTTP 状态与请求 ID，不回传网关正文；可读错误为 `HTTP <状态>`。
    - 其余：响应体就是上游报文，照抄其中的业务字段。可读错误取
      msg/message，缺失返回 None 由调用点兜底。
    """
    meta = response_meta or {}
    if meta.get("no_upstream_fields"):
        status = meta.get("http_status")
        diagnostics: dict = {"stage": stage, "http_status": status}
        if meta.get("request_id"):
            diagnostics["request_id"] = meta["request_id"]
        return diagnostics, (f"HTTP {status}" if status else "请求失败")

    diagnostics: dict = {"stage": stage}
    if meta.get("http_status") is not None:
        diagnostics["http_status"] = meta["http_status"]
    if meta.get("request_id"):
        diagnostics["request_id"] = meta["request_id"]
    for key in ("code", "errno", "result"):
        if key in resp:
            diagnostics[f"upstream_{key}"] = resp[key]
    message = resp.get("msg") or resp.get("message")
    if message:
        diagnostics["upstream_message"] = message
    if resp.get("hint"):
        diagnostics["hint"] = resp["hint"]
    return diagnostics, (message or None)


def clean_diagnostics(diagnostics: Optional[dict]) -> dict:
    """去掉空值与内部控制键。`0` 是合法的 errno/code，必须保留。"""
    if not diagnostics:
        return {}
    return {
        key: value
        for key, value in diagnostics.items()
        if value is not None and value != "" and key not in _INTERNAL_KEYS
    }


def attach_diagnostics(result: dict, diagnostics: Optional[dict]) -> dict:
    """把诊断并入结果 dict，已知字段按 DIAGNOSTIC_FIELDS 排序，未知键附在后面。"""
    cleaned = clean_diagnostics(diagnostics)
    if not cleaned:
        return result
    for key in DIAGNOSTIC_FIELDS:
        if key in cleaned:
            result[key] = cleaned[key]
    for key, value in cleaned.items():
        if key not in result:
            result[key] = value
    return result


def exception_diagnostics(
    exc: BaseException, captured: Optional[dict] = None
) -> dict:
    """合并请求期间采集的传输信息与异常自带的诊断。

    异常自带的非空诊断优先（现场取到的值）；但异常里的空字段不能抹掉已采集
    的值（否则 http_status=None 会覆盖实测 403）。
    """
    details = clean_diagnostics(getattr(exc, "diagnostics", None))
    for key, value in clean_diagnostics(captured).items():
        details.setdefault(key, value)
    return details
