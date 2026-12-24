# 京东新品视觉智能体｜V1 中间件访问与运维

**开发环境和现有服务**　PostgreSQL 和 MinIO 已独立部署。本机生图服务已使用任务与素材表。本文介绍开发访问和维护，正式应用的部署及隔离要求见 [ADR-0005](../adr/0005-public-private-storage.md) 和 [ADR-0006](../adr/0006-deployment.md)。技术架构见[开发规范第 20.1 节](../ARCHITECTURE.md#architecture)。

## 接手智能体先看这里

在已配置项目凭据的 Windows 账号下执行。在项目根目录打开 PowerShell，优先执行只读检查。切换 Codex、Claude Code、OpenCode 不需要重新安装远端服务。

```powershell
python -B .\ops\jd_visual_access.py check
```

预期看到 `jd_visual <数据库用户> 17.12`、`jd-visual-v1 list OK`、`MinIO Console: 200`。检查会自动建立临时 SSH 隧道，命令结束即释放。使用项目虚拟环境时将 python 替换为 `.venv\Scripts\python.exe`。

**连接本项目时不用 root。** 该主机还有其他项目，默认端口上的同名服务属于其他部署。只操作下面列出的项目库、桶、目录和端口。不要从服务器其他项目、旧聊天或日志寻找密码。

### 让本地程序自动连接

用 [访问助手](../../ops/jd_visual_access.py) 的 `run` 子命令启动受信任的本地程序。它在该程序运行期间维持隧道，并把连接参数注入子进程。端口动态分配，应用要读取环境变量。下面的示例需要本机另有 PostgreSQL 客户端 `psql`，日常检查直接用 `check` 即可。

```powershell
python -B .\ops\jd_visual_access.py run psql -X -c "SELECT current_database(), current_user"
```

| 用途 | 子进程环境变量 |
|---|---|
| PostgreSQL | `PGHOST`、`PGPORT`、`PGDATABASE`、`PGUSER`、`PGPASSWORD` |
| MinIO | `MINIO_ENDPOINT`（主机和端口）、`MINIO_SECURE=false`、`MINIO_REGION`、`MINIO_BUCKET`、`MINIO_ACCESS_KEY`、`MINIO_SECRET_KEY` |

仅给受信任的程序注入凭据。程序结束时隧道也会关闭。不要把子进程环境变量、含密钥的连接串或签名链接打到日志或聊天。助手的 Python 依赖与应用自己的数据库驱动分开安装。

## 人工访问与账号

1. 在资源管理器中双击 [连接中间件.cmd](../../ops/连接中间件.cmd)。等窗口显示 `[Ready] MinIO http://127.0.0.1:29001/login`，保持窗口打开，可以最小化。用完关闭该窗口即可断开。
2. 双击 [查看中间件账号.cmd](../../ops/查看中间件账号.cmd)，或运行 `python -B .\ops\jd_visual_access.py credentials`。在本机窗口选择对应账号，点击「显示 / 隐藏」查看密码。窗口会在 90 秒后关闭。请勿将明文发给智能体。
3. 在浏览器打开 [MinIO 登录页](http://127.0.0.1:29001/login)，填写 `<对象存储用户>` 和账号窗口中 MinIO 一栏的密码，点击「Login」。进入 `jd-visual-v1` 存储桶。数据库可用 DBeaver、DataGrip 等客户端。

双击入口使用 Windows 自带的 OpenSSH 保持连接，Python 仅在连接时校验本机配置并通过 OpenSSH 密码提示传递隧道凭据。请将 `ops` 目录里的脚本放在一起，无需单独打开 `jd_askpass.cmd`。仅本机地址使用 HTTP，跨网络传输仍经过 SSH。原有 Python `tunnel` 命令使用另一套转发方式，本机曾多次异常退出，人工登录请使用上述双击入口。

| 入口 | 固定隧道地址 / 远端宿主机本地地址 | 账号 | 范围 |
|---|---|---|---|
| PostgreSQL 17.12 | `127.0.0.1:25432` | `<数据库用户>` | 数据库 `jd_visual`，模式 `public`，可建业务表，无超级用户、建库、建角色权限 |
| MinIO S3 API | `http://127.0.0.1:29000` | `<对象存储用户>` | 桶 `jd-visual-v1` 匿名可读，写操作使用 SigV4，区域 `us-east-1`，路径风格寻址 |
| MinIO 控制台 | `http://127.0.0.1:29001/` | `<对象存储用户>` | 与 S3 API 使用相同的 Access Key 和 Secret Key，可管理本项目桶内对象 |
| SSH 端口转发 | `<项目主机>:22` | `<隧道用户>` | 只允许转发至服务器回环地址的上述三个端口，不提供 Shell、SFTP 或远程监听 |

三个应用端口绑定服务器的 IPv4 回环地址，账号管理和写操作通过 SSH 访问。服务器本机进程可用相同的回环地址。将来若应用在容器内运行，可将获准的应用容器加入专用网络 `jd-visual-v1-private`，使用 `postgres:5432` 和 `http://minio:9000`。容器中的 127.0.0.1 指向容器自身。

### PostgreSQL 数据库用途

在客户端的「电商智能体数据库」连接下，`jd_visual` 和 `postgres` 属于同一个 PostgreSQL 实例。

| 数据库 | 用途 |
|---|---|
| `jd_visual` | 电商智能体的业务数据库，用于保存商品、SKU、商品参数、生成任务、审批记录和文件索引等业务数据 |
| `postgres` | PostgreSQL 自带的默认数据库，通常用于管理员初始连接和日常维护 |

后续项目业务数据统一存入 `jd_visual`，业务表建在 `public` 模式下。在 Navicat 中展开 `jd_visual → public → 表` 即可查看业务表。

图片、视频等文件保存在 MinIO 的 `jd-visual-v1` 桶中。PostgreSQL 保存文件的对象键（存储路径）、关联商品及 SKU、版本和审批等元数据。

### 公开读取

当前原桶可匿名列出和下载。仅向该桶上传允许公开的商品素材。正式系统的内部文档、账单、日志及其预览按 D-05 单独受控保存。当前本机原型尚未实现完整分流。

2026-12-21 按负责人明确要求，将整个 `jd-visual-v1` 桶设为匿名只读，覆盖已有文件及后续上传的文件，包括原图、候选稿和成品。

- 公开文件列表地址为 http://HOST:29002/jd-visual-v1/?list-type=2 ，浏览器会显示 XML 格式的对象列表。
- 单文件地址格式为 `http://HOST:29002/jd-visual-v1/文件路径`，中文、空格等字符须按 URL 规则编码。下载走公网 HTTP。
- 公网入口由 Nginx 代理该桶，允许 GET、HEAD。上传、覆盖和删除使用上表中的账号入口。
- 实测公网匿名列出文件、GET、HEAD 返回 200，匿名 PUT、DELETE 返回 403。临时测试对象已删除。
- Nginx 配置为 `/www/server/panel/vhost/nginx/jd-visual-v1-public.conf`。变更前的桶策略保存在 `/opt/jd-visual-v1/private/bucket-policy-before-public-20261221T130622Z.json`，供管理员回退。

## 凭据与换机

连接地址及账号标识由 `%LOCALAPPDATA%\JDVisualV1\middleware.json` 提供。下文的项目主机、隧道用户、数据库用户与对象存储用户均指该文件的对应值。凭据单独加密保存。已配置的电脑保留原设置。

新电脑先把[示例](../../config/middleware.example.json)复制到上述用户目录，文件名改为 `middleware.json`，由管理员通过受控渠道提供四个连接参数。示例域名不能用于连接。仅在该机器首次配置时执行下方 setup，输入已安全交付的密码。启动器校验固定主机公钥指纹。


- 三份应用级凭据分别保存在 `%LOCALAPPDATA%\JDVisualV1\` 的 `tunnel.dpapi`、`pg_app.dpapi`、`minio_app.dpapi`。Windows DPAPI 按当前用户加密。该目录的 `known_hosts` 固定主机公钥。项目仓库不保存密码。能以同一 Windows 用户身份运行代码的程序也可能读取这些凭据，请只运行受信任的工具。
- SSH 主机密钥为 Ed25519，首次连接记录的指纹为 `SHA256:hsTscOyKp/qsvG+6cZo1SKRL5yGXt0KzhZMJYQU8ny0`，与远端主机公钥核对一致。遇到变更先通过服务器控制台独立核验，勿直接跳过校验。
- 换电脑、换 Windows 用户、进入 WSL 或云端智能体后，当前用户的 DPAPI 文件无法直接复用。新 Windows 环境可用 Python 3.12 和下列命令，在本人交互终端按提示导入管理员安全交付的三个项目密码。不要用 root 密码代替。现有电脑不用重复初始化。

```powershell
python -m pip install -r requirements.txt
python -B .\ops\jd_visual_access.py setup
python -B .\ops\jd_visual_access.py check
```

- 非 Windows 环境先在本机会话中配置 JD_TUNNEL_USER 和 JD_TUNNEL_HOST，再用系统 SSH 交互式连接，先核验主机指纹，前台保持隧道，再通过受控凭据管理工具给客户端提供对应应用密码。

```sh
ssh -N -T -o ExitOnForwardFailure=yes -o ServerAliveInterval=25 -L 127.0.0.1:25432:127.0.0.1:25432 -L 127.0.0.1:29000:127.0.0.1:29000 -L 127.0.0.1:29001:127.0.0.1:29001 "${JD_TUNNEL_USER}@${JD_TUNNEL_HOST}"
```

## 验证与常见问题

| 情况 | 处理 |
|---|---|
| 需要验证写入权限 | `python -B .\ops\jd_visual_access.py test` 写读临时表后回滚，并上传、比对、删除随机测试对象。不会创建业务表 |
| `Port ... is in use` | 检查是否已经有本项目的连接窗口。若已有 `[Ready]` 窗口，保留原窗口，关闭重复打开的窗口。若占用程序未知，先核实端口归属再输入账号 |
| `[Disconnected]` | 等待重新出现 `[Ready]` 后刷新浏览器。网络中断或进程异常退出后，每个窗口累计最多重试 3 次，每次等待 2 秒 |
| `[Stopped]` 或「请按任意键继续」 | 该窗口已停止转发。先看上一行出错原因。若网络已恢复，关闭旧窗口并重新双击连接脚本。若提示主机指纹变化，应先独立核实。隧道按需开启，未注册后台常驻服务 |
| 登录失败或凭据缺失 | 检查 Windows 用户和本机加密文件。换机或密码轮换后通过 `setup` 更新。不要把管理密码写到仓库 |
| 对象访问被拒 | 公开下载使用公网端口 29002，确认桶名及完整文件路径。上传、删除使用 API 端口 29000、项目账号和区域 |
| 无法打开控制台 | `[Ready]` 表示隧道已建立。若浏览器仍显示 `ERR_CONNECTION_REFUSED`，在本机 Chrome 或 Edge 中重试 http://127.0.0.1:29001/login 并检查窗口最新提示。单独执行 `check` 不会持续开放控制台 |

**首次部署验收记录**　当时采用私有桶。两个容器重启后再次验证了项目账号登录、PostgreSQL 建表和写读回滚、MinIO 上传下载删除、匿名列桶 403、控制台登录 204 与桶列表 200。测试表已回滚，测试对象已删除。当前公开读取验收见上节。

## 管理员维护

服务器为共享 Ubuntu 24.04.1 LTS 主机。使用 Docker Compose 项目 `jd-visual-v1`，位于 `/opt/jd-visual-v1/`。容器为 `jd-visual-v1-postgres-1`、`jd-visual-v1-minio-1`，重启策略为 `unless-stopped`。PostgreSQL 17.12 和 Chainguard MinIO `RELEASE.2026-10-23T20-06-51Z` 来自服务器已有镜像，compose.yaml 按摘要固定。未另装 Redis 或独立消息队列。

| 服务器位置 | 内容 |
|---|---|
| `/opt/jd-visual-v1/compose.yaml` | 本项目端口、资源限制、持久化和镜像配置 |
| `/opt/jd-visual-v1/data/postgres/`、`data/minio/` | PostgreSQL 数据和 MinIO 对象。不要在线直接编辑数据文件 |
| `/opt/jd-visual-v1/private/` | 仅限管理员的本项目凭据文件。应用账号分别对应 `pg_app`、`minio_app`、`tunnel`。服务管理凭据分别为 `pg_admin`、`minio_user` 和 `minio_root` |
| `/opt/jd-visual-v1/policy.json`、`init-s3.sh` | 桶权限与首次初始化记录，日常连接无需重新运行 |
| `/etc/ssh/sshd_config.d/90-jd-visual-v1.conf` | 仅对 <隧道用户> 生效的转发限制，保留原有用户的登录策略 |

已获服务器管理权限时，可在远端执行以下只读检查。隧道账号只能转发端口。管理员检查前由受控环境提供 PGUSER。

```sh
cd /opt/jd-visual-v1
docker compose ps
docker compose exec -T -u postgres postgres pg_isready -U "$PGUSER" -d jd_visual
curl -fsS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:29000/minio/health/ready
```

**上线前待办**　数据已持久化到宿主机磁盘，尚未配置本项目自动异机备份和恢复演练。正式业务写入前应确定备份与恢复策略、监控磁盘容量、核验镜像来源和更新计划。轮换应用密码时同步更新实际服务、本项目受限凭据和授权设备的加密副本，仅改凭据文件不会自动改动已初始化的数据库角色或系统账号。
