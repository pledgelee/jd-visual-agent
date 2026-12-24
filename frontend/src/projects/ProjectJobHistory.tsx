import { useEffect, useState } from "react";
import { accountError, type AccountError, type Accounts } from "../accounts/api";
import { displayDate, ErrorMessage } from "../accounts/components";
import { eventHref } from "../events/eventQuery";

type Job = {
  id: string;
  status: string;
  created_at: string;
  has_events: boolean;
  can_recover: boolean;
  allowed_actions: string[];
  assets: { id: string; url: string; mime: string; allowed_actions: string[] }[];
};
type Page = { jobs: Job[]; has_more: boolean };
const statusNames: Record<string, string> = {
  queued: "排队中", running: "执行中", waiting: "等待上游", succeeded: "已完成",
  failed: "失败", uncertain: "待核对", save_failed: "保存待恢复", cancelled: "已取消",
};

export function ProjectJobHistory({ api, projectId, onDenied }: {
  api: Accounts; projectId: string; onDenied: (error: AccountError) => void;
}) {
  const [page, setPage] = useState(1);
  const [result, setResult] = useState<Page>();
  const [busy, setBusy] = useState(true);
  const [error, setError] = useState<AccountError | null>(null);
  const [notice, setNotice] = useState("");

  async function load(next: number, recoverId?: string) {
    setBusy(true);
    setError(null);
    setNotice("");
    try {
      if (recoverId) {
        await api.projectRequest("/api/jobs/" + encodeURIComponent(recoverId) + "/recover", {});
        setNotice("已请求恢复原任务。稍后刷新任务查看结果。");
      }
      const data = await api.projectRequest<Page>("/api/projects/" + projectId + "/jobs?page=" + next);
      setPage(next);
      setResult(data);
    } catch (failure) {
      const err = accountError(failure);
      if (err.code === "http_403") onDenied(err);
      else setError(err);
      setResult(undefined);
    } finally {
      setBusy(false);
    }
  }

  // ProjectEditor is keyed by project ID. A fresh mount always reads the first page.
  useEffect(() => { void load(1); }, [api, projectId]);

  return <section className="account-panel" aria-label="生成任务记录" aria-busy={busy}>
    <div className="project-title">
      <h3>生成任务记录</h3>
      <button disabled={busy} onClick={() => void load(page)}>刷新任务</button>
    </div>
    <ErrorMessage error={error} />
    {notice && <p className="account-feedback" role="status">{notice}</p>}
    {busy && <p role="status">正在读取任务…</p>}
    {result && !result.jobs.length && <p className="account-muted">此项目没有生成任务</p>}
    <ul className="account-list">
      {result?.jobs.map(job => <li key={job.id}>
        <div>
          <strong>{statusNames[job.status] ?? job.status}</strong> · <small>{displayDate(job.created_at)}</small>
          <p><small>任务编号 {job.id}</small></p>
        </div>
        <div className="account-actions">
          {job.has_events && job.allowed_actions.includes("job.read") &&
            <a href={eventHref({ view: "job", id: job.id })}>任务事件</a>}
          {job.can_recover && job.allowed_actions.includes("job.recover") &&
            <button disabled={busy} onClick={() => void load(page, job.id)}>恢复保存已有结果</button>}
          {job.assets.map((asset, i) => <div key={asset.id} className="account-actions">
            {asset.allowed_actions.includes("asset.read") && asset.mime.startsWith("image/") &&
              <img src={asset.url + "?preview=1"} loading="lazy" width="64" height="64"
                style={{ objectFit: "contain", border: "1px solid var(--border)" }} alt={"生成结果 " + (i + 1)} />}
            {asset.allowed_actions.includes("asset.download") &&
              <a href={asset.url + "?download=true"} download>
                {asset.mime.startsWith("video/") ? "下载视频" : "下载原图"}{job.assets.length > 1 && " " + (i + 1)}
              </a>}
          </div>)}
        </div>
      </li>)}
    </ul>
    {result && (page > 1 || result.has_more) && <div className="task-pages">
      <button disabled={busy || page === 1} onClick={() => void load(page - 1)}>上一页</button>
      第 {page} 页
      <button disabled={busy || !result.has_more} onClick={() => void load(page + 1)}>下一页</button>
    </div>}
  </section>;
}
