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

"""Bounded SQL cache shared by provider instances and server workers."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

if TYPE_CHECKING:
    from mlflow_sharinghub.config import Settings

_CACHE_CAPACITY = 10_000


@dataclass
class SharedCache:
    """SQL cache and instance-wide cooldown shared by server workers."""

    settings: Settings

    def __post_init__(self) -> None:
        self.engine = sa.create_engine(self.settings.database_uri)
        metadata = sa.MetaData()
        self.table = sa.Table(
            "sharinghub_provider_cache",
            metadata,
            sa.Column("key", sa.String(128), primary_key=True),
            sa.Column("value", sa.BigInteger, nullable=False),
            sa.Column("expires_at", sa.Float, nullable=False, index=True),
        )
        metadata.create_all(self.engine)

    def get(self, key: str) -> tuple[int, float] | None:
        """Read only unexpired entries; stale authorization is never a fallback."""
        with self.engine.connect() as connection:
            row = connection.execute(
                sa.select(self.table.c.value, self.table.c.expires_at).where(
                    self.table.c.key == key, self.table.c.expires_at > time.time()
                )
            ).first()
        return (int(row[0]), float(row[1])) if row is not None else None

    def put(self, key: str, value: int, expires_at: float) -> None:
        """Publish a bounded cache entry, handling only duplicate insert races."""
        evictable = sa.and_(
            ~self.table.c.key.endswith(":cooldown"),
            ~self.table.c.key.endswith(":lease"),
        )
        expiry = (
            sa.case(
                (self.table.c.expires_at > expires_at, self.table.c.expires_at),
                else_=expires_at,
            )
            if key.endswith(":cooldown")
            else expires_at
        )
        with self.engine.begin() as connection:
            connection.execute(
                self.table.delete().where(self.table.c.expires_at <= time.time())
            )
            count = connection.scalar(
                sa.select(sa.func.count()).select_from(self.table).where(evictable)
            )
            if count is not None and count >= _CACHE_CAPACITY:
                oldest: list[str] = list(
                    connection.execute(
                        sa.select(self.table.c.key)
                        .where(evictable)
                        .order_by(self.table.c.expires_at)
                        .limit(64)
                    ).scalars()
                )
                connection.execute(
                    self.table.delete().where(self.table.c.key.in_(oldest))
                )
            result = connection.execute(
                self.table.update()
                .where(self.table.c.key == key)
                .values(value=value, expires_at=expiry)
            )
            if result.rowcount:
                return
        try:
            with self.engine.begin() as connection:
                connection.execute(
                    self.table.insert().values(
                        key=key, value=value, expires_at=expires_at
                    )
                )
        except IntegrityError:
            with self.engine.begin() as connection:
                connection.execute(
                    self.table.update()
                    .where(self.table.c.key == key)
                    .values(value=value, expires_at=expiry)
                )

    def acquire(self, key: str, owner: int) -> bool:
        """Lease an upstream refresh across workers without sleeping or stampeding."""
        deadline = time.time() + self.settings.timeout * 4 + 5
        with self.engine.begin() as connection:
            result = connection.execute(
                self.table.update()
                .where(self.table.c.key == key, self.table.c.expires_at <= time.time())
                .values(value=owner, expires_at=deadline)
            )
            if result.rowcount:
                return True
        try:
            with self.engine.begin() as connection:
                connection.execute(
                    self.table.insert().values(
                        key=key, value=owner, expires_at=deadline
                    )
                )
        except IntegrityError:
            return False
        return True

    def release(self, key: str, owner: int) -> None:
        """Release only this worker's lease, not a replacement after expiry."""
        with self.engine.begin() as connection:
            connection.execute(
                self.table.delete().where(
                    self.table.c.key == key, self.table.c.value == owner
                )
            )
