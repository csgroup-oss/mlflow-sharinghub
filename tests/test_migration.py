"""Offline migration against a real, upgraded MLflow SQL schema."""

import shutil
from typing import TYPE_CHECKING

import httpx
import pytest
import sqlalchemy as sa
from click.testing import CliRunner, Result
from mlflow.store.db import utils as db_utils

from mlflow_sharinghub._cli import main
from mlflow_sharinghub.migration import migrate

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

type Database = tuple[str, sa.Engine, sa.MetaData]
PROJECT = {
    "id": 113,
    "name": "Project name",
    "path_with_namespace": "new/group/project",
}


@pytest.fixture(scope="module")
def upgraded_database(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Upgrade an isolated database using MLflow's actual migrations."""
    path = tmp_path_factory.mktemp("migration") / "upgraded.db"
    engine = sa.create_engine(f"sqlite:///{path}")
    try:
        db_utils._initialize_tables(engine)  # noqa: SLF001
    finally:
        engine.dispose()
    return path


@pytest.fixture
def legacy_database(database: Database) -> Database:
    """Include every supported historical artifact reference and a native run."""
    _, engine, metadata = database
    with engine.begin() as connection:
        experiments = metadata.tables["experiments"]
        connection.execute(
            experiments.update()
            .where(experiments.c.experiment_id == 1)
            .values(artifact_location="mlflow-artifacts:/1")
        )
        runs = metadata.tables["runs"]
        connection.execute(
            runs.update().values(artifact_uri="mlflow-artifacts:/1/run/artifacts")
        )
        connection.execute(
            runs.insert(),
            {
                "run_uuid": "b" * 32,
                "experiment_id": 1,
                "lifecycle_stage": "active",
                "artifact_uri": "mlflow-artifacts:/workspaces/project-113/1/new/artifacts",
            },
        )
        versions = metadata.tables["model_versions"]
        connection.execute(
            versions.update().values(
                source="mlflow-artifacts:/1/run/artifacts/model",
                storage_location="mlflow-artifacts:/1/run/artifacts/model",
            )
        )
        connection.execute(
            metadata.tables["logged_models"].insert(),
            {
                "model_id": "m-" + "c" * 32,
                "experiment_id": 1,
                "name": "logged",
                "artifact_location": "mlflow-artifacts:/1/models/model/artifacts",
                "creation_timestamp_ms": 1,
                "last_updated_timestamp_ms": 1,
                "status": 2,
            },
        )
        connection.execute(
            metadata.tables["trace_info"].insert(),
            {
                "request_id": "tr-" + "d" * 32,
                "experiment_id": 1,
                "timestamp_ms": 1,
                "status": "OK",
            },
        )
        connection.execute(
            metadata.tables["trace_tags"].insert(),
            [
                {
                    "request_id": "tr-" + "d" * 32,
                    "key": key,
                    "value": value,
                }
                for key, value in (
                    (
                        "mlflow.artifactLocation",
                        "mlflow-artifacts:/1/traces/trace/artifacts",
                    ),
                    (
                        "mlflow.trace.archiveLocation",
                        "mlflow-artifacts:/1/archive/trace",
                    ),
                    ("mlflow.trace.spansLocation", "ARTIFACT_REPO"),
                    ("keep", "mlflow-artifacts:/do-not-rewrite"),
                )
            ],
        )
    return database


def test_metadata_only_conversion(
    legacy_database: Database, monkeypatch: pytest.MonkeyPatch
):
    """Keep historical bytes in place and reserve native experiment roots for new data."""
    uri, engine, metadata = legacy_database

    def no_storage(*_: object, **__: object) -> None:
        pytest.fail("The migration must not construct artifact repositories")

    monkeypatch.setattr(
        "mlflow.store.artifact.artifact_repository_registry.get_artifact_repository",
        no_storage,
    )
    before = snapshot(engine, metadata)
    options = ("--legacy-artifacts-destination", "s3://bucket/old/")
    result, _ = invoke(uri, monkeypatch, httpx.Response(200, json=PROJECT), *options)
    assert result.exit_code == 0, result.output
    assert "s3://bucket/old/1/run/artifacts" in result.output
    assert "Storage is not accessed" in result.output
    assert snapshot(engine, metadata) == before
    monkeypatch.undo()
    monkeypatch.setattr(
        "mlflow.store.artifact.artifact_repository_registry.get_artifact_repository",
        no_storage,
    )
    result, _ = invoke(
        uri, monkeypatch, httpx.Response(200, json=PROJECT), *options, "--apply"
    )
    assert result.exit_code == 0, result.output
    with engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT artifact_location FROM experiments WHERE experiment_id=1"
            ).scalar_one()
            == "mlflow-artifacts:/workspaces/project-113/1"
        )
        assert (
            connection.exec_driver_sql(
                "SELECT artifact_uri FROM runs WHERE run_uuid=?", ("a" * 32,)
            ).scalar_one()
            == "s3://bucket/old/1/run/artifacts"
        )
        assert (
            connection.exec_driver_sql(
                "SELECT artifact_uri FROM runs WHERE run_uuid=?", ("b" * 32,)
            ).scalar_one()
            == "mlflow-artifacts:/workspaces/project-113/1/new/artifacts"
        )
        assert (
            connection.exec_driver_sql(
                "SELECT source, storage_location FROM model_versions"
            ).one()
            == ("s3://bucket/old/1/run/artifacts/model",) * 2
        )
        assert (
            connection.exec_driver_sql(
                "SELECT artifact_location FROM logged_models"
            ).scalar_one()
            == "s3://bucket/old/1/models/model/artifacts"
        )
        tags = dict(
            connection.exec_driver_sql("SELECT key, value FROM trace_tags").all()
        )
        assert tags == {
            "mlflow.artifactLocation": "s3://bucket/old/1/traces/trace/artifacts",
            "mlflow.trace.archiveLocation": "s3://bucket/old/1/archive/trace",
            "mlflow.trace.spansLocation": "ARTIFACT_REPO",
            "keep": "mlflow-artifacts:/do-not-rewrite",
        }
        assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []
    after = snapshot(engine, metadata)
    monkeypatch.undo()
    result, requests = invoke(
        uri, monkeypatch, httpx.Response(200, json=PROJECT), *options, "--apply"
    )
    assert result.exit_code == 0, result.output
    assert not requests
    assert snapshot(engine, metadata) == after


def test_metadata_conversion_requires_mapping(
    legacy_database: Database, monkeypatch: pytest.MonkeyPatch
):
    """Require the original root before committing any workspace or URI changes."""
    uri, engine, metadata = legacy_database
    before = snapshot(engine, metadata)
    result, _ = invoke(uri, monkeypatch, httpx.Response(200, json=PROJECT))
    assert result.exit_code == 0, result.output
    assert "<requires --legacy-artifacts-destination>" in result.output
    monkeypatch.undo()
    result, _ = invoke(uri, monkeypatch, httpx.Response(200, json=PROJECT), "--apply")
    assert result.exit_code != 0
    assert "--legacy-artifacts-destination" in result.output
    assert snapshot(engine, metadata) == before


def test_artifact_queries_bind_integer_experiment_ids(legacy_database: Database):
    """Do not rely on SQLite coercing string IDs in integer-column predicates."""
    _, engine, _ = legacy_database
    checked: set[str] = set()

    def check_parameters(  # noqa: PLR0917
        connection: sa.Connection,
        cursor: object,
        statement: str,
        parameters: tuple[object, ...],
        context: object,
        executemany: bool,
    ) -> None:
        for table in ("runs", "logged_models", "trace_info"):
            if f"{table}.experiment_id IN (" in statement:
                checked.add(table)
                assert type(parameters[0]) is int
                assert type(parameters[1]) is int

    sa.event.listen(engine, "before_cursor_execute", check_parameters)
    try:
        with (
            engine.connect() as connection,
            httpx.Client(
                base_url="https://gitlab.example.test/api/v4/",
                transport=httpx.MockTransport(
                    lambda _: httpx.Response(200, json=PROJECT)
                ),
            ) as client,
        ):
            migrate(
                connection,
                client,
                "project",
                "project-",
                legacy_artifacts_destination="s3://bucket/old",
            )
    finally:
        sa.event.remove(engine, "before_cursor_execute", check_parameters)
    assert checked == {"runs", "logged_models", "trace_info"}


@pytest.mark.parametrize("accessible", [True, False])
def test_repair_after_workspace_migration(
    legacy_database: Database, monkeypatch: pytest.MonkeyPatch, accessible: bool
):
    """Repair uses numeric project access, including child URIs under native roots."""
    uri, engine, metadata = legacy_database
    with engine.begin() as connection:
        connection.execute(
            metadata.tables["workspaces"].insert(), {"name": "project-113"}
        )
        for name in (
            "model_versions",
            "registered_model_tags",
            "registered_model_aliases",
            "model_version_tags",
            "registered_models",
        ):
            connection.execute(
                metadata.tables[name].update().values(workspace="project-113")
            )
        experiments = metadata.tables["experiments"]
        connection.execute(
            experiments.update()
            .where(experiments.c.experiment_id.in_([1, 2]))
            .values(workspace="project-113")
        )
        connection.execute(
            experiments.update()
            .where(experiments.c.experiment_id == 1)
            .values(artifact_location="mlflow-artifacts:/workspaces/project-113/1")
        )
        for name in ("experiment_tags", "registered_model_tags"):
            table = metadata.tables[name]
            connection.execute(table.delete().where(table.c.key == "project"))
    before = snapshot(engine, metadata)

    def response(request: httpx.Request) -> httpx.Response:
        assert str(request.url).endswith("/projects/113")
        return httpx.Response(200, json=PROJECT) if accessible else httpx.Response(404)

    options = (
        "--repair-artifact-uris",
        "--legacy-artifacts-destination",
        "s3://bucket/old",
        "--apply",
    )
    result, requests = invoke(uri, monkeypatch, response, *options)
    assert result.exit_code == 0, result.output
    assert len(requests) == 1
    after = snapshot(engine, metadata)
    if not accessible:
        assert after == before
        return
    assert after["runs"] != before["runs"]
    assert after["experiments"] == before["experiments"]
    monkeypatch.undo()
    result, _ = invoke(uri, monkeypatch, response, *options)
    assert result.exit_code == 0, result.output
    assert snapshot(engine, metadata) == after


@pytest.mark.parametrize(
    ("table", "column", "value", "root", "message"),
    [
        (
            "runs",
            "artifact_uri",
            "mlflow-artifacts:/1/../secret",
            "s3://bucket",
            "ambiguous",
        ),
        (
            "runs",
            "artifact_uri",
            "mlflow-artifacts:/1/%2e%2e/secret",
            "s3://bucket",
            "ambiguous",
        ),
        (
            "runs",
            "artifact_uri",
            "mlflow-artifacts://other/1/run",
            "s3://bucket",
            "Unsupported",
        ),
        ("runs", "artifact_uri", "mlflow-artifacts:/3/run", "s3://bucket", "attribute"),
        (
            "runs",
            "artifact_uri",
            "mlflow-artifacts:/1/run",
            "s3://bucket/" + "x" * 200,
            "limit",
        ),
        (
            "runs",
            "artifact_uri",
            "mlflow-artifacts:/1/run",
            "s3://user:secret@bucket",
            "credentials",
        ),
        ("runs", "artifact_uri", "mlflow-artifacts:/1/run", "https://bucket", "s3://"),
        (
            "model_versions",
            "source",
            "mlflow-artifacts:/3/run/model",
            "s3://bucket",
            "crosses",
        ),
        (
            "model_versions",
            "source",
            "models:/missing/1",
            "s3://bucket",
            "resolve",
        ),
        (
            "model_versions",
            "storage_location",
            "models:/classifier/1",
            "s3://bucket",
            "Circular",
        ),
    ],
)
def test_unsafe_metadata_conversion_rolls_back(  # noqa: PLR0917
    legacy_database: Database,
    monkeypatch: pytest.MonkeyPatch,
    table: str,
    column: str,
    value: str,
    root: str,
    message: str,
):
    """Do not guess mappings or truncate persisted URIs."""
    uri, engine, metadata = legacy_database
    with engine.begin() as connection:
        connection.execute(metadata.tables[table].update().values({column: value}))
    before = snapshot(engine, metadata)
    result, _ = invoke(
        uri,
        monkeypatch,
        httpx.Response(200, json=PROJECT),
        "--legacy-artifacts-destination",
        root,
        "--apply",
    )
    assert result.exit_code != 0
    assert message in result.output
    assert snapshot(engine, metadata) == before


@pytest.mark.parametrize("scheme", ["runs", "models", "version", "alias"])
def test_artifact_indirection_is_preserved(
    legacy_database: Database, monkeypatch: pytest.MonkeyPatch, scheme: str
):
    """Keep indirection when its referenced historical resource is converted."""
    uri, engine, metadata = legacy_database
    location = {
        "runs": f"runs:/{'a' * 32}/model",
        "models": f"models:/m-{'c' * 32}",
        "version": "models:/classifier/1",
        "alias": "models:/classifier@champion",
    }[scheme]
    with engine.begin() as connection:
        versions = metadata.tables["model_versions"]
        if scheme in {"version", "alias"}:
            connection.execute(
                versions.insert(),
                {
                    "name": "classifier",
                    "version": 2,
                    "source": location,
                    "storage_location": location,
                },
            )
        else:
            connection.execute(
                versions.update().values(source=location, storage_location=location)
            )
    result, _ = invoke(
        uri,
        monkeypatch,
        httpx.Response(200, json=PROJECT),
        "--legacy-artifacts-destination",
        "s3://bucket/old",
        "--apply",
    )
    assert result.exit_code == 0, result.output
    with engine.connect() as connection:
        assert connection.exec_driver_sql(
            "SELECT source, storage_location FROM model_versions WHERE version=?",
            (2 if scheme in {"version", "alias"} else 1,),
        ).one() == (location, location)


def test_custom_workspace_root_is_not_guessed(
    legacy_database: Database, monkeypatch: pytest.MonkeyPatch
):
    """Do not overwrite a workspace's explicit artifact-root configuration."""
    uri, engine, metadata = legacy_database
    with engine.begin() as connection:
        connection.execute(
            metadata.tables["workspaces"].insert(),
            {"name": "project-113", "default_artifact_root": "s3://other/root"},
        )
    before = snapshot(engine, metadata)
    result, _ = invoke(
        uri,
        monkeypatch,
        httpx.Response(200, json=PROJECT),
        "--legacy-artifacts-destination",
        "s3://bucket/old",
        "--apply",
    )
    assert result.exit_code != 0
    assert "custom workspace root" in result.output
    assert snapshot(engine, metadata) == before


@pytest.fixture
def database(upgraded_database: Path, tmp_path: Path) -> Iterator[Database]:
    """Seed tagged resources, deleted data, and complete registry descendants."""
    path = tmp_path / "mlflow.db"
    shutil.copyfile(upgraded_database, path)
    uri = f"sqlite:///{path}"
    engine = sa.create_engine(uri)
    metadata = sa.MetaData()
    metadata.reflect(bind=engine)
    data = {
        "experiments": [
            {"experiment_id": 1, "name": "training", "lifecycle_stage": "active"},
            {"experiment_id": 2, "name": "deleted", "lifecycle_stage": "deleted"},
            {"experiment_id": 3, "name": "untagged", "lifecycle_stage": "active"},
        ],
        "experiment_tags": [
            {"experiment_id": 1, "key": "project", "value": "group/nested/project"},
            {"experiment_id": 2, "key": "project", "value": "group/nested/project"},
            {"experiment_id": 1, "key": "keep", "value": "experiment metadata"},
        ],
        "runs": [
            {
                "run_uuid": "a" * 32,
                "experiment_id": 1,
                "artifact_uri": "s3://bucket/1/run/artifacts",
                "lifecycle_stage": "active",
            }
        ],
        "params": [{"run_uuid": "a" * 32, "key": "epochs", "value": "10"}],
        "registered_models": [{"name": "classifier"}, {"name": "untagged"}],
        "registered_model_tags": [
            {"name": "classifier", "key": "project", "value": "group/nested/project"},
            {"name": "classifier", "key": "keep", "value": "model metadata"},
        ],
        "model_versions": [
            {
                "name": "classifier",
                "version": 1,
                "run_id": "a" * 32,
                "source": "s3://bucket/1/run/artifacts/model",
            }
        ],
        "model_version_tags": [
            {"name": "classifier", "version": 1, "key": "keep", "value": "version"}
        ],
        "registered_model_aliases": [
            {"name": "classifier", "version": 1, "alias": "champion"}
        ],
    }
    with engine.begin() as connection:
        for table, rows in data.items():
            connection.execute(metadata.tables[table].insert(), rows)
    yield uri, engine, metadata
    engine.dispose()


def snapshot(engine: sa.Engine, metadata: sa.MetaData) -> dict[str, list[str]]:
    """Capture stored values, including descendants, to detect unintended changes."""
    with engine.connect() as connection:
        return {
            name: sorted(repr(tuple(row)) for row in connection.execute(table.select()))
            for name, table in metadata.tables.items()
        }


def invoke(
    uri: str,
    monkeypatch: pytest.MonkeyPatch,
    response: httpx.Response
    | httpx.RequestError
    | Callable[[httpx.Request], httpx.Response],
    *options: str,
) -> tuple[Result, list[httpx.Request]]:
    """Run the real CLI with only GitLab transport replaced."""
    requests: list[httpx.Request] = []
    client_type = httpx.Client

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["Authorization"] == "Bearer migration-token"
        if callable(response):
            return response(request)
        assert str(request.url) == (
            "https://gitlab.example.test/api/v4/projects/group%2Fnested%2Fproject"
        )
        if isinstance(response, httpx.RequestError):
            raise response
        return response

    def client(**kwargs: object) -> httpx.Client:
        # Other libraries (e.g. MLflow) may also build clients while the CLI runs.
        if "transport" in kwargs:
            return client_type(**kwargs)  # type: ignore[arg-type]
        assert set(kwargs) == {"base_url", "headers", "timeout", "follow_redirects"}
        return client_type(**kwargs, transport=httpx.MockTransport(respond))  # type: ignore[arg-type]

    monkeypatch.setattr("mlflow_sharinghub._cli.httpx.Client", client)
    result = CliRunner().invoke(
        main,
        [
            "migrate",
            "--database-uri",
            uri,
            "--gitlab-url",
            "https://gitlab.example.test",
            *options,
        ],
        env={"GITLAB_TOKEN": "migration-token"},
    )
    return result, requests


def test_preview_apply_and_rerun(database: Database, monkeypatch: pytest.MonkeyPatch):
    """Preserve data in preview, migrate descendants atomically, and allow reruns."""
    uri, engine, metadata = database
    before = snapshot(engine, metadata)
    response = httpx.Response(200, json=PROJECT)
    result, requests = invoke(uri, monkeypatch, response)
    assert result.exit_code == 0, result.output
    assert "Would migrate 3 resources; 2 untagged." in result.output
    assert len(requests) == 1
    assert snapshot(engine, metadata) == before

    monkeypatch.undo()
    result, requests = invoke(uri, monkeypatch, response, "--apply")
    assert result.exit_code == 0, result.output
    assert "Migrated 3 resources; 2 untagged." in result.output
    after = snapshot(engine, metadata)
    changed = {
        "experiments",
        "experiment_tags",
        "registered_models",
        "registered_model_tags",
        "model_versions",
        "model_version_tags",
        "registered_model_aliases",
        "workspaces",
    }
    for name in before.keys() - changed:
        assert after[name] == before[name]
    for name in (
        "runs",
        "params",
        "model_versions",
        "model_version_tags",
        "registered_model_aliases",
    ):
        expected = [row.replace("'default'", "'project-113'") for row in before[name]]
        assert after[name] == expected
    with engine.connect() as connection:
        experiments = metadata.tables["experiments"]
        rows = connection.execute(
            sa.select(
                experiments.c.experiment_id,
                experiments.c.workspace,
                experiments.c.lifecycle_stage,
            ).order_by(experiments.c.experiment_id)
        ).all()
        assert rows == [
            (1, "project-113", "active"),
            (2, "project-113", "deleted"),
            (3, "default", "active"),
        ]
        assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []
        for name in ("experiment_tags", "registered_model_tags"):
            tags = metadata.tables[name]
            assert connection.execute(sa.select(tags.c.key, tags.c.value)).all() == [
                (
                    "keep",
                    "experiment metadata"
                    if name == "experiment_tags"
                    else "model metadata",
                )
            ]
        models = metadata.tables["registered_models"]
        workspaces = metadata.tables["workspaces"]
        assert (
            connection.execute(
                sa.select(workspaces.c.description).where(
                    workspaces.c.name == "project-113"
                )
            ).scalar_one()
            == "Project name (new/group/project)"
        )
        assert set(
            connection.execute(sa.select(models.c.name, models.c.workspace))
        ) == {
            ("classifier", "project-113"),
            ("untagged", "default"),
        }
    monkeypatch.undo()
    result, requests = invoke(uri, monkeypatch, response, "--apply")
    assert result.exit_code == 0, result.output
    assert not requests
    assert snapshot(engine, metadata) == after


@pytest.mark.parametrize(
    "response",
    [httpx.Response(status) for status in (301, 401, 429, 500)]
    + [
        httpx.Response(200, json=data)
        for data in (
            {},
            [],
            {"id": True},
            {"id": 0},
            {"id": "113"},
            {"id": 113},
            {**PROJECT, "name": ""},
            {**PROJECT, "path_with_namespace": None},
        )
    ]
    + [
        httpx.Response(200, content=b"not json"),
        httpx.ConnectError("Request with migration-token failed"),
    ],
)
def test_gitlab_failure_leaves_database_unchanged(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    response: httpx.Response | httpx.RequestError,
):
    """Never remove tags or create workspaces after lookup failures."""
    uri, engine, metadata = database
    before = snapshot(engine, metadata)
    result, _ = invoke(uri, monkeypatch, response, "--apply")
    assert result.exit_code != 0
    assert "Error:" in result.output
    assert "migration-token" not in result.output
    assert snapshot(engine, metadata) == before


@pytest.mark.parametrize(
    "location",
    [
        "https://gitlab.example.test/api/v4/projects/113",
        "/api/v4/projects/113",
        "113",
    ],
)
def test_moved_project_uses_new_location(
    database: Database, monkeypatch: pytest.MonkeyPatch, location: str
):
    """Resolve moved paths with the token and migrate all associated resources."""
    uri, engine, metadata = database

    def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/group%2Fnested%2Fproject"):
            return httpx.Response(301, headers={"Location": location})
        assert str(request.url) == "https://gitlab.example.test/api/v4/projects/113"
        return httpx.Response(200, json=PROJECT)

    result, requests = invoke(uri, monkeypatch, respond, "--apply")
    assert result.exit_code == 0, result.output
    assert "Migrated 3 resources" in result.output
    assert len(requests) == 2
    with engine.connect() as connection:
        models = metadata.tables["registered_models"]
        workspaces = metadata.tables["workspaces"]
        assert (
            connection.execute(
                sa.select(workspaces.c.description).where(
                    workspaces.c.name == "project-113"
                )
            ).scalar_one()
            == "Project name (new/group/project)"
        )
        assert (
            connection.execute(
                sa.select(models.c.workspace).where(models.c.name == "classifier")
            ).scalar_one()
            == "project-113"
        )
        for name in ("experiment_tags", "registered_model_tags"):
            tags = metadata.tables[name]
            assert (
                connection.execute(
                    sa.select(tags.c.key).where(tags.c.key == "project")
                ).all()
                == []
            )


@pytest.mark.parametrize(
    "location",
    [
        "",
        "https://other.example.test/api/v4/projects/113",
        "http://gitlab.example.test/api/v4/projects/113",
        "https://user:password@gitlab.example.test/api/v4/projects/113",
        "/users/sign_in",
        "/api/v4/projects/113#fragment",
        "/api/v4/projects/group%2Fnested%2Fproject",
    ],
)
def test_invalid_project_redirect_aborts_without_changes(
    database: Database, monkeypatch: pytest.MonkeyPatch, location: str
):
    """Reject missing, unsafe, or looping redirects before sending another token."""
    uri, engine, metadata = database
    before = snapshot(engine, metadata)
    result, requests = invoke(
        uri,
        monkeypatch,
        httpx.Response(301, headers={"Location": location} if location else {}),
        "--apply",
    )
    assert result.exit_code != 0
    assert "redirect" in result.output
    assert len(requests) == 1
    assert snapshot(engine, metadata) == before


@pytest.mark.parametrize("status", [200, 403, 404])
def test_project_redirect_chain(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    caplog: pytest.LogCaptureFixture,
):
    """Follow successive moves and preserve the inaccessible-project policy."""
    uri, engine, metadata = database
    before = snapshot(engine, metadata)

    def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/group%2Fnested%2Fproject"):
            return httpx.Response(301, headers={"Location": "/api/v4/projects/old"})
        if request.url.path.endswith("/old"):
            return httpx.Response(301, headers={"Location": "/api/v4/projects/113"})
        assert request.url.path.endswith("/113")
        return httpx.Response(status, json=PROJECT)

    result, requests = invoke(uri, monkeypatch, respond, "--apply")
    assert result.exit_code == 0, result.output
    assert len(requests) == 3
    if status != 200:
        assert "legacy tags unchanged" in caplog.text
        assert snapshot(engine, metadata) == before
    else:
        assert "Migrated 3 resources" in result.output


def test_project_redirect_limit(database: Database, monkeypatch: pytest.MonkeyPatch):
    """Bound even a chain in which every redirect location is different."""
    uri, engine, metadata = database
    before = snapshot(engine, metadata)
    calls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            301, headers={"Location": f"/api/v4/projects/moved-{calls}"}
        )

    result, requests = invoke(uri, monkeypatch, respond, "--apply")
    assert result.exit_code != 0
    assert "redirect loop or limit exceeded" in result.output
    assert len(requests) == 21
    assert snapshot(engine, metadata) == before


@pytest.mark.parametrize("status", [403, 404])
@pytest.mark.parametrize("apply", [False, True])
def test_inaccessible_projects_warn_and_continue(
    legacy_database: Database,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    status: int,
    apply: bool,
):
    """Skip inaccessible experiments and models, but migrate accessible projects."""
    uri, engine, metadata = legacy_database
    with engine.begin() as connection:
        tags = metadata.tables["experiment_tags"]
        connection.execute(
            tags.update()
            .where(tags.c.experiment_id == 2)
            .values(value="group/accessible")
        )
    before = snapshot(engine, metadata)

    def respond(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/group%2Faccessible"):
            return httpx.Response(200, json={**PROJECT, "id": 114})
        assert str(request.url).endswith("/group%2Fnested%2Fproject")
        return httpx.Response(status)

    result, requests = invoke(
        uri, monkeypatch, respond, *(["--apply"] if apply else [])
    )
    assert result.exit_code == 0, result.output
    assert f"{'Migrated' if apply else 'Would migrate'} 1 resources" in result.output
    assert len(requests) == 2
    warnings = [
        record
        for record in caplog.records
        if record.name == "mlflow_sharinghub.migration"
    ]
    assert len(warnings) == 1
    assert warnings[0].levelname == "WARNING"
    assert "group/nested/project" in warnings[0].message
    assert f"HTTP {status}" in warnings[0].message
    assert "legacy tags unchanged" in warnings[0].message
    after = snapshot(engine, metadata)
    if not apply:
        assert after == before
        return
    for name in before.keys() - {"experiments", "experiment_tags", "workspaces"}:
        assert after[name] == before[name]
    with engine.connect() as connection:
        experiments = metadata.tables["experiments"]
        assert connection.execute(
            sa.select(experiments.c.workspace).order_by(experiments.c.experiment_id)
        ).scalars().all() == ["default", "project-114", "default"]
        assert connection.execute(
            sa.select(tags.c.experiment_id).where(tags.c.key == "project")
        ).scalars().all() == [1]
        workspaces = metadata.tables["workspaces"]
        assert (
            connection.execute(
                sa.select(workspaces.c.name).where(workspaces.c.name == "project-113")
            ).first()
            is None
        )


def test_all_projects_inaccessible_leaves_database_unchanged(
    database: Database,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
):
    """Retain tags and avoid repeated lookups when all resources are skipped."""
    uri, engine, metadata = database
    before = snapshot(engine, metadata)
    result, requests = invoke(uri, monkeypatch, httpx.Response(404), "--apply")
    assert result.exit_code == 0, result.output
    assert "Migrated 0 resources" in result.output
    assert len(requests) == 1
    assert "legacy tags unchanged" in caplog.text
    assert snapshot(engine, metadata) == before


@pytest.mark.parametrize("conflict", ["experiment", "model", "workspace", "empty-tag"])
def test_conflicts_abort_before_writing(
    database: Database, monkeypatch: pytest.MonkeyPatch, conflict: str
):
    """Reject destination collisions, existing assignments, and ambiguous tags."""
    uri, engine, metadata = database
    with engine.begin() as connection:
        if conflict in {"experiment", "model"}:
            table = metadata.tables[
                "experiments" if conflict == "experiment" else "registered_models"
            ]
            connection.execute(
                table.insert().values(
                    name="training" if conflict == "experiment" else "classifier",
                    workspace="project-113",
                )
            )
        elif conflict == "workspace":
            table = metadata.tables["experiments"]
            connection.execute(
                table.update()
                .where(table.c.experiment_id == 1)
                .values(workspace="project-7")
            )
        else:
            tags = metadata.tables["experiment_tags"]
            connection.execute(
                tags.update().where(tags.c.key == "project").values(value="")
            )
    before = snapshot(engine, metadata)
    result, _ = invoke(uri, monkeypatch, httpx.Response(200, json=PROJECT), "--apply")
    assert result.exit_code != 0
    assert snapshot(engine, metadata) == before


def test_database_failure_rolls_back_all_moves(
    legacy_database: Database, monkeypatch: pytest.MonkeyPatch
):
    """A failure after moving experiments must also roll back workspace creation."""
    uri, engine, metadata = legacy_database
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TRIGGER reject_tag_delete BEFORE DELETE ON registered_model_tags "
            "BEGIN SELECT RAISE(ABORT, 'test failure'); END"
        )
    before = snapshot(engine, metadata)
    result, _ = invoke(
        uri,
        monkeypatch,
        httpx.Response(200, json=PROJECT),
        "--legacy-artifacts-destination",
        "s3://bucket/old",
        "--apply",
    )
    assert result.exit_code != 0
    assert "no migration changes committed" in result.output
    assert snapshot(engine, metadata) == before


def test_custom_tags_prefix_and_existing_workspace(
    database: Database, monkeypatch: pytest.MonkeyPatch
):
    """Support encoded legacy paths and retain an existing workspace's settings."""
    uri, engine, metadata = database
    with engine.begin() as connection:
        workspaces = metadata.tables["workspaces"]
        connection.execute(
            workspaces.insert().values(name="gitlab-113", description="Keep me")
        )
        experiments = metadata.tables["experiments"]
        connection.execute(
            experiments.update()
            .where(experiments.c.experiment_id == 1)
            .values(workspace="gitlab-113")
        )
        for name in ("experiment_tags", "registered_model_tags"):
            tags = metadata.tables[name]
            connection.execute(
                tags.update()
                .where(tags.c.key == "project")
                .values(key="sharinghub.project", value="group%2Fnested%2Fproject")
            )
    result, requests = invoke(
        uri,
        monkeypatch,
        httpx.Response(200, json=PROJECT),
        "--apply",
        "--project-tag",
        "sharinghub.project",
        "--workspace-prefix",
        "gitlab-",
    )
    assert result.exit_code == 0, result.output
    assert "Migrated 3 resources" in result.output
    assert len(requests) == 1
    with engine.connect() as connection:
        assert (
            connection.execute(
                sa.select(workspaces.c.description).where(
                    workspaces.c.name == "gitlab-113"
                )
            ).scalar_one()
            == "Keep me"
        )
        for name in ("experiment_tags", "registered_model_tags"):
            tags = metadata.tables[name]
            assert (
                connection.execute(
                    sa.select(tags.c.key).where(tags.c.key == "sharinghub.project")
                ).all()
                == []
            )


@pytest.fixture
def suffixed_database(database: Database) -> Database:
    """Seed names produced by SharingHub 0.2.0, including registry descendants."""
    _, engine, metadata = database
    with engine.begin() as connection:
        experiments = metadata.tables["experiments"]
        connection.execute(
            experiments.update()
            .where(experiments.c.experiment_id == 1)
            .values(name="training (113)")
        )
        # This seeding connection does not enable FK cascades.
        for name in (
            "registered_models",
            "registered_model_tags",
            "model_versions",
            "model_version_tags",
            "registered_model_aliases",
        ):
            table = metadata.tables[name]
            connection.execute(
                table.update()
                .where(table.c.name == "classifier")
                .values(name="classifier (113)")
            )
    return database


def test_strips_project_suffix_on_migration(
    suffixed_database: Database, monkeypatch: pytest.MonkeyPatch
):
    """Preview and apply renames without losing model descendants or legacy tags."""
    uri, engine, metadata = suffixed_database
    before = snapshot(engine, metadata)
    result, _ = invoke(uri, monkeypatch, httpx.Response(200, json=PROJECT))
    assert result.exit_code == 0, result.output
    assert "Rename: 'training (113)' -> 'training'" in result.output
    assert "Rename: 'classifier (113)' -> 'classifier'" in result.output
    assert snapshot(engine, metadata) == before
    monkeypatch.undo()
    result, _ = invoke(uri, monkeypatch, httpx.Response(200, json=PROJECT), "--apply")
    assert result.exit_code == 0, result.output
    with engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT name FROM experiments WHERE experiment_id=1"
            ).scalar_one()
            == "training"
        )
        for name in (
            "model_versions",
            "model_version_tags",
            "registered_model_aliases",
        ):
            table = metadata.tables[name]
            assert connection.execute(
                sa.select(table.c.workspace, table.c.name)
            ).all() == [("project-113", "classifier")]
        assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []
        assert (
            connection.exec_driver_sql(
                "SELECT count(*) FROM registered_model_tags WHERE key='project'"
            ).scalar_one()
            == 0
        )
    after = snapshot(engine, metadata)
    monkeypatch.undo()
    result, _ = invoke(uri, monkeypatch, httpx.Response(200, json=PROJECT), "--apply")
    assert result.exit_code == 0, result.output
    assert snapshot(engine, metadata) == after


@pytest.mark.parametrize("kind", ["experiment", "model"])
@pytest.mark.parametrize("existing", [True, False])
def test_stripped_name_collision_is_atomic(
    suffixed_database: Database,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    existing: bool,
):
    """Check normalized names against both planned and already-present resources."""
    uri, engine, metadata = suffixed_database
    table = metadata.tables[
        "experiments" if kind == "experiment" else "registered_models"
    ]
    with engine.begin() as connection:
        if existing:
            connection.execute(
                metadata.tables["workspaces"].insert(), {"name": "project-113"}
            )
        values = {
            "name": "training" if kind == "experiment" else "classifier",
            "workspace": "project-113" if existing else "default",
        }
        if kind == "experiment":
            values.update(experiment_id=4, lifecycle_stage="active")
        connection.execute(table.insert(), values)
        if not existing:
            tags = metadata.tables[
                "experiment_tags" if kind == "experiment" else "registered_model_tags"
            ]
            identity = (
                {"experiment_id": 4} if kind == "experiment" else {"name": "classifier"}
            )
            connection.execute(
                tags.insert(),
                {**identity, "key": "project", "value": "group/nested/project"},
            )
    before = snapshot(engine, metadata)
    result, _ = invoke(uri, monkeypatch, httpx.Response(200, json=PROJECT), "--apply")
    assert result.exit_code != 0
    assert "Conflicting" in result.output
    assert snapshot(engine, metadata) == before


@pytest.mark.parametrize(
    "name", ["training (999)", "(113) training", "training (113) extra"]
)
def test_preserves_other_name_formats(
    database: Database, monkeypatch: pytest.MonkeyPatch, name: str
):
    """Only remove the exact trailing suffix matching the resolved project."""
    uri, engine, metadata = database
    with engine.begin() as connection:
        experiments = metadata.tables["experiments"]
        connection.execute(
            experiments.update()
            .where(experiments.c.experiment_id == 1)
            .values(name=name)
        )
    result, _ = invoke(uri, monkeypatch, httpx.Response(200, json=PROJECT), "--apply")
    assert result.exit_code == 0, result.output
    with engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT name FROM experiments WHERE experiment_id=1"
            ).scalar_one()
            == name
        )


def test_already_migrated_names_are_preserved(
    suffixed_database: Database, monkeypatch: pytest.MonkeyPatch
):
    """Do not rename resources already assigned to their project workspace."""
    uri, engine, metadata = suffixed_database
    with engine.begin() as connection:
        connection.execute(
            metadata.tables["workspaces"].insert(), {"name": "project-113"}
        )
        experiments = metadata.tables["experiments"]
        connection.execute(
            experiments.update()
            .where(experiments.c.experiment_id == 1)
            .values(workspace="project-113")
        )
        for name in (
            "registered_models",
            "registered_model_tags",
            "model_versions",
            "model_version_tags",
            "registered_model_aliases",
        ):
            table = metadata.tables[name]
            connection.execute(
                table.update()
                .where(table.c.name == "classifier (113)")
                .values(workspace="project-113")
            )
    result, _ = invoke(uri, monkeypatch, httpx.Response(200, json=PROJECT), "--apply")
    assert result.exit_code == 0, result.output
    assert "Rename:" not in result.output
    with engine.connect() as connection:
        assert (
            connection.exec_driver_sql(
                "SELECT name FROM experiments WHERE experiment_id=1"
            ).scalar_one()
            == "training (113)"
        )
        assert (
            connection.exec_driver_sql(
                "SELECT name FROM registered_models WHERE workspace='project-113'"
            ).scalar_one()
            == "classifier (113)"
        )


def test_empty_stripped_name_aborts(
    database: Database, monkeypatch: pytest.MonkeyPatch
):
    """Never migrate an empty name produced by removing the suffix."""
    uri, engine, metadata = database
    with engine.begin() as connection:
        experiments = metadata.tables["experiments"]
        connection.execute(
            experiments.update()
            .where(experiments.c.experiment_id == 1)
            .values(name=" (113)")
        )
    before = snapshot(engine, metadata)
    result, _ = invoke(uri, monkeypatch, httpx.Response(200, json=PROJECT), "--apply")
    assert result.exit_code != 0
    assert "empty resource name" in result.output
    assert snapshot(engine, metadata) == before


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("models:/classifier (113)/1", "models:/classifier/1"),
        ("models:/classifier (113)@champion", "models:/classifier@champion"),
    ],
)
def test_model_indirection_follows_renamed_model(
    suffixed_database: Database,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    expected: str,
):
    """Update explicit database model URI dependencies when a registered model is renamed."""
    uri, engine, metadata = suffixed_database
    with engine.begin() as connection:
        connection.execute(
            metadata.tables["model_versions"].insert(),
            {
                "name": "classifier (113)",
                "version": 2,
                "source": source,
                "storage_location": source,
            },
        )
    result, _ = invoke(uri, monkeypatch, httpx.Response(200, json=PROJECT), "--apply")
    assert result.exit_code == 0, result.output
    with engine.connect() as connection:
        assert connection.exec_driver_sql(
            "SELECT name, source, storage_location FROM model_versions WHERE version=2"
        ).one() == ("classifier", expected, expected)


def test_requires_upgraded_existing_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Do not initialize or upgrade an absent or outdated database implicitly."""
    path = tmp_path / "missing.db"
    uri = f"sqlite:///{path}"
    response = httpx.Response(200, json=PROJECT)
    result, requests = invoke(uri, monkeypatch, response)
    assert result.exit_code != 0
    assert not path.exists()
    assert not requests
    path.touch()
    monkeypatch.undo()
    result, requests = invoke(uri, monkeypatch, response)
    assert result.exit_code != 0
    assert "mlflow db upgrade" in result.output
    assert not requests
    engine = sa.create_engine(uri)
    try:
        assert sa.inspect(engine).get_table_names() == []
    finally:
        engine.dispose()
