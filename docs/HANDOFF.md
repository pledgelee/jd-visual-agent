# 京东新品视觉智能体｜新会话交接

**2026-12-23 · 当前阶段为项目初始化完成，下一项建议从 M0 的 GitHub #1 开始。**

> 请先读 `docs/HANDOFF.md` 和根目录 `AGENTS.md`，核对分支、工单和运行状态。若 #1 可领取，按 T-31 在隔离环境使用模拟供应商验证 Web 与 Worker 独立重启和任务恢复。

## 当前工作现场

- 本机开发环境为 Windows PowerShell，应用使用 Python 3.12 和 `.venv`。
- 仓库为 [pledgelee/jd-visual-agent](https://github.com/pledgelee/jd-visual-agent)，初始化提交为 [6652275](https://github.com/pledgelee/jd-visual-agent/commit/6652275fda9385f9bd781241315bcb313c9ddec9)。开工前以当前分支、工作区和工单状态为准。
- [进度文档](PROGRESS.md)记录工单状态和验证基线。[#1 · T-31 运行与恢复](https://github.com/pledgelee/jd-visual-agent/issues/1) 和 [#2 · T-26 事件记录](https://github.com/pledgelee/jd-visual-agent/issues/2) 是 M0 的起点。

## 读什么

1. [项目指引](../AGENTS.md)和[项目文档入口](../README.md#docs)提供导航。按需查[术语表](../GLOSSARY.md)。
2. 先读[负责人决定](DECISIONS.md#decisions)和[实施顺序](PROGRESS.md#sequence)，再按工单查 [PRD 中的功能、开发步骤和验收](PRD.md#tasks)及[同号接口](API.md#contracts)。
3. 运行问题查[模型接入说明第 7 节](engineering/model-integration.md)、[中间件访问](engineering/middleware.md)和[开发与验证](engineering/verification.md)。早期访谈与专题报告仅用于追溯分歧。

## 当前实现与风险

| 位置 | 目前能做什么 | 接手时注意什么 |
|---|---|---|
| [七步原型](京东新品视觉智能体-V1产品原型.html) | 浏览器模拟任务、审批、修改和 ZIP | 数据在本机浏览器。真实用户、项目审批、正式包与运营交接仍待开发 |
| [应用入口](../backend/app.py) 和 [Worker](../backend/worker.py) | FastAPI 启动时创建后台线程，Worker 另有独立入口 | 独立部署时需处理应用内线程，避免重复启动。当前健康探测只返回服务身份，全局会话令牌尚未实现用户登录 |
| [任务与存储](../backend/store.py) | PostgreSQL 已有 generation_jobs 和 generation_assets，含幂等、领取租约与恢复。MinIO 保存产物 | 保留历史 ID、上游编号、计费证据和文件引用。当前使用一个公开可读桶，正式隔离完成前请勿上传内部原件 |
| [模型工作台](../frontend/generation.html)和[服务商配置](../config/providers.toml) | OMYAI 曾发现 7 个图片模型。一个组合已验证文生图和参考图编辑，生成和编辑结果均已保存 | 真实调用计费。编辑上游与本地保存分段验证成功，完整长请求稳定性待验。视频服务仍待接入 |

**优先排查常驻退出。** 之前在代理执行环境中，Uvicorn、Hypercorn 和独立标准 HTTP 服务都曾启动后退出，部分退出码为 1，缺少异常栈。曾有后台启动被自动审批拦截，前台启动也出现中断。根因未确认。最近一次检查本机 8765 端口未发现监听进程。入口已有连接提示与重试，持续运行仍需验证。

**保留两笔已计费无成图记录。** 在受控任务库内按 `uncertain` 和原上游编号核对编辑任务及计费证据。已有缓存时仅恢复保存，异步任务沿原上游编号查询。结果未明的原请求禁止重放，新付费调用须落在已批准用途与上限内。

**环境与凭据。** 现有数据库和对象存储已部署。Windows 开发访问使用当前用户配置与 DPAPI，连接项模板见 [middleware.example.json](../config/middleware.example.json)。本机受限隧道只负责转发，正式主机部署需要对应的运维权限。不要把本机凭据、回复缓存、账单明细或真实素材带入 Git、工单或聊天。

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

若新会话收到“继续开发”且 #1 仍可领取，先按 [T-31](PRD.md#t-31) 在隔离测试配置中，用模拟供应商投递一条任务。分别重启 Web 与 Worker，记录原任务号、提交次数、产物摘要和账目，按 AC-35、AC-43 验证恢复，确保同一次生成只提交一次。
