import { mockAccounts } from "./mock";

export type Member = {
  id: string;
  username: string;
  display_name: string;
  role: "owner" | "operator";
  status: "invited" | "active" | "disabled";
  version: number;
};

export type Transfer = { id: string; owner_id: string; target_id: string };
export type Session = {
  user: Member;
  store: { id: string; name: string };
  csrf_token: string;
  pending_transfer: Transfer | null;
};
export type AccountSession = { id: string; current: boolean; created_at: string; last_seen_at: string; expires_at: string };
export type Assignment = { id: string; kind: string };

export class AccountError extends Error {
  constructor(
    message: string,
    readonly code = "request_failed",
    readonly requestId?: string,
    readonly blockers: string[] = [],
    readonly current?: unknown,
    readonly differences?: Record<string, unknown>,
  ) {
    super(message);
    this.name = "AccountError";
  }
}

type ErrorPayload = {
  current?: unknown;
  differences?: Record<string, unknown>;
  code?: string;
  message?: string;
  detail?: string;
  request_id?: string;
  blockers?: Array<string | { reason?: string; kind?: string; id?: string }>;
};

export function accountError(failure: unknown): AccountError {
  if (failure instanceof AccountError) return failure;
  return new AccountError("请求失败，请检查网络连接后重试。");
}

function readError(payload: ErrorPayload, status: number): AccountError {
  const blockers = (payload.blockers ?? []).map((blocker) => {
    if (typeof blocker === "string") return blocker;
    return blocker.reason ?? (blocker.kind && blocker.id ? blocker.kind + " · " + blocker.id : "存在待处理事项");
  });
  const message = payload.message ?? (typeof payload.detail === "string" ? payload.detail : undefined);
  return new AccountError(message ?? (status === 422 ? "请检查输入内容" : `请求失败（${status}）`),
    payload.code ?? `http_${status}`, payload.request_id, blockers, payload.current, payload.differences);
}

export type IssuedToken = { member: Member; token: string };

export interface Accounts {
  projectRequest<T>(path: string, body?: object, method?: "POST" | "PATCH" | "DELETE"): Promise<T>;
  eventRequest<T>(path: string, body?: object): Promise<T>;
  bootstrap(): Promise<{ initialized: boolean }>;
  setup(input: { setup_code: string; store_name: string; username: string; display_name: string; password: string }): Promise<void>;
  login(username: string, password: string): Promise<Session>;
  session(): Promise<Session>;
  logout(): Promise<void>;
  sessions(): Promise<AccountSession[]>;
  revokeSession(id: string): Promise<void>;
  reauthenticate(password: string): Promise<void>;
  acceptInvitation(token: string, password: string): Promise<void>;
  changePassword(currentPassword: string, newPassword: string): Promise<void>;
  resetPassword(token: string, newPassword: string): Promise<void>;
  members(): Promise<{ members: Member[]; pending_transfer: Transfer | null }>;
  addMember(username: string, displayName: string): Promise<IssuedToken>;
  issueMemberToken(member: Member, reset: boolean): Promise<IssuedToken>;
  revokeMemberToken(member: Member, reset: boolean): Promise<Member>;
  memberImpact(id: string): Promise<{ assignments: Assignment[] }>;
  reassignMember(member: Member, targetId: string): Promise<Member>;
  disableMember(member: Member): Promise<Member>;
  enableMember(member: Member): Promise<Member>;
  transferOwner(member: Member): Promise<Transfer>;
  acceptTransfer(id: string): Promise<void>;
  cancelTransfer(id: string): Promise<void>;
}

export function newToken(): string {
  return Array.from(crypto.getRandomValues(new Uint8Array(32)), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

const memberPath = (id: string, action: string) => `/api/members/${encodeURIComponent(id)}/${action}`;
const transferPath = (id: string, action: string) => `/api/owner-transfers/${encodeURIComponent(id)}/${action}`;

export function createAccounts(onSessionLost: () => void): Accounts {
  if (import.meta.env.DEV && import.meta.env.VITE_ACCOUNT_MOCK === "true") return mockAccounts;

  let csrfToken = "";
  let signedIn = false;
  let sessionGeneration = 0;

  function clearSession() {
    csrfToken = "";
    signedIn = false;
    sessionGeneration += 1;
  }

  async function request<T>(path: string, body?: object, access: "protected" | "public" | "identity" = "protected", method = "POST"): Promise<T> {
    const generation = sessionGeneration;
    const response = await fetch(path, {
      credentials: "same-origin",
      cache: "no-store",
      ...(body === undefined ? {} : {
        method,
        headers: { "Content-Type": "application/json", "X-JD-Session": csrfToken },
        body: JSON.stringify(body),
      }),
    });
    const payload = await response.json().catch(() => null);
    if (!response.ok) {
      const error = readError(payload ?? {}, response.status);
      if (response.status === 401 && error.code !== "invalid_credentials" &&
          access !== "public" && signedIn && generation === sessionGeneration) {
        clearSession();
        onSessionLost();
      }
      throw error;
    }
    if (generation === sessionGeneration) {
      if (typeof payload?.csrf_token === "string") csrfToken = payload.csrf_token;
      if (access === "identity") signedIn = true;
    }
    return payload as T;
  }

  async function updateMember(member: Member, action: string, fields = {}) {
    const result = await request<{ member: Member }>(memberPath(member.id, action),
      { expected_version: member.version, ...fields });
    return result.member;
  }

  async function publicWrite<T>(path: string, body: object, access: "public" | "identity" = "public"): Promise<T> {
    try {
      return await request<T>(path, body, access);
    } catch (failure) {
      if (accountError(failure).code !== "csrf_invalid") throw failure;
      // Another tab may have replaced the cookie. This rejection precedes processing the write.
      await request("/api/setup", undefined, "public");
      return request<T>(path, body, access);
    }
  }

  return {
    projectRequest: (path, body, method) => request(path, body, "protected", method),
    eventRequest: (path, body) => request(path, body),
    bootstrap() {
      clearSession();
      return request("/api/setup", undefined, "public");
    },
    async setup(input) { await publicWrite("/api/setup", input); },
    login(username, password) { return publicWrite("/api/auth/login", { username, password }, "identity"); },
    session() { return request("/api/auth/session", undefined, "identity"); },
    async logout() {
      await request("/api/auth/logout", {});
      clearSession();
    },
    async sessions() { return (await request<{ sessions: AccountSession[] }>("/api/auth/sessions")).sessions; },
    async revokeSession(id) { await request(`/api/auth/sessions/${encodeURIComponent(id)}/revoke`, {}); },
    async reauthenticate(password) { await request("/api/auth/reauthenticate", { password }); },
    async acceptInvitation(token, password) { await publicWrite("/api/invitations/accept", { token, password }); },
    async changePassword(currentPassword, password) {
      await request("/api/auth/change-password", { current_password: currentPassword, password });
      clearSession();
    },
    async resetPassword(token, password) { await publicWrite("/api/auth/reset-password", { token, password }); },
    members() { return request("/api/members"); },
    async addMember(username, displayName) {
      const token = newToken();
      const { member } = await request<{ member: Member }>("/api/members", { username, display_name: displayName, token });
      return { member, token };
    },
    async issueMemberToken(member, reset) {
      const token = newToken();
      return { member: await updateMember(member, reset ? "reset-password" : "invite", { token }), token };
    },
    revokeMemberToken(member, reset) { return updateMember(member, reset ? "revoke-reset" : "revoke-invitation"); },
    memberImpact(id) { return request(memberPath(id, "impact")); },
    reassignMember(member, targetId) { return updateMember(member, "reassign", { target_id: targetId }); },
    disableMember(member) { return updateMember(member, "disable"); },
    enableMember(member) { return updateMember(member, "enable"); },
    async transferOwner(member) {
      const result = await request<{ transfer: Transfer }>("/api/owner-transfers",
        { target_id: member.id, expected_version: member.version });
      return result.transfer;
    },
    async acceptTransfer(id) {
      await request(transferPath(id, "accept"), {});
      clearSession();
    },
    async cancelTransfer(id) { await request(transferPath(id, "cancel"), {}); },
  };
}
