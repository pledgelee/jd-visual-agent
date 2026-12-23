"""Single-store account operations. Each request and its audit share one transaction."""

from hashlib import scrypt, sha256
import secrets
from uuid import UUID

from psycopg2.extras import RealDictCursor

from backend.events import AuditOutcome, ErrorCode, EventAccess, EventContext, ObjectType, append_audit_event


def password_hash(password: str, salt=None) -> str:
    salt = salt or secrets.token_bytes(16)
    key = scrypt(password.encode(), salt=salt, n=2**15, r=8, p=3, maxmem=64 << 20)
    return f"scrypt$32768$8$3${salt.hex()}${key.hex()}"


def matches(password, stored):
    salt = bytes.fromhex(stored.split("$")[4]) if stored else None
    candidate = password_hash(password, salt)
    return secrets.compare_digest(stored or "", candidate)


def digest(token):
    return sha256(token.encode()).digest()


def summary(user):
    return {key: user[key] for key in ("id", "username", "display_name", "status", "role", "version")}


class Refused(Exception):
    def __init__(self, status, code, message, blockers=()):
        self.status = status
        self.code = code
        self.message = message
        self.blockers = blockers


class Accounts:
    def __init__(self, connection, request_id, *, lock=False):
        self.connection = connection
        self.request_id = request_id
        self.actor = None
        self.target = None
        self.new_cookie = None
        self.cookie = None
        self.store_id = self.one("SELECT store_id FROM account_instance" + (" FOR UPDATE" if lock else ""))["store_id"]

    def one(self, statement, *args):
        with self.connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(statement, args)
            return cursor.fetchone()

    def execute(self, statement, *args):
        with self.connection.cursor() as cursor:
            cursor.execute(statement, args)

    def audit(self, action, refusal=None):
        target = self.target or self.actor
        error = ErrorCode.ACCESS_DENIED if refusal else None
        append_audit_event(
            self.connection,
            EventContext(self.request_id, store_id=UUID(self.store_id),
                         actor_id=UUID(self.actor["id"]) if self.actor else None),
            action, object_type=ObjectType.USER if target else ObjectType.STORE,
            object_id=UUID(target["id"] if target else self.store_id),
            object_version=target["version"] if target else None,
            outcome=AuditOutcome.DENIED if refusal else AuditOutcome.SUCCEEDED, error_code=error,
        )

    def initialized(self):
        return bool(self.one("SELECT id FROM stores WHERE id=%s", self.store_id))

    def setup(self, data, setup_code):
        if self.initialized():
            raise Refused(409, "already_initialized", "店铺已初始化")
        if not setup_code or not secrets.compare_digest(data.setup_code.encode(), setup_code.encode()):
            raise Refused(403, "invalid_setup_code", "初始化码无效")
        self.execute("INSERT INTO stores(id,name) VALUES (%s,%s)", self.store_id, data.store_name)
        self.actor = self.one("""
            INSERT INTO users(store_id,username,username_key,display_name,role,status,password_hash)
            VALUES (%s,%s,%s,%s,'owner','active',%s) RETURNING id,version
        """, self.store_id, data.username, data.username.casefold(), data.display_name, password_hash(data.password))
        return {"ok": True}

    def authenticate(self, cookie):
        if cookie:
            self.actor = self.one("""
                UPDATE sessions s SET last_seen_at=clock_timestamp()
                FROM users u WHERE s.token_hash=%s AND s.user_id=u.id AND s.store_id=%s
                  AND s.revoked_at IS NULL AND s.expires_at>clock_timestamp()
                  AND s.last_seen_at>clock_timestamp()-interval '12 hours' AND u.status='active'
                RETURNING u.*, s.id AS session_id,
                          s.verified_at>clock_timestamp()-interval '15 minutes' AS recent
            """, digest(cookie), self.store_id)
        return self.actor

    def access(self):
        return EventAccess(user_id=UUID(self.actor["id"]), store_id=UUID(self.store_id),
                           role=self.actor["role"], reauthenticated=self.actor["recent"])

    def identity(self):
        pending = self.one("""SELECT id,owner_id,target_id FROM owner_transfer_requests
            WHERE store_id=%s AND status='pending' AND target_id=%s""",
            self.store_id, self.actor["id"]) if self.actor else None
        return {"user": summary(self.actor), "store": self.one("SELECT id,name FROM stores WHERE id=%s", self.store_id),
                "pending_transfer": pending}

    def login(self, data):
        attempt_key = sha256(data.username.strip().casefold().encode()).digest()
        self.execute("""INSERT INTO login_attempts(attempt_key,attempts,window_at) VALUES (%s,0,now())
            ON CONFLICT(attempt_key) DO UPDATE SET attempts=CASE
                WHEN login_attempts.window_at<now()-interval '15 minutes' THEN 0 ELSE login_attempts.attempts END,
                window_at=CASE WHEN login_attempts.window_at<now()-interval '15 minutes'
                    THEN now() ELSE login_attempts.window_at END""", attempt_key)
        row = self.one("SELECT attempts FROM login_attempts WHERE attempt_key=%s FOR UPDATE", attempt_key)
        if row["attempts"] >= 5:
            raise Refused(429, "login_rate_limited", "登录尝试过多，请稍后重试")
        user = self.one("SELECT * FROM users WHERE store_id=%s AND username_key=%s FOR UPDATE",
                        self.store_id, data.username.casefold())
        if not matches(data.password, user and user["password_hash"]) or not user or user["status"] != "active":
            self.execute("UPDATE login_attempts SET attempts=attempts+1 WHERE attempt_key=%s", attempt_key)
            raise Refused(401, "invalid_credentials", "账号或密码无效")
        self.execute("DELETE FROM login_attempts WHERE attempt_key=%s", attempt_key)
        self.actor = user
        self.new_cookie = secrets.token_urlsafe(32)
        self.execute("INSERT INTO sessions(store_id,user_id,token_hash) VALUES (%s,%s,%s)",
                     self.store_id, user["id"], digest(self.new_cookie))
        return self.identity()

    def require_owner(self):
        self.authenticate(self.cookie)
        if not self.actor or self.actor["role"] != "owner":
            raise Refused(403, "access_denied", "仅负责人可执行此操作")

    def invite(self, data):
        self.require_owner()
        if self.one("SELECT id FROM users WHERE store_id=%s AND username_key=%s", self.store_id, data.username.casefold()):
            raise Refused(409, "username_taken", "登录标识已存在")
        user = self.one("""INSERT INTO users(store_id,username,username_key,display_name,role,status)
            VALUES (%s,%s,%s,%s,'operator','invited') RETURNING *""",
            self.store_id, data.username.strip(), data.username.strip().casefold(), data.display_name.strip())
        self.execute("INSERT INTO invitations(store_id,user_id,token_hash,expires_at) VALUES (%s,%s,%s,now()+interval '72 hours')",
                     self.store_id, user["id"], digest(data.token))
        self.target = user
        return {"member": summary(user)}

    def accept_invitation(self, data):
        row = self.one("""SELECT i.id AS invitation_id, i.user_id, u.username,u.display_name,u.role,u.status,u.version
            FROM invitations i JOIN users u ON u.id=i.user_id
            WHERE i.token_hash=%s AND i.used_at IS NULL AND i.revoked_at IS NULL AND i.expires_at>now() FOR UPDATE""",
            digest(data.token))
        if not row:
            raise Refused(410, "invitation_invalid", "邀请已失效")
        self.execute("UPDATE users SET password_hash=%s,status='active',version=version+1 WHERE id=%s",
                     password_hash(data.password), row["user_id"])
        self.execute("UPDATE invitations SET used_at=now() WHERE id=%s", row["invitation_id"])
        self.target = self.one("SELECT * FROM users WHERE id=%s", row["user_id"])
        self.actor = self.target
        return {"ok": True}

    def logout(self, cookie):
        self.authenticate(cookie)
        if not self.actor:
            raise Refused(401, "login_required", "请先登录")
        self.execute("UPDATE sessions SET revoked_at=now() WHERE token_hash=%s", digest(cookie))
        self.target = self.actor
        return {"ok": True}

    def change_password(self, data):
        self.authenticate(self.cookie)
        if not self.actor or not matches(data.current_password, self.actor["password_hash"]):
            raise Refused(401, "invalid_credentials", "账号或密码无效")
        self.execute("UPDATE users SET password_hash=%s,version=version+1 WHERE id=%s",
                     password_hash(data.password), self.actor["id"])
        self.execute("UPDATE sessions SET revoked_at=now() WHERE user_id=%s AND revoked_at IS NULL", self.actor["id"])
        self.target = self.actor
        return {"ok": True}

    def revoke_session(self, data):
        self.authenticate(self.cookie)
        if not self.actor:
            raise Refused(401, "login_required", "请先登录")
        self.execute("UPDATE sessions SET revoked_at=now() WHERE id=%s AND user_id=%s", data.session_id, self.actor["id"])
        return {"ok": True}

    def list_sessions(self):
        self.authenticate(self.cookie)
        if not self.actor:
            raise Refused(401, "login_required", "请先登录")
        rows = self.one("""SELECT json_agg(json_build_object('id',id,'current',token_hash=%s,
            'created_at',created_at,'last_seen_at',last_seen_at,'expires_at',expires_at)
            ORDER BY created_at DESC) AS sessions FROM sessions
            WHERE user_id=%s AND revoked_at IS NULL AND expires_at>now()""",
            digest(self.cookie), self.actor["id"])
        return {"sessions": rows["sessions"] or []}

    def reauthenticate(self, data):
        self.authenticate(self.cookie)
        if not self.actor or not matches(data.password, self.actor["password_hash"]):
            raise Refused(401, "invalid_credentials", "账号或密码无效")
        self.execute("UPDATE sessions SET verified_at=now() WHERE token_hash=%s AND revoked_at IS NULL", digest(self.cookie))
        self.target = self.actor
        return {"ok": True}

    def issue_invitation(self, user_id, data, *, reset=False):
        self.require_owner()
        user = self.one("SELECT * FROM users WHERE store_id=%s AND id=%s FOR UPDATE", self.store_id, user_id)
        if not user or user["role"] != "operator" or user["status"] == "disabled":
            raise Refused(404, "member_not_found", "成员不存在")
        if user["version"] != data.expected_version:
            raise Refused(409, "version_conflict", "成员资料已更新")
        table = "password_reset_tokens" if reset else "invitations"
        self.execute(f"UPDATE {table} SET revoked_at=now() WHERE user_id=%s AND used_at IS NULL AND revoked_at IS NULL", user_id)
        minutes = 30 if reset else 72 * 60
        self.execute(f"INSERT INTO {table}(store_id,user_id,token_hash,expires_at) VALUES (%s,%s,%s,now() + (%s * interval '1 minute'))",
                     self.store_id, user_id, digest(data.token), minutes)
        self.target = user
        return {"member": summary(user)}

    def revoke_token(self, user_id, *, reset=False):
        self.require_owner()
        user = self.one("SELECT * FROM users WHERE store_id=%s AND id=%s FOR UPDATE", self.store_id, user_id)
        if not user:
            raise Refused(404, "member_not_found", "成员不存在")
        table = "password_reset_tokens" if reset else "invitations"
        self.execute(f"UPDATE {table} SET revoked_at=now() WHERE user_id=%s AND used_at IS NULL AND revoked_at IS NULL", user_id)
        self.target = user
        return {"member": summary(user)}

    def reset_password(self, data):
        row = self.one("""SELECT t.id AS token_id,t.user_id,u.* FROM password_reset_tokens t
            JOIN users u ON u.id=t.user_id WHERE t.token_hash=%s AND t.used_at IS NULL
            AND t.revoked_at IS NULL AND t.expires_at>now() FOR UPDATE""", digest(data.token))
        if not row or row["status"] != "active":
            raise Refused(410, "reset_invalid", "重置码已失效")
        self.execute("UPDATE password_reset_tokens SET used_at=now() WHERE id=%s", row["token_id"])
        self.execute("UPDATE users SET password_hash=%s,version=version+1 WHERE id=%s",
                     password_hash(data.password), row["user_id"])
        self.execute("UPDATE sessions SET revoked_at=now() WHERE user_id=%s AND revoked_at IS NULL", row["user_id"])
        self.target = self.one("SELECT * FROM users WHERE id=%s", row["user_id"])
        return {"ok": True}

    def members(self):
        self.require_owner()
        rows = self.one("""SELECT json_agg(json_build_object('id',id,'username',username,
            'display_name',display_name,'role',role,'status',status,'version',version) ORDER BY username_key) AS members
            FROM users WHERE store_id=%s""", self.store_id)
        return {"members": rows["members"] or [], "pending_transfer": None}

    def member_impact(self, user_id):
        self.require_owner()
        user = self.one("SELECT id FROM users WHERE store_id=%s AND id=%s", self.store_id, user_id)
        if not user:
            raise Refused(404, "member_not_found", "成员不存在")
        rows = self.one("""SELECT json_agg(json_build_object('id',id,'kind',kind) ORDER BY id) AS assignments
            FROM account_assignments WHERE store_id=%s AND user_id=%s AND completed_at IS NULL""",
            self.store_id, user_id)
        return {"assignments": rows["assignments"] or []}

    def reassign_member(self, user_id, data):
        self.require_owner()
        user = self.one("SELECT * FROM users WHERE store_id=%s AND id=%s FOR UPDATE", self.store_id, user_id)
        target = self.one("SELECT * FROM users WHERE store_id=%s AND id=%s", self.store_id, data.target_id)
        if not user or not target or target["status"] != "active" or target["id"] == user_id:
            raise Refused(409, "invalid_assignment_target", "请选择可用的其他成员")
        if user["version"] != data.expected_version:
            raise Refused(409, "version_conflict", "成员资料已更新")
        self.execute("UPDATE account_assignments SET user_id=%s WHERE store_id=%s AND user_id=%s AND completed_at IS NULL",
                     target["id"], self.store_id, user_id)
        self.execute("UPDATE users SET version=version+1 WHERE id=%s", user_id)
        self.target = user
        return {"member": summary(self.one("SELECT * FROM users WHERE id=%s", user_id))}

    def set_member_status(self, user_id, data, enabled):
        self.require_owner()
        if not self.actor["recent"]:
            raise Refused(403, "reauthentication_required", "请先重新输入密码")
        user = self.one("SELECT * FROM users WHERE store_id=%s AND id=%s FOR UPDATE", self.store_id, user_id)
        if not user or user["role"] == "owner":
            raise Refused(404, "member_not_found", "成员不存在")
        if user["version"] != data.expected_version:
            raise Refused(409, "version_conflict", "成员资料已更新")
        if not enabled:
            impact = self.one("SELECT count(*) AS n FROM account_assignments WHERE user_id=%s AND completed_at IS NULL", user_id)
            if impact["n"]:
                raise Refused(409, "assignments_require_transfer", "请先转交未完成任务", ({"action":"reassign_member"},))
        status = "active" if enabled else "disabled"
        self.execute("UPDATE users SET status=%s,version=version+1 WHERE id=%s", status, user_id)
        if not enabled:
            self.execute("UPDATE sessions SET revoked_at=now() WHERE user_id=%s AND revoked_at IS NULL", user_id)
        self.target = user
        return {"member": summary(self.one("SELECT * FROM users WHERE id=%s", user_id))}

    def request_transfer(self, data):
        self.require_owner()
        if not self.actor["recent"]:
            raise Refused(403, "reauthentication_required", "请先重新输入密码")
        target = self.one("SELECT * FROM users WHERE store_id=%s AND id=%s FOR UPDATE", self.store_id, data.target_id)
        if not target or target["role"] != "operator" or target["status"] != "active" or target["version"] != data.expected_version:
            raise Refused(409, "invalid_transfer_target", "目标成员已变化或不可用")
        if self.one("SELECT id FROM owner_transfer_requests WHERE store_id=%s AND status='pending'", self.store_id):
            raise Refused(409, "transfer_pending", "已有负责人移交请求尚未处理")
        row = self.one("""INSERT INTO owner_transfer_requests(store_id,owner_id,target_id,status)
            VALUES (%s,%s,%s,'pending') RETURNING id,owner_id,target_id""", self.store_id, self.actor["id"], target["id"])
        self.target = target
        return {"transfer": row}

    def accept_transfer(self, transfer_id):
        self.authenticate(self.cookie)
        transfer = self.one("SELECT * FROM owner_transfer_requests WHERE id=%s AND store_id=%s FOR UPDATE",
                            transfer_id, self.store_id)
        if not transfer or transfer["status"] != "pending" or transfer["target_id"] != self.actor["id"]:
            raise Refused(409, "transfer_unavailable", "移交请求已失效")
        if not self.actor["recent"]:
            raise Refused(403, "reauthentication_required", "请先重新输入密码")
        self.execute("UPDATE users SET role='operator',version=version+1 WHERE id=%s", transfer["owner_id"])
        self.execute("UPDATE users SET role='owner',version=version+1 WHERE id=%s", transfer["target_id"])
        self.execute("UPDATE owner_transfer_requests SET status='accepted',resolved_at=now() WHERE id=%s", transfer_id)
        self.execute("UPDATE sessions SET revoked_at=now() WHERE user_id IN (%s,%s) AND revoked_at IS NULL",
                     transfer["owner_id"], transfer["target_id"])
        self.actor = self.one("SELECT * FROM users WHERE id=%s", transfer["target_id"])
        self.target = self.actor
        return {"ok": True}

    def cancel_transfer(self, transfer_id):
        self.require_owner()
        if not self.actor["recent"]:
            raise Refused(403, "reauthentication_required", "请先重新输入密码")
        row = self.one("""UPDATE owner_transfer_requests SET status='cancelled',resolved_at=now()
            WHERE id=%s AND store_id=%s AND owner_id=%s AND status='pending'
            RETURNING id,target_id""", transfer_id, self.store_id, self.actor["id"])
        if not row:
            raise Refused(409, "transfer_unavailable", "移交请求已失效")
        self.target = self.one("SELECT * FROM users WHERE id=%s", row["target_id"])
        return {"ok": True}
