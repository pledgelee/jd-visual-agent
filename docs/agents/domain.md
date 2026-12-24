# Domain Docs

本仓库使用 **single-context**。业务覆盖一个店铺的京东新品项目，资料、制作、审核、交付与费用共用一套术语。

## Before exploring, read these

- 业务名词、对象关系和命名读根目录 [GLOSSARY.md](../../GLOSSARY.md)。
- 对后台授权、未知单价、修改追加、账号权限、文件存储或部署做改动前，在 [docs/adr/](../adr/README.md) 读对应决策。
- 具体功能行为与验收读 [PRD](../PRD.md#tasks) 中的同号任务和关联 AC。当前实现与规划边界见[进度文档](../PROGRESS.md#current)。

## File structure

```text
/
├── GLOSSARY.md
└── docs/
    ├── adr/
    │   ├── README.md
    │   └── 0001-execution-authorization.md
    └── agents/domain.md
```

## Use the glossary's vocabulary

代码讨论、工单、接口描述和测试使用术语表的业务名称。若出现歧义，先以真实场景核对含义，确认后通过 domain-modeling 补入术语表。仅在出现有实际取舍、影响长期维护的决定时新增顺序编号的 ADR。资料尚未建立时可继续当前任务。

## Flag ADR conflicts

发现与既有 ADR 冲突时指出编号、差异与受影响操作。负责人更改决定后保留原记录并注明替代关系，同步更新定稿、相关工单和验收场景。
