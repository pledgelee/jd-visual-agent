# 开发与验证

## 开工

1. 在 [GitHub Issues](https://github.com/pledgelee/jd-visual-agent/issues) 找到任务，读完整正文、评论、标签和直接依赖。用标题中的 `T-xx` 查[开发任务索引](../PRD.md#tasks)。工单号由 GitHub 分配。
2. 读对应的 `F-xx`、`T-xx`、[接口契约](../API.md#contracts) 和 `AC-xx`。确认哪些步骤已由现有代码覆盖，哪些跨阶段场景需要下游联调。
3. 改动登录、费用、审核、存储、执行或部署时查[决策记录](../adr/README.md)。按[第 19 节](../PROGRESS.md#sequence)先交付前置能力。

## 本地环境

现有运行入口使用 Windows、Python 3.12 和 PowerShell。以下命令在仓库根执行。首次准备应用环境时运行前两行。已有环境可直接检查依赖。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip check
```

静态评审可直接打开[产品原型](../京东新品视觉智能体-V1产品原型.html)。真实模型工作台依赖本机受控配置、隧道与中间件，详见[模型接入说明](model-integration.md)。

## 离线检查

| 改动位置 | 根目录运行的命令 | 通过条件 |
|---|---|---|
| 生成、恢复、入口 | `.\.venv\Scripts\python.exe -X utf8 -B -m unittest discover -s tests -v` | 供应商模拟、恢复去重、入口与会话隔离测试通过 |
| Windows 连接工具 | `.\.venv\Scripts\python.exe -X utf8 -B -m unittest discover -s ops -p "test_*.py" -v` | 使用临时配置与模拟 SSH 的启动、重试、主机校验测试通过 |
| 生图页面 | `node --check frontend/generation.js` | JavaScript 语法检查通过。交互改动还要用模拟数据验证模型选择、提交与下载 |
| React 工作区 | `npm.cmd --prefix frontend ci`，随后运行 `npm.cmd --prefix frontend run build` | TypeScript 检查和 Vite 生产构建通过 |
| 文档 | `python -X utf8 -B scripts/docs/check_docs.py` | 本地链接、编号、决策、任务和离线页面一致 |

离线套件使用模拟服务商。故障用例会输出一次预期的 `save_failed`，以测试最终结论为准。正式采购、付费测试、服务器部署和修改存储策略分别按对应任务范围执行。

## 文档发布

阅读版由 [PRD](../PRD.md)、[架构](../ARCHITECTURE.md)、[数据库](../DATABASE.md)、[接口](../API.md)、[决策](../DECISIONS.md)和[进度](../PROGRESS.md)生成。思维导图读取 PRD。首次准备文档环境时运行 `python -m pip install -r scripts/docs/requirements.txt` 安装 Python-Markdown 和 Beautiful Soup 4。日常链接、编号检查仅依赖 Python 标准库。

```powershell
python -X utf8 -B scripts/docs/publish_reader.py
python -X utf8 -B scripts/docs/build_mindmap.py
python -X utf8 -B scripts/docs/check_docs.py
```

修改编号格式或导图分组时同步维护生成脚本和检查器。已发布工单从[旧定稿入口](../京东新品视觉智能体-V1开发功能文档.md)按原锚点跳转。验收时从导图搜索 T-19，进入开发步骤，点击 AC-42 与对应接口，再在手机宽度验证目录和表格。

## 交付记录

工单评论保留变更摘要、迁移版本、实际运行的测试及结果、关联 AC、未验证场景与恢复办法。跨模块验收留到相关模块具备条件时执行，记录对应工单。涉及文件和费用的证据只保留授权范围内的脱敏摘要。

## 发布前检查

- 在隔离副本验证迁移和备份恢复，记录业务对象和产物引用一致性。
- 分别重启 Web 与 Worker，验证原任务号、实际调用次数、保存结果和费用。执行未明的上游请求先查原调用。
- 用负责人、参与运营、无关运营验证访问范围和退出后的业务授权。验证内部文件、缩略图与导出件均有访问限制。
- 按 [44 个验收场景](../PRD.md#acceptance) 逐项记录实测状态。每次真实供应商调用关联批准记录、模型、次数和费用。
