"""Provider membership, credential isolation, cache expiry, and quota behavior."""

import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING

import httpx
import pytest
import sqlalchemy as sa

from mlflow_sharinghub.auth import response_for_error
from mlflow_sharinghub.cache import SharedCache
from mlflow_sharinghub.config import Settings
from mlflow_sharinghub.provider.base import ProviderError
from mlflow_sharinghub.provider.gitlab import GitLabProvider
from mlflow_sharinghub.provider.sharinghub import SharingHubProvider

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """Provide an isolated shared SQL cache for upstream-failure tests."""
    return Settings(
        MLFLOW_WORKSPACE_STORE_URI=f"sharinghub:sqlite:///{tmp_path / 'cache.db'}",
        GITLAB_URL="https://gitlab.example.test",
        MLFLOW_SHARINGHUB_WORKSPACE_PREFIX="project-",
        MLFLOW_FLASK_SERVER_SECRET_KEY=secrets.token_urlsafe(32),
        MLFLOW_SHARINGHUB_CACHE_TTL=10,
        MLFLOW_SHARINGHUB_HTTP_TIMEOUT=1,
        GITLAB_TOPIC="mlflow",
    )


def test_gitlab_uses_injected_cache_and_client(settings: Settings):
    """Use the supplied cache for authentication rather than creating another."""
    cache = SharedCache(settings)
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"id": 42})

    try:
        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            provider = GitLabProvider(settings, cache, client)
            assert provider.cache is cache
            assert provider.client is client
            assert provider.user_id("token") == provider.user_id("token") == 42
            assert len(requests) == 1
    finally:
        cache.engine.dispose()


def test_credentials_cache_expiry_and_shared_cooldown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Never reuse another token's rights or expired grants after quota exhaustion."""
    now = [1000.0]
    monkeypatch.setattr("mlflow_sharinghub.provider.gitlab.time.time", lambda: now[0])
    settings = Settings(
        MLFLOW_WORKSPACE_STORE_URI=f"sharinghub:sqlite:///{tmp_path / 'cache.db'}",
        GITLAB_URL="https://gitlab.example.test",
        MLFLOW_SHARINGHUB_WORKSPACE_PREFIX="project-",
        MLFLOW_FLASK_SERVER_SECRET_KEY=secrets.token_urlsafe(32),
        MLFLOW_SHARINGHUB_CACHE_TTL=10,
        MLFLOW_SHARINGHUB_HTTP_TIMEOUT=1,
        GITLAB_TOPIC="mlflow",
    )
    requests = []
    exhausted = [False]

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if exhausted[0]:
            return httpx.Response(429, headers={"Retry-After": "7"})
        if request.url.path.endswith("/user"):
            return httpx.Response(200, json={"id": 42})
        level = 30 if request.headers["Authorization"] == "Bearer broad" else 0
        return httpx.Response(
            200,
            json={
                "topics": ["mlflow"],
                "permissions": {
                    "project_access": None,
                    "group_access": {"access_level": level},
                },
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        provider = GitLabProvider(settings, client=client)
        assert provider.user_id("broad") == 42
        assert provider.access_level("broad", 113) == 30
        assert provider.access_level("broad", 113) == 30
        assert len(requests) == 2
        assert provider.user_id("narrow") == 42
        assert provider.access_level("narrow", 113) == 0
        assert len(requests) == 4
        now[0] += 11
        exhausted[0] = True
        with pytest.raises(ProviderError) as error:
            provider.access_level("broad", 113)
        assert error.value.get_http_status_code() == 429
        assert error.value.retry_after == 7
        other_worker = GitLabProvider(settings, client=client)
        with pytest.raises(ProviderError) as error:
            other_worker.user_id("another-token")
        assert error.value.retry_after == 7
        assert len(requests) == 5
        provider.cache.engine.dispose()
        other_worker.cache.engine.dispose()


def test_project_topic_and_cache_policy(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
):
    """Topic changes and removal must never inherit an unrelated cached authorization."""
    now = [1000.0]
    monkeypatch.setattr("mlflow_sharinghub.provider.gitlab.time.time", lambda: now[0])
    topics = ["mlflow", "another"]
    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "topics": topics,
                "permissions": {
                    "project_access": {"access_level": 30},
                    "group_access": None,
                },
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        provider = GitLabProvider(settings, client=client)
        other = GitLabProvider(
            settings.model_copy(update={"gitlab_topic": "absent"}), client=client
        )
        try:
            assert provider.access_level("token", 113) == 30
            with pytest.raises(ProviderError) as error:
                other.access_level("token", 113)
            assert error.value.get_http_status_code() == 403
            topics.append("absent")
            assert other.access_level("token", 113) == 30
            topics.remove("mlflow")
            assert provider.access_level("token", 113) == 30
            now[0] += 11
            with pytest.raises(ProviderError) as error:
                provider.access_level("token", 113)
            assert error.value.get_http_status_code() == 403
            assert len(calls) == 4
        finally:
            provider.cache.engine.dispose()
            other.cache.engine.dispose()


@pytest.mark.parametrize("topics", [None, "mlflow", ["mlflow", 3]])
def test_malformed_project_topics_are_upstream_errors(
    settings: Settings, topics: object
):
    """Malformed topic metadata must not become an authorized project."""
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, json={"topics": topics})
        )
    ) as client:
        provider = GitLabProvider(settings, client=client)
        try:
            with pytest.raises(ProviderError) as error:
                provider.access_level("token", 113)
            assert error.value.get_http_status_code() == 503
        finally:
            provider.cache.engine.dispose()


def test_missing_topic_metadata_is_an_upstream_error(settings: Settings):
    """Missing topic metadata is an upstream failure, not an empty project list."""
    with httpx.Client(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json={}))
    ) as client:
        provider = GitLabProvider(settings, client=client)
        try:
            with pytest.raises(ProviderError) as error:
                provider.access_level("token", 113)
            assert error.value.get_http_status_code() == 503
        finally:
            provider.cache.engine.dispose()


@pytest.mark.parametrize("reset", ["inf", "-inf", "nan", "not-a-number"])
def test_invalid_quota_headers_fail_closed(settings: Settings, reset: str):
    """Malformed quota headers must still yield bounded retry errors, not exceptions."""
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                429,
                headers={
                    "Retry-After": "invalid",
                    "RateLimit-Reset": reset,
                },
            )
        )
    ) as client:
        provider = GitLabProvider(settings, client=client)
        with pytest.raises(ProviderError) as error:
            provider.user_id("fake-token")
        assert error.value.get_http_status_code() == 429
        assert 1 <= error.value.retry_after <= 60
        provider.cache.engine.dispose()


def test_cross_worker_refresh_lease(settings: Settings):
    """Only one worker may refresh a credential; competitors receive a retry error."""
    entered, finish = threading.Event(), threading.Event()

    def respond(_request: httpx.Request) -> httpx.Response:
        entered.set()
        assert finish.wait(5)
        return httpx.Response(200, json={"id": 123})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        first, second = (
            GitLabProvider(settings, client=client),
            GitLabProvider(settings, client=client),
        )
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(first.user_id, "fake-token")
            try:
                assert entered.wait(5)
                with pytest.raises(ProviderError) as error:
                    second.user_id("fake-token")
                assert error.value.retry_after == 1
            finally:
                finish.set()
            assert future.result() == 123
        assert second.user_id("fake-token") == 123
        first.cache.engine.dispose()
        second.cache.engine.dispose()


def test_cache_pressure_preserves_cooldown(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
):
    """Neither cache eviction nor racing shorter cooldowns may discard quota protection."""
    monkeypatch.setattr("mlflow_sharinghub.cache._CACHE_CAPACITY", 2)
    cache = SharedCache(settings)
    now = time.time()
    cache.put("instance:cooldown", 1, now + 60)
    cache.put("instance:cooldown", 1, now + 10)
    for index in range(5):
        cache.put(f"subject-{index}", index, now + 90)
    assert cache.get("instance:cooldown")[1] >= now + 60
    cache.engine.dispose()


@pytest.mark.parametrize(
    ("mode", "expected_header", "expected_cookie"),
    [
        ("token", "X-Gitlab-Token", None),
        ("cookie", None, "sharinghub-session"),
        ("default", None, None),
    ],
)
def test_sharinghub_authentication_and_project_lookup(
    tmp_path: Path,
    mode: str,
    expected_header: str | None,
    expected_cookie: str | None,
):
    """Preserve the legacy header/cookie auth and numeric project-check contract."""
    settings = Settings(
        MLFLOW_WORKSPACE_STORE_URI=f"sharinghub:sqlite:///{tmp_path / 'cache.db'}",
        SHARINGHUB_URL="https://sharinghub.example.test",
        MLFLOW_FLASK_SERVER_SECRET_KEY=secrets.token_urlsafe(32),
        MLFLOW_SHARINGHUB_CACHE_TTL=10,
        MLFLOW_SHARINGHUB_HTTP_TIMEOUT=1,
        GITLAB_TOPIC="mlflow",
    )
    requests = []
    credential = "" if mode == "default" else "sharinghub-credential"

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/auth/info"):
            return httpx.Response(200, json={})
        return httpx.Response(
            200,
            json={"categories": ["ai-model"], "access_level": 3},
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        cache = SharedCache(settings)
        provider = SharingHubProvider(settings, cache, client)
        assert provider.authenticate(credential, mode)
        assert provider.access_level(credential, mode, 113) == 30
        project = requests[-1]
        assert project.url.path == "/api/check/113"
        assert project.url.query == b"info=true"
        if expected_header:
            assert project.headers[expected_header] == credential
        else:
            assert "x-gitlab-token" not in project.headers
        if expected_cookie:
            assert expected_cookie in project.headers["cookie"]
        else:
            assert "cookie" not in project.headers
        cache.engine.dispose()


@pytest.mark.parametrize(
    ("collection", "project_id"),
    [("a" * 40, 123), ("ai-model", int("9" * 40)), ("b" * 512, 123)],
)
def test_sharinghub_project_cache_key_fits_database(
    settings: Settings, collection: str, project_id: int
):
    """Cache valid long collections and project IDs within the database key limit."""
    settings = settings.model_copy(
        update={
            "sharinghub_url": "https://sharinghub.example.test",
            "sharinghub_stac_collection": collection,
        }
    )
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"categories": [collection], "access_level": 3})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        cache = SharedCache(settings)
        try:
            with cache.engine.begin() as connection:
                connection.execute(
                    sa.text(
                        "CREATE TRIGGER enforce_cache_key_length "
                        "BEFORE INSERT ON sharinghub_provider_cache "
                        "WHEN length(NEW.key) > 128 "
                        "BEGIN SELECT RAISE(FAIL, 'cache key too long'); END"
                    )
                )
            provider = SharingHubProvider(settings, cache, client)
            assert provider.access_level("token", "token", project_id) == 30
            assert provider.access_level("token", "token", project_id) == 30
            assert len(requests) == 1
        finally:
            cache.engine.dispose()


def test_sharinghub_project_cache_remains_isolated(settings: Settings):
    """Do not share cached project access across credentials, modes or providers."""
    first_collection = "a" * 40
    second_collection = "b" * 40
    settings = settings.model_copy(
        update={
            "sharinghub_url": settings.gitlab_url,
            "sharinghub_stac_collection": first_collection,
            "gitlab_topic": f"token:{first_collection}",
        }
    )
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if "/api/v4/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "topics": [settings.gitlab_topic],
                    "permissions": {"project_access": {"access_level": 10}},
                },
            )
        level = (
            4
            if "cookie" in request.headers
            else 1
            if request.headers["x-gitlab-token"] == "narrow"
            or request.url.path.endswith("/2")
            else 3
        )
        return httpx.Response(
            200,
            json={
                "categories": [first_collection, second_collection],
                "access_level": level,
            },
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        gitlab = GitLabProvider(settings, client=client)
        provider = SharingHubProvider(settings, gitlab.cache, client)
        other = SharingHubProvider(
            settings.model_copy(
                update={"sharinghub_stac_collection": second_collection}
            ),
            gitlab.cache,
            client,
        )
        try:
            assert provider.access_level("broad", "token", 1) == 30
            assert provider.access_level("broad", "token", 1) == 30
            assert provider.access_level("narrow", "token", 1) == 10
            assert provider.access_level("broad", "cookie", 1) == 40
            assert provider.access_level("broad", "token", 2) == 10
            assert other.access_level("broad", "token", 1) == 30
            assert gitlab.access_level("broad", 1) == 10
            assert len(requests) == 6
        finally:
            gitlab.cache.engine.dispose()


@pytest.mark.parametrize("mode", ["cookie", "token", "default"])
def test_provider_requests_do_not_reuse_upstream_cookies(settings: Settings, mode: str):
    """Keep upstream cookies isolated across credentials and provider requests."""
    settings = settings.model_copy(
        update={"sharinghub_url": settings.gitlab_url, "cache_ttl": 0}
    )
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/api/v4/user"):
            return httpx.Response(200, json={"id": 123})
        if request.url.path.endswith("/auth/info"):
            return httpx.Response(
                200,
                headers={"Set-Cookie": "sharinghub-session=first-session; Path=/"},
                json={},
            )
        return httpx.Response(200, json={"categories": ["ai-model"], "access_level": 3})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        gitlab = GitLabProvider(settings, client=client)
        provider = SharingHubProvider(settings, gitlab.cache, client)
        try:
            provider.authenticate("first-session", "cookie")
            provider.access_level("" if mode == "default" else "second", mode, 123)
            gitlab.user_id("gitlab-token")
            assert requests[0].headers["cookie"] == "sharinghub-session=first-session"
            if mode == "cookie":
                assert requests[1].headers["cookie"] == "sharinghub-session=second"
            else:
                assert "cookie" not in requests[1].headers
            assert "cookie" not in requests[2].headers
        finally:
            gitlab.cache.engine.dispose()


@pytest.mark.parametrize(
    ("valid_mode", "invalid_mode"), [("cookie", "token"), ("token", "cookie")]
)
def test_sharinghub_identity_cache_is_scoped_to_mode(
    settings: Settings, valid_mode: str, invalid_mode: str
):
    """An authenticated token must not validate the same string as a cookie or vice versa."""
    settings = settings.model_copy(
        update={"sharinghub_url": "https://sharinghub.example.test"}
    )
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        mode = "token" if "x-gitlab-token" in request.headers else "cookie"
        return (
            httpx.Response(200, json={}) if mode == valid_mode else httpx.Response(401)
        )

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        cache = SharedCache(settings)
        provider = SharingHubProvider(settings, cache, client)
        try:
            assert provider.authenticate("same-value", valid_mode)
            with pytest.raises(ProviderError) as error:
                provider.authenticate("same-value", invalid_mode)
            assert error.value.get_http_status_code() == 401
            assert len(requests) == 2
        finally:
            cache.engine.dispose()


@pytest.mark.parametrize("operation", ["authenticate", "access_level"])
@pytest.mark.parametrize(("retry", "expected"), [("7", 7), ("invalid", 60)])
def test_sharinghub_rate_limit_is_shared(
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    retry: str,
    expected: int,
):
    """Return a retry response and share the cooldown between workers."""
    now = [1000.0]
    monkeypatch.setattr("mlflow_sharinghub.provider.base.time.time", lambda: now[0])
    settings = settings.model_copy(
        update={"sharinghub_url": "https://sharinghub.example.test"}
    )
    calls = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": retry})
        return httpx.Response(200, json={"id": 1})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        cache = SharedCache(settings)
        other_cache = SharedCache(settings)
        provider = SharingHubProvider(settings, cache, client)
        other = SharingHubProvider(settings, other_cache, client)
        try:

            def request() -> str | int:
                return (
                    provider.authenticate("token", "token")
                    if operation == "authenticate"
                    else provider.access_level("token", "token", 113)
                )

            with pytest.raises(ProviderError) as error:
                request()
            response = response_for_error(error.value)
            assert response.status_code == 429
            assert response.headers["Retry-After"] == str(expected)
            with pytest.raises(ProviderError) as error:
                other.authenticate("another-token", "token")
            assert error.value.retry_after == expected
            assert len(calls) == 1
            now[0] += expected + 1
            assert other.authenticate("another-token", "token")
            assert len(calls) == 2
        finally:
            cache.engine.dispose()
            other_cache.engine.dispose()


def test_sharinghub_exhausted_remaining_quota(settings: Settings):
    """A successful response reporting zero remaining starts a shared cooldown."""
    settings = settings.model_copy(
        update={"sharinghub_url": "https://sharinghub.example.test"}
    )
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                200,
                headers={"RateLimit-Remaining": "0", "Retry-After": "10"},
                json={},
            )
        )
    ) as client:
        cache = SharedCache(settings)
        provider = SharingHubProvider(settings, cache, client)
        try:
            assert provider.authenticate("first-token", "token")
            with pytest.raises(ProviderError) as error:
                provider.authenticate("second-token", "token")
            assert error.value.get_http_status_code() == 429
            assert 1 <= error.value.retry_after <= 10
        finally:
            cache.engine.dispose()


@pytest.mark.parametrize("data", [{"id": True}, {"id": 0}, {"id": "123"}])
def test_invalid_provider_identity(settings: Settings, data: object):
    """Never turn a malformed upstream subject into a trusted local user."""
    with httpx.Client(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, json=data))
    ) as client:
        provider = GitLabProvider(settings, client=client)
        with pytest.raises(ProviderError) as error:
            provider.user_id("fake-token")
        assert error.value.get_http_status_code() == 503
        provider.cache.engine.dispose()


@pytest.mark.parametrize(
    ("status", "data", "expected"),
    [(401, {}, 401), (403, {}, 403), (500, {}, 503), (200, [], 503)],
)
def test_provider_errors_are_explicit(
    tmp_path: Path, status: int, data: object, expected: int
):
    """Provider failures must not become anonymous identities or empty success."""
    settings = Settings(
        MLFLOW_WORKSPACE_STORE_URI=f"sharinghub:sqlite:///{tmp_path / 'cache.db'}",
        GITLAB_URL="https://gitlab.example.test",
        MLFLOW_SHARINGHUB_WORKSPACE_PREFIX="project-",
        MLFLOW_FLASK_SERVER_SECRET_KEY=secrets.token_urlsafe(32),
        MLFLOW_SHARINGHUB_CACHE_TTL=0,
        MLFLOW_SHARINGHUB_HTTP_TIMEOUT=1,
        GITLAB_TOPIC="mlflow",
    )
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(status, json=data)
        )
    ) as client:
        provider = GitLabProvider(settings, client=client)
        with pytest.raises(ProviderError) as error:
            provider.user_id("supplied-token")
        assert error.value.get_http_status_code() == expected
        provider.cache.engine.dispose()
