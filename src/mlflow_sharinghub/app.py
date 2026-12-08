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

"""MLflow application entry point."""

import os
from typing import TYPE_CHECKING

from fastapi import FastAPI
from flask import Flask
from mlflow.server import app as mlflow_app
from mlflow.server.fastapi_app import create_fastapi_app
from werkzeug.middleware.dispatcher import DispatcherMiddleware

from mlflow_sharinghub.auth import (
    SharingHubASGI,
    SharingHubWSGI,
    register_auth_routes,
)
from mlflow_sharinghub.config import validate_server_configuration
from mlflow_sharinghub.control import (
    ControlMount,
    create_control_app,
    create_permissions_app,
)
from mlflow_sharinghub.manage import register_manage_routes
from mlflow_sharinghub.services import get_services

if TYPE_CHECKING:
    from _typeshed.wsgi import WSGIApplication


def create_app(app: Flask = mlflow_app) -> Flask | FastAPI:
    """Compose legacy browser/API auth with project-aware workspace policy."""
    service = get_services()
    validate_server_configuration(service.settings)
    existing = app.extensions.get("sharinghub")
    if isinstance(existing, (Flask, FastAPI)):
        return existing
    prefix = os.environ.get("_MLFLOW_STATIC_PREFIX", "").rstrip("/")
    register_auth_routes(app, service.settings, prefix)
    register_manage_routes(app, prefix)
    control = ControlMount(create_control_app().wsgi_app)
    permissions = ControlMount(create_permissions_app().wsgi_app)
    mounts: dict[str, WSGIApplication] = {
        f"{prefix}/{api}/3.0/mlflow/{suffix}": application
        for api in ("api", "ajax-api")
        for suffix, application in (
            ("workspaces", control),
            ("users/current", permissions),
        )
    }
    app.wsgi_app = SharingHubWSGI(  # type: ignore[method-assign]
        DispatcherMiddleware(app.wsgi_app, mounts), service, app, prefix
    )

    if os.environ.get("_MLFLOW_SGI_NAME") == "uvicorn":
        native_app = create_fastapi_app(app)
        native_app.add_middleware(
            SharingHubASGI, store=service, flask_app=app, prefix=prefix
        )
        installed: Flask | FastAPI = native_app
    else:
        installed = app

    app.extensions["sharinghub"] = installed
    return installed
