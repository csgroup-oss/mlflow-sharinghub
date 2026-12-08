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

"""Workspace persistence and request-scoped project policy."""

from __future__ import annotations

import atexit
import os
import re
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import TYPE_CHECKING

from mlflow.entities import Workspace
from mlflow.entities.workspace import WorkspaceDeletionMode
from mlflow.exceptions import MlflowException
from mlflow.protos.databricks_pb2 import PERMISSION_DENIED, UNAUTHENTICATED
from mlflow.store.workspace.abstract_store import AbstractStore
from mlflow.store.workspace.sqlalchemy_store import SqlAlchemyStore
from werkzeug.datastructures import Authorization
from werkzeug.http import parse_cookie

from mlflow_sharinghub.config import Settings
from mlflow_sharinghub.provider.base import AccessLevel
from mlflow_sharinghub.provider.gitlab import GitLabProvider
from mlflow_sharinghub.provider.sharinghub import SharingHubProvider

if TYPE_CHECKING:
    from collections.abc import Mapping

_MAX_TOKEN_LENGTH = 4096


@dataclass
class User:
    """Verified request identity and its credential-scoped workspace decisions."""

    subject: str
    key: str
    store: SharinghubWorkspaceProvider = field(repr=False)
    token: str = field(repr=False)
    auth_mode: str
    workspace: str | None = None
    levels: dict[str, int] = field(default_factory=dict)


request_user: ContextVar[User | None] = ContextVar("sharinghub_user", default=None)


def _select_credential(
    settings: Settings,
    headers: Mapping[str, str],
    session_data: Mapping[str, object] | None,
) -> tuple[str, str]:
    """Select credentials for the configured provider in request precedence order."""
    token_mode = "sharinghub-token" if settings.sharinghub_url else "gitlab"
    authorization = Authorization.from_header(
        headers.get("x-mlflow-authorization") or headers.get("authorization")
    )
    if authorization is not None and authorization.type == "bearer":
        token = authorization.token or ""
        return token, token_mode
    if headers.get("x-gitlab-token"):
        return headers["x-gitlab-token"], token_mode
    if session_data:
        session_token = session_data.get("access_token")
        if isinstance(session_token, str) and session_token:
            return session_token, token_mode
    if headers.get("cookie") and settings.sharinghub_url:
        cookie = parse_cookie(headers["cookie"]).get(settings.sharinghub_session_cookie)
        if cookie:
            return cookie, "sharinghub-cookie"
    if settings.sharinghub_auth_default_token and settings.sharinghub_url:
        return "", "sharinghub-default"
    return "", ""


def current_user() -> User:
    """Require a request identity even when a store is called outside Flask."""
    user = request_user.get()
    if user is None:
        msg = "A valid GitLab token is required"
        raise MlflowException(msg, UNAUTHENTICATED)
    return user


class SharinghubWorkspaceProvider(AbstractStore):
    """Persist native workspaces and enforce the provider's project policy."""

    def __init__(self, workspace_uri: str) -> None:
        self.settings = Settings.load(workspace_uri)
        self.catalog = SqlAlchemyStore(self.settings.database_uri)
        self.provider: SharingHubProvider | GitLabProvider
        if self.settings.sharinghub_url:
            self.provider = SharingHubProvider(self.settings)
        elif self.settings.gitlab_url:
            self.provider = GitLabProvider(self.settings)
        else:
            msg = "Configure GITLAB_URL or SHARINGHUB_URL"
            raise ValueError(msg)
        atexit.register(self.provider.client.close)
        atexit.register(self.provider.cache.engine.dispose)

    def authenticate(
        self,
        headers: Mapping[str, str],
        session_data: Mapping[str, object] | None = None,
    ) -> User:
        """Resolve GitLab or SharingHub request credentials without anonymous access."""
        token, auth_mode = _select_credential(self.settings, headers, session_data)
        if (
            not auth_mode
            or len(token) > _MAX_TOKEN_LENGTH
            or any(not "!" <= character <= "~" for character in token)
        ):
            msg = "A valid GitLab token or SharingHub session is required"
            raise MlflowException(msg, UNAUTHENTICATED)
        if isinstance(self.provider, GitLabProvider):
            subject = str(self.provider.user_id(token))
        else:
            subject = self.provider.authenticate(
                token,
                "cookie"
                if auth_mode == "sharinghub-cookie"
                else ("default" if auth_mode == "sharinghub-default" else "token"),
            )
        key = self.provider.fingerprint(token)

        user = User(
            subject,
            key,
            self,
            token,
            auth_mode,
            workspace=headers.get("x-mlflow-workspace") or None,
        )
        if user.workspace:
            self.get_workspace_for_user(user, user.workspace, provision=True)
        return user

    def level(
        self, user: User, workspace: str, minimum: AccessLevel = AccessLevel.GUEST
    ) -> int:
        """Check effective membership independently of public project visibility."""
        try:
            project_id = self.settings.project_id(workspace)
        except ValueError as exc:
            raise MlflowException.invalid_parameter_value(str(exc)) from exc
        if workspace not in user.levels:
            if isinstance(self.provider, GitLabProvider):
                user.levels[workspace] = self.provider.access_level(
                    user.token, project_id
                )
            else:
                user.levels[workspace] = self.provider.access_level(
                    user.token,
                    "cookie"
                    if user.auth_mode == "sharinghub-cookie"
                    else "default"
                    if user.auth_mode == "sharinghub-default"
                    else "token",
                    project_id,
                )
        level = user.levels[workspace]
        if level < minimum:
            msg = "Insufficient GitLab project membership"
            raise MlflowException(msg, PERMISSION_DENIED)
        return level

    def get_workspace_for_user(
        self, user: User, name: str, *, provision: bool = False
    ) -> Workspace:
        """Provision only when an authorized Developer selects a missing workspace."""
        self.level(user, name)
        try:
            workspace = self.catalog.get_workspace(name)
        except MlflowException as exc:
            if not provision or exc.error_code != "RESOURCE_DOES_NOT_EXIST":
                raise
            self.level(user, name, AccessLevel.DEVELOPER)
            try:
                workspace = self.create_workspace_for_user(user, Workspace(name=name))
            except MlflowException as duplicate:
                if duplicate.error_code != "RESOURCE_ALREADY_EXISTS":
                    raise
                workspace = self.catalog.get_workspace(name)
        return workspace

    def list_workspaces_for_user(self, user: User) -> list[Workspace]:
        """List only provisioned project workspaces visible to this credential."""
        result = []
        pattern = rf"{re.escape(self.settings.prefix)}[1-9][0-9]*"
        for workspace in self.catalog.list_workspaces():
            if not re.fullmatch(pattern, workspace.name):
                continue
            try:
                self.level(user, workspace.name)
            except MlflowException as exc:
                if exc.error_code == "PERMISSION_DENIED":
                    continue
                raise
            result.append(workspace)
        return result

    def list_manageable_workspaces_for_user(self, user: User) -> list[Workspace]:
        """List provisioned project workspaces the user can manage."""
        result = []
        for workspace in self.list_workspaces_for_user(user):
            try:
                self.level(user, workspace.name, AccessLevel.MAINTAINER)
            except MlflowException as exc:
                if exc.error_code == "PERMISSION_DENIED":
                    continue
                raise
            result.append(workspace)
        return result

    def create_workspace_for_user(self, user: User, workspace: Workspace) -> Workspace:
        """Create a catalog entry, never a GitLab project."""
        self.level(user, workspace.name, AccessLevel.DEVELOPER)
        self._validate_storage(workspace)
        if workspace.description is not None:
            return self.catalog.create_workspace(workspace)
        project_id = self.settings.project_id(workspace.name)
        if isinstance(self.provider, GitLabProvider):
            description = self.provider.project_description(user.token, project_id)
        else:
            mode = (
                "cookie"
                if user.auth_mode == "sharinghub-cookie"
                else "default"
                if user.auth_mode == "sharinghub-default"
                else "token"
            )
            description = self.provider.project_description(
                user.token, mode, project_id
            )
        return self.catalog.create_workspace(
            replace(workspace, description=description)
        )

    def update_workspace_for_user(self, user: User, workspace: Workspace) -> Workspace:
        """Reserve workspace settings for project Maintainers."""
        self.level(user, workspace.name, AccessLevel.MAINTAINER)
        self._validate_storage(workspace)
        return self.catalog.update_workspace(workspace)

    def delete_workspace_for_user(
        self, user: User, name: str, mode: WorkspaceDeletionMode
    ) -> None:
        """Keep workspace deletion inside the project boundary."""
        self.level(user, name, AccessLevel.MAINTAINER)
        if mode == WorkspaceDeletionMode.SET_DEFAULT:
            msg = "SET_DEFAULT would move data outside its project"
            raise MlflowException(msg, PERMISSION_DENIED)
        self.catalog.delete_workspace(name, mode=mode)

    @staticmethod
    def _validate_storage(workspace: Workspace) -> None:
        if (
            workspace.default_artifact_root is not None
            or workspace.trace_archival_location is not None
        ):
            msg = "Per-workspace storage roots are operator-managed; use the server artifact root"
            raise MlflowException(msg, PERMISSION_DENIED)

    def list_workspaces(self) -> list[Workspace]:
        """List project workspaces visible to the current request."""
        return self.list_workspaces_for_user(current_user())

    def get_workspace(self, workspace_name: str) -> Workspace:
        """Resolve the selected workspace, provisioning it only when eligible."""
        user = current_user()
        return self.get_workspace_for_user(
            user,
            workspace_name,
            provision=user.workspace == workspace_name,
        )

    def create_workspace(self, workspace: Workspace) -> Workspace:
        """Create a project workspace for an eligible Developer."""
        return self.create_workspace_for_user(current_user(), workspace)

    def update_workspace(self, workspace: Workspace) -> Workspace:
        """Update workspace settings for an eligible Maintainer."""
        return self.update_workspace_for_user(current_user(), workspace)

    def delete_workspace(
        self,
        workspace_name: str,
        mode: WorkspaceDeletionMode = WorkspaceDeletionMode.RESTRICT,
    ) -> None:
        """Delete a project workspace for an eligible Maintainer."""
        self.delete_workspace_for_user(current_user(), workspace_name, mode)

    def get_default_workspace(self) -> Workspace:
        """Require explicit project selection instead of a shared default."""
        raise NotImplementedError


@lru_cache(maxsize=1)
def _services(workspace_uri: str) -> SharinghubWorkspaceProvider:
    return SharinghubWorkspaceProvider(workspace_uri)


def get_services(workspace_uri: str | None = None) -> SharinghubWorkspaceProvider:
    """Resolve the service and workspace provider shared by app entry points."""
    return _services(workspace_uri or os.environ.get("MLFLOW_WORKSPACE_STORE_URI", ""))
