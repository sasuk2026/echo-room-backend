# -*- coding: utf-8 -*-
"""回音室多维表后端配置：表结构、字段映射、搜索权重。

所有信息来自对目标多维表 ceLaVo8n7wmN 的实际 schema 读取，
字段 id / 类型与云端保持一致，适配层据此做类型归一化。
"""
import os

# 目标多维表
FILE_ID = os.environ.get("ECHO_FILE_ID", "ceLaVo8n7wmN")
TABLE_URL = "https://www.kdocs.cn/l/ceLaVo8n7wmN"

# wps-docs 技能路径（dbsheet 模块所在）
# 云端部署时优先用仓库内 vendor 副本；本地可用 SKILL_PATH 覆盖
_HERE = os.path.dirname(os.path.abspath(__file__))
_VENDOR = os.path.join(_HERE, "vendor", "wps-docs")
if os.environ.get("SKILL_PATH"):
    SKILL_PATH = os.environ["SKILL_PATH"]
    _WPS_ROOT = os.path.join(SKILL_PATH, "wps-docs")
elif os.path.isdir(os.path.join(_VENDOR, "dbsheet", "scripts")):
    _WPS_ROOT = _VENDOR
    SKILL_PATH = os.path.join(_HERE, "vendor")
else:
    SKILL_PATH = "/home/lingxi/skills"
    _WPS_ROOT = os.path.join(SKILL_PATH, "wps-docs")
DBSHEET_SCRIPT_DIR = os.path.join(_WPS_ROOT, "dbsheet", "scripts")

# 只读字段：由云端自动生成 / 关联，写入时必须跳过
READONLY_TYPES = {
    "createdby", "createdtime", "lastmodifiedtime", "lastmodifiedby",
    "lookup", "formula", "button", "autonumber", "createdby",
}

# 各数据表定义：sheet_id -> 元信息
# fields: 字段名 -> {id, type, writable}
TABLES = {
    1: {
        "name": "回声室",
        "icon": "🚪",
        "primary": "账号",
        "fields": {
            "账号":             {"id": "B",  "type": "CreatedBy",        "writable": False},
            "昵称":             {"id": "C",  "type": "Lookup",           "writable": False},
            "话题":             {"id": "F",  "type": "Lookup",           "writable": False},
            "聊天消息":         {"id": "J",  "type": "MultiLineText",    "writable": True},
            "身份":             {"id": "M",  "type": "SingleSelect",     "writable": True,
                                 "options": ["主身份", "身份1", "身份2", "身份3", "身份4"]},
            "附件":             {"id": "U",  "type": "Attachment",       "writable": True},
            "举报":             {"id": "X",  "type": "Button",           "writable": False},
            "是否已被举报？":   {"id": "g",  "type": "SingleSelect",     "writable": True,
                                 "options": ["举报了"]},
            "创建时间":         {"id": "l",  "type": "CreatedTime",      "writable": False},
            "最后修改时间":     {"id": "m",  "type": "LastModifiedTime","writable": False},
            " 超链接":          {"id": "n",  "type": "Url",              "writable": True},
            "for who":          {"id": "BA", "type": "Contact",          "writable": True},
        },
        # 全文搜索字段及权重（权重越高排序越靠前）
        "search_fields": {"聊天消息": 3.0, "昵称": 2.0, "话题": 1.5, "身份": 1.0},
        "time_field": "创建时间",
    },
    10: {
        "name": "回音墙",
        "icon": "🧱",
        "primary": "偷偷写の漂流瓶",
        "fields": {
            "偷偷写の漂流瓶":       {"id": "i", "type": "MultiLineText", "writable": True},
            "回声":                 {"id": "j", "type": "MultiLineText", "writable": True},
            "回答你的人（可不留名）":{"id": "k", "type": "MultiLineText", "writable": True},
        },
        "search_fields": {"偷偷写の漂流瓶": 3.0, "回声": 2.0, "回答你的人（可不留名）": 1.0},
    },
    4: {
        "name": "个人档案库",
        "icon": "🗂️",
        "primary": "账号",
        "fields": {
            "账号":             {"id": "G", "type": "CreatedBy",      "writable": False},
            "昵称":             {"id": "H", "type": "MultiLineText",  "writable": True},
            "身份":             {"id": "I", "type": "MultipleSelect", "writable": True,
                                 "options": ["主身份", "身份1", "身份2", "身份3", "身份4"]},
            "想要讨论的话题":   {"id": "K", "type": "SingleSelect",   "writable": True,
                                 "options": ["我不知道"]},
        },
        "search_fields": {"昵称": 3.0, "身份": 1.5, "想要讨论的话题": 1.0},
    },
    3: {
        "name": "1话题区",
        "icon": "💬",
        "primary": "创建人",
        "fields": {
            "创建人": {"id": "D", "type": "CreatedBy",    "writable": False},
            "话题":   {"id": "E", "type": "SingleSelect", "writable": True, "options": ["我不知道"]},
        },
        "search_fields": {"话题": 3.0},
    },
    15: {
        "name": "真心话大冒险玩家登记表",
        "icon": "🎲",
        "primary": "玩家",
        "fields": {
            "玩家":     {"id": "5", "type": "CreatedBy",    "writable": False},
            "状态":     {"id": "6", "type": "SingleSelect", "writable": True},
            "抽取结果": {"id": "7", "type": "MultiLineText", "writable": True},
        },
        "search_fields": {"玩家": 2.0, "抽取结果": 2.0, "状态": 1.0},
    },
    6: {
        "name": "审核区域",
        "icon": "🛡️",
        "primary": "创建时间",
        "fields": {
            "创建时间": {"id": "V", "type": "CreatedTime",   "writable": False},
            "举报信息": {"id": "W", "type": "MultiLineText", "writable": True},
            "有无违规有请按按钮没有请删除信息": {"id": "Y", "type": "MultipleSelect", "writable": True},
            "被举报人": {"id": "a", "type": "Lookup",        "writable": False},
        },
        "search_fields": {"举报信息": 3.0, "被举报人": 2.0},
        "time_field": "创建时间",
    },
    13: {
        "name": "违规统计表",
        "icon": "⚠️",
        "primary": "账号",
        "fields": {
            "账号":     {"id": "1", "type": "Contact", "writable": True},
            "违规次数": {"id": "2", "type": "Number",   "writable": True},
        },
        "search_fields": {"账号": 2.0},
    },
    9: {
        "name": "潮汐监狱",
        "icon": "🔒",
        "primary": "入狱时间",
        "fields": {
            "入狱时间": {"id": "h",  "type": "CreatedTime", "writable": False},
            "引用账号 (违规统计表)": {"id": "BB", "type": "Contact", "writable": True},
        },
        "search_fields": {},
        "time_field": "入狱时间",
    },
    17: {
        "name": "誰是臥底詞彙名單",
        "icon": "🕵️",
        "primary": "文本",
        "fields": {
            "文本": {"id": "BC", "type": "MultiLineText", "writable": True},
        },
        "search_fields": {"文本": 3.0},
    },
    18: {
        "name": "誰是臥底登記表",
        "icon": "📝",
        "primary": "玩家登記，只需要創建一個",
        "fields": {
            "玩家登記，只需要創一個": {"id": "BD", "type": "CreatedBy",     "writable": False},
            "你的詞語是？":          {"id": "BE", "type": "MultiLineText", "writable": True},
        },
        "search_fields": {"你的詞語是？": 3.0},
    },
}

# 默认搜索表（聊天主阵地）
DEFAULT_SEARCH_TABLES = [1, 10, 4]

SERVER_HOST = os.environ.get("ECHO_HOST", "0.0.0.0")
# Render 注入 PORT；本地默认 8650
SERVER_PORT = int(os.environ.get("PORT") or os.environ.get("ECHO_PORT", "8650"))

# ============ AI 接口配置（来自 AI 地址文档 cn1dMwaDwnBl）============
AI_BASE_URL = os.environ.get("ECHO_AI_BASE", "https://freeai-f9v0.onrender.com/v1")
AI_MODEL = os.environ.get("ECHO_AI_MODEL", "nvidia/nemotron-3.5-super-vl:free")
# 文档中列出的可选模型，供切换
AI_MODELS = [
    "nvidia/nemotron-3.5-super-vl:free",
    "Qwen3.5-397B-A17B",
    "nvidia/nemotron-3-ultra-550b-a55b:free",
    "nvidia/nemotron-3-ultra-550b",
]
AI_TIMEOUT = int(os.environ.get("ECHO_AI_TIMEOUT", "60"))

# ============ 记忆库配置 ============
# 记忆以 JSONL 存本地，每次 AI 调用都追加一条；同时可选写回多维表
MEMORY_DIR = os.environ.get("ECHO_MEMORY_DIR",
                            os.path.join(os.path.dirname(os.path.abspath(__file__)), "memory"))
MEMORY_FILE = os.path.join(MEMORY_DIR, "ai_memory.jsonl")
# 是否把记忆同步写入多维表（sheet_id），0 表示只写本地
MEMORY_SYNC_SHEET = int(os.environ.get("ECHO_MEMORY_SYNC_SHEET", "0"))
MEMORY_MAX_CONTEXT = int(os.environ.get("ECHO_MEMORY_MAX_CONTEXT", "20"))

# ============ 浏览器/搜图配置 ============
# 图片搜索服务（HTML 页面，离线时可改用本地缓存目录）
IMAGE_SEARCH_ENGINE = os.environ.get("ECHO_IMG_ENGINE", "bing")
# 本地离线图片缓存目录：搜到的图下载后存这里，供离线复用
OFFLINE_IMAGE_DIR = os.environ.get("ECHO_OFFLINE_IMG_DIR",
                                   os.path.join(os.path.dirname(os.path.abspath(__file__)), "offline_images"))
BROWSER_HEADLESS = os.environ.get("ECHO_BROWSER_HEADLESS", "1") != "0"

# ============ APIHub 多模态 AI（来自 GitHub 令牌文档 cd20m17zcRgA）============
# 密钥不写入代码，从本地 secrets.json 或环境变量读取
import json as _json
_secrets = {}
_secrets_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "secrets.json")
try:
    with open(_secrets_path, encoding="utf-8") as _f:
        _secrets = _json.load(_f)
except Exception:
    pass

APIHUB_BASE = os.environ.get("ECHO_APIHUB_BASE", "https://apihub.agnes-ai.cn/v1")
APIHUB_KEY = os.environ.get("ECHO_APIHUB_KEY", _secrets.get("apihub_key", ""))
# apihub 可用模型（实测）
APIHUB_TEXT_MODELS = ["agnes-3.0-flash", "agnes-3.0-pro", "agnes-2.5-pro",
                      "agnes-2.5-flash", "agnes-2.5-pro-alpha", "agnes-sys1-1.0"]
APIHUB_VISION_MODELS = ["agnes-3.0-flash", "agnes-3.0-pro"]  # 实测支持 image_url
APIHUB_DEFAULT_MODEL = "agnes-3.0-flash"

# @召唤触发词（某人叫喵团并配图时，自动把图发给 AI 识图）
MENTION_TRIGGERS = ["@喵团", "喵团", "@猫猫", "喵呜"]
# 网页访问查资料
WEB_FETCH_TIMEOUT = int(os.environ.get("ECHO_WEB_TIMEOUT", "20"))
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"
