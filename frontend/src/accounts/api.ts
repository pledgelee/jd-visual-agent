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

export type Member = User & { pending_tasks?: number; created_at?: string };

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
  acceptInvitation(token: string, password: string): Promise<void>;
  changePassword(currentPassword: string, newPassword: string): Promise<void>;
  resetPassword(token: string, newPassword: string): Promise<{ reset_token?: string }>;
  members(): Promise<Member[]>;
  addMember(username: string, displayName: string): Promise<{ member: Member; invitation_token?: string }>;
  disableMember(id: string, transferTo?: string): Promise<void>;
  transferOwner(id: string): Promise<void>;
  acceptTransfer(id: string): Promise<void>;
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
    if (csrfToken && init.method && init.method !== "GET") headers.set("X-CSRF-Token", csrfToken);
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
    async acceptInvitation(token, password) {
      await request("/api/invitations/accept", { method: "POST", body: JSON.stringify({ token, password }) });
    },
    async changePassword(currentPassword, newPassword) {
      await request("/api/auth/password", { method: "POST", body: JSON.stringify({ current_password: currentPassword, new_password: newPassword }) });
    },
    async resetPassword(token, newPassword) {
      return await request("/api/auth/reset", { method: "POST", body: JSON.stringify({ token, new_password: newPassword }) }) as { reset_token?: string };
    },
    async members() {
      const result = await request("/api/members");
      return (result.items ?? result.members ?? result) as Member[];
    },
    async addMember(username, displayName) {
      return await request("/api/members", { method: "POST", body: JSON.stringify({ username, display_name: displayName }) }) as { member: Member; invitation_token?: string };
    },
    async disableMember(id, transferTo) {
      await request(`/api/members/${encodeURIComponent(id)}/disable`, { method: "POST", body: JSON.stringify(transferTo ? { transfer_to: transferTo } : {}) });
    },
    async transferOwner(id) {
      await request("/api/owner-transfer", { method: "POST", body: JSON.stringify({ target_member_id: id }) });
    },
    async acceptTransfer(id) {
      await request(`/api/owner-transfer/${encodeURIComponent(id)}/accept`, { method: "POST", body: JSON.stringify({}) });
    },
  };
}

function mockAccountsFactory(): Accounts {
  return mockAccounts;
}

import { mockAccounts } from "./mock";
