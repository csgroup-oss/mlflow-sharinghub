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

"""Shared project-provider types and permission levels."""

import logging
import math
import time
from email.utils import parsedate_to_datetime
from enum import IntEnum
from typing import TYPE_CHECKING, Protocol

import httpx
from mlflow.exceptions import MlflowException

if TYPE_CHECKING:
    from collections.abc import Mapping

_logger = logging.getLogger(__name__)


def provider_get(
    client: httpx.Client,
    url: str,
    headers: Mapping[str, str],
    cookies: Mapping[str, str] | None = None,
) -> httpx.Response:
    """Send only this request's cookies, not cookies retained by the shared client."""
    request = client.build_request("GET", url, headers=headers)
    request.headers.pop("cookie", None)
    if cookies:
        httpx.Cookies(dict(cookies)).set_cookie_header(request)
    return client.send(request, follow_redirects=False)


def retry_deadline(response: httpx.Response, provider: str) -> float:
    """Resolve upstream quota headers to a retry deadline."""
    retry = response.headers.get("Retry-After")
    if retry:
        deadline = None
        try:
            deadline = time.time() + max(1, int(retry))
        except ValueError, OverflowError:
            try:
                deadline = parsedate_to_datetime(retry).timestamp()
            except ValueError, TypeError, OverflowError:
                deadline = None
        if deadline is not None and math.isfinite(deadline):
            return max(time.time() + 1, deadline)
        _logger.warning("%s returned an invalid Retry-After header", provider)
    reset = response.headers.get("RateLimit-Reset")
    if reset:
        try:
            deadline = float(reset)
        except ValueError:
            deadline = math.nan
        if math.isfinite(deadline):
            return max(time.time() + 1, deadline)
        _logger.warning("%s returned an invalid rate-limit reset header", provider)
    return time.time() + 60


class AccessLevel(IntEnum):
    """Project membership thresholds in the GitLab access-level scale."""

    GUEST = 10
    DEVELOPER = 30
    MAINTAINER = 40


class ProviderError(MlflowException):
    """An explicit upstream error, optionally carrying a retry delay."""

    def __init__(self, message: str, code: int, retry_after: int | None = None) -> None:
        super().__init__(message, error_code=code)
        self.retry_after = retry_after


def project_description(data: dict[str, object], path_key: str) -> str:
    """Format validated project metadata for a workspace."""
    name = data.get("name")
    path = data.get(path_key)
    if not isinstance(name, str) or not name.strip():
        msg = "Project metadata has an invalid name"
        raise ValueError(msg)
    if not isinstance(path, str) or not path.strip():
        msg = "Project metadata has an invalid path"
        raise ValueError(msg)
    return f"{name} ({path})"


class ProjectProvider(Protocol):
    """Provider-neutral contract for future GitHub support."""

    def user_id(self, token: str) -> int:
        """Resolve the authenticated provider subject."""
        ...

    def access_level(self, token: str, project_id: int) -> int:
        """Resolve effective project membership for this specific credential."""
        ...
