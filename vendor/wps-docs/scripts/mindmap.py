"""WPS 原生思维导图的输入解析、格式转换和上传客户端。"""
from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse
from uuid import uuid4

import requests

from wps_http import (
    BaseClient,
    _resolve_v5_base,
    path_segment,
    resolve_workspace_path,
    safe_local_filename,
)
from wps_diagnostics import (
    DIAGNOSTIC_FIELDS,
    attach_diagnostics,
    exception_diagnostics,
    failure_diagnostics,
)


# 客户端读取/解压预算，防止本地资源消耗过大；不是平台或文件格式上限。
_MAX_MM_INPUT_BYTES = 5 * 1024 * 1024
# 客户端发送预算，按双重 URL 编码后的完整表单字节计数；不是接口上限。
# 2026-10-21 diagrams/import 临时导入实测：约 1/5/10/15 MiB 均返回 success，
# 其中 10/15 MiB 耗时约 5.8/7.7 秒；约 20/25 MiB 触发 30 秒读取超时。
# 超时不能证明平台硬上限；暂取 10 MiB 留余量，输入预算与发送预算不按固定比例换算。
_MAX_MM_POST_BYTES = 10 * 1024 * 1024
# 为递归解析和 JSON 序列化预留栈余量的保守值，非平台层数或渲染能力限制。
# 同次接口实测接受 200/300 层及 2 万节点扁平图（约 4.20 MiB，2.2 秒）；未验证编辑器渲染。
_MAX_MM_DEPTH = 200
_MERMAID_SUFFIXES = frozenset({".mmd", ".mermaid"})
_MINDMAP_SUFFIXES = frozenset({".mm", ".xmind"}) | _MERMAID_SUFFIXES
_PROCESSON_IMPORT_URL = "https://wps.processon.com/diagrams/import"
_PROCESSON_IMPORT_PAGE = (
    "https://wps.processon.com/wps2021/import/import.html?"
    "from=po&filetype=mind&isdark=false&v=2.0"
)
_MM_IMPORT_HEADERS = {
    "Referer": _PROCESSON_IMPORT_PAGE,
    "X-Requested-With": "XMLHttpRequest",
}


class MMError(ValueError):
    """思维导图流程的失败，带 Skill 处置标记与可选上游诊断。

    error_type 是处置标记（create_failed / write_state_unknown /
    partial_success / invalid_file），不是上游错误类型；上游标准类型若已确认，
    放在 diagnostics 的 upstream_error_type 里。
    """

    def __init__(
        self,
        error_type: str,
        message: str,
        diagnostics: dict | None = None,
    ):
        super().__init__(message)
        self.error_type = error_type
        self.diagnostics: dict[str, Any] = diagnostics or {}


def _mm_result(
    success: bool,
    data: Any = None,
    message: str = "",
    *,
    error: str = "",
    error_type: str = "",
    diagnostics: dict | None = None,
) -> dict:
    result: dict[str, Any] = {"success": success}
    if data is not None:
        result["data"] = data
    if message:
        result["message"] = message
    if error:
        result["error"] = error
    if error_type:
        result["error_type"] = error_type
    return attach_diagnostics(result, diagnostics)


def _check_mm_depth(depth: int) -> None:
    if depth > _MAX_MM_DEPTH:
        raise MMError("invalid_file", f"思维导图节点层级超过客户端 {_MAX_MM_DEPTH} 层保护上限")


def _mm_node_definition(
    element: ET.Element, parent_id: str | None = None, *, depth: int = 1
) -> dict:
    _check_mm_depth(depth)
    title = element.get("TEXT")
    if not isinstance(title, str) or not title.strip():
        raise MMError("invalid_file", ".mm 节点缺少非空 TEXT")

    node_id = "root" if parent_id is None else str(uuid4())
    node = {"id": node_id, "title": title, "children": []}
    if parent_id is not None:
        node["parent"] = parent_id
    node["children"] = [
        _mm_node_definition(child, node_id, depth=depth + 1)
        for child in element
        if child.tag == "node"
    ]
    return node


def _xmind_node_definition(
    topic: dict, parent_id: str | None = None, *, depth: int = 1
) -> dict:
    _check_mm_depth(depth)
    title = topic.get("title")
    if not isinstance(title, str) or not title.strip():
        raise MMError("invalid_file", ".xmind 主题缺少非空标题")

    node_id = "root" if parent_id is None else str(uuid4())
    node = {"id": node_id, "title": title, "children": []}
    if parent_id is not None:
        node["parent"] = parent_id

    raw_children = topic.get("children", {})
    if raw_children is None:
        raw_children = {}
    if not isinstance(raw_children, dict):
        raise MMError("invalid_file", ".xmind 主题 children 格式无效")
    topics: list[dict] = []
    for child_group in raw_children.values():
        if not isinstance(child_group, list):
            continue
        if not all(isinstance(child, dict) for child in child_group):
            raise MMError("invalid_file", ".xmind 子主题格式无效")
        topics.extend(child_group)
    node["children"] = [
        _xmind_node_definition(child, node_id, depth=depth + 1) for child in topics
    ]
    return node


def _xml_local_name(element: ET.Element) -> str:
    return element.tag.rsplit("}", 1)[-1] if isinstance(element.tag, str) else ""


def _xmind_xml_node_definition(
    topic: ET.Element, parent_id: str | None = None, *, depth: int = 1
) -> dict:
    _check_mm_depth(depth)
    title_element = next(
        (child for child in topic if _xml_local_name(child) == "title"), None
    )
    title = "".join(title_element.itertext()).strip() if title_element is not None else ""
    if not title:
        raise MMError("invalid_file", ".xmind 主题缺少非空标题")

    node_id = "root" if parent_id is None else str(uuid4())
    node = {"id": node_id, "title": title, "children": []}
    if parent_id is not None:
        node["parent"] = parent_id

    child_topics: list[ET.Element] = []
    for children in topic:
        if _xml_local_name(children) != "children":
            continue
        for topic_group in children:
            if _xml_local_name(topic_group) == "topics":
                child_topics.extend(
                    child for child in topic_group if _xml_local_name(child) == "topic"
                )
    node["children"] = [
        _xmind_xml_node_definition(child, node_id, depth=depth + 1) for child in child_topics
    ]
    return node


def _read_xmind_definition(safe_path: Path) -> dict:
    try:
        with zipfile.ZipFile(safe_path) as archive:
            names = set(archive.namelist())
            member = "content.json" if "content.json" in names else "content.xml"
            if member not in names:
                raise MMError("invalid_file", ".xmind 缺少 content.json 或 content.xml")
            if archive.getinfo(member).file_size > _MAX_MM_INPUT_BYTES:
                raise MMError("invalid_file", ".xmind 导图内容超过 5 MiB")
            content = archive.read(member)
    except (OSError, zipfile.BadZipFile) as exc:
        raise MMError("invalid_file", ".xmind 不是有效的 XMind 文件") from exc

    if member == "content.json":
        try:
            sheets = json.loads(content.decode("utf-8-sig"))
        except RecursionError as exc:
            raise MMError("invalid_file", ".xmind content.json 嵌套过深") from exc
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MMError("invalid_file", ".xmind content.json 无法解析") from exc
        if not isinstance(sheets, list) or len(sheets) != 1:
            raise MMError("invalid_file", ".xmind 当前仅支持单画布，请先单独导出需要的画布后再上传")
        root_topic = sheets[0].get("rootTopic") if isinstance(sheets[0], dict) else None
        if not isinstance(root_topic, dict):
            raise MMError("invalid_file", ".xmind 缺少根主题")
        return _xmind_node_definition(root_topic)

    try:
        document = ET.fromstring(content)
    except ET.ParseError as exc:
        raise MMError("invalid_file", ".xmind content.xml 无法解析") from exc
    sheets = [child for child in document if _xml_local_name(child) == "sheet"]
    if len(sheets) != 1:
        raise MMError("invalid_file", ".xmind 当前仅支持单画布，请先单独导出需要的画布后再上传")
    roots = [child for child in sheets[0] if _xml_local_name(child) == "topic"]
    if len(roots) != 1:
        raise MMError("invalid_file", ".xmind 缺少根主题")
    return _xmind_xml_node_definition(roots[0])


def _finalize_mm_definition(definition: dict) -> dict:
    definition.update(
        {
            "leftChildren": [],
            "lines": {},
            "root": True,
            "theme": "basic",
            "structure": "mind_free",
        }
    )
    return definition


def _mermaid_node_title(text: str) -> str:
    # Shapes affect presentation only; FreeMind receives their text labels.
    for opening, closing in (("((", "))"), ("))", "(("), ("{{", "}}"),
                             ("[", "]"), ("(", ")"), (")", "(")):
        match = re.fullmatch(
            r"[^()[\]{}:]*?" + re.escape(opening) + r"(.*?)" + re.escape(closing),
            text, flags=re.DOTALL,
        )
        if match:
            title = match.group(1).strip()
            break
    else:
        if re.search(r"[()[\]{}]|::|-->|```", text):
            raise MMError("invalid_file", f"不支持的 Mermaid 节点语法: {text[:80]}")
        title = text.strip()
    if title.startswith('"'):
        if len(title) < 2 or not title.endswith('"') or '"' in title[1:-1]:
            raise MMError("invalid_file", "Mermaid 节点引号未闭合")
        title = title[1:-1]
        if title.startswith("`") and title.endswith("`"):
            title = title[1:-1]
    elif re.search(r'[()[\]{}"]', title):
        raise MMError("invalid_file", "Mermaid 节点括号不匹配；含特殊字符的标签请用双引号包裹")
    if not title.strip():
        raise MMError("invalid_file", "Mermaid 节点标题不能为空")
    return title


def _mermaid_to_freemind(text: str) -> str:
    """将 Mermaid mindmap 的文字和缩进层级转换为 FreeMind XML。"""
    if len(text.encode("utf-8")) > _MAX_MM_INPUT_BYTES:
        raise MMError("invalid_file", "思维导图文件超过 5 MiB")
    text = text.lstrip("\ufeff").strip()
    if text.startswith("```"):
        fenced = re.fullmatch(r"```(?:mermaid)?\s*\n(.*?)\n```", text, re.DOTALL)
        if not fenced:
            raise MMError("invalid_file", "Mermaid 代码块格式无效")
        text = fenced.group(1)
    lines = iter(enumerate(text.splitlines(), 1))
    document = ET.Element("map", version="1.0.1")
    stack: list[tuple[int, ET.Element]] = []
    header_seen = False
    for line_number, line in lines:
        label = line.strip()
        if not label or (label.startswith("%%") and not label.startswith("%%{")):
            continue
        if not header_seen:
            if label != "mindmap":
                raise MMError("invalid_file", "仅支持以 mindmap 开头的 Mermaid 思维导图")
            header_seen = True
            continue
        indent = len(line) - len(line.lstrip())
        # Quoted labels may span lines; remove source padding but preserve line breaks.
        if re.search(r'[\[({]"', label):
            while label.count('"') % 2:
                continuation = next(lines, None)
                if continuation is None:
                    raise MMError("invalid_file", "Mermaid 节点引号未闭合")
                label += "\n" + continuation[1].strip()
        while stack and indent <= stack[-1][0]:
            stack.pop()
        if not stack and len(document):
            raise MMError("invalid_file", f"Mermaid 第 {line_number} 行存在多个根节点")
        _check_mm_depth(len(stack) + 1)
        parent = stack[-1][1] if stack else document
        node = ET.SubElement(parent, "node", TEXT=_mermaid_node_title(label))
        stack.append((indent, node))
    if not len(document):
        raise MMError("invalid_file", "Mermaid 思维导图缺少根节点")
    return ET.tostring(document, encoding="unicode")


def _read_freemind_definition(text: str) -> dict:
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, flags=re.IGNORECASE):
        raise MMError(
            "invalid_file",
            "出于安全原因，当前不支持带 DTD 或实体声明的 .mm；请导出不含这些声明的文件后再上传",
        )
    try:
        document = ET.fromstring(text)
    except ET.ParseError as exc:
        raise MMError("invalid_file", f".mm XML 无法解析: {exc}") from exc
    roots = [child for child in document if child.tag == "node"] if document.tag == "map" else []
    if len(roots) != 1:
        raise MMError("invalid_file", ".mm 必须包含一个根节点")
    return _finalize_mm_definition(_mm_node_definition(roots[0]))


def _read_import_definition(
    file_path: str | None = None, *, mermaid: str | None = None
) -> tuple[Path, dict]:
    if (file_path is None) == (mermaid is None):
        raise MMError("invalid_file", "必须且只能提供 file_path 或 mermaid")
    if mermaid is not None:
        return Path("mindmap.mm"), _read_freemind_definition(_mermaid_to_freemind(mermaid))
    try:
        safe_path = Path(resolve_workspace_path(file_path, must_exist=True))
    except (OSError, ValueError) as exc:
        raise MMError("invalid_file", f"读取思维导图文件失败: {exc}") from exc
    suffix = safe_path.suffix.lower()
    if suffix not in _MINDMAP_SUFFIXES:
        raise MMError("invalid_file", "仅支持 .mm、.xmind、.mmd 或 .mermaid 文件")
    if safe_path.stat().st_size > _MAX_MM_INPUT_BYTES:
        raise MMError("invalid_file", "思维导图文件超过 5 MiB")
    if suffix == ".xmind":
        return safe_path, _finalize_mm_definition(_read_xmind_definition(safe_path))

    try:
        text = safe_path.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise MMError("invalid_file", "思维导图文本文件必须使用 UTF-8") from exc
    if suffix in _MERMAID_SUFFIXES:
        text = _mermaid_to_freemind(text)
    return safe_path, _read_freemind_definition(text)


class MMClient(BaseClient):
    def __init__(
        self,
        *,
        session: Any = None,
        kdocs_client: Any = None,
    ):
        if session is None:
            super().__init__()
        else:
            self._s = session
        self._kdocs_client = kdocs_client
        self._v5 = _resolve_v5_base()

    def _kdocs(self) -> Any:
        if self._kdocs_client is not None:
            return self._kdocs_client
        import kdocs

        return kdocs

    @staticmethod
    def _require_success(
        response: Any, stage: str, *, response_meta: Optional[dict] = None
    ) -> dict:
        """校验 ProcessOn / 旧版接口响应，失败抛 MMError（不带权限判定）。

        不再把 HTTP 403 或业务 code=403 直接当成文档 ACL 拒绝：该响应来自
        ProcessOn 导入和 v5 旧版接口，与文档 ACL 无关。失败只透传实际拿到的
        状态、result/errno/消息，由处置标记 create_failed 表示流程失败。

        **判错只用原有正文规则**（与基线逐条一致）：
          - 响应体自带的 `_http_status`（`post_form` 注入）非 2xx；
          - `code` 存在且不是 0/200；
          - `ok` 显式为 False。
        空体（HTTP 200/204 无正文）不算失败，继续走调用点原有的后续判定
        —— 例如 `new_empty` 空体应落到「响应缺少文件 ID」的 partial_success，
        而不是被诊断标记改判成状态未知。

        `response_meta` 只用于在**已经判定的失败**上补诊断，不参与成败判定。
        """
        if not isinstance(response, dict):
            raise MMError("create_failed", f"{stage} 返回无效响应")
        meta = response_meta or {}
        status = response.get("_http_status")
        code = response.get("code")
        message = response.get("msg") or response.get("message")

        if isinstance(status, int) and not isinstance(status, bool) and not 200 <= status < 300:
            diagnostics, _detail = failure_diagnostics(
                response, response_meta=meta, stage=stage
            )
            # 本分支已经点明「HTTP 状态异常」，文案直接用实测状态，
            # 不再拼 detail（非 JSON 时 detail 本身就是 "HTTP 403"，会重复）。
            # 上游消息仍在 diagnostics 的 upstream_message 里。
            raise MMError(
                "create_failed",
                f"{stage} HTTP 状态异常: {status}",
                diagnostics,
            )
        if code is not None and str(code) not in {"0", "200"}:
            diagnostics, detail = failure_diagnostics(
                response, response_meta=meta, stage=stage
            )
            raise MMError(
                "create_failed", f"{stage} 失败: {detail or message or code}", diagnostics
            )
        if response.get("ok") is False:
            diagnostics, _ = failure_diagnostics(
                response, response_meta=meta, stage=stage
            )
            raise MMError(
                "create_failed",
                f"{stage} 失败: {message or '业务状态失败'}",
                diagnostics,
            )
        return response

    @staticmethod
    def _file_name(source: Path, requested: str | None) -> str:
        raw = requested if requested is not None else f"{source.stem}.pof"
        if not isinstance(raw, str) or raw.strip() in ("", ".", ".."):
            raise MMError("invalid_file", "name 必须是普通文件名")
        if re.search(r'[\\/:*?"!<>|\x00-\x1f\x7f]', raw):
            raise MMError("invalid_file", '文件名不能包含 \\ / " : * ? ! < > | 或控制字符；请通过 --name 指定合法名称')
        name = safe_local_filename(raw.strip(), fallback="mindmap.pof")
        return name if name.lower().endswith(".pof") else f"{name}.pof"

    @staticmethod
    def _link_id(created: dict) -> str:
        direct = created.get("link_id")
        if direct not in (None, ""):
            return str(direct)
        link_url = created.get("link_url")
        if isinstance(link_url, str):
            parts = [part for part in urlparse(link_url).path.split("/") if part]
            if len(parts) == 2 and parts[0] == "l":
                return parts[1]
        return ""

    def create_doc(
        self, file_path: str | None = None, name: str | None = None, *, mermaid: str | None = None
    ) -> dict:
        """Create a native mind map through import → groups → new_empty → move."""
        try:
            source, definition = _read_import_definition(file_path, mermaid=mermaid)
            file_name = self._file_name(source, name)
            canonical = json.dumps(definition, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            import_form = "format=mind_free&def=" + quote(quote(canonical, safe=""), safe="")
            if len(import_form.encode("ascii")) > _MAX_MM_POST_BYTES:
                raise MMError("invalid_file", "编码后的上传请求体超过客户端 10 MiB 保护上限")
            import_meta: dict[str, Any] = {}
            imported = self._require_success(
                self._s.post_form(
                    _PROCESSON_IMPORT_URL,
                    import_form,
                    _MM_IMPORT_HEADERS,
                    response_meta=import_meta,
                ),
                "ProcessOn import",
                response_meta=import_meta,
            )
            if str(imported.get("result", "")).lower() != "success":
                # HTTP 200 + result="failed"：把实际 result/errno/msg 带到失败出口，
                # 不要只剩一句 "ProcessOn import 失败"。
                diagnostics, detail = failure_diagnostics(
                    imported, response_meta=import_meta, stage="ProcessOn import"
                )
                raise MMError(
                    "create_failed",
                    f"ProcessOn import 失败: {detail or imported.get('result') or '未知原因'}",
                    diagnostics,
                )
            temp_id = imported.get("tempVal")
            if not isinstance(temp_id, str) or not temp_id.startswith("wps_temp_define_"):
                raise MMError("create_failed", "ProcessOn import 未返回有效 tempVal")

            group_meta: dict[str, Any] = {}
            # 不加宽捕获：`_require_success` 已为上游业务失败附上诊断，
            # 本地异常（如连接错误）沿原路径传播，保持基线的异常类型。
            group_response = self._require_success(
                self._s.get(
                    f"{self._v5}/api/v3/groups/special",
                    response_meta=group_meta,
                ),
                "groups/special",
                response_meta=group_meta,
            )
            group_data = group_response.get("data") if isinstance(group_response.get("data"), dict) else group_response
            group_id = group_data.get("id") if isinstance(group_data, dict) else None
            if group_id in (None, ""):
                raise MMError("create_failed", "groups/special 未返回 group_id")
            group_id = str(group_id)

            try:
                # 状态经 response_meta 单独采集，不塞进正文：校验只看业务内容，
                # 保证 HTTP 4xx 加合法成功正文的响应仍按原基线判定。
                created_meta: dict[str, Any] = {}
                created_response = self._s.post(
                    f"{self._v5}/api/v3/groups/{path_segment(group_id, name='group_id')}/files/new_empty",
                    {
                        "groupid": group_id,
                        "parentid": "0",
                        "name": file_name,
                        "parsed": True,
                        "owner": True,
                        "processon_category": "mind_free",
                        "processon_def_temp_id": temp_id,
                        "add_name_index": True,
                        "csrfmiddlewaretoken": "",
                    },
                    response_meta=created_meta,
                )
                # 非成功响应也可能发生在文件落盘之后，不能据此认定可安全重建。
                created_response = self._require_success(
                    created_response, "new_empty", response_meta=created_meta
                )
            except Exception as exc:
                # 已发出创建请求却未能确认结果，一律按未知状态处理：文件可能已建，
                # 需先核查而不是重试。此处不再因为 403 或权限字样单独上抛。
                # 非 JSON 响应的来源判定已由共享 failure_diagnostics 完成
                # （只留下阶段、实测状态与请求 ID），这里无需二次过滤。
                diagnostics = exception_diagnostics(exc, created_meta or None)
                return _mm_result(
                    False,
                    {"name": file_name},
                    error="new_empty 创建状态未知，文件可能已创建；请先检查根目录，禁止自动重试创建",
                    error_type="write_state_unknown",
                    diagnostics=diagnostics,
                )
            created = created_response.get("data") if isinstance(created_response.get("data"), dict) else created_response
            if not isinstance(created, dict) or created.get("id") in (None, ""):
                return _mm_result(
                    False,
                    {"name": file_name},
                    error="文件可能已创建在根目录，但 new_empty 响应缺少文件 ID",
                    error_type="partial_success",
                )

            link_id = self._link_id(created)
            data = {
                "file_id": str(created.get("id")),
                "link_id": link_id,
                "name": str(created.get("fname") or file_name),
                "link_url": str(created.get("link_url") or (f"https://www.kdocs.cn/l/{link_id}" if link_id else "")),
            }
            if not link_id:
                return _mm_result(
                    False,
                    data,
                    error="文件已创建在根目录，但响应缺少可移动的 link_id",
                    error_type="partial_success",
                )

            try:
                folder_id = self._kdocs()._resolve_target_folder()
                moved = self._kdocs().move_file(link_id, folder_id, dst_drive_id=group_id)
            except Exception as exc:
                return _mm_result(
                    False,
                    data,
                    error="文件已创建在根目录，但移动状态未知",
                    error_type="partial_success",
                    diagnostics=exception_diagnostics(exc),
                )
            if not isinstance(moved, dict) or not moved.get("success"):
                # 只取 4.2 约定的诊断字段：move_file 的返回值是完整业务结果，
                # 原样透传会把 data/message 等未知键带到顶层。
                moved_result = moved if isinstance(moved, dict) else {}
                return _mm_result(
                    False,
                    data,
                    error="文件已创建在根目录，但移动失败"
                    + (f": {moved_result.get('error')}" if moved_result.get("error") else ""),
                    error_type="partial_success",
                    diagnostics={
                        k: moved_result[k]
                        for k in DIAGNOSTIC_FIELDS
                        if moved_result.get(k) is not None and moved_result.get(k) != ""
                    },
                )
            moved_data = moved.get("data") if isinstance(moved.get("data"), dict) else {}
            if moved_data.get("name"):
                data["name"] = str(moved_data["name"])
            if moved_data.get("link_url"):
                data["link_url"] = str(moved_data["link_url"])
            data["folder_id"] = str(folder_id)
            return _mm_result(True, data, "已创建并上传原生思维导图")
        except MMError as exc:
            return _mm_result(
                False,
                error=str(exc),
                error_type=exc.error_type,
                diagnostics=exc.diagnostics,
            )
        except (OSError, ValueError, requests.RequestException) as exc:
            return _mm_result(
                False,
                error="创建思维导图失败",
                error_type="create_failed",
                diagnostics=exception_diagnostics(exc),
            )
