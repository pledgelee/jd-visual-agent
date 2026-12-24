# 京东新品视觉智能体｜V1 模型接入说明

2026-12-21 更新。负责人授权接入 OMYAI 底层图片接口，并要求支持后续增加生图、生视频服务商。

2026-12-22 修正原型的生图入口。点击后先检查服务身份与连接状态，连接失败时在原型内显示启动文件路径、复制和重试按钮。

> 2026-12-23 已确定正式部署到既有 PostgreSQL、MinIO 所在服务器。下文记录当前本机工具。生产部署、权限与存储要求见[开发功能文档 2.0](../京东新品视觉智能体-V1开发功能文档.html#t-31)。

## 1. 当前实现

- 本机 FastAPI 生成服务，默认监听 `127.0.0.1:8765`。
- 生图工作台可选择服务商、模型、尺寸、质量和张数，支持文字生图、单张参考图编辑。
- 模型列表实时读取服务商 `/v1/models`，缓存 120 秒，页面可手动刷新。
- PostgreSQL 保存任务、请求编号、状态、供应商配置快照和产物元数据。后台 Worker 执行模型调用。
- MinIO 保存参考图和输出文件。当前 `jd-visual-v1` 桶的公开读取设置沿用现有部署决定。
- 已完成结果可预览、下载原图，或作为参考图继续编辑。
- 请求中断记为“待核对”，恢复保存读取已缓存上游响应。相同请求编号返回已有任务。

真实生成入口位于首页“模型生图工作台”和第 4 步创意样稿中的链接。七步原型的模拟审批、批量制作、审核和 ZIP 导出仍使用原有示例记录。生成服务中的真实任务单独保存在 PostgreSQL，后续可将其关联到完整商品项目和审批快照。

## 2. 启动

本机已创建 `.venv` 并安装依赖。使用原 Windows 账号，双击以下启动文件启动服务。健康检查通过后自动在浏览器打开工作台。窗口需保持打开，正常关闭时应用会等待当前调用结束并保存结果。

[启动生图工作台](../../ops/启动生图工作台.cmd)

也可从项目根目录执行以下命令。

```powershell
.\.venv\Scripts\python.exe -X utf8 -B .\ops\start_generation.py
```

打开 `http://127.0.0.1:8765/generation` 进入真实生图工作台，打开 `http://127.0.0.1:8765/` 查看原型。启动器复用现有受限 SSH 隧道，将 PostgreSQL 和 MinIO 连接配置临时注入服务进程。

通过 `file://` 打开原型时，生图链接指向本机 `127.0.0.1:8765`。点击入口后先检查 `/api/health`，确认服务就绪再跳转。无法连接时会显示“启动本机生图服务”提示，可复制 `ops\启动生图工作台.cmd` 的完整路径，启动后点击“重新检测并打开”。服务端仅向本地文件页面开放无凭据的健康检查，模型调用和会话接口继续由同源工作台访问。

其他机器首次准备环境时执行以下命令，随后按中间件访问文档配置本机凭据。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## 3. 密钥与服务商配置

用户提供的 OMYAI 密钥已使用 Windows DPAPI 保存在当前用户的 `%LOCALAPPDATA%\JDVisualV1\omyai_api.dpapi`。服务端解密使用，前端页面、localStorage、配置 TOML 和仓库文件均不含该密钥。

服务商配置见 [providers.toml](../../config/providers.toml)。优先读取配置指定的环境变量，例如 `OMYAI_API_KEY`，缺少环境变量时读取 DPAPI 文件。更换密钥可运行隐藏输入工具。

```powershell
.\.venv\Scripts\python.exe -X utf8 -B .\ops\provider_credentials.py omyai
```

接口地址、模型目录和密钥引用属于独立配置。环境变量可覆盖配置文件路径 `JD_PROVIDER_CONFIG`，本机响应缓存目录可通过 `JD_GENERATION_DATA` 设置。

## 4. 已发现模型

本轮使用当前令牌查询到以下 7 个生图模型，模型 ID 保留完整后缀。

- `gpt-image-2-special`
- `gpt-image-2.5-flare-special`
- `gpt-image-2.5-special`
- `gpt-image-2.5-sunburst-special`
- `gpt-image-2.6-flare-special`
- `gpt-image-2.6-special`
- `gpt-image-2.6-sunburst-special`

默认模型选用 `gpt-image-2.6-flare-special`，默认单张、1024 × 1024、low 质量。已完成该组合的真实生成与编辑验证。其他模型、尺寸、质量及多张输出需逐项验证，界面参数来自本地能力配置。

模型目录可见性、渠道可用性、价格及商用和数据留存条款分别核验。当前接入测试采用通用杯子图片与提示词。店铺真实商品素材的外发沿用项目约定。

## 5. 扩展服务商与协议

代码分为四部分。

| 部分 | 文件 | 作用 |
|---|---|---|
| 服务商配置 | `config/providers.toml`、`backend/settings.py` | 保存服务商 ID、地址、密钥引用、参数范围和默认模型 |
| 模型目录与注册 | `backend/providers/registry.py` | 组合多服务商目录，按服务商 ID 与模型 ID 定位 |
| 协议适配器 | `backend/providers/base.py`、`openai_images.py` | 隔离模型发现、提交与上游任务轮询 |
| 任务与文件 | `backend/app.py`、`store.py`、`worker.py`、`media.py` | 接收请求、持久化、执行、保存和下载 |

### 新增 OpenAI 兼容生图服务

在 TOML 追加一个服务商区块，为其设置独立密钥环境变量或 DPAPI 文件，然后重启服务。

```toml
[[providers]]
id = "another_images"
name = "另一家图片服务"
base_url = "https://images.example.com"
adapter = "openai_images"
api_key_env = "ANOTHER_IMAGES_API_KEY"
credential_file = "another_images.dpapi"
default_model = "provider-confirmed-model"
discover = true
models = ["provider-confirmed-model"]
sizes = ["1024x1024"]
qualities = ["low"]
operations = ["generate", "edit"]
max_count = 2
terms_status = "unverified"
pricing_status = "unknown"
```

自动发现要求当前令牌目录返回完整 ID 并声明 `image-generation`。缺少能力标记时只采纳 `models` 显式列出的可见模型。上游声明其他类型、未返回该 ID 或刷新失败时，不从本地补回模型。目录连接与读取超时各至多 20 秒。

对没有发现接口的服务，将 `discover` 设为 `false`，在 `models` 写完整 ID，并在相应的 `[providers.model_options."模型ID"]` 加入 `manual_authorized = true`。此标记由部署人员核实该密钥权限后录入。工作台会标示手工授权，加载手工目录仅检查本机密钥可读。正式调用仍需有效条款和明确授权。

单个模型的尺寸、质量和操作能力可覆盖服务商默认值。

```toml
[providers.model_options."provider-confirmed-model"]
sizes = ["1024x1024", "1536x1024"]
qualities = ["low", "high"]
operations = ["generate"]
combinations = [
    { operation = "generate", size = "1024x1024", quality = "low", max_count = 2 },
    { operation = "generate", size = "1536x1024", quality = "high", max_count = 1 },
]
verified_combinations = []
```

省略 `combinations` 时按已配置的操作、尺寸、质量组合，单次最多 4 张，编辑必须提供一张参考图。实测后逐条登记 `verified_combinations`，每条含 `operation`、`size`、`quality` 和实际 `count`。默认配置只记录第 4 节的两条实测组合。不要通过重复付费验证补记录。

条款和价目可标记为 `verified` 或 `expired`，未核验分别用 `unverified` 和 `unknown`。条款有截止时间时使用带时区的 ISO 8601 字符串 `terms_valid_until`。正式站点阻止条款未核验或已过期的付费调用。未知单价按负责人批准的次数和张数执行。

首个版本由服务器首次使用时登记。修改受控 TOML、重启 Web 和 Worker 后，正式站点需负责人核对并通过[配置启用接口](../API.md#api-22)启用，随后重新批准新调用。本机独立模式自动应用本机文件。更换服务地址时为新端点设置独立密钥引用，并为未完成任务保留原引用及适配器。历史任务只保存引用，覆盖同名环境变量无法找回旧密钥。

### 新增视频或其他协议

新增适配器并注册到 `ADAPTERS`。适配器提供 `list_models`、`submit` 和 `poll`，使用统一 `ModelInfo`、`GenerationRequest`、`ProviderResult`。

异步调用返回 `pending` 和 `remote_id`，Worker 保存编号并继续轮询。已提交任务保留编号，恢复时轮询原任务。结果采用 URL 或 base64 输出，由媒体层保存 MP4、WebM 或图片。

视频适配器在 `ModelInfo` 声明 `durations`、`frame_rates` 和 `async_supported`，收到的 `GenerationRequest` 包含 `duration` 和 `frame_rate`。缺少时长或帧率的模型不会出现在目录。当前仅接入 `openai_images`，尚无真实视频服务。

## 6. 任务状态与避免重复提交

| 状态 | 含义与处理 |
|---|---|
| `queued` | 等待执行，可取消 |
| `running` | Worker 已领取并开始处理，租约定期续期 |
| `waiting` | 已取得异步上游编号，等待下一次轮询 |
| `succeeded` | 输出已写入 MinIO 和数据库 |
| `failed` | 服务商明确拒绝或配置校验失败 |
| `uncertain` | 超时、连接或进程中断，需要核对原调用 |
| `save_failed` | 上游已返回，后续下载或保存失败，可恢复已有响应 |
| `cancelled` | 尚未执行的任务已取消 |

浏览器生成 UUID 请求编号。同一编号和相同参数会返回原任务，不同参数返回 409。点击“新建任务”建立另一次请求。

已取得的成功响应先保存到 `%LOCALAPPDATA%\JDVisualV1\generation\responses`，随后落入 MinIO。恢复操作使用缓存响应，跳过模型提交。图片输出使用确定的产物编号，已保存文件在恢复时复用。

本地去重无法保证供应商在连接中断后撤销调用。未取得响应时保留“待核对”，按供应商使用日志核对收费和结果。

## 7. 验证结果与限制

### 已验证

- 当前令牌鉴权和 7 个模型发现。
- 真实生成蓝色陶瓷杯，1024 × 1024 PNG，随后以参考图编辑为鼠尾草绿。
- 两张成功结果写入 MinIO，任务与来源写入 PostgreSQL，文件可由接口读取。
- 真实 HTTP 下的模型选择、任务建立、重复提交、参考图上传、参数拒绝、会话和来源检查。
- 页面使用真实 API 数据快照与成图验证了预览、下载、继续编辑、上传、新建请求和 320、390、768、1440 像素布局。
- 15 项自动测试覆盖保存恢复、付费请求去重、异步上游轮询、适配器参数、multipart 参考图上传、错误内容过滤、本地文件健康检查边界及服务就绪后打开浏览器。
- 已验证文件和 HTTP 两种原型入口，包含服务离线时保留原页面、正确启动路径、重试成功跳转、服务身份检查及手机提示框布局。本次入口修正未提交付费模型调用。

运行回归测试可执行以下命令。

```powershell
.\.venv\Scripts\python.exe -X utf8 -B -m unittest discover -s tests -v
```

### 本轮保留情况

- 当前代理执行环境内，Python 常驻服务曾多次无异常栈退出，独立标准 HTTP 服务也出现同类现象。尚未确认根因及用户本机手动启动后的长期稳定性，当前未保留运行中的实例。
- 2026-12-22 再次启动时，后台启动被自动审批拦截，返回 `blocked by policy`。随后前台启动可显示监听地址，但检查时进程已退出。页面入口已增加状态检测，常驻运行问题仍需处理。
- 本轮验证累计提交 4 次付费图片调用，其中 1 次生图和 1 次编辑的成图已保存。另 2 次编辑在本机进程中断后缺少返回图片，供应商日志显示已计费，数据库已保留“待核对”、上游编号和计费证据。每次供应商记录为 15000 额度单位，实际金额按站内使用记录核对。
- 两条记录可按状态 `uncertain`、参考图编辑和供应商已计费标记在受控任务库中核对。保留上游编号，禁止自动重提。
- 浏览器到编辑上游再到返回图片的整条长期请求验证受上述进程退出影响。编辑上游与本地保存链已分别验证成功。
- 当前服务按本机单店运行，真实账号、项目级授权、正式审批快照、分类验收与整包导出待后续业务开发接入。公网部署需先完成对应配置。

接口参考来自 [OMYAI 使用文档](https://docs.omyai.vip/docs/guide/image-mcp/) 和 [OMYAI 图片工作台教程](https://docs.omyai.vip/docs/ai-image/canvas/)，模型以当前令牌返回目录为准。
