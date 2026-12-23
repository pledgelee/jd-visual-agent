# V1 开发工单索引

32 张工单按主要交付阶段排列。工单号用于 GitHub，T 编号对应功能定稿。进度、评论和阻塞状态以 [GitHub Issues](https://github.com/pledgelee/jd-visual-agent/issues) 为准。下表保留初始化时的直接依赖。

首批可以并行推进 [#1 服务器运行与恢复](https://github.com/pledgelee/jd-visual-agent/issues/1) 和 [#2 事件记录](https://github.com/pledgelee/jd-visual-agent/issues/2)。用户、项目与费用按[实施顺序](../京东新品视觉智能体-V1开发功能文档.md#sequence)衔接。

| 阶段 | 工单 | 任务与开发步骤 | 直接依赖 |
|---|---|---|---|
| M0 | [#1](https://github.com/pledgelee/jd-visual-agent/issues/1) | [T-31 服务器部署、常驻运行和健康诊断](../京东新品视觉智能体-V1开发功能文档.md#t-31) | 可先开始 |
| M0 | [#2](https://github.com/pledgelee/jd-visual-agent/issues/2) | [T-26 操作审计、任务事件与系统错误](../京东新品视觉智能体-V1开发功能文档.md#t-26) | 可先开始 |
| M1 | [#3](https://github.com/pledgelee/jd-visual-agent/issues/3) | [T-02 初始化、登录、新增用户与账号维护](../京东新品视觉智能体-V1开发功能文档.md#t-02) | [#2](https://github.com/pledgelee/jd-visual-agent/issues/2) |
| M1 | [#4](https://github.com/pledgelee/jd-visual-agent/issues/4) | [T-03 角色、项目权限与服务执行授权](../京东新品视觉智能体-V1开发功能文档.md#t-03) | [#3](https://github.com/pledgelee/jd-visual-agent/issues/3) |
| M1 | [#5](https://github.com/pledgelee/jd-visual-agent/issues/5) | [T-01 真实项目与我的任务](../京东新品视觉智能体-V1开发功能文档.md#t-01) | [#4](https://github.com/pledgelee/jd-visual-agent/issues/4) |
| M1 | [#6](https://github.com/pledgelee/jd-visual-agent/issues/6) | [T-06 商品、SKU 和参数录入](../京东新品视觉智能体-V1开发功能文档.md#t-06) | [#5](https://github.com/pledgelee/jd-visual-agent/issues/5) |
| M1 | [#7](https://github.com/pledgelee/jd-visual-agent/issues/7) | [T-25 通用审批、指派与待办](../京东新品视觉智能体-V1开发功能文档.md#t-25) | [#5](https://github.com/pledgelee/jd-visual-agent/issues/5) |
| M2 | [#8](https://github.com/pledgelee/jd-visual-agent/issues/8) | [T-04 素材原件、版本和引用](../京东新品视觉智能体-V1开发功能文档.md#t-04) | [#6](https://github.com/pledgelee/jd-visual-agent/issues/6)、[#1](https://github.com/pledgelee/jd-visual-agent/issues/1) |
| M2 | [#9](https://github.com/pledgelee/jd-visual-agent/issues/9) | [T-07 批量上传、续传与资料页面](../京东新品视觉智能体-V1开发功能文档.md#t-07) | [#8](https://github.com/pledgelee/jd-visual-agent/issues/8) |
| M2 | [#10](https://github.com/pledgelee/jd-visual-agent/issues/10) | [T-05 品牌规范与类目规则](../京东新品视觉智能体-V1开发功能文档.md#t-05) | [#8](https://github.com/pledgelee/jd-visual-agent/issues/8) |
| M2 | [#11](https://github.com/pledgelee/jd-visual-agent/issues/11) | [T-08 缺口检测与补拍任务](../京东新品视觉智能体-V1开发功能文档.md#t-08) | [#9](https://github.com/pledgelee/jd-visual-agent/issues/9)、[#10](https://github.com/pledgelee/jd-visual-agent/issues/10)、[#7](https://github.com/pledgelee/jd-visual-agent/issues/7) |
| M2 | [#12](https://github.com/pledgelee/jd-visual-agent/issues/12) | [T-09 证据检查、排除与第 2→3 步推进](../京东新品视觉智能体-V1开发功能文档.md#t-09) | [#11](https://github.com/pledgelee/jd-visual-agent/issues/11) |
| M2 | [#13](https://github.com/pledgelee/jd-visual-agent/issues/13) | [T-10 商品事实账本与来源](../京东新品视觉智能体-V1开发功能文档.md#t-10) | [#8](https://github.com/pledgelee/jd-visual-agent/issues/8) |
| M2 | [#14](https://github.com/pledgelee/jd-visual-agent/issues/14) | [T-11 冲突裁决、确认文案与事实快照](../京东新品视觉智能体-V1开发功能文档.md#t-11) | [#12](https://github.com/pledgelee/jd-visual-agent/issues/12)、[#13](https://github.com/pledgelee/jd-visual-agent/issues/13) |
| M2 | [#16](https://github.com/pledgelee/jd-visual-agent/issues/16) | [T-24 版本变化影响与局部失效](../京东新品视觉智能体-V1开发功能文档.md#t-24) | [#14](https://github.com/pledgelee/jd-visual-agent/issues/14) |
| M3 | [#17](https://github.com/pledgelee/jd-visual-agent/issues/17) | [T-22 服务商注册、模型目录和参数能力](../京东新品视觉智能体-V1开发功能文档.md#t-22) | [#1](https://github.com/pledgelee/jd-visual-agent/issues/1)、[#4](https://github.com/pledgelee/jd-visual-agent/issues/4) |
| M3 | [#18](https://github.com/pledgelee/jd-visual-agent/issues/18) | [T-27 价目、额度授权与调用账本](../京东新品视觉智能体-V1开发功能文档.md#t-27) | [#17](https://github.com/pledgelee/jd-visual-agent/issues/17)、[#7](https://github.com/pledgelee/jd-visual-agent/issues/7) |
| M3 | [#15](https://github.com/pledgelee/jd-visual-agent/issues/15) | [T-12 公开调研与方向简报](../京东新品视觉智能体-V1开发功能文档.md#t-12) | [#14](https://github.com/pledgelee/jd-visual-agent/issues/14) |
| M3 | [#19](https://github.com/pledgelee/jd-visual-agent/issues/19) | [T-13 代表样稿生成与比较](../京东新品视觉智能体-V1开发功能文档.md#t-13) | [#15](https://github.com/pledgelee/jd-visual-agent/issues/15)、[#18](https://github.com/pledgelee/jd-visual-agent/issues/18) |
| M3 | [#20](https://github.com/pledgelee/jd-visual-agent/issues/20) | [T-14 输出清单、详情模块与实拍分镜](../京东新品视觉智能体-V1开发功能文档.md#t-14) | [#19](https://github.com/pledgelee/jd-visual-agent/issues/19) |
| M3 | [#21](https://github.com/pledgelee/jd-visual-agent/issues/21) | [T-15 批量计划与预算服务确认](../京东新品视觉智能体-V1开发功能文档.md#t-15) | [#20](https://github.com/pledgelee/jd-visual-agent/issues/20)、[#16](https://github.com/pledgelee/jd-visual-agent/issues/16) |
| M3 | [#22](https://github.com/pledgelee/jd-visual-agent/issues/22) | [T-16 任务编排、制作与中断恢复](../京东新品视觉智能体-V1开发功能文档.md#t-16) | [#21](https://github.com/pledgelee/jd-visual-agent/issues/21) |
| M3 | [#23](https://github.com/pledgelee/jd-visual-agent/issues/23) | [T-23 模型工作台与项目业务接入](../京东新品视觉智能体-V1开发功能文档.md#t-23) | [#18](https://github.com/pledgelee/jd-visual-agent/issues/18)、[#8](https://github.com/pledgelee/jd-visual-agent/issues/8) |
| M4 | [#24](https://github.com/pledgelee/jd-visual-agent/issues/24) | [T-17 审核依据与自动/人工检查](../京东新品视觉智能体-V1开发功能文档.md#t-17) | [#22](https://github.com/pledgelee/jd-visual-agent/issues/22) |
| M4 | [#25](https://github.com/pledgelee/jd-visual-agent/issues/25) | [T-18 分类验收、分母与最终资格](../京东新品视觉智能体-V1开发功能文档.md#t-18) | [#24](https://github.com/pledgelee/jd-visual-agent/issues/24) |
| M4 | [#26](https://github.com/pledgelee/jd-visual-agent/issues/26) | [T-19 自然语言修改、追加授权和差异复核](../京东新品视觉智能体-V1开发功能文档.md#t-19) | [#24](https://github.com/pledgelee/jd-visual-agent/issues/24) |
| M4 | [#27](https://github.com/pledgelee/jd-visual-agent/issues/27) | [T-20 最终确认、真实文件打包与下载](../京东新品视觉智能体-V1开发功能文档.md#t-20) | [#25](https://github.com/pledgelee/jd-visual-agent/issues/25)、[#26](https://github.com/pledgelee/jd-visual-agent/issues/26) |
| M4 | [#28](https://github.com/pledgelee/jd-visual-agent/issues/28) | [T-21 运营交接、项目完成和旧包管理](../京东新品视觉智能体-V1开发功能文档.md#t-21) | [#27](https://github.com/pledgelee/jd-visual-agent/issues/27) |
| M5 | [#29](https://github.com/pledgelee/jd-visual-agent/issues/29) | [T-28 对账、汇总与账单导出](../京东新品视觉智能体-V1开发功能文档.md#t-28) | [#18](https://github.com/pledgelee/jd-visual-agent/issues/18) |
| M5 | [#30](https://github.com/pledgelee/jd-visual-agent/issues/30) | [T-29 站内通知和已读状态](../京东新品视觉智能体-V1开发功能文档.md#t-29) | [#7](https://github.com/pledgelee/jd-visual-agent/issues/7) |
| M5 | [#31](https://github.com/pledgelee/jd-visual-agent/issues/31) | [T-30 统一设置和服务配置管理](../京东新品视觉智能体-V1开发功能文档.md#t-30) | [#18](https://github.com/pledgelee/jd-visual-agent/issues/18) |
| M5 | [#32](https://github.com/pledgelee/jd-visual-agent/issues/32) | [T-32 文件删除、内部导出和公开边界](../京东新品视觉智能体-V1开发功能文档.md#t-32) | [#8](https://github.com/pledgelee/jd-visual-agent/issues/8)、[#7](https://github.com/pledgelee/jd-visual-agent/issues/7) |

## 跨阶段交接

- T-31 先用模拟任务跑通进程恢复和受控文件路由，T-16、T-32 后续接入真实制作和文件生命周期。
- T-03 先用成员样本验证权限。T-01 接入真实项目关系，T-25 完成审批待办联调。
- T-06 先维护 SKU 和参数草稿，T-04 补齐素材版本绑定。T-27 先提供授权与条款校验，T-30 完成设置页面。
- 工单正文列出各自验收项及跨模块场景。记录已实测结果与后续联调任务，避免把演示行为当作正式验收。
