import { displayDate } from "../accounts/components";
import { eventHref, objectNames, type EventItem, type EventLocation } from "./eventQuery";

const actionNames: Record<string, string> = {
  account_initialized: "初始化店铺", invitation_created: "创建邀请", account_activated: "激活账号",
  login: "登录", logout: "退出登录", password_changed: "修改密码", password_reset: "重置密码",
  reauthenticated: "密码复验", member_role_changed: "变更成员角色", member_disabled: "停用成员",
  owner_transfer_requested: "发起负责人移交", owner_transferred: "完成负责人移交",
  session_revoked: "结束会话", invitation_revoked: "撤回邀请", invitation_reissued: "重新发送邀请",
  reset_issued: "创建重置入口", reset_revoked: "撤回重置入口", member_enabled: "启用成员",
  assignments_transferred: "移交待办", owner_transfer_cancelled: "取消负责人移交",
  owner_recovered: "恢复负责人", project_membership_changed: "变更项目成员", project_updated: "更新项目",
  approval_decided: "记录审批决定", asset_saved: "保存素材", asset_accessed: "访问素材",
  work_item_updated: "更新待办",
  budget_reserved: "占用额度", charge_recorded: "记录费用", billing_reconciled: "核对账目",
  export_download_issued: "签发导出下载", permission_denied: "拒绝访问",
  authorization_denied: "拒绝执行授权", authorization_revoked: "撤回执行授权",
  job_cancelled: "取消任务", job_recovered: "请求恢复任务",
  created: "创建任务", claimed: "领取任务", prepared: "准备调用", submitted: "进入供应商调用",
  responded: "收到供应商响应", progressed: "更新进度", saved: "保存产物", recovered: "恢复任务",
  status_changed: "变更任务状态", startup: "启动", database: "数据库",
  object_storage: "对象存储", worker: "任务 Worker", provider: "供应商",
};

const resultNames: Record<string, string> = {
  queued: "排队中", running: "执行中", waiting: "等待中", succeeded: "成功", failed: "失败",
  denied: "拒绝", uncertain: "待核对", save_failed: "保存失败", cancelled: "已取消",
};

export function EventRecords({ items, location, requestId, owner }: {
  items: EventItem[];
  location: EventLocation;
  requestId?: string;
  owner: boolean;
}) {
  return (
    <ol className="event-records">
      {items.map((item) => {
        const operationAudit = item.kind === "audit" && (item.action === "job_cancelled" || item.action === "job_recovered");
        const objectName = item.object_type && (
          objectNames[item.object_type as keyof typeof objectNames] ?? item.object_type
        );
        return (
          <li key={item.id} className="event-record">
            <div className="event-record-heading">
              <h3>{Object.hasOwn(actionNames, item.action) ? actionNames[item.action] : item.action}</h3>
              <time dateTime={item.occurred_at} title={item.occurred_at}>{displayDate(item.occurred_at)}</time>
              <span className="account-tag">{Object.hasOwn(resultNames, item.result) ? resultNames[item.result] : item.result}</span>
              {item.error_code && <code className="event-error-code">{item.error_code}</code>}
            </div>
            <dl className="event-details">
              <div>
                <dt>请求编号</dt>
                <dd>{requestId === item.request_id ? <code>{item.request_id}</code> :
                  <a href={eventHref({ ...location, requestId: item.request_id })}><code>{item.request_id}</code></a>}</dd>
              </div>
              {item.actor_id && <div><dt>操作人编号</dt><dd><code>{item.actor_id}</code></dd></div>}
              {item.project_id && <div>
                <dt>项目编号</dt>
                <dd>{location.view === "project" && location.id === item.project_id ? <code>{item.project_id}</code> :
                  <a href={eventHref({ view: "project", id: item.project_id, requestId: item.request_id })}>
                    <code>{item.project_id}</code>
                  </a>}</dd>
              </div>}
              {objectName && <div>
                <dt>{objectName}{item.object_id ? "编号" : ""}</dt>
                <dd>{item.object_id && item.object_type === "job" && location.view !== "job" ?
                  <a href={eventHref({ view: "job", id: item.object_id, requestId: operationAudit ? undefined : item.request_id })}>
                    <code>{item.object_id}</code>
                  </a> : item.object_id ? <code>{item.object_id}</code> : "—"}
                  {item.object_version !== null && <span> · 版本 {item.object_version}</span>}
                </dd>
              </div>}
              {item.attempt_no !== null && <div><dt>尝试次数</dt><dd>{item.attempt_no}</dd></div>}
              {item.usage.input_tokens !== undefined && <div><dt>输入 token</dt><dd>{item.usage.input_tokens}</dd></div>}
              {item.usage.output_tokens !== undefined && <div><dt>输出 token</dt><dd>{item.usage.output_tokens}</dd></div>}
              {item.usage.image_count !== undefined && <div><dt>图片张数</dt><dd>{item.usage.image_count}</dd></div>}
              {owner && item.charge_record_id && <div><dt>费用记录编号</dt><dd><code>{item.charge_record_id}</code></dd></div>}
            </dl>
          </li>
        );
      })}
    </ol>
  );
}
