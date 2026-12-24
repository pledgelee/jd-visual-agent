# 京东新品视觉智能体｜接口设计

当前工作台路由由 [backend/app.py](../backend/app.py) 提供。V1 账号、项目、审批和交付接口列在[目标契约](#chapter-12)。

<a id="current-api"></a>

## 当前接口

本机写请求在 `X-JD-Session` 请求头中携带工作台令牌。健康探测提供服务身份。

| 方法及路径 | 已实现行为 |
|---|---|
| `GET /api/health`、`GET /api/session` | 探测生成服务及取得本机工作台令牌。离线原型可访问健康探测。 |
| `GET /api/system/health` | 受运维探测令牌保护。返回数据库、迁移、Worker、队列和对象存储就绪状态。`worker_heartbeats` 给出新鲜和过期实例数。 |
| `GET /api/models` | 读取能力目录，兼容负责人或本机模式传 `refresh=true` 刷新全部服务。 |
| `POST /api/providers/{id}/refresh-models` | 负责人或本机工作台仅刷新指定服务，返回该服务及其模型。 |
| `POST /api/providers/{id}/activate` | 正式站点负责人复验后启用服务器已加载的新版 TOML 配置。 |
| `GET /api/jobs`、`GET /api/jobs/{job_id}` | 查询最近任务或单个任务及关联产物。 |
| `POST /api/jobs` | 提交生成或编辑。同幂等键同参数返回已有任务，异参返回 409。编辑需先上传或选择参考图。 |
| `POST /api/jobs/{job_id}/cancel` | 取消尚未领取的任务。 |
| `POST /api/jobs/{job_id}/recover` | 有完整响应缓存时返回 `save_existing_response`，有已知可轮询编号时可返回 `poll_existing_request`。沿原任务恢复。 |
| `POST /api/assets`、`GET /api/assets/{asset_id}` | 上传参考图、读取媒体或使用 `download=true` 下载。在同一存储级别重传相同字节复用原对象键。 |

开发环境运行后可从 `/docs` 查看当前服务的 OpenAPI 页面。对接正式权限的实施顺序见[进度文档](PROGRESS.md#sequence)。

<a id="chapter-12"></a>

## 12. V1 状态与接口契约

### 12.1 状态分层

| 层 | 状态示例 | 推进依据 |
|---|---|---|
| 项目阶段 | input、shoot、facts、creative、batch、review、delivery | 七步导航位置和已完成检查 |
| 项目运行 | active、waiting_material、blocked_conflict、processing、completed、cancelled | 当前业务与工作项汇总 |
| 待办 | open、in_progress、done、cancelled、superseded | 目标版本及处理结果 |
| 计划 | draft、awaiting_owner、approved、running、paused、completed、superseded | 审批、子任务与版本 |
| 调用任务 | queued、running、waiting、succeeded、failed、uncertain、save_failed、cancelled | 沿用现有任务状态 |
| 产物 | generated、pending_review、approved、changes_requested、rejected、stale | 自动检查和人工审核 |
| 财务 | reserved、known、unknown_pending、confirmed_free、adjusted | 计费证据，与调用结果独立 |
| 正式包 | packaging、ready、superseded、revoked、delete_pending | 冻结清单、源对象和打包结果 |

项目阶段表示已进入的业务环节。用户浏览上一步时只改变页面视图。待办与任务分别显示处理人和运行状态。正式确认、修改和交接通过领域操作推进阶段，服务端返回最新阶段与可执行动作。

### 12.2 API 功能契约

路径为建议资源划分，代码实施时可统一命名，但必须保留表中的操作、权限和校验。

| 接口组 | 主要操作 | 写入守卫 |
|---|---|---|
| `/api/setup`、`/api/auth/*` | 初始化、登录退出、会话、改密与重置 | 初始化码/会话、限流、一次性令牌 |
| `/api/members`、`/api/invitations` | 新增邀请、启停、移交、成员影响 | 负责人、版本、转交检查 |
| `/api/me/tasks`、`/api/projects` | 我的任务、项目 CRUD、成员、阶段与时间线 | 当前身份与对象权限 |
| `/api/projects/{id}/skus`、`parameter-drafts` | SKU 与参数录入、导入预览和确认 | 类型、唯一性、来源与版本 |
| `/api/upload-sessions`、`/api/assets` | 分片上传、完成、标注、版本、影响、删除申请 | 由服务端按用途确定存储位置，校验归属、文件、摘要与引用 |
| `GET /api/asset-versions/{id}/preview`、`GET /api/asset-versions/{id}/download` | 读取具体版本的预览和文件 | 内部文件逐次核对身份、角色及项目权限，记录访问结果 |
| `POST /api/exports`、`GET /api/exports/{id}/download` | 生成并下载内部日志、账单等导出件 | 全店明细仅负责人，重新核权，禁止公开静态链接 |
| `/api/projects/{id}/evidence/*` | 检查清单、指派、提交、检查/排除、进入事实 | 必需覆盖、可选排除权限、快照 |
| `/api/projects/{id}/facts/*` | 修订、来源、冲突裁决、快照、确认与撤回 | 草稿可提前编辑。冻结确认须满足证据/冲突门禁，确认仅负责人 |
| `/api/projects/{id}/creative/*` | 调研、方向、样稿、探索授权、分镜、确认 | 事实基线、来源。付费探索额度仅负责人批准 |
| `/api/batch-plans/*` | 草稿、估值、批准、启动/暂停/恢复/取消 | 版本、预算、条款与幂等，批准范围内独立后台执行 |
| `/api/jobs/*`、`/api/models` | 现有任务、目录、失败项重试/局部重做、取消、恢复与核对登记 | 项目/工作台授权、真实能力、上游状态。新付费尝试复核当前业务授权与额度 |
| `/api/artifact-versions/{id}/reviews` | 检查、预检、采纳、通过、驳回、撤回 | 产物与依据摘要、角色、硬检查。初审仅负责人采纳后计入通过数 |
| `/api/projects/{id}/revisions`、`revision-extensions` | 一轮多目标修改、状态、差异、申请/批准追加轮次 | 默认两轮，追加仅负责人批准，轮次和费用授权同时校验 |
| `/api/projects/{id}/final-confirmations` | 最终确认、清单冻结 | 全部必需项、分类验收、负责人 |
| `/api/projects/{id}/deliveries`、`/api/package-jobs/*` | 建包、重试、下载、失效、交接 | 最终确认、源对象、权限和清单 |
| `/api/billing/*` | 摘要、明细、对账导入、核对、修正、内部导出 | 授权、精确金额、证据、幂等 |
| `/api/audit-events`、`/api/system/*`、`/api/providers/*` | 日志、健康、设置、价格条款、目录测试 | 管理权限、脱敏、版本 |

错误至少包含稳定 code、中文 message、request_id 和可处理的阻塞明细。401 为未登录，403 为权限不足，409 为版本/审批/额度冲突，422 为参数错误，410 可表示失效交付入口。安全报错不附密钥、堆栈或原始供应商响应。

<a id="requests"></a>

## 20.3 通用请求与错误约定

- 创建任务、审批、追加、打包等可重放的业务写入使用 UUID 幂等键。按店铺、操作、调用人、键保存规范化参数摘要与结果。相同操作重放先验证当前权限，再返回原结果。异参冲突返回 409。链路跟踪使用独立 request_id。
- 编辑和确认请求同时携带 expected_version 或 expected_hash，服务端自己重算当前值。授权以当前会话和数据库记录为准。
- 用户身份来自会话 Cookie，写接口使用会话绑定 CSRF。服务端生成 request_id 并返回给页面和日志。
- 列表带分页、权限过滤和稳定排序。任务轮询返回当前允许动作和安全错误，不输出密钥/原始上游报错。
- 本文件示例使用占位 ID 与演示数量表达结构，实际采用数据库生成值和批准清单。

未完成必需补拍检查时，接口返回 HTTP 409 和可操作的缺项。

```json
{
  "code": "evidence_incomplete",
  "message": "仍有必需补拍资料未通过检查",
  "request_id": "req_example",
  "blockers": [
    {"item_id": "evidence_item_id", "sku_id": "sku_id", "reason": "顶部照片尚未采纳", "action": "review_evidence"}
  ],
  "current_version": 7
}
```

### 项目与我的任务（T-01 已接入）

登录后进入 `/app#/tasks`，负责人可切换 `#/store`。新建使用 `POST /api/projects`，例如 `{"name":"抽纸盒","category":"家居收纳","specification":"大号","idempotency_key":"6bb2e75d-1bbb-4600-ba78-a8444a15ca81"}`。名称去首尾空格后为 1 至 200 字，类目和规格可留空。创建者加入项目并收到完善资料任务，店铺负责人保留终审权。相同请求重试会重新核权，返回同一项目和 `created:false`。异参同键返回 409。旧调用方可只传名称，无法享受请求去重。

| 方法及路径 | 行为与边界 |
|---|---|
| `GET /api/me/tasks?view=all` | 先限定店铺和可访问项目，再取本人创建、成员或本人有未决指派的项目。负责人无关的项目仅在全店入口可见。 |
| `GET /api/projects?view=all` | 负责人全店，运营限有效项目成员。无任何查询参数时兼容工作台，返回全部可见未归档项目。 |
| `GET /api/projects/{id}` | 返回 `project`，含成员、待办、阻塞、动作及按版本逆序的 `timeline`。独立操作记录仍从 `GET /api/projects/{id}/timeline` 查询。 |
| `GET /api/projects/{id}/jobs?page=1` | 负责人及有效成员可按项目 UUID 查看已有生成任务。按创建时间和编号倒序，每页 20 条，返回 `jobs`、`has_more`。历史详情根据 `has_events` 和读取权限提供任务事件，按产物权限预览、下载。仅 `can_recover` 为真且允许 `job.recover` 时可调用原任务的 `/recover`，操作时重新核权。 |
| `PATCH /api/projects/{id}` | 可访问的运营和负责人传 `expected_version` 和至少一个名称、类目或规格字段。成员加入正文或移除查询参数也可带版本，旧调用方可省略成员操作版本。版本冲突返回 409、`current`、`current_version`、`differences` 及请求号，用户比较后决定采用服务器内容或保留本人修改再保存。 |
| `POST /api/projects/{id}/cancel` | 负责人传 `expected_version`，取消后保留历史与已派发用量。禁止新增工作、上传、授权和审批。仍可移出成员、核对原任务、轮询或恢复保存已有响应。 |

创建响应丢失时，同一新建表单按名称、类目、规格去首尾空白后的组合复用请求编号。编辑后还原仍能找回原项目及初始待办。重新进入“新建项目”会使用新编号，允许同名项目。

个人和全店项目列表共用 `q`（名称、类目、规格子串）、`stage`、`member_id`、`view`、`page`（从 1 起）、`page_size`（默认 20，最大 100）。响应含 `projects`、`counts`、`total`、页码与页大小。计数与分页在同一权限和筛选快照计算。已取消、已交接和旧归档归 `history`，活跃且本人有未决事项归 `todo`，剩余归 `in_progress`。全部视图 `all` 优先待办，再按更新时间和 UUID 降序。每项含 `stage`、`pending_count`、`todo_count`、`assignee`、`next_action`、`updated_at`。账号停用或移出项目后即使是创建者也不会获得项目访问权。

### 商品资料（T-06 M1）

在“我的任务”打开项目的“资料输入”。`GET /api/projects/{id}` 返回同一版本的 `project.skus`、`enabled_sku_count` 和 `parameter_drafts`。下表路径均相对 `/api/projects/{id}`。负责人可访问本店项目，运营须为有效项目成员。归档项目仅可回看。所有下列请求都要带项目版本 `expected_version`，GET 放在查询参数，写入放在 JSON 正文并携带 UUID `idempotency_key`。写入使用会话 CSRF。

| 方法及路径 | 输入及结果 |
|---|---|
| `GET /skus`、`GET /parameter-drafts` | 返回对应数组、`project_version`、`total`、`page` 和 `page_size`，按创建时间与 UUID 排序。默认从第 1 页起每页 20 条，最多 100 条。 |
| `POST /skus` | 必填 `code`、`color`、`specification`，可填 `supplier`。新增默认启用，201 返回 `sku`。项目内同号返回 409 `sku_code_taken`，含停用编号。 |
| `GET /skus/{sku_id}/impact` | 返回 `project_version`、`sku_id`、`parameter_draft_ids` 和 `can_disable`。M1 仅计算手工草稿引用。 |
| `PATCH /skus/{sku_id}` | 传要修改的上述字段或布尔值 `enabled`。末个启用项不得停用，返回 409 `last_enabled_sku`。存在引用时先查看影响，再传 `acknowledge_impact:true` 确认停用，否则返回 409 `sku_referenced` 与 `impact`。重新启用沿用原 UUID。 |
| `POST /parameter-drafts` | 追加候选，201 返回 `parameter_draft`。示例见下。只接受本项目启用且不重复的 SKU。缺单位、空来源、跨项目关联或提交文件版本均返回 422。 |

```json
{
  "expected_version": 4,
  "idempotency_key": "4f7f0188-b9c3-4def-8977-547ec57a3683",
  "field_name": "长度",
  "raw_value": "约 12 厘米",
  "normalized_value": "120",
  "unit": "mm",
  "sku_ids": ["de117203-8523-4751-ba14-e4bcdc212067"],
  "source_type": "supplier",
  "source_ref": "供应商说明第 3 行"
}
```

来源类别支持 `supplier`、`measured`、`manual`。保留原文空白。规范值和单位由录入者填写，无量纲可填写“无量纲”。同一 SKU、同一字段名（忽略大小写）的规范值文本或单位不同，候选的 `conflict_sku_ids` 列出重叠的 SKU。系统不自动转换单位或选择事实。T-04 提供文件版本后再开放 `POST /parameter-imports` 的 CSV/XLSX 预览、行级修正与确认，T-10 和 T-11 负责事实引用与裁决。

写入成功还返回当前 `project`、本次生效的 `applied_version` 和 `replayed`。网络中断后沿用原键和正文重试，重新核权后返回原操作结果及项目现状。异参同键返回 409 `idempotency_conflict`。新请求遇到过期项目版本时返回 409 `version_conflict`、`current_version`、`current` 及 `differences`。页面保留输入，由成员核对后重新提交。

### T-25 审批与指派

以 `/api/projects/{id}` 为前缀，需当前项目访问权。写入使用登录会话、CSRF 和独立的 UUID `idempotency_key`。同店、同人、同操作复用该键时先核验当前权限，同参返回原结果，异参返回 409。

| 接口 | 约定 |
|---|---|
| `POST /work-items` | 传 `kind`、项目 UUID `target_id`、项目详情的 `brief_version` 作为 `target_version` 和幂等键。项目资料复核 `project_review` 自动交负责人。补拍 `reshoot`、修改 `revision` 还需 `reason` 与在职项目成员或负责人 `assignee_id`。成功返回 201。 |
| `POST /work-items/{work_item_id}/actions` | 传 `action`、幂等键与可选 `reason`。负责人 `approve` 或 `reject`，拒绝必填原因。指派接收人 `start` 后可 `complete`。发起人或负责人可 `withdraw` 未决事项。成功返回 200。 |
| `GET /work-items` | 项目详情也含 `work_items`。返回冻结目标、版本、摘要、影响、发起人、处理人、状态、处理记录和 `allowed_actions`。历史按提交时间倒序。 |
| `POST /approvals` | 限同项目已入库的 `asset`，固定版本 1。运营 `operator_review` 提交初审，负责人 `owner_adoption` 引用 `source_approval_id` 及同一目标版本，明确 `approved` 或 `rejected`。均须幂等键。初审与采纳保留独立记录。 |

写入返回 `work_item_id`、`status`、`audit_id` 与 `approval`（普通指派为空）。禁止伪造审批人和摘要。越权 403，目标不属于项目或不匹配返回 409。过期决定返回 409 `target_changed`，包含 `current`、`current_version`、`differences`、原待办编号及请求号。页面核对新资料后单独决定。项目复核只更新 `reviewed_version`，不推进阶段、发放执行授权或启动制作。四类最终确认由对应业务入口接入，通用接口拒绝直接终审。

`GET /api/me/tasks` 在每个项目附带最近一条本人未决 `work_item_id`。待办与 T-29 通知可定位到 `#/projects/{id}?work={work_item_id}`。通知按事件编号和接收人去重，独立维护已读状态，打开时重新校验成员权限。通知投递留待 T-29。

<a id="contract-4"></a>

## 20.4 阶段推进接口

阶段推进使用 `POST /api/projects/{id}/advance`，由服务端调用相应业务校验。正常推进一次只变更一级。第 3、4、6 步确认接口在批准事务中调用同一推进逻辑。浏览历史步骤只切换视图，显式提交变更后才触发版本影响计算。

```json
{
  "target_stage": "facts",
  "expected_project_version": 7,
  "evidence_checklist_id": "checklist_version_id",
  "idempotency_key": "uuid"
}
```

进入事实成功时，响应包含 project_version、stage、evidence_snapshot_id、blockers、allowed_actions 和 timeline_event_id。进入创意需带事实确认结果，进入交付需带最终确认结果，服务端核对这些对象是否属于当前项目与生效版本。

**当前联调边界**　T-01 的 `advance` 校验对象、版本和相邻阶段。浏览七步不会调用它。新项目可空资料保存。进入补拍时，服务端统计实际启用 SKU，缺少时返回 409 `stage_blocked` 和 `sku_required`，已有启用 SKU 时返回 `checklist_required`，待 T-08 接入适用模板与缺项清单。T-09 需核验同项目生效检查单才能冻结证据。后续确认步骤需接入对应领域对象，仅凭前端字段、通用审批或下载记录不能放行。T-21 仅在有效正式包交接事务中登记完成与归档。当前没有阶段成功推进或完成接口可用。

<a id="contract-5"></a>

## 20.5 费用授权与任务关联

负责人调用 `POST /api/batch-plans/{id}/approve` 时带入当前版本。响应包含批准的 plan_hash、budget_authorization_id、限制、剩余额度与允许动作。运营或负责人通过 `POST /api/batch-plans/{id}/start` 发起执行。服务端用同一计划版本防止跨用户重复启动。

```json
{
  "scope": "batch",
  "project_id": "project_id",
  "plan_id": "plan_version_id",
  "expected_plan_hash": "server_calculated_hash",
  "limits": {
    "max_calls": 6,
    "max_images": 6,
    "amount": null,
    "currency": null,
    "pricing_status": "unknown_pending"
  },
  "provider_id": "omyai",
  "model": "approved_model_id",
  "idempotency_key": "uuid"
}
```

金额未知的调用授权按负责人本轮明确确认的次数上限政策开放。调用次数和输出张数分别占用，多张 n=4 不能在“最多一张”授权下按一次调用放行。尺寸、质量、源图、操作与模型范围同时冻结，增加质量或更换模型不能利用原次数授权绕过确认。

正式生成任务复用已有 prompt、size、quality、count，补齐 project_id、batch_item_id、attempt_no、budget_authorization_id、fact_snapshot_id、creative_snapshot_id、reference_asset_versions、requested_by 与 request_id。探索任务使用 exploration_id 和方向草稿版本，此时允许 creative_snapshot_id 为空。工作台独立试验仅绑定工作台授权和来源，不伪造项目审批。

<a id="contract-6"></a>

## 20.6 审核与正式交接接口

人工审核提交 artifact_version_id、review_basis_id、expected_hash、检查项、结论与原因。运营提交记录为 preliminary。负责人本人决定或显式 adopt 后才生成有效结论。采纳批次逐项验证，不能因一项成功自动通过其他项。

最终确认响应包括 final_confirmation_id、acceptance_summary、delivery_manifest_id/hash、approved_artifact_versions 与 package_action。正式包 ready 后，运营提交 package_id、expected_manifest_hash、handover_note 和幂等键完成交接。浏览器下载请求只记 download_requested，不能替代交接与手动上架记录。

<a id="contract-7"></a>

## 20.7 追加轮次与费用的事务

| 请求 | 发起人 | 服务端结果 |
|---|---|---|
| `POST /api/projects/{id}/revision-extensions` | 项目运营或负责人 | 提交 cycle_id、expected_version、extra_rounds、target_ids、reason、费用或次数限制、幂等键。新增轮数须为正整数。创建待办，不改变可用轮数 |
| `POST /api/revision-extensions/{id}/approve` | 负责人 | 验证周期和目标仍有效，锁定并记录新增轮数、费用决定和授权编号，返回 updated_version、authorized_rounds、used_rounds、remaining_rounds |
| `POST /api/revision-extensions/{id}/reject` | 负责人 | 记录理由并通知申请人，原周期与预算保持原值 |
| `POST /api/projects/{id}/revisions` | 已获准的项目成员 | 原子校验剩余轮次、目标范围与费用，创建一轮多目标任务。超限返回 409 `revision_limit` 与申请入口 |

假设项目已用 2 轮，负责人批准再改 1 轮、仅限雾灰场景图、最多调用 1 次出 1 张。批准后可用 1 轮。提交成功后写入第 3 轮并耗尽额度。刷新重放同一请求返回第 3 轮记录。若改为两张，校验失败且不扣轮次。

<a id="account-lifecycle"></a>

### 账号生命周期（T-02）

首次访问先调用 `GET /api/setup`，浏览器会收到短期 HttpOnly Cookie 和 `csrf_token`。同一浏览器的标签页共享现有访客 Cookie 及其剩余有效期。所有账号写请求携带同源 `Origin`、`X-JD-Session`（值为 `csrf_token`）和 JSON 正文。登录签发新会话和绑定的令牌。退出或会话失效后重新获取。如果另一个标签页已更换 Cookie，账号页面收到 `csrf_invalid` 后会重新查询 `GET /api/setup` 并重试一次被拒绝的公开账号写请求。Cookie 使用 SameSite=Strict，在 HTTPS 下设置 Secure。

登录会话最长 7 天，12 小时无操作失效。服务器按 `jd_session` Cookie 的摘要查询 PostgreSQL。账号页的身份查询 `GET /api/auth/session` 和启动查询 `GET /api/setup` 仅读取状态，保留原空闲期限。身份查询会返回待确认的负责人移交，也会在会话撤销或过期后返回 401。会话列表、成员管理和其他正常操作刷新空闲期限，7 天绝对期限保持固定。

| 方法与路径 | 请求正文 | 成功响应 |
|---|---|---|
| `GET /api/setup` | 无 | `{initialized,csrf_token}` |
| `POST /api/setup` | `{setup_code,store_name,username,display_name,password}` | `{ok:true}` |
| `POST /api/auth/login` | `{username,password}` | `{user,store,pending_transfer,csrf_token}` |
| `GET /api/auth/session` | 无 | `{user,store,pending_transfer,csrf_token}` |
| `POST /api/invitations/accept` | `{token,password}` | `{ok:true}` |
| `POST /api/auth/reset-password` | `{token,password}` | `{ok:true}` |
| `POST /api/auth/logout`、`POST /api/auth/change-password`、`POST /api/auth/reauthenticate` | `{}`，改密 `{current_password,password}`，重认证 `{password}` | `{ok:true}` |
| `GET /api/auth/sessions`、`POST /api/auth/sessions/{session_id}/revoke` | 撤销正文 `{}` | `{sessions:[{id,current,created_at,last_seen_at,expires_at}]}` 或 `{ok:true}` |
| `GET /api/members` | 无 | `{members:[user],pending_transfer}` |
| `POST /api/members` | `{username,display_name,token}` | `{member:user}` |
| `POST /api/members/{member_id}/invite`、`POST /api/members/{member_id}/reset-password` | `{expected_version,token}` | `{member:user}` |
| `POST /api/members/{member_id}/revoke-invitation`、`POST /api/members/{member_id}/revoke-reset`、`POST /api/members/{member_id}/disable`、`POST /api/members/{member_id}/enable` | `{expected_version}` | `{member:user}` |
| `GET /api/members/{member_id}/impact` | 无 | `{assignments:[{id,kind}]}` |
| `POST /api/members/{member_id}/reassign` | `{expected_version,target_id}` | `{member:user}` |
| `POST /api/owner-transfers` | `{target_id,expected_version}` | `{transfer:{id,owner_id,target_id}}` |
| `POST /api/owner-transfers/{transfer_id}/accept`、`POST /api/owner-transfers/{transfer_id}/cancel` | `{}` | `{ok:true}` |

用户摘要含 `id`、`username`、`display_name`、`role`、`status`、`version`。密码长度为 8–128。登录名去除首尾空白，按 Unicode casefold 转换后在店内唯一。登录、改密和重认证共享失败计数，15 分钟内失败 5 次后返回 429。初始化码由部署时的 `JD_SETUP_CODE` 提供。负责人的浏览器用安全随机数生成 32 字节邀请码或重置码，以 64 位十六进制传入并线下交付，分别在 72 小时和 30 分钟后过期。服务端不回传密码或一次性凭证。改密、兑换重置码、停用和角色变更均撤销受影响的旧会话。未完成指派须先转交。停用、移交和审计导出要求最近 15 分钟内通过密码验证。

<a id="contracts"></a>

## 20.9 开发任务与关键接口对照

下表是第 12 节接口组的实现入口。路径以 `/api` 为前缀。写操作统一使用第 20.3 节的权限、幂等和版本检查。项目上下文中的 `{id}` 指路径中紧靠它的资源。

| 任务 | 首个可联调的请求或内部操作 | 返回或落库结果 |
|---|---|---|
| <a id="api-01"></a>T-01 | `POST /projects`、`GET /me/tasks?view=todo` | project_id、stage、next_action、assignee、counts |
| <a id="api-02"></a>T-02 | `POST /setup`、`POST /members`、`POST /invitations/accept`、`POST /auth/login` | 初始化与激活结果，登录后签发会话。一次性凭证在请求体内提交 |
| <a id="api-03"></a>T-03 | `GET /auth/session`、服务端 require_permission | 当前用户、角色、项目可用操作或 401/403 |
| <a id="api-04"></a>T-04 | `POST /assets/{id}/versions`、`GET /assets/{id}/impact` | 版本、访问级别、可见引用和影响对象 |
| <a id="api-05"></a>T-05 | `POST /brand-profiles/{id}/versions`、`POST /category-rules/{id}/versions` | 品牌及类目规则版本、核验状态、变更摘要 |
| <a id="api-06"></a>T-06 | `POST /projects/{id}/skus`、`POST /projects/{id}/parameter-drafts` | M1 维护 SKU 与手工来源候选。M2 的 `parameter-imports` 提供预览编号、错误行和确认导入 |
| <a id="api-07"></a>T-07 | `POST /upload-sessions`、`PUT /upload-sessions/{id}/files/{file}/parts/{part}`、`POST /upload-sessions/{id}/complete` | 已传分片、逐文件校验结果、版本或重复绑定记录 |
| <a id="api-08"></a>T-08 | `POST /projects/{id}/evidence/check`、`POST /projects/{id}/reshoot-tasks` | 覆盖矩阵、缺口、指导、处理人与待办 |
| <a id="api-09"></a>T-09 | `POST /evidence-items/{id}/reviews`、`POST /projects/{id}/advance` | 初审或采纳记录、冻结证据版本或缺项 |
| <a id="api-10"></a>T-10 | `GET /projects/{id}/facts`、`POST /facts/{id}/revisions` | 当前值、修订、来源和适用 SKU |
| <a id="api-11"></a>T-11 | `POST /fact-conflicts/{id}/resolve`、`POST /projects/{id}/facts/confirm` | 裁决、事实快照、采用文案和排除集 |
| <a id="api-12"></a>T-12 | `POST /projects/{id}/research`、`POST /projects/{id}/creative/briefs` | 公开来源、疑问、候选和方向简报 |
| <a id="api-13"></a>T-13 | `POST /projects/{id}/creative/samples`、`POST /explorations/{id}/approve` | 版式候选或探索授权，付费执行关联任务编号 |
| <a id="api-14"></a>T-14 | `POST /projects/{id}/creative/confirm` | 已确认样稿、输出单元、分镜与依赖摘要 |
| <a id="api-15"></a>T-15 | `POST /projects/{id}/batch-plans`、`POST /batch-plans/{id}/approve` | 计划版本、报价、模型和上限授权 |
| <a id="api-16"></a>T-16 | `POST /batch-plans/{id}/start`、`POST /jobs/{id}/recover` | 同一批次任务集或原响应恢复状态 |
| <a id="api-17"></a>T-17 | `POST /artifact-versions/{id}/reviews` | 依据版本、初审、采纳、驳回或撤回记录 |
| <a id="api-18"></a>T-18 | `GET /projects/{id}/acceptance` | 固定分母、分类结果、硬检查、视频结论、阻塞项 |
| <a id="api-19"></a>T-19 | `POST /projects/{id}/revisions`、`POST /projects/{id}/revision-extensions` | 已用与剩余轮次、修改目标、追加申请及审批 |
| <a id="api-20"></a>T-20 | `POST /projects/{id}/final-confirmations`、`POST /projects/{id}/deliveries` | 冻结清单、打包任务和校验结果 |
| <a id="api-21"></a>T-21 | `GET /deliveries/{id}/download`、`POST /deliveries/{id}/handovers` | 下载请求、运营交接和历史包状态分别记录 |
| <a id="api-22"></a>T-22 | `GET /models`、`POST /providers/{id}/refresh-models` | 服务商、原始模型 ID、能力、核验与授权状态 |
| <a id="api-23"></a>T-23 | `POST /jobs`、`GET /jobs/{id}` | 项目/探索授权、尝试号、候选、费用状态 |
| <a id="api-24"></a>T-24 | `GET /projects/{id}/impact?draft_id=…` | 命中依赖、可复用项和需重审的版本 |
| <a id="api-25"></a>T-25 | `GET /me/tasks`、`GET/POST /projects/{id}/work-items`、`POST /projects/{id}/work-items/{work_item_id}/actions`、各业务确认接口共用审批服务 | 目标版本、决定、审计编号、已关闭及新待办 |
| <a id="api-26"></a>T-26 | `GET /projects/{id}/timeline`、`GET /jobs/{id}/events`、`GET /audit-events`、`GET /system/errors` | 授权范围内可按 request_id 追查的事件 |
| <a id="api-27"></a>T-27 | 内部 reserve、settle、mark_unknown 操作 | 预算占用、数量、币种或未知状态与结算分录 |
| <a id="api-28"></a>T-28 | `POST /billing/usage-imports`、`POST /billing/charges/{id}/reconcile` | 匹配预览、差异、证据和修正分录 |
| <a id="api-29"></a>T-29 | `GET /me/notifications`、`POST /notifications/{id}/read` | 本人通知、未读数与有效工作项入口 |
| <a id="api-30"></a>T-30 | `POST /providers/{id}/terms`、`POST /providers/{id}/prices` | 版本、有效期、核验人、变更影响 |
| <a id="api-31"></a>T-31 | `GET /health`、`GET /system/health` | 最小身份探测，登录后按权限查看依赖、队列和心跳 |
| <a id="api-32"></a>T-32 | `POST /deletion-requests`、`POST /exports`、`GET /exports/{id}/download` | 影响范围、删除决定、受保护的内部导出任务与下载审计 |

### T-22 模型目录与配置

- 正式站点登录后读取目录。写入继承同源与 `X-JD-Session` 检查。运营可查看目录，不能强制刷新或启用新版。负责人启用前需在最近 15 分钟内验证过密码。未登录、无权限、服务不存在分别返回 401、403、404。
- 目录返回 `providers`、`models`、`allowed_actions` 和 `denial_reasons`。服务摘要包括 `id`、`name`、`version`、`default_model`、`discover`、`simulation_only`、`credential_configured`、`error` 和 UTC `last_success_at`。配置待启用时只返回标识、名称、`pending=true` 和提示。目录读取失败返回 200 和该服务的安全错误，移除失效模型，保留最近成功时间。刷新权限为 `provider.refresh`。
- 模型由 `provider_id` 与完整 `id` 定位。`declared_capabilities` 是上游声明，`manual` 标识手工授权。`modality`、`operations`、`sizes`、`qualities`、`max_count`、`async_supported` 及视频的 `durations`、`frame_rates` 描述能力。`combinations` 列出实际可选的操作、尺寸、质量、单次上限和是否需要参考图。`verified_combinations` 标明实测值，含精确张数。`terms_status`、`pricing_status` 分别显示条款和价目状态。
- 负责人创建授权时，非法组合返回 422。视频授权在 `scope` 指定整数 `duration`（秒）与 `frame_rate`，任务提交时放在请求顶层。新任务独立检查目录、授权与条款，模型或参数非法返回 400，授权无效、越界或条款未核验及过期返回 403，配置待启用返回 409。任务公开参数仅含请求字段和 `provider_version`。已受理的同号请求按原身份和参数重放，同号异参返回 409。
- 启用配置接口不接收地址、密钥或模型参数，返回 `provider_id` 和 `version`。重复启用同一配置沿用原版本。T-30 在设置页接入版本启用和条款价目录入。T-27 按任务配置版本、服务商、模型、操作与授权编号关联计价记录和真实结算，未知单价继续按次数和张数授权。

### T-03 已实现权限契约

以下接口已经接入 T-02 的 HttpOnly 会话 Cookie 和同源 `X-JD-Session` CSRF 证明。服务端从会话读取 `user_id`、店铺角色和当前有效 `project_members`，忽略请求体中的 actor、role、approver 或 project membership 字段。正式写请求在权限中间件和领域策略中分别校验会话、CSRF、项目范围和角色。

| 方法及路径 | 请求要点 | 成功结果 | 主要拒绝 |
|---|---|---|---|
| `POST /api/projects` | `{name}`，负责人或运营 | `{project, created, allowed_actions}`，创建者自动加入项目 | 401/403/409/422 |
| `GET /api/projects` | 会话 | 负责人返回店铺项目，运营只返回 active 成员项目。可见项目的负责人及运营均获得 `job.create`、`job.cancel`、`asset.upload` 和 `authorization.read`。运营的项目管理和预算授权拒绝原因为 `owner_required`。 | 401 |
| `POST /api/projects/{id}/members` | `{user_id}`，负责人 | `{member}`，同时写成员变更审计 | 403/404 |
| `DELETE /api/projects/{id}/members/{user_id}` | 负责人 | `{removed:true}`，即时撤销后续对象访问 | 403/404 |
| `POST /api/projects/{id}/approvals` | `operator_review` 只能 `decision=pending`。`owner_adoption` 必须引用同项目、同目标和同版本的运营初审 | 单独的 `approval` 行和 allowlisted 审计。采纳源记录一次性锁定 | 403/409 |
| `GET /api/projects/{id}/approvals` | 项目成员或负责人 | 当前项目审批记录和 `allowed_actions` | 403 |
| `POST /api/projects/{id}/authorizations` | 负责人提交 `provider_id`、`model`、`modality`、`operation`、`size`、`quality`、`max_calls`、`max_images`、未来 `expires_at`。编辑须在 `scope.reference_asset_id` 指定同项目参考图，文字生图须省略该字段。可选的 `scope.count` 是 1 至 4 的 JSON 整数，且须在图片总额度内。两个字段都不接受空值，`scope` 拒绝未知字段。 | 负责人批准的冻结授权 ID、额度、有效期及规范化的 `scope` | 403/404/422 |
| `GET /api/projects/{id}/authorizations` | 当前店铺负责人或该项目的 active 运营成员 | `{authorizations, allowed_actions}`，按批准时间倒序返回指定店铺和项目的授权 | 401 未登录，403 运营缺少有效项目成员身份或本机模式，404 负责人请求的项目不存在或不在当前店铺 |
| `POST /api/projects/{id}/authorizations/{authorization_id}/revoke` | 负责人 | `status=revoked`，写授权撤回审计 | 403/404 |
| `GET /api/models` | 任一 active 店铺会话 | 模型目录附带 `allowed_actions` 和安全 `denial_reasons` | 401 |
| `GET /api/jobs`、`GET /api/jobs/{id}` | 负责人全店，运营仅成员项目 | 过滤后的任务、资产、`allowed_actions` 和 `denial_reasons` | 401/403/404 |
| `POST /api/jobs` | 正式非模拟供应商必须提供负责人批准的 `authorization_id`。项目、供应商、模型、媒体、操作、尺寸、质量、参考图及调用张数须符合冻结授权和剩余额度。项目编辑中的参考图须归属同一项目。 | 202 `{created:true, job}`，任务绑定项目、授权、请求人和幂等键。合法重放返回 202 `{created:false, job}`。 | 403 缺少授权、授权不匹配、失效或额度不足。404 参考图不存在或不属于本项目。409 幂等冲突。 |
| `POST /api/jobs/{id}/cancel`、`POST /api/jobs/{id}/recover` | 当前项目成员或负责人 | 取消或原响应恢复 | 403/409 |
| `POST /api/assets?project_id={id}`、`GET /api/assets/{id}` | 上传、读取和 `download=true` 均检查项目对象范围 | 私有对象只返回受保护入口 | 401/403/404 |

授权列表的 `allowed_actions` 对负责人为 `["authorization.read", "approval.budget"]`，对 active 项目运营为 `["authorization.read"]`。`authorizations` 每项返回 UUID 字符串 `id`、`project_id`，字符串 `provider_id`、`model`、`modality`、`operation`、`size`、`quality`，整数 `max_calls`、`used_calls`、`max_images`、`used_images`，带时区的 ISO 8601 `expires_at`，以及 `status` 和 `scope`。`status` 可为 `approved`、`revoked`、`expired`、`exhausted` 或 `invalid`。列表和创建接口返回整数张数和小写连字符 UUID。未填写单次张数时，每次最多 4 张且受剩余图片额度限制。历史范围字段无效或参考图归属无效时，该授权禁止新调用，列表清空其范围并将原 `approved` 状态标为 `invalid`。可见项目没有授权时返回空数组。

正式任务重放须由原请求人提交，且请求人仍能访问原项目。服务端比较归一化后的调用方字段及原任务的项目和授权绑定。同一请求返回原任务当前状态，即使授权后来撤回、到期或用尽。重放无需再次排队或占用额度。复用幂等键但更改提示词、模型、项目、授权等字段时返回 409，响应不包含原任务。工作台对同会话中已经提交的相同请求沿用原编号，以便在连接中断或网关错误后核对结果。初次提交明确拒绝后清除编号，后续重放被拒绝时保留先前提交的编号。点击“新建任务”或更改参数后提交须通过当前授权检查。

已登录的请求人在可访问项目提交新任务时，缺少授权、授权失效、范围不匹配或额度不足会返回 403。项目审计写入一条 `permission_denied`，使用 `authorization_invalid` 错误码及与响应 `X-Request-ID` 相同的服务端编号。运营因缺少有效项目成员身份而被拒绝读取授权列表时记录 `project_access_denied`。运营尝试创建或撤回授权时返回 403 并记录 `access_denied`。拒绝审计仅记录店铺、请求人、同店项目和允许的事件字段。

工作台定时请求 `GET /api/jobs` 和 `GET /api/projects/{id}/authorizations` 时携带 `X-JD-Workbench-Poll: 1`，自动预览通过 `GET /api/assets/{id}?preview=1` 读取。服务端验证会话和对象权限，保持原空闲截止时间。交互请求与主动下载继续刷新活动时间，写请求照常验证 CSRF。轮询收到 401 时，工作台返回登录页。

工作台为当前可见的活动项目提供 `/app#/projects/{id}/timeline` 入口。任务摘要中的 `event_project_id` 是当前账号可见的正式项目绑定，未绑定时返回 `null`。匹配当前项目的任务可打开 `/app#/jobs/{id}/events`，两个页面均通过 T-26 接口重新核权。

Worker 使用独立服务身份。每次新提交按持久化任务复核授权范围并占用额度，进入供应商适配器前在派发锁内再次核对任务、授权和参考图归属。确认在调用前拒绝时，同一事务将任务置为失败、归还已占用的调用及图片额度并记录授权拒绝审计。负责人退出浏览器后，有效授权继续执行。已派发任务沿原请求保存和轮询，结果不明时保留额度待核对。拒绝审计记录服务端 request_id 和错误码。

<a id="event-diagnostics"></a>

## 任务事件与健康诊断

`GET /api/jobs/{id}/events?request_id={id}` 通过持久化任务解析店铺和项目，允许同店负责人及当前项目运营读取。历史工作台任务、其他店铺任务和运营已离开的项目返回 403。查询支持叠加时间、对象和错误码筛选，以及 `before_id` 和 `limit` 分页。

任务事件沿用创建时的 `X-Request-ID` 和发起人。负责人可按取消或恢复请求的 `X-Request-ID` 查询操作审计，其中记录实际操作者和任务 UUID。从这两类审计打开任务时按任务编号显示完整历史，沿用任务创建请求号的链接继续保留请求号筛选。成员变更审计区分新增、恢复和移除，`object_type=user`、`object_id` 为受影响成员，`project_id` 为同店项目。

`submitted` 表示本地获准进入派发窗口，供应商收件仍待确认。`responded` 表示适配器结果已作为原尝试的回执登记。`poll_started` 表示沿原上游任务轮询。明确超时用 `provider_timeout`，与 `uncertain` 状态一起保留并等待核对。尝试号按任务递增，用量只带白名单内的非负整数。

`GET /api/system/health` 接受负责人的有效会话，返回依赖状态及 `X-Request-ID`。数据库可用时，负责人可在 `GET /api/system/errors?request_id={id}` 查询该请求产生的同店故障码。运维可用部署 Bearer 凭证获取心跳、队列和最近任务错误，探针事件保留为内部记录。数据库不可用时，以同一请求号查服务日志。
