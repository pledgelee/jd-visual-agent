# T-26 事件页接线与验收

从 `EventsPanel.tsx` 导入 `EventsPanel`、`parseEventLocation` 和 `eventHref`。在已登录工作区监听 hash 导航，用 `parseEventLocation(window.location.hash)` 识别入口。识别到事件页时，在现有工作区布局内渲染组件，角色使用当前会话的 `identity.user.role`。

```tsx
<EventsPanel
  location={location}
  role={identity.user.role}
  request={api.eventRequest}
  reauthenticate={api.reauthenticate}
/>
```

`request` 的签名为 `<T>(path: string, body?: object) => Promise<T>`。传入稳定的账号客户端方法。无正文时使用 GET，有 JSON 正文时使用 POST。父级账号客户端负责会话 Cookie、CSRF、会话失效处理、`AccountError` 和密码复验。成功的导出响应经同一个客户端解析，组件把 JSON 保存为本地下载。

在负责人导航中加入 `eventHref({ view: "audit" })` 和 `eventHref({ view: "system" })`。在双方已存在的正式项目和任务入口分别加入 `eventHref({ view: "project", id: projectId })` 与 `eventHref({ view: "job", id: jobId })`。仅在项目已授权或任务已有明确正式项目归属时提供入口，直接访问始终由 API 核验。需要从某条告警或事件追查时，附加可选的 `requestId`。

操作审计、系统错误与正式任务事件支持负责人导出当前页，传递已应用的筛选、页大小和游标。正式任务导出同时限制对象类型为任务和当前任务编号。项目时间线通过服务端专用操作白名单筛选。当前导出接口提供全店审计、系统错误与任务事件三种记录，时间线页只提供查询。

## 隔离浏览器验收

在仓库根目录执行。将 Python、PostgreSQL 和浏览器路径指向本机可执行文件。

```powershell
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build
$py = '.venv/Scripts/python.exe'
$pg = 'C:/path/to/pgsql/bin'
$browser = 'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe'
$evidence = Join-Path $env:TEMP 't26-events-ui-edge'
& $py -X utf8 -B scripts/testing/local_services.py --pg-bin $pg -- $py -X utf8 -B -m scripts.testing.events_browser_acceptance --browser $browser --evidence $evidence
```

验收驱动创建一次性 PostgreSQL、HTTPS 服务和两个独立浏览器会话。账号、项目、成员、查询与导出使用真实 API。合成审计、任务和系统错误直接写入隔离库。组件验收页使用 Vite 生产构建，复用正式账号客户端。组件夹具提供合成任务的归属解析。页面断言筛选、游标、加载与结果清理、超时状态、请求编号关联、私有导出复验、导出审计和撤销成员后的项目与任务拒绝。

在命令尾添加 `--integrated`，通过 `/app` 和正式任务解析器重跑相同浏览器断言。该模式已在 `7b816ff` 通过。同次工作台验收从普通入口提交合成任务，再进入项目时间线和该任务的事件页，核对创建、提交、回执与保存事件。应用测试覆盖负责人按请求号查询健康降级记录。费用关联、公开 ZIP 排除内部数据和部署环境的双浏览器重启仍由对应联调验证。 [工作台验收](../../../scripts/testing/README.md#t03-workbench-acceptance)
