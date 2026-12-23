# 京东新品视觉智能体

面向京东自营店铺的新品素材制作工具。首测使用一个尺寸、三种颜色的抽纸盒，目标是交付主图、三张 SKU 图、详情页、实拍功能视频与封面、上架文案，由运营手动发布。

**开发规范 2.0**　[文档库](docs/README.md) · [功能与开发步骤](docs/京东新品视觉智能体-V1开发功能文档.md) · [离线阅读版](docs/京东新品视觉智能体-V1开发功能文档.html) · [思维导图](docs/京东新品视觉智能体-V1开发功能思维导图.html)

## 从哪里开始

| 目标 | 入口 |
|---|---|
| 选择开发任务 | [GitHub Issues](https://github.com/pledgelee/jd-visual-agent/issues) · [32 项工单与依赖](docs/engineering/issues.md) |
| 查业务规则与验收 | [六项负责人决定](docs/京东新品视觉智能体-V1开发功能文档.md#decisions) · [44 个验收场景](docs/京东新品视觉智能体-V1开发功能文档.md#acceptance) |
| 接手开发或评审 | [项目指引](AGENTS.md) · [术语表](GLOSSARY.md) · [决策记录](docs/adr/README.md) · [开发与验证](docs/engineering/verification.md) |
| 体验七步流程 | [产品原型](docs/京东新品视觉智能体-V1产品原型.html) · [演示说明](docs/京东新品视觉智能体-V1原型使用说明.md) |
| 使用生图与中间件 | [模型接入](docs/京东新品视觉智能体-V1模型接入说明.md) · [中间件访问](docs/京东新品视觉智能体-V1中间件访问.md) |
| 准备真实商品首测 | [首测记录空表](docs/engineering/first-trial.md) |

## 当前进展

- **原型**　“我的任务”与资料输入、补拍指导、商品事实、创意样稿、批量制作、质量审核、素材交付七步操作可离线演示。业务状态和交付包使用样例。
- **已有服务**　本机 FastAPI 工作台支持 OMYAI 文生图和参考图编辑，复用 PostgreSQL、MinIO 与后台任务。已有模型验证、常驻进程意外退出和两条已计费无成图记录见模型说明。
- **目标环境**　团队从浏览器访问现有中间件服务器。正式账号、审批、文件隔离、真实交付和长期运行仍需实施验收。原桶允许匿名读取，内部资料只使用受控存储。

## 本机开发

下载仓库后可双击原型、阅读版和思维导图。运行真实工作台前按[环境说明](docs/engineering/verification.md)安装依赖并配置本机连接。Windows 下运行以下命令，服务就绪后打开浏览器。

```powershell
.\.venv\Scripts\python.exe -X utf8 -B .\ops\start_generation.py --open-browser
```

正式开发从 [T-31 运行基础](https://github.com/pledgelee/jd-visual-agent/issues/1) 和 [T-26 事件记录](https://github.com/pledgelee/jd-visual-agent/issues/2) 起步。真实模型调用产生费用，日常回归使用离线测试。
