"""Exercise the native Flask and FastAPI applications with fake providers."""

import base64
import os
import secrets
import stat
from concurrent.futures import ThreadPoolExecutor
from itertools import count
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import Mock

import anyio
import anyio.lowlevel
import httpx
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from flask import Flask
from mlflow.entities import FileInfo, Workspace
from mlflow.entities.presigned_download import PresignedDownloadUrlResponse
from mlflow.store.artifact.s3_artifact_repo import S3ArtifactRepository

from mlflow_sharinghub.auth import (
    SharingHubASGI,
    SharingHubWSGI,
    _minimum_access_level,
    forwarded_headers,
    register_auth_routes,
)
from mlflow_sharinghub.config import Settings, validate_server_configuration
from mlflow_sharinghub.migration import migrate
from mlflow_sharinghub.provider.base import ProviderError
from mlflow_sharinghub.provider.gitlab import GitLabProvider
from mlflow_sharinghub.provider.sharinghub import SharingHubProvider
from mlflow_sharinghub.services import (
    SharinghubWorkspaceProvider,
    User,
    get_services,
    request_user,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from _typeshed.wsgi import StartResponse, WSGIEnvironment
    from fastapi import FastAPI
    from starlette.types import Message, Receive, Scope, Send

type Server = tuple[FastAPI, SharinghubWorkspaceProvider, dict[str, tuple[int, int]]]
WORKSPACES = "/api/3.0/mlflow/workspaces"
EXPERIMENTS = "/api/2.0/mlflow/experiments"
PROJECT_IDS = count(1000)


@pytest.fixture(scope="module")
def server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Server]:
    """Initialize the native apps with isolated SQL/artifacts and fake SharingHub."""
    root = tmp_path_factory.mktemp("server")
    uri = f"sqlite:///{root / 'mlflow.db'}"
    environment = {
        "MLFLOW_FLASK_SERVER_SECRET_KEY": secrets.token_urlsafe(32),
        "MLFLOW_SHARINGHUB_SESSION_COOKIE_SECURE": "false",
        "MLFLOW_SHARINGHUB_SESSION_DIR": str(root / "sessions"),
        "MLFLOW_ENABLE_WORKSPACES": "true",
        "MLFLOW_SERVER_ENABLE_GRAPHQL_AUTH": "true",
        "MLFLOW_SERVER_ENABLE_JOB_EXECUTION": "false",
        "MLFLOW_SERVER_JOB_ENABLE_PERIODIC_TASKS": "false",
        "MLFLOW_SQL_TRACE_ROLLUPS_ENABLED": "false",
        "MLFLOW_DISABLE_AGENT_HINT": "true",
        "MLFLOW_WORKSPACE_STORE_URI": f"sharinghub:{uri}",
        "GITLAB_URL": "https://gitlab.example.test",
        "SHARINGHUB_URL": "https://sharinghub.example.test",
        "GITLAB_OAUTH_CLIENT_ID": "test-client",
        "GITLAB_OAUTH_CLIENT_SECRET": secrets.token_urlsafe(32),
        "GITLAB_TOPIC": "mlflow",
        "MLFLOW_SHARINGHUB_CACHE_TTL": "0",
        "MLFLOW_SHARINGHUB_WORKSPACE_PREFIX": "project-",
        "MLFLOW_SHARINGHUB_HTTP_TIMEOUT": "1",
        "_MLFLOW_SERVER_FILE_STORE": uri,
        "_MLFLOW_SERVER_ARTIFACT_ROOT": "mlflow-artifacts:/",
        "_MLFLOW_SERVER_SERVE_ARTIFACTS": "true",
        "_MLFLOW_SERVER_ARTIFACT_DESTINATION": str(root / "artifacts"),
        "_MLFLOW_SGI_NAME": "uvicorn",
        "MLFLOW_TRACKING_URI": uri,
    }
    valid = {
        "guest": (1, 10),
        "developer": (2, 30),
        "maintainer": (3, 40),
        "narrow": (2, 0),
        "changing": (4, 30),
    }
    with pytest.MonkeyPatch.context() as patch:
        for name, value in environment.items():
            patch.setenv(name, value)
        from mlflow_sharinghub.app import create_app  # noqa: PLC0415

        service = get_services()

        def sharinghub(request: httpx.Request) -> httpx.Response:
            token = request.headers.get("X-Gitlab-Token", "")
            if token not in valid:
                return httpx.Response(401)
            if request.url.path.endswith("/999999997"):
                return httpx.Response(404)
            _, level = valid[token]
            data = (
                {}
                if request.url.path.endswith("/auth/info")
                else {
                    "categories": []
                    if request.url.path.endswith("/999999998")
                    else ["ai-model"],
                    "access_level": {0: 0, 10: 1, 30: 3, 40: 4}[level],
                    "name": "Project name",
                    "path": "group/nested/project",
                }
            )
            return httpx.Response(200, json=data)

        with httpx.Client(transport=httpx.MockTransport(sharinghub)) as provider_client:
            patch.setattr(service.provider, "client", provider_client)
            application = create_app()
            yield application, service, valid


@pytest.fixture(params=["wsgi", "asgi"])
def client(request: pytest.FixtureRequest, server: Server) -> Iterator[httpx.Client]:
    """Cover both supported server interfaces using the same actual Flask app."""
    application, _, _ = server
    if request.param == "wsgi":
        from mlflow.server import app  # noqa: PLC0415

        with httpx.Client(
            transport=httpx.WSGITransport(app.wsgi_app), base_url="http://localhost"
        ) as client:
            yield client
    else:
        with_client = TestClient(application, base_url="http://localhost")
        try:
            yield with_client
        finally:
            with_client.close()


def headers(token: str = "developer", workspace: str | None = None) -> dict[str, str]:  # noqa: S107
    """Supply fake credentials and the optional selected project."""
    result = {"Authorization": f"Bearer {token}"}
    if workspace:
        result["X-MLFLOW-WORKSPACE"] = workspace
    return result


@pytest.mark.parametrize(
    ("gitlab_url", "sharinghub_url", "provider_type"),
    [
        ("https://gitlab.example.test", "", GitLabProvider),
        ("", "https://sharinghub.example.test", SharingHubProvider),
        (
            "https://gitlab.example.test",
            "https://sharinghub.example.test",
            SharingHubProvider,
        ),
    ],
)
def test_workspace_uses_only_selected_provider(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    gitlab_url: str,
    sharinghub_url: str,
    provider_type: type,
):
    """Choose SharingHub first and never instantiate the other provider."""
    monkeypatch.setenv("GITLAB_URL", gitlab_url)
    monkeypatch.setenv("SHARINGHUB_URL", sharinghub_url)
    monkeypatch.setenv("SHARINGHUB_AUTH_DEFAULT_TOKEN", "true")
    monkeypatch.setenv("GITLAB_TOPIC", "mlflow")
    monkeypatch.setenv("MLFLOW_FLASK_SERVER_SECRET_KEY", secrets.token_urlsafe(32))
    monkeypatch.setenv("MLFLOW_SHARINGHUB_CACHE_TTL", "0")
    unused_type = (
        GitLabProvider if provider_type is SharingHubProvider else SharingHubProvider
    )
    monkeypatch.setattr(unused_type, "__init__", Mock(side_effect=AssertionError))
    service = SharinghubWorkspaceProvider(
        f"sharinghub:sqlite:///{tmp_path / 'workspace.db'}"
    )
    assert isinstance(service.provider, provider_type)

    requests = []
    invalid_metadata = False

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if provider_type is GitLabProvider:
            data = (
                {"id": 123}
                if request.url.path.endswith("/user")
                else {
                    "topics": ["mlflow"],
                    "permissions": {"project_access": {"access_level": 30}},
                    "name": "Project name",
                    "path_with_namespace": "group/nested/project",
                }
            )
        else:
            data = (
                {}
                if request.url.path.endswith("/auth/info")
                else {
                    "categories": ["ai-model"],
                    "access_level": 3,
                    "name": "Project name",
                    "path": "group/nested/project",
                }
            )
        if invalid_metadata and "name" in data:
            data["name"] = ""
        return httpx.Response(200, json=data)

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        original_client = service.provider.client
        service.provider.client = client
        try:
            for credential_headers, session in (
                ({"authorization": "Bearer token"}, None),
                ({"x-gitlab-token": "token"}, None),
                ({}, {"access_token": "token"}),
            ):
                user = service.authenticate(credential_headers, session)
                assert service.level(user, "project-42") == 30
            workspace = service.get_workspace_for_user(
                user, "project-42", provision=True
            )
            assert workspace.description == "Project name (group/nested/project)"
            assert (
                service.create_workspace_for_user(
                    user, Workspace(name="project-43", description="Custom description")
                ).description
                == "Custom description"
            )
            invalid_metadata = True
            with pytest.raises(ProviderError) as error:
                service.get_workspace_for_user(user, "project-44", provision=True)
            assert error.value.get_http_status_code() == 503
            assert "project-44" not in {
                workspace.name for workspace in service.catalog.list_workspaces()
            }
            assert all(
                request.url.host
                == (
                    "gitlab.example.test"
                    if gitlab_url and not sharinghub_url
                    else "sharinghub.example.test"
                )
                for request in requests
            )
            if sharinghub_url:
                assert all(
                    request.headers["x-gitlab-token"] == "token" for request in requests
                )
                user = service.authenticate({"cookie": "sharinghub-session=cookie"})
                assert service.level(user, "project-42") == 30
                assert requests[-1].headers["cookie"] == "sharinghub-session=cookie"
                user = service.authenticate({})
                assert service.level(user, "project-42") == 30
                assert "x-gitlab-token" not in requests[-1].headers
                assert "cookie" not in requests[-1].headers
        finally:
            original_client.close()
            service.provider.cache.engine.dispose()
            service.catalog._engine.dispose()  # noqa: SLF001


def test_authentication_and_bootstrap(client: httpx.Client):
    """Require provider authentication without trusting a supplied Basic username."""
    assert client.get(WORKSPACES).status_code == 401
    assert client.get(WORKSPACES, headers=headers("invalid")).status_code == 401
    encoded = base64.b64encode(b"ignored-username:developer").decode()
    response = client.get(
        "/api/2.0/mlflow/users/current", headers={"Authorization": f"Basic {encoded}"}
    )
    assert response.status_code == 401, response.text
    assert request_user.get() is None


def test_health_allows_unauthenticated_internal_host(client: httpx.Client):
    """Keep the chart's unauthenticated service health check usable."""
    assert (
        client.get("/health", headers={"Host": "internal-service"}).status_code == 200
    )


def test_server_side_browser_session_authenticates_api(server: Server):
    """Use the browser's server-side session for cookie-authenticated API requests."""
    from mlflow.server import app  # noqa: PLC0415

    with app.test_client() as browser:
        with browser.session_transaction() as saved_session:
            saved_session["auth"] = {"access_token": "guest"}
        response = browser.get(WORKSPACES)
        management = browser.get("/manage")
        login_page = browser.get("/auth")
    assert response.status_code == 200, response.text
    assert management.status_code == 200, management.text
    assert "Manage workspaces" in management.text
    assert 'class="back-link" href="/">Back to MLflow</a>' in management.text
    assert 'data-auth-url="/auth"' in management.text
    assert 'href="/">Back</a>' in login_page.text
    assert 'href="/auth/logout">Logout</a>' in login_page.text
    assert "access_token" not in login_page.text
    assert stat.S_IMODE(Path(server[1].settings.session_dir).stat().st_mode) == 0o700


def test_manage_page_lists_only_workspaces_the_user_can_manage(
    client: httpx.Client, server: Server
):
    """Keep the management page scoped to already-provisioned Maintainer workspaces."""
    service = server[1]
    name = f"project-{next(PROJECT_IDS)}"
    service.catalog.create_workspace(Workspace(name=name))
    try:
        for token, can_manage in (
            ("guest", False),
            ("developer", False),
            ("maintainer", True),
        ):
            response = client.get("/manage", headers=headers(token))
            assert response.status_code == 200, response.text
            assert (name in response.text) is can_manage
            assert ("data-delete-workspace" in response.text) is can_manage
    finally:
        service.catalog.delete_workspace(name)


def test_mlflow_home_injects_workspaces_button(client: httpx.Client):
    """Load the patch that places management beside workspace creation."""
    response = client.get("/", headers=headers())
    assert response.status_code == 200, response.text
    assert "data-sharinghub-manage-button" in response.text
    assert 'data-manage-url="/manage"' in response.text
    assert "/manage-assets/workspaces-page.js" in response.text
    script = client.get("/manage-assets/workspaces-page.js", headers=headers())
    assert script.status_code == 200, script.text
    assert "mlflow.home.workspaces.create_button" in script.text
    assert "Manage workspaces" in script.text
    assert 'buttonRow.style.justifyContent = "flex-end"' in script.text
    assert 'headingGroup.style.marginInlineEnd = "auto"' in script.text


def test_manage_button_preserves_static_prefix(server: Server):
    """Build prefixed management, API, and asset links for reverse proxies."""
    app = Flask("prefixed-manage")
    from mlflow_sharinghub.manage import register_manage_routes  # noqa: PLC0415

    register_manage_routes(app, "/edge")

    @app.get("/edge/")
    def home() -> str:
        return '<!doctype html><div id="root"></div></body>'

    service = server[1]
    context_token = request_user.set(
        User("test", "test", service, "maintainer", "token")
    )
    try:
        client = app.test_client()
        response = client.get("/edge/")
        management = client.get("/edge/manage")
    finally:
        request_user.reset(context_token)
    assert response.status_code == 200
    assert "data-sharinghub-manage-button" in response.text
    assert 'data-manage-url="/edge/manage"' in response.text
    assert "/edge/manage-assets/workspaces-page.js" in response.text
    assert management.status_code == 200, management.text
    assert 'data-api-base="/edge/api/3.0/mlflow/workspaces/"' in management.text
    assert "/edge/manage-assets/manage-page.js" in management.text
    assert 'class="back-link" href="/edge/">Back to MLflow</a>' in management.text
    assert 'data-auth-url="/edge/auth"' in management.text


@pytest.mark.parametrize(
    "path",
    [
        "/api/2.0/mlflow/experiments/search",
        "/api/2.0/mlflow/experiments/search-datasets",
        "/api/3.0/mlflow/traces/batchGetInfos",
        "/api/3.0/mlflow/traces/calculate-filter-correlation",
    ],
)
def test_read_only_post_routes_allow_guest_membership(path: str):
    """Keep MLflow read-only POST operations accessible to project Guests."""
    assert _minimum_access_level("POST", path) < _minimum_access_level(
        "POST", path + "/write"
    )


def test_browser_login_routes_restore_provider_choices(client: httpx.Client):
    """Offer provider login and redirect through SharingHub's legacy endpoint."""
    page = client.get("/auth")
    assert page.status_code == 200, page.text
    assert '<div class="login-container">' in page.text
    assert 'alt="Logo SharingHub"' in page.text
    assert "Sign in with GitLab" in page.text
    assert "Sign in with SharingHub" in page.text
    assert 'href="/">Back</a>' in page.text
    response = client.get("/auth/login/sharinghub", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["Location"].startswith(
        "https://sharinghub.example.test/api/auth/login?"
    )
    assert (
        "redirect_uri=http%3A%2F%2Flocalhost%2Fauth%2F" in response.headers["Location"]
    )


@pytest.mark.parametrize(
    ("auto_redirect", "prefix", "expected"),
    [
        (True, "", "/"),
        (True, "/mlflow", "/mlflow/"),
        (False, "", "/auth/"),
    ],
)
def test_authorize_redirect_destination(
    server: Server,
    tmp_path: Path,
    auto_redirect: bool,
    prefix: str,
    expected: str,
):
    """Return to the service root after OAuth when automatic redirect is enabled."""
    app = Flask("authorize-redirect")
    settings = server[1].settings.model_copy(
        update={
            "session_dir": str(tmp_path / "sessions"),
            "login_auto_redirect": auto_redirect,
        }
    )
    register_auth_routes(app, settings, prefix)
    oauth_client = Mock()
    oauth_client.authorize_access_token.return_value = {"access_token": "token"}
    oauth = Mock()
    oauth.create_client.return_value = oauth_client
    app.extensions["sharinghub_oauth"] = oauth

    with app.test_client() as client:
        response = client.get(f"{prefix}/auth/authorize", follow_redirects=False)

    assert response.status_code == 302
    assert response.headers["Location"] == expected


def test_unauthenticated_browser_receives_login_template(client: httpx.Client):
    """Render the original sign-in page for browser requests, not API requests."""
    page = client.get("/", headers={"Accept": "text/html"})
    assert page.status_code == 401
    assert '<div class="login-container">' in page.text
    assert 'href="/auth/login/gitlab"' in page.text
    assert 'href="/auth/login/sharinghub"' in page.text
    api = client.get(WORKSPACES, headers={"Accept": "application/json"})
    assert api.status_code == 401
    assert api.json()["error_code"] == "UNAUTHENTICATED"


@pytest.mark.parametrize(
    ("disabled", "expected", "absent"),
    [
        ("sharinghub_url", "Sign in with GitLab", "Sign in with SharingHub"),
        ("gitlab_oauth_client_id", "Sign in with SharingHub", "Sign in with GitLab"),
    ],
)
def test_login_template_shows_only_configured_providers(
    server: Server, tmp_path: Path, disabled: str, expected: str, absent: str
):
    """Only show login methods that the server has configured."""
    app = Flask("single-provider")
    settings = server[1].settings.model_copy(
        update={"session_dir": str(tmp_path / "sessions"), disabled: ""}
    )
    register_auth_routes(app, settings)
    with app.test_client() as client:
        page = client.get("/auth")
    assert page.status_code == 200
    assert expected in page.text
    assert absent not in page.text


def test_auth_routes_preserve_static_prefix(server: Server, tmp_path: Path):
    """Keep login endpoints and return URLs beneath the configured prefix."""
    app = Flask("prefixed-auth")
    settings = server[1].settings.model_copy(
        update={"session_dir": str(tmp_path / "sessions")}
    )
    register_auth_routes(app, settings, "/mlflow")
    with app.test_client() as client:
        page = client.get("/mlflow/auth")
        response = client.get("/mlflow/auth/login/sharinghub", follow_redirects=False)
    assert page.status_code == 200
    assert 'href="/mlflow/auth/login/gitlab"' in page.text
    assert response.status_code == 302
    assert (
        "redirect_uri=http%3A%2F%2Flocalhost%2Fmlflow%2Fauth%2F"
        in response.headers["Location"]
    )


def test_login_template_preserves_proxy_path(client: httpx.Client):
    """Build the browser sign-in links under the reverse proxy's script name."""
    page = client.get(
        "/",
        headers={"Accept": "text/html", "X-Script-Name": "/edge"},
    )
    assert page.status_code == 401
    assert 'href="/edge/auth/login/gitlab"' in page.text
    assert 'href="/edge/auth/login/sharinghub"' in page.text


def test_external_auth_urls_respect_reverse_proxy_headers(
    server: Server, tmp_path: Path
):
    """Build absolute login callback URLs from the configured proxy scheme/path."""
    app = Flask("proxied-auth")
    settings = server[1].settings.model_copy(
        update={"session_dir": str(tmp_path / "sessions")}
    )
    register_auth_routes(app, settings)
    guarded = SharingHubWSGI(app.wsgi_app, server[1], app)
    with httpx.Client(
        transport=httpx.WSGITransport(guarded), base_url="http://localhost"
    ) as client:
        response = client.get(
            "/auth/login/sharinghub",
            headers={
                "X-Forwarded-Proto": "https",
                "X-Script-Name": "/edge",
            },
            follow_redirects=False,
        )
    assert response.status_code == 302
    assert (
        "redirect_uri=https%3A%2F%2Flocalhost%2Fedge%2Fauth%2F"
        in response.headers["Location"]
    )


def test_project_collection_filters_workspace_access(
    client: httpx.Client, server: Server
):
    """Projects without the required collection cannot be accessed."""
    name = "project-999999998"
    missing = "project-999999997"
    service = server[1]
    before = len(service.catalog.list_workspaces())
    absent = client.get(f"{WORKSPACES}/{missing}", headers=headers())
    untagged = client.get(f"{WORKSPACES}/{name}", headers=headers())
    assert untagged.status_code == absent.status_code == 403
    assert (
        untagged.json()["error_code"]
        == absent.json()["error_code"]
        == "PERMISSION_DENIED"
    )
    assert (
        client.post(WORKSPACES, json={"name": name}, headers=headers()).status_code
        == 403
    )
    assert (
        client.post(
            f"{EXPERIMENTS}/create",
            json={"name": "not-created"},
            headers=headers(workspace=name),
        ).status_code
        == 403
    )
    assert len(service.catalog.list_workspaces()) == before
    service.catalog.create_workspace(Workspace(name=name))
    try:
        response = client.get(WORKSPACES, headers=headers())
        assert response.status_code == 200, response.text
        assert name not in {item["name"] for item in response.json()["workspaces"]}
        assert client.get(f"{WORKSPACES}/{name}", headers=headers()).status_code == 403
        assert (
            client.get(
                f"{EXPERIMENTS}/search", headers=headers(workspace=name)
            ).status_code
            == 403
        )
    finally:
        service.catalog.delete_workspace(name)


def test_role_boundaries_and_lazy_creation(client: httpx.Client):
    """Exercise native experiment permissions and plugin workspace lifecycle."""
    name = f"project-{next(PROJECT_IDS)}"
    assert (
        client.post(
            WORKSPACES, json={"name": name}, headers=headers("guest")
        ).status_code
        == 403
    )
    response = client.post(
        f"{EXPERIMENTS}/create",
        json={"name": "native"},
        headers=headers(workspace=name),
    )
    assert response.status_code == 200, response.text
    workspace = client.get(f"{WORKSPACES}/{name}", headers=headers())
    assert workspace.json()["workspace"]["description"] == (
        "Project name (group/nested/project)"
    )
    experiment_id = response.json()["experiment_id"]
    read = client.get(
        f"{EXPERIMENTS}/get",
        params={"experiment_id": experiment_id},
        headers=headers("guest", name),
    )
    assert read.status_code == 200, read.text
    assert (
        client.post(
            f"{EXPERIMENTS}/create",
            json={"name": "forbidden"},
            headers=headers("guest", name),
        ).status_code
        == 403
    )
    assert (
        client.patch(
            f"{WORKSPACES}/{name}",
            json={"description": "changed"},
            headers=headers(),
        ).status_code
        == 403
    )
    assert (
        client.patch(
            f"{WORKSPACES}/{name}",
            json={"description": "changed"},
            headers=headers("maintainer"),
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"{EXPERIMENTS}/delete",
            json={"experiment_id": experiment_id},
            headers=headers(workspace=name),
        ).status_code
        == 200
    )
    assert client.delete(f"{WORKSPACES}/{name}", headers=headers()).status_code == 403
    assert (
        client.delete(
            f"{WORKSPACES}/{name}",
            params={"mode": "SET_DEFAULT"},
            headers=headers("maintainer"),
        ).status_code
        == 403
    )
    assert (
        client.delete(
            f"{WORKSPACES}/{name}",
            params={"mode": "CASCADE"},
            headers=headers("maintainer"),
        ).status_code
        == 204
    )
    assert request_user.get() is None


@pytest.mark.parametrize("description", [None, "", "Custom description"])
def test_filtered_lists_scope_isolation_and_current_permissions(
    client: httpx.Client, description: str | None
):
    """Keep broad-token mirrors from granting authority to a narrower token."""
    name = f"project-{next(PROJECT_IDS)}"
    payload = {"name": name}
    if description is not None:
        payload["description"] = description
    created = client.post(WORKSPACES, json=payload, headers=headers())
    assert created.status_code == 201, created.text
    assert created.json()["workspace"]["description"] == (
        "Project name (group/nested/project)" if description is None else description
    )
    assert name in {
        item["name"]
        for item in client.get(WORKSPACES, headers=headers()).json()["workspaces"]
    }
    assert client.get(WORKSPACES, headers=headers("narrow")).json() == {
        "workspaces": []
    }
    assert (
        client.get(f"{WORKSPACES}/{name}", headers=headers("narrow")).status_code == 403
    )
    permissions = client.get(
        "/ajax-api/3.0/mlflow/users/current/permissions", headers=headers()
    )
    assert permissions.status_code == 200, permissions.text
    assert any(
        row["workspace"] == name and row["permission"] == "USE"
        for row in permissions.json()["permissions"]
    )
    assert client.get(f"{EXPERIMENTS}/search", headers=headers()).status_code == 400
    assert (
        client.get(f"{WORKSPACES}/project-0001", headers=headers()).status_code == 400
    )


@pytest.mark.parametrize(
    "path",
    [
        "/ajax-api/3.0/jobs/",
        "/ajax-api/3.0/mlflow/genai/evaluate/invoke",
        "/ajax-api/3.0/mlflow/scorer/invoke",
        "/api/3.0/mlflow/prompt-optimization/jobs",
        "/ajax-api/3.0/mlflow/issues/invoke",
        "/ajax-api/3.0/mlflow/issues/schedule/state",
        "/ajax-api/3.0/mlflow/assistant/sessions",
    ],
)
def test_deferred_features_fail_before_provisioning(
    client: httpx.Client, server: Server, path: str
):
    """Reject deferred features before native handlers create any workspace or run."""
    _, service, _ = server
    before = len(service.catalog.list_workspaces())
    response = client.post(
        path,
        json={},
        headers=headers(workspace="project-999999999"),
    )
    assert response.status_code == 403, response.text
    assert response.json()["error_code"] == "FEATURE_DISABLED"
    assert len(service.catalog.list_workspaces()) == before


def test_demotion_does_not_inherit_creator_grants(client: httpx.Client, server: Server):
    """A previous writer's creator grants must not expand the current read identity."""
    _, _, valid = server
    name = f"project-{next(PROJECT_IDS)}"
    try:
        valid["changing"] = (4, 30)
        response = client.post(
            f"{EXPERIMENTS}/create",
            json={"name": "before-demotion"},
            headers=headers("changing", name),
        )
        assert response.status_code == 200, response.text
        experiment_id = response.json()["experiment_id"]
        valid["changing"] = (4, 10)
        assert (
            client.get(
                f"{EXPERIMENTS}/get",
                params={"experiment_id": experiment_id},
                headers=headers("changing", name),
            ).status_code
            == 200
        )
        denied = client.post(
            f"{EXPERIMENTS}/delete",
            json={"experiment_id": experiment_id},
            headers=headers("changing", name),
        )
        assert denied.status_code == 403, denied.text
    finally:
        valid["changing"] = (4, 30)


def test_registry_and_artifact_isolation(client: httpx.Client):
    """Retain registry and artifact flows while isolating IDs, names, and paths."""
    name = f"project-{next(PROJECT_IDS)}"
    other = f"project-{next(PROJECT_IDS)}"
    experiment = client.post(
        f"{EXPERIMENTS}/create",
        json={"name": "artifacts"},
        headers=headers(workspace=name),
    )
    assert experiment.status_code == 200, experiment.text
    experiment_id = experiment.json()["experiment_id"]
    run = client.post(
        "/api/2.0/mlflow/runs/create",
        json={"experiment_id": experiment_id},
        headers=headers(workspace=name),
    )
    assert run.status_code == 200, run.text
    run_id = run.json()["run"]["info"]["run_id"]
    artifact = f"/api/2.0/mlflow-artifacts/artifacts/workspaces/{name}/{experiment_id}/{run_id}/artifacts/result.txt"
    upload = client.put(
        artifact, content=b"project artifact", headers=headers(workspace=name)
    )
    assert upload.status_code == 200, upload.text
    download = client.get(artifact, headers=headers("guest", name))
    assert download.status_code == 200, download.text
    assert download.content == b"project artifact"
    assert (
        client.put(
            artifact, content=b"forbidden", headers=headers("guest", name)
        ).status_code
        == 403
    )
    assert client.get(artifact, headers=headers(workspace=other)).status_code >= 400
    assert (
        client.get(
            "/api/2.0/mlflow/runs/get",
            params={"run_id": run_id},
            headers=headers(workspace=other),
        ).status_code
        >= 400
    )
    registry = "/api/2.0/mlflow/registered-models"
    for workspace in (name, other):
        result = client.post(
            f"{registry}/create",
            json={"name": "shared-name"},
            headers=headers(workspace=workspace),
        )
        assert result.status_code == 200, result.text
    assert (
        client.get(
            f"{registry}/get",
            params={"name": "shared-name"},
            headers=headers("guest", name),
        ).status_code
        == 200
    )
    assert (
        client.delete(
            f"{registry}/delete",
            params={"name": "shared-name"},
            headers=headers("guest", name),
        ).status_code
        == 403
    )


def test_legacy_artifact_metadata_compatibility(  # noqa: PLR0915
    client: httpx.Client, monkeypatch: pytest.MonkeyPatch
):
    """Native UI routes read historical S3 metadata while future writes stay native."""
    project_id = next(PROJECT_IDS)
    workspace = f"project-{project_id}"
    write = headers(workspace=workspace)
    read = headers("guest", workspace)
    other = headers("guest", f"project-{next(PROJECT_IDS)}")
    experiment = client.post(
        f"{EXPERIMENTS}/create", json={"name": "legacy"}, headers=write
    )
    assert experiment.status_code == 200, experiment.text
    experiment_id = experiment.json()["experiment_id"]
    run = client.post(
        "/api/2.0/mlflow/runs/create",
        json={"experiment_id": experiment_id},
        headers=write,
    )
    assert run.status_code == 200, run.text
    run_id = run.json()["run"]["info"]["run_id"]
    logged = client.post(
        "/api/2.0/mlflow/logged-models",
        json={"experiment_id": experiment_id, "name": "logged"},
        headers=write,
    )
    assert logged.status_code == 200, logged.text
    model_id = logged.json()["model"]["info"]["model_id"]
    trace = client.post(
        "/api/2.0/mlflow/traces",
        json={"experiment_id": experiment_id, "timestamp_ms": 1},
        headers=write,
    )
    assert trace.status_code == 200, trace.text
    trace_id = trace.json()["trace_info"]["request_id"]
    registered = client.post(
        "/api/2.0/mlflow/registered-models/create",
        json={"name": "legacy"},
        headers=write,
    )
    assert registered.status_code == 200, registered.text
    version = client.post(
        "/api/2.0/mlflow/model-versions/create",
        json={
            "name": "legacy",
            "source": run.json()["run"]["info"]["artifact_uri"] + "/model",
            "run_id": run_id,
        },
        headers=write,
    )
    assert version.status_code == 200, version.text

    engine = sa.create_engine(os.environ["_MLFLOW_SERVER_FILE_STORE"])
    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "UPDATE model_versions SET source=:uri, storage_location=:uri "
                    "WHERE workspace=:ws AND name='legacy'"
                ),
                {
                    "uri": f"mlflow-artifacts:/{experiment_id}/{run_id}/artifacts/model",
                    "ws": workspace,
                },
            )
            connection.execute(
                sa.text(
                    "UPDATE experiments SET artifact_location=:uri WHERE experiment_id=:id"
                ),
                {"uri": f"mlflow-artifacts:/{experiment_id}", "id": experiment_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO experiment_tags (experiment_id, key, value) VALUES (:id, 'project', 'group/legacy')"
                ),
                {"id": experiment_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO registered_model_tags (workspace, name, key, value) VALUES (:ws, 'legacy', 'project', 'group/legacy')"
                ),
                {"ws": workspace},
            )
            connection.execute(
                sa.text("UPDATE runs SET artifact_uri=:uri WHERE run_uuid=:id"),
                {
                    "uri": f"mlflow-artifacts:/{experiment_id}/{run_id}/artifacts",
                    "id": run_id,
                },
            )
            connection.execute(
                sa.text(
                    "UPDATE logged_models SET artifact_location=:uri WHERE model_id=:id"
                ),
                {
                    "uri": f"mlflow-artifacts:/{experiment_id}/models/{model_id}/artifacts",
                    "id": model_id,
                },
            )
            connection.execute(
                sa.text(
                    "UPDATE trace_tags SET value=:uri WHERE request_id=:id AND key='mlflow.artifactLocation'"
                ),
                {
                    "uri": f"mlflow-artifacts:/{experiment_id}/traces/{trace_id}/artifacts",
                    "id": trace_id,
                },
            )
            with httpx.Client(
                base_url="https://gitlab.example.test/api/v4/",
                transport=httpx.MockTransport(
                    lambda _: httpx.Response(
                        200,
                        json={
                            "id": project_id,
                            "name": "legacy",
                            "path_with_namespace": "group/legacy",
                        },
                    )
                ),
            ) as gitlab:
                migrate(
                    connection,
                    gitlab,
                    "project",
                    "project-",
                    legacy_artifacts_destination="s3://legacy-bucket/old",
                    apply=True,
                )
    finally:
        engine.dispose()

    calls: list[tuple[str, str]] = []

    def list_artifacts(
        repository: S3ArtifactRepository, path: str | None = None
    ) -> list[FileInfo]:
        calls.append((repository.artifact_uri, path or ""))
        return [FileInfo("result.txt", False, 12)]

    def sign(
        repository: S3ArtifactRepository, path: str, expiration: int = 300
    ) -> PresignedDownloadUrlResponse:
        calls.append((repository.artifact_uri, path))
        return PresignedDownloadUrlResponse(
            url="https://storage.example.test/signed-file", headers={}, file_size=12
        )

    def download_trace(repository: S3ArtifactRepository, dst: Path) -> Path:
        calls.append((repository.artifact_uri, "traces.json"))
        dst.write_text('{"spans": []}')
        return dst

    monkeypatch.setattr(S3ArtifactRepository, "list_artifacts", list_artifacts)
    monkeypatch.setattr(S3ArtifactRepository, "get_download_presigned_url", sign)
    monkeypatch.setattr(
        S3ArtifactRepository, "download_trace_data_to_file", download_trace
    )
    monkeypatch.setenv("MLFLOW_ARTIFACTS_PRESIGNED_ONLY", "true")
    listing = client.get(
        "/ajax-api/2.0/mlflow/artifacts/list",
        params={"run_id": run_id},
        headers=read,
    )
    assert listing.status_code == 200, listing.text
    assert listing.json()["files"][0]["path"] == "result.txt"
    signed_run = client.post(
        "/ajax-api/2.0/mlflow/artifacts/presigned-download-url",
        json={"run_id": run_id, "path": "result.txt"},
        headers=read,
    )
    assert signed_run.status_code == 200, signed_run.text
    assert (
        signed_run.json()["presigned_url"] == "https://storage.example.test/signed-file"
    )
    signed_version = client.get(
        "/model-versions/get-artifact",
        params={
            "name": "legacy",
            "version": "1",
            "path": "MLmodel",
            "presigned": "true",
        },
        headers=read,
    )
    assert signed_version.status_code == 200, signed_version.text
    signed_model = client.get(
        f"/ajax-api/2.0/mlflow/logged-models/{model_id}/artifacts/files",
        params={"artifact_file_path": "MLmodel", "presigned": "true"},
        headers=read,
    )
    assert signed_model.status_code == 200, signed_model.text
    trace_data = client.get(
        "/ajax-api/2.0/mlflow/get-trace-artifact",
        params={"request_id": trace_id},
        headers=read,
    )
    assert trace_data.status_code == 200, trace_data.text
    assert trace_data.json() == {"spans": []}
    assert len(calls) == 5
    assert all(
        uri.startswith(f"s3://legacy-bucket/old/{experiment_id}/") for uri, _ in calls
    )
    denied = client.post(
        "/ajax-api/2.0/mlflow/artifacts/presigned-download-url",
        json={"run_id": run_id, "path": "result.txt"},
        headers=other,
    )
    assert denied.status_code >= 400
    assert len(calls) == 5

    native_root = f"mlflow-artifacts:/workspaces/{workspace}/{experiment_id}"
    future_run = client.post(
        "/api/2.0/mlflow/runs/create",
        json={"experiment_id": experiment_id},
        headers=write,
    )
    assert future_run.status_code == 200, future_run.text
    assert future_run.json()["run"]["info"]["artifact_uri"].startswith(
        native_root + "/"
    )
    future_model = client.post(
        "/api/2.0/mlflow/logged-models",
        json={"experiment_id": experiment_id},
        headers=write,
    )
    assert future_model.status_code == 200, future_model.text
    assert future_model.json()["model"]["info"]["artifact_uri"].startswith(
        native_root + "/"
    )
    future_trace = client.post(
        "/api/2.0/mlflow/traces",
        json={"experiment_id": experiment_id, "timestamp_ms": 2},
        headers=write,
    )
    assert future_trace.status_code == 200, future_trace.text
    trace_tags = {
        tag["key"]: tag["value"] for tag in future_trace.json()["trace_info"]["tags"]
    }
    assert trace_tags["mlflow.artifactLocation"].startswith(native_root + "/")


def test_concurrent_provisioning(client: httpx.Client, server: Server):
    """Concurrent first requests must share one workspace and isolated request contexts."""
    name = f"project-{next(PROJECT_IDS)}"
    with ThreadPoolExecutor(max_workers=3) as executor:
        responses = list(
            executor.map(
                lambda _: client.get(
                    f"{EXPERIMENTS}/search",
                    params={"max_results": 10},
                    headers=headers(workspace=name),
                ),
                range(3),
            )
        )
    assert all(response.status_code == 200 for response in responses), [
        response.text for response in responses
    ]
    assert sum(item.name == name for item in server[1].catalog.list_workspaces()) == 1
    assert request_user.get() is None


def test_control_validation_and_permission_edits(client: httpx.Client, server: Server):
    """Reject malformed control payloads, untrusted roots, CSRF, and local grant edits."""
    name = f"project-{next(PROJECT_IDS)}"
    before = len(server[1].catalog.list_workspaces())
    for payload in (None, [], {}, {"name": name, "trace_archival_config": None}):
        assert (
            client.post(
                WORKSPACES,
                json=payload,
                headers={**headers(), "Content-Type": "application/json"},
            ).status_code
            == 400
        )
    assert (
        client.post(
            WORKSPACES,
            json={"name": name, "default_artifact_root": "file:///tmp"},
            headers=headers(),
        ).status_code
        == 403
    )
    assert (
        client.post(
            WORKSPACES,
            json={"name": name},
            headers={**headers(), "Origin": "https://untrusted.example"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/3.0/mlflow/users/permissions/grant",
            json={},
            headers=headers(workspace=name),
        ).status_code
        == 403
    )
    assert (
        client.get(
            WORKSPACES,
            headers={**headers(), "X-MLflow-Assistant-Delegation": "not-allowed"},
        ).status_code
        == 403
    )
    assert client.get(WORKSPACES, headers=headers()).status_code == 200
    assert len(server[1].catalog.list_workspaces()) == before


@pytest.mark.parametrize(
    "credential",
    [
        "Bearer",
        "Digest unsupported",
        "Basic invalid-base64",
        "Basic " + base64.b64encode(b":developer").decode(),
        "Basic " + base64.b64encode("user:invalid-\u00e9".encode()).decode(),
    ],
)
def test_malformed_credentials(client: httpx.Client, credential: str):
    """Reject malformed credentials with a browser challenge, not an upstream failure."""
    response = client.get(WORKSPACES, headers={"Authorization": credential})
    assert response.status_code == 401, response.text
    assert response.headers["WWW-Authenticate"].startswith("Bearer ")


def test_native_mlflow_api_is_gated_by_provider_role(client: httpx.Client):
    """Keep the upstream MLflow API behind the project role gate."""
    name = f"project-{next(PROJECT_IDS)}"
    response = client.post(
        f"{EXPERIMENTS}/create",
        json={"name": "protected"},
        headers=headers(workspace=name),
    )
    assert response.status_code == 200, response.text
    experiment_id = response.json()["experiment_id"]
    denied = client.post(
        f"{EXPERIMENTS}/delete",
        json={"experiment_id": experiment_id},
        headers=headers("guest", name),
    )
    assert denied.status_code == 403, denied.text


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("GITLAB_URL", "http://remote.example"),
        ("GITLAB_URL", "https://user:password@gitlab.example"),
        ("GITLAB_TOPIC", ""),
        ("GITLAB_TOPIC", " mlflow "),
        ("MLFLOW_SHARINGHUB_CACHE_TTL", "31"),
        ("MLFLOW_SHARINGHUB_HTTP_TIMEOUT", "nan"),
        ("MLFLOW_FLASK_SERVER_SECRET_KEY", ""),
        ("MLFLOW_SERVER_ENABLE_JOB_EXECUTION", "true"),
        ("MLFLOW_SERVER_JOB_ENABLE_PERIODIC_TASKS", "true"),
        ("MLFLOW_SERVER_ENABLE_GRAPHQL_AUTH", "false"),
        ("_MLFLOW_SERVER_FILE_STORE", "sqlite:///different.db"),
    ],
)
def test_invalid_server_policy_is_rejected(
    server: Server, monkeypatch: pytest.MonkeyPatch, variable: str, value: str
):
    """Reject configurations that break provider trust, tenant storage, or deferred scope."""
    monkeypatch.setenv(variable, value)
    with pytest.raises(
        ValueError, match=r"(must|Must|Cache|SHARINGHUB|MLFLOW|Tracking|GITLAB_TOPIC)"
    ):
        validate_server_configuration(Settings.load())


def test_settings_environment_and_workspace_override(
    server: Server, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """Preserve native URI override precedence and environment defaults."""
    monkeypatch.delenv("MLFLOW_SHARINGHUB_CACHE_TTL")
    monkeypatch.delenv("MLFLOW_SHARINGHUB_HTTP_TIMEOUT")
    monkeypatch.delenv("MLFLOW_SHARINGHUB_WORKSPACE_PREFIX")
    monkeypatch.setenv("GITLAB_URL", "https://gitlab.example.test///")
    monkeypatch.setenv("GITLAB_OAUTH_CLIENT_ID", "test-client")
    monkeypatch.setenv("GITLAB_OAUTH_CLIENT_SECRET", "test-secret")
    uri = f"sqlite:///{tmp_path / 'different.db'}"
    settings = Settings.load(f"sharinghub:{uri}")
    assert settings.database_uri == uri
    assert settings.gitlab_url == "https://gitlab.example.test"
    assert (settings.cache_ttl, settings.timeout, settings.prefix) == (
        10,
        10,
        "project-",
    )
    assert settings.gitlab_topic == "mlflow"
    assert Settings.load("").database_uri == server[1].settings.database_uri


@pytest.mark.parametrize("separator", ["_", "-"])
def test_workspace_prefix_accepts_trailing_separator(separator: str):
    """Allow workspace prefixes to end in underscores or hyphens."""
    prefix = f"project{separator}"
    settings = Settings(
        MLFLOW_WORKSPACE_STORE_URI="sharinghub:sqlite:///:memory:",
        MLFLOW_FLASK_SERVER_SECRET_KEY=secrets.token_urlsafe(32),
        MLFLOW_SHARINGHUB_WORKSPACE_PREFIX=prefix,
    )
    assert settings.project_id(f"{prefix}123") == 123


def test_settings_errors_do_not_expose_secrets(
    server: Server, monkeypatch: pytest.MonkeyPatch
):
    """Keep the secret out of settings representations and validation errors."""
    secret = secrets.token_urlsafe(32)
    monkeypatch.setenv("MLFLOW_FLASK_SERVER_SECRET_KEY", secret)
    assert secret not in repr(Settings.load())
    monkeypatch.setenv("GITLAB_URL", "http://remote.example")
    with pytest.raises(ValueError, match="GITLAB_URL") as error:
        Settings.load()
    assert secret not in str(error.value)


def test_settings_ignore_unrelated_environment_names(
    server: Server, monkeypatch: pytest.MonkeyPatch
):
    """Obsolete environment names must not override current settings."""
    for variable in (
        "MLFLOW_SHARINGHUB_LOGIN_AUTO_REDIRECT",
        "MLFLOW_SHARINGHUB_SESSION_DIR",
        "MLFLOW_SHARINGHUB_SESSION_COOKIE_SECURE",
        "MLFLOW_SHARINGHUB_WORKSPACE_PREFIX",
        "MLFLOW_SHARINGHUB_CACHE_TTL",
        "MLFLOW_SHARINGHUB_HTTP_TIMEOUT",
        "GITLAB_TOPIC",
    ):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.delenv("GITLAB_URL")
    monkeypatch.setenv("LOGIN_AUTO_REDIRECT", "true")
    monkeypatch.setenv("SHARINGHUB_SESSION_DIR", "/legacy/sessions")
    monkeypatch.setenv("SHARINGHUB_SESSION_COOKIE_SECURE", "false")
    monkeypatch.setenv("SHARINGHUB_WORKSPACE_PREFIX", "legacy")
    monkeypatch.setenv("SHARINGHUB_CACHE_TTL", "0")
    monkeypatch.setenv("SHARINGHUB_HTTP_TIMEOUT", "1")
    monkeypatch.setenv("SHARINGHUB_GITLAB_TOPIC", "mlflow")
    settings = Settings.load()
    assert settings.login_auto_redirect is False
    assert settings.session_dir == "data/sessions"
    assert settings.session_cookie_secure is True
    assert settings.prefix == "project-"
    assert (settings.cache_ttl, settings.timeout) == (10, 10)
    assert settings.gitlab_topic == ""


@pytest.mark.parametrize(
    "duplicate", ["Authorization", "X-MLflow-Authorization", "X-MLFLOW-WORKSPACE"]
)
def test_ambiguous_asgi_identity_headers(server: Server, duplicate: str):
    """Keep the user and native workspace middleware from selecting different headers."""
    application, service, _ = server
    name = f"project-{next(PROJECT_IDS)}"
    value = name if duplicate.lower().endswith("workspace") else "Bearer developer"
    before = len(service.catalog.list_workspaces())
    transport = TestClient(application, base_url="http://localhost")
    try:
        response = transport.post(
            f"{EXPERIMENTS}/create",
            json={"name": "ambiguous"},
            headers=[
                ("Authorization", "Bearer developer"),
                ("X-MLFLOW-WORKSPACE", name),
                (duplicate, value),
            ]
            + (
                [(duplicate.lower(), value)]
                if duplicate == "X-MLflow-Authorization"
                else []
            ),
        )
    finally:
        transport.close()
    assert response.status_code == 400, response.text
    assert len(service.catalog.list_workspaces()) == before


@pytest.mark.parametrize("mode", ["basic", "bearer", "provider"])
def test_gateway_authentication_header_separation(server: Server, mode: str):
    """Strip GitLab credentials without dropping a distinct upstream credential."""
    user = server[1].authenticate({"authorization": "Bearer developer"})
    authorization = {
        "basic": "Basic " + base64.b64encode(b"ignored:developer").decode(),
        "bearer": "Bearer developer",
        "provider": "Bearer model-provider-key",
    }[mode]
    incoming = {
        "authorization": authorization,
        "x-mlflow-authorization": "Bearer developer",
        "x-mlflow-workspace": "project-113",
    }
    forwarded = forwarded_headers(incoming, user, "/gateway/proxy/model")
    assert "x-mlflow-authorization" not in forwarded
    assert forwarded.get("authorization") == (
        authorization if mode == "provider" else None
    )
    expected = incoming.copy()
    expected.pop("x-mlflow-authorization")
    if mode != "provider":
        expected.pop("authorization")
    assert forwarded_headers(incoming, user, "/api/2.0/mlflow/runs/get") == expected


def test_sharinghub_session_cookie_is_not_forwarded(server: Server):
    """Strip the upstream SharingHub credential but preserve MLflow's own session."""
    store = server[1]
    user = User("subject", "key", store, "sharinghub-token", "sharinghub-cookie")
    forwarded = forwarded_headers(
        {
            "cookie": (
                "sharinghub-session=sharinghub-token; mlflow-session=local-session"
            )
        },
        user,
        "/api/2.0/mlflow/experiments/search",
    )
    assert forwarded["cookie"] == "mlflow-session=local-session"


def test_wsgi_stream_failure_clears_identity(server: Server):
    """Keep the identity through WSGI iteration and reset it when streaming fails."""

    def broken(
        _environ: WSGIEnvironment, start_response: StartResponse
    ) -> Iterator[bytes]:
        assert request_user.get() is not None
        start_response("200 OK", [("Content-Type", "text/plain")])
        yield b"partial"
        assert request_user.get() is not None
        msg = "expected stream failure"
        raise RuntimeError(msg)

    guarded = SharingHubWSGI(broken, server[1], Flask("test-session"))
    with (
        httpx.Client(
            transport=httpx.WSGITransport(guarded), base_url="http://localhost"
        ) as transport,
        pytest.raises(RuntimeError, match="expected stream failure"),
    ):
        transport.get("/", headers=headers())
    assert request_user.get() is None


def test_asgi_stream_failure_clears_identity(server: Server):
    """Reset the async request identity after a response starts and then fails."""

    async def broken(_scope: Scope, _receive: Receive, send: Send) -> None:
        assert request_user.get() is not None
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await anyio.lowlevel.checkpoint()
        assert request_user.get() is not None
        msg = "expected stream failure"
        raise RuntimeError(msg)

    async def receive() -> Message:
        return {"type": "http.request", "body": b""}

    async def send(_message: Message) -> None:
        assert request_user.get() is not None

    async def exercise() -> None:
        scope: Scope = {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": [(b"authorization", b"Bearer developer")],
        }
        with pytest.raises(RuntimeError, match="expected stream failure"):
            await SharingHubASGI(broken, server[1], Flask("test-session"))(
                scope, receive, send
            )
        assert request_user.get() is None

    anyio.run(exercise)


def test_local_role_management_is_blocked(client: httpx.Client):
    """Block native user and role management outside provider-controlled policy."""
    for path in (
        "/api/3.0/mlflow/users",
        "/api/3.0/mlflow/roles",
        "/api/3.0/mlflow/users/permissions/grant",
    ):
        response = client.post(path, json={}, headers=headers())
        assert response.status_code in {403, 404}, (
            path,
            response.status_code,
            response.text,
        )
