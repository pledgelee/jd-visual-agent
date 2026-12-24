"""HTTP boundary for the account lifecycle."""

from hashlib import sha256
import os
import secrets
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from starlette.concurrency import run_in_threadpool

from backend.accounts import Accounts, Refused
from backend.event_routes import request_id_for
from backend.events import AuditAction


Username = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[^\x00-\x1f]+$", min_length=1, max_length=64)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[^\x00-\x1f]+$", min_length=1, max_length=100)]
Password = Annotated[str, Field(min_length=8, max_length=128)]
GUEST_COOKIE_PREFIX = "guest."


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Setup(Payload):
    username: Username
    display_name: Name
    store_name: Name
    password: Password
    setup_code: str


class Login(Payload):
    username: Username
    password: str = Field(max_length=128)


Token = Annotated[str, Field(pattern="^[0-9a-fA-F]{64}$", min_length=64, max_length=64)]


class TokenPassword(Payload):
    token: Token
    password: Password


class Member(Payload):
    username: Username
    display_name: Name
    token: Token


class Expected(Payload):
    expected_version: int = Field(gt=0)


class IssueToken(Expected):
    token: Token


class ChangePassword(Payload):
    current_password: str = Field(max_length=128)
    password: Password


class Reauth(Payload):
    password: str = Field(max_length=128)


class Transfer(Expected):
    target_id: UUID


def csrf_token(cookie):
    return sha256(b"csrf:" + cookie.encode()).hexdigest()


def valid_write(request: Request):
    cookie = request.cookies.get("jd_session")
    origin = request.app.state.public_origin or str(request.base_url).rstrip("/")
    supplied = request.headers.get("x-jd-session", "")
    return bool(cookie) and request.headers.get("origin") == origin and secrets.compare_digest(
        supplied.encode(), csrf_token(cookie).encode(),
    )


def set_cookie(response, request, value, seconds):
    response.set_cookie("jd_session", value, max_age=seconds, httponly=True, samesite="strict",
                        secure=bool(request.app.state.public_origin) or request.url.scheme == "https")


def failure(request, error):
    return JSONResponse({
        "code": error.code, "message": error.message, "request_id": str(request_id_for(request)),
        "blockers": error.blockers,
    }, status_code=error.status)


def authorize_export(connection, request, csrf_valid):
    accounts = Accounts(connection, request_id_for(request), lock=True)
    try:
        accounts.require_session(request.cookies.get("jd_session"))
        if not csrf_valid:
            raise Refused(403, "csrf_invalid", "请在本站刷新页面后重试")
        accounts.require_owner()
        accounts.require_recent()
    except Refused as error:
        accounts.audit(AuditAction.EXPORT_DOWNLOAD_ISSUED, error)
        return None, failure(request, error)
    return accounts.access(), None


def create_accounts_router(database):
    router = APIRouter(prefix="/api")
    setup_code = os.environ.get("JD_SETUP_CODE", "")

    @router.get("/setup")
    def bootstrap(request: Request, response: Response):
        with database() as connection:
            accounts = Accounts(connection, request_id_for(request))
            cookie = request.cookies.get("jd_session")
            if not cookie or (not cookie.startswith(GUEST_COOKIE_PREFIX) and not accounts.authenticate(cookie, touch=False)):
                cookie = GUEST_COOKIE_PREFIX + secrets.token_urlsafe(32)
                set_cookie(response, request, cookie, 1800)
            return {"initialized": accounts.initialized(), "csrf_token": csrf_token(cookie)}

    def read(path, operation):
        identity = path == "/auth/session"

        def endpoint(request: Request):
            with database() as connection:
                accounts = Accounts(connection, request_id_for(request))
                try:
                    accounts.require_session(request.cookies.get("jd_session"), touch=not identity)
                    try:
                        identifiers = [str(UUID(value)) for value in request.path_params.values()]
                    except ValueError:
                        raise Refused(422, "invalid_request", "请求编号无效") from None
                    result = operation(accounts, *identifiers)
                    if identity:
                        result["csrf_token"] = csrf_token(request.cookies["jd_session"])
                    return result
                except Refused as error:
                    return failure(request, error)

        router.add_api_route(path, endpoint, methods=["GET"], name=operation.__name__)

    def write(path, action, model, operation, *, public=False):
        def perform(request, response, body):
            with database() as connection:
                accounts = Accounts(connection, request_id_for(request), lock=True)
                try:
                    if not public:
                        accounts.require_session(request.cookies.get("jd_session"))
                    if not valid_write(request):
                        raise Refused(403, "csrf_invalid", "请在本站刷新页面后重试")
                    try:
                        identifiers = [str(UUID(value)) for value in request.path_params.values()]
                        data = model.model_validate_json(body)
                    except (ValidationError, ValueError):
                        raise Refused(422, "invalid_request", "请检查输入内容") from None
                    result = operation(accounts, data, *identifiers)
                except Refused as error:
                    accounts.audit(action, error)
                    return failure(request, error)
                accounts.audit(action)
                if accounts.new_cookie:
                    set_cookie(response, request, accounts.new_cookie, 604800)
                    result["csrf_token"] = csrf_token(accounts.new_cookie)
                elif accounts.clear_cookie:
                    set_cookie(response, request, "", 0)
                return result

        async def endpoint(request: Request, response: Response):
            body = await request.body()
            return await run_in_threadpool(perform, request, response, body)

        router.add_api_route(path, endpoint, methods=["POST"], name=action.value)

    read("/auth/session", Accounts.identity)
    read("/auth/sessions", Accounts.list_sessions)
    read("/members", Accounts.members)
    read("/members/{id}/impact", Accounts.member_impact)
    write("/setup", AuditAction.ACCOUNT_INITIALIZED, Setup, lambda a, d: a.setup(d, setup_code), public=True)
    write("/auth/login", AuditAction.LOGIN, Login, Accounts.login, public=True)
    write("/invitations/accept", AuditAction.ACCOUNT_ACTIVATED, TokenPassword, Accounts.accept_invitation, public=True)
    write("/auth/reset-password", AuditAction.PASSWORD_RESET, TokenPassword, Accounts.reset_password, public=True)
    write("/auth/logout", AuditAction.LOGOUT, Payload, Accounts.logout)
    write("/auth/sessions/{id}/revoke", AuditAction.SESSION_REVOKED, Payload, Accounts.revoke_session)
    write("/auth/reauthenticate", AuditAction.REAUTHENTICATED, Reauth, Accounts.reauthenticate)
    write("/auth/change-password", AuditAction.PASSWORD_CHANGED, ChangePassword, Accounts.change_password)
    write("/members", AuditAction.INVITATION_CREATED, Member, Accounts.invite)
    write("/members/{id}/invite", AuditAction.INVITATION_REISSUED, IssueToken,
          lambda a, d, uid: a.issue_invitation(uid, d))
    write("/members/{id}/reset-password", AuditAction.RESET_ISSUED, IssueToken,
          lambda a, d, uid: a.issue_invitation(uid, d, reset=True))
    write("/members/{id}/revoke-invitation", AuditAction.INVITATION_REVOKED, Expected,
          lambda a, d, uid: a.revoke_token(uid, d))
    write("/members/{id}/revoke-reset", AuditAction.RESET_REVOKED, Expected,
          lambda a, d, uid: a.revoke_token(uid, d, reset=True))
    write("/members/{id}/reassign", AuditAction.ASSIGNMENTS_TRANSFERRED, Transfer,
          lambda a, d, uid: a.reassign_member(uid, d))
    write("/members/{id}/disable", AuditAction.MEMBER_DISABLED, Expected,
          lambda a, d, uid: a.set_member_status(uid, d, False))
    write("/members/{id}/enable", AuditAction.MEMBER_ENABLED, Expected,
          lambda a, d, uid: a.set_member_status(uid, d, True))
    write("/owner-transfers", AuditAction.OWNER_TRANSFER_REQUESTED, Transfer, Accounts.request_transfer)
    write("/owner-transfers/{id}/accept", AuditAction.OWNER_TRANSFERRED, Payload,
          lambda a, d, tid: a.accept_transfer(tid))
    write("/owner-transfers/{id}/cancel", AuditAction.OWNER_TRANSFER_CANCELLED, Payload,
          lambda a, d, tid: a.cancel_transfer(tid))
    return router
