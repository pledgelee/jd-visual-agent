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
        return {"user": summary(self.actor), "store": self.one("SELECT id,name FROM stores WHERE id=%s", self.store_id),
                "pending_transfer": None}

    def login(self, data):
        user = self.one("SELECT * FROM users WHERE store_id=%s AND username_key=%s FOR UPDATE",
                        self.store_id, data.username.casefold())
        if not matches(data.password, user and user["password_hash"]) or not user or user["status"] != "active":
            raise Refused(401, "invalid_credentials", "账号或密码无效")
        self.actor = user
        self.new_cookie = secrets.token_urlsafe(32)
        self.execute("INSERT INTO sessions(store_id,user_id,token_hash) VALUES (%s,%s,%s)",
                     self.store_id, user["id"], digest(self.new_cookie))
        return self.identity()
