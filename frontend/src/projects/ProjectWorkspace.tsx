import { useEffect, useState } from "react";
import { ArrowLeft, ArrowRight, ChevronLeft, ChevronRight, Plus, Search } from "lucide-react";
import { accountError, type Accounts, type Member } from "../accounts/api";
import { displayDate } from "../accounts/components";
import { ProjectEditor } from "./ProjectEditor";
import "./workspace.css";

export const stages: Record<string,string> = {
  input: "资料输入", shoot: "补拍指导", facts: "商品事实", creative: "创意样稿",
  batch: "批量制作", review: "质量审核", delivery: "素材交付",
};
const views = { all: "全部", todo: "待我处理", in_progress: "进行中", history: "历史" };
export type Project = {
  id: string; name: string; category: string; specification: string; version: number;
  stage: string; status: string; updated_at: string; archived_at: string | null; next_action: string;
  pending_count: number; todo_count: number; owner_name: string; assignee: string | null;
  owner_id: string; brief_version: number; reviewed_version: number | null; work_item_id: string | null;
  allowed_actions: string[]; blockers: { reason: string }[];
};
type Page = { counts: Record<string,number>; projects: Project[]; total: number; page: number;
  page_size: number; allowed_actions: string[] };
type Props = { api: Accounts; members: Member[] | null; owner: boolean; hash: string };

export function ProjectWorkspace({ api, members, owner, hash }: Props) {
  const [route, search = ""] = hash.split("?");
  const id = /^#\/projects\/(new|[0-9a-f-]{36})$/.exec(route)?.[1];
  const store = owner && (route === "#/store" || new URLSearchParams(search).get("scope") === "store");
  const list = store ? "#/store" : "#/tasks";
  const url = new URLSearchParams(search);
  const focus = url.get("work");
  url.delete("work");
  url.delete("scope");
  const back = list + (url.size ? "?" + url : "");
  if (store) url.set("scope", "store");
  const suffix = url.size ? "?" + url : "";
  return <section className="projects">
    {id ? <>
      <a className="project-back" href={back}><ArrowLeft />返回{store ? "店铺全部项目" : "我的任务"}</a>
      <ProjectEditor key={id} api={api} id={id} members={members} suffix={suffix} focus={focus} />
    </> : <TaskList key={hash} api={api} members={members} store={store} list={list} search={search} suffix={suffix} />}
  </section>;
}

function TaskList({ api, members, store, list, search, suffix }: Pick<Props,"api"|"members"> &
  { store: boolean; list: string; search: string; suffix: string }) {
  const [result, setResult] = useState<Page>();
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  const query = new URLSearchParams(search);
  const view = query.get("view") || "all";
  useEffect(() => {
    let active = true;
    const params = new URLSearchParams(search);
    params.set("page_size", "12");
    api.projectRequest<Page>((store ? "/api/projects?" : "/api/me/tasks?") + params)
      .then(page => { if (active) setResult(page); })
      .catch(err => { if (active) setError(accountError(err).message); });
    return () => { active = false; };
  }, [api, store, search, retry]);

  function filter(values: Record<string,string>) {
    const next = new URLSearchParams(search);
    next.delete("page");
    Object.entries(values).forEach(([key,value]) => value ? next.set(key,value) : next.delete(key));
    const href = list + "?" + next;
    if (location.hash === href) setRetry(n => n+1);
    else location.hash = href;
  }
  return <>
    <div className="project-title">
      <h2>{store ? "店铺全部项目" : "我的任务"}</h2>
      {result?.allowed_actions.includes("project.create") &&
        <a className="create-link" href={"#/projects/new" + suffix}><Plus />新建项目</a>}
    </div>
    <nav className="task-tabs" aria-label="项目状态">
      {Object.entries(views).map(([key,label]) => <button key={key} aria-current={key === view ? "page" : undefined}
        onClick={() => filter({ view:key })}>{label} <b>{result?.counts[key] ?? "…"}</b></button>)}
    </nav>
    <form className="task-filter" onSubmit={event => {
      event.preventDefault();
      const data = new FormData(event.currentTarget);
      filter({ q: String(data.get("q")).trim(), stage: String(data.get("stage")), member_id: String(data.get("member_id") || "") });
    }}>
      <input name="q" aria-label="搜索项目" placeholder="搜索名称、类目或规格" defaultValue={query.get("q") || ""} maxLength={200}/>
      <select name="stage" aria-label="阶段筛选" defaultValue={query.get("stage") || ""}>
        <option value="">全部阶段</option>
        {Object.entries(stages).map(([key,label]) => <option value={key} key={key}>{label}</option>)}
      </select>
      {members && <select name="member_id" aria-label="成员筛选" defaultValue={query.get("member_id") || ""}>
        <option value="">全部成员</option>
        {members.map(m => <option key={m.id} value={m.id}>{m.display_name} · {m.username}</option>)}
      </select>}
      <button><Search/>搜索</button><a href={list}>重置</a>
    </form>
    {error ? <p role="alert">{error} <button onClick={() => { setError(""); setRetry(n => n+1); }}>重新加载</button></p> :
      !result ? <p role="status">正在读取项目…</p> : <>
        <div className="project-rows">
          {result.projects.map(p => <a key={p.id} className="project-row" href={"#/projects/" + p.id + suffix +
            (p.work_item_id ? (suffix ? "&" : "?") + "work=" + p.work_item_id : "")}>
            <span><strong>{p.name}</strong><small>{[p.category, p.specification].filter(Boolean).join(" · ") || "待完善资料"}</small></span>
            <span>{stages[p.stage]}<small>{p.next_action}</small></span>
            <span>{p.assignee || "暂无处理人"}<small>待办 {p.pending_count} · 我的 {p.todo_count}</small></span>
            <span>{p.archived_at ? "回看历史" : "继续项目"}<small>{displayDate(p.updated_at)}</small></span><ArrowRight/>
          </a>)}
          {!result.projects.length && <p className="empty-projects">此视图暂无项目</p>}
        </div>
        <div className="task-pages">共 {result.total} 个项目
          <button aria-label="上一页" title="上一页" disabled={result.page <= 1} onClick={() => filter({page:String(result.page-1)})}><ChevronLeft/></button>
          {result.page} / {Math.max(1, Math.ceil(result.total/result.page_size))}
          <button aria-label="下一页" title="下一页" disabled={result.page*result.page_size >= result.total} onClick={() => filter({page:String(result.page+1)})}><ChevronRight/></button>
        </div>
      </>}
  </>;
}
