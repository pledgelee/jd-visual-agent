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
                try:
                    if not valid_write(request):
                        raise Refused(403, "csrf_invalid", "请在本站刷新页面后重试")
                    if auth:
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
    return router
