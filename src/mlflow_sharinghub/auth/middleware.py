# Copyright 2026 CS GROUP
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Request authentication and workspace authorization middleware."""

from __future__ import annotations

import re
from http import HTTPStatus
from typing import TYPE_CHECKING

import anyio
from fastapi.responses import Response as ASGIResponse
from mlflow.exceptions import MlflowException
from mlflow.protos.databricks_pb2 import FEATURE_DISABLED, PERMISSION_DENIED
from werkzeug.datastructures import Authorization
from werkzeug.http import parse_cookie
from werkzeug.wrappers import Request, Response

from mlflow_sharinghub.auth.browser import _login_page, _session_data, _settings
from mlflow_sharinghub.provider.base import AccessLevel, ProviderError
from mlflow_sharinghub.services import request_user

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping

    from _typeshed.wsgi import StartResponse, WSGIApplication, WSGIEnvironment
    from flask import Flask
    from starlette.types import ASGIApp, Receive, Scope, Send

    from mlflow_sharinghub.services import SharinghubWorkspaceProvider, User

_DEFERRED = re.compile(
    r"(?:^|/)(?:assistant|jobs|prompt-optimization)(?:/|$)"
    r"|/mlflow/(?:scorers?/invoke|scorers/online-configs?|genai/evaluate/invoke|"
    r"issues/invoke|issues/detection|issues/schedule|demo)(?:/|$)"
)
_USER_BOOTSTRAP = re.compile(r"/mlflow/users/current(?:/permissions)?$")
_CONTROL = re.compile(
    r"/(?:api|ajax-api)/3\.0/mlflow/(?:workspaces(?:/|$)|users/current/permissions$)"
)
_DATA = re.compile(
    r"^/(?:api/|ajax-api/|gateway/|v1/traces|graphql|get-artifact|model-versions/get-artifact)"
)
_HEALTH = {"/health", "/ping"}
_AUTH_ROUTES = {"/auth", "/auth/"}
_ALTERNATE_AUTH = {
    "x-mlflow-assistant-delegation",
    "x-mlflow-job-authorization",
}
_IDENTITY_HEADERS = {
    "authorization",
    "x-mlflow-authorization",
    "x-mlflow-workspace",
    "x-gitlab-token",
}
_READ_POST_SUFFIXES = {
    "get",
    "get-artifact",
    "get-by-name",
    "get-download-uri",
    "get-history",
    "get-history-bulk",
    "get-history-bulk-interval",
    "get-latest-versions",
    "get-online-trace-details",
    "get-trace-artifact",
    "info",
    "list",
    "list-associated-models",
    "list-artifacts",
    "search",
    "search-datasets",
    "search-evaluation-datasets",
    "search-model-versions",
    "search-traces",
    "query",
    "validate",
    "compare",
    "calculate-filter-correlation",
    "batchgetinfos",
    "metrics",
    "preview",
    "resolve",
    "download",
    "presigned-download-url",
    "presigned",
    "artifacts",
}


def _is_auth_route(path: str) -> bool:
    return path in _AUTH_ROUTES or path.startswith("/auth/")


def _minimum_access_level(method: str, path: str) -> AccessLevel:
    """Treat unknown POST operations as writes so new routes fail closed."""
    if method in {"GET", "HEAD"}:
        return AccessLevel.GUEST
    suffix = path.rstrip("/").rsplit("/", 1)[-1].lower()
    return (
        AccessLevel.GUEST
        if method == "POST" and suffix in _READ_POST_SUFFIXES
        else AccessLevel.DEVELOPER
    )


def _asgi_headers(raw: Iterable[tuple[bytes, bytes]]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for name, value in raw:
        key = name.decode("latin-1").lower()
        if key == "cookie" and key in headers:
            headers[key] = f"{headers[key]}; {value.decode('latin-1')}"
            continue
        if key in _IDENTITY_HEADERS and key in headers:
            msg = "Duplicate authentication or workspace headers are not allowed"
            raise MlflowException.invalid_parameter_value(msg)
        headers[key] = value.decode("latin-1")
    return headers


def normalized_path(path: str, prefix: str) -> str:
    """Apply the configured static prefix only at a path boundary."""
    if prefix and path.startswith(f"{prefix}/"):
        return path[len(prefix) :]
    return "/" if prefix and path == prefix else path


def is_control(path: str) -> bool:
    """Identify plugin-owned workspace and advisory-permission endpoints."""
    return _CONTROL.fullmatch(path) is not None or (
        re.fullmatch(r"/(?:api|ajax-api)/3\.0/mlflow/workspaces(?:/[^/]+)?/?", path)
        is not None
    )


def prepare_user(
    store: SharinghubWorkspaceProvider,
    headers: Mapping[str, str],
    path: str,
    method: str = "GET",
    session_data: Mapping[str, object] | None = None,
) -> User:
    """Authenticate and enforce workspace membership before native handlers run."""
    if any(name in headers for name in _ALTERNATE_AUTH):
        msg = "Internal Assistant/job credentials are not supported"
        raise MlflowException(msg, PERMISSION_DENIED)
    control = is_control(path)
    deferred = _DEFERRED.search(path) is not None
    managed = (
        (
            re.search(r"/mlflow/users(?:/|$)", path) is not None
            and _USER_BOOTSTRAP.search(path) is None
        )
        or re.search(r"/mlflow/roles(?:/|$)", path) is not None
        or path == "/signup"
        or ("/permissions/" in path and _USER_BOOTSTRAP.search(path) is None)
    )
    authentication_headers = dict(headers)
    if control or deferred or managed:
        authentication_headers.pop("x-mlflow-workspace", None)
    user = store.authenticate(authentication_headers, session_data)
    if deferred:
        msg = "Server-side jobs and Assistant are not supported by SharingHub"
        raise MlflowException(msg, FEATURE_DISABLED)
    if managed:
        msg = "Permissions and identities are managed by the project provider"
        raise MlflowException(msg, PERMISSION_DENIED)
    bootstrap = path.endswith("/mlflow/server-info") or _USER_BOOTSTRAP.search(path)
    if _DATA.match(path) and not control and not bootstrap:
        if not user.workspace:
            msg = "Select an explicit project workspace"
            raise MlflowException.invalid_parameter_value(msg)
        store.level(user, user.workspace, _minimum_access_level(method, path))
    return user


def response_for_error(exc: MlflowException) -> Response:
    """Preserve native MLflow error shape and provider retry semantics."""
    response = Response(
        exc.serialize_as_json(),  # type: ignore[no-untyped-call]
        status=(
            403 if exc.error_code == "FEATURE_DISABLED" else exc.get_http_status_code()  # type: ignore[no-untyped-call]
        ),
        content_type="application/json",
    )
    if response.status_code == HTTPStatus.UNAUTHORIZED:
        response.headers["WWW-Authenticate"] = (
            'Bearer realm="sharinghub", charset="UTF-8"'
        )
    if isinstance(exc, ProviderError) and exc.retry_after is not None:
        response.headers["Retry-After"] = str(exc.retry_after)
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


def _authentication_response(
    exc: MlflowException,
    headers: Mapping[str, str],
    path: str,
    prefix: str,
    flask_app: Flask,
) -> Response:
    if exc.error_code != "UNAUTHENTICATED":
        return response_for_error(exc)
    accepts_html = "text/html" in headers.get("accept", "")
    if accepts_html and not _DATA.match(path):
        settings = _settings(flask_app)
        if settings.login_auto_redirect:
            response = Response(status=302)
            response.headers["Location"] = f"{prefix}/auth/login"
            return response
        return Response(
            _login_page(flask_app, settings, prefix),
            status=401,
            content_type="text/html; charset=utf-8",
        )
    return response_for_error(exc)


def forwarded_headers(
    headers: Mapping[str, str], user: User, path: str
) -> dict[str, str]:
    """Keep plugin credentials from reaching MLflow handlers or model gateways."""
    result = dict(headers)
    result.pop("x-gitlab-token", None)
    result.pop("x-mlflow-authorization", None)
    authorization = Authorization.from_header(result.get("authorization"))
    if authorization is not None and user.token in (
        authorization.token,
        authorization.password,
    ):
        result.pop("authorization", None)
    cookies = parse_cookie(result.get("cookie", ""))
    if user.auth_mode == "sharinghub-cookie":
        cookies.pop(user.store.settings.sharinghub_session_cookie, None)
        if cookies:
            result["cookie"] = "; ".join(
                f"{name}={value}" for name, value in cookies.items()
            )
        else:
            result.pop("cookie", None)
    if path.startswith("/gateway/"):
        result.pop("cookie", None)
    if is_control(path):
        result.pop("x-mlflow-workspace", None)
    return result


def _proxy_environment(environ: WSGIEnvironment) -> WSGIEnvironment:
    """Apply the legacy reverse-proxy scheme and script-name headers."""
    environment = environ.copy()
    scheme = environment.get("HTTP_X_FORWARDED_PROTO", "").split(",", 1)[0].strip()
    if scheme in {"http", "https"}:
        environment["wsgi.url_scheme"] = scheme
    script_name = environment.get("HTTP_X_SCRIPT_NAME", "").rstrip("/")
    if script_name.startswith("/") and not script_name.startswith("//"):
        environment["SCRIPT_NAME"] = script_name
    return environment


def _proxy_scope(scope: Scope) -> Scope:
    """Apply the legacy reverse-proxy scheme and script-name headers to ASGI."""
    child_scope = dict(scope)
    headers = {
        name.decode("latin-1").lower(): value.decode("latin-1")
        for name, value in scope["headers"]
    }
    scheme = headers.get("x-forwarded-proto", "").split(",", 1)[0].strip()
    if scheme in {"http", "https"}:
        child_scope["scheme"] = scheme
    script_name = headers.get("x-script-name", "").rstrip("/")
    if script_name.startswith("/") and not script_name.startswith("//"):
        child_scope["root_path"] = script_name
    return child_scope


class SharingHubWSGI:
    """Establish request context before native Flask workspace resolution."""

    def __init__(
        self,
        app: WSGIApplication,
        store: SharinghubWorkspaceProvider,
        flask_app: Flask,
        prefix: str = "",
    ) -> None:
        self.app = app
        self.store = store
        self.flask_app = flask_app
        self.prefix = prefix

    def __call__(
        self, environ: WSGIEnvironment, start_response: StartResponse
    ) -> Iterator[bytes]:
        """Bind context through iteration and clear it even on streaming errors."""
        environment = _proxy_environment(environ)
        path = normalized_path(environment.get("PATH_INFO", "/"), self.prefix)
        if (
            request_user.get() is not None
            or path in _HEALTH
            or _is_auth_route(path)
            or environment["REQUEST_METHOD"] == "OPTIONS"
        ):
            yield from self.app(environment, start_response)
            return
        headers = {key.lower(): value for key, value in Request(environment).headers}
        session_data = _session_data(self.flask_app, headers.get("cookie"))
        try:
            user = prepare_user(
                self.store,
                headers,
                path,
                environment["REQUEST_METHOD"],
                session_data,
            )
        except MlflowException as exc:
            yield from _authentication_response(
                exc,
                headers,
                path,
                environment.get("SCRIPT_NAME", "").rstrip("/") + self.prefix,
                self.flask_app,
            )(environment, start_response)
            return
        context_token = request_user.set(user)
        try:
            forwarded = forwarded_headers(headers, user, path)
            for name in headers.keys() - forwarded.keys():
                environment.pop(f"HTTP_{name.upper().replace('-', '_')}", None)
            for name, value in forwarded.items():
                if headers.get(name) != value:
                    environment[f"HTTP_{name.upper().replace('-', '_')}"] = value
            iterator = self.app(environment, start_response)
            try:
                yield from iterator
            finally:
                if hasattr(iterator, "close"):
                    iterator.close()
        finally:
            request_user.reset(context_token)


class SharingHubASGI:
    """Protect native FastAPI as well as requests later mounted into Flask."""

    def __init__(
        self,
        app: ASGIApp,
        store: SharinghubWorkspaceProvider,
        flask_app: Flask,
        prefix: str = "",
    ) -> None:
        self.app = app
        self.store = store
        self.flask_app = flask_app
        self.prefix = prefix

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Authenticate before native workspace middleware and preserve async context."""
        scope = _proxy_scope(scope)
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = normalized_path(scope["path"], self.prefix)
        if path in _HEALTH or _is_auth_route(path) or scope["method"] == "OPTIONS":
            await self.app(scope, receive, send)
            return
        try:
            headers = _asgi_headers(scope["headers"])
            session_data = _session_data(self.flask_app, headers.get("cookie"))
            user = await anyio.to_thread.run_sync(
                prepare_user,
                self.store,
                headers,
                path,
                scope["method"],
                session_data,
            )
        except MlflowException as exc:
            error = _authentication_response(
                exc,
                headers if "headers" in locals() else {},
                path,
                scope.get("root_path", "").rstrip("/") + self.prefix,
                self.flask_app,
            )
            await ASGIResponse(
                error.get_data(),
                status_code=error.status_code,
                headers=dict(error.headers),
            )(scope, receive, send)
            return
        context_token = request_user.set(user)
        try:
            forwarded = forwarded_headers(headers, user, path)
            child_scope = dict(scope)
            child_scope["headers"] = [
                (name.encode("latin-1"), value.encode("latin-1"))
                for name, value in forwarded.items()
            ]
            await self.app(child_scope, receive, send)
        finally:
            request_user.reset(context_token)
