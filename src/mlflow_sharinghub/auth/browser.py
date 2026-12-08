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

"""Browser login routes and server-side session management."""

from __future__ import annotations

import stat
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlencode

from authlib.integrations.flask_client import OAuth
from cachelib import FileSystemCache
from flask import (
    Blueprint,
    Flask,
    current_app,
    make_response,
    redirect,
    session,
    url_for,
)
from flask_session import Session
from mlflow.exceptions import MlflowException
from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Response

from mlflow_sharinghub import __version__
from mlflow_sharinghub.config import Settings


def _settings(app: Flask) -> Settings:
    settings = app.config.get("SHARINGHUB_SETTINGS")
    if not isinstance(settings, Settings):
        msg = "SharingHub authentication settings are not initialized"
        raise TypeError(msg)
    return settings


def _oauth() -> OAuth:
    return current_app.extensions["sharinghub_oauth"]


def _service_root() -> str:
    return url_for("sharinghub_auth.index").removesuffix("/auth/")


auth_blueprint = Blueprint("sharinghub_auth", __name__, template_folder="templates")


def _login_page(
    app: Flask,
    settings: Settings,
    root: str,
    *,
    show_back: bool = False,
    show_logout: bool = False,
) -> str:
    return app.jinja_env.get_template("auth/index.html").render(
        plugin_version=__version__,
        gitlab=settings.gitlab_url,
        sharinghub=settings.sharinghub_url,
        gitlab_login=(
            f"{root}/auth/login/gitlab"
            if settings.gitlab_url
            and settings.gitlab_oauth_client_id
            and not show_logout
            else None
        ),
        sharinghub_login=(
            f"{root}/auth/login/sharinghub"
            if settings.sharinghub_url and not show_logout
            else None
        ),
        back=f"{root}/" if show_back else None,
        logout=f"{root}/auth/logout" if show_logout else None,
    )


@auth_blueprint.get("/auth")
@auth_blueprint.get("/auth/")
def index() -> Response:
    """Render the available browser login choices."""
    settings = _settings(current_app)
    if not (
        (settings.gitlab_url and settings.gitlab_oauth_client_id)
        or settings.sharinghub_url
    ):
        return Response("No browser authentication provider is configured", 503)
    return Response(
        _login_page(
            current_app,
            settings,
            _service_root(),
            show_back=True,
            show_logout=bool(session.get("auth")),
        ),
        content_type="text/html; charset=utf-8",
    )


@auth_blueprint.get("/auth/login")
def login() -> Response:
    """Choose GitLab OIDC first, then the legacy SharingHub redirect."""
    settings = _settings(current_app)
    if settings.gitlab_url and settings.gitlab_oauth_client_id:
        return gitlab_login()
    return sharinghub_login()


@auth_blueprint.get("/auth/login/gitlab")
def gitlab_login() -> Response:
    """Start GitLab's OpenID Connect authorization flow."""
    client = _oauth().create_client("gitlab")
    if client is None:
        return Response("GitLab OpenID Connect is not configured", 404)
    session.pop("auth", None)
    callback = url_for("sharinghub_auth.authorize", _external=True)
    return make_response(client.authorize_redirect(callback))


@auth_blueprint.get("/auth/login/sharinghub")
def sharinghub_login() -> Response:
    """Redirect to SharingHub's legacy browser login."""
    settings = _settings(current_app)
    if not settings.sharinghub_url:
        return Response("SharingHub authentication is not configured", 404)
    callback = url_for("sharinghub_auth.index", _external=True)
    target = (
        f"{settings.sharinghub_url}/api/auth/login?"
        f"{urlencode({'redirect_uri': callback})}"
    )
    return redirect(target)


@auth_blueprint.get("/auth/authorize")
def authorize() -> Response:
    """Store the GitLab OAuth access token in the server-side session."""
    client = _oauth().create_client("gitlab")
    if client is None:
        return Response("GitLab OpenID Connect is not configured", 404)
    token = client.authorize_access_token()
    access_token = token.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        msg = "GitLab did not return an access token"
        raise MlflowException.invalid_parameter_value(msg)
    session["auth"] = {
        "access_token": access_token,
        "refresh_token": token.get("refresh_token"),
    }
    session.permanent = True
    if _settings(current_app).login_auto_redirect:
        destination = f"{_service_root()}/"
    else:
        destination = url_for("sharinghub_auth.index")
    return redirect(destination)


@auth_blueprint.get("/auth/logout")
def logout() -> Response:
    """Clear the server-side login session."""
    session.clear()
    return redirect(url_for("sharinghub_auth.index"))


def register_auth_routes(app: Flask, settings: Settings, prefix: str = "") -> None:
    """Configure server-side sessions and the legacy browser login routes."""
    session_dir = Path(settings.session_dir)
    session_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if session_dir.resolve() in {Path("/"), Path.cwd()}:
        msg = "MLFLOW_SHARINGHUB_SESSION_DIR must not be a filesystem or working directory"
        raise ValueError(msg)
    if stat.S_IMODE(session_dir.stat().st_mode) & 0o077:
        msg = "MLFLOW_SHARINGHUB_SESSION_DIR must be accessible only to its owner"
        raise PermissionError(msg)
    app.secret_key = settings.secret_key
    app.config["SHARINGHUB_SETTINGS"] = settings
    app.config.update(
        SESSION_TYPE="cachelib",
        SESSION_CACHELIB=FileSystemCache(
            threshold=500,
            cache_dir=settings.session_dir,
            mode=0o600,
        ),
        SESSION_PERMANENT=True,
        SESSION_SERIALIZATION_FORMAT="json",
        PERMANENT_SESSION_LIFETIME=timedelta(seconds=7200),
        SESSION_COOKIE_NAME="mlflow-session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SECURE=settings.session_cookie_secure,
        SESSION_COOKIE_SAMESITE="Lax",
    )
    Session(app)
    oauth = OAuth(app)
    app.extensions["sharinghub_oauth"] = oauth
    if settings.gitlab_url and settings.gitlab_oauth_client_id:
        oauth.register(
            name="gitlab",
            client_id=settings.gitlab_oauth_client_id,
            client_secret=settings.gitlab_oauth_client_secret,
            server_metadata_url=(
                f"{settings.gitlab_url}/.well-known/openid-configuration"
            ),
            client_kwargs={
                "scope": "openid email profile read_user read_api",
                "timeout": settings.timeout,
            },
        )
    app.register_blueprint(auth_blueprint, url_prefix=prefix or None)


def _session_data(flask_app: Flask, cookie_header: str | None) -> dict[str, object]:
    """Read the server-side Flask session for WSGI and ASGI requests alike."""
    if not cookie_header:
        return {}
    builder = EnvironBuilder(path="/", headers=[("Cookie", cookie_header)])
    environ = builder.get_environ()
    flask_request = flask_app.request_class(environ)
    try:
        auth_session = flask_app.session_interface.open_session(
            flask_app, flask_request
        )
        value = auth_session.get("auth", {}) if auth_session is not None else {}
        return value if isinstance(value, dict) else {}
    finally:
        flask_request.close()
        builder.close()
