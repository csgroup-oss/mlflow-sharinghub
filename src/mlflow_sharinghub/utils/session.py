# Copyright 2026, CS GROUP, https://www.cs-soprasteria.com/
#
# This file is part of SharingHub project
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

"""Session module (utils).

Utilities related to Flask session.
"""

from datetime import UTC, datetime
from typing import cast

from flask import session


class TimedSessionStore[K, V]:
    """TimedSessionStore stores data in session with expiration timeout."""

    def __init__(self, name: str, timeout: float) -> None:
        """TimedSessionStore constructor.

        Args:
            name: Name of the session first-level key. If name="example",
                  the store will be a dict located in session["example"].
            timeout: lifespan for the stored values.
        """
        self._name = name
        self._timeout = timeout

    def _get_store(self) -> dict[K, tuple[float, V | None]]:
        return cast(
            "dict[K, tuple[float, V | None]]", session.setdefault(self._name, {})
        )

    def get(self, key: K, default: V | None = None) -> V | None:
        """Get key from session store, return default if not found."""
        store = self._get_store()
        entry = store.get(key)
        if entry is not None:
            timestamp, value = entry
            if datetime.now(tz=UTC).timestamp() - timestamp < self._timeout:
                return value
            store.pop(key)
        return default

    def set(self, key: K, val: V | None) -> None:
        """Set val for key in session store."""
        store = self._get_store()
        store[key] = (datetime.now(tz=UTC).timestamp(), val)

    def refresh(self, key: K) -> None:
        """Refresh key timestamp in session if present."""
        store = self._get_store()
        entry = store.get(key)
        if entry is not None:
            _, value = entry
            self.set(key, value)

    def clear(self) -> None:
        """Clear store."""
        self._get_store().clear()
