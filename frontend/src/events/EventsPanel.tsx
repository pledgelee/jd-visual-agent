import { useEffect, useId, useRef, useState, type FormEvent } from "react";
import { accountError, AccountError } from "../accounts/api";
import { ErrorMessage, PasswordField } from "../accounts/components";
import { EventRecords } from "./EventRecords";
import {
  eventHref, exportBody, objectNames, queryPath, readFilters, titles,
  type EventAttachment, type EventLocation, type EventPage, type EventRequest, type Filters,
} from "./eventQuery";
import "./events.css";

export { eventHref, parseEventLocation } from "./eventQuery";
export type { EventLocation, EventRequest } from "./eventQuery";

type EventsPanelProps = {
  location: EventLocation;
  role: "owner" | "operator";
  request: EventRequest;
  reauthenticate(password: string): Promise<void>;
};

type Selection = { filters: Filters; cursors: (number | undefined)[] };
type Loaded = { selection: Selection } & ({ page: EventPage } | { error: AccountError });

export function EventsPanel(props: EventsPanelProps) {
  const { location, role } = props;
  return <EventView key={`${role}:${eventHref(location)}`} {...props} />;
}

const firstPage = (filters: Filters): Selection => ({ filters, cursors: [undefined] });
const exportPath = "/api/internal/event-exports";

function saveAttachment(attachment: EventAttachment) {
  const url = URL.createObjectURL(new Blob([JSON.stringify(attachment)], { type: "application/json" }));
  const link = document.createElement("a");
  link.href = url;
  link.download = "events.json";
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function EventView({ role, location, request, reauthenticate }: EventsPanelProps) {
  const titleId = useId();
  const objectTypeId = useId();
  const owner = role === "owner";
  const admin = location.view === "audit" || location.view === "system";
  const permitted = owner || !admin;
  const [selection, setSelection] = useState(() => firstPage(
    location.requestId ? { request_id: location.requestId } : {},
  ));
  const [loaded, setLoaded] = useState<Loaded>();
  const [filterError, setFilterError] = useState<AccountError | null>(null);
  const [formVersion, setFormVersion] = useState(0);
  const [exporting, setExporting] = useState(false);
  const [challenge, setChallenge] = useState<AccountError | null>(null);
  const [exportError, setExportError] = useState<AccountError | null>(null);
  const [exportRequest, setExportRequest] = useState<string>();
  const active = useRef(false);
  const exportInProgress = useRef(false);
  const cursor = selection.cursors.at(-1);
  const path = queryPath(location, selection.filters, cursor);
  const current = loaded?.selection === selection ? loaded : undefined;
  const page = current && "page" in current ? current.page : null;
  const queryError = current && "error" in current ? current.error : null;

  useEffect(() => {
    active.current = true;
    return () => { active.current = false; };
  }, []);

  useEffect(() => {
    if (!permitted) return;
    let ignore = false;
    request<EventPage>(path).then((page) => {
      if (!ignore) setLoaded({ selection, page });
    }).catch((failure) => {
      if (!ignore) setLoaded({ selection, error: accountError(failure) });
    });
    return () => { ignore = true; };
  }, [path, permitted, request, selection]);

  function changeSelection(next: Selection) {
    setSelection(next);
    setFilterError(null);
    setChallenge(null);
    setExportError(null);
    setExportRequest(undefined);
  }

  function applyFilters(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    try {
      changeSelection(firstPage(readFilters(new FormData(event.currentTarget))));
    } catch (error) {
      setFilterError(new AccountError(error instanceof Error ? error.message : "筛选条件无效。"));
    }
  }

  async function download(password?: string) {
    if (!owner || location.view === "project" || !page || exportInProgress.current) return;
    exportInProgress.current = true;
    setExporting(true);
    setExportError(null);
    setExportRequest(undefined);
    try {
      if (password !== undefined) await reauthenticate(password);
      if (!active.current) return;
      const attachment = await request<EventAttachment>(exportPath, exportBody(location, selection.filters, cursor));
      if (!active.current) return;
      saveAttachment(attachment);
      setChallenge(null);
      setExportRequest(attachment.request_id);
    } catch (failure) {
      if (!active.current) return;
      const error = accountError(failure);
      if (error.code === "reauthentication_required") setChallenge(error);
      else setExportError(error);
    } finally {
      exportInProgress.current = false;
      if (active.current) setExporting(false);
    }
  }

  function confirmExport(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const password = new FormData(form).get("current_password");
    form.reset();
    if (typeof password === "string" && password) void download(password);
  }

  return (
    <section className="events-panel account-panel account-stack" aria-labelledby={titleId}>
      <header className="events-heading">
        <div>
          <h2 id={titleId}>{titles[location.view]}</h2>
          {"id" in location && <p className="account-muted"><code>{location.id}</code></p>}
        </div>
        {owner && <nav className="events-nav" aria-label="店铺日志">
          {(["audit", "system"] as const).map((view) => (
            <a key={view} href={eventHref({ view, requestId: selection.filters.request_id })}
              aria-current={location.view === view ? "page" : undefined}>{titles[view]}</a>
          ))}
        </nav>}
      </header>
      {permitted ? <>
        <form key={formVersion} onSubmit={applyFilters}>
          <fieldset className="account-fields event-filters" aria-label="筛选事件" disabled={exporting}>
            <label>请求编号<input name="request_id" defaultValue={formVersion === 0 ? location.requestId : undefined} /></label>
            {admin && <label>项目编号<input name="project_id" /></label>}
            {location.view !== "job" && <>
              <label><span id={objectTypeId}>对象类型</span><select name="object_type" aria-labelledby={objectTypeId} defaultValue="">
                <option value="">全部</option>
                {Object.entries(objectNames).map(([code, name]) => <option key={code} value={code}>{name}</option>)}
              </select></label>
              <label>对象编号<input name="object_id" /></label>
            </>}
            <label>错误码<input name="error_code" placeholder="provider_timeout" /></label>
            <label>开始时间<input name="from_time" type="datetime-local" /></label>
            <label>结束时间（不含）<input name="until_time" type="datetime-local" /></label>
            <div className="account-actions">
              <button type="submit" className="primary">查询</button>
              <button type="button" onClick={() => {
                setFormVersion((version) => version + 1);
                changeSelection(firstPage({}));
              }}>清空筛选</button>
            </div>
          </fieldset>
        </form>
        <ErrorMessage error={filterError} />
        <div className="event-results" aria-busy={!current}>
          {!current && <p className="account-feedback" role="status">正在读取事件…</p>}
          {queryError && <div className="account-stack">
            <ErrorMessage error={queryError} />
            <button type="button" onClick={() => changeSelection({ ...selection })}>重试查询</button>
          </div>}
          {page && <>
            <div className="event-page-controls">
              <p className="account-muted" role="status">第 {selection.cursors.length} 页 · {page.items.length} 条记录</p>
              <div className="account-actions" aria-label="事件分页">
                <button type="button" disabled={exporting || selection.cursors.length === 1}
                  onClick={() => changeSelection({ ...selection, cursors: selection.cursors.slice(0, -1) })}>上一页</button>
                <button type="button" disabled={exporting || page.next_before_id === null}
                  onClick={() => changeSelection({ ...selection, cursors: [...selection.cursors, page.next_before_id!] })}>下一页</button>
                {owner && location.view !== "project" &&
                  <button type="button" disabled={exporting || challenge !== null || page.items.length === 0}
                    onClick={() => void download()}>导出本页 JSON</button>}
              </div>
            </div>
            {challenge && <form className="event-confirm account-stack" method="post" onSubmit={confirmExport} aria-busy={exporting}>
              <ErrorMessage error={challenge} />
              <fieldset className="account-fields" disabled={exporting}>
                <PasswordField />
                <div className="account-actions">
                  <button type="submit" className="primary">{exporting ? "正在导出…" : "验证并导出"}</button>
                  <button type="button" onClick={() => { setChallenge(null); setExportError(null); }}>取消</button>
                </div>
              </fieldset>
            </form>}
            <ErrorMessage error={exportError} />
            {exporting && !challenge && <p className="account-feedback" role="status">正在导出…</p>}
            {exportRequest && <p className="account-feedback" role="status">下载已发起。请求编号 {exportRequest}</p>}
            {page.items.length === 0 ? <p className="account-muted">没有符合条件的事件。</p> :
              <EventRecords items={page.items} location={location} requestId={selection.filters.request_id} owner={owner} />}
          </>}
        </div>
      </> : <p className="account-feedback error" role="alert">仅负责人可查看{titles[location.view]}。</p>}
    </section>
  );
}
