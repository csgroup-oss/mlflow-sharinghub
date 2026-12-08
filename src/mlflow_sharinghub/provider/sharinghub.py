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

"""SharingHub session and project-access checks."""

from __future__ import annotations

import hashlib
import hmac
import math
import time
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
    AccessLevel,
    ProviderError,
    project_description,
    provider_get,
    retry_deadline,
)

if TYPE_CHECKING:
    from mlflow_sharinghub.config import Settings


class SharingHubProvider:
    """Resolve SharingHub-cookie and legacy token access through its API."""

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
        self.instance = hmac.new(
            settings.secret_key.encode(),
            settings.sharinghub_url.encode(),
            hashlib.sha256,
        ).hexdigest()[:16]

    def fingerprint(self, value: str) -> str:
        """Use a keyed digest rather than persisting session credentials."""
        return hmac.new(
            self.settings.secret_key.encode(), value.encode(), hashlib.sha256
        ).hexdigest()

    def _request(self, credential: str, mode: str, path: str) -> httpx.Response:
        cooldown = f"sharinghub:{self.instance}:cooldown"
        if entry := self.cache.get(cooldown):
            msg = "SharingHub request quota is exhausted; retry later"
            raise ProviderError(
                msg,
                REQUEST_LIMIT_EXCEEDED,
                max(1, math.ceil(entry[1] - time.time())),
            )
        headers = {"X-Gitlab-Token": credential} if mode == "token" else {}
        cookies = (
            {self.settings.sharinghub_session_cookie: credential}
            if mode == "cookie"
            else {}
        )
        try:
            response = provider_get(
                self.client,
                f"{self.settings.sharinghub_url}/api/{path}",
                headers=headers,
                cookies=cookies,
            )
        except httpx.RequestError as exc:
            msg = "SharingHub is unavailable"
            raise ProviderError(msg, TEMPORARILY_UNAVAILABLE) from exc
        if response.status_code == HTTPStatus.TOO_MANY_REQUESTS:
            deadline = retry_deadline(response, "SharingHub")
            self.cache.put(cooldown, 1, deadline)
            msg = "SharingHub request quota is exhausted; retry later"
            raise ProviderError(
                msg,
                REQUEST_LIMIT_EXCEEDED,
                max(1, math.ceil(deadline - time.time())),
            )
        if response.headers.get("RateLimit-Remaining") == "0":
            self.cache.put(cooldown, 1, retry_deadline(response, "SharingHub"))
        if response.status_code == HTTPStatus.UNAUTHORIZED:
            msg = "Invalid or expired SharingHub session"
            raise ProviderError(msg, UNAUTHENTICATED)
        if response.status_code in {
            HTTPStatus.FORBIDDEN,
            HTTPStatus.NOT_FOUND,
        }:
            msg = "SharingHub project or required access is unavailable"
            raise ProviderError(msg, PERMISSION_DENIED)
        return response

    def authenticate(self, credential: str, mode: str) -> str:
        """Validate a session or delegated token and return its keyed identity."""
        if mode not in {"cookie", "token", "default"} or (
            mode != "default" and not credential
        ):
            msg = "A valid SharingHub credential is required"
            raise ProviderError(msg, UNAUTHENTICATED)
        if mode == "default":
            return self.fingerprint("")
        key = f"{self.instance}:{self.fingerprint(credential)}:{mode}:identity"
        if self.cache.get(key):
            return self.fingerprint(credential)
        response = self._request(credential, mode, "auth/info")

        if response.status_code != HTTPStatus.OK:
            msg = "Unexpected SharingHub API response"
            raise ProviderError(msg, TEMPORARILY_UNAVAILABLE)

        try:
            data: object = response.json()
        except ValueError as exc:
            msg = "Invalid SharingHub authentication response"
            raise ProviderError(msg, TEMPORARILY_UNAVAILABLE) from exc
        if not isinstance(data, dict):
            msg = "Invalid SharingHub authentication response"
            raise ProviderError(msg, TEMPORARILY_UNAVAILABLE)
        self.cache.put(key, 1, time.time() + self.settings.cache_ttl)
        return self.fingerprint(credential)

    def access_level(self, credential: str, mode: str, project_id: int) -> int:
        """Check the required collection and map SharingHub roles to GitLab tiers."""
        identity = (
            f"{self.fingerprint(credential)}:{mode}:"
            f"{self.settings.sharinghub_stac_collection}:{project_id}"
        )
        key = f"sharinghub:{self.instance}:{self.fingerprint(identity)}:project"
        if cached := self.cache.get(key):
            return cached[0]
        response = self._request(
            credential,
            mode,
            f"check/{project_id}?info=true",
        )
        try:
            data: object = response.json()
        except ValueError as exc:
            msg = "Invalid SharingHub project response"
            raise ProviderError(msg, TEMPORARILY_UNAVAILABLE) from exc
        if not isinstance(data, dict):
            msg = "Invalid SharingHub project response"
            raise ProviderError(msg, TEMPORARILY_UNAVAILABLE)

        if response.status_code != HTTPStatus.OK:
            if detail := data.get("detail"):
                msg = f"Project {project_id} cannot be accessed: {detail}"
            else:
                msg = "Unexpected SharingHub API response"
            raise ProviderError(msg, TEMPORARILY_UNAVAILABLE)

        categories = data.get("categories")
        access_level = data.get("access_level")
        if (
            not isinstance(categories, list)
            or not all(isinstance(item, str) for item in categories)
            or self.settings.sharinghub_stac_collection not in categories
        ):
            msg = "SharingHub project or required collection is unavailable"
            raise ProviderError(msg, PERMISSION_DENIED)
        if (
            not isinstance(access_level, int)
            or isinstance(access_level, bool)
            or access_level < 0
        ):
            msg = "SharingHub returned an invalid project access level"
            raise ProviderError(msg, TEMPORARILY_UNAVAILABLE)
        levels = {
            0: 0,
            1: AccessLevel.GUEST,
            2: AccessLevel.GUEST,
            3: AccessLevel.DEVELOPER,
            4: AccessLevel.MAINTAINER,
        }
        if access_level not in levels:
            msg = "SharingHub returned an unsupported project access level"
            raise ProviderError(msg, TEMPORARILY_UNAVAILABLE)
        level = int(levels[access_level])
        self.cache.put(key, level, time.time() + self.settings.cache_ttl)
        return level

    def project_description(self, credential: str, mode: str, project_id: int) -> str:
        """Fetch current project metadata with the caller's credential."""
        response = self._request(credential, mode, f"check/{project_id}?info=true")
        if response.status_code != HTTPStatus.OK:
            msg = "Unexpected SharingHub API response"
            raise ProviderError(msg, TEMPORARILY_UNAVAILABLE)
        try:
            data: object = response.json()
        except ValueError as exc:
            msg = "Invalid SharingHub project response"
            raise ProviderError(msg, TEMPORARILY_UNAVAILABLE) from exc
        if not isinstance(data, dict):
            msg = "Invalid SharingHub project response"
            raise ProviderError(msg, TEMPORARILY_UNAVAILABLE)
        try:
            return project_description(data, "path")
        except ValueError as exc:
            msg = "Invalid SharingHub project metadata"
            raise ProviderError(msg, TEMPORARILY_UNAVAILABLE) from exc
