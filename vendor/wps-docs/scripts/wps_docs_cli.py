#!/usr/bin/env python3
"""
wps_docs_cli.py — WPS 云文档 / DbSheet / AP / ET 统一 CLI 入口

用法：
    wps_docs_cli.py drive get-file-info --file-id ID
    wps_docs_cli.py drive search-files --type all --keyword foo
    wps_docs_cli.py dbsheet create-records --file-id ID --sheet-id N --records-file records.md
    wps_docs_cli.py ap create-doc --name NAME [--content-file body.md]
    wps_docs_cli.py ap insert-content --file-id ID --content-file body.md
    wps_docs_cli.py et get-sheets-info --file-id ID
    wps_docs_cli.py drive upload-mindmap --file-path mindmap.mm
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Optional

_SCRIPTS_DIR = Path(__file__).parent
_DBSHEET_SCRIPTS = _SCRIPTS_DIR.parent / "dbsheet" / "scripts"
_AP_SCRIPTS = _SCRIPTS_DIR.parent / "ap" / "scripts"


def _insert_paths() -> None:
    for p in (str(_SCRIPTS_DIR), str(_DBSHEET_SCRIPTS), str(_AP_SCRIPTS)):
        if p not in sys.path:
            sys.path.insert(0, p)


def _read_workspace_text(path: str) -> str:
    """读取工作区允许根内的文本文件，防止任意路径读。"""
    from wps_http import resolve_workspace_path

    safe_path = resolve_workspace_path(path, must_exist=True)
    return Path(safe_path).read_text(encoding="utf-8")


def _print_result(result: Any) -> None:
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if isinstance(result, dict) and result.get("success") is False:
        sys.exit(1)


def _split_md_row(line: str) -> list[str]:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return [c.strip() for c in line.split("|")]


def _is_md_separator(cells: list[str]) -> bool:
    """识别 Markdown 表头下的分隔行，如 | --- | :---: | ---: |，避免当成数据行。"""
    if not cells:
        return False
    return all(re.fullmatch(r":?-{3,}:?", c.replace(" ", "")) for c in cells if c != "")


def _parse_md_table(path: str) -> list[dict[str, str]]:
    """解析 GFM Markdown 表格，返回行 dict 列表（值为字符串，空单元格为 ''）。"""
    text = _read_workspace_text(path)
    rows: list[list[str]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or not line.startswith("|"):
            continue
        cells = _split_md_row(line)
        if _is_md_separator(cells):
            continue
        rows.append(cells)
    if not rows:
        raise ValueError(f"Markdown 表格为空或格式无效: {path}")
    headers = rows[0]
    if not any(headers):
        raise ValueError(f"Markdown 表格缺少表头: {path}")
    result: list[dict[str, str]] = []
    for row in rows[1:]:
        item: dict[str, str] = {}
        for i, h in enumerate(headers):
            if not h:
                continue
            item[h] = row[i].strip() if i < len(row) else ""
        if any(v != "" for v in item.values()):
            result.append(item)
    return result


def _split_csv(raw: str) -> list[str]:
    """解析保留命令使用的逗号分隔 ID/字段列表。"""
    return [part.strip() for part in raw.split(",") if part.strip()]


def _parse_criterion(spec: str) -> dict[str, Any]:
    """解析 '字段:Operator:值'；无值时视为 Empty/NotEmpty 等仅字段+算子。"""
    parts = spec.split(":", 2)
    if len(parts) < 2:
        raise ValueError(
            f"无效 --criterion: {spec!r}，格式为 字段:Operator 或 字段:Operator:值"
        )
    field, operator = parts[0].strip(), parts[1].strip()
    if not field or not operator:
        raise ValueError(f"无效 --criterion: {spec!r}")
    crit: dict[str, Any] = {"field": field, "operator": operator}
    if len(parts) == 3 and parts[2] != "":
        crit["values"] = [parts[2]]
    return crit


def _parse_select_items(raw: str) -> list[dict[str, str]]:
    """items 列：用分号 ; 分隔（避免与 Markdown 表格 | 冲突）；带 id 时写 id=文案。"""
    items: list[dict[str, str]] = []
    for part in raw.split(";"):
        part = part.strip()
        if not part:
            continue
        if "=" in part:
            iid, val = part.split("=", 1)
            iid, val = iid.strip(), val.strip()
            if iid and val:
                items.append({"id": iid, "value": val})
            elif val:
                items.append({"value": val})
        else:
            items.append({"value": part})
    return items


_MULTI_SELECT_TYPES = frozenset({"multipleselect", "multiselect"})
_LINK_TYPES = frozenset({"link", "onewaylink"})
_CHECKBOX_TYPES = frozenset({"checkbox"})


def _normalize_field_type(field_type: str) -> str:
    return (field_type or "").strip().lower()


def _schema_failure(result: dict, context: str) -> Exception:
    """把 get_schema 的失败结果转成带诊断的异常。
    """
    from wps_diagnostics import DIAGNOSTIC_FIELDS, UpstreamValueError

    diagnostics = {
        key: result[key]
        for key in DIAGNOSTIC_FIELDS
        if result.get(key) is not None and result.get(key) != ""
    }
    return UpstreamValueError(f"{context}: {result.get('error')}", diagnostics)


def _load_sheet_field_types(dbsheet_mod: Any, file_id: str, sheet_id: int) -> dict[str, str]:
    """从 get_schema 构建 字段名/字段ID -> field_type 映射。"""
    result = dbsheet_mod.get_schema(file_id=file_id)
    if not result.get("success"):
        raise _schema_failure(result, "获取 schema 失败，无法转换记录字段")
    sheets = (result.get("data") or {}).get("sheets") or []
    sheet = None
    for s in sheets:
        try:
            if int(s.get("id", -1)) == int(sheet_id):
                sheet = s
                break
        except (TypeError, ValueError):
            continue
    if sheet is None:
        raise ValueError(f"schema 中未找到 sheet_id={sheet_id}")
    mapping: dict[str, str] = {}
    for field in sheet.get("fields") or []:
        ftype = field.get("type") or field.get("field_type") or ""
        name = field.get("name") or ""
        fid = field.get("id") or ""
        if name:
            mapping[name] = ftype
        if fid:
            mapping[fid] = ftype
    return mapping


def _split_semicolon_values(raw: str) -> list[str]:
    return [part.strip() for part in raw.split(";") if part.strip()]


def _load_sheet_field_refs(
    dbsheet_mod: Any, file_id: str, sheet_id: int
) -> tuple[dict[str, str], dict[str, str]]:
    """从 get_schema 构建 (id→字段名, 字段名→id) 映射，供视图字段标识归一化。"""
    result = dbsheet_mod.get_schema(file_id=file_id)
    if not result.get("success"):
        raise _schema_failure(result, "获取 schema 失败，无法归一化字段标识")
    sheets = (result.get("data") or {}).get("sheets") or []
    sheet = next(
        (
            s
            for s in sheets
            if s.get("id") == sheet_id or str(s.get("id")) == str(sheet_id)
        ),
        None,
    )
    if sheet is None:
        raise ValueError(f"schema 中未找到 sheet_id={sheet_id}")
    id_to_name: dict[str, str] = {}
    name_to_id: dict[str, str] = {}
    for field in sheet.get("fields") or []:
        if not isinstance(field, dict):
            continue
        fid = field.get("id") or ""
        name = field.get("name") or ""
        if fid:
            id_to_name[fid] = name
        if name:
            name_to_id[name] = fid
    return id_to_name, name_to_id


def _normalize_view_field_tokens(
    tokens: list[str],
    id_to_name: dict[str, str],
    name_to_id: dict[str, str],
    *,
    prefer_id: bool,
    flag: str,
) -> list[str]:
    """把视图字段标识归一化到服务端期望的形式（避免 Field not found）。

    `update-view` 的 `fieldsAttribute` 默认按**字段名**解析，传字段 id 会报
    `Field not found`；开启 `--prefer-id` 后反过来要求字段 id。这里在客户端双向
    自动转换：未开启 prefer-id 时把误传的 id 换成字段名；开启时校验必须是 id。
    """
    normalized: list[str] = []
    for token in tokens:
        if prefer_id:
            if token not in id_to_name:
                raise ValueError(
                    f"{flag} 的 {token!r} 不是合法字段 id（--prefer-id 已开启）；"
                    f"可用字段 id: {','.join(id_to_name)}"
                )
            normalized.append(token)
        elif token in name_to_id:
            normalized.append(token)
        elif token in id_to_name:
            # 传了字段 id → 自动换成字段名（服务端默认按字段名解析）
            normalized.append(id_to_name[token])
        else:
            raise ValueError(
                f"{flag} 的 {token!r} 既不是字段名也不是字段 id；"
                f"可用字段名: {','.join(name_to_id)}"
            )
    return normalized


def _coerce_record_cell(
    raw: str, field_type: str, *, clear_if_empty: bool
) -> Any:
    """按 schema 字段类型转换记录单元格。

    返回值为待写入 API 的值；返回 ``None`` 表示省略该字段（不写入 / 不更新）。
    MultipleSelect：``a;b;c`` → list；update 时空单元格 → ``[]``（清空）。
    Link / OneWayLink：记录 ID 用 ``;`` 分隔 → list（如 ``q`` → ``["q"]``）；
    update 时空单元格 → ``[]``（清空）。
    Checkbox：``true`` / ``false`` → bool。
    """
    ftype = _normalize_field_type(field_type)
    s = (raw or "").strip()

    if ftype in _MULTI_SELECT_TYPES or ftype in _LINK_TYPES:
        if s == "":
            return [] if clear_if_empty else None
        return _split_semicolon_values(s)

    if s == "":
        return None

    if ftype in _CHECKBOX_TYPES:
        low = s.lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False

    return s


# Markdown 表格中由专用逻辑处理的列；其余非空列按字段属性透传给 API。
_FIELD_RESERVED_KEYS = frozenset(
    {"id", "name", "名称", "type", "field_type", "类型", "items", "max", "data"}
)


_FIELD_ATTR_KEY_ALIASES = {
    "number_format": "numberFormat",
    "default_value": "defaultValue",
    "default_value_type": "defaultValueType",
    "unique_value": "uniqueValue",
    "sync_field": "syncField",
    "load_legal_holiday": "loadLegalHoliday",
    "display_text": "displayText",
    "allow_add_item_when_inputting": "allowAddItemWhenInputting",
    "auto_add_item": "autoAddItem",
    "link_sheet": "linkSheet",
    "multiple_links": "multipleLinks",
    "multiple_contacts": "multipleContacts",
    "watched_field": "watchedField",
    "watched_all": "watchedAll",
}

_FIELD_BOOL_ATTRS = frozenset(
    {
        "syncField",
        "uniqueValue",
        "allowAddItemWhenInputting",
        "autoAddItem",
        "multipleLinks",
        "multipleContacts",
        "isAuto",
        "watchedAll",
        "arraySupport",
        "autoMode",
        "autoUpdate",
        "fieldValueEditable",
        "supportMulti",
    }
)

_FIELD_INT_ATTRS = frozenset(
    {"max", "width", "loadLegalHoliday", "color", "linkSheet", "lookupType", "lookupSheetId"}
)


def _snake_to_camel(name: str) -> str:
    parts = [p for p in name.split("_") if p]
    if not parts:
        return name
    return parts[0] + "".join(p[:1].upper() + p[1:] for p in parts[1:])


def _normalize_field_attr_key(key: str) -> str:
    if key in _FIELD_ATTR_KEY_ALIASES:
        return _FIELD_ATTR_KEY_ALIASES[key]
    if "_" in key:
        return _snake_to_camel(key)
    return key


def _coerce_field_attr_value(api_key: str, raw: str) -> Any:
    """将 Markdown 单元格转为字段属性值；空串返回 None（表示省略）。"""
    s = (raw or "").strip()
    if s == "":
        return None
    if (s.startswith("{") and s.endswith("}")) or (
        s.startswith("[") and s.endswith("]")
    ):
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            pass
    if api_key in _FIELD_BOOL_ATTRS:
        low = s.lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no"):
            return False
        raise ValueError(f"字段属性 {api_key} 须为布尔值，收到: {raw!r}")
    if api_key in _FIELD_INT_ATTRS:
        try:
            return int(s)
        except ValueError:
            raise ValueError(
                f"字段属性 {api_key} 须为整数，收到: {raw!r}"
            ) from None
    return s


def _apply_extra_field_attrs(field: dict[str, Any], row: dict[str, str]) -> None:
    """透传 Markdown 表中未由专用逻辑消费的字段属性（如 numberFormat）。

    - 列名支持 camelCase / snake_case（number_format → numberFormat）
    - ``data`` 列若为 JSON 对象，则将其键值合并到字段根级（兼容 get-schema 嵌套形态）
    """
    for key, raw in row.items():
        if key in _FIELD_RESERVED_KEYS or raw == "":
            continue
        api_key = _normalize_field_attr_key(key)
        if api_key in field:
            continue
        coerced = _coerce_field_attr_value(api_key, raw)
        if coerced is not None:
            field[api_key] = coerced

    data_raw = (row.get("data") or "").strip()
    if not data_raw:
        return
    try:
        data_obj = json.loads(data_raw)
    except json.JSONDecodeError as e:
        raise ValueError(f"字段 data 列须为 JSON 对象: {data_raw!r}") from e
    if not isinstance(data_obj, dict):
        raise ValueError(f"字段 data 列须为 JSON 对象: {data_raw!r}")
    for dk, dv in data_obj.items():
        api_key = _normalize_field_attr_key(str(dk))
        if api_key in field:
            continue
        if isinstance(dv, str):
            coerced = _coerce_field_attr_value(api_key, dv)
            if coerced is not None:
                field[api_key] = coerced
        else:
            field[api_key] = dv


def _rows_to_create_fields(rows: list[dict[str, str]]) -> list[dict[str, Any]]:
    fields: list[dict[str, Any]] = []
    for row in rows:
        name = row.get("name") or row.get("名称") or ""
        ftype = row.get("type") or row.get("field_type") or row.get("类型") or ""
        if not name or not ftype:
            raise ValueError(f"create-fields 每行须含 name 与 type: {row}")
        field: dict[str, Any] = {"name": name, "type": ftype}
        items_raw = row.get("items") or ""
        if items_raw:
            field["items"] = _parse_select_items(items_raw)
        max_raw = row.get("max") or ""
        if max_raw:
            field["max"] = int(max_raw)
        _apply_extra_field_attrs(field, row)
        fields.append(field)
    return fields


def _rows_to_update_fields(rows: list[dict[str, str]]) -> list[dict[str, Any]]:
    fields: list[dict[str, Any]] = []
    for row in rows:
        fid = row.get("id") or ""
        if not fid:
            raise ValueError(f"update-fields 每行须含 id: {row}")
        field: dict[str, Any] = {"id": fid}
        if row.get("name"):
            field["name"] = row["name"]
        if row.get("type") or row.get("field_type"):
            field["type"] = row.get("type") or row.get("field_type")
        items_raw = row.get("items") or ""
        if items_raw:
            field["items"] = _parse_select_items(items_raw)
        max_raw = row.get("max") or ""
        if max_raw:
            field["max"] = int(max_raw)
        _apply_extra_field_attrs(field, row)
        fields.append(field)
    return fields


def _rows_to_create_records(
    rows: list[dict[str, str]], field_types: dict[str, str]
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for row in rows:
        rec: dict[str, Any] = {}
        for k, v in row.items():
            coerced = _coerce_record_cell(
                v, field_types.get(k, ""), clear_if_empty=False
            )
            if coerced is not None:
                rec[k] = coerced
        if rec:
            records.append(rec)
    return records


def _rows_to_update_records(
    rows: list[dict[str, str]], field_types: dict[str, str]
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for row in rows:
        rid = row.get("id") or ""
        if not rid:
            raise ValueError(f"update-records 每行须含 id 列: {row}")
        fields_value: dict[str, Any] = {}
        for k, v in row.items():
            if k == "id":
                continue
            coerced = _coerce_record_cell(
                v, field_types.get(k, ""), clear_if_empty=True
            )
            if coerced is not None:
                fields_value[k] = coerced
        records.append({"id": rid, "fields_value": fields_value})
    return records


def _rows_to_sheet_fields(rows: list[dict[str, str]]) -> list[dict[str, Any]]:
    """create-sheet 的 fields：name + field_type（兼容 type）。"""
    fields: list[dict[str, Any]] = []
    for row in rows:
        name = row.get("name") or row.get("名称") or ""
        ftype = row.get("field_type") or row.get("type") or row.get("类型") or ""
        if not name or not ftype:
            raise ValueError(f"create-sheet fields 每行须含 name 与 field_type/type: {row}")
        field: dict[str, Any] = {"name": name, "field_type": ftype}
        items_raw = row.get("items") or ""
        if items_raw:
            field["items"] = _parse_select_items(items_raw)
        max_raw = row.get("max") or ""
        if max_raw:
            field["max"] = int(max_raw)
        _apply_extra_field_attrs(field, row)
        fields.append(field)
    return fields


def _coerce_block_number(raw: Any, *, field: str) -> Any:
    """解析块属性的数值（width / height / renderWidth / renderHeight）。

    这些属性在服务端是**数值**而不仅是整数：`block-query` 返回的既有块中
    `renderHeight` 实测有 `268.88`、`202.5` 这类小数，故不能按 `int` 解析。
    整数值返回 int（避免 `360.0` 这类冗余形态），否则返回 float。
    """
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        raise ValueError(
            f"块属性 {field} 须为数值（可含小数，如 360 或 268.88），收到: {raw!r}"
        ) from None
    return int(value) if value.is_integer() else value


def _parse_ops_md(path: str) -> list[dict[str, Any]]:
    """解析 block-update 的 ops.md（## operation + - key: value）。"""
    text = _read_workspace_text(path)
    sections: list[tuple[str, dict[str, str]]] = []
    current_op: Optional[str] = None
    current_kv: dict[str, str] = {}

    def flush() -> None:
        nonlocal current_op, current_kv
        if current_op:
            sections.append((current_op, current_kv))
        current_op = None
        current_kv = {}

    for raw in text.splitlines():
        line = raw.rstrip()
        heading = re.match(r"^##\s+(\S+)\s*$", line.strip())
        if heading:
            flush()
            current_op = heading.group(1).strip()
            current_kv = {}
            continue
        if current_op is None:
            continue
        kv = re.match(r"^-\s*([A-Za-z0-9_]+)\s*:\s*(.*)$", line.strip())
        if kv:
            current_kv[kv.group(1).strip()] = kv.group(2).strip()
    flush()

    if not sections:
        raise ValueError(f"ops.md 无有效操作小节: {path}")

    params: list[dict[str, Any]] = []
    for op, kv in sections:
        if op == "_":
            raise ValueError("ops.md 每条操作须以 ## <operation> 开头")
        block_id = kv.get("block_id") or kv.get("blockId")
        if not block_id:
            raise ValueError(f"操作 {op} 缺少 block_id")
        block_id = str(block_id)
        if op == "update_content":
            if "text" in kv:
                content_text = str(kv["text"])
            elif "content_file" in kv:
                content_text = _read_workspace_text(kv["content_file"])
            else:
                raise ValueError("update_content 须提供 text 或 content_file")
            params.append(
                {
                    "operation": "update_content",
                    "blockId": block_id,
                    "content": [{"type": "text", "content": content_text}],
                }
            )
        elif op == "update_attrs":
            attrs: dict[str, Any] = {}
            key_map = {
                "source_key": "sourceKey",
                "sourceKey": "sourceKey",
                "width": "width",
                "height": "height",
                "render_width": "renderWidth",
                "renderWidth": "renderWidth",
                "render_height": "renderHeight",
                "renderHeight": "renderHeight",
                "caption": "caption",
            }
            for src, dst in key_map.items():
                if src not in kv or kv[src] == "":
                    continue
                val: Any = kv[src]
                if dst in ("width", "height", "renderWidth", "renderHeight"):
                    val = _coerce_block_number(val, field=dst)
                elif dst in ("sourceKey", "caption"):
                    val = str(val)
                attrs[dst] = val
            if not attrs:
                raise ValueError("update_attrs 须至少提供一个属性字段")
            params.append(
                {
                    "operation": "update_attrs",
                    "blockId": block_id,
                    "attrs": attrs,
                }
            )
        else:
            raise ValueError(
                f"不支持的 operation: {op}（首版仅支持 update_content / update_attrs）"
            )
    return params


# ── drive ─────────────────────────────────────────────────────────────────────


def _cmd_drive_upload_mindmap(args: argparse.Namespace) -> None:
    from mindmap import MMClient

    _print_result(MMClient().create_doc(args.file_path, args.name, mermaid=args.mermaid))


def _cmd_drive_get_file_info(args: argparse.Namespace) -> None:
    import kdocs

    _print_result(kdocs.get_file_info(file_id=args.file_id))


def _cmd_drive_download_file(args: argparse.Namespace) -> None:
    import kdocs

    _print_result(kdocs.download_file(file_id=args.file_id, save_dir=args.save_dir))


def _cmd_drive_upload_file(args: argparse.Namespace) -> None:
    import kdocs

    kwargs: dict[str, Any] = {"file_path": args.file_path}
    if args.folder_id is not None:
        kwargs["folder_id"] = args.folder_id
    if args.location is not None:
        kwargs["location"] = args.location
    _print_result(kdocs.upload_file(**kwargs))


def _cmd_drive_move_file(args: argparse.Namespace) -> None:
    import kdocs

    kwargs: dict[str, Any] = {
        "file_id": args.file_id,
        "dst_parent_id": args.dst_parent_id,
    }
    if args.dst_drive_id is not None:
        kwargs["dst_drive_id"] = args.dst_drive_id
    _print_result(kdocs.move_file(**kwargs))


def _cmd_drive_create_folder(args: argparse.Namespace) -> None:
    import kdocs

    parent_id = args.parent_id
    if parent_id is None:
        parent_id = kdocs._resolve_target_folder()
    _print_result(
        kdocs.create_folder(folder_name=args.name, parent_id=parent_id)
    )


def _cmd_drive_find_folder_by_path(args: argparse.Namespace) -> None:
    import kdocs

    try:
        folder_id = kdocs.find_folder_by_path(args.path)
        _print_result(
            {
                "success": True,
                "data": folder_id,
                "message": f"找到文件夹: {args.path}",
            }
        )
    except ValueError as e:
        _print_result({"success": False, "error": str(e)})


def _cmd_drive_list_folder_files(args: argparse.Namespace) -> None:
    import kdocs_bridge

    kwargs: dict[str, Any] = {
        "folder_id": args.folder_id,
        "page_size": args.page_size,
    }
    if args.page_token:
        kwargs["page_token"] = args.page_token
    if args.drive_id:
        kwargs["drive_id"] = args.drive_id
    if args.filter_type:
        kwargs["filter_type"] = args.filter_type
    if args.order:
        kwargs["order"] = args.order
    if args.order_by:
        kwargs["order_by"] = args.order_by
    if args.with_permission:
        kwargs["with_permission"] = True
    _print_result(kdocs_bridge.list_folder_files(**kwargs))


def _cmd_drive_list_latest_items(args: argparse.Namespace) -> None:
    import kdocs_bridge

    kwargs: dict[str, Any] = {"page_size": args.page_size}
    if args.page_token:
        kwargs["page_token"] = args.page_token
    if args.include_exts:
        kwargs["include_exts"] = args.include_exts
    if args.exclude_exts:
        kwargs["exclude_exts"] = args.exclude_exts
    if args.include_creators:
        kwargs["include_creators"] = args.include_creators
    if args.exclude_creators:
        kwargs["exclude_creators"] = args.exclude_creators
    if args.with_permission:
        kwargs["with_permission"] = True
    if args.with_link:
        kwargs["with_link"] = True
    _print_result(kdocs_bridge.list_latest_items(**kwargs))




def _cmd_drive_search_files(args: argparse.Namespace) -> None:
    import kdocs_bridge

    kwargs: dict[str, Any] = {"type": args.type, "page_size": args.page_size}
    for key in (
        "keyword", "page_token", "file_type", "time_type", "order", "order_by",
    ):
        val = getattr(args, key, None)
        if val is not None:
            kwargs[key] = val
    for key in ("start_time", "end_time"):
        val = getattr(args, key, None)
        if val is not None:
            kwargs[key] = val
    for key, attr in (
        ("file_exts", "file_exts"),
        ("drive_ids", "drive_ids"),
        ("parent_ids", "parent_ids"),
        ("creator_ids", "creator_ids"),
        ("scope", "scope"),
    ):
        val = getattr(args, attr, None)
        if val:
            kwargs[key] = _split_csv(val)
    if args.with_permission:
        kwargs["with_permission"] = True
    if args.with_link:
        kwargs["with_link"] = True
    if args.with_total:
        kwargs["with_total"] = True
    _print_result(kdocs_bridge.search_files(**kwargs))


def _cmd_drive_rename_file(args: argparse.Namespace) -> None:
    import kdocs_bridge

    kwargs = {"file_id": args.file_id, "dst_name": args.dst_name}
    if args.drive_id:
        kwargs["drive_id"] = args.drive_id
    _print_result(kdocs_bridge.rename_file(**kwargs))


def _cmd_drive_copy_file(args: argparse.Namespace) -> None:
    import kdocs_bridge

    # "0" 是某个盘的根，必须同时给盘 ID；指向具体文件夹时可省略，由上游解析。
    if args.dst_parent_id == "0" and not args.dst_drive_id:
        _print_result(
            {
                "success": False,
                "error": "--dst-parent-id 0 是某个盘的根目录，必须同时指定 --dst-drive-id",
            }
        )
        return
    kwargs: dict[str, Any] = {
        "file_id": args.file_id,
        "dst_parent_id": args.dst_parent_id,
    }
    if args.dst_drive_id:
        kwargs["dst_drive_id"] = args.dst_drive_id
    if args.drive_id:
        kwargs["drive_id"] = args.drive_id
    _print_result(kdocs_bridge.copy_file(**kwargs))


def _cmd_drive_save_as_file(args: argparse.Namespace) -> None:
    import kdocs_bridge

    kwargs: dict[str, Any] = {
        "file_id": args.file_id,
        "dst_drive_id": args.dst_drive_id,
        "dst_parent_id": args.dst_parent_id,
    }
    if args.drive_id:
        kwargs["drive_id"] = args.drive_id
    if args.name:
        kwargs["name"] = args.name
    if args.on_name_conflict:
        kwargs["on_name_conflict"] = args.on_name_conflict
    _print_result(kdocs_bridge.save_as_file(**kwargs))


def _cmd_drive_list_my_files(args: argparse.Namespace) -> None:
    import kdocs_bridge

    kwargs: dict[str, Any] = {"page_size": args.page_size}
    if args.page_token:
        kwargs["page_token"] = args.page_token
    _print_result(kdocs_bridge.list_my_files(**kwargs))


def _cmd_drive_list_deleted_files(args: argparse.Namespace) -> None:
    import kdocs_bridge

    kwargs: dict[str, Any] = {"page_size": args.page_size}
    if args.page_token:
        kwargs["page_token"] = args.page_token
    _print_result(kdocs_bridge.list_deleted_files(**kwargs))


def _cmd_drive_restore_deleted_file(args: argparse.Namespace) -> None:
    import kdocs_bridge

    _print_result(kdocs_bridge.restore_deleted_file(file_id=args.file_id))


def _cmd_drive_delete_file(args: argparse.Namespace) -> None:
    import kdocs

    kwargs: dict[str, Any] = {"file_id": args.file_id}
    if args.drive_id:
        kwargs["drive_id"] = args.drive_id
    _print_result(kdocs.delete_file(**kwargs))


# ── dbsheet ───────────────────────────────────────────────────────────────────


def _cmd_dbsheet_create_file(args: argparse.Namespace) -> None:
    import dbsheet

    kwargs: dict[str, Any] = {"file_name": args.name}
    if args.folder_id is not None:
        kwargs["folder_id"] = args.folder_id
    if args.location is not None:
        kwargs["location"] = args.location
    _print_result(dbsheet.create_file(**kwargs))


def _cmd_dbsheet_get_schema(args: argparse.Namespace) -> None:
    import dbsheet

    _print_result(dbsheet.get_schema(file_id=args.file_id))


def _cmd_dbsheet_create_fields(args: argparse.Namespace) -> None:
    import dbsheet

    fields = _rows_to_create_fields(_parse_md_table(args.fields_file))
    _print_result(
        dbsheet.create_fields(
            file_id=args.file_id, sheet_id=args.sheet_id, fields=fields
        )
    )


def _cmd_dbsheet_update_fields(args: argparse.Namespace) -> None:
    import dbsheet

    fields = _rows_to_update_fields(_parse_md_table(args.fields_file))
    _print_result(
        dbsheet.update_fields(
            file_id=args.file_id, sheet_id=args.sheet_id, fields=fields
        )
    )


def _cmd_dbsheet_create_records(args: argparse.Namespace) -> None:
    import dbsheet

    field_types = _load_sheet_field_types(dbsheet, args.file_id, args.sheet_id)
    records = _rows_to_create_records(
        _parse_md_table(args.records_file), field_types
    )
    _print_result(
        dbsheet.create_records(
            file_id=args.file_id, sheet_id=args.sheet_id, records=records
        )
    )


def _cmd_dbsheet_update_records(args: argparse.Namespace) -> None:
    import dbsheet

    field_types = _load_sheet_field_types(dbsheet, args.file_id, args.sheet_id)
    records = _rows_to_update_records(
        _parse_md_table(args.records_file), field_types
    )
    _print_result(
        dbsheet.update_records(
            file_id=args.file_id, sheet_id=args.sheet_id, records=records
        )
    )


def _cmd_dbsheet_create_sheet(args: argparse.Namespace) -> None:
    import dbsheet

    kwargs: dict[str, Any] = {
        "file_id": args.file_id,
        "name": args.name,
        "fields": _rows_to_sheet_fields(_parse_md_table(args.fields)),
    }
    if args.before_sheet_id is not None:
        kwargs["position"] = {"before_sheet_id": args.before_sheet_id}
    elif args.after_sheet_id is not None:
        kwargs["position"] = {"after_sheet_id": args.after_sheet_id}
    _print_result(dbsheet.create_sheet(**kwargs))


def _cmd_dbsheet_create_view(args: argparse.Namespace) -> None:
    import dbsheet

    _print_result(
        dbsheet.create_view(
            file_id=args.file_id,
            sheet_id=args.sheet_id,
            name=args.name,
            view_type=args.view_type,
        )
    )


def _cmd_dbsheet_update_view(args: argparse.Namespace) -> None:
    import dbsheet

    kwargs: dict[str, Any] = {
        "file_id": args.file_id,
        "sheet_id": args.sheet_id,
        "view_id": args.view_id,
    }
    if args.name is not None:
        kwargs["name"] = args.name
    if args.prefer_id:
        kwargs["prefer_id"] = True
    # 字段标识归一化：服务端 fieldsAttribute 默认按字段名解析，传 id 会 Field not found；
    # --prefer-id 则要求 id。这里按需从 get_schema 取映射做双向转换。
    need_field_refs = bool(args.order_fields) or args.hide_fields is not None
    id_to_name: dict[str, str] = {}
    name_to_id: dict[str, str] = {}
    if need_field_refs:
        id_to_name, name_to_id = _load_sheet_field_refs(
            dbsheet, args.file_id, args.sheet_id
        )
    if args.order_fields:
        kwargs["order_fields"] = _normalize_view_field_tokens(
            _split_csv(args.order_fields),
            id_to_name,
            name_to_id,
            prefer_id=args.prefer_id,
            flag="--order-fields",
        )
    if args.hide_fields is not None:
        names = _split_csv(args.hide_fields)
        if names:
            fields = _normalize_view_field_tokens(
                names,
                id_to_name,
                name_to_id,
                prefer_id=args.prefer_id,
                flag="--hide-fields",
            )
            kwargs["fields_attribute"] = [{"field": f, "hidden": True} for f in fields]
        else:
            # --hide-fields ""：取消该表全部字段隐藏
            all_names = list(name_to_id) if name_to_id else []
            if not all_names:
                _print_result(
                    {
                        "success": False,
                        "error": f"未找到 sheet_id={args.sheet_id} 的字段",
                    }
                )
                return
            kwargs["fields_attribute"] = [
                {"field": n, "hidden": False} for n in all_names
            ]
    if args.begin_field is not None:
        kwargs["begin_field"] = args.begin_field
    if args.end_field is not None:
        kwargs["end_field"] = args.end_field
    _print_result(dbsheet.update_view(**kwargs))


def _cmd_dbsheet_delete_fields(args: argparse.Namespace) -> None:
    import dbsheet

    _print_result(
        dbsheet.delete_fields(
            file_id=args.file_id,
            sheet_id=args.sheet_id,
            field_ids=_split_csv(args.field_ids),
        )
    )


def _cmd_dbsheet_get_record(args: argparse.Namespace) -> None:
    import dbsheet

    _print_result(
        dbsheet.get_record(
            file_id=args.file_id,
            sheet_id=args.sheet_id,
            record_id=args.record_id,
        )
    )


def _cmd_dbsheet_delete_empty_records(args: argparse.Namespace) -> None:
    import dbsheet

    _print_result(
        dbsheet.delete_empty_records(
            file_id=args.file_id,
            sheet_id=args.sheet_id,
        )
    )


def _cmd_dbsheet_get_form_meta(args: argparse.Namespace) -> None:
    import dbsheet

    _print_result(
        dbsheet.get_form_meta(
            file_id=args.file_id,
            sheet_id=args.sheet_id,
            view_id=args.view_id,
        )
    )


def _cmd_dbsheet_update_form_meta(args: argparse.Namespace) -> None:
    import dbsheet

    if args.name is None and args.description is None:
        raise ValueError("须指定 --name 和/或 --description")
    kwargs: dict[str, Any] = {
        "file_id": args.file_id,
        "sheet_id": args.sheet_id,
        "view_id": args.view_id,
    }
    if args.name is not None:
        kwargs["name"] = args.name
    if args.description is not None:
        kwargs["description"] = args.description
    _print_result(dbsheet.update_form_meta(**kwargs))


def _cmd_dbsheet_delete_records(args: argparse.Namespace) -> None:
    import dbsheet

    _print_result(
        dbsheet.delete_records(
            file_id=args.file_id,
            sheet_id=args.sheet_id,
            record_ids=_split_csv(args.record_ids),
        )
    )


def _cmd_dbsheet_delete_sheet(args: argparse.Namespace) -> None:
    import dbsheet

    _print_result(dbsheet.delete_sheet(file_id=args.file_id, sheet_id=args.sheet_id))


def _cmd_dbsheet_delete_view(args: argparse.Namespace) -> None:
    import dbsheet

    _print_result(
        dbsheet.delete_view(
            file_id=args.file_id,
            sheet_id=args.sheet_id,
            view_id=args.view_id,
        )
    )


def _cmd_dbsheet_get_view(args: argparse.Namespace) -> None:
    import dbsheet

    _print_result(
        dbsheet.get_view(
            file_id=args.file_id,
            sheet_id=args.sheet_id,
            view_id=args.view_id,
        )
    )


def _cmd_dbsheet_list_records(args: argparse.Namespace) -> None:
    import dbsheet

    kwargs: dict[str, Any] = {
        "file_id": args.file_id,
        "sheet_id": args.sheet_id,
    }
    if args.page_size is not None:
        kwargs["page_size"] = args.page_size
    if args.page_token:
        kwargs["page_token"] = args.page_token
    if args.view_id:
        kwargs["view_id"] = args.view_id
    if args.fields:
        kwargs["fields"] = _split_csv(args.fields)
    if args.max_records is not None:
        kwargs["max_records"] = args.max_records
    if args.text_value:
        kwargs["text_value"] = args.text_value
    if args.criterion:
        kwargs["filter_body"] = {
            "mode": args.filter_mode or "AND",
            "criteria": [_parse_criterion(c) for c in args.criterion],
        }
    _print_result(dbsheet.list_records(**kwargs))


def _cmd_dbsheet_search_records(args: argparse.Namespace) -> None:
    import dbsheet

    _print_result(
        dbsheet.search_records(
            file_id=args.file_id,
            sheet_id=args.sheet_id,
            record_ids=_split_csv(args.record_ids),
        )
    )


def _cmd_dbsheet_update_sheet(args: argparse.Namespace) -> None:
    import dbsheet

    _print_result(
        dbsheet.update_sheet(
            file_id=args.file_id, sheet_id=args.sheet_id, name=args.name
        )
    )




def _cmd_ap_download_otl(args: argparse.Namespace) -> None:
    import ap

    _print_result(
        ap.download_otl(
            file_id=args.file_id,
            save_dir=args.save_dir,
            include_images=not args.no_images,
        )
    )


def _cmd_ap_block_query(args: argparse.Namespace) -> None:
    import ap

    _print_result(ap.block_query(file_id=args.file_id))


def _cmd_ap_upload_image(args: argparse.Namespace) -> None:
    import ap

    _print_result(
        ap.upload_image(file_id=args.file_id, image_source=args.source)
    )


def _cmd_ap_create_doc(args: argparse.Namespace) -> None:
    import ap

    kwargs: dict[str, Any] = {"name": args.name}
    if args.title is not None:
        kwargs["title"] = args.title
    if args.content_file:
        kwargs["content"] = _read_workspace_text(args.content_file)
    if args.parent_id is not None:
        kwargs["parent_id"] = args.parent_id
    if args.location is not None:
        kwargs["location"] = args.location
    _print_result(ap.create_doc(**kwargs))


def _cmd_ap_block_insert(args: argparse.Namespace) -> None:
    import ap

    md = _read_workspace_text(args.content_file)
    if not md.strip():
        raise ValueError("content-file 内容为空")
    # block_insert 接受 Markdown 字符串：内部完成 convert + 附件绑定 + 图片上传 + 校验
    kwargs: dict[str, Any] = {
        "file_id": args.file_id,
        "index": args.index,
        "content": md,
    }
    if args.block_id:
        kwargs["block_id"] = args.block_id
    _print_result(ap.block_insert(**kwargs))


def _cmd_ap_block_delete(args: argparse.Namespace) -> None:
    import ap

    kwargs: dict[str, Any] = {
        "file_id": args.file_id,
        "start_index": args.start_index,
        "end_index": args.end_index,
    }
    if args.block_id:
        kwargs["block_id"] = args.block_id
    _print_result(ap.block_delete(**kwargs))


def _cmd_ap_block_update(args: argparse.Namespace) -> None:
    import ap

    if args.ops_file:
        params = _parse_ops_md(args.ops_file)
    else:
        if not args.operation or not args.block_id:
            raise ValueError("须指定 --ops-file，或同时指定 --operation 与 --block-id")
        if args.operation == "update_content":
            if args.text is not None:
                content_text = args.text
            elif args.content_file:
                content_text = _read_workspace_text(args.content_file)
            else:
                raise ValueError("update_content 须提供 --text 或 --content-file")
            params = [
                {
                    "operation": "update_content",
                    "blockId": args.block_id,
                    "content": [{"type": "text", "content": content_text}],
                }
            ]
        elif args.operation == "update_attrs":
            attrs: dict[str, Any] = {}
            if args.source_key is not None:
                attrs["sourceKey"] = args.source_key
            if args.width is not None:
                attrs["width"] = _coerce_block_number(args.width, field="width")
            if args.height is not None:
                attrs["height"] = _coerce_block_number(args.height, field="height")
            if args.render_width is not None:
                attrs["renderWidth"] = _coerce_block_number(
                    args.render_width, field="renderWidth"
                )
            if args.render_height is not None:
                attrs["renderHeight"] = _coerce_block_number(
                    args.render_height, field="renderHeight"
                )
            if args.caption is not None:
                attrs["caption"] = args.caption
            if not attrs:
                raise ValueError("update_attrs 须至少提供一个属性 flag")
            params = [
                {
                    "operation": "update_attrs",
                    "blockId": args.block_id,
                    "attrs": attrs,
                }
            ]
        else:
            raise ValueError(
                f"不支持的 --operation: {args.operation}（仅 update_content / update_attrs）"
            )
    _print_result(ap.block_update(file_id=args.file_id, params=params))




def _build_ap_parser(sub: argparse._SubParsersAction) -> None:
    ap_parser = sub.add_parser("ap", help="智能文档 AP")
    ap_sub = ap_parser.add_subparsers(dest="action", required=True)

    p = ap_sub.add_parser("download-otl", help="下载智能文档为 Markdown")
    p.add_argument("--file-id", required=True)
    p.add_argument("--save-dir", default=None)
    p.add_argument(
        "--no-images",
        action="store_true",
        help="不嵌入图片到 Markdown",
    )
    p.set_defaults(handler=_cmd_ap_download_otl)

    p = ap_sub.add_parser("block-query", help="查询文档块结构")
    p.add_argument("--file-id", required=True)
    p.set_defaults(handler=_cmd_ap_block_query)

    p = ap_sub.add_parser("upload-image", help="上传图片到智能文档")
    p.add_argument("--file-id", required=True)
    p.add_argument("--source", required=True, help="图片 URL 或本地路径")
    p.set_defaults(handler=_cmd_ap_upload_image)

    p = ap_sub.add_parser("create-doc", help="新建智能文档")
    p.add_argument("--name", required=True)
    p.add_argument("--title", default=None)
    p.add_argument("--content-file", default=None, help="Markdown 正文文件")
    p.add_argument(
        "--parent-id",
        default=None,
        help="目标文件夹 file_id；不传使用当前会话目录；传 0 为根目录",
    )
    p.add_argument(
        "--location",
        default=None,
        help="目标文件夹路径（如 工作/项目A）；--parent-id 优先",
    )
    p.set_defaults(handler=_cmd_ap_create_doc)

    p = ap_sub.add_parser("block-insert", help="按位置插入块（Markdown 内部先 convert）")
    p.add_argument("--file-id", required=True)
    p.add_argument("--index", type=int, required=True)
    p.add_argument(
        "--content-file",
        required=True,
        help="Markdown 内容文件（内部先 convert 再插入，完整解析）",
    )
    p.add_argument("--block-id", default=None, help="父块 ID，默认 doc")
    p.set_defaults(handler=_cmd_ap_block_insert)

    p = ap_sub.add_parser("block-delete", help="删除块区间")
    p.add_argument("--file-id", required=True)
    p.add_argument("--start-index", type=int, required=True)
    p.add_argument("--end-index", type=int, required=True)
    p.add_argument("--block-id", default=None, help="父块 ID，默认 doc")
    p.set_defaults(handler=_cmd_ap_block_delete)

    p = ap_sub.add_parser("block-update", help="更新块（--ops-file 或单条扁平 flag）")
    p.add_argument("--file-id", required=True)
    p.add_argument("--ops-file", default=None, help="批量操作 Markdown 文件")
    p.add_argument(
        "--operation",
        default=None,
        choices=["update_content", "update_attrs"],
    )
    p.add_argument("--block-id", default=None)
    p.add_argument("--text", default=None, help="update_content 短文本")
    p.add_argument("--content-file", default=None, help="update_content 文本文件")
    p.add_argument("--source-key", default=None)
    p.add_argument("--width", type=float, default=None)
    p.add_argument("--height", type=float, default=None)
    p.add_argument("--render-width", type=float, default=None)
    p.add_argument("--render-height", type=float, default=None)
    p.add_argument("--caption", default=None)
    p.set_defaults(handler=_cmd_ap_block_update)


def _build_drive_parser(sub: argparse._SubParsersAction) -> None:
    drive = sub.add_parser("drive", help="云文档基础能力")
    drive_sub = drive.add_subparsers(dest="action", required=True)

    p = drive_sub.add_parser("upload-mindmap", help="上传 FreeMind、XMind 或 Mermaid 为原生思维导图")
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--file-path", help="工作区内的 .mm、.xmind、.mmd 或 .mermaid 文件")
    source.add_argument("--mermaid", help="原始 Mermaid mindmap 文本")
    p.add_argument("--name", default=None, help="可选云端文件名")
    p.set_defaults(handler=_cmd_drive_upload_mindmap)

    p = drive_sub.add_parser("get-file-info", help="获取文件信息")
    p.add_argument("--file-id", required=True)
    p.set_defaults(handler=_cmd_drive_get_file_info)

    p = drive_sub.add_parser("download-file", help="下载文件到本地")
    p.add_argument("--file-id", required=True)
    p.add_argument("--save-dir", default=None)
    p.set_defaults(handler=_cmd_drive_download_file)

    p = drive_sub.add_parser("upload-file", help="上传本地文件")
    p.add_argument("--file-path", required=True)
    p.add_argument(
        "--folder-id",
        default=None,
        help="目标文件夹 file_id；不传使用当前会话目录；传 0 为根目录",
    )
    p.add_argument(
        "--location",
        default=None,
        help="目标文件夹路径（如 工作/项目A）；--folder-id 优先",
    )
    p.set_defaults(handler=_cmd_drive_upload_file)

    p = drive_sub.add_parser("move-file", help="移动文件到目标文件夹")
    p.add_argument("--file-id", required=True)
    p.add_argument("--dst-parent-id", required=True, help="目标文件夹 file_id；0 为根目录")
    p.add_argument(
        "--dst-drive-id",
        default=None,
        help="目标云盘 ID；省略时按 --dst-parent-id 自动解析",
    )
    p.set_defaults(handler=_cmd_drive_move_file)

    p = drive_sub.add_parser("create-folder", help="创建文件夹")
    p.add_argument("--name", required=True)
    p.add_argument("--parent-id", default=None, help="父文件夹 ID；不传使用当前会话目录；传 0 为根目录")
    p.set_defaults(handler=_cmd_drive_create_folder)

    p = drive_sub.add_parser("find-folder-by-path", help="按路径查找文件夹")
    p.add_argument("--path", required=True, help="文件夹名称或路径，如 工作/项目A")
    p.set_defaults(handler=_cmd_drive_find_folder_by_path)

    p = drive_sub.add_parser("list-folder-files", help="列举文件夹子文件（kdocs-cli）")
    p.add_argument("--folder-id", required=True, help="文件夹 file_id，根目录为 0")
    p.add_argument(
        "--drive-id",
        default=None,
        help="云盘 ID（可选；可由 get-file-info 获取，省略时自动解析）",
    )
    p.add_argument("--page-size", type=int, default=100)
    p.add_argument("--page-token", default=None)
    p.add_argument(
        "--filter-type",
        default=None,
        choices=["file", "folder", "shortcut"],
    )
    p.add_argument("--order", default=None, choices=["asc", "desc"])
    p.add_argument(
        "--order-by",
        default=None,
        choices=["ctime", "mtime", "dtime", "fname", "fsize"],
    )
    p.add_argument(
        "--with-permission",
        action="store_true",
        help="返回文件操作权限",
    )
    p.set_defaults(handler=_cmd_drive_list_folder_files)

    p = drive_sub.add_parser("list-latest-items", help="最近访问文档列表（kdocs-cli）")
    p.add_argument("--page-size", type=int, default=20)
    p.add_argument("--page-token", default=None)
    p.add_argument("--include-exts", default=None, help="包含后缀，逗号分隔")
    p.add_argument("--exclude-exts", default=None, help="排除后缀，逗号分隔")
    p.add_argument("--include-creators", default=None)
    p.add_argument("--exclude-creators", default=None)
    p.add_argument("--with-permission", action="store_true")
    p.add_argument("--with-link", action="store_true")
    p.set_defaults(handler=_cmd_drive_list_latest_items)

    p = drive_sub.add_parser("search-files", help="搜索文件（kdocs-cli）")
    p.add_argument(
        "--type",
        default="all",
        choices=["file_name", "content", "all"],
        help="搜索维度，默认 all（文件名+内容）",
    )
    p.add_argument("--page-size", type=int, default=20)
    p.add_argument("--keyword", default=None)
    p.add_argument("--page-token", default=None)
    p.add_argument("--file-type", default=None, choices=["file", "folder"])
    p.add_argument("--file-exts", default=None, help="逗号分隔后缀")
    p.add_argument("--drive-ids", default=None, help="逗号分隔")
    p.add_argument("--parent-ids", default=None, help="逗号分隔")
    p.add_argument("--creator-ids", default=None, help="逗号分隔")
    p.add_argument("--time-type", default=None, choices=["ctime", "mtime", "otime", "stime"])
    p.add_argument("--start-time", type=int, default=None)
    p.add_argument("--end-time", type=int, default=None)
    p.add_argument("--order", default=None, choices=["asc", "desc"])
    p.add_argument("--order-by", default=None, choices=["ctime", "mtime"])
    p.add_argument("--scope", default=None, help="逗号分隔搜索范围")
    p.add_argument("--with-permission", action="store_true")
    p.add_argument("--with-link", action="store_true")
    p.add_argument("--with-total", action="store_true")
    p.set_defaults(handler=_cmd_drive_search_files)

    p = drive_sub.add_parser("rename-file", help="重命名文件（kdocs-cli）")
    p.add_argument("--file-id", required=True)
    p.add_argument("--dst-name", required=True, help="新文件名，须含后缀")
    p.add_argument("--drive-id", default=None)
    p.set_defaults(handler=_cmd_drive_rename_file)

    p = drive_sub.add_parser("copy-file", help="复制文件（kdocs-cli）")
    p.add_argument("--file-id", required=True)
    p.add_argument(
        "--dst-drive-id",
        default=None,
        help=(
            "目标云盘 ID；指向具体文件夹时可省略，由上游按 --dst-parent-id 解析；"
            "--dst-parent-id 0（某盘根）时必须显式指定"
        ),
    )
    p.add_argument("--dst-parent-id", required=True)
    p.add_argument("--drive-id", default=None)
    p.set_defaults(handler=_cmd_drive_copy_file)

    p = drive_sub.add_parser("save-as-file", help="另存为（kdocs-cli）")
    p.add_argument("--file-id", required=True)
    p.add_argument("--dst-drive-id", required=True)
    p.add_argument("--dst-parent-id", required=True)
    p.add_argument("--drive-id", default=None)
    p.add_argument("--name", default=None)
    p.add_argument("--on-name-conflict", default=None, choices=["fail", "rename"])
    p.set_defaults(handler=_cmd_drive_save_as_file)

    p = drive_sub.add_parser("list-my-files", help="浏览我的云文档根目录（kdocs-cli）")
    p.add_argument("--page-size", type=int, default=50)
    p.add_argument("--page-token", default=None)
    p.set_defaults(handler=_cmd_drive_list_my_files)

    p = drive_sub.add_parser("list-deleted-files", help="回收站文件列表（kdocs-cli）")
    p.add_argument("--page-size", type=int, default=20)
    p.add_argument("--page-token", default=None)
    p.set_defaults(handler=_cmd_drive_list_deleted_files)

    p = drive_sub.add_parser("restore-deleted-file", help="还原回收站文件（kdocs-cli）")
    p.add_argument("--file-id", required=True, help="取自 list-deleted-files 的 items[].file_id")
    p.set_defaults(handler=_cmd_drive_restore_deleted_file)

    p = drive_sub.add_parser("delete-file", help="删除文件（移入回收站）")
    p.add_argument("--file-id", required=True)
    p.add_argument("--drive-id", default=None, help="文件所在云盘 ID；不传自动解析")
    p.set_defaults(handler=_cmd_drive_delete_file)


def _build_dbsheet_parser(sub: argparse._SubParsersAction) -> None:
    dbsheet = sub.add_parser("dbsheet", help="多维表 DbSheet")
    db_sub = dbsheet.add_subparsers(dest="action", required=True)

    p = db_sub.add_parser("create-file", help="创建多维表文档")
    p.add_argument("--name", required=True, help="文件名，如 项目任务.dbt")
    p.add_argument(
        "--folder-id",
        default=None,
        help="目标文件夹 file_id；不传使用当前会话目录；传 0 为根目录",
    )
    p.add_argument(
        "--location",
        default=None,
        help="目标文件夹路径（如 工作/项目A）；--folder-id 优先",
    )
    p.set_defaults(handler=_cmd_dbsheet_create_file)

    p = db_sub.add_parser("get-schema", help="获取 Schema")
    p.add_argument("--file-id", required=True)
    p.set_defaults(handler=_cmd_dbsheet_get_schema)

    p = db_sub.add_parser("create-fields", help="批量新建字段")
    p.add_argument("--file-id", required=True)
    p.add_argument("--sheet-id", type=int, required=True)
    p.add_argument("--fields-file", required=True, help="字段定义 Markdown 表格")
    p.set_defaults(handler=_cmd_dbsheet_create_fields)

    p = db_sub.add_parser("update-fields", help="批量更新字段")
    p.add_argument("--file-id", required=True)
    p.add_argument("--sheet-id", type=int, required=True)
    p.add_argument("--fields-file", required=True, help="字段更新 Markdown 表格")
    p.set_defaults(handler=_cmd_dbsheet_update_fields)

    p = db_sub.add_parser("create-records", help="批量创建记录")
    p.add_argument("--file-id", required=True)
    p.add_argument("--sheet-id", type=int, required=True)
    p.add_argument("--records-file", required=True, help="记录 Markdown 表格")
    p.set_defaults(handler=_cmd_dbsheet_create_records)

    p = db_sub.add_parser("update-records", help="批量更新记录")
    p.add_argument("--file-id", required=True)
    p.add_argument("--sheet-id", type=int, required=True)
    p.add_argument("--records-file", required=True, help="更新记录 Markdown 表格（须含 id 列）")
    p.set_defaults(handler=_cmd_dbsheet_update_records)

    p = db_sub.add_parser("create-sheet", help="创建数据表")
    p.add_argument("--file-id", required=True)
    p.add_argument("--name", required=True, help="数据表名称")
    p.add_argument("--fields", required=True, help="字段 Markdown 表格文件路径")
    p.add_argument("--before-sheet-id", type=int, default=None)
    p.add_argument("--after-sheet-id", type=int, default=None)
    p.set_defaults(handler=_cmd_dbsheet_create_sheet)

    p = db_sub.add_parser("create-view", help="创建视图")
    p.add_argument("--file-id", required=True)
    p.add_argument("--sheet-id", type=int, required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--view-type", default="Grid")
    p.set_defaults(handler=_cmd_dbsheet_create_view)

    p = db_sub.add_parser("update-view", help="更新视图")
    p.add_argument("--file-id", required=True)
    p.add_argument("--sheet-id", type=int, required=True)
    p.add_argument("--view-id", required=True)
    p.add_argument("--name", default=None)
    p.add_argument(
        "--prefer-id",
        action="store_true",
        help="字段标识改用字段 id（默认用字段名）",
    )
    p.add_argument("--order-fields", default=None, help="逗号分隔字段名/ID，须含全部字段")
    p.add_argument(
        "--hide-fields",
        default=None,
        help='逗号分隔字段设为隐藏；传空串 "" 表示取消全部隐藏',
    )
    p.add_argument("--begin-field", default=None, help="甘特图起始日期字段")
    p.add_argument("--end-field", default=None, help="甘特图结束日期字段")
    p.set_defaults(handler=_cmd_dbsheet_update_view)

    p = db_sub.add_parser("delete-fields", help="批量删除字段")
    p.add_argument("--file-id", required=True)
    p.add_argument("--sheet-id", type=int, required=True)
    p.add_argument("--field-ids", required=True, help="逗号分隔的字段 ID")
    p.set_defaults(handler=_cmd_dbsheet_delete_fields)

    p = db_sub.add_parser("delete-records", help="批量删除记录")
    p.add_argument("--file-id", required=True)
    p.add_argument("--sheet-id", type=int, required=True)
    p.add_argument("--record-ids", required=True, help="逗号分隔的记录 ID")
    p.set_defaults(handler=_cmd_dbsheet_delete_records)

    p = db_sub.add_parser("delete-sheet", help="删除数据表")
    p.add_argument("--file-id", required=True)
    p.add_argument("--sheet-id", type=int, required=True)
    p.set_defaults(handler=_cmd_dbsheet_delete_sheet)

    p = db_sub.add_parser("delete-view", help="删除视图")
    p.add_argument("--file-id", required=True)
    p.add_argument("--sheet-id", type=int, required=True)
    p.add_argument("--view-id", required=True)
    p.set_defaults(handler=_cmd_dbsheet_delete_view)

    p = db_sub.add_parser("delete-empty-records", help="删除空记录")
    p.add_argument("--file-id", required=True)
    p.add_argument("--sheet-id", type=int, required=True)
    p.set_defaults(handler=_cmd_dbsheet_delete_empty_records)

    p = db_sub.add_parser("list-records", help="列举记录")
    p.add_argument("--file-id", required=True)
    p.add_argument("--sheet-id", type=int, required=True)
    p.add_argument("--page-size", type=int, default=None)
    p.add_argument("--page-token", default=None)
    p.add_argument("--view-id", default=None)
    p.add_argument("--fields", default=None, help="逗号分隔字段名/ID")
    p.add_argument("--max-records", type=int, default=None)
    p.add_argument("--text-value", default=None, choices=["original", "text", "compound"])
    p.add_argument("--filter-mode", default="AND", choices=["AND", "OR"])
    p.add_argument(
        "--criterion",
        action="append",
        default=None,
        help='筛选条件，可重复：字段:Operator:值（如 状态:Equals:进行中）',
    )
    p.set_defaults(handler=_cmd_dbsheet_list_records)

    p = db_sub.add_parser("get-record", help="获取单条记录")
    p.add_argument("--file-id", required=True)
    p.add_argument("--sheet-id", type=int, required=True)
    p.add_argument("--record-id", required=True)
    p.set_defaults(handler=_cmd_dbsheet_get_record)

    p = db_sub.add_parser("search-records", help="按 ID 检索记录")
    p.add_argument("--file-id", required=True)
    p.add_argument("--sheet-id", type=int, required=True)
    p.add_argument("--record-ids", required=True, help="逗号分隔的记录 ID")
    p.set_defaults(handler=_cmd_dbsheet_search_records)

    p = db_sub.add_parser("update-sheet", help="重命名数据表")
    p.add_argument("--file-id", required=True)
    p.add_argument("--sheet-id", type=int, required=True)
    p.add_argument("--name", required=True)
    p.set_defaults(handler=_cmd_dbsheet_update_sheet)

    p = db_sub.add_parser("get-form-meta", help="获取表单视图元数据")
    p.add_argument("--file-id", required=True)
    p.add_argument("--sheet-id", type=int, required=True)
    p.add_argument("--view-id", required=True)
    p.set_defaults(handler=_cmd_dbsheet_get_form_meta)

    p = db_sub.add_parser("update-form-meta", help="更新表单视图元数据")
    p.add_argument("--file-id", required=True)
    p.add_argument("--sheet-id", type=int, required=True)
    p.add_argument("--view-id", required=True)
    p.add_argument("--name", default=None)
    p.add_argument("--description", default=None)
    p.set_defaults(handler=_cmd_dbsheet_update_form_meta)

    p = db_sub.add_parser("get-view", help="获取单个视图详情（含排序/筛选配置）")
    p.add_argument("--file-id", required=True)
    p.add_argument("--sheet-id", type=int, required=True)
    p.add_argument("--view-id", required=True)
    p.set_defaults(handler=_cmd_dbsheet_get_view)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="WPS 云文档 / DbSheet / AP CLI")
    sub = parser.add_subparsers(dest="domain", required=True)
    _build_drive_parser(sub)
    _build_dbsheet_parser(sub)
    _build_ap_parser(sub)
    return parser


def _public_error_type(exc: BaseException) -> str:
    """把内部异常映射成基线的 `error_type` 字符串。

    `UpstreamValueError` / `UpstreamRuntimeError` 只是携带诊断的载体，对外沿用
    它们继承的基类名（`ValueError` / `RuntimeError`），与 master 保持一致。
    其它异常本来就用类名，直接返回。
    """
    from wps_diagnostics import UPSTREAM_PUBLIC_BASE

    for cls, public in UPSTREAM_PUBLIC_BASE.items():
        if isinstance(exc, cls):
            return public
    return type(exc).__name__


def main() -> None:
    _insert_paths()
    parser = _build_parser()

    args = parser.parse_args()
    if not hasattr(args, "handler"):
        parser.error("缺少子命令")
    from wps_diagnostics import attach_diagnostics, exception_diagnostics

    try:
        args.handler(args)
    except Exception as e:
        # 对外保留基线的两个类型值：内部用 UpstreamValueError / UpstreamRuntimeError
        # 携带诊断，但序列化时映射回它们各自继承的基类名，这样既有消费者拿到的
        # error_type 与 master 完全一致（普通异常本身就是类名，无需映射）。
        result: dict[str, Any] = {
            "success": False,
            "error": str(e),
            "error_type": _public_error_type(e),
        }
        # 只有带上游诊断的异常（schema 预检、v7 元数据、kdocs-cli 进程失败等）
        # 才追加 4.2 的字段。stage 先置为 cli 兜底，异常自带的实际阶段覆盖它。
        diagnostics = exception_diagnostics(e)
        if diagnostics:
            attach_diagnostics(result, {"stage": "cli", **diagnostics})
        _print_result(result)
        sys.exit(1)


if __name__ == "__main__":
    main()
