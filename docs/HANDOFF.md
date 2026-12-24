# 京东新品视觉智能体｜新会话交接

**2026-12-24 · 首批运行、审计和账号权限代码已合入，T-01 项目与我的任务正在实施。**

> 请先读 `docs/HANDOFF.md` 和根目录 `AGENTS.md`，核对分支、工单和运行状态。首批代码由 PR #35 合入 `main`，合并提交为 `6f103a9`。T-26、T-02、T-03 的验收已回写 GitHub，T-31 保留目标环境验收。 [集成 PR](https://github.com/pledgelee/jd-visual-agent/pull/35)

## 当前工作现场

- 本机开发环境为 Windows PowerShell，应用使用 Python 3.12 和 `.venv`。
- 仓库为 [pledgelee/jd-visual-agent](https://github.com/pledgelee/jd-visual-agent)，初始化提交为 [6652275](https://github.com/pledgelee/jd-visual-agent/commit/6652275fda9385f9bd781241315bcb313c9ddec9)。开工前以当前分支、工作区和工单状态为准。
- [进度文档](PROGRESS.md)记录工单与验证基线。[#5 · T-01 真实项目与我的任务](https://github.com/pledgelee/jd-visual-agent/issues/5) 的前置工单已关闭，开发使用独立工作树。[#1 · T-31 运行与恢复](https://github.com/pledgelee/jd-visual-agent/issues/1) 继续跟踪目标环境、双设备和正式存储验收。

## 读什么

1. [项目指引](../AGENTS.md)和[项目文档入口](../README.md#docs)提供导航。按需查[术语表](../GLOSSARY.md)。
2. 先读[负责人决定](DECISIONS.md#decisions)和[实施顺序](PROGRESS.md#sequence)，再按工单查 [PRD 中的功能、开发步骤和验收](PRD.md#tasks)及[同号接口](API.md#contracts)。
3. 运行问题查[模型接入说明第 7 节](engineering/model-integration.md)、[中间件访问](engineering/middleware.md)和[开发与验证](engineering/verification.md)。早期访谈与专题报告仅用于追溯分歧。

## 当前实现与风险

| 位置 | 目前能做什么 | 接手时注意什么 |
|---|---|---|
| [七步原型](京东新品视觉智能体-V1产品原型.html) | 浏览器模拟任务、审批、修改和 ZIP | 真实账号功能已合入主分支。项目领域、正式包与运营交接仍待开发 |
| [应用入口](../backend/app.py) 和 [Worker](../backend/worker.py) | 正式模式使用独立进程、真实账号和受限就绪诊断 | 独立重启、故障恢复、角色权限及会话到期已通过隔离验收。目标主机的部署和长期运行待验 |
| [任务与存储](../backend/store.py) | PostgreSQL 任务幂等、派发回执、租约与恢复。S3 公私分路 | 隔离恢复演练保留了原任务、上游编号和文件引用。正式私有桶及旧产物访问需要现场核验 |
| [模型工作台](../frontend/generation.html)和[服务商配置](../config/providers.toml) | OMYAI 曾发现 7 个图片模型。一个组合已验证文生图和参考图编辑，生成和编辑结果均已保存 | 真实调用计费。编辑上游与本地保存分段验证成功，完整长请求稳定性待验。视频服务仍待接入 |

**当前验证基线。** 集成提交 `6e3b941` 通过 115 项应用测试、9 项启动器测试、三套 HTTPS Edge 验收、空库与旧库迁移和受限角色验证。进程恢复和协调备份恢复使用隔离 PostgreSQL、S3Proxy 和合成供应商，恢复未增加供应商调用。 [复跑命令](../scripts/testing/README.md)

**保留两笔已计费无成图记录。** 在受控任务库内按 `uncertain` 和原上游编号核对编辑任务及计费证据。已有缓存时仅恢复保存，异步任务沿原上游编号查询。结果未明的原请求禁止重放，新付费调用须落在已批准用途与上限内。

**环境与凭据。** 2026-12-24 用受限隧道通过 PostgreSQL 17.12 只读查询、MinIO 列表和控制台 HTTP 200 检查。部署、重启及正式 TLS 验收需要暂存环境的受控运维入口。Windows 开发访问使用当前用户配置与 DPAPI。凭据、回复缓存、账单明细及真实素材保留在受控位置。 [连接模板](../config/middleware.example.json) · [部署说明](../deploy/README.md)

## 接手检查与验证

可变状态先复核，避免按旧记录重复开工。

```powershell
git status --short --branch
git log -1 --oneline
git worktree list
gh issue view 1 -R pledgelee/jd-visual-agent --json title,state,assignees,labels,body,comments
gh api repos/pledgelee/jd-visual-agent/issues/1/dependencies/blocked_by
gh pr list -R pledgelee/jd-visual-agent --state open
Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue
python -X utf8 -B scripts/docs/check_docs.py
```

离线测试基线和待验收范围见[开发进度](PROGRESS.md)。验证命令见[开发与验证](engineering/verification.md)。

## 建议技能

按宿主可用技能加载 Supermatt。排查退出用 `supermatt:diagnosing-bugs`，修改行为用 `supermatt:tdd`，验收与复核用 `supermatt:qa` 和 `supermatt:code-review`。从工单实施时，Codex 可在已安装的技能中使用 `$implement`，按[工单规则](agents/issue-tracker.md)读取全部评论和依赖。评审配置已选自动 Claude 或 Codex、默认模型、high 推理强度。

## 下一步

先接续 [T-01](PRD.md#t-01) 的项目创建、成员隔离、真实待办和七步流程入口。验收完成后并行启动 T-06 与 T-25。暂存入口可用后，按 T-31 验证实际 TLS、私有存储、独立重启及双设备恢复，记录任务编号、调用次数、产物摘要和恢复结果。
