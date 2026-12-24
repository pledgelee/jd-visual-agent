import { useEffect, useRef, useState } from "react";
import { accountError, type AccountError, type Accounts, type AccountSession, type Member, type Session } from "./api";
import { ActionForm, confirmedPassword, displayDate, ErrorMessage, NewPasswordFields, Panel, PasswordField, value } from "./components";
import { MemberManagement } from "./MemberManagement";
import { ProjectWorkspace } from "../projects/ProjectWorkspace";
import { EventsPanel, eventHref, type EventLocation } from "../events/EventsPanel";

export function Dashboard({ api, identity, onSessionEnded, refreshIdentity, eventLocation }: {
  api: Accounts;
  identity: Session;
  onSessionEnded(message: string): void;
  refreshIdentity(): Promise<void>;
  eventLocation: EventLocation | null;
}) {
  const [members, setMembers] = useState<Member[] | null>(null);
  const [sessions, setSessions] = useState<AccountSession[] | null>(null);
  const [loadError, setLoadError] = useState<AccountError | null>(null);
  const [refreshError, setRefreshError] = useState<AccountError | null>(null);
  const [actionError, setActionError] = useState<AccountError | null>(null);
  const [transferConfirmation, setTransferConfirmation] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const actionRunning = useRef(false);
  const isOwner = identity.user.role === "owner";
  const transfer = identity.pending_transfer;
  const canCancel = transfer && transfer.owner_id === identity.user.id && isOwner;
  const canAccept = transfer && transfer.target_id === identity.user.id && !isOwner;

  useEffect(() => {
    api.sessions().then(setSessions).catch((failure) => setLoadError(accountError(failure)));
  }, [api]);

  const projectOpen = window.location.hash.startsWith("#/projects/");
  useEffect(() => {
    let active = true;
    if (isOwner) api.members().then((result) => {
      if (active) setMembers(result.members);
    }).catch((failure) => { if (active) setLoadError(accountError(failure)); });
    return () => { active = false; };
  }, [api, isOwner, projectOpen]);

  useEffect(() => {
    let refreshing = false;
    async function refresh() {
      if (document.hidden || actionRunning.current || refreshing) return;
      refreshing = true;
      try {
        await refreshIdentity();
        setRefreshError(null);
      } catch (failure) {
        setRefreshError(accountError(failure));
      } finally {
        refreshing = false;
      }
    }
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", refresh);
    const timer = window.setInterval(refresh, 30_000);
    return () => {
      window.removeEventListener("focus", refresh);
      document.removeEventListener("visibilitychange", refresh);
      window.clearInterval(timer);
    };
  }, [refreshIdentity]);

  async function run(action: () => Promise<void>) {
    if (actionRunning.current) return;
    actionRunning.current = true;
    setBusy(true);
    setActionError(null);
    try {
      await action();
    } finally {
      actionRunning.current = false;
      setBusy(false);
    }
  }

  function click(action: () => Promise<void>) {
    void run(action).catch((failure) => setActionError(accountError(failure)));
  }

  async function refreshWorkspace() {
    await refreshIdentity();
    const [currentSessions, currentMembers] = await Promise.all([api.sessions(), isOwner ? api.members() : null]);
    setSessions(currentSessions);
    if (currentMembers) setMembers(currentMembers.members);
    setLoadError(null);
    setRefreshError(null);
  }

  function updateMember(member: Member) {
    setMembers((current) => [...(current ?? []).filter((item) => item.id !== member.id), member]);
  }

  return (
    <>
      <header className="account-topbar">
        <div className="account-topbar-content">
          <span className="account-brand">京东新品视觉智能体</span>
          <div className="account-identity">
            <span>{identity.user.display_name} · {isOwner ? "负责人" : "运营"}</span>
            <button type="button" disabled={busy} onClick={() => click(async () => {
              await api.logout();
              onSessionEnded("已退出登录。");
            })}>退出</button>
          </div>
        </div>
      </header>
      <main className="workspace account-stack">
        <header className="account-header">
          <h1>{identity.store.name}</h1>
          <div className="account-actions">
            <a href="#/tasks">我的任务</a>
            {isOwner && <a href="#/store">店铺全部项目</a>}
            <a href="#/settings">账号设置</a>
            <a href="/generation">生图工作台</a>
            {!eventLocation && isOwner && <a href={eventHref({ view: "audit" })}>操作审计</a>}
            {!eventLocation && isOwner && <a href={eventHref({ view: "system" })}>系统错误</a>}
            {!eventLocation && <button type="button" disabled={busy} onClick={() => click(refreshWorkspace)}>刷新账号状态</button>}
          </div>
        </header>
        <ErrorMessage error={loadError} />
        <ErrorMessage error={refreshError} />
        <ErrorMessage error={actionError} />
        {eventLocation ? <EventsPanel location={eventLocation} role={identity.user.role}
          request={api.eventRequest} reauthenticate={api.reauthenticate} /> :
          window.location.hash !== "#/settings" ?
            <ProjectWorkspace api={api} members={members} owner={isOwner} hash={window.location.hash} /> : <>
        {transfer && (canCancel || canAccept) && (
          <Panel title="负责人移交">
            <p>{canCancel ? "等待目标成员确认负责人移交。" : "请确认是否接受负责人移交。接受后双方都需要重新登录。"}</p>
            {transferConfirmation === transfer.id ? (
              <ActionForm key={transfer.id} label={canCancel ? "确认取消移交" : "接受移交并重新登录"}
                disabled={busy} back={() => setTransferConfirmation(null)} submit={(data) => run(async () => {
                  await api.reauthenticate(value(data, "current_password"));
                  if (canAccept) {
                    await api.acceptTransfer(transfer.id);
                    onSessionEnded("负责人移交已完成，请重新登录。");
                  } else {
                    await api.cancelTransfer(transfer.id);
                    setTransferConfirmation(null);
                    await refreshIdentity();
                  }
                })}>
                <PasswordField />
              </ActionForm>
            ) : <button type="button" disabled={busy} onClick={() => setTransferConfirmation(transfer.id)}>
              {canCancel ? "取消移交" : "接受移交"}
            </button>}
          </Panel>
        )}
        <div className="account-columns">
          <Panel title="登录会话" description="可退出不再使用的设备。">
            {sessions === null ? <p className="account-muted">正在读取会话信息…</p> :
              <ul className="account-list">{sessions.map((item) => <li key={item.id}>
                <p>{item.current ? "本次登录" : "其他会话"}<br /><small>{displayDate(item.last_seen_at)}</small></p>
                {!item.current && <button type="button" className="danger" disabled={busy} onClick={() => click(async () => {
                  await api.revokeSession(item.id);
                  setSessions((current) => current?.filter((session) => session.id !== item.id) ?? null);
                })}>退出会话</button>}
              </li>)}</ul>}
          </Panel>
          <Panel title="个人设置" description="修改密码会结束所有会话，请使用新密码重新登录。">
            <ActionForm label="修改密码" disabled={busy} submit={(data) => run(async () => {
              await api.changePassword(value(data, "current_password"), confirmedPassword(data));
              onSessionEnded("密码已更新，请使用新密码登录。");
            })}>
              <PasswordField />
              <NewPasswordFields />
            </ActionForm>
          </Panel>
          {!isOwner && (
            <Panel title="工作区权限">
              <p>运营仅可访问参与的项目。成员管理仅向负责人开放。</p>
            </Panel>
          )}
        </div>
        {isOwner && <MemberManagement api={api} members={members} identity={identity} updateMember={updateMember}
          refreshIdentity={refreshIdentity} busy={busy} run={run} />}
        </>}
      </main>
    </>
  );
}
