# 回音室后端（Echo Room Backend）

为多维表 `ceLaVo8n7wmN`（https://www.kdocs.cn/l/ceLaVo8n7wmN）打造的后端服务。
**零第三方依赖**（Python 标准库 http.server + 内置 wps-docs 的 dbsheet 模块），一条命令即可植入运行。

## 一步植入

```bash
bash /home/lingxi/workspace/echo_room_backend/start.sh
```

启动后访问 `http://127.0.0.1:8650/`。可用环境变量改端口/目标表：
`ECHO_PORT`、`ECHO_FILE_ID`、`SKILL_PATH`。

## 适配的表与字段

已按云端真实 schema 固化映射，覆盖全部 11 张表：

| sheet_id | 表名 | 主要可写字段 |
|---|---|---|
| 1 | 回声室（核心聊天） | 聊天消息、身份、附件、超链接、for who |
| 10 | 回音墙 | 偷偷写の漂流瓶、回声、回答你的人 |
| 4 | 个人档案库 | 昵称、身份、想要讨论的话题 |
| 3 | 1话题区 | 话题 |
| 15 | 真心话大冒险玩家登记表 | 状态、抽取结果 |
| 6 | 审核区域 | 举报信息、违规选项 |
| 13 | 违规统计表 | 账号、违规次数 |
| 9 | 潮汐监狱 | 引用账号 |
| 17 | 誰是臥底詞彙名單 | 文本 |
| 18 | 誰是臥底登記表 | 你的詞語是？ |

字段适配层（`backend.adapt_for_write`）自动处理：
- **只读字段**（CreatedBy / CreatedTime / Lookup / Button / LastModifiedTime 等）写入时自动忽略；
- **MultipleSelect / Link**：字符串按 `;` 拆成数组；
- **Number / Checkbox**：转数字 / 布尔；
- **SingleSelect**：校验预设选项（云端允许新增时不阻塞）。

## 搜索功能（核心）

`GET /search` 支持：
- 跨表全文检索，按字段权重排序（聊天消息权重最高）；
- 空格分词 AND、`mode=regex` 正则、`case_sensitive` 大小写开关；
- 结构化过滤：`identity`、`nickname`、`topic`、`date_from`、`date_to`；
- 分页 `limit` / `offset`，返回命中字段详情与 record_id。

示例：
```bash
# 搜索"辣条"
curl 'http://127.0.0.1:8650/search?q=辣条'
# 只在回声室搜"新的一天"，限定昵称"🦐"
curl 'http://127.0.0.1:8650/search?q=新的一天&sheet_id=1&nickname=🦐'
# 正则搜索
curl -G 'http://127.0.0.1:8650/search' --data-urlencode 'q=海龟汤|谜语' --data-urlencode 'mode=regex'
```

## API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 健康检查 |
| GET | `/tables` | 列出所有表/字段 |
| GET | `/stats` | 各表记录数 |
| GET | `/search` | 全文搜索 |
| GET | `/rows?sheet_id=1&limit=100` | 读取记录 |
| POST | `/rows` | 新增记录 `{sheet_id, fields}` |
| PUT | `/rows` | 更新 `{sheet_id, record_id, fields}` |
| DELETE | `/rows` | 删除 `{sheet_id, record_ids}` |
| POST | `/message` | 发消息到回声室 `{message, identity}` |
| POST | `/wall` | 投递回音墙 `{bottle, echo, answer}` |
| POST | `/profile` | 登记档案 `{nickname, identities, topic}` |
| POST | `/cache/clear` | 清空搜索缓存 |
| GET | `/rows-full?sheet_id=1` | **完整读取**（含账号头像/ID/昵称、昵称、身份、话题等所有字段） |
| GET | `/record?sheet_id=1&record_id=xxx` | 单条完整记录 |
| POST | `/upload-image` | 上传图片→返回可写入附件的对象 `{source, file_name}` |
| POST | `/message-images` | 发带图片附件的消息 `{message, images:[路径/URL]}` |
| POST | `/message-link` | 发网址到『超链接』字段 `{message, url}` |
| POST | `/search-images-post` | **搜图→下载→上传→发帖**一条龙 `{query, max_count}` |
| POST | `/ai` | 调用 AI，`{messages}`；每次调用自动写记忆 |
| GET | `/ai/models` | 可用模型列表 |
| GET | `/memory` / `?view=stats` | 查看记忆库条目/统计 |
| POST | `/memory/clear` | 清空记忆库 |

## 新增能力说明

### 1. 查看回音室所有信息
`/rows-full` 返回全部 12 个字段，包括账号（头像、companyId、账号ID、nickName）、
昵称（Lookup）、话题、身份、附件、超链接、时间等，账号/昵称等只读字段原样展示。

### 2. 本地离线浏览器搜图 → 附件
`/search-images-post` 完整链路：Playwright 驱动本地 Chromium 打开 Bing 图片搜索 →
抓取图片地址 → 下载到 `image_cache/`（本地离线留存）→ 上传到云端拿到 attachment_id →
写入『附件』字段发帖。也可拆开用 `/upload-image` + `/message-images`。
附件写入格式已实测通过：`[{fileName,size,source:upload_ks3,type,uploadId}]`。

### 3. 发网址到链接
`/message-link` 写入『超链接』字段，云端自动转成 `[{address,displayText}]`。

### 4. AI 记忆库
使用文档 `cn1dMwaDwnBl` 提供的接口：`https://freeai-f9v0.onrender.com/v1`，
默认模型 `nvidia/nemotron-3.5-super-vl:free`（另有 3 个可选，见 `/ai/models`）。
每次调用 `/ai` 都会自动把本轮问答追加到 `memory/ai_memory.jsonl`（JSONL 持久化），
下次调用自动带入最近 20 条作为上下文。可用 `ECHO_MEMORY_SYNC_SHEET=N` 把记忆同步写入指定多维表。

## 多模态 AI / 联网（来自 GitHub 令牌文档 cd20m17zcRgA）

APIHub 网关（`https://apihub.agnes-ai.cn/v1`）支持文字、识图、视频，密钥存本地
`secrets.json`（**已加入 .gitignore，不会上传**），也可用环境变量 `ECHO_APIHUB_KEY`。

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/see-image` | AI 看图片 URL：`{image_url, question}` |
| POST | `/see-local-image` | AI 看本地图：`{path, question}` |
| GET | `/fetch-url?url=...` | 抓取网页正文 |
| POST | `/web-search` | 联网搜索：`{query}` |
| POST | `/web-answer` | 联网查资料后 AI 作答：`{question}` |
| POST | `/watch-mentions` | **值守**：发现「@喵团 + 配图」自动识图并回复 |

`/watch-mentions` 流程：扫描回音室新消息 → 命中召唤词（@喵团/喵团/@猫猫/喵呜）
且带图片（附件或消息内图片URL）→ 发给 AI 识图 → 自动发回复到回音室，
用游标文件避免重复回复。可传 `{"auto_reply": false}` 只扫描不回复。

## 仓库
私有仓库：https://github.com/sasuk2026/echo-room-backend
密钥/缓存/记忆等敏感或临时文件均不入库。

## 在 Python 中直接调用（不经 HTTP）

```python
from backend import EchoBackend
b = EchoBackend()
print(b.search("辣条", sheet_ids=[1], limit=10))
b.post_message("喵呜～来啦 🐱", identity="主身份")
```
