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

"""Browser and API authentication, plus request-level workspace authorization."""

from mlflow_sharinghub.auth.browser import (
    auth_blueprint,
    authorize,
    gitlab_login,
    index,
    login,
    logout,
    register_auth_routes,
    sharinghub_login,
)
from mlflow_sharinghub.auth.middleware import (
    SharingHubASGI,
    SharingHubWSGI,
    _minimum_access_level,
    forwarded_headers,
    is_control,
    normalized_path,
    prepare_user,
    response_for_error,
)

__all__ = [
    "SharingHubASGI",
    "SharingHubWSGI",
    "_minimum_access_level",
    "auth_blueprint",
    "authorize",
    "forwarded_headers",
    "gitlab_login",
    "index",
    "is_control",
    "login",
    "logout",
    "normalized_path",
    "prepare_user",
    "register_auth_routes",
    "response_for_error",
    "sharinghub_login",
]
