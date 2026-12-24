"""Only server-loaded ProviderConfig fields are eligible for versioning."""

from dataclasses import asdict
from uuid import UUID

from psycopg2.extras import Json, RealDictCursor

from backend.events import AuditAction, EventContext, ObjectType, append_audit_event
from backend.providers.base import ProviderError
from backend.settings import ProviderConfig


def terms_allow_submission(cursor, request: dict) -> bool:
    """Only before new I/O. Serialize terms changes with the short handoff transaction."""
    cursor.execute("SELECT pg_advisory_xact_lock_shared(18001833, hashtext(%s))", (request["provider_id"],))
    cursor.execute("""
        SELECT original.configuration AS original, active.configuration AS active
          FROM provider_config_versions original
          JOIN LATERAL (
              SELECT configuration FROM provider_config_versions
               WHERE store_id=original.store_id AND provider_id=original.provider_id
               ORDER BY version DESC LIMIT 1
          ) active ON true
         WHERE original.id=%s AND original.provider_id=%s
    """, (request["provider_version_id"], request["provider_id"]))
    versions = cursor.fetchone()
    return bool(versions and all(ProviderConfig(**versions[key]).effective_terms() == "verified"
                                 for key in ("original", "active")))


def original_config(connection, job) -> ProviderConfig:
    request = job["request"]
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT configuration FROM provider_config_versions
             WHERE id=%s AND provider_id=%s AND version=%s
        """, (job["provider_version_id"], request["provider_id"], request.get("provider_version")))
        row = cursor.fetchone()
    if not row or job["provider_version_id"] != request.get("provider_version_id"):
        raise ProviderError("无法确认原服务商配置，请核对任务", uncertain=bool(job.get("remote_pollable")))
    return ProviderConfig(**row[0])


def effective_version(connection, config: ProviderConfig, request_id: UUID, *, activate=False, actor_id=None):
    """Register a new service once. A changed configuration awaits explicit activation."""
    snapshot = Json(asdict(config))
    with connection.cursor(cursor_factory=RealDictCursor) as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(18001833, hashtext(%s))", (config.id,))
        cursor.execute("SELECT store_id FROM account_instance")
        store_id = cursor.fetchone()["store_id"]
        cursor.execute("""
            SELECT id, version, configuration=%s::jsonb AS matches
              FROM provider_config_versions
             WHERE store_id=%s AND provider_id=%s ORDER BY version DESC LIMIT 1
        """, (snapshot, store_id, config.id))
        previous = cursor.fetchone()
        if previous and previous["matches"]:
            return previous
        if previous and not activate:
            return None
        number = previous["version"] + 1 if previous else 1
        cursor.execute("""
            INSERT INTO provider_config_versions(store_id, provider_id, version, configuration, credential_configured)
                 VALUES (%s, %s, %s, %s, %s) RETURNING id, version
        """, (store_id, config.id, number, snapshot, config.credential_configured()))
        version = cursor.fetchone()
        append_audit_event(
            connection, EventContext(request_id, store_id=UUID(store_id), actor_id=actor_id),
            AuditAction.PROVIDER_CONFIG_ACTIVATED, object_type=ObjectType.PROVIDER_CONFIG,
            object_id=UUID(version["id"]), object_version=number,
        )
        return version
