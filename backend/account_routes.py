"""HTTP boundary for the account lifecycle."""

from hashlib import sha256
import os
import secrets
from typing import Annotated

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from starlette.concurrency import run_in_threadpool

from backend.accounts import Accounts, Refused
from backend.event_routes import request_id_for
from backend.events import AuditAction


Username = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Password = Annotated[str, Field(min_length=8, max_length=128)]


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
    password: str


class TokenPassword(Payload):
    token: str = Field(min_length=64, max_length=64, pattern="^[0-9a-fA-F]{64}$")
    password: Password


class Member(Payload):
    username: Username
    display_name: Name
    token: str = Field(min_length=64, max_length=64, pattern="^[0-9a-fA-F]{64}$")


class IssueToken(Payload):
    expected_version: int
    token: str = Field(min_length=64, max_length=64, pattern="^[0-9a-fA-F]{64}$")


class TokenOnly(Payload):
    token: str


class ChangePassword(Payload):
    current_password: str
    password: Password


class Reauth(Payload):
    password: str


class SessionID(Payload):
    session_id: str


class Expected(Payload):
    expected_version: int


class Reassign(Payload):
    expected_version: int
    target_id: str


class Transfer(Payload):
    target_id: str
    expected_version: int


def csrf_token(cookie):
    return sha256(b"csrf:" + cookie.encode()).hexdigest()


def valid_write(request):
    cookie = request.cookies.get("jd_session")
    origin = request.app.state.public_origin or str(request.base_url).rstrip("/")
    supplied = request.headers.get("x-jd-session", "")
    return bool(cookie) and request.headers.get("origin") == origin and secrets.compare_digest(
        supplied.encode(), csrf_token(cookie).encode(),
    )


def set_cookie(response, request, value, seconds):
    response.set_cookie("jd_session", value, max_age=seconds, httponly=True, samesite="strict",
                        secure=bool(request.app.state.public_origin) or request.url.scheme == "https")


def create_accounts_router(database):
    router = APIRouter(prefix="/api")
    setup_code = os.environ.get("JD_SETUP_CODE", "")

    @router.get("/setup")
    def bootstrap(request: Request, response: Response):
        with database() as connection:
            accounts = Accounts(connection, request_id_for(request))
            accounts.authenticate(request.cookies.get("jd_session"))
            cookie = request.cookies.get("jd_session") if accounts.actor else None
            if cookie is None:
                cookie = secrets.token_urlsafe(32)
                set_cookie(response, request, cookie, 1800)
            result = {"initialized": accounts.initialized(), "csrf_token": csrf_token(cookie)}
            return {"user": None, "store": None, "pending_transfer": None, **result} if accounts.actor is None else {
                **accounts.identity(), **result
            }

    def write(path, action, model, operation, *, auth=False):
        def perform(request, response, body):
            with database() as connection:
                accounts = Accounts(connection, request_id_for(request), lock=True)
                accounts.cookie = request.cookies.get("jd_session")
                try:
                    if not valid_write(request):
                        raise Refused(403, "csrf_invalid", "请在本站刷新页面后重试")
                    if auth or action != AuditAction.ACCOUNT_INITIALIZED:
                        accounts.authenticate(request.cookies.get("jd_session"))
                        if not accounts.actor:
                            raise Refused(401, "login_required", "请先登录")
                    try:
                        data = model.model_validate_json(body)
                    except ValidationError:
                        raise Refused(422, "invalid_request", "请检查输入内容") from None
                    result = operation(accounts, data, **request.path_params)
                except Refused as error:
                    accounts.audit(action, error)
                    return JSONResponse({
                        "code": error.code, "message": error.message, "request_id": str(accounts.request_id),
                        "blockers": error.blockers,
                    }, status_code=error.status)
                accounts.audit(action)
                return result

        async def endpoint(request: Request, response: Response):
            return await run_in_threadpool(perform, request, response, await request.body())

        router.add_api_route(path, endpoint, methods=["POST"], name=action.value)

    write("/setup", AuditAction.ACCOUNT_INITIALIZED, Setup, lambda a, data: a.setup(data, setup_code))

    @router.post("/auth/login")
    async def login(request: Request, response: Response):
        with database() as connection:
            accounts = Accounts(connection, request_id_for(request), lock=True)
            try:
                if not valid_write(request):
                    raise Refused(403, "csrf_invalid", "请在本站刷新页面后重试")
                data = Login.model_validate_json(await request.body())
                accounts.login(data)
            except (Refused, ValidationError) as error:
                if isinstance(error, ValidationError):
                    error = Refused(422, "invalid_request", "请检查输入内容")
                accounts.audit(AuditAction.LOGIN, error)
                return JSONResponse({"code": error.code, "message": error.message,
                    "request_id": str(accounts.request_id), "blockers": []}, status_code=error.status)
            accounts.audit(AuditAction.LOGIN)
            set_cookie(response, request, accounts.new_cookie, 7 * 24 * 60 * 60)
            return {**accounts.identity(), "csrf_token": csrf_token(accounts.new_cookie)}

    @router.get("/auth/session")
    def current_session(request: Request, response: Response):
        with database() as connection:
            accounts = Accounts(connection, request_id_for(request))
            if not accounts.authenticate(request.cookies.get("jd_session")):
                return JSONResponse({"code": "login_required", "message": "请先登录",
                                     "request_id": str(accounts.request_id), "blockers": []}, status_code=401)
            result = accounts.identity()
            result["csrf_token"] = csrf_token(request.cookies["jd_session"])
            return result

    def account_write(path, action, model, operation):
        async def endpoint(request: Request, response: Response):
            with database() as connection:
                accounts = Accounts(connection, request_id_for(request), lock=True)
                accounts.cookie = request.cookies.get("jd_session")
                try:
                    if not valid_write(request):
                        raise Refused(403, "csrf_invalid", "请刷新页面后重试")
                    data = model.model_validate_json(await request.body())
                    result = operation(accounts, data)
                except (Refused, ValidationError) as error:
                    if isinstance(error, ValidationError):
                        error = Refused(422, "invalid_request", "请检查输入内容")
                    accounts.audit(action, error)
                    return JSONResponse({"code": error.code, "message": error.message,
                        "request_id": str(accounts.request_id), "blockers": error.blockers}, status_code=error.status)
                accounts.audit(action)
                if path in ("/auth/logout", "/auth/change-password"):
                    response.delete_cookie("jd_session", httponly=True, samesite="strict",
                                           secure=bool(request.app.state.public_origin) or request.url.scheme == "https")
                elif accounts.new_cookie:
                    set_cookie(response, request, accounts.new_cookie, 604800)
                return result
        router.add_api_route(path, endpoint, methods=["POST"])

    account_write("/invitations/accept", AuditAction.ACCOUNT_ACTIVATED, TokenPassword, accounts_accept := lambda a, d: a.accept_invitation(d))
    account_write("/auth/reset-password", AuditAction.PASSWORD_RESET, TokenPassword, lambda a, d: a.reset_password(d))
    account_write("/auth/logout", AuditAction.LOGOUT, Payload, lambda a, d: a.logout(a.cookie))
    account_write("/auth/change-password", AuditAction.PASSWORD_CHANGED, ChangePassword, lambda a, d: a.change_password(d))
    account_write("/auth/reauthenticate", AuditAction.REAUTHENTICATED, Reauth, lambda a, d: a.reauthenticate(d))
    @router.post("/auth/sessions/{session_id}/revoke")
    async def revoke_session(session_id: str, request: Request):
        with database() as connection:
            accounts = Accounts(connection, request_id_for(request), lock=True)
            accounts.cookie = request.cookies.get("jd_session")
            try:
                if not valid_write(request): raise Refused(403, "csrf_invalid", "请刷新页面后重试")
                accounts.authenticate(accounts.cookie)
                if not accounts.actor: raise Refused(401, "login_required", "请先登录")
                accounts.execute("UPDATE sessions SET revoked_at=now() WHERE id=%s AND user_id=%s",
                                 session_id, accounts.actor["id"])
                accounts.target = accounts.actor
            except Refused as error:
                accounts.audit(AuditAction.SESSION_REVOKED, error)
                return JSONResponse({"code": error.code, "message": error.message,
                    "request_id": str(accounts.request_id), "blockers": []}, status_code=error.status)
            accounts.audit(AuditAction.SESSION_REVOKED)
            return {"ok": True}

    @router.get("/auth/sessions")
    def sessions(request: Request):
        with database() as connection:
            accounts = Accounts(connection, request_id_for(request))
            accounts.cookie = request.cookies.get("jd_session")
            try:
                return accounts.list_sessions()
            except Refused as error:
                return JSONResponse({"code": error.code, "message": error.message,
                    "request_id": str(accounts.request_id), "blockers": []}, status_code=error.status)

    @router.get("/members")
    def members(request: Request):
        with database() as connection:
            accounts = Accounts(connection, request_id_for(request))
            accounts.cookie = request.cookies.get("jd_session")
            try:
                return accounts.members()
            except Refused as error:
                return JSONResponse({"code": error.code, "message": error.message,
                    "request_id": str(accounts.request_id), "blockers": []}, status_code=error.status)

    account_write("/members", AuditAction.INVITATION_CREATED, Member, lambda a, d: a.invite(d))

    @router.post("/members/{member_id}/invite")
    async def member_invite(member_id: str, request: Request):
        return await _member_token(request, member_id, False)

    @router.post("/members/{member_id}/reset-password")
    async def member_reset(member_id: str, request: Request):
        return await _member_token(request, member_id, True)

    @router.post("/members/{member_id}/revoke-invitation")
    async def revoke_invitation(member_id: str, request: Request):
        return await _member_revoke(member_id, request, False)

    @router.post("/members/{member_id}/revoke-reset")
    async def revoke_reset(member_id: str, request: Request):
        return await _member_revoke(member_id, request, True)

    async def _member_revoke(member_id, request, reset):
        with database() as connection:
            accounts = Accounts(connection, request_id_for(request), lock=True)
            accounts.cookie = request.cookies.get("jd_session")
            action = AuditAction.PASSWORD_RESET if reset else AuditAction.INVITATION_REVOKED
            try:
                if not valid_write(request): raise Refused(403, "csrf_invalid", "请刷新页面后重试")
                data = Expected.model_validate_json(await request.body())
                user = accounts.one("SELECT version FROM users WHERE store_id=%s AND id=%s",
                                    accounts.store_id, member_id)
                if not user or user["version"] != data.expected_version:
                    raise Refused(409, "version_conflict", "成员资料已更新")
                result = accounts.revoke_token(member_id, reset=reset)
            except (Refused, ValidationError) as error:
                if isinstance(error, ValidationError): error = Refused(422, "invalid_request", "请求内容无效")
                accounts.audit(action, error)
                return JSONResponse({"code": error.code, "message": error.message,
                    "request_id": str(accounts.request_id), "blockers": error.blockers}, status_code=error.status)
            accounts.audit(action)
            return result

    async def _member_token(request, member_id, reset):
        with database() as connection:
            accounts = Accounts(connection, request_id_for(request), lock=True)
            accounts.cookie = request.cookies.get("jd_session")
            try:
                if not valid_write(request):
                    raise Refused(403, "csrf_invalid", "请刷新页面后重试")
                data = IssueToken.model_validate_json(await request.body())
                result = accounts.issue_invitation(member_id, data, reset=reset)
            except (Refused, ValidationError) as error:
                if isinstance(error, ValidationError): error = Refused(422, "invalid_request", "请检查输入内容")
                accounts.audit(AuditAction.PASSWORD_RESET if reset else AuditAction.INVITATION_CREATED, error)
                return JSONResponse({"code": error.code, "message": error.message, "request_id": str(accounts.request_id), "blockers": error.blockers}, status_code=error.status)
            accounts.audit(AuditAction.PASSWORD_RESET if reset else AuditAction.INVITATION_CREATED)
            return result

    @router.post("/members/{member_id}/disable")
    async def member_disable(member_id: str, request: Request):
        return await _member_status(request, member_id, False)

    @router.post("/members/{member_id}/enable")
    async def member_enable(member_id: str, request: Request):
        return await _member_status(request, member_id, True)

    async def _member_status(request, member_id, enabled):
        with database() as connection:
            accounts = Accounts(connection, request_id_for(request), lock=True)
            accounts.cookie = request.cookies.get("jd_session")
            try:
                if not valid_write(request): raise Refused(403, "csrf_invalid", "请刷新页面后重试")
                data = Expected.model_validate_json(await request.body())
                result = accounts.set_member_status(member_id, data, enabled)
            except (Refused, ValidationError) as error:
                if isinstance(error, ValidationError): error = Refused(422, "invalid_request", "请检查输入内容")
                accounts.audit(AuditAction.MEMBER_DISABLED, error)
                return JSONResponse({"code": error.code, "message": error.message, "request_id": str(accounts.request_id), "blockers": error.blockers}, status_code=error.status)
            accounts.audit(AuditAction.MEMBER_DISABLED)
            return result

    @router.get("/members/{member_id}/impact")
    def member_impact(member_id: str, request: Request):
        with database() as connection:
            accounts = Accounts(connection, request_id_for(request))
            accounts.cookie = request.cookies.get("jd_session")
            try: return accounts.member_impact(member_id)
            except Refused as error: return JSONResponse({"code": error.code, "message": error.message, "request_id": str(accounts.request_id), "blockers": []}, status_code=error.status)

    @router.post("/members/{member_id}/reassign")
    async def member_reassign(member_id: str, request: Request):
        with database() as connection:
            accounts = Accounts(connection, request_id_for(request), lock=True)
            accounts.cookie = request.cookies.get("jd_session")
            try:
                if not valid_write(request): raise Refused(403, "csrf_invalid", "请刷新页面后重试")
                data = Reassign.model_validate_json(await request.body())
                result = accounts.reassign_member(member_id, data)
            except (Refused, ValidationError) as error:
                if isinstance(error, ValidationError): error = Refused(422, "invalid_request", "请求内容无效")
                accounts.audit(AuditAction.MEMBER_ROLE_CHANGED, error)
                return JSONResponse({"code": error.code, "message": error.message,
                    "request_id": str(accounts.request_id), "blockers": error.blockers}, status_code=error.status)
            accounts.audit(AuditAction.MEMBER_ROLE_CHANGED)
            return result

    account_write("/owner-transfers", AuditAction.OWNER_TRANSFER_REQUESTED, Transfer, lambda a, d: a.request_transfer(d))

    @router.post("/owner-transfers/{transfer_id}/accept")
    async def accept_transfer(transfer_id: str, request: Request):
        with database() as connection:
            accounts = Accounts(connection, request_id_for(request), lock=True)
            accounts.cookie = request.cookies.get("jd_session")
            try:
                if not valid_write(request): raise Refused(403, "csrf_invalid", "请刷新页面后重试")
                result = accounts.accept_transfer(transfer_id)
            except Refused as error:
                accounts.audit(AuditAction.OWNER_TRANSFERRED, error)
                return JSONResponse({"code": error.code, "message": error.message, "request_id": str(accounts.request_id), "blockers": error.blockers}, status_code=error.status)
            accounts.audit(AuditAction.OWNER_TRANSFERRED)
            return result
    @router.post("/owner-transfers/{transfer_id}/cancel")
    async def cancel_transfer(transfer_id: str, request: Request):
        with database() as connection:
            accounts = Accounts(connection, request_id_for(request), lock=True)
            accounts.cookie = request.cookies.get("jd_session")
            try:
                if not valid_write(request): raise Refused(403, "csrf_invalid", "请刷新页面后重试")
                result = accounts.cancel_transfer(transfer_id)
            except Refused as error:
                accounts.audit(AuditAction.OWNER_TRANSFER_REQUESTED, error)
                return JSONResponse({"code": error.code, "message": error.message,
                    "request_id": str(accounts.request_id), "blockers": []}, status_code=error.status)
            accounts.audit(AuditAction.OWNER_TRANSFER_REQUESTED)
            return result
    return router
