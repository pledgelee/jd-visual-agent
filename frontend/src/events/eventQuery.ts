export type EventTarget = { view: "audit" } | { view: "system" } |
  { view: "project"; id: string } | { view: "job"; id: string };

export type EventLocation = EventTarget & { requestId?: string };
export type EventRequest = <T>(path: string, body?: object) => Promise<T>;

const identifier = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

export function eventHref(location: EventLocation): string {
  const { view, requestId } = location;
  const path = view === "audit" ? "/events/audit" : view === "system" ? "/events/system-errors" :
    view === "project" ? `/projects/${encodeURIComponent(location.id)}/timeline` :
      `/jobs/${encodeURIComponent(location.id)}/events`;
  return `#${path}${requestId ? `?request_id=${encodeURIComponent(requestId)}` : ""}`;
}

export function parseEventLocation(hash: string): EventLocation | null {
  const [path, query] = hash.replace(/^#/, "").split("?", 2);
  const requestId = new URLSearchParams(query).get("request_id") || undefined;
  if (path === "/events/audit") return { view: "audit", requestId };
  if (path === "/events/system-errors") return { view: "system", requestId };
  const project = /^\/projects\/([^/]+)\/timeline$/.exec(path);
  if (project && identifier.test(project[1])) return { view: "project", id: project[1], requestId };
  const job = /^\/jobs\/([^/]+)\/events$/.exec(path);
  if (job && identifier.test(job[1])) return { view: "job", id: job[1], requestId };
  return null;
}

export const titles = { audit: "操作审计", system: "系统错误", project: "项目时间线", job: "任务事件" };

export const objectNames = {
  store: "店铺", user: "成员", invitation: "邀请", project: "项目", approval: "审批",
  work_item: "待办",
  asset_version: "素材版本", job: "任务", budget_authorization: "额度授权",
  charge_record: "费用记录", internal_export: "内部导出",
};

export type EventItem = {
  id: number;
  kind: "audit" | "job" | "system_error";
  occurred_at: string;
  request_id: string;
  project_id: string | null;
  actor_id: string | null;
  object_type: string | null;
  object_id: string | null;
  object_version: number | null;
  action: string;
  result: string;
  error_code: string | null;
  attempt_no: number | null;
  charge_record_id?: string | null;
  usage: { input_tokens?: number; output_tokens?: number; image_count?: number };
};

export type EventPage = { items: EventItem[]; next_before_id: number | null };
export type EventAttachment = EventPage & { export_id: string; request_id: string };

type FilterName = "request_id" | "project_id" | "object_type" | "object_id" | "error_code" |
  "from_time" | "until_time";
export type Filters = Partial<Record<FilterName, string>>;
export const pageSize = 25;

export function queryPath(location: EventLocation, filters: Filters, cursor: number | undefined): string {
  const { view } = location;
  const path = view === "audit" ? "/audit-events" : view === "system" ? "/system/errors" : eventHref(location).slice(1).split("?")[0];
  const query = new URLSearchParams(filters);
  query.set("limit", String(pageSize));
  if (cursor !== undefined) query.set("before_id", String(cursor));
  return `/api${path}?${query}`;
}

export function readFilters(data: FormData): Filters {
  const filters: Filters = {};
  const names: FilterName[] = ["request_id", "project_id", "object_type", "object_id", "error_code", "from_time", "until_time"];
  for (const name of names) {
    const entry = data.get(name);
    if (typeof entry !== "string" || !entry.trim()) continue;
    const value = entry.trim();
    if (name === "from_time" || name === "until_time") {
      const date = new Date(value);
      if (!Number.isFinite(date.getTime())) throw new Error("请输入有效的起止时间。");
      filters[name] = date.toISOString();
    } else {
      filters[name] = value;
    }
  }
  if (filters.from_time && filters.until_time && filters.from_time >= filters.until_time) {
    throw new Error("结束时间必须晚于开始时间。");
  }
  return filters;
}

export function exportBody(location: Exclude<EventTarget, { view: "project" }>, filters: Filters, cursor: number | undefined) {
  const kind = location.view === "system" ? "system_error" : location.view;
  return {
    ...filters, kind, limit: pageSize, before_id: cursor,
    ...(location.view === "job" ? { object_type: "job", object_id: location.id } : {}),
  };
}
