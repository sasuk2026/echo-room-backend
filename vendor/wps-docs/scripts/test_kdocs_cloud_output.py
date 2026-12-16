"""kdocs 云端存储路径解析单元测试。

覆盖第 2 块（wps-docs skill 路径跟随）的核心分支：
  - _get_cloud_output_location：200 / 404 降级 / 500 抛错 / 网络异常
  - _strip_drive_name：盘名前缀处理
  - _ensure_child_folder：找到复用 / 创建 / 分页
  - _resolve_session_target_folder：无状态组合逻辑

运行：cd skills/wps-docs/scripts && python -m pytest test_kdocs_cloud_output.py -v
"""

import os
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import kdocs
from kdocs import WpsClient


@pytest.fixture
def client():
    """构造 WpsClient 实例，绕过单例与真实会话初始化。"""
    WpsClient._instance = None
    c = WpsClient.__new__(WpsClient)
    c._session = MagicMock()
    c._v7_base = "https://api.wps.cn"
    c._v5_base = "https://365.kdocs.cn/3rd/drive"
    return c


@pytest.fixture
def session_id(monkeypatch):
    monkeypatch.setenv("SESSION_ID", "123123")
    return "123123"


# ──────────────────────────────────────────────────────────────
# _get_cloud_output_location
# ──────────────────────────────────────────────────────────────

class TestGetCloudOutputLocation:
    def test_returns_path_and_folder_id(self, client, monkeypatch):
        monkeypatch.delenv("CC_REGION", raising=False)
        client._session.get.return_value = {
            "code": 0,
            "data": {"path": "我的云文档/工作/报告", "folder_id": "folder-x", "ctime": 1},
        }

        path, folder_id = client._get_cloud_output_location()

        assert path == "我的云文档/工作/报告"
        assert folder_id == "folder-x"
        client._session.get.assert_called_once_with(
            "https://lingxi.wps.cn/api/public/v1/cloud_output_location"
        )

    @pytest.mark.parametrize(
        ("region", "query"),
        [(None, ""), ("  ", ""), ("prod", ""), (" lt ", "?x_cc_region=lt")],
    )
    def test_routes_config_and_title_to_the_same_environment(
        self, client, session_id, monkeypatch, region, query
    ):
        if region is None:
            monkeypatch.delenv("CC_REGION", raising=False)
        else:
            monkeypatch.setenv("CC_REGION", region)
        client._session.get.side_effect = [
            {"result": "ok", "data": {"path": kdocs._DEFAULT_CLOUD_OUTPUT_PATH}},
            {"result": "ok", "data": {"title": "Sales report"}},
        ]

        assert client._get_cloud_output_location() == (kdocs._DEFAULT_CLOUD_OUTPUT_PATH, "")
        assert client._get_session_title(session_id) == "Sales report"
        assert [call.args[0] for call in client._session.get.call_args_list] == [
            f"https://lingxi.wps.cn/api/public/v1/cloud_output_location{query}",
            f"https://lingxi.wps.cn/api/aioffice/v1/sessions/{session_id}/title{query}",
        ]

    def test_returns_default_when_path_empty(self, client):
        client._session.get.return_value = {"code": 0, "data": {"path": "", "folder_id": ""}}

        path, folder_id = client._get_cloud_output_location()

        assert path == kdocs._DEFAULT_CLOUD_OUTPUT_PATH
        assert folder_id == ""

    def test_raises_on_404(self, client):
        """服务端未上线时不降级，直接报错。

        发布顺序：先发服务端、再发 skill，正常情况下不会遇到 404；
        服务端回滚时需同步回滚 skill。
        """
        client._session.get.return_value = {
            "hint": "资源不存在",
            "msg": "（40402）",
            "result": "NotFount",
            "v7code": 404000001,
        }

        with pytest.raises(ValueError):
            client._get_cloud_output_location()

    def test_raises_on_500(self, client):
        client._session.get.return_value = {"code": 500, "msg": "internal"}

        with pytest.raises(ValueError):
            client._get_cloud_output_location()

    def test_raises_on_network_error(self, client):
        client._session.get.side_effect = RuntimeError("timeout")

        with pytest.raises(ValueError, match="查询云端存储位置失败"):
            client._get_cloud_output_location()


# ──────────────────────────────────────────────────────────────
# _strip_drive_name
# ──────────────────────────────────────────────────────────────

class TestStripDriveName:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("我的云文档/工作/报告", "工作/报告"),
            ("我的云文档/WPS灵犀", "WPS灵犀"),
            ("我的云文档", ""),
            ("工作/报告", "工作/报告"),
            ("我的云文档/项目 A/设计稿", "项目 A/设计稿"),
        ],
    )
    def test_strip(self, client, raw, expected):
        assert client._strip_drive_name(raw) == expected


# ──────────────────────────────────────────────────────────────
# _ensure_child_folder
# ──────────────────────────────────────────────────────────────

class TestEnsureChildFolder:
    def test_reuses_existing_folder(self, client):
        client._session.get.return_value = {
            "code": 0,
            "data": {
                "items": [
                    {"id": "other", "name": "别的", "type": "folder"},
                    {"id": "target", "name": "测试", "type": "folder"},
                ]
            },
        }

        with patch.object(client, "create_folder") as create:
            folder_id = client._ensure_child_folder("root", "测试", "drive")

        assert folder_id == "target"
        create.assert_not_called()

    def test_creates_when_missing(self, client):
        client._session.get.return_value = {"code": 0, "data": {"items": []}}

        with patch.object(client, "create_folder", return_value={"success": True, "data": "new-id"}) as create:
            folder_id = client._ensure_child_folder("root", "测试", "drive")

        assert folder_id == "new-id"
        create.assert_called_once_with("测试", parent_id="root", drive_id="drive")

    def test_paginates_until_found(self, client):
        client._session.get.side_effect = [
            {"code": 0, "data": {"items": [], "next_page_token": "p2"}},
            {"code": 0, "data": {"items": [{"id": "found", "name": "测试", "type": "folder"}]}},
        ]

        with patch.object(client, "create_folder") as create:
            folder_id = client._ensure_child_folder("root", "测试", "drive")

        assert folder_id == "found"
        create.assert_not_called()

    def test_raises_when_create_returns_no_id(self, client):
        client._session.get.return_value = {"code": 0, "data": {"items": []}}

        with patch.object(client, "create_folder", return_value={"success": True, "data": ""}):
            with pytest.raises(ValueError, match="未返回 folder_id"):
                client._ensure_child_folder("root", "测试", "drive")

    def test_raises_when_children_fails(self, client):
        client._session.get.return_value = {"code": 400000004, "msg": "not found"}

        with pytest.raises(ValueError, match="查询会话目录失败"):
            client._ensure_child_folder("root", "测试", "drive")


# ──────────────────────────────────────────────────────────────
# _resolve_session_target_folder
# ──────────────────────────────────────────────────────────────

class TestPickDriveId:
    """盘选择：名字优先于 source，避免企业账号落到企业盘。"""

    def test_prefers_name_over_source(self):
        items = [
            {"id": "company-id", "name": "我的企业文档", "source": "special"},
            {"id": "personal-id", "name": "我的云文档", "source": "private"},
        ]

        did = kdocs._pick_drive_id(
            items, sources=("special", "private"), names={"我的云文档"}
        )

        assert did == "personal-id"

    def test_falls_back_to_source_when_name_missing(self):
        items = [{"id": "eng-id", "name": "My Drive", "source": "special"}]

        did = kdocs._pick_drive_id(
            items, sources=("special", "private"), names={"我的云文档"}
        )

        assert did == "eng-id"

    def test_returns_none_when_no_match(self):
        items = [{"id": "x", "name": "其他", "source": "company"}]

        assert kdocs._pick_drive_id(
            items, sources=("special", "private"), names={"我的云文档"}
        ) is None

    def test_ignores_invalid_items(self):
        items = [None, "bad", {"name": "我的云文档"}]  # 最后一项无 id

        assert kdocs._pick_drive_id(
            items, sources=(), names={"我的云文档"}
        ) is None


class TestResolveSessionTargetFolder:
    def test_requires_session_id(self, client, monkeypatch):
        monkeypatch.delenv("SESSION_ID", raising=False)

        with pytest.raises(ValueError, match="缺少 SESSION_ID"):
            client._resolve_session_target_folder()

    def test_uses_configured_path(self, client, session_id):
        with (
            patch.object(client, "_get_cloud_output_location",
                         return_value=("我的云文档/工作/报告", "root-id")),
            patch.object(client, "_resolve_drive_id", return_value="drive"),
            patch.object(client, "_resolve_folder_drive_id") as probe,
            patch.object(client, "_wait_for_session_folder_name", return_value="测试"),
            patch.object(client, "_ensure_child_folder", return_value="session-folder") as ensure,
        ):
            result = client._resolve_session_target_folder()

        assert result == "session-folder"
        probe.assert_called_once_with("root-id")
        ensure.assert_called_once_with("root-id", "测试", "drive")

    @pytest.mark.parametrize("not_found_code", [400000004, 400008009, "400008009"])
    def test_rebuilds_when_root_deleted(self, client, session_id, monkeypatch, not_found_code):
        client._session.get.return_value = {"code": not_found_code, "msg": "file not found"}
        monkeypatch.setenv("CC_REGION", "zts")
        client._session.post.return_value = {"result": "ok", "data": {"folder_id": "rebuilt-id"}}
        with (
            patch.object(client, "_get_cloud_output_location",
                         return_value=("我的云文档/工作/报告", "gone-id")),
            patch.object(client, "_resolve_drive_id", return_value="drive"),
            patch.object(client, "_ensure_folder_by_path", return_value="rebuilt-id") as rebuild,
            patch.object(client, "_wait_for_session_folder_name", return_value="测试"),
            patch.object(client, "_ensure_child_folder", return_value="session-folder"),
        ):
            result = client._resolve_session_target_folder()

        assert result == "session-folder"
        rebuild.assert_called_once_with("工作/报告", drive_id="drive")
        client._session.post.assert_called_once_with(
            "https://lingxi.wps.cn/api/public/v1/cloud_output_location/repair?x_cc_region=zts",
            {"path": "我的云文档/工作/报告", "old_folder_id": "gone-id", "folder_id": "rebuilt-id"},
        )

    def test_repair_failure_keeps_recovered_target(self, client, session_id):
        client._session.post.side_effect = RuntimeError("writeback unavailable")
        with (
            patch.object(client, "_get_cloud_output_location",
                         return_value=("我的云文档/工作/报告", "gone-id")),
            patch.object(client, "_resolve_drive_id", return_value="drive"),
            patch.object(client, "_resolve_folder_drive_id", side_effect=FileNotFoundError()),
            patch.object(client, "_ensure_folder_by_path", return_value="rebuilt-id"),
            patch.object(client, "_wait_for_session_folder_name", return_value="测试"),
            patch.object(client, "_ensure_child_folder", return_value="session-folder"),
        ):
            assert client._resolve_session_target_folder() == "session-folder"
        client._session.post.assert_called_once()

    def test_builds_default_path_when_unconfigured(self, client, session_id):
        with (
            patch.object(client, "_get_cloud_output_location",
                         return_value=("我的云文档/WPS灵犀", "")),
            patch.object(client, "_resolve_drive_id", return_value="drive"),
            patch.object(client, "_ensure_folder_by_path", return_value="default-root") as ensure_path,
            patch.object(client, "_wait_for_session_folder_name", return_value="测试"),
            patch.object(client, "_ensure_child_folder", return_value="session-folder"),
        ):
            result = client._resolve_session_target_folder()

        assert result == "session-folder"
        ensure_path.assert_called_once_with("WPS灵犀", drive_id="drive")

    def test_passes_through_500_error(self, client, session_id):
        with (
            patch.object(client, "_get_cloud_output_location",
                         side_effect=ValueError("查询云端存储位置失败: internal")),
            pytest.raises(ValueError),
        ):
            client._resolve_session_target_folder()


class TestOtlTargetFolder:
    @pytest.fixture
    def otl_client(self, client, monkeypatch):
        monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "ap" / "scripts"))
        import ap

        monkeypatch.setattr(kdocs, "_get", lambda: client)
        monkeypatch.setattr(ap, "_kdocs_get", lambda: client)
        otl = ap.OtlClient.__new__(ap.OtlClient)
        otl._s = MagicMock()
        otl._v7 = client._v7_base
        return otl

    def test_recovers_missing_default_session_folder(self, otl_client, client, session_id):
        drive_meta = {"code": 0, "data": {"drive_id": "drive"}}
        client._session.get.side_effect = [
            drive_meta,
            {"code": 0, "data": {"items": [{"name": "session", "type": "folder", "id": "gone-child"}]}},
            {"code": 400008009, "msg": "file not found"},
            drive_meta,
            {"code": 0, "data": {"items": []}},
            drive_meta,
        ]
        client._session.post.return_value = {"code": 0, "data": {"id": "new-child"}}
        otl_client._s.post.return_value = {"code": 0, "data": {"link_id": "doc-link"}}

        with (
            patch.object(client, "_get_cloud_output_location", return_value=("我的云文档/报告", "root-id")),
            patch.object(client, "_resolve_drive_id", return_value="drive"),
            patch.object(client, "_wait_for_session_folder_name", return_value="session"),
            patch.object(otl_client, "_query", return_value={"blocks": []}),
        ):
            result = otl_client.create_doc("报告")

        assert result["success"] is True, result
        assert [call.args[:2] for call in client._session.post.call_args_list] == [
            ("https://api.wps.cn/v7/drives/drive/files/root-id/create", {"name": "session", "file_type": "folder"}),
        ]
        assert [call.args[0] for call in otl_client._s.post.call_args_list] == [
            "https://api.wps.cn/v7/drives/drive/files/new-child/create",
        ]

    def test_keeps_missing_error_for_explicit_parent(self, otl_client, client):
        client._session.get.return_value = {"code": 400008009, "msg": "file not found"}

        result = otl_client.create_doc("报告", parent_id="explicit-parent")

        assert result["success"] is False
        assert result["upstream_code"] == 400008009
        client._session.get.assert_called_once()
        client._session.post.assert_not_called()
        otl_client._s.post.assert_not_called()
