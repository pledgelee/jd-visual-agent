# T-31 服务部署与恢复

## 部署到隔离环境

1. 在既有 PostgreSQL 和 MinIO 同机的测试环境，以专用系统用户 `jd-visual` 运行应用。代码和虚拟环境放在 `/srv/jd-visual/current`。从环境模板准备 `/etc/jd-visual/runtime.env`，由 root 保管，权限设为 0600。供应商配置只引用服务端变量。隔离演练使用模拟供应商、独立数据库与桶。 [.env.example](.env.example)
2. 由运维先配置专用数据库和三种登录角色，使用迁移角色应用 schema 并授予业务对象权限。升级前停止旧进程并留存备份。 [数据库角色与迁移](#database-roles)
3. 把 `MINIO_BUCKET` 指向原桶并授予读取权限。把 `MINIO_PRIVATE_BUCKET` 指向独立且禁止匿名读取的桶。应用账号需要两个桶的探测权限，以及私有桶内对象的读写权限。新工作台参考图与生成文件保存到私有桶。旧文件按数据库中的位置读取。保持独立桶账号和策略由运维管理。
4. 在待发布版本根目录安装锁定的前端依赖并构建，提供给服务用户读取。如果使用打包发布，在构建环境执行同样的命令并随该版本携带完整的 `frontend/dist`。发布物准备完成后再启动 Web 与 Worker。

   ```sh
   npm --prefix frontend ci --include=dev --no-audit --no-fund
   npm --prefix frontend run build
   test -s frontend/dist/index.html
   ```

   Node.js 版本须符合锁文件中的 Vite 要求，即 20.19+ 的 20.x 或 22.12 及以上。保留生成的 `index.html` 和它引用的带哈希资源。

5. 安装两个 systemd 单元，执行 `systemctl daemon-reload` 后分别启动。Web 单元在启动前检查 `frontend/dist/index.html`，并监听 `127.0.0.1:8765`。日志进入 journald，由主机配置保留上限与轮转，访问权限随运维权限管理。 [Web](jd-visual-web.service) · [Worker](jd-visual-worker.service)

   确认两个进程共享 `JD_GENERATION_DATA`，该目录位于静态根目录之外。systemd 示例为目录和新文件设置仅服务用户可访问的权限。响应缓存依赖本地持久文件系统的原子硬链接，容器或共享卷上线前应在实际卷上验证。应用按路由提供指定的前端文件。

6. 在团队流量放行前配置 Nginx 暂存入口，将实际 HTTPS 域名填入 `JD_PUBLIC_ORIGIN` 和两个 `server_name`，安装证书并执行 `nginx -t`。代理将 HTTP 请求以 308 重定向至 HTTPS。`/api/models` 同步刷新模型目录，示例的 330 秒读取超时覆盖单供应商的默认 300 秒等待和连接余量。若启用多个发现目录的供应商，按实际串行等待上限调整。 [Nginx 示例](nginx.conf.example)

   从可访问暂存站点的运维终端，在发布目录执行以下命令，替换为实际域名。脚本检查 HTTPS、`/app`、`/app/` 和全部构建资源的响应内容，核对 JavaScript 与 CSS 类型。检查通过且系统就绪后，启用两个单元开机启动并放行团队流量。 [发布前端验证脚本](verify_frontend.py)

   ```sh
   .venv/bin/python deploy/verify_frontend.py https://visual.example.invalid
   ```

7. 分别重启 Web 与 Worker，记录运行时段、重启次数和故障原因。交叉检查原任务 ID、供应商模拟提交次数、上游任务号、产物摘要与费用记录。正常退出时 Worker 停止领取并等在途调用结束。进程被强制终止后，下一 Worker 按租约恢复。

`GET /api/health` 只返回活跃状态和服务身份，可用于探活。`GET /api/system/health` 就绪返回 200，降级返回 503。运维使用 `Authorization: Bearer <JD_HEALTH_TOKEN>` 查看 PostgreSQL、迁移状态、MinIO、心跳、队列和最近任务错误。负责人使用有效会话读取依赖状态，并在数据库可用时按 `X-Request-ID` 查询同店故障码。运维探针和未绑定会话的维护诊断保留在内部，数据库故障时通过服务日志关联请求号。MinIO 探测为受限账号执行的 HeadBucket。Worker 心跳超过 90 秒即失效，忙碌期间随任务续租刷新。

团队通过 HTTPS 登录。运维用密码管理器生成 32 字节随机初始化码，通过受控配置注入 `JD_SETUP_CODE`，单独交给负责人。未配置或初始化完成后无法建店。初始化成功后可移除该配置。浏览器写请求使用与 HttpOnly Cookie 绑定的 `X-JD-Session`。负责人和运营登录后可从账号页进入生图工作台。负责人可管理店铺项目和调用授权，运营仅能在有效成员关系所覆盖的项目中操作。正式非模拟调用须绑定项目及负责人批准的有效授权，费用账本仍待 T-27 接入。历史已提交任务沿原上游编号查询或从原响应恢复保存。

负责人遗忘密码时，授权运维在受控主机终端载入 `jd_visual_recovery` 的连接配置，执行 `.venv/bin/python -m ops.recover_owner --operator 运维标识 --reason forgotten_password`，按提示输入两次新密码。安全事件可选 `security_incident`。恢复操作记录数据库角色、运维标识、原因和请求编号，同时撤销会话及未完成的移交。

本机可继续从 [Windows 启动器](../ops/start_generation.py) 使用受限隧道。它先执行同一迁移程序，再以本地工作台模式启动 Web 和同进程 Worker。本机历史单桶模式只适合可公开的开发素材。配置独立私有桶后，写入失败会返回可重试的错误。正式环境的写请求和新任务始终使用私有桶。

<a id="database-roles"></a>

## 数据库角色与迁移

由 DBA 在应用专用数据库 `jd_visual` 配置下列角色。三种角色均使用独立认证，无超级用户、建库、建角色、复制、绕过行级安全权限或额外角色成员资格。凭据保留在各自受控配置中，服务单元只接收 `jd_visual_runtime`。

| 角色 | 权限范围 |
|---|---|
| `jd_visual_migration` | 连接专用数据库，在 `public` 中创建迁移对象，拥有并维护应用表、事件分区、序列与函数。 |
| `jd_visual_runtime` | 读取迁移历史，按表读写任务、供应商回执、资产写入意图、素材、心跳和账号，读取和追加事件。 |
| `jd_visual_recovery` | 锁定店铺账号入口，读取负责人记录，更新密码和版本，撤销凭据和移交，清理登录限制并追加恢复记录与审计。 |

新环境由 DBA 创建数据库，在该数据库内执行以下配置。已有数据库仅在确认专用于本应用后调整 `PUBLIC` 权限。已有应用对象需在备份及隔离演练后由 DBA 定向转交给迁移角色，保留原 schema、任务 ID 和产物引用。迁移首版之前已有的表包括 `generation_jobs` 和 `generation_assets`。复用已迁移数据库时，核对现有应用表、分区、序列和触发器函数的所有者，以及旧角色、默认权限或旧 ACL 中可能额外授予的权限。

```sql
CREATE ROLE jd_visual_migration LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE ROLE jd_visual_runtime   LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
CREATE ROLE jd_visual_recovery  LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;

REVOKE ALL ON DATABASE jd_visual FROM PUBLIC;
GRANT CONNECT ON DATABASE jd_visual TO jd_visual_migration, jd_visual_runtime, jd_visual_recovery;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
GRANT USAGE, CREATE ON SCHEMA public TO jd_visual_migration;
GRANT USAGE ON SCHEMA public TO jd_visual_runtime, jd_visual_recovery;

ALTER ROLE jd_visual_migration IN DATABASE jd_visual SET search_path TO public, pg_temp;
ALTER ROLE jd_visual_runtime   IN DATABASE jd_visual SET search_path TO public, pg_temp;
ALTER ROLE jd_visual_recovery  IN DATABASE jd_visual SET search_path TO public, pg_temp;
```

在应用根目录通过受控运维配置连接到同一数据库，确认 `PGUSER=jd_visual_migration` 后依次运行。迁移在一个事务中按文件名应用 SQL，并校验已应用记录的校验和。恢复数据库后可重跑这两步。 [显式表与序列权限](grants.sql)

```sh
.venv/bin/python -m ops.migrate_generation
psql -X -v ON_ERROR_STOP=1 -f deploy/grants.sql
```

Web、Worker 和恢复命令通过父表 `events` 写事件。`migrations/0003_events.sql` 中的 `DEFAULT nextval('event_ids')` 需要序列 `USAGE`。两种非迁移角色都需锁定 `account_instance` 的店铺行，脚本提供 `SELECT (store_id)` 和 PostgreSQL 行锁所需的 `UPDATE (singleton)`。恢复角色可插入专用恢复记录和事件，并从 `RETURNING` 读取事件编号。

应用 `0010_generation_event_attempts.sql` 后重跑授权脚本，供运行角色写入尝试号和提交窗口时间。恢复角色继续使用原事件写入权限。

应用 `0011_pre_provider_denials.sql` 后重跑同一授权脚本，供运行角色保存确认的调用前拒绝和原额度证据，并在领取过期任务时完成结算。

应用 `0012_denial_retry_schedule.sql` 后重跑授权脚本，供运行角色读写失败拒绝结算的重试时间。

迁移 0007 和 0008 分别添加供应商尝试表和资产写入意图表。重新执行授权脚本后，Web 和 Worker 使用运行角色记录提交与轮询回执。资产对账可读取并锁定意图、更新下次检查时间，在索引落库后清理已完成的意图。账号恢复角色的权限保留在账号与审计范围。 [受限角色演练](../scripts/testing/README.md#deployment-roles)

## 备份与恢复演练

- 先阻止新工作台写请求，按正常停机流程排空在途请求，再备份同一时间点的 PostgreSQL（含迁移历史）、原桶与私有桶对象、应用选择的配置版本、密钥引用、任务响应缓存。数据库可用受限备份账号和 `pg_dump --format=custom` 写到受控备份目录。对象备份先保留原桶与私有桶的标识和对象键，私有副本与缓存保持同等访问限制。
- 在隔离副本还原数据库、对象和缓存，先核对任务、素材 ID、对象个数与摘要，再验证历史包下载、私有对象匿名拒绝、未结任务及用量、模拟恢复次数。使用实际部署的 TLS 和账号权限验证探测与工作台登录。
- 恢复出现故障时保留新旧数据和迁移记录并确认当前版本。返回旧版前须在隔离副本核对其可读 schema。数据库或缓存缺失时，保留原请求编号并核查供应商记录。对已知异步任务号沿原编号查询，已有可靠缓存时只恢复保存。收费结果未确认时保持待核对。
