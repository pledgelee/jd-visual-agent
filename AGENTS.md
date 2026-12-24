# 京东新品视觉智能体

## 开发入口

- 先读[项目导航](README.md#docs)和[交接记录](docs/HANDOFF.md)。按工单的 T 编号查 [PRD 中的功能、开发步骤和 AC 验收](docs/PRD.md#tasks)，再查[同号接口](docs/API.md#contracts)、[数据设计](docs/DATABASE.md)和[架构](docs/ARCHITECTURE.md)。
- 业务规则以负责人最新明确决定和[已确认决策](docs/DECISIONS.md#decisions)为准。早期访谈、讨论报告与 HTML 原型用于追溯和交互参考。实现进度以代码、测试和 GitHub Issues 为准，[进度文档](docs/PROGRESS.md)记录里程碑和验证摘要。
- 调整模型调用、授权、对账或文件可见范围前，读相关[决策记录](docs/adr/README.md)。测试默认使用模拟供应商与隔离数据。真实付费调用须在已批准的用途和额度内。结果不明时先核对原任务。
- 改动后按 [开发与验证](docs/engineering/verification.md) 运行相关检查。修改功能定稿时同步生成离线阅读版和思维导图，并校验文档链接和编号。
- 凭据、本机响应缓存、内部账单、完整日志与实物原件留在受控位置。面向 GitHub 的工单和提交只使用脱敏证据。

## Agent skills

### Issue tracker

GitHub Issues · `pledgelee/jd-visual-agent`。操作规则见 [docs/agents/issue-tracker.md](docs/agents/issue-tracker.md)。

### Triage labels

采用默认七个标签，见 [docs/agents/triage-labels.md](docs/agents/triage-labels.md)。

### Domain docs

单一业务领域，术语与决策路径见 [docs/agents/domain.md](docs/agents/domain.md)。

### External peers

自动选择 Claude 或 Codex，使用默认模型与 high 推理强度。配置见 [docs/agents/cross-model.json](docs/agents/cross-model.json)。
