import { useEffect, useRef, useState } from "react";
import type { AccountError, Member } from "../accounts/api";
import { displayDate } from "../accounts/components";
import type { Project } from "./ProjectWorkspace";
import "./work.css";

export const kinds: Record<string,string> = {
  project_review:"项目资料复核", operator_review:"素材初审", reshoot:"补拍指派", revision:"修改指派",
};
const operations: Record<string,string> = {
  approve:"批准复核", reject:"拒绝", withdraw:"撤回", start:"开始处理", complete:"标记完成",
};
const history: Record<string,string> = {
  submit:"提交", approve:"批准", reject:"拒绝", withdraw:"撤回", start:"开始处理",
  complete:"完成", reassign:"转交", supersede:"已被替换", cancel:"取消",
};
const labels: Record<string,string> = {
  name:"项目名称", category:"商品类目", specification:"主推规格", mime:"格式", byte_size:"文件大小",
};
type Event = { id:string; action:string; actor:string; created_at:string; reason:string; audit_id:number };
export type WorkItem = {
  id:string; kind:string; status:string; reason:string; impact:string; snapshot:Record<string,string>;
  target_id:string; target_type:string; target_version:number; target_digest:string;
  submitter:string; assignee:string; allowed_actions:string[]; events:Event[];
};
type Props = {
  project: Project & { work_items:WorkItem[]; members:Pick<Member,"id"|"display_name"|"role"|"status">[] };
  focus:string | null; disabled:boolean; error:AccountError | null;
  send:(path:string, data:object) => Promise<void>;
};
const pending = (item:WorkItem) => ["open","in_progress"].includes(item.status);

function WorkCard({ item, selected, disabled, send }: Pick<Props,"disabled"|"send"> & {
  item:WorkItem; selected:boolean;
}) {
  const [note,setNote] = useState("");
  const card = useRef<HTMLElement>(null);
  useEffect(() => {
    if (selected) card.current?.scrollIntoView({block:"center"});
  },[selected]);
  const open = pending(item);
  return <article className={"work-card" + (selected ? " selected" : "")} ref={card}>
    <header>
      <strong>{kinds[item.kind] || item.kind} · 版本 {item.target_version}</strong>
      <span>{open ? (item.status === "open" ? "待处理" : "处理中") : history[item.events.at(-1)!.action]}</span>
    </header>
    <small>{item.submitter} 提交 · {item.assignee} 处理</small>
    {item.reason && <p>{item.reason}</p>}
    {item.target_type === "asset"
      ? <a href={"/api/assets/"+item.target_id} target="_blank" rel="noreferrer">查看初审素材</a>
      : <p>{["name","category","specification"].map(k=>item.snapshot[k] || "未填写").join(" · ")}</p>}
    <p className="work-impact">{item.impact}</p>
    {!!item.allowed_actions.length && <div className="account-actions">
      <input aria-label="处理意见" placeholder="处理意见，拒绝时必填" maxLength={2000}
        value={note} disabled={disabled} onChange={e=>setNote(e.target.value)} />
      {item.allowed_actions.map(action=><button key={action}
        className={action==="approve" ? "primary" : action==="reject" ? "danger" : ""}
        disabled={disabled || (action==="reject" && !note.trim())}
        onClick={()=>void send("/"+item.id+"/actions",{action,reason:note})}>
        {action==="approve" && item.kind==="operator_review" ? "采纳初审" : operations[action]}
      </button>)}
    </div>}
    {!open && item.events.at(-1)?.reason && <p>处理意见 · {item.events.at(-1)?.reason}</p>}
    <details><summary>来源与处理记录 · {item.events.length}</summary>
      <small>目标 {item.target_id} · 摘要 {item.target_digest}</small>
      {item.events.map(e=><p key={e.id}>{displayDate(e.created_at)} · {e.actor} {history[e.action]}
        {e.reason && " · "+e.reason} <small>审计 #{e.audit_id}</small></p>)}
    </details>
  </article>;
}

export function WorkPanel({ project:p, focus, disabled, error, send }:Props) {
  const [kind,setKind] = useState("project_review");
  const [assignee,setAssignee] = useState(p.owner_id);
  const [reason,setReason] = useState("");
  // Preserve a retry key when the write succeeded but its response was lost.
  const requests = useRef(new Map<string,string>());
  const submit = (path:string, body:object) => {
    const fingerprint = JSON.stringify([path,body]);
    const key = requests.current.get(fingerprint) ?? crypto.randomUUID();
    requests.current.set(fingerprint,key);
    return send(path,{...body,idempotency_key:key});
  };
  useEffect(()=>{
    requests.current.clear();
    setReason("");
  },[p]);
  const review = kind==="project_review";
  const active = p.work_items.filter(pending);
  const done = p.work_items.filter(item=>!pending(item));
  const blocked = active.some(item=>item.kind===kind) || (review && !!p.reviewed_version);
  const card = (item:WorkItem) => <WorkCard key={item.id} selected={item.id===focus} item={item}
    disabled={disabled || error?.code==="target_changed"} send={submit} />;
  return <section className="work-panel" aria-label="审批与指派">
    <header><h3>审批与指派</h3><small>资料版本 {p.brief_version}{p.reviewed_version && " · 资料已复核"}</small></header>
    {error?.code==="target_changed" && <div className="work-conflict">
      {Object.entries(error.differences || {}).map(([key,value])=>
        <p key={key}>{labels[key] || key}已变更为{String(value || "空")}</p>)}
      <button onClick={()=>location.reload()}>刷新并核对新版本</button>
    </div>}
    {active.map(card)}
    {!p.archived_at && <form className="account-actions" onSubmit={e=>{
      e.preventDefault();
      void submit("",{kind,target_id:p.id,target_version:p.brief_version,reason,
        ...(review ? {} : {assignee_id:assignee})});
    }}>
      <select aria-label="待办类型" value={kind} onChange={e=>setKind(e.target.value)}>
        {["project_review","reshoot","revision"].map(k=><option key={k} value={k}>{kinds[k]}</option>)}
      </select>
      {!review && <select aria-label="指派给" value={assignee} onChange={e=>setAssignee(e.target.value)}>
        <option value={p.owner_id}>{p.owner_name} · 负责人</option>
        {p.members.filter(m=>m.role==="operator" && m.status==="active").map(m=>
          <option value={m.id} key={m.id}>{m.display_name}</option>)}
      </select>}
      <input aria-label="待办说明" value={reason} maxLength={2000} placeholder={review ? "复核说明（选填）" : "填写具体任务"}
        onChange={e=>setReason(e.target.value)} />
      <button disabled={disabled || blocked || (!review && !reason.trim())}>提交待办</button>
    </form>}
    {done.length>0 && <details open={done.some(i=>i.id===focus) || undefined}>
      <summary>待办历史 · {done.length}</summary>{done.map(card)}
    </details>}
  </section>;
}
