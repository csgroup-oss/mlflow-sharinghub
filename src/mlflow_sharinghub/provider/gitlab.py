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

"""Credential-specific GitLab access checks."""

from __future__ import annotations

import hashlib
import hmac
import math
import secrets
import threading
import time
from contextlib import contextmanager
from http import HTTPStatus
from typing import TYPE_CHECKING

import httpx
from mlflow.protos.databricks_pb2 import (
    PERMISSION_DENIED,
    REQUEST_LIMIT_EXCEEDED,
    TEMPORARILY_UNAVAILABLE,
    UNAUTHENTICATED,
)

from mlflow_sharinghub.cache import SharedCache
from mlflow_sharinghub.provider.base import (
    ProviderError,
    project_description,
    provider_get,
    retry_deadline,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from mlflow_sharinghub.config import Settings


class GitLabProvider:
    """Use only the incoming token, never privileged service credentials."""

    def __init__(
        self,
        settings: Settings,
        cache: SharedCache | None = None,
        client: httpx.Client | None = None,
    ) -> None:
        self.settings = settings
        self.cache = cache if cache is not None else SharedCache(settings)
        self.client = (
            client
            if client is not None
            else httpx.Client(timeout=settings.timeout, follow_redirects=False)
        )
        self.lock = threading.RLock()
        self.instance = self.fingerprint(settings.gitlab_url)[:16]

    def fingerprint(self, value: str) -> str:
        """Use a keyed digest, not raw credentials, in persistence and cache keys."""
        return hmac.new(
            self.settings.secret_key.encode(), value.encode(), hashlib.sha256
        ).hexdigest()

    @contextmanager
    def _refresh(self, key: str) -> Iterator[int | None]:
        with self.lock:
            if cached := self.cache.get(key):
                yield cached[0]
                return
            lease = f"{self.instance}:{self.fingerprint(key)}:lease"
            owner = secrets.randbits(63)
            if not self.cache.acquire(lease, owner):
                msg = "GitLab authorization refresh is in progress; retry later"
                raise ProviderError(msg, REQUEST_LIMIT_EXCEEDED, 1)
            try:
                cached = self.cache.get(key)
                yield cached[0] if cached else None
            finally:
                self.cache.release(lease, owner)

    def _request(self, token: str, path: str) -> dict[str, object]:
        cooldown = f"{self.instance}:cooldown"
        if entry := self.cache.get(cooldown):
            msg = "GitLab request quota is exhausted; retry later"
            raise ProviderError(
                msg,
                REQUEST_LIMIT_EXCEEDED,
                max(1, math.ceil(entry[1] - time.time())),
            )
        try:
            response = provider_get(
                self.client,
                f"{self.settings.gitlab_url}/api/v4/{path}",
                headers={"Authorization": f"Bearer {token}"},
            )
        except httpx.RequestError as exc:
            msg = "GitLab is unavailable"
            raise ProviderError(msg, TEMPORARILY_UNAVAILABLE) from exc
        if response.status_code == HTTPStatus.TOO_MANY_REQUESTS:
            deadline = retry_deadline(response, "GitLab")
            self.cache.put(cooldown, 1, deadline)
            msg = "GitLab request quota is exhausted; retry later"
            raise ProviderError(
                msg,
                REQUEST_LIMIT_EXCEEDED,
                max(1, math.ceil(deadline - time.time())),
            )
        if response.headers.get("RateLimit-Remaining") == "0":
            self.cache.put(cooldown, 1, retry_deadline(response, "GitLab"))
        if response.status_code == HTTPStatus.UNAUTHORIZED:
            msg = "Invalid or expired GitLab token"
            raise ProviderError(msg, UNAUTHENTICATED)
        if response.status_code in {HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND}:
            msg = "GitLab project or required API scope is unavailable"
            raise ProviderError(msg, PERMISSION_DENIED)
        if response.status_code != HTTPStatus.OK:
            msg = "Unexpected GitLab API response"
            raise ProviderError(msg, TEMPORARILY_UNAVAILABLE)
        try:
            data: object = response.json()
        except ValueError as exc:
            msg = "Invalid GitLab API response"
            raise ProviderError(msg, TEMPORARILY_UNAVAILABLE) from exc
        if not isinstance(data, dict) or not all(isinstance(key, str) for key in data):
            msg = "Invalid GitLab API response"
            raise ProviderError(msg, TEMPORARILY_UNAVAILABLE)
        return data

    def user_id(self, token: str) -> int:
        """Authenticate PATs, access-token bot users, and OAuth subjects."""
        key = f"{self.instance}:{self.fingerprint(token)}:user"
        with self._refresh(key) as cached:
            if cached is not None:
                return cached
            value = self._request(token, "user").get("id")
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                msg = "GitLab returned an invalid user identity"
                raise ProviderError(msg, TEMPORARILY_UNAVAILABLE)
            self.cache.put(key, value, time.time() + self.settings.cache_ttl)
            return value

    def access_level(self, token: str, project_id: int) -> int:
        """Check the project topic and token-visible effective membership."""
        identity = (
            f"{self.fingerprint(token)}:{self.settings.gitlab_topic}:{project_id}"
        )
        key = f"{self.instance}:{self.fingerprint(identity)}:project"
        with self._refresh(key) as cached:
            if cached is not None:
                return cached
            data = self._request(token, f"projects/{project_id}")
            topics = data.get("topics")
            if not isinstance(topics, list) or not all(
                isinstance(topic, str) for topic in topics
            ):
                msg = "GitLab returned invalid project topics"
                raise ProviderError(msg, TEMPORARILY_UNAVAILABLE)
            if self.settings.gitlab_topic not in topics:
                msg = "GitLab project or required API scope is unavailable"
                raise ProviderError(msg, PERMISSION_DENIED)
            permissions = data.get("permissions")
            if not isinstance(permissions, dict):
                msg = "GitLab did not return effective project permissions"
                raise ProviderError(msg, PERMISSION_DENIED)
            levels: list[int] = [0]
            for name in ("project_access", "group_access"):
                membership = permissions.get(name)
                if membership is None:
                    continue
                level = (
                    membership.get("access_level")
                    if isinstance(membership, dict)
                    else None
                )
                if not isinstance(level, int) or isinstance(level, bool) or level < 0:
                    msg = "GitLab returned invalid project permissions"
                    raise ProviderError(msg, TEMPORARILY_UNAVAILABLE)
                levels.append(level)
            level = max(levels)
            self.cache.put(key, level, time.time() + self.settings.cache_ttl)
            return level

    def project_description(self, token: str, project_id: int) -> str:
        """Fetch current project metadata with the caller's credential."""
        data = self._request(token, f"projects/{project_id}")
        try:
            return project_description(data, "path_with_namespace")
        except ValueError as exc:
            raise ProviderError(str(exc), TEMPORARILY_UNAVAILABLE) from exc
