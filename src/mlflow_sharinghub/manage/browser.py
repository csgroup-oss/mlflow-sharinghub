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

"""Browser workspace-management routes and MLflow Workspaces button."""

from __future__ import annotations

from html import escape
from http import HTTPStatus
from typing import TYPE_CHECKING

from flask import Blueprint, Flask, render_template, url_for

from mlflow_sharinghub.services import current_user

if TYPE_CHECKING:
    from werkzeug.wrappers import Response

_MAX_UI_SHELL_BYTES = 64 * 1024

manage_blueprint = Blueprint(
    "sharinghub_manage",
    __name__,
    template_folder="templates",
    static_folder="static",
    static_url_path="/manage-assets",
)


@manage_blueprint.get("/manage")
def index() -> str:
    """Render only workspaces manageable by the authenticated user."""
    user = current_user()
    root_url = url_for("sharinghub_manage.index").removesuffix("/manage")
    api_base = f"{root_url}/api/3.0/mlflow/workspaces/"
    return render_template(
        "manage/index.html",
        workspaces=user.store.list_manageable_workspaces_for_user(user),
        api_base=api_base,
        auth_url=f"{root_url}/auth",
        mlflow_home_url=f"{root_url}/",
    )


def register_manage_routes(app: Flask, prefix: str = "") -> None:
    """Register the management page and inject its Workspaces button."""
    app.register_blueprint(manage_blueprint, url_prefix=prefix or None)

    @app.after_request
    def inject_manage_script(response: Response) -> Response:
        if response.mimetype != "text/html" or response.status_code != HTTPStatus.OK:
            return response
        if (
            response.content_length is None
            or response.content_length > _MAX_UI_SHELL_BYTES
        ):
            return response
        response.direct_passthrough = False
        body = response.get_data()
        if b'id="root"' not in body or b"</body>" not in body:
            return response
        marker = b"data-sharinghub-manage-button"
        if marker in body:
            return response
        script_url = escape(
            url_for("sharinghub_manage.static", filename="workspaces-page.js"),
            quote=True,
        )
        manage_path = url_for("sharinghub_manage.index")
        manage_url = escape(manage_path, quote=True)
        script = (
            f'<script defer src="{script_url}" data-manage-url="{manage_url}" '
            "data-sharinghub-manage-button></script>"
        ).encode()
        response.set_data(body.replace(b"</body>", script + b"</body>", 1))
        response.headers.pop("ETag", None)
        return response
