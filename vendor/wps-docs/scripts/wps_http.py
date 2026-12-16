"""
wps_http.py — WPS 365 公共 HTTP 会话与基础客户端。
供 kdocs、ap、dbsheet 等子技能共享，无需单独实例化。

子技能引入方式（以 ap 为例）：
    import sys, os
    _shared = os.path.normpath(os.path.join(os.path.dirname(__file__), "..", "..", "scripts"))
    if _shared not in sys.path:
        sys.path.insert(0, _shared)
    from wps_http import WpsSession, BaseClient
"""

import ipaddress
import os
import re
import time
import urllib.parse
from typing import Any, Callable, Optional, TypeVar

import requests

_T = TypeVar("_T")

_UPLOAD_METHODS = frozenset({"PUT", "POST"})
_MAX_REDIRECTS = 5

# 响应里可能携带请求 ID 的头，按序取第一个命中的。
_REQUEST_ID_HEADERS = (
    "x-request-id",
    "x-kso-request-id",
    "request-id",
    "x-trace-id",
)


def request_id_from_headers(headers: Any) -> Optional[str]:
    """按 `_REQUEST_ID_HEADERS` 的顺序取请求 ID；取不到返回 None。

    kdocs / et / 共享层三处都需要这份取值逻辑，收成一个函数，
    避免各处各写一遍、漏掉 `x-kso-request-id` 之类的变体。
    """
    if not headers:
        return None
    for name in _REQUEST_ID_HEADERS:
        value = headers.get(name)
        if value:
            return value
    return None


def _capture_response_meta(
    response: requests.Response, meta: dict
) -> Optional[dict]:
    """把实测 HTTP 状态和可用的请求 ID 写入调用方提供的 dict。

    只在调用方显式传入 response_meta 时调用，避免改变既有调用的返回结构。
    业务正文仍由各方法按原逻辑解析，本函数只补充传输层事实。

    另外标记 `no_upstream_fields`：响应体不是 JSON 对象时，返回体里的
    `code`/`msg` 是本地产物，不是上游字段。调用点在输出诊断时据此省略
    `upstream_*`，但**不参与成败判定**（判错仍走返回体的 `code != 0`）。
    """
    meta["http_status"] = response.status_code
    payload = WpsSession._try_json(response)
    if payload is None:
        # 响应体不是 JSON 对象：返回体里的 code/msg 是本地占位，不是上游字段。
        # 调用点在输出诊断时据此省略 upstream_*，但**不参与成败判定**。
        meta["no_upstream_fields"] = True
    request_id = request_id_from_headers(response.headers)
    if request_id:
        meta["request_id"] = request_id
    # 返回本次已解析的正文，调用点直接复用，不必再调一次 response.json()。
    return payload


def _retry(
    fn: Callable[[], _T],
    *,
    max_attempts: int = 3,
    delay: float = 1.0,
    backoff: float = 2.0,
) -> _T:
    """带指数退避的重试，耗尽后 raise 最后一次异常。"""
    last_exc: BaseException | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            return fn()
        except Exception as e:
            last_exc = e
            if attempt < max_attempts:
                time.sleep(delay)
                delay *= backoff
    raise last_exc  # type: ignore


_V7_BASE = "https://api.wps.cn"
_V5_BASE = "https://365.kdocs.cn/3rd/drive"


def _resolve_sid() -> str:
    """从环境变量读取认证 SID，优先级：TMP_LX_UUID > WPS_SID。"""
    for key in ("TMP_LX_UUID", "WPS_SID"):
        val = os.environ.get(key)
        if val:
            return val
    raise ValueError("缺少认证凭证：请设置环境变量 TMP_LX_UUID 或 WPS_SID")


def _resolve_v7_base(override: Optional[str] = None) -> str:
    """解析 v7 API base URL，支持通过参数或 WPS_API_BASE 环境变量覆盖默认值。"""
    return (override or os.environ.get("WPS_API_BASE") or _V7_BASE).rstrip("/")


def _resolve_v5_base(override: Optional[str] = None) -> str:
    """解析 v5 API base URL，支持通过参数或 WPS_V5_API_BASE 环境变量覆盖默认值。"""
    return (override or os.environ.get("WPS_V5_API_BASE") or _V5_BASE).rstrip("/")


def _within(path: str, root: str) -> bool:
    """path 是否等于 root 或位于 root 之内（跨盘等不可比时返回 False）。"""
    try:
        return os.path.commonpath([root, path]) == root
    except ValueError:
        return False


def _denied_roots() -> list[str]:
    """禁止读写的根：技能包目录。

    技能包是官方只读程序目录，任何情况下都不允许读写（模型 `cd` 进技能包后 cwd
    就落在技能目录内，不排除会把官方技能包写坏）。来源有两条，互为兜底：
      - SKILL_PATH（宿主注入，os.pathsep 分隔的多路径）
      - 由本文件位置反推的 wps-docs 技能根（realpath(__file__) 上溯两级）
    后者覆盖 SKILL_PATH 未注入、或 SKILL_PATH 未 realpath 而 cwd 已被解析到
    另一路径别名（如 /home/... ↔ /app/...）的情况，避免技能目录被当成可写工作区。
    卷根（/ 或 C:\\）会让所有路径都落在排除范围内，视为配置异常并忽略。
    """
    candidates: list[str] = []
    for part in os.environ.get("SKILL_PATH", "").split(os.pathsep):
        part = part.strip()
        if part:
            candidates.append(part)
    try:
        # <技能包>/wps-docs/scripts/wps_http.py → <技能包>/wps-docs
        candidates.append(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
    except OSError:
        pass

    roots: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        real = os.path.realpath(os.path.abspath(candidate))
        # 卷根是配置异常，忽略；已收录的根不重复。
        if not real or real in seen or os.path.dirname(real) == real:
            continue
        seen.add(real)
        roots.append(real)
    return roots


def _workspace_hint() -> str:
    """报错提示用的工作区描述。

    WORKSPACE_DIR 优先；cwd 落在技能包等程序目录时不把它当作工作区，而是明说
    未检测到——否则报错会把技能目录说成可写工作区，误导模型写入官方技能包。
    """
    workspace = (os.environ.get("WORKSPACE_DIR") or "").strip()
    if workspace:
        return os.path.realpath(os.path.abspath(workspace))
    cwd = os.path.realpath(os.path.abspath(os.getcwd()))
    if any(_within(cwd, denied) for denied in _denied_roots()):
        return "未检测到工作区目录（WORKSPACE_DIR 未设置，且当前目录属于程序目录）"
    return cwd


def _primary_workspace() -> str:
    """默认可写工作区目录：WORKSPACE_DIR → cwd。

    两个用途：
      1. `--save-dir` 未传时的落盘目标（不用 cwd——模型 `cd` 进技能包时 cwd 就是
         技能目录，默认落盘会写坏技能包）。
      2. 路径被拒时的报错提示，告诉模型应该写到哪里。
    """
    return (os.environ.get("WORKSPACE_DIR") or "").strip() or os.getcwd()


def _allow_roots() -> list[str]:
    """本地读写允许根：WORKSPACE_DIR ∪ cwd，并排除技能包目录（SKILL_PATH）。

    WORKSPACE_DIR 由宿主注入，是工作区的权威来源；cwd 作兜底（宿主未注入
    WORKSPACE_DIR 时，cwd 通常是工作区本身）。两者都存在的场景下结果为并集：
      app-server bash / python、sandbox bash / python → WORKSPACE_DIR
      宿主未注入时 → cwd 兜底
    注意：若 WORKSPACE_DIR 缺省且 cwd 落在技能包内（模型 `cd` 进技能包），
    排除后允许根为空集合，此时会拒绝所有本地路径，不把官方技能包当成可写工作区。
    """
    roots: list[str] = []
    seen: set[str] = set()

    def _add(p: str) -> None:
        real = os.path.realpath(os.path.abspath(p))
        if real and real not in seen:
            seen.add(real)
            roots.append(real)

    workspace = (os.environ.get("WORKSPACE_DIR") or "").strip()
    if workspace:
        _add(workspace)
    _add(os.getcwd())

    denied = _denied_roots()
    return [r for r in roots if not any(_within(r, d) for d in denied)]


def resolve_workspace_path(path: str, *, must_exist: bool = False) -> str:
    """
    将路径规范到允许根目录内，防止任意文件读写。
    符号链接逃逸会在 realpath 后被 commonpath 拦截。
    允许根 = WORKSPACE_DIR ∪ cwd，技能包目录（SKILL_PATH）除外。
    """
    if not path or not isinstance(path, str):
        raise ValueError("路径不能为空")
    candidate = os.path.realpath(os.path.abspath(path))
    for root in _allow_roots():
        if _within(candidate, root):
            if must_exist and not os.path.exists(candidate):
                raise FileNotFoundError(f"文件不存在: {path}")
            return candidate
    raise ValueError(
        f"路径不在允许的工作区内: {path!r}。"
        f"本地文件只能读写工作区目录（{_workspace_hint()}），禁止写入技能包等程序目录；"
        f"相对路径以当前工作目录为基准，请优先使用绝对路径。"
    )


def safe_local_filename(file_name: str, fallback: str = "download.bin") -> str:
    """剥离路径成分，仅保留安全的单层文件名，防止目录穿越。"""
    if not file_name or not isinstance(file_name, str):
        return fallback
    name = os.path.basename(file_name.replace("\\", "/").strip())
    name = name.replace("\x00", "")
    if not name or name in (".", ".."):
        return fallback
    return name


def safe_join_dir(save_dir: str, file_name: str, fallback: str = "download.bin") -> str:
    """
    将 file_name 安全拼接到 save_dir 下。
    拒绝绝对路径、.. 穿越等会写出目录外的文件名。
    save_dir 本身也必须落在允许根目录内。
    """
    if not save_dir:
        raise ValueError("save_dir 不能为空")
    root = resolve_workspace_path(save_dir)
    safe_name = safe_local_filename(file_name, fallback=fallback)
    candidate = os.path.realpath(os.path.join(root, safe_name))
    try:
        common = os.path.commonpath([root, candidate])
    except ValueError as e:
        # 不同盘符等情况下 commonpath 会直接抛 ValueError
        raise ValueError(f"非法文件名，拒绝写入目录外: {file_name!r}") from e
    if common != root:
        raise ValueError(f"非法文件名，拒绝写入目录外: {file_name!r}")
    return candidate


_RESOURCE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def validate_resource_id(value: str, *, name: str = "id") -> str:
    """校验资源 ID 是否合法（仅字母数字 / 下划线 / 短横线，1-128 字符）。"""
    if not isinstance(value, str):
        raise ValueError(f"{name} 必须是字符串")
    if not _RESOURCE_ID_RE.match(value):
        raise ValueError(f"非法 {name}: {value!r}（仅允许字母数字/下划线/短横线，最长 128 字符）")
    return value


def path_segment(value: str | int, *, name: str = "id") -> str:
    """将值转为安全的 URL 路径片段。

    - int：转为字符串，拒绝负数
    - str：常见 WPS ID（字母数字/_/-，≤128）原样返回；
      其它字符在拒绝路径注入符号（/ \\ ? # % ..）后做 URL 编码，
    """
    if isinstance(value, int):
        if value < 0:
            raise ValueError(f"非法 {name}: {value}（不允许负数）")
        return str(value)
    s = str(value).strip()
    if not s:
        raise ValueError(f"非法 {name}: 空字符串")
    if _RESOURCE_ID_RE.match(s):
        return s
    for ch in ("/", "\\", "?", "#", "%"):
        if ch in s:
            raise ValueError(f"非法 {name}: {value!r}（包含不允许的字符: {ch!r}）")
    if ".." in s:
        raise ValueError(f"非法 {name}: {value!r}（包含不允许的字符: '..'）")
    return urllib.parse.quote(s, safe="")


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def validate_outbound_url(url: str) -> str:
    """
    校验出站 URL，缓解 SSRF：
      - 仅允许 http/https
      - 禁止 URL 内嵌用户名密码
      - 禁止 localhost / 云元数据主机名
      - 禁止直接使用回环、链路本地、私网、保留段等 IP 字面量
      - 检查 URL 中的字面量 IP

    限制：仅检查 URL 中的字面量 IP；hostname 为域名时不做 DNS 解析后的
    resolved IP 二次校验（例如 evil.com → 169.254.169.254 无法拦截）。
    当前上传/下载 URL 多来自 WPS 服务端，风险较低；若需增强可在解析阶段补校验。
    """
    if not url or not isinstance(url, str):
        raise ValueError("无效的出站 URL")
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"不允许的 URL scheme: {parsed.scheme or '(empty)'}")
    if parsed.username or parsed.password:
        raise ValueError("出站 URL 不允许包含用户名/密码")
    host = parsed.hostname
    if not host:
        raise ValueError("出站 URL 缺少 host")
    host_l = host.lower().rstrip(".")
    if (
        host_l == "localhost"
        or host_l.endswith(".localhost")
        or host_l.endswith(".local")
        or host_l in ("metadata", "metadata.google.internal")
    ):
        raise ValueError(f"禁止访问的 host: {host}")
    try:
        ip = ipaddress.ip_address(host_l)
    except ValueError:
        return url.strip()
    if _is_blocked_ip(ip):
        raise ValueError(f"禁止访问的 IP: {host}")
    return url.strip()


def _request_with_redirect_guard(
    session: requests.Session,
    method: str,
    url: str,
    *,
    timeout: float,
    **kwargs,
) -> requests.Response:
    """发送请求并在每次跳转前重新校验 Location，防止重定向绕过 SSRF 检查。"""
    current = validate_outbound_url(url)
    for _ in range(_MAX_REDIRECTS + 1):
        resp = session.request(
            method,
            current,
            timeout=timeout,
            allow_redirects=False,
            **kwargs,
        )
        if not resp.is_redirect:
            return resp
        loc = resp.headers.get("Location")
        if not loc:
            return resp
        current = validate_outbound_url(urllib.parse.urljoin(current, loc))
    raise ValueError(f"重定向次数超过限制 ({_MAX_REDIRECTS})")


class WpsSession:
    """
    WPS 365 底层 HTTP 会话，统一管理认证 Cookie 和公共请求头。
    所有出站请求均经此对象发出，业务层无需关心凭证细节。

    参数：
        sid           认证 Cookie 值（wps_sid）
        base_url      若传入，get/post 的路径会自动加上此前缀（用于 path-based 路由）
        csrf          是否同时写入 csrf Cookie（默认 True）
        extra_headers 额外请求头，会覆盖同名的公共头
    """

    _BASE_HEADERS = {
        "Origin": "https://365.kdocs.cn",
        "Referer": "https://365.kdocs.cn/",
    }

    def __init__(
        self,
        sid: str,
        base_url: str = "",
        *,
        csrf: bool = True,
        extra_headers: Optional[dict] = None,
    ):
        self._base = base_url.rstrip("/") if base_url else ""
        self._http = requests.Session()
        # 限定 Cookie 域，避免跟随跨站重定向时把凭证带到任意 host
        for domain in (".kdocs.cn", ".wps.cn"):
            self._http.cookies.set("wps_sid", sid, domain=domain, path="/")
            if csrf:
                self._http.cookies.set("csrf", sid, domain=domain, path="/")
        hdrs = dict(self._BASE_HEADERS)
        if extra_headers:
            hdrs.update(extra_headers)
        self._http.headers.update(hdrs)

    def _abs_url(self, url_or_path: str) -> str:
        if url_or_path.startswith(("http://", "https://")):
            return url_or_path
        if self._base:
            return f"{self._base}{url_or_path}"
        return url_or_path

    @staticmethod
    def _try_json(r: requests.Response) -> Optional[dict]:
        """尝试把响应体解析为 JSON 对象；非 JSON / 非对象 / 空体时返回 None。"""
        if not r.content:
            return None
        try:
            data = r.json()
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    def _parse(self, r: requests.Response) -> dict:
        return self._body_from(r, self._try_json(r))

    @staticmethod
    def _body_from(r: requests.Response, parsed: Optional[dict]) -> dict:
        """按 `_parse` 的规则包装已解析结果，避免对同一响应重复 json()。"""
        if parsed is not None:
            return parsed
        if not r.content:
            return {}
        # 与基线逐字一致：非 JSON 时用 code=-1 + 固定文案 + 正文片段。
        return {"code": -1, "msg": "非JSON响应", "text": (r.text or "")[:500]}

    @staticmethod
    def _normalize_params(params: Optional[dict]) -> Optional[dict]:
        """将 bool 值转为小写字符串（requests 默认大写，部分 WPS 接口不认）。"""
        if not params:
            return params
        result = {}
        for k, v in params.items():
            if v is None:
                continue
            if isinstance(v, bool):
                result[k] = "true" if v else "false"
            elif isinstance(v, list):
                result[k] = [("true" if i is True else "false" if i is False else i) for i in v]
            else:
                result[k] = v
        return result

    def get(
        self,
        url_or_path: str,
        params: Optional[dict] = None,
        *,
        response_meta: Optional[dict] = None,
    ) -> dict:
        """GET 请求。设置了 base_url 时 url_or_path 为相对路径，否则为完整 URL。

        response_meta: 传入一个 dict 时，会把实测 HTTP 状态和可用的请求 ID 写入
        其中。返回结构不变，需诊断的调用点自行读取该 dict。
        """
        url = self._abs_url(url_or_path)
        resp = _request_with_redirect_guard(
            self._http,
            "GET",
            url,
            headers={"Content-Type": "application/json"},
            params=self._normalize_params(params),
            timeout=30,
        )
        parsed = (
            _capture_response_meta(resp, response_meta)
            if response_meta is not None
            else self._try_json(resp)
        )
        if resp.status_code >= 400:
            # 4xx（参数/权限错误）服务端仍会返回业务 code/msg，优先采用。
            if parsed is not None:
                return parsed
            # 非 JSON 时保持基线形状；「本次没有上游业务字段」只进 response_meta。
            return {
                "code": -1,
                "msg": f"HTTP {resp.status_code}",
                "text": (resp.text or "")[:500],
            }
        return self._body_from(resp, parsed)

    def post(
        self,
        url_or_path: str,
        body: Optional[dict] = None,
        params: Optional[dict] = None,
        *,
        response_meta: Optional[dict] = None,
    ) -> dict:
        """JSON POST 请求。response_meta 语义同 get。"""
        url = self._abs_url(url_or_path)
        resp = _request_with_redirect_guard(
            self._http,
            "POST",
            url,
            headers={"Content-Type": "application/json"},
            json=body,
            params=params,
            timeout=30,
        )
        parsed = (
            _capture_response_meta(resp, response_meta)
            if response_meta is not None
            else self._try_json(resp)
        )
        return self._body_from(resp, parsed)

    def post_form(
        self,
        url_or_path: str,
        body: str,
        headers: Optional[dict] = None,
        *,
        response_meta: Optional[dict] = None,
    ) -> dict:
        """提交已编码的表单，不重复编码、不重试，并保留 HTTP 状态。

        保留原有的 `_http_status` 注入（调用点按它判错），同时按需把同一次
        响应的元数据写入 response_meta，供失败出口筛选诊断。
        """
        response = _request_with_redirect_guard(
            self._http,
            "POST",
            self._abs_url(url_or_path),
            headers={
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                **(headers or {}),
            },
            data=body,
            timeout=30,
        )
        parsed = (
            _capture_response_meta(response, response_meta)
            if response_meta is not None
            else self._try_json(response)
        )
        result = self._body_from(response, parsed)
        result["_http_status"] = response.status_code
        return result

    def put(self, url_or_path: str, body: Optional[dict] = None, params: Optional[dict] = None) -> dict:
        """JSON PUT 请求。"""
        url = self._abs_url(url_or_path)
        return self._parse(
            _request_with_redirect_guard(
                self._http,
                "PUT",
                url,
                headers={"Content-Type": "application/json"},
                json=body,
                params=params,
                timeout=30,
            )
        )

    def upload(self, url: str, data: bytes, method: str = "PUT") -> requests.Response:
        """上传原始字节到指定 URL（Content-Type: application/octet-stream）。"""
        verb = (method or "PUT").upper()
        if verb not in _UPLOAD_METHODS:
            raise ValueError(f"不允许的上传 HTTP method: {method!r}（仅支持 PUT/POST）")
        return _request_with_redirect_guard(
            self._http,
            verb,
            url,
            headers={"Content-Type": "application/octet-stream"},
            data=data,
            timeout=120,
        )

    def download(self, url: str) -> requests.Response:
        """从指定 URL 下载文件字节流（校验 URL，防止 SSRF）。"""
        return _request_with_redirect_guard(self._http, "GET", url, timeout=120)


class BaseClient:
    """
    WPS 365 客户端基类。
    统一处理认证凭证读取、v7 base URL 解析和 WpsSession 初始化。
    子类通过 super().__init__() 完成通用设置，再按需扩展业务方法。

    初始化后可用属性：
        self._sid  认证 SID 字符串
        self._v7   v7 API base URL（已去除尾部 /）
        self._s    WpsSession 实例

    参数：
        base_url      覆盖 v7 base URL（默认读 WPS_API_BASE 环境变量或 api.wps.cn）
        session_base  传给 WpsSession 的 base_url（用于 path-based 路由，如 dbsheet）
        csrf          是否注入 csrf Cookie（默认 True）
        extra_headers 传给 WpsSession 的额外请求头
    """

    _V7_BASE = _V7_BASE
    _V5_BASE = _V5_BASE

    def __init__(
        self,
        base_url: Optional[str] = None,
        *,
        session_base: str = "",
        csrf: bool = True,
        extra_headers: Optional[dict] = None,
    ):
        self._sid = _resolve_sid()
        self._v7 = _resolve_v7_base(base_url)
        self._s = WpsSession(
            self._sid,
            session_base or "",
            csrf=csrf,
            extra_headers=extra_headers,
        )
