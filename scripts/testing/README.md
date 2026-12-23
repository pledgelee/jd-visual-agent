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

此 S3Proxy 结果覆盖签名读写、跨客户端数据保持和匿名拒绝。MinIO 桶策略、应用私有存储路由、迁移命令、依赖故障时的健康降级及 Web/Worker 恢复由应用联调分别验收。
