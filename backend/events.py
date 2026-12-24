"""Append-only audit, job and diagnostic records for caller-owned transactions."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Mapping
from uuid import UUID, uuid4

from psycopg2 import sql
from psycopg2.extras import Json, RealDictCursor
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field


class AuditAction(StrEnum):
    PROVIDER_CONFIG_ACTIVATED = "provider_config_activated"
    ACCOUNT_INITIALIZED = "account_initialized"
    INVITATION_CREATED = "invitation_created"
    ACCOUNT_ACTIVATED = "account_activated"
    LOGIN = "login"
    LOGOUT = "logout"
    PASSWORD_CHANGED = "password_changed"
    PASSWORD_RESET = "password_reset"
    REAUTHENTICATED = "reauthenticated"
    MEMBER_ROLE_CHANGED = "member_role_changed"
    MEMBER_DISABLED = "member_disabled"
    OWNER_TRANSFER_REQUESTED = "owner_transfer_requested"
    OWNER_TRANSFERRED = "owner_transferred"
    SESSION_REVOKED = "session_revoked"
    INVITATION_REVOKED = "invitation_revoked"
    INVITATION_REISSUED = "invitation_reissued"
    RESET_ISSUED = "reset_issued"
    RESET_REVOKED = "reset_revoked"
    MEMBER_ENABLED = "member_enabled"
    ASSIGNMENTS_TRANSFERRED = "assignments_transferred"
    OWNER_TRANSFER_CANCELLED = "owner_transfer_cancelled"
    OWNER_RECOVERED = "owner_recovered"
    PROJECT_MEMBERSHIP_CHANGED = "project_membership_changed"
    PROJECT_MEMBER_ADDED = "project_member_added"
    PROJECT_MEMBER_RESTORED = "project_member_restored"
    PROJECT_MEMBER_REMOVED = "project_member_removed"
    PROJECT_UPDATED = "project_updated"
    APPROVAL_DECIDED = "approval_decided"
    WORK_ITEM_UPDATED = "work_item_updated"
    ASSET_SAVED = "asset_saved"
    ASSET_ACCESSED = "asset_accessed"
    BUDGET_RESERVED = "budget_reserved"
    QUOTA_CONSUMED = "quota_consumed"
    QUOTA_RELEASED = "quota_released"
    JOB_CANCELLED = "job_cancelled"
    JOB_RECOVERED = "job_recovered"
    CHARGE_RECORDED = "charge_recorded"
    BILLING_RECONCILED = "billing_reconciled"
    EXPORT_DOWNLOAD_ISSUED = "export_download_issued"
    PERMISSION_DENIED = "permission_denied"
    AUTHORIZATION_DENIED = "authorization_denied"
    AUTHORIZATION_REVOKED = "authorization_revoked"


class AuditOutcome(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    DENIED = "denied"


class ObjectType(StrEnum):
    PROVIDER_CONFIG = "provider_config"
    STORE = "store"
    USER = "user"
    INVITATION = "invitation"
    PROJECT = "project"
    APPROVAL = "approval"
    WORK_ITEM = "work_item"
    ASSET_VERSION = "asset_version"
    JOB = "job"
    BUDGET_AUTHORIZATION = "budget_authorization"
    CHARGE_RECORD = "charge_record"
    INTERNAL_EXPORT = "internal_export"


class JobPhase(StrEnum):
    CREATED = "created"
    CLAIMED = "claimed"
    PREPARED = "prepared"
    SUBMITTED = "submitted"
    POLL_STARTED = "poll_started"
    RESPONDED = "responded"
    PROGRESSED = "progressed"
    SAVED = "saved"
    RECOVERED = "recovered"
    STATUS_CHANGED = "status_changed"


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING = "waiting"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNCERTAIN = "uncertain"
    SAVE_FAILED = "save_failed"
    CANCELLED = "cancelled"


class SystemComponent(StrEnum):
    STARTUP = "startup"
    DATABASE = "database"
    OBJECT_STORAGE = "object_storage"
    WORKER = "worker"
    PROVIDER = "provider"


class ErrorCode(StrEnum):
    STARTUP_FAILED = "startup_failed"
    DATABASE_UNAVAILABLE = "database_unavailable"
    SCHEMA_NOT_READY = "schema_not_ready"
    STORAGE_UNAVAILABLE = "storage_unavailable"
    SAVE_FAILED = "save_failed"
    WORKER_UNAVAILABLE = "worker_unavailable"
    PROVIDER_TIMEOUT = "provider_timeout"
    PROVIDER_PROTOCOL_ERROR = "provider_protocol_error"
    PROVIDER_FAILED = "provider_failed"
    ACCESS_DENIED = "access_denied"
    INVALID_CREDENTIALS = "invalid_credentials"
    REAUTHENTICATION_REQUIRED = "reauthentication_required"
    LOGIN_REQUIRED = "login_required"
    CSRF_INVALID = "csrf_invalid"
    INVALID_REQUEST = "invalid_request"
    INVALID_SETUP_CODE = "invalid_setup_code"
    ALREADY_INITIALIZED = "already_initialized"
    LOGIN_RATE_LIMITED = "login_rate_limited"
    USERNAME_TAKEN = "username_taken"
    TOKEN_REUSED = "token_reused"
    INVITATION_INVALID = "invitation_invalid"
    RESET_INVALID = "reset_invalid"
    SESSION_NOT_FOUND = "session_not_found"
    MEMBER_NOT_FOUND = "member_not_found"
    INVALID_MEMBER_STATUS = "invalid_member_status"
    VERSION_CONFLICT = "version_conflict"
    INVALID_ASSIGNMENT_TARGET = "invalid_assignment_target"
    ASSIGNMENTS_REQUIRE_TRANSFER = "assignments_require_transfer"
    INVALID_TRANSFER_TARGET = "invalid_transfer_target"
    TRANSFER_PENDING = "transfer_pending"
    TRANSFER_UNAVAILABLE = "transfer_unavailable"
    PROJECT_ACCESS_DENIED = "project_access_denied"
    AUTHORIZATION_INVALID = "authorization_invalid"


class EventKind(StrEnum):
    AUDIT = "audit"
    JOB = "job"
    SYSTEM_ERROR = "system_error"


class ReauthenticationRequired(PermissionError):
    pass


_USAGE_FIELDS = ("input_tokens", "output_tokens", "image_count")
_TIMELINE_ACTIONS = (AuditAction.PROJECT_UPDATED, AuditAction.APPROVAL_DECIDED,
                     AuditAction.WORK_ITEM_UPDATED, AuditAction.ASSET_SAVED)


@dataclass(frozen=True)
class EventContext:
    """IDs resolved by server-side business code. Legacy project labels are excluded."""

    request_id: UUID
    store_id: UUID | None = None
    project_id: UUID | None = None
    actor_id: UUID | None = None


@dataclass(frozen=True, kw_only=True)
class EventAccess:
    """Current session, store role, project membership and recent password verification."""

    user_id: UUID
    store_id: UUID
    role: Literal["owner", "operator"]
    project_ids: frozenset[UUID] = frozenset()
    reauthenticated: bool = False


class EventFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: UUID | None = None
    project_id: UUID | None = None
    object_type: ObjectType | None = None
    object_id: UUID | None = None
    error_code: ErrorCode | None = None
    from_time: AwareDatetime | None = None
    until_time: AwareDatetime | None = None
    before_id: int | None = Field(default=None, gt=0, le=2**63 - 1)
    limit: int = Field(default=50, ge=1, le=100)


def new_request_id() -> UUID:
    return uuid4()


def append_audit_event(
    connection, context: EventContext, action: AuditAction, *,
    object_type: ObjectType, object_id: UUID | None = None, object_version: int | None = None,
    outcome: AuditOutcome = AuditOutcome.SUCCEEDED, error_code: ErrorCode | None = None,
    usage: Mapping | None = None,
) -> int:
    """Write on the same connection as the audited change. The caller commits."""
    return _append(
        connection, context, "audit", _code(AuditAction, action), _code(AuditOutcome, outcome),
        object_type=object_type, object_id=object_id, object_version=object_version, error_code=error_code,
        usage=_usage_counts(usage),
    )


def append_job_event(
    connection, context: EventContext, job_id: UUID, phase: JobPhase, status: JobStatus, *,
    attempt_no: int | None = None, charge_record_id: UUID | None = None,
    error_code: ErrorCode | None = None, usage: Mapping | None = None,
) -> int:
    """Keep the original request ID and attempt number when polling or recovering."""
    return _append(
        connection, context, "job", _code(JobPhase, phase), _code(JobStatus, status),
        object_type=ObjectType.JOB, object_id=job_id, attempt_no=attempt_no,
        charge_record_id=charge_record_id, error_code=error_code, usage=_usage_counts(usage),
    )


def _usage_counts(usage: Mapping | None) -> dict:
    if not isinstance(usage, Mapping):
        return {}
    values = {key: usage.get(key) for key in _USAGE_FIELDS}
    if "image_count" not in usage:
        values["image_count"] = usage.get("images")
    return {key: value for key, value in values.items() if type(value) is int and 0 <= value <= 2**63 - 1}


def append_system_error(
    connection, context: EventContext, component: SystemComponent, error_code: ErrorCode, *,
    object_type: ObjectType | None = None, object_id: UUID | None = None,
    object_version: int | None = None,
) -> int:
    """Select a diagnostic code at the catch site, without forwarding the exception."""
    return _append(
        connection, context, "system_error", _code(SystemComponent, component), "failed",
        object_type=object_type, object_id=object_id, object_version=object_version, error_code=error_code,
    )


def append_legacy_generation_event(
    connection, request_id: UUID, job_id: UUID, phase: JobPhase, status: JobStatus, *,
    error_code: ErrorCode | None = None,
) -> int:
    """Record a workbench job against its original UUIDs in the internal partition."""
    return _append(
        connection, EventContext(request_id), "legacy_generation",
        _code(JobPhase, phase), _code(JobStatus, status),
        object_type=ObjectType.JOB, object_id=job_id, error_code=error_code,
    )


def _append(
    connection, context, kind, action, result, *, object_type, object_id,
    object_version=None, error_code=None, attempt_no=None, charge_record_id=None, usage=None,
):
    if connection.autocommit:
        raise ValueError("event writes require a transaction")
    if kind in ("audit", "job") and context.store_id is None:
        raise ValueError("formal events require store_id")
    with connection.cursor() as cursor:
        cursor.execute("""
            INSERT INTO events (kind, request_id, store_id, project_id, actor_id, action, result,
                                object_type, object_id, object_version, error_code, attempt_no,
                                charge_record_id, usage)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
        """, (
            kind, _id(context.request_id), _id(context.store_id), _id(context.project_id),
            _id(context.actor_id), action, result, _optional_code(ObjectType, object_type), _id(object_id),
            _positive_int(object_version), _optional_code(ErrorCode, error_code), _positive_int(attempt_no),
            _id(charge_record_id), Json(usage or {}),
        ))
        return cursor.fetchone()[0]


def _id(value: UUID | None) -> str | None:
    if value is not None and not isinstance(value, UUID):
        raise ValueError("event references must be UUIDs")
    return str(value) if value is not None else None


def _code(enum, value) -> str:
    if not isinstance(value, enum):
        raise ValueError("invalid event code")
    return value.value


def _optional_code(enum, value) -> str | None:
    return _code(enum, value) if value is not None else None


def _positive_int(value: int | None) -> int | None:
    if value is not None and (type(value) is not int or not 1 <= value <= 2**31 - 1):
        raise ValueError("event version and attempt must be positive integers")
    return value


def list_job_events(
    connection, access: EventAccess, job_id: UUID, project_id: UUID | None, filters: EventFilters | None = None,
) -> dict:
    """Query a job under its current project, resolved by the caller."""
    if job_id is None:
        raise PermissionError("job access required")
    _require_project(access, project_id)
    return _page(
        connection, access, "job", filters,
        scope_project_id=project_id, scope_object_id=job_id,
    )


def list_audit_events(connection, access: EventAccess, filters: EventFilters | None = None) -> dict:
    _require_owner(access)
    return _page(connection, access, "audit", filters)


def list_system_errors(connection, access: EventAccess, filters: EventFilters | None = None) -> dict:
    _require_owner(access)
    return _page(connection, access, "system_error", filters)


def list_project_timeline(
    connection, access: EventAccess, project_id: UUID, filters: EventFilters | None = None,
) -> dict:
    _require_project(access, project_id)
    return _page(connection, access, "audit", filters, scope_project_id=project_id, timeline=True)


def export_event_page(
    connection, access: EventAccess, request_id: UUID, kind: EventKind, filters: EventFilters,
) -> dict:
    """Prepare a bounded internal attachment and audit it in the same transaction."""
    _require_owner(access)
    if access.reauthenticated is not True:
        raise ReauthenticationRequired
    page = _page(connection, access, _code(EventKind, kind), filters)
    export_id = uuid4()
    append_audit_event(
        connection, EventContext(request_id, store_id=access.store_id, actor_id=access.user_id),
        AuditAction.EXPORT_DOWNLOAD_ISSUED, object_type=ObjectType.INTERNAL_EXPORT, object_id=export_id,
    )
    return {"export_id": str(export_id), "request_id": str(request_id), **page}


def _require_owner(access: EventAccess) -> None:
    if access.role != "owner":
        raise PermissionError("store owner required")


def _require_project(access: EventAccess, project_id: UUID | None) -> None:
    if project_id is None or (
        access.role != "owner" and (access.role != "operator" or project_id not in access.project_ids)
    ):
        raise PermissionError("project access required")


def _page(
    connection, access, kind, filters, *, scope_project_id=None, scope_object_id=None, timeline=False,
) -> dict:
    filters = filters or EventFilters()
    clauses = [sql.SQL("store_id = %s"), sql.SQL("kind = %s")]
    values = [_id(access.store_id), kind]
    for clause, value in (
        ("project_id = %s", _id(scope_project_id)),
        ("object_id = %s", _id(scope_object_id)),
        ("request_id = %s", _id(filters.request_id)),
        ("project_id = %s", _id(filters.project_id)),
        ("object_id = %s", _id(filters.object_id)),
        ("object_type = %s", filters.object_type),
        ("error_code = %s", filters.error_code),
        ("occurred_at >= %s", filters.from_time),
        ("occurred_at < %s", filters.until_time),
        ("id < %s", filters.before_id),
        ("action = ANY(%s)", list(_TIMELINE_ACTIONS) if timeline else None),
    ):
        if value is not None:
            clauses.append(sql.SQL(clause))
            values.append(value)
    owner_fields = sql.SQL(", charge_record_id") if access.role == "owner" else sql.SQL("")
    query = sql.SQL("""
        SELECT kind, id, occurred_at, request_id, project_id, actor_id, object_type,
               object_id, object_version, action, result, error_code, attempt_no, usage{}
        FROM events WHERE {} ORDER BY id DESC LIMIT %s
    """).format(owner_fields, sql.SQL(" AND ").join(clauses))
    with connection.cursor(cursor_factory=RealDictCursor) as cursor:
        cursor.execute(query, [*values, filters.limit + 1])
        rows = cursor.fetchall()
    items = [dict(row) for row in rows[:filters.limit]]
    return {"items": items, "next_before_id": items[-1]["id"] if len(rows) > filters.limit else None}
