# Windows 本机联调夹具

`local_services.py` 为一个子命令启动 PostgreSQL，按需启动 S3Proxy 的文件系统后端。两项服务只监听 `127.0.0.1`，每次运行分配临时端口、生成测试口令并创建新目录。子命令及其子进程共用本次数据。退出时停止服务并清理目录。不同工作树可各自启动。

## 准备二进制

以下 Windows x64 版本已在本机验证。下载到用户临时目录，按发布方 SHA-256 核验后再运行或解压。PowerShell 可用 `Get-FileHash -Algorithm SHA256 -LiteralPath $archive`。保留 PostgreSQL 的 `bin`、`lib` 和 `share` 目录结构。项目 Python 3.12 环境沿用根目录的 `requirements.txt`。

| 组件 | 分发文件与 SHA-256 |
| --- | --- |
| PostgreSQL 17.12 | [EDB ZIP](https://get.enterprisedb.com/postgresql/postgresql-17.12-4-windows-x64-binaries.zip) · [发布摘要](https://get.enterprisedb.com/postgresql/postgresql-17.12-4-windows-x64-binaries.zip.sha256) · `a8cc32b7b87f849fe02f53a07a08f5f3fea1941bd607d347f1454e0502806a08` |
| S3Proxy 4.3.0 | [Maven Central JAR](https://repo.maven.apache.org/maven2/org/gaul/s3proxy/4.3.0/s3proxy-4.3.0-jar-with-dependencies.jar) · [发布摘要](https://repo.maven.apache.org/maven2/org/gaul/s3proxy/4.3.0/s3proxy-4.3.0-jar-with-dependencies.jar.sha256) · `52128f9ed4c60b957d3fa2a7da31723862442987b578e7518db456c027e59a16` |
| Amazon Corretto 21.0.13.1.2 | [Corretto ZIP](https://corretto.aws/downloads/resources/21.0.13.1.2/amazon-corretto-21.0.13.1.2-windows-x64-jdk.zip) · `e91d8d38fe7af1e13ddde5c65d6c0cdd62d68fe091e9003464f5b45c422fb683` |

## 重跑冒烟测试

从仓库根目录运行。示例使用本次联调另存的二进制目录，可改为当前机器上的解压路径。

```powershell
$tools = Join-Path $env:TEMP 'jd-visual-qa-ctx_65b63f0cc024'
$py = (Resolve-Path '.venv/Scripts/python.exe').Path
$pg = Join-Path $tools 'pgsql/bin'
$java = Join-Path $tools 'jdk21.0.13_1/bin/java.exe'
$jar = Join-Path $tools 's3proxy-4.3.0-jar-with-dependencies.jar'
$fixture = 'scripts/testing/local_services.py'
$smoke = 'scripts/testing/smoke_local_services.py'

& $py -X utf8 -B $fixture --pg-bin $pg -- $py -X utf8 -B $smoke
& $py -X utf8 -B $fixture --pg-bin $pg --java $java --s3-jar $jar -- $py -X utf8 -B $smoke
& $py -X utf8 -B $fixture --pg-bin $pg --java $java --s3-jar $jar --legacy -- $py -X utf8 -B $smoke --legacy
```

`--legacy` 在同一个库中两次执行从 `bc644f7` 冻结的 schema 和种子数据，含一条成功记录、一条待核对记录和旧产物引用。启用 S3 时也上传对应的合成对象。冒烟命令使用两个独立的客户端进程，先读写临时数据，再核对持久化记录、原任务及上游编号、产物字节和匿名读取状态。

## 接入运行与审计测试

将 `--` 后的命令替换为联调测试入口。用一个前台测试驱动启动、重启和关闭 Web 与 Worker，确保子进程都继承该次运行的环境，并在驱动退出前回收它们。夹具保留子命令的退出码。省略 `--s3-jar` 可执行仅用数据库的审计或迁移测试。

- 子进程使用 `PGHOST`、`PGPORT`、`PGDATABASE`、`PGUSER`、`PGPASSWORD` 连接临时数据库。初始 schema 由待验证的迁移入口创建，旧版场景由 `--legacy` 装载。
- 对象存储使用现有 `MINIO_*` 连接配置。`MINIO_BUCKET` 指向 `qa-public`，`JD_QA_PRIVATE_BUCKET` 提供第二个测试桶名，可由测试驱动按应用的既有配置映射。两个桶均使用签名访问。
- 配置与数据落在 `JD_QA_ROOT` 指定的临时目录。供应商配置指向不可用的回环端点，应用联调使用自身的模拟供应商入口。夹具丢弃外层的数据库、对象存储、代理与供应商环境变量。

上面的冒烟测试覆盖 S3 签名读写、跨客户端数据保持和匿名拒绝。应用的私有存储路由、迁移、健康诊断及 Web/Worker 恢复使用下面的进程联调验证。

## T-31 进程联调

使用上节的 `$py`、`$pg`、`$java`、`$jar` 和 `$fixture`。每条命令创建一个独立的数据库和对象存储。Web 场景需要 PATH 中的 OpenSSL，驱动在回环地址启动 HTTPS，使用账号初始化和登录 API 获取会话 Cookie 与 CSRF 凭证。Web 和 Worker 都使用实际应用入口并注册合成供应商。供应商写出带进程 PID 的提交与轮询记录，驱动核对这些记录、任务状态、用量与对象摘要。

```powershell
$services = @('--pg-bin', $pg, '--java', $java, '--s3-jar', $jar)
$driver = @($py, '-X', 'utf8', '-B', '-m', 'scripts.testing.t31_runtime_acceptance')
& $py -X utf8 -B $fixture @services -- @driver migrate
& $py -X utf8 -B $fixture @services --legacy -- @driver migrate --legacy
& $py -X utf8 -B $fixture @services -- @driver sync
& $py -X utf8 -B $fixture @services -- @driver lost-cache
& $py -X utf8 -B $fixture @services -- @driver cache-write
& $py -X utf8 -B $fixture @services -- @driver async
& $py -X utf8 -B $fixture @services -- @driver timeout
& $py -X utf8 -B $fixture @services -- @driver health
```

| 场景 | 检查结果 |
| --- | --- |
| `migrate`、`migrate --legacy` | 迁移命令首次应用，再跑返回已就绪。旧库保留任务、上游编号、用量、资产与对象字节。 |
| `sync` | 模拟请求进行中重启 Web。私有桶不可用造成保存失败后，重启 Worker 恢复原任务，提交一次、产物一个。同一请求重复投递仍返回原任务。检查私有对象签名访问、匿名拒绝以及读写均无公开桶回退。 |
| `lost-cache` | 恢复入队后删除响应缓存，再启动 Worker。任务进入待核对，提交次数保持一次，两个桶都无新对象。 |
| `cache-write` | 在供应商返回前把缓存目录替换为文件，验证真实缓存写入失败。保留上游编号与用量，无缓存时恢复请求返回 409，提交次数保持一次。 |
| `async` | 取得远程编号后重启 Worker。新 Worker 沿原编号轮询一次，提交总数保持一次。 |
| `timeout` | 模拟超时进入待核对。Worker 重启后仍保留原任务，提交总数保持一次，用量字段为空。 |
| `health` | 停止 Worker 后把测试心跳推进至过期，再重启 Worker 验证就绪恢复。分别停止 S3Proxy 和 PostgreSQL，存活持续返回 200，就绪返回带诊断编号的 503，服务日志含同一个编号。 |

进程重启采用 Windows 强制退出。心跳过期以临时数据库中的时间戳推进验证。此套件覆盖 S3 兼容接口和合成供应商，正式环境的 MinIO 策略、TLS、团队账号和费用对账另行验收。

<a id="t31-backup-restore"></a>

### T-31 协调备份恢复

沿用上文的工具路径。PostgreSQL 的 `bin` 目录还需包含同版本的 `pg_dump.exe` 和 `pg_restore.exe`。

```powershell
& $py -X utf8 -B -m scripts.testing.t31_backup_acceptance @services
```

驱动在源夹具停止 Web 和 Worker 后备份数据库、分桶对象、合成供应商配置和响应缓存，再启动全新的 PostgreSQL 与 S3Proxy 还原。它校验迁移历史、旧任务及对象、私有文件摘要与匿名访问拒绝，通过回环 HTTPS 登录恢复保存失败的原任务，并核对原上游编号、用量、幂等结果和零次新增供应商调用。备份与数据均为临时合成样本。目标主机的备份权限、实际 MinIO 策略、正式素材包和费用账本还需对应环境与业务验收。

<a id="deployment-roles"></a>

## 部署权限与入口验证

`--deployment-roles` 创建独立的迁移、运行与恢复登录，子命令默认使用受限的运行登录。临时数据库的初始管理登录用于夹具建库、创建角色和配置 schema。验证使用部署授权 SQL，检查建店、邀请、成员列表、审计、负责人密码恢复、心跳，以及运行和恢复角色的拒绝场景。带 `--legacy` 的演练在受限迁移角色下从旧表升级。 [部署说明](../../deploy/README.md)

使用上节的 `$services` 启动 PostgreSQL 和 S3Proxy。夹具通过 Store 写入模拟提交与轮询的回执，核对远程任务号及审计阶段。对资产写入中断，夹具检查待对账意图的重新调度，再写入合成对象并核对索引、对象内容和意图清理。

```powershell
& $py -X utf8 -B $fixture @services --deployment-roles -- $py -X utf8 -B -m scripts.testing.deployment_roles
& $py -X utf8 -B $fixture @services --deployment-roles --legacy -- $py -X utf8 -B -m scripts.testing.deployment_roles
```

集成提交 `813a50e` 在 PostgreSQL 17.12 和 S3Proxy 4.3.0 的隔离夹具中通过空库初始化和旧表升级。迁移历史覆盖 0001 至 0010。非超级用户运行角色可记录派发和回执、对账并清理资产意图。恢复角色通过独立的账号恢复与审计检查。

使用 Windows 版 Nginx 和 OpenSSL 检查发布入口。将 `$nginx` 和 `$openssl` 指向可执行文件。夹具复用 Web 单元中的启动命令和 Nginx 配置模板，替换为回环端口和临时证书，验证 HTTP 重定向、HTTPS 代理、模型路由和前端资源。

```powershell
npm.cmd --prefix frontend ci --include=dev --no-audit --no-fund
npm.cmd --prefix frontend run build
& $py -X utf8 -B $fixture --pg-bin $pg --deployment-roles -- $py -X utf8 -B -m scripts.testing.deployment_proxy --nginx $nginx --openssl $openssl
```

## T-02 账号浏览器联调

先在仓库根目录构建前端。使用上节的 `$py`、`$pg` 和 `$fixture`，将 `$browser` 指向已安装的 Chrome 或 Edge。运行需要 PATH 中的 Node.js 和 OpenSSL。

```powershell
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build
$browser = 'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe'
& $py -X utf8 -B $fixture --pg-bin $pg -- $py -X utf8 -B -m scripts.testing.account_browser_acceptance --browser $browser
```

脚本在临时数据库应用迁移，由 TestClient 检查站点入口和静态资源，再启动只监听回环地址的 HTTPS 应用。浏览器通过构建后的页面执行账号操作并核对实际 HTTP 状态、写入正文、Cookie、待办归属及会话撤销后的页面跳转。同一浏览器中的两个访客标签页分别登录，登录后从站点根入口进入生图工作台。夹具移动一条隔离会话的活动时间，核对定时身份查询在 12 小时边界前返回 200、越过边界返回 401 并显示登录页。

<a id="t01-projects"></a>

## T-01 项目与任务列表

使用上文的隔离 PostgreSQL、S3Proxy、Node、OpenSSL、Edge 和 Python 环境。以下命令分别运行生产构建、应用与启动器回归、受限角色迁移、账号及项目与工作台浏览器验收。截图只含合成数据，保存在仓库外。

```powershell
npm.cmd --prefix frontend ci --no-audit --no-fund
npm.cmd --prefix frontend run build
node --check frontend/generation.js
& $py -X utf8 -B -m unittest discover -s ops -p 'test_*.py' -v
& $py -X utf8 -B $fixture @services -- $py -X utf8 -B -m unittest discover -s tests -v
& $py -X utf8 -B $fixture @services -- $py -X utf8 -B -m unittest discover -s tests -k dispatch -k handoff -k cancel -k reservation -k recovered -v
& $py -X utf8 -B $fixture @services --deployment-roles -- $py -X utf8 -B -m scripts.testing.deployment_roles
& $py -X utf8 -B $fixture @services --deployment-roles --legacy -- $py -X utf8 -B -m scripts.testing.deployment_roles
& $py -X utf8 -B $fixture @services -- $py -X utf8 -B -m scripts.testing.account_browser_acceptance --browser $browser
$evidence = Join-Path $env:TEMP 'jd-t01-ctx_e2961c4dc481'
& $py -X utf8 -B $fixture @services -- $py -X utf8 -B -m scripts.testing.account_browser_acceptance --browser $browser --projects --evidence $evidence
& $py -X utf8 -B $fixture @services -- $py -X utf8 -B -m scripts.testing.workbench_browser_acceptance --browser $browser --history --evidence $evidence
& $py -X utf8 -B $fixture @services -- $py -X utf8 -B -m scripts.testing.workbench_browser_acceptance --browser $browser
```

项目场景从站点根入口建店、邀请和登录，使用负责人、同一运营的两个隔离上下文和无关运营。创建提交后丢弃响应，改动再还原输入并调整首尾空格，核对重试键、项目和初始待办，另开表单可新建同名项目。还验证全店范围、搜索、成员撤销、断网编辑、409 差异及人工合并、刷新、只读历史和阶段拦截。桌面与 375 像素视口截图用于检查布局。原工作台无参数选择器只返回可见未归档项目。

`--history` 在隔离 S3Proxy 暂停私有桶，让合成任务进入保存失败后取消项目。恢复桶并用新会话从“我的任务 → 历史”找回原任务，验证恢复保存、下载内容、任务事件、选择器排除归档及移出成员后的访问拒绝。核对供应商只提交一次、原授权用量和私有产物。

<a id="t06-products"></a>

## T-06 商品与手工参数草稿

沿用上文的 `$py`、`$fixture`、`$services`、`$browser`。在 T-01 的项目浏览器流程中调用 [商品验收](products_browser_acceptance.cjs)，从根入口创建真实工作区项目。截图保存在仓库外。

```powershell
$evidence = Join-Path $env:TEMP 'jd-t06-products'
& $py -X utf8 -B -m pip check
npm.cmd --prefix frontend ci --no-audit --no-fund
npm.cmd --prefix frontend run build
node --check frontend/generation.js
node --check scripts/testing/projects_browser_acceptance.cjs
node --check scripts/testing/products_browser_acceptance.cjs
& $py -X utf8 -B -m unittest discover -s ops -p 'test_*.py' -v
& $py -X utf8 -B $fixture @services -- $py -X utf8 -B -m unittest discover -s tests -p test_products.py -v
& $py -X utf8 -B $fixture @services -- $py -X utf8 -B -m unittest discover -s tests -v
& $py -X utf8 -B $fixture @services -- $py -X utf8 -B -m unittest discover -s tests -k dispatch -k handoff -k cancel -k reservation -k recovered -v
& $py -X utf8 -B $fixture @services --deployment-roles -- $py -X utf8 -B -m scripts.testing.deployment_roles
& $py -X utf8 -B $fixture @services --deployment-roles --legacy -- $py -X utf8 -B -m scripts.testing.deployment_roles
& $py -X utf8 -B $fixture @services -- $py -X utf8 -B -m scripts.testing.account_browser_acceptance --browser $browser
& $py -X utf8 -B $fixture @services -- $py -X utf8 -B -m scripts.testing.account_browser_acceptance --browser $browser --projects --evidence $evidence
& $py -X utf8 -B $fixture @services -- $py -X utf8 -B -m scripts.testing.workbench_browser_acceptance --browser $browser
& $py -X utf8 -B scripts/docs/publish_reader.py
& $py -X utf8 -B scripts/docs/build_mindmap.py
& $py -X utf8 -B scripts/docs/check_docs.py
git diff --check
```

2026-12-24 在 Windows、Python 3.12、PostgreSQL 17.12、S3Proxy 4.3.0 和 Edge 159.0.4402.72 上验证。以上命令最终退出码均为 0。未连接正式数据库、存储或付费供应商。测试由本工作树实施者执行。

- 应用 129 项通过，商品子集 7 项，派发与恢复子集 13 项，另有启动器 9 项。迁移 0014 重跑无新增。0013 旧项目的编号、版本 7、规格和原待办保留，未生成虚构 SKU。受限角色可写入并查询影响，无删除 SKU、改写草稿或回执的权限。
- 项目页初测暴露缺少入口、未保存跳转提示和来源选择定位问题。修复后，375 像素运营页面和桌面负责人页面验证三色增改、同号拒绝、离开提示、断网保留、双端 409 和人工合并。丢弃已提交的第一条参数响应后，同键重试只保留一条。两来源异值刷新后仍可见，停用前显示两条引用，停用后启用数由 3 变 2，重新启用回到 3。截图为 `sku-mobile.png`、`sku-desktop.png` 和 `sku-conflict.png`。
- 空白及非法输入、跨项目拒绝、撤权后重放、并发停用、只读历史和版本冲突见 [API 用例](../../tests/test_products.py)。归档后影响查询也返回不可停用。账号、待办和旧工作台独立回归通过。[AC 边界与下游联调](../../docs/PROGRESS.md)及[迁移恢复办法](../../docs/DATABASE.md)另列。

<a id="t03-workbench-acceptance"></a>

## T-03 工作台浏览器联调

在包含项目成员授权读取、项目任务重放和运营任务详情读取的集成版本上运行。沿用上节的前端构建和 `$browser`，并启动 PostgreSQL 与 S3Proxy。可用 `--evidence` 指定仓库外的截图目录。

```powershell
$evidence = Join-Path $env:TEMP 'jd-t03-workbench-evidence'
& $py -X utf8 -B $fixture --pg-bin $pg --java $java --s3-jar $jar -- $py -X utf8 -B -m scripts.testing.workbench_browser_acceptance --browser $browser --evidence $evidence
```

- Edge 使用独立会话完成建店、邀请、激活和登录。运营只能看到已加入的项目和其中的授权。脚本核对读取未加入项目的授权列表、在当前项目使用其他项目的授权均返回 403，并检查切换项目清除参考图和授权选择。
- 负责人在工作台创建授权，通过撤回接口撤回授权。脚本核对运营的允许操作和负责人专属操作提示，并验证运营直接调用创建和撤回接口均返回 403。
- 新请求缺少授权、参数超出批准范围、授权撤回或到期时，工作台显示拦截原因、禁用提交且不发送任务请求。直接调用任务接口返回 403。夹具在临时数据库推进授权到期时间。
- 负责人退出并确认会话失效后，运营通过工作台提交正式合成任务。夹具丢弃已接受的最后一次额度请求的响应。另一任务在服务端接受后收到合成 503，随后负责人重新登录撤回该授权。工作台在两种情况下均用原编号和相同请求取回原任务，参数变更及新建任务仍受当前授权限制。初次提交明确拒绝后再次提交使用新编号，重放被拒绝时保留原编号。
- 运营从受保护的入口下载正式任务产物，并提交一次免授权的合成参考图编辑。脚本检查编辑任务的项目编号和断线后重放。数据库与供应商日志核对三个任务均由运营提交且各派发一次，两份正式授权各占用一次调用和两张图片额度，产物保存在私有桶。
- 运营从当前项目和正式任务的工作台链接打开项目时间线与任务事件，核对 T-26 返回的对象编号以及项目更新、任务创建、提交、响应和产物保存记录。夹具验证主动下载会续期，定时任务与授权轮询及自动加载的新产物预览保留原空闲截止时间。达到 12 小时后显示登录页。

以上场景在 Edge 159.0.4402.72、PostgreSQL 17.12 和 S3Proxy 4.3.0 的隔离环境通过，运营视口宽 375 像素。此前本机模式也通过了任务列表、参考图上传、编辑和下载的 Edge 冒烟检查。

<a id="t25-approvals"></a>

## T-25 审批、转交与换版

沿用 T-01 的 `$py`、`$fixture`、`@services` 和 `$browser`。运行上面的生产构建、全量应用、启动器、空库及旧库受限角色与工作台验收。另可单独运行以下两项。

```powershell
& $py -X utf8 -B $fixture @services -- $py -X utf8 -B -m unittest discover -s tests -p test_work_items.py -v
$evidence = Join-Path $env:TEMP 'jd-t25-approvals'
& $py -X utf8 -B $fixture @services -- $py -X utf8 -B -m scripts.testing.account_browser_acceptance --browser $browser --projects --evidence $evidence
```

项目脚本验证 375 像素运营页面、负责人待办链接、旧页 409 差异、新会话取回、拒绝意见、批准后授权列表为空和跨项目 403。截图仅保存在仓库外。验收结果与下游边界见[进度](../../docs/PROGRESS.md)。

迁移前备份数据库和对应版本。集成分支按文件名顺序应用迁移后重跑授权脚本。本工作树独立验证 0013 至 0015，0014 属于并行的 T-06。合并后从共同基线重新建隔离库，避免在已记录 0015 的库中插入更早的历史。异常时停写并恢复匹配的备份与应用版本。写入结果不明时先查看原待办历史，再以同账号、同参数、同幂等键重试。
