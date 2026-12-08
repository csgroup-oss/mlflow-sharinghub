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

"""Offline migration of legacy project tags to native MLflow workspaces."""

import logging
from dataclasses import dataclass
from http import HTTPStatus
from typing import TYPE_CHECKING, Literal
from urllib.parse import quote, unquote, urlsplit

import httpx
import sqlalchemy as sa
from mlflow.store.artifact.utils.models import _parse_model_uri as parse_model_uri
from mlflow.utils.mlflow_tags import (
    MLFLOW_ARTIFACT_LOCATION,
    MLFLOW_TRACE_ARCHIVE_LOCATION,
)
from mlflow.utils.workspace_utils import DEFAULT_WORKSPACE_NAME

from mlflow_sharinghub.provider.base import project_description, provider_get

if TYPE_CHECKING:
    from sqlalchemy.engine import Connection

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Resource:
    """A tagged resource and its resolved workspace destination."""

    kind: Literal["experiment", "model"]
    identifier: int | str
    name: str
    source: str
    target: str
    renamed: str | None = None

    @property
    def target_name(self) -> str:
        """Resource name after migration."""
        return self.name if self.renamed is None else self.renamed


@dataclass
class MigrationResult:
    """Resolved moves and untagged resources left unchanged."""

    moves: list[Resource]
    untagged: list[str]
    repairs: list[Resource]
    artifacts: list[ArtifactChange]


@dataclass(frozen=True)
class ArtifactChange:
    """One explicit SQL metadata update; None means the storage mapping is missing."""

    table: str
    identity: dict[str, int | str]
    column: str
    before: str
    after: str | None


def validate_legacy_destination(value: str) -> str:
    """Validate an S3 mapping root without connecting to storage."""
    parsed = urlsplit(value)
    if (
        parsed.scheme != "s3"
        or not parsed.netloc
        or any(char in parsed.netloc for char in "@:\\")
        or parsed.query
        or parsed.fragment
    ):
        msg = "Legacy artifacts destination must be s3://bucket[/prefix], without credentials"
        raise ValueError(msg)
    _safe_artifact_path(parsed.path.removeprefix("/").rstrip("/"))
    return value.rstrip("/")


def _safe_artifact_path(path: str) -> None:
    decoded = unquote(path)
    if (
        "\\" in decoded
        or any(part in {".", "..", ""} for part in decoded.split("/") if path)
        or len(decoded.split("/")) != len(path.split("/"))
    ):
        msg = f"Unsupported or ambiguous artifact path {path!r}"
        raise ValueError(msg)


def _proxied_path(uri: str) -> str | None:
    parsed = urlsplit(uri)
    if parsed.scheme != "mlflow-artifacts":
        if parsed.scheme in {"http", "https"}:
            msg = f"HTTP artifact locations require an explicit mapping: {uri!r}"
            raise ValueError(msg)
        return None
    if parsed.netloc or parsed.query or parsed.fragment:
        msg = f"Unsupported proxied artifact URI {uri!r}"
        raise ValueError(msg)
    path = parsed.path.removeprefix("/")
    _safe_artifact_path(path)
    return path


def _artifact_changes(  # noqa: C901, PLR0912, PLR0915
    connection: Connection,
    metadata: sa.MetaData,
    resources: list[Resource],
    destination: str | None,
) -> list[ArtifactChange]:
    if not resources:
        return []
    experiments = metadata.tables["experiments"]
    experiment_rows = {
        str(row.experiment_id): row for row in connection.execute(experiments.select())
    }
    targets = {
        str(resource.identifier): resource.target
        for resource in resources
        if resource.kind == "experiment"
    }
    experiment_ids = [
        experiment_rows[identifier].experiment_id for identifier in targets
    ]
    selected_models = {
        (resource.source, resource.name): resource.target
        for resource in resources
        if resource.kind == "model"
    }
    renamed_models = {
        (resource.target, resource.name): resource.target_name
        for resource in resources
        if resource.kind == "model" and resource.renamed is not None
    }
    changes: list[ArtifactChange] = []

    def owner(experiment_id: str) -> str:
        if experiment_id not in experiment_rows:
            msg = f"Unknown artifact experiment {experiment_id!r}"
            raise ValueError(msg)
        return targets.get(experiment_id, str(experiment_rows[experiment_id].workspace))

    def mapped(uri: str, experiment_id: str, workspace: str) -> str | None:
        path = _proxied_path(uri)
        if path is None:
            return uri
        parts = path.split("/")
        if parts[0] == "workspaces":
            if len(parts) < 3 or parts[1:3] != [workspace, experiment_id]:  # noqa: PLR2004
                msg = f"Artifact URI {uri!r} does not belong to {workspace!r}/{experiment_id}"
                raise ValueError(msg)
            return uri
        if parts[0] != experiment_id or owner(experiment_id) != workspace:
            msg = f"Cannot attribute legacy artifact URI {uri!r} to {workspace!r}"
            raise ValueError(msg)
        return f"{destination}/{path}" if destination else None

    def record(
        table: str,
        identity: dict[str, int | str],
        column: str,
        before: str | None,
        after: str | None,
    ) -> None:
        if before is None or before == after:
            return
        limit = getattr(metadata.tables[table].c[column].type, "length", None)
        if after is not None and limit is not None and len(after) > limit:
            msg = f"Rewritten {table}.{column} exceeds its {limit}-character limit"
            raise ValueError(msg)
        changes.append(ArtifactChange(table, identity, column, before, after))

    workspaces = metadata.tables["workspaces"]
    roots = dict(
        connection.execute(
            sa.select(workspaces.c.name, workspaces.c.default_artifact_root)
        ).all()
    )
    for experiment_id, workspace in targets.items():
        location = experiment_rows[experiment_id].artifact_location
        if not location:
            continue
        path = _proxied_path(location)
        if path is None:
            continue
        mapped(location, experiment_id, workspace)
        if path == experiment_id:
            if roots.get(workspace):
                msg = f"Cannot choose a native artifact root for {workspace!r}: custom workspace root"
                raise ValueError(msg)
            after = (
                f"mlflow-artifacts:/workspaces/{workspace}/{experiment_id}"
                if destination
                else None
            )
            record(
                "experiments",
                {"experiment_id": experiment_rows[experiment_id].experiment_id},
                "artifact_location",
                location,
                after,
            )
        elif not path.startswith("workspaces/"):
            msg = f"Unsupported legacy experiment artifact root {location!r}"
            raise ValueError(msg)

    runs = metadata.tables["runs"]
    run_rows = {
        row["run_uuid"]: row
        for row in connection.execute(
            runs.select().where(runs.c.experiment_id.in_(experiment_ids))
        ).mappings()
    }
    logged = metadata.tables["logged_models"]
    logged_rows = {
        row["model_id"]: row
        for row in connection.execute(
            logged.select().where(logged.c.experiment_id.in_(experiment_ids))
        ).mappings()
    }
    for table, rows, key, column in (
        ("runs", run_rows.values(), "run_uuid", "artifact_uri"),
        ("logged_models", logged_rows.values(), "model_id", "artifact_location"),
    ):
        for row in rows:
            experiment_id = str(row["experiment_id"])
            location = row[column]
            if experiment_id in targets and location:
                record(
                    table,
                    {key: row[key]},
                    column,
                    location,
                    mapped(location, experiment_id, targets[experiment_id]),
                )

    trace_info, trace_tags = (
        metadata.tables["trace_info"],
        metadata.tables["trace_tags"],
    )
    trace_rows = connection.execute(
        sa.select(
            trace_tags.c.request_id,
            trace_tags.c.key,
            trace_tags.c.value,
            trace_info.c.experiment_id,
        )
        .join(trace_info, trace_info.c.request_id == trace_tags.c.request_id)
        .where(
            trace_info.c.experiment_id.in_(experiment_ids),
            trace_tags.c.key.in_(
                [MLFLOW_ARTIFACT_LOCATION, MLFLOW_TRACE_ARCHIVE_LOCATION]
            ),
        )
    )
    for trace_id, key, location, experiment_id in trace_rows:
        if str(experiment_id) in targets and location:
            record(
                "trace_tags",
                {"request_id": trace_id, "key": key},
                "value",
                location,
                mapped(location, str(experiment_id), targets[str(experiment_id)]),
            )

    versions = metadata.tables["model_versions"]
    version_rows = (
        connection.execute(versions.select()).mappings().all()
        if selected_models
        else []
    )
    version_index = {
        (
            selected_models.get((row["workspace"], row["name"]), row["workspace"]),
            row["name"],
            str(row["version"]),
        ): row
        for row in version_rows
    }
    aliases = metadata.tables["registered_model_aliases"]
    alias_index = (
        {
            (
                selected_models.get((row.workspace, row.name), row.workspace),
                row.name,
                row.alias,
            ): str(row.version)
            for row in connection.execute(aliases.select())
        }
        if selected_models
        else {}
    )

    def model_reference(
        uri: str, workspace: str, visited: frozenset[str]
    ) -> str | None:
        model = parse_model_uri(uri)
        if model.model_id is not None:
            return model.model_id
        version = (
            alias_index.get((workspace, model.name, model.alias))
            if model.alias
            else model.version
        )
        if version is None:
            msg = f"Cannot resolve a fixed model version for {uri!r}"
            raise ValueError(msg)
        reference = version_index.get((workspace, model.name, version))
        if reference is None:
            msg = f"Cannot resolve artifact indirection {uri!r}"
            raise ValueError(msg)
        source = reference["storage_location"] or reference["source"]
        if not source:
            msg = f"Missing artifact source for {uri!r}"
            raise ValueError(msg)
        converted = model_location(source, workspace, visited | {uri})
        if (
            converted != source
            and (reference["workspace"], reference["name"]) not in selected_models
        ):
            msg = f"Artifact indirection {uri!r} requires migrating its model"
            raise ValueError(msg)
        return None

    def validate_resource_reference(
        identifier: str, scheme: str, workspace: str
    ) -> None:
        rows = run_rows if scheme == "runs" else logged_rows
        table = runs if scheme == "runs" else logged
        key = "run_uuid" if scheme == "runs" else "model_id"
        if identifier not in rows:
            referenced = (
                connection.execute(table.select().where(table.c[key] == identifier))
                .mappings()
                .first()
            )
            if referenced is None:
                msg = f"Cannot resolve {scheme} artifact reference {identifier!r}"
                raise ValueError(msg)
            rows[identifier] = referenced
        row = rows[identifier]
        experiment_id = str(row["experiment_id"])
        if owner(experiment_id) != workspace:
            msg = f"Artifact reference {identifier!r} crosses workspaces"
            raise ValueError(msg)
        location = row["artifact_uri"] if scheme == "runs" else row["artifact_location"]
        if not location:
            msg = f"Missing artifact source for {identifier!r}"
            raise ValueError(msg)
        path = _proxied_path(location)
        if path is not None:
            mapped(location, experiment_id, workspace)
        if (
            path is not None
            and not path.startswith("workspaces/")
            and experiment_id not in targets
        ):
            msg = f"Artifact reference {identifier!r} requires migrating its experiment"
            raise ValueError(msg)

    def model_location(
        uri: str, workspace: str, visited: frozenset[str] = frozenset()
    ) -> str | None:
        if uri in visited:
            msg = f"Circular model artifact indirection {uri!r}"
            raise ValueError(msg)
        parsed = urlsplit(uri)
        if parsed.scheme in {"runs", "models"}:
            indirect_path = parsed.path.removeprefix("/")
            _safe_artifact_path(indirect_path)
            identifier = indirect_path.split("/")[0]
            if parsed.netloc or parsed.query or parsed.fragment:
                msg = f"Unsupported artifact indirection {uri!r}"
                raise ValueError(msg)
            if parsed.scheme == "models":
                model_id = model_reference(uri, workspace, visited)
                if model_id is None:
                    model = parse_model_uri(uri)
                    renamed = (
                        renamed_models.get((workspace, model.name))
                        if model.name is not None
                        else None
                    )
                    return (
                        uri.replace(f"models:/{model.name}", f"models:/{renamed}", 1)
                        if renamed is not None
                        else uri
                    )
                identifier = model_id
            validate_resource_reference(identifier, parsed.scheme, workspace)
            return uri
        path = _proxied_path(uri)
        if path is None:
            return uri
        parts = path.split("/")
        experiment_id = (
            parts[2] if parts[0] == "workspaces" and len(parts) >= 3 else parts[0]  # noqa: PLR2004
        )
        if owner(experiment_id) != workspace:
            msg = f"Model artifact URI {uri!r} crosses workspaces"
            raise ValueError(msg)
        return mapped(uri, experiment_id, workspace)

    for row in version_rows:
        model_workspace = selected_models.get((row["workspace"], row["name"]))
        if model_workspace is None:
            continue
        for column in ("source", "storage_location"):
            location = row[column]
            if location:
                record(
                    "model_versions",
                    {
                        "workspace": row["workspace"],
                        "name": row["name"],
                        "version": row["version"],
                    },
                    column,
                    location,
                    model_location(location, model_workspace),
                )
    return changes


def _project_response(client: httpx.Client, project: str) -> httpx.Response:
    path = quote(unquote(project), safe="")
    url = client.base_url.join(f"projects/{path}")
    visited: set[httpx.URL] = set()
    for _ in range(client.max_redirects + 1):
        if url in visited:
            break
        visited.add(url)
        response = provider_get(client, str(url), headers={})
        if response.status_code != HTTPStatus.MOVED_PERMANENTLY:
            return response
        location = response.headers.get("Location")
        if not location:
            msg = f"GitLab redirect for project {project!r} has no Location"
            raise ValueError(msg)
        try:
            target = url.join(location)
        except httpx.InvalidURL as exc:
            msg = f"Invalid GitLab project redirect for {project!r}"
            raise ValueError(msg) from exc
        if (
            (target.scheme, target.host, target.port)
            != (client.base_url.scheme, client.base_url.host, client.base_url.port)
            or target.userinfo
            or target.fragment
            or not target.path.startswith(f"{client.base_url.path}projects/")
        ):
            msg = f"GitLab project redirect for {project!r} must stay within the configured projects API"
            raise ValueError(msg)
        url = target
    msg = f"GitLab project redirect loop or limit exceeded for {project!r}"
    raise ValueError(msg)


def _project_workspace(
    client: httpx.Client, project: str, prefix: str
) -> tuple[str, str] | None:
    response = _project_response(client, project)
    if response.status_code in {HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND}:
        _logger.warning(
            "Cannot access project %r: GitLab HTTP %s; "
            "leaving its resources and legacy tags unchanged",
            project,
            response.status_code,
        )
        return None
    if response.status_code != HTTPStatus.OK:
        msg = f"Cannot resolve project {project!r}: GitLab HTTP {response.status_code}"
        raise ValueError(msg)
    data = response.json()
    project_id = data.get("id") if isinstance(data, dict) else None
    if (
        not isinstance(project_id, int)
        or isinstance(project_id, bool)
        or project_id <= 0
        or len(f"{prefix}{project_id}") > 63  # noqa: PLR2004
    ):
        msg = f"GitLab returned an invalid project ID for {project!r}"
        raise ValueError(msg)
    return f"{prefix}{project_id}", project_description(data, "path_with_namespace")


def _repair_project(workspace: str, prefix: str) -> str | None:
    suffix = workspace.removeprefix(prefix)
    if (
        workspace.startswith(prefix)
        and suffix.isascii()
        and suffix.isdecimal()
        and str(int(suffix)) == suffix
        and int(suffix) > 0
    ):
        return suffix
    return None


def _migration_name(name: str, workspace: str, prefix: str) -> str | None:
    suffix = f" ({workspace.removeprefix(prefix)})"
    if not name.endswith(suffix):
        return None
    renamed = name.removesuffix(suffix)
    if not renamed.strip():
        msg = "Removing the project suffix leaves an empty resource name"
        raise ValueError(msg)
    return renamed


def _apply_artifacts(
    connection: Connection, metadata: sa.MetaData, changes: list[ArtifactChange]
) -> None:
    if any(change.after is None for change in changes):
        msg = (
            "Legacy proxied artifact metadata requires "
            "--legacy-artifacts-destination s3://bucket[/prefix]; "
            "no migration changes committed"
        )
        raise ValueError(msg)
    for change in changes:
        table = metadata.tables[change.table]
        connection.execute(
            table.update()
            .where(*(table.c[key] == value for key, value in change.identity.items()))
            .values({change.column: change.after})
        )


def migrate(  # noqa: C901, PLR0912, PLR0913
    connection: Connection,
    client: httpx.Client,
    project_tag: str,
    workspace_prefix: str,
    *,
    apply: bool = False,
    legacy_artifacts_destination: str | None = None,
    repair_artifact_uris: bool = False,
) -> MigrationResult:
    """Plan or apply moves inside the caller's transaction on an upgraded database.

    The client must use the GitLab API v4 base URL and token authentication.
    All MLflow writers must be stopped before invoking this function.
    """
    if legacy_artifacts_destination is not None:
        legacy_artifacts_destination = validate_legacy_destination(
            legacy_artifacts_destination
        )
    metadata = sa.MetaData()
    metadata.reflect(
        bind=connection,
        only=(
            "experiments",
            "experiment_tags",
            "registered_models",
            "registered_model_tags",
            "registered_model_aliases",
            "workspaces",
            "runs",
            "model_versions",
            "logged_models",
            "trace_info",
            "trace_tags",
        ),
    )
    moves: list[Resource] = []
    untagged: list[str] = []
    repairs: list[Resource] = []
    projects: dict[str, tuple[str, str] | None] = {}
    descriptions: dict[str, str] = {}
    sources: tuple[tuple[Literal["experiment", "model"], str, str, str], ...] = (
        ("experiment", "experiments", "experiment_tags", "experiment_id"),
        ("model", "registered_models", "registered_model_tags", "name"),
    )
    for kind, table_name, tag_name, id_column in sources:
        table, tags = metadata.tables[table_name], metadata.tables[tag_name]
        join = (table.c[id_column] == tags.c[id_column]) & (tags.c.key == project_tag)
        if kind == "model":
            join &= table.c.workspace == tags.c.workspace
        rows = connection.execute(
            sa.select(
                table.c[id_column],
                table.c.name,
                table.c.workspace,
                tags.c.key,
                tags.c.value,
            ).select_from(table.outerjoin(tags, join))
        )
        for identifier, name, source, key, tagged_project in rows:
            project = tagged_project
            if key is None:
                project = (
                    _repair_project(source, workspace_prefix)
                    if repair_artifact_uris
                    else None
                )
                if project is None:
                    untagged.append(f"{kind} {identifier!r} ({name})")
                    continue
            if not isinstance(project, str) or not project.strip():
                msg = f"Empty project tag on {kind} {identifier!r}"
                raise ValueError(msg)
            if project not in projects:
                projects[project] = _project_workspace(
                    client, project, workspace_prefix
                )
            resolved = projects[project]
            if resolved is None:
                continue
            target, description = resolved
            _record_description(descriptions, target, description)
            if source not in {DEFAULT_WORKSPACE_NAME, target}:
                msg = f"{kind} {identifier!r} is already in workspace {source!r}, not {target!r}"
                raise ValueError(msg)
            renamed = (
                _migration_name(name, target, workspace_prefix)
                if key is not None and source == DEFAULT_WORKSPACE_NAME
                else None
            )
            resource = Resource(kind, identifier, name, source, target, renamed)
            if key is None:
                repairs.append(resource)
            else:
                moves.append(resource)

    _check_collisions(connection, metadata, moves)
    artifacts = _artifact_changes(
        connection, metadata, moves + repairs, legacy_artifacts_destination
    )
    if apply:
        _apply_artifacts(connection, metadata, artifacts)
        _apply(connection, metadata, moves, project_tag, descriptions)
    return MigrationResult(moves, untagged, repairs, artifacts)


def _record_description(descriptions: dict[str, str], target: str, value: str) -> None:
    if target in descriptions and descriptions[target] != value:
        msg = f"Inconsistent project metadata for workspace {target!r}"
        raise ValueError(msg)
    descriptions[target] = value


def _check_collisions(
    connection: Connection, metadata: sa.MetaData, moves: list[Resource]
) -> None:
    destinations: set[tuple[str, str, str]] = set()
    for move in moves:
        table = metadata.tables[
            "experiments" if move.kind == "experiment" else "registered_models"
        ]
        identity = (move.kind, move.target, move.target_name)
        id_column = "experiment_id" if move.kind == "experiment" else "name"
        same_resource = (table.c[id_column] == move.identifier) & (
            table.c.workspace == move.source
        )
        exists = connection.execute(
            sa.select(table.c.name).where(
                table.c.workspace == move.target,
                table.c.name == move.target_name,
                ~same_resource,
            )
        ).first()
        if identity in destinations or exists:
            msg = (
                f"Conflicting {move.kind} name {move.target_name!r} in {move.target!r}"
            )
            raise ValueError(msg)
        destinations.add(identity)


def _apply(
    connection: Connection,
    metadata: sa.MetaData,
    moves: list[Resource],
    project_tag: str,
    descriptions: dict[str, str],
) -> None:
    workspaces = metadata.tables["workspaces"]
    existing = set(connection.execute(sa.select(workspaces.c.name)).scalars())
    for target in sorted({move.target for move in moves} - existing):
        connection.execute(
            workspaces.insert().values(name=target, description=descriptions[target])
        )
    for move in moves:
        if move.kind == "experiment":
            table = metadata.tables["experiments"]
            tags = metadata.tables["experiment_tags"]
            predicate = table.c.experiment_id == move.identifier
            tag_predicate = tags.c.experiment_id == move.identifier
        else:
            table = metadata.tables["registered_models"]
            tags = metadata.tables["registered_model_tags"]
            predicate = (table.c.name == move.identifier) & (
                table.c.workspace == move.source
            )
            tag_predicate = (tags.c.name == move.target_name) & (
                tags.c.workspace == move.target
            )
        # Native ON UPDATE CASCADE moves model versions, tags, and aliases too.
        connection.execute(
            table.update()
            .where(predicate)
            .values(workspace=move.target, name=move.target_name)
        )
        connection.execute(
            tags.delete().where(tag_predicate, tags.c.key == project_tag)
        )
