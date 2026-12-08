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

"""Plugin-owned workspace policy, using native MLflow entities and SQL stores."""

from __future__ import annotations

from typing import TYPE_CHECKING

from flask import Flask, Response, jsonify, request
from mlflow.entities import Workspace
from mlflow.entities.workspace import WorkspaceDeletionMode
from mlflow.exceptions import MlflowException
from mlflow.server.security import get_allowed_origins, init_security_middleware
from mlflow.server.security_utils import should_block_cors_request
from werkzeug.exceptions import HTTPException

from mlflow_sharinghub.auth import response_for_error
from mlflow_sharinghub.provider.base import AccessLevel
from mlflow_sharinghub.services import current_user

if TYPE_CHECKING:
    from collections.abc import Iterable

    from _typeshed.wsgi import StartResponse, WSGIApplication, WSGIEnvironment


def _payload(name: str | None) -> Workspace:
    data: object = request.get_json()
    if not isinstance(data, dict):
        msg = "Expected a JSON object"
        raise MlflowException.invalid_parameter_value(msg)
    allowed = {"description", "default_artifact_root", "trace_archival_config"}
    if name is None:
        allowed.add("name")
    if data.keys() - allowed or not data:
        msg = "Unknown or missing workspace fields"
        raise MlflowException.invalid_parameter_value(msg)
    for key in ("name", "description", "default_artifact_root"):
        if key in data and not isinstance(data[key], str):
            msg = f"'{key}' must be a string"
            raise MlflowException.invalid_parameter_value(msg)
    archival = data.get("trace_archival_config")
    if "trace_archival_config" in data and (
        not isinstance(archival, dict)
        or not archival
        or archival.keys() - {"location", "retention"}
        or any(not isinstance(value, str) for value in archival.values())
    ):
        msg = "Invalid trace_archival_config"
        raise MlflowException.invalid_parameter_value(msg)
    if name is None and not data.get("name"):
        msg = "Workspace name is required"
        raise MlflowException.invalid_parameter_value(msg)
    return Workspace.from_dict({**data, "name": name or data["name"]})


def _workspace_dict(workspace: Workspace) -> dict[str, object]:
    return {
        key: value for key, value in workspace.to_dict().items() if value is not None
    }


def _control_app(name: str) -> Flask:
    app = Flask(f"{__name__}.{name}")
    app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
    init_security_middleware(app)

    @app.before_request
    def check_origin() -> Response | None:
        if should_block_cors_request(
            request.headers.get("Origin", ""), request.method, get_allowed_origins()
        ):
            return Response("Cross-origin state changes are not allowed", status=403)
        return None

    @app.errorhandler(MlflowException)
    def mlflow_error(exc: MlflowException) -> Response:
        return app.make_response(response_for_error(exc))

    @app.errorhandler(HTTPException)
    def http_error(exc: HTTPException) -> Response:
        response = jsonify({"error_code": "BAD_REQUEST", "message": exc.description})
        response.status_code = exc.code or 500
        return response

    return app


def create_control_app() -> Flask:
    """Serve project-role workspace management without server-admin escalation."""
    app = _control_app("workspaces")

    @app.route("/", methods=["GET", "POST"], strict_slashes=False)
    def workspaces() -> Response:
        user = current_user()
        if request.method == "GET":
            return jsonify(
                {
                    "workspaces": [
                        _workspace_dict(workspace)
                        for workspace in user.store.list_workspaces_for_user(user)
                    ]
                }
            )
        workspace = user.store.create_workspace_for_user(user, _payload(None))
        response = jsonify({"workspace": _workspace_dict(workspace)})
        response.status_code = 201
        return response

    @app.route("/<name>", methods=["GET", "PATCH", "DELETE"])
    def workspace(name: str) -> Response:
        user = current_user()
        if request.method == "GET":
            result = user.store.get_workspace_for_user(user, name)
        elif request.method == "PATCH":
            result = user.store.update_workspace_for_user(user, _payload(name))
        else:
            try:
                mode = WorkspaceDeletionMode(request.args.get("mode", "RESTRICT"))
            except ValueError as exc:
                msg = "Invalid workspace deletion mode"
                raise MlflowException.invalid_parameter_value(msg) from exc
            user.store.delete_workspace_for_user(user, name, mode)
            return Response(status=204)
        return jsonify({"workspace": _workspace_dict(result)})

    return app


def create_permissions_app() -> Flask:
    """Present current provider-derived permissions to the unmodified MLflow UI."""
    app = _control_app("permissions")

    @app.route("/permissions", methods=["GET"])
    def permissions() -> Response:
        user = current_user()
        rows: list[dict[str, object]] = []
        for workspace in user.store.list_workspaces_for_user(user):
            level = user.levels[workspace.name]
            role_name = (
                "sharinghub-v1-write"
                if level >= AccessLevel.DEVELOPER
                else "sharinghub-v1-read"
            )
            rows.append(
                {
                    "role_id": 1 if level >= AccessLevel.DEVELOPER else 2,
                    "role_name": role_name,
                    "workspace": workspace.name,
                    "resource_type": "workspace",
                    "resource_pattern": "*",
                    "permission": "USE",
                }
            )
        return jsonify({"is_admin": False, "permissions": rows})

    return app


class ControlMount:
    """Normalize mount roots without redirecting native workspace POST requests."""

    def __init__(self, app: WSGIApplication) -> None:
        self.app = app

    def __call__(
        self, environ: WSGIEnvironment, start_response: StartResponse
    ) -> Iterable[bytes]:
        """Dispatch empty mount paths without a redirect."""
        environment = environ.copy()
        environment["PATH_INFO"] = environment.get("PATH_INFO") or "/"
        return self.app(environment, start_response)
