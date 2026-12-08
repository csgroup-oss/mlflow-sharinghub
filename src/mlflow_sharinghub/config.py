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

"""Validated configuration for the SharingHub server and workspace provider."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from mlflow.environment_variables import (
    MLFLOW_ENABLE_WORKSPACES,
    MLFLOW_SERVER_ENABLE_GRAPHQL_AUTH,
    MLFLOW_SERVER_ENABLE_JOB_EXECUTION,
    MLFLOW_SERVER_JOB_ENABLE_PERIODIC_TASKS,
    MLFLOW_SQL_TRACE_ROLLUPS_ENABLED,
)
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

_MIN_SECRET_LENGTH = 32
_MAX_CACHE_TTL = 30
_MAX_HTTP_TIMEOUT = 60
_MAX_WORKSPACE_LENGTH = 63


class Settings(BaseSettings):
    """Single-instance provider configuration; credentials never belong here."""

    model_config = SettingsConfigDict(
        frozen=True,
        case_sensitive=True,
        hide_input_in_errors=True,
    )

    workspace_uri: str = Field(
        default="", alias="MLFLOW_WORKSPACE_STORE_URI", repr=False
    )
    gitlab_url: str = Field(
        default="",
        validation_alias="GITLAB_URL",
    )
    gitlab_oauth_client_id: str = Field(
        default="", validation_alias="GITLAB_OAUTH_CLIENT_ID", repr=False
    )
    gitlab_oauth_client_secret: str = Field(
        default="", validation_alias="GITLAB_OAUTH_CLIENT_SECRET", repr=False
    )
    gitlab_topic: str = Field(default="", validation_alias="GITLAB_TOPIC")

    sharinghub_url: str = Field(default="", validation_alias="SHARINGHUB_URL")
    sharinghub_session_cookie: str = Field(
        default="sharinghub-session",
        validation_alias="SHARINGHUB_SESSION_COOKIE",
    )
    sharinghub_stac_collection: str = Field(
        default="ai-model",
        validation_alias="SHARINGHUB_STAC_COLLECTION",
    )
    sharinghub_auth_default_token: bool = Field(
        default=False,
        validation_alias="SHARINGHUB_AUTH_DEFAULT_TOKEN",
    )

    login_auto_redirect: bool = Field(
        default=False,
        validation_alias="MLFLOW_SHARINGHUB_LOGIN_AUTO_REDIRECT",
    )
    session_dir: str = Field(
        default="data/sessions",
        validation_alias="MLFLOW_SHARINGHUB_SESSION_DIR",
        repr=False,
    )
    session_cookie_secure: bool = Field(
        default=True,
        validation_alias="MLFLOW_SHARINGHUB_SESSION_COOKIE_SECURE",
    )
    prefix: str = Field(
        default="project-", validation_alias="MLFLOW_SHARINGHUB_WORKSPACE_PREFIX"
    )
    secret_key: str = Field(
        default="", validation_alias="MLFLOW_FLASK_SERVER_SECRET_KEY", repr=False
    )
    cache_ttl: float = Field(default=10, validation_alias="MLFLOW_SHARINGHUB_CACHE_TTL")
    timeout: float = Field(
        default=10, validation_alias="MLFLOW_SHARINGHUB_HTTP_TIMEOUT"
    )
    tracking_backend_uri: str | None = Field(
        default=None, validation_alias="_MLFLOW_SERVER_FILE_STORE", repr=False
    )

    @field_validator("workspace_uri")
    @classmethod
    def validate_workspace_uri(cls, uri: str) -> str:
        """Validate the workspace provider scheme and SQL backend."""
        if not uri.startswith("sharinghub:"):
            msg = "Set --workspace-store-uri to sharinghub:<tracking-SQL-database-URI>"
            raise ValueError(msg)
        database_uri = uri.removeprefix("sharinghub:")
        if make_url(database_uri).get_backend_name() not in {
            "sqlite",
            "postgresql",
            "mysql",
            "mssql",
        }:
            msg = "SharingHub requires a SQL workspace backend"
            raise ValueError(msg)
        return uri

    @field_validator("gitlab_url")
    @classmethod
    def validate_gitlab_url(cls, value: str) -> str:
        """Require HTTPS except for local test servers."""
        gitlab_url = value.rstrip("/")
        if not gitlab_url:
            return gitlab_url
        parsed = urlsplit(gitlab_url)
        if (
            parsed.scheme not in {"https", "http"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or (
                parsed.scheme == "http"
                and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
            )
        ):
            msg = "GITLAB_URL must be HTTPS (HTTP is allowed only on loopback)"
            raise ValueError(msg)
        return gitlab_url

    @field_validator("sharinghub_url")
    @classmethod
    def validate_sharinghub_url(cls, value: str) -> str:
        """Require HTTPS for the SharingHub API except on loopback."""
        sharinghub_url = value.rstrip("/")
        if not sharinghub_url:
            return sharinghub_url
        parsed = urlsplit(sharinghub_url)
        if (
            parsed.scheme not in {"https", "http"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or (
                parsed.scheme == "http"
                and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}
            )
        ):
            msg = "SHARINGHUB_URL must be HTTPS (HTTP is allowed only on loopback)"
            raise ValueError(msg)
        return sharinghub_url

    @field_validator("session_dir")
    @classmethod
    def validate_session_dir(cls, value: str) -> str:
        """Require a nonempty path for private server-side sessions."""
        if not value or value != value.strip():
            msg = "MLFLOW_SHARINGHUB_SESSION_DIR must be a nonempty path"
            raise ValueError(msg)
        return value

    @field_validator("gitlab_topic")
    @classmethod
    def validate_gitlab_topic(cls, value: str) -> str:
        """Reject ambiguous GitLab topic values."""
        if value and value != value.strip():
            msg = "GITLAB_TOPIC must not have surrounding whitespace"
            raise ValueError(msg)
        return value

    @model_validator(mode="after")
    def validate_provider_configuration(self) -> Settings:
        """Require GitLab topic policy only when GitLab provides membership."""
        if self.gitlab_url and not self.gitlab_topic:
            msg = "GITLAB_TOPIC is required when GITLAB_URL is configured"
            raise ValueError(msg)
        return self

    @field_validator("prefix")
    @classmethod
    def validate_prefix(cls, value: str) -> str:
        """Reject prefixes that cannot identify canonical workspaces."""
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,41}", value):
            msg = "MLFLOW_SHARINGHUB_WORKSPACE_PREFIX must be a lowercase workspace-name prefix"
            raise ValueError(msg)
        return value

    @field_validator("secret_key")
    @classmethod
    def validate_secret_key(cls, value: str) -> str:
        """Require a sufficiently long secret_key secret."""
        if len(value) < _MIN_SECRET_LENGTH:
            msg = "MLFLOW_FLASK_SERVER_SECRET_KEY must contain at least 32 characters"
            raise ValueError(msg)
        return value

    @field_validator("cache_ttl")
    @classmethod
    def validate_cache_ttl(cls, value: float) -> float:
        """Limit authorization staleness."""
        if not 0 <= value <= _MAX_CACHE_TTL:
            msg = "Cache TTL must be 0..30 seconds and HTTP timeout must be >0..60 seconds"
            raise ValueError(msg)
        return value

    @field_validator("timeout")
    @classmethod
    def validate_timeout(cls, value: float) -> float:
        """Bound provider HTTP requests."""
        if not 0 < value <= _MAX_HTTP_TIMEOUT:
            msg = "Cache TTL must be 0..30 seconds and HTTP timeout must be >0..60 seconds"
            raise ValueError(msg)
        return value

    @property
    def database_uri(self) -> str:
        """Return the SQL URI selected by the workspace provider."""
        return self.workspace_uri.removeprefix("sharinghub:")

    @classmethod
    def load(cls, workspace_uri: str | None = None) -> Settings:
        """Read environment configuration, respecting the provider's explicit URI."""
        return cls(MLFLOW_WORKSPACE_STORE_URI=workspace_uri) if workspace_uri else cls()

    def project_id(self, workspace: str) -> int:
        """Parse only canonical, provider-qualified numeric project identifiers."""
        match = re.fullmatch(rf"{re.escape(self.prefix)}([1-9][0-9]*)", workspace)
        if match is None or len(workspace) > _MAX_WORKSPACE_LENGTH:
            msg = f"Expected a workspace named '{self.prefix}<numeric-project-id>'"
            raise ValueError(msg)
        return int(match[1])


def validate_server_configuration(settings: Settings) -> None:
    """Fail startup rather than run with permissive auth or deferred execution."""
    required = (
        (MLFLOW_ENABLE_WORKSPACES, True),
        (MLFLOW_SERVER_ENABLE_GRAPHQL_AUTH, True),
        (MLFLOW_SERVER_ENABLE_JOB_EXECUTION, False),
        (MLFLOW_SERVER_JOB_ENABLE_PERIODIC_TASKS, False),
        (MLFLOW_SQL_TRACE_ROLLUPS_ENABLED, False),
    )
    for variable, expected in required:
        if variable.get() != expected:  # type: ignore[no-untyped-call]
            msg = f"{variable.name} must be {str(expected).lower()} for SharingHub"
            raise ValueError(msg)
    backend = settings.tracking_backend_uri
    if backend and make_url(backend) != make_url(settings.database_uri):
        msg = (
            "Tracking and SharingHub workspace backends must use the same SQL database"
        )
        raise ValueError(msg)
    if not settings.gitlab_url and not settings.sharinghub_url:
        msg = "Configure GITLAB_URL or SHARINGHUB_URL"
        raise ValueError(msg)
    if bool(settings.gitlab_oauth_client_id) != bool(
        settings.gitlab_oauth_client_secret
    ):
        msg = (
            "GITLAB_OAUTH_CLIENT_ID and GITLAB_OAUTH_CLIENT_SECRET must be set together"
        )
        raise ValueError(msg)
    if not (
        settings.sharinghub_url
        or (settings.gitlab_url and settings.gitlab_oauth_client_id)
    ):
        msg = (
            "Configure SharingHub UI authentication or GitLab OpenID Connect "
            "credentials"
        )
        raise ValueError(msg)
