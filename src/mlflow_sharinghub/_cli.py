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

"""Command-line interface for MLflow SharingHub."""

import sys
from collections import Counter
from importlib.metadata import metadata
from pathlib import Path

import httpx
import sqlalchemy as sa
from mlflow.exceptions import MlflowException
from mlflow.store.db import utils as db_utils

from mlflow_sharinghub.config import Settings
from mlflow_sharinghub.migration import MigrationResult
from mlflow_sharinghub.migration import migrate as migrate_database

try:
    import click
except ModuleNotFoundError:  # pragma: no cover
    print("Missing dependencies, install package with [cli]", file=sys.stderr)
    sys.exit(-1)


@click.group()
def main() -> None:
    """MLflow SharingHub CLI."""


@main.command()
def version() -> None:
    """Print version and exit."""
    m = metadata(__package__)
    pkg_name = m["Name"]
    pkg_version = m["Version"]
    pkg_summary = m["Summary"]
    print(f"{pkg_name}: {pkg_version}")
    print(pkg_summary)


def _report_artifacts(result: MigrationResult) -> None:
    for resource in result.repairs:
        click.echo(
            f"Checking historical artifact URIs: {resource.kind} "
            f"{resource.identifier!r} in {resource.target}"
        )
    if not result.artifacts:
        return
    click.echo(
        "Assumption: historical files remain at their original S3 paths. "
        "Storage is not accessed; no files are moved."
    )
    for change in result.artifacts:
        destination = (
            change.after
            if change.after is not None
            else "<requires --legacy-artifacts-destination>"
        )
        click.echo(
            f"{change.table} {change.identity!r}.{change.column}: "
            f"{change.before} -> {destination}"
        )
    counts = Counter(change.table for change in result.artifacts)
    click.echo(
        "Artifact metadata updates: "
        + ", ".join(f"{table}={count}" for table, count in sorted(counts.items()))
    )


@main.command()
@click.option("--database-uri", required=True, help="Upgraded MLflow SQL database URI.")
@click.option("--gitlab-url", envvar="GITLAB_URL", required=True)
@click.option(
    "--access-token",
    envvar="GITLAB_TOKEN",
    prompt="GitLab access token",
    hide_input=True,
    help="GitLab read_api/api token; prefer GITLAB_TOKEN or the hidden prompt.",
)
@click.option(
    "--project-tag", envvar="PROJECT_TAG", default="project", show_default=True
)
@click.option(
    "--workspace-prefix",
    envvar="MLFLOW_SHARINGHUB_WORKSPACE_PREFIX",
    default="project-",
    show_default=True,
)
@click.option(
    "--legacy-artifacts-destination",
    help="Original s3://bucket[/prefix] for legacy proxied artifacts. "
    "Rewrites database URIs only; never accesses storage.",
)
@click.option(
    "--repair-artifact-uris",
    is_flag=True,
    help="Also repair historical URIs in already-migrated project workspaces.",
)
@click.option("--apply", is_flag=True, help="Commit changes; otherwise only preview.")
def migrate(  # noqa: PLR0913
    *,
    database_uri: str,
    gitlab_url: str,
    access_token: str,
    project_tag: str,
    workspace_prefix: str,
    legacy_artifacts_destination: str | None,
    repair_artifact_uris: bool,
    apply: bool,
) -> None:
    """Migrate 0.2.0 project tags offline after running mlflow db upgrade."""
    if not gitlab_url or not project_tag.strip() or not access_token:
        msg = "GitLab URL, access token, and project tag must not be empty"
        raise click.BadParameter(msg)
    try:
        gitlab_url = Settings.validate_gitlab_url(gitlab_url)
        workspace_prefix = Settings.validate_prefix(workspace_prefix)
        url = sa.engine.make_url(database_uri)
        if url.get_backend_name() == "sqlite" and (
            not url.database or not Path(url.database).is_file()
        ):
            msg = (
                "SQLite database must be an existing file; run mlflow db upgrade first"
            )
            raise click.BadParameter(msg, param_hint="--database-uri")
        engine = sa.create_engine(database_uri, hide_parameters=True)
        try:
            db_utils._verify_schema(engine)  # type: ignore[no-untyped-call]  # noqa: SLF001
            with (
                httpx.Client(
                    base_url=f"{gitlab_url}/api/v4/",
                    headers={"Authorization": f"Bearer {access_token}"},
                    timeout=30,
                    follow_redirects=False,
                ) as client,
                engine.connect() as connection,
            ):
                if engine.dialect.name == "sqlite":
                    connection.exec_driver_sql("PRAGMA foreign_keys = ON")
                    connection.commit()
                with connection.begin():
                    result = migrate_database(
                        connection,
                        client,
                        project_tag,
                        workspace_prefix,
                        apply=apply,
                        legacy_artifacts_destination=legacy_artifacts_destination,
                        repair_artifact_uris=repair_artifact_uris,
                    )
        finally:
            engine.dispose()
    except (ValueError, MlflowException) as exc:
        raise click.ClickException(str(exc)) from exc
    except httpx.RequestError as exc:
        msg = "GitLab request failed; no migration changes committed"
        raise click.ClickException(msg) from exc
    except sa.exc.SQLAlchemyError as exc:
        msg = (
            "Database migration failed; no migration changes committed. "
            "Check database access and run mlflow db upgrade first."
        )
        raise click.ClickException(msg) from exc
    for resource in result.moves:
        click.echo(
            f"{resource.kind} {resource.identifier!r} ({resource.name}): "
            f"{resource.source} -> {resource.target}"
            + (
                f"\n  Rename: {resource.name!r} -> {resource.target_name!r}"
                if resource.renamed is not None
                else ""
            )
        )
    for untagged in result.untagged:
        click.echo(f"Untagged, unchanged: {untagged}")
    _report_artifacts(result)
    action = "Migrated" if apply else "Would migrate"
    click.echo(
        f"{action} {len(result.moves)} resources; {len(result.untagged)} untagged."
    )
    if not apply:
        click.echo("Preview only; rerun with --apply to commit.")
