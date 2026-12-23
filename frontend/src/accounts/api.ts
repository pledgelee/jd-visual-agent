export type Role = "owner" | "operator";

export type User = {
  id: string;
  username: string;
  display_name: string;
  role: Role;
  status: "invited" | "active" | "disabled";
};

export type Session = {
  user: User;
  store?: { id?: string; name?: string };
  csrf_token?: string;
  pending_transfer?: unknown;
};

export type Member = User & { version: number; pending_tasks?: number; created_at?: string };
export type AccountSession = { id: string; current: boolean; created_at: string; last_seen_at: string; expires_at: string };

export class AccountError extends Error {
  readonly code: string;
  readonly requestId?: string;
  readonly blockers: string[];

  constructor(message: string, code = "request_failed", requestId?: string, blockers: string[] = []) {
    super(message);
    this.name = "AccountError";
    this.code = code;
    this.requestId = requestId;
    this.blockers = blockers;
  }
}

type ErrorPayload = { code?: string; message?: string; detail?: string; request_id?: string; blockers?: Array<{ reason?: string } | string> };

export function accountError(failure: unknown): AccountError {
  if (failure instanceof AccountError) return failure;
  return new AccountError(failure instanceof Error ? failure.message : "请求失败，请稍后重试。");
}

function readError(payload: ErrorPayload, status: number): AccountError {
  const blockers = (payload.blockers ?? []).map((blocker) => typeof blocker === "string" ? blocker : blocker.reason ?? "存在待处理事项");
  return new AccountError(payload.message ?? payload.detail ?? `请求失败（${status}）`, payload.code ?? `http_${status}`, payload.request_id, blockers);
}

export interface Accounts {
  setup(input: { setup_code: string; store_name: string; username: string; display_name: string; password: string }): Promise<void>;
  bootstrap(): Promise<{ initialized: boolean }>;
  login(username: string, password: string): Promise<Session>;
  session(): Promise<Session>;
  logout(): Promise<void>;
  sessions(): Promise<AccountSession[]>;
  revokeSession(id: string): Promise<void>;
  reauthenticate(password: string): Promise<void>;
  acceptInvitation(token: string, password: string): Promise<void>;
  changePassword(currentPassword: string, newPassword: string): Promise<void>;
  resetPassword(token: string, newPassword: string): Promise<{ reset_token?: string }>;
  members(): Promise<Member[]>;
  addMember(username: string, displayName: string): Promise<{ member: Member; invitation_token?: string }>;
  issueMemberToken(memberId: string, reset: boolean): Promise<{ member: Member; one_time_token: string }>;
  revokeMemberToken(memberId: string, reset: boolean): Promise<void>;
  memberImpact(memberId: string): Promise<{ assignments: Array<{ id: string; kind: string }> }>;
  reassignMember(memberId: string, targetId: string): Promise<Member>;
  disableMember(id: string): Promise<void>;
  enableMember(id: string): Promise<void>;
  transferOwner(id: string): Promise<void>;
  acceptTransfer(id: string): Promise<void>;
  cancelTransfer(id: string): Promise<void>;
}

export function createAccounts(mockOnly = import.meta.env.DEV && import.meta.env.VITE_ACCOUNT_MOCK === "true"): Accounts {
  if (mockOnly) {
    // This branch cannot issue HTTP requests and is disabled in production builds.
    return mockAccountsFactory();
  }
  let csrfToken = "";
  const request = async (path: string, init: RequestInit = {}): Promise<any> => {
    const headers = new Headers(init.headers);
    if (init.body && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
    if (csrfToken && init.method && init.method !== "GET") headers.set("X-JD-Session", csrfToken);
    const response = await fetch(path, { ...init, headers, credentials: "include" });
    let payload: any = {};
    try { payload = await response.json(); } catch { /* empty response */ }
    if (typeof payload?.csrf_token === "string") csrfToken = payload.csrf_token;
    if (!response.ok) throw readError(payload, response.status);
    return payload;
  };

  return {
    async setup(input) { await request("/api/setup", { method: "POST", body: JSON.stringify(input) }); },
    async bootstrap() {
      const result = await request("/api/setup");
      return { initialized: Boolean(result.initialized) };
    },
    async login(username, password) {
      return await request("/api/auth/login", { method: "POST", body: JSON.stringify({ username, password }) }) as Session;
    },
    async session() { return await request("/api/auth/session") as Session; },
    async logout() { await request("/api/auth/logout", { method: "POST" }); csrfToken = ""; },
    async sessions() {
      const result = await request("/api/auth/sessions");
      return result.sessions as AccountSession[];
    },
    async revokeSession(id) {
      await request("/api/auth/sessions/" + encodeURIComponent(id) + "/revoke", { method: "POST", body: "{}" });
    },
    async reauthenticate(password) {
      await request("/api/auth/reauthenticate", { method: "POST", body: JSON.stringify({ password }) });
    },
    async acceptInvitation(token, password) {
      await request("/api/invitations/accept", { method: "POST", body: JSON.stringify({ token, password }) });
    },
    async changePassword(currentPassword, newPassword) {
      await request("/api/auth/change-password", { method: "POST", body: JSON.stringify({ current_password: currentPassword, password: newPassword }) });
    },
    async resetPassword(token, newPassword) {
      await request("/api/auth/reset-password", { method: "POST", body: JSON.stringify({ token, password: newPassword }) });
      return {};
    },
    async members() {
      const result = await request("/api/members");
      return (result.items ?? result.members ?? result) as Member[];
    },
    async addMember(username, displayName) {
      return await request("/api/members", {
        method: "POST", body: JSON.stringify({ username, display_name: displayName }),
      }) as { member: Member; invitation_token?: string };
    },
    async issueMemberToken(memberId, reset) {
      const member = (await this.members()).find((item) => item.id === memberId);
      if (!member) throw new AccountError("成员不存在。", "member_not_found");
      const one_time_token = Array.from(crypto.getRandomValues(new Uint8Array(32)),
        (byte) => byte.toString(16).padStart(2, "0")).join("");
      const action = reset ? "reset-password" : "invite";
      await request("/api/members/" + encodeURIComponent(memberId) + "/" + action, {
        method: "POST", body: JSON.stringify({ expected_version: member.version, token: one_time_token }),
      });
      return { member, one_time_token };
    },
    async revokeMemberToken(memberId, reset) {
      const member = (await this.members()).find((item) => item.id === memberId);
      if (!member) throw new AccountError("成员不存在。", "member_not_found");
      const action = reset ? "revoke-reset" : "revoke-invitation";
      await request("/api/members/" + encodeURIComponent(memberId) + "/" + action, {
        method: "POST", body: JSON.stringify({ expected_version: member.version }),
      });
    },
    async memberImpact(memberId) {
      return await request("/api/members/" + encodeURIComponent(memberId) + "/impact") as
        { assignments: Array<{ id: string; kind: string }> };
    },
    async reassignMember(memberId, targetId) {
      const member = (await this.members()).find((item) => item.id === memberId);
      if (!member) throw new AccountError("成员不存在。", "member_not_found");
      const result = await request("/api/members/" + encodeURIComponent(memberId) + "/reassign", {
        method: "POST", body: JSON.stringify({ expected_version: member.version, target_id: targetId }),
      });
      return result.member as Member;
    },
    async disableMember(id) {
      const member = (await this.members()).find((item) => item.id === id);
      if (!member) throw new AccountError("成员不存在。", "member_not_found");
      await request("/api/members/" + encodeURIComponent(id) + "/disable", {
        method: "POST", body: JSON.stringify({ expected_version: member.version }),
      });
    },
    async enableMember(id) {
      const member = (await this.members()).find((item) => item.id === id);
      if (!member) throw new AccountError("成员不存在。", "member_not_found");
      await request("/api/members/" + encodeURIComponent(id) + "/enable", {
        method: "POST", body: JSON.stringify({ expected_version: member.version }),
      });
    },
    async transferOwner(id) {
      const member = (await this.members()).find((item) => item.id === id);
      if (!member) throw new AccountError("成员不存在。", "member_not_found");
      const password = window.prompt("请重新输入当前密码以确认负责人移交");
      if (password === null) return;
      await this.reauthenticate(password);
      const response = await request("/api/owner-transfers", {
        method: "POST", body: JSON.stringify({ target_id: id, expected_version: member.version }),
      });
      return response.transfer;
    },
    async acceptTransfer(id) {
      const password = window.prompt("请重新输入密码以接受负责人移交");
      if (password === null) return;
      await this.reauthenticate(password);
      await request(`/api/owner-transfers/${encodeURIComponent(id)}/accept`, { method: "POST", body: JSON.stringify({}) });
    },
    async cancelTransfer(id) {
      const password = window.prompt("请重新输入密码以撤销负责人移交");
      if (password === null) return;
      await this.reauthenticate(password);
      await request("/api/owner-transfers/" + encodeURIComponent(id) + "/cancel", { method: "POST", body: "{}" });
    },
  };
}

function mockAccountsFactory(): Accounts {
  return mockAccounts;
}

import { mockAccounts } from "./mock";
