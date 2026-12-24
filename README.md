# 京东新品视觉智能体

面向京东自营店铺的新品素材制作工具。首测使用一个尺寸、三种颜色的抽纸盒，目标是交付主图、三张 SKU 图、详情页、实拍功能视频与封面、上架文案，由运营手动发布。

<a id="docs"></a>

## 项目文档

| 文档 | 内容 |
|---|---|
| [AGENTS.md](AGENTS.md) | AI 工作规范、开工与验证要求 |
| [PRD.md](docs/PRD.md) | 产品范围、七步流程、32 项任务和 44 个验收场景 |
| [ARCHITECTURE.md](docs/ARCHITECTURE.md) | 前后端、Worker、运行结构和环境配置 |
| [DATABASE.md](docs/DATABASE.md) | 当前表结构、目标数据模型、迁移和事务边界 |
| [API.md](docs/API.md) | 当前工作台接口、V1 契约和任务接口对照 |
| [DECISIONS.md](docs/DECISIONS.md) | 负责人已确认的规则、技术决策及依据 |
| [PROGRESS.md](docs/PROGRESS.md) | 当前实现、里程碑、开工顺序和测试基线 |
| [HANDOFF.md](docs/HANDOFF.md) | 接手检查、保留风险和第一项开发任务 |

## 代码与辅助资料

- [frontend/](frontend/) 存放现有静态生图工作台，[backend/](backend/) 存放 FastAPI、任务 Worker 和供应商适配器。
- 在服务端模式下，运营可在已加入的项目中选择有效的负责人授权并提交范围内的生成任务，负责人退出后授权仍按原范围和有效期生效。创建和撤回授权由负责人操作。 [Edge 浏览器验收](scripts/testing/README.md#t03-workbench-acceptance)
- 开发时按 [GitHub Issues](https://github.com/pledgelee/jd-visual-agent/issues) 和[工单依赖索引](docs/engineering/issues.md)推进，术语见 [GLOSSARY.md](GLOSSARY.md)。
- 可直接打开[七步原型](docs/京东新品视觉智能体-V1产品原型.html)、[离线阅读版](docs/京东新品视觉智能体-V1开发功能文档.html)和[思维导图](docs/京东新品视觉智能体-V1开发功能思维导图.html)。操作见[演示说明](docs/engineering/prototype-guide.md)。
- 环境和验收资料见[模型接入](docs/engineering/model-integration.md)、[中间件访问](docs/engineering/middleware.md)和[首测记录空表](docs/engineering/first-trial.md)。

## 本机开发

按[开发与验证](docs/engineering/verification.md)安装依赖并配置本机连接。Windows 下运行以下命令，服务就绪后会打开工作台。

```powershell
.\.venv\Scripts\python.exe -X utf8 -B .\ops\start_generation.py --open-browser
```

正式开发从 [T-31 运行基础](https://github.com/pledgelee/jd-visual-agent/issues/1) 和 [T-26 事件记录](https://github.com/pledgelee/jd-visual-agent/issues/2) 起步。真实模型调用产生费用，日常回归使用离线测试。
