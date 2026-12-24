# 京东新品视觉智能体｜数据库设计

现有持久化由 [backend/store.py](../backend/store.py) 管理。下文区分已实现的表和 V1 目标模型。

<a id="current-data"></a>

## 当前表结构

| 表 | 主键与约束 | 主要字段与用途 |
|---|---|---|
| `generation_jobs` | `id` 为主键，`idempotency_key` 和非空 `dispatch_id` 唯一，`(status, created_at)` 用于任务查询 | `project_id` 为文本，`request` 和 `usage` 为 JSONB。保留请求摘要、一次性派发编号、上游回执、可轮询标记、错误、领取者、租约与创建和更新时间。 |
| `generation_provider_attempts` | 按尝试编号记录提交与轮询 | 在请求前登记。上游回执和审计事件可以在原租约结束后附到该尝试。 |
| `generation_assets` | `id` 为主键，`job_id` 可空且引用 `generation_jobs.id`，`(storage_location, object_key)` 唯一 | 记录 MIME、字节数、JSONB 元数据和创建时间。对象内容保存在 MinIO。 |
| `generation_asset_intents` | 按资产 ID 与存储位置、对象键去重 | 在对象写入前保存内容摘要及索引字段，供重传和后台对账。 |
| `generation_worker_heartbeats` | 每个实例独立记录 | 健康检查统计最近 90 秒内及过期的心跳。 |
| `account_instance`、`stores`、`users` | 单店初始化锁、负责人唯一约束和延迟外键、店内登录名唯一 | 初始化前已分配审计范围。账号写请求在同一事务中核验会话、提交业务变更并追加审计。 |
| `sessions`、`invitations`、`password_reset_tokens`、`login_attempts` | 会话与一次性码只保存摘要 | 记录有效期、使用及撤销时间。登录失败计数按规范化登录名摘要共享。 |
| `account_assignments`、`owner_transfer_requests` | 未完成指派需要活跃成员，每店仅一条待确认移交 | T-25 接入时在业务事务内同步登记与关闭指派。负责人移交同时交换角色、转交未完成指派并撤销双方会话。 |
| `owner_recoveries` | 以请求编号关联审计 | 记录受控主机恢复操作的运维标识、数据库角色和原因。 |
| `projects`、`project_members` | 项目属于店铺，成员唯一且可移除 | 两种角色可创建，负责人管理运营成员。运营访问需有效成员行，创建或指派记录本身不授予权限。 |
| `project_stage_events` | 项目和版本唯一，按版本追加 | 记录阶段、运行状态、动作和变更字段。审计仍走 T-26，运行角色只可读和追加阶段历史。 |
| `approvals` | 目标、版本、提交人和决定；负责人采纳带 `source_approval_id` | `operator_review` 与 `owner_adoption` 分开保存。`adopted_at` 在锁定的源审阅行上一次性写入，重复采纳回滚。 |
| `execution_authorizations` | 服务商、模型、媒体、操作、尺寸、质量、范围、调用/图片上限、已用量、有效期和撤回状态 | 仅 active owner 可批准。Worker 派发前持锁复核，`used_calls` 和 `used_images` 原子占用。 |

发布时显式执行迁移，Web 和独立 Worker 校验已应用版本。旧的运行、等待和保存失败记录在升级时解除旧租约。可确认异步的运行或等待任务归入等待，其余归入待核对并保留上游编号和用量。历史 `project_id` 需要按[迁移顺序](#migrations)另行绑定到正式项目。

### T-22 服务商版本和任务恢复

`0016_provider_versions.sql` 新建 `provider_config_versions`，按店铺、服务商和递增版本唯一。保存服务器配置、凭据配置状态和生效时间。配置中只有密钥引用。运行角色仅可读和追加，迁移后重跑 `deploy/grants.sql`。部署首次使用自动登记，变更启用时通过服务商事务锁串行分配版本，同一事务追加 `provider_config_activated` 审计。事件对象 `provider_config` 关联版本行 UUID 和版本号。

`execution_authorizations` 与 `generation_jobs` 都用 `provider_version_id` 引用原配置。授权只允许在批准的版本下新建任务。任务请求保留原地址、协议、能力和具体选择。Worker 读取原版本并在消耗额度及写入派发窗口时核验原版和当前版条款。交接前条款失效会阻断并归还占用。已派发的原编号轮询和缓存落盘仍能执行。旧数据保留空引用，未派发的历史付费任务须重新核对授权，历史轮询要求当前地址与协议仍匹配，缓存保存不依赖配置。

### T-01 增量迁移与事务

`0013_project_workspace.sql` 原位扩展 0009 的表，保留 UUID、创建人、版本、成员、审批和任务关联。项目补齐同店负责人、类目、规格、阶段、更新时间和创建重试键。升级时按同店唯一负责人回填，旧项目保留原状态并追加一条 `imported`，旧归档缺时间时沿用创建时间。旧项目不会补造指派或交接。应用迁移后重新执行 `deploy/grants.sql`。

- 业务写入沿用 T-02 的 `account_instance` 行锁，与停用及转交串行。创建事务写项目、创建人成员、初始指派、阶段历史及审计，按店铺、创建人和 UUID 重试键唯一。移出成员时把该项目未决指派交回负责人。账号转交要求接收人对全部相关项目可见，负责人双人移交同步更新活跃项目负责人。
- `account_assignments.project_id` 用同店外键关联项目。新增指派或改动类型、项目、目标时，触发器要求 `kind=project_input` 的 `project_id` 非空且等于 `target_id`，唯一索引保证每个项目最多一条初始指派。T-25 后续写入真实工作项时，`target_id` 指具体对象，保留 `project_id` 和 `user_id`，处理完设置 `completed_at`。个人列表按项目聚合未决记录。T-29 通知另存接收人和对象，已读不改变待办。T-21 交接归档时关闭制作待办并保留独立对账。
- 0012 的 `kind` 是自由文本。升级保留所有旧指派的编号、用户、类型、目标和完成时间，`project_id` 留空。即使类型恰为 `project_input` 且目标与某个项目编号相同，也不推断关联、不计入项目聚合、不随项目取消关闭。未结记录仍阻止账号停用，可通过账号管理转交或更新完成时间，已结记录保留原归属。
- 取消和撤销未派发队列在一个事务内完成。上传意图、授权、审批和新任务入库前锁定并核验项目。Worker 在既有派发锁内，用写入 `handed_off_at` 的事务对项目取 `FOR SHARE` 锁，提交后即释放项目锁。取消先提交时拒绝派发并释放额度。交接给供应商的记录先提交时保留原调用、用量和响应恢复。

### T-06 商品资料与来源草稿

增量迁移 [0014_project_products.sql](../migrations/0014_project_products.sql) 只建新表和索引，保留旧项目、成员、版本、历史及待办，不推断商品编号。部署时先备份，迁移后重跑 [grants.sql](../deploy/grants.sql)。若需回退，停止写入并将迁移前数据库副本与相应版本的应用一同恢复。保留升级后副本供核对新增草稿。

| 表 | 约束与用途 |
|---|---|
| `project_skus` | 以同店外键关联项目，项目内编号去掉首尾空格后按小写唯一，停用仍占号。UUID 用于引用。运行角色只能更新编号、颜色、规格、供应商和启用标记。 |
| `parameter_drafts` | 每条候选保存项目、创建人、时间、字段、原文、规范值、单位、来源类别及文字引用。T-04 接入前 `asset_version_id` 只允许空，接入时改用同项目版本外键。 |
| `parameter_draft_skus` | 两组复合外键保证候选与适用 SKU 属于同一项目。按项目和 SKU 建反查索引，停用不移除关联。 |
| `product_write_receipts` | 以店铺、操作者、操作和 UUID 重试键唯一，保存含项目、目标、版本的请求摘要与操作结果。运行角色对回执、候选和适用范围仅可读和追加。 |

产品写入沿用项目事务和账号行锁。持锁后重新鉴权，核对项目版本、启用数量和引用，写入业务记录、项目新版本、阶段历史、T-26 审计及重试回执。客户端不传入启用数量或裁决结论。查询在同一只读快照中返回资料，T-10 可按草稿和 SKU 的 UUID 追溯来源。

<a id="chapter-11"></a>

## 11. 数据对象与一致性约束

| 对象组 | 核心对象 | 关键关联 |
|---|---|---|
| 身份 | Store、User、ProjectMember、Session、Invitation | 店铺角色、项目访问、可撤销会话 |
| 项目待办 | Project、SKU、WorkItem、Notification | 阶段、处理人、目标版本、已读状态 |
| 资料 | Asset、AssetVersion、AnnotationRevision、UploadSession | 来源、SKU、复用范围、内容摘要、access_class、storage_location、object_key |
| 补拍 | EvidenceChecklist、EvidenceItem、Submission、EvidenceSnapshot | 指派、检查、排除、进入事实的基线 |
| 事实 | FactEntry、FactRevision、SourceRef、FactConflict、CopyBlock、FactSnapshot | 值、来源、裁决、采用与确认文案 |
| 创意品牌 | BrandProfileVersion、ResearchEvidence、CreativePlan、CreativeSnapshot | 方向、样稿、输出清单、分镜 |
| 制作 | BatchPlan、BatchItem、GenerationJob、ArtifactVersion | 版本依赖、尝试、模型、工具、对象键 |
| 审批 | Approval、BudgetAuthorization | 负责人、目标版本与摘要、范围与次数/金额 |
| 审核修改 | ReviewBasisSnapshot、ReviewRecord、RevisionCycle、RevisionRound、RevisionExtension | 固定分母、目标版本、已用/授权轮次、追加审批及费用授权 |
| 交付 | DeliveryManifest、PackagingJob、DeliveryPackage、DeliveryHandover | 最终确认、真实对象、包摘要和交接 |
| 费用 | PriceVersion、ChargeRecord、Reservation、BillingEntry、Reconciliation | 发起人、授权、上游编号、费用状态 |
| 事件运维 | AuditEvent、JobEvent、SystemError、WorkerHeartbeat、DeletionRequest | request_id、对象、版本和诊断 |

所有业务对象按当前单店包含 store_id，按需包含 project_id。数据库时间存 UTC，界面时区可配置，默认店铺时区 Asia/Shanghai。

必须由数据库与服务端保证以下约束。

- 同店 SKU 编号在项目内唯一，至少一个启用 SKU。
- 用户停用、项目成员移除和会话撤销即时影响后续接口授权。
- 确认快照不可原地改，审批指向具体版本和服务端摘要。
- 批量计划启动、费用占用与任务建立具有事务边界，避免超额度和半启动。
- 同请求编号只建立一个逻辑操作，异参冲突明确返回。
- 同输出单元可有多个候选和尝试，当前选定版本明确，审核不能串版本。
- `RevisionCycle` 保存 included_rounds、authorized_rounds、used_rounds，初始值分别为 2、2、0。可用轮数等于 authorized_rounds 减 used_rounds。每轮按项目、周期和连续轮次号唯一，每份追加申请只可生效一次。
- 资产定位键由存储位置和对象键联合确定。跨存储位置复制数据须重新检查目标用途和权限。
- 同一上游对账记录去重，财务修正追加，未知金额可空而非强制零。
- 打包绑定冻结清单，正式文件摘要一致，下载记录和交接记录独立。

<a id="migrations"></a>

## 20.2 现有数据迁移顺序

1. 先盘点现有 `generation_jobs`、`generation_assets`、MinIO 对象和本机响应缓存。保留当前任务 ID、上游编号、原请求与错误信息。
2. 建立 migration_history，备份数据库与生成对象索引，在数据库副本执行迁移并验证现有任务查询和产物读取。
3. 新增 store/user/project/asset-version/approval 等业务表。现有 project_id 文本不能直接当成已授权业务项目，先加独立关联字段。
   T-03 迁移 `0009_permissions.sql` 建立 `projects`、`project_members`、`approvals`、`execution_authorizations`，并在 `generation_jobs` 增加 `project_id_uuid`、`authorization_id`、`requested_by`、`authorization_consumed`，在生成资产及写入意图中增加项目关联。历史文本任务保持兼容但不获得正式项目权限。
4. 原有独立工作台任务标为 `legacy_workbench`，来源与费用状态保留，未由负责人明确关联到真实项目的任务不进入正式素材包。
5. 逐项登记原资产版本、摘要、类型和可见范围，保留原审批事实。原桶的商品公开素材继续按原策略读取。发现历史内部原件时，先列出影响，在受控区复制并验证摘要、权限、预览与引用，再切换引用。旧公开副本单独列入负责人授权的处置清单，不能假定已收回外部下载。
6. 两笔已计费无成图任务保留待核对和供应商记录证据，不能迁移为成功或零费用。已有成功蓝杯/绿杯结果保留为测试产物。
7. 本机已缓存响应迁入服务器受控持久卷，验证缓存→下载→MinIO 保存恢复只使用原结果，不再提交供应商调用。
8. 新接口读取兼容老数据，逐步让新写入带完整业务关系。确认旧数据已正确分类后再收紧约束，旧 schema 不直接删除。

T-26 迁移 `0010_generation_event_attempts.sql` 在供应商尝试表增加同任务唯一的尝试号和提交窗口时间。既有尝试保留原值和空的新字段。历史内部事件保持原分区，后续事件由持久化的项目和同店发起人确定范围。

<a id="transactions"></a>

## 20.8 业务状态的提交与恢复

| 事务边界 | 同时提交的记录 | 失败或重启后 |
|---|---|---|
| 资料检查结束 | 验收版本、排除、EvidenceSnapshot、阶段事件与待办 | 写入冲突后重查清单，上传成功的原件可复用 |
| 业务确认 | 审批、当前快照、受影响对象、待办与审计 | 过期版本返回 409，页面显示当前差异 |
| 批次启动 | 生效计划、初始任务集、按尝试唯一的预算占用、操作事件 | 事务回滚时无半批任务，重试原启动命令只返回原批次 |
| 上游调用 | 先持久化提交意图与尝试号，事务外调用，响应持久化后再登记结果 | 已发送且无结果转待核对，有异步任务号则查原任务，有缓存则恢复保存 |
| 结果入库 | 校验文件后登记产物版本、任务状态、实际或待核对费用、审核待办 | 数据库写入失败时从缓存或已有对象恢复，使用相同产物编号 |
| 正式交付 | 确认清单、打包任务、可用包，最后单独登记运营交接 | 打包失败或断点下载都复用原清单。源版本失效时终止发布该包 |

费用占用在创建执行尝试时只做一次。Worker 提交前复查原占用与授权，不二次扣减。每次重试先判断是否会新增上游调用。确认未提交或确认未计费时释放相应费用占用。已发出的调用仍计入批准次数，恢复已有结果不再占用。结果未知时留待核对，禁止自动改成第二次付费调用。

T-03 在 Worker 领取任务后按同项目的授权原子占用一次调用及请求张数，再持派发锁复核持久化参数和参考图归属。确认在进入供应商适配器前拦截提交时，事务同时扣回原授权的 used_calls 和 used_images、清除任务的 authorization_consumed 并将任务置为 failed。保留已有派发编号和拒绝审计供核对。进程中断或已进入适配器的尝试保留占用，供 T-27 使用提交证据和费用记录对账。

T-26 在计数变化的同一事务追加 `quota_consumed` 或 `quota_released`，沿用任务创建请求号，类型化对象为 `budget_authorization`，`usage.image_count` 为占用或归还的张数，每条代表一次调用。授权批准、额度变化和供应商实收分别追踪。T-27 可按原请求号关联任务、授权和回执，再登记真实分录与未知金额。

新提交先保存唯一的派发尝试。Worker 持租约围栏和授权锁通过复核后，用独立事务提交派发窗口时间及 `submitted` 事件，随后调用适配器。崩溃或超时可能只有派发窗口证据。回执事件与尝试回执同事务，原轮询目标和响应缓存仍可独立恢复。同一尝试的重复回执只记录一次。

迁移 `0011_pre_provider_denials.sql` 允许 Worker 在派发围栏下保存确认的调用前拒绝码及原额度预留。其后的事务同时归还额度、将任务置为失败并追加原请求号下的事件。该事务回滚时，后续 Worker 取得过期任务的围栏后重试结算。同一任务只成功归还一次，后续恢复沿用原授权及张数。已进入派发窗口或没有可靠拒绝证据的历史尝试继续沿原结果或待核对路径处理。

迁移 `0012_denial_retry_schedule.sql` 保存拒绝结算的下次重试时间。每轮领取最多处理四条到期的拒绝重试，每条使用独立事务并保持派发围栏。遇到结算写入错误时回滚该任务的额度、状态和事件，30 秒后可重试。受影响任务的原拒绝和占用保留，其他到期拒绝和正常队列继续处理。受控服务日志记录任务编号、原请求编号和 SQLSTATE。

新上传的项目参考图按存储位置、项目 UUID 和内容摘要去重。历史资产保留原 ID。项目编辑要求参考图记录的项目 UUID 与任务一致，包括私有桶中历史上未关联项目的记录。
