# pylint: disable=missing-docstring,protected-access
import asyncio
import ssl
import typing
from collections.abc import AsyncIterator
from importlib.metadata import version
from unittest import mock

import aiohttp
import pytest
from aiohttp import web
from pytest_aiohttp import AiohttpServer

from logprep.ng.util.getter import (
    GetterFactory,
    GetterNotFoundError,
    HttpGetter,
    RefreshableGetter,
    RefreshableGetterError,
)
from logprep.util.async_scheduler import AsyncScheduler
from logprep.util.credentials import Credentials, CredentialsEnvNotFoundError
from logprep.util.defaults import (
    ENV_NAME_LOGPREP_CREDENTIALS_FILE,
    ENV_NAME_LOGPREP_TRUST_PUBLIC_CAS,
)
from logprep.util.environ import _ENV_SNAPSHOT
from tests.utils import mock_env


# TODO(async-followup): try use conftest.py#clear_getter_cache
@pytest.fixture(autouse=True)
async def reset_refreshable_getters():
    RefreshableGetter.reset()
    HttpGetter._credentials_registry.clear()
    yield
    RefreshableGetter.reset()
    HttpGetter._credentials_registry.clear()


TLS_DIR = "tests/testdata/unit/tls"


@pytest.fixture(name="https_url")
async def fixture_https_url(
    aiohttp_server: AiohttpServer, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[str]:
    for name in ("HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    for name in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        monkeypatch.delitem(_ENV_SNAPSHOT, name, raising=False)

    async def handler(_: web.Request) -> web.Response:
        return web.json_response({"key": "value"})

    app = web.Application()
    app.router.add_get("/data", handler)
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.load_cert_chain(f"{TLS_DIR}/localhost.pem")
    server = await aiohttp_server(app, ssl=context)
    yield str(server.make_url("/data"))
    for credentials in HttpGetter._credentials_registry.values():
        if credentials._aiohttp_session is not None:
            await credentials._aiohttp_session.close()


class TestHttpGetterTls:
    async def test_untrusted_server_fails(self, https_url):
        getter = GetterFactory.from_string(https_url)
        with pytest.raises(RefreshableGetterError, match="CERTIFICATE_VERIFY_FAILED"):
            await getter.get_json()

    async def test_certificate_error_is_not_retried(self, https_url):
        getter = GetterFactory.from_string(https_url)
        session = await getter._get_aiohttp_session()
        with mock.patch.object(session, "get", wraps=session.get) as get:
            with pytest.raises(RefreshableGetterError):
                await getter.get_json()
        assert get.call_count == 1

    @mock_env({ENV_NAME_LOGPREP_TRUST_PUBLIC_CAS: "true"})
    async def test_public_cas_do_not_trust_private_ca(self, https_url):
        getter = GetterFactory.from_string(https_url)
        with pytest.raises(RefreshableGetterError, match="CERTIFICATE_VERIFY_FAILED"):
            await getter.get_json()

    async def test_requests_ca_bundle_is_trusted(self, https_url):
        with mock_env({"REQUESTS_CA_BUNDLE": f"{TLS_DIR}/ca.crt"}):
            getter = GetterFactory.from_string(https_url)
            assert await getter.get_json() == {"key": "value"}

    async def test_missing_ca_cert_is_reported_as_tls_error(self, https_url, tmp_path):
        target = https_url.removesuffix("/data")
        credentials_file = tmp_path / "credentials.yml"
        credentials_file.write_text(f'getter:\n  "{target}":\n    ca_cert: /missing.pem\n')
        with mock_env({ENV_NAME_LOGPREP_CREDENTIALS_FILE: str(credentials_file)}):
            getter = GetterFactory.from_string(https_url)
            with pytest.raises(RefreshableGetterError, match="Invalid TLS configuration"):
                await getter.get_json()

    async def test_only_tls_configuration_errors_are_wrapped(self, https_url):
        getter = GetterFactory.from_string(https_url)
        with mock.patch.object(
            Credentials, "get_aiohttp_session", side_effect=ValueError("invalid token response")
        ):
            with pytest.raises(ValueError, match="invalid token response"):
                await getter.get_json()

    async def test_ca_cert_from_credentials_file_is_trusted(self, https_url, tmp_path):
        target = https_url.removesuffix("/data")
        credentials_file = tmp_path / "credentials.yml"
        credentials_file.write_text(f'getter:\n  "{target}":\n    ca_cert: {TLS_DIR}/ca.crt\n')
        with mock_env({ENV_NAME_LOGPREP_CREDENTIALS_FILE: str(credentials_file)}):
            getter = GetterFactory.from_string(https_url)
            assert await getter.get_json() == {"key": "value"}


class TestHttpGetter:
    def test_factory_returns_http_getter_for_http(self):
        http_getter = GetterFactory.from_string("http://testfile.json")

        assert isinstance(http_getter, HttpGetter)

    def test_factory_returns_http_getter_for_https(self):
        http_getter = GetterFactory.from_string("https://testfile.json")

        assert isinstance(http_getter, HttpGetter)

    async def test_get_json_returns_json_content(self, provision_context):
        url = "https://example.com/data.json"
        expected = {"key": "value"}

        provision_context(
            {
                url: {"body": expected},
            }
        )

        http_getter = GetterFactory.from_string(url)

        assert await http_getter.get_json() == expected

    async def test_sends_logprep_version_in_user_agent(self, aiohttp_server):
        received_user_agent = None

        async def handler(request: web.Request) -> web.Response:
            nonlocal received_user_agent
            received_user_agent = request.headers.get("User-Agent")

            return web.Response(
                text="content",
                content_type="text/plain",
            )

        app = web.Application()
        app.router.add_get("/data", handler)
        server = await aiohttp_server(app)

        http_getter = GetterFactory.from_string(str(server.make_url("/data")))

        await http_getter.get()

        assert received_user_agent == f"Logprep version {version('logprep')}"

    async def test_get_from_target_returns_normalized_content_type(
        self,
        aiohttp_server,
    ):
        async def handler(_: web.Request) -> web.Response:
            return web.json_response({"key": "value"})

        app = web.Application()
        app.router.add_get("/data.json", handler)
        server = await aiohttp_server(app)

        http_getter = GetterFactory.from_string(str(server.make_url("/data.json")))

        content, content_type, was_modified = await http_getter._get_from_target()

        assert content == b'{"key": "value"}'
        assert content_type == "application/json"
        assert was_modified is True

    async def test_retries_three_times_after_retryable_status(
        self,
        aiohttp_server,
    ):
        request_count = 0

        async def handler(_: web.Request) -> web.Response:
            nonlocal request_count
            request_count += 1

            return web.Response(status=500)

        app = web.Application()
        app.router.add_get("/data", handler)
        server = await aiohttp_server(app)

        http_getter = GetterFactory.from_string(str(server.make_url("/data")))

        with pytest.raises(RefreshableGetterError):
            await http_getter.get()

        assert request_count == 4

    @pytest.mark.parametrize("status", [500, 502, 503, 504])
    async def test_retries_retryable_status_codes(
        self,
        status,
        aiohttp_server,
    ):
        request_count = 0

        async def handler(_: web.Request) -> web.Response:
            nonlocal request_count
            request_count += 1

            return web.Response(status=status)

        app = web.Application()
        app.router.add_get("/data", handler)
        server = await aiohttp_server(app)

        http_getter = GetterFactory.from_string(str(server.make_url("/data")))

        with pytest.raises(RefreshableGetterError):
            await http_getter.get()

        assert request_count == 4

    async def test_succeeds_after_retryable_failures(self, aiohttp_server):
        statuses = [500, 502, 200]
        request_count = 0

        async def handler(_: web.Request) -> web.Response:
            nonlocal request_count

            status = statuses[request_count]
            request_count += 1

            if status != 200:
                return web.Response(status=status)

            return web.json_response({"key": "value"})

        app = web.Application()
        app.router.add_get("/data.json", handler)
        server = await aiohttp_server(app)

        http_getter = GetterFactory.from_string(str(server.make_url("/data.json")))

        assert await http_getter.get_json() == {"key": "value"}
        assert request_count == 3

    async def test_does_not_retry_non_retryable_status(self, aiohttp_server):
        request_count = 0

        async def handler(_: web.Request) -> web.Response:
            nonlocal request_count
            request_count += 1

            return web.Response(status=404)

        app = web.Application()
        app.router.add_get("/data", handler)
        server = await aiohttp_server(app)

        http_getter = GetterFactory.from_string(str(server.make_url("/data")))

        with pytest.raises(RefreshableGetterError):
            await http_getter.get()

        assert request_count == 1

    async def test_getter_etag_keeps_cached_content_on_304(
        self,
        aiohttp_server,
    ):
        request_count = 0
        if_none_match_headers = []

        async def handler(request: web.Request) -> web.Response:
            nonlocal request_count

            request_count += 1
            if_none_match_headers.append(request.headers.get("If-None-Match"))

            if request_count == 1:
                return web.json_response(
                    {"key": "content 1"},
                    headers={"ETag": "1"},
                )

            if request_count == 2:
                return web.Response(
                    status=304,
                    headers={"ETag": "1"},
                )

            return web.json_response(
                {"key": "content 2"},
                headers={"ETag": "2"},
            )

        app = web.Application()
        app.router.add_get("/data.json", handler)
        server = await aiohttp_server(app)

        http_getter = GetterFactory.from_string(str(server.make_url("/data.json")))

        assert http_getter.hash is None

        assert await http_getter.get_json() == {"key": "content 1"}
        assert http_getter.hash == "1"

        assert await http_getter.get_json() == {"key": "content 1"}
        assert http_getter.hash == "1"

        assert await http_getter.get_json() == {"key": "content 2"}
        assert http_getter.hash == "2"

        assert if_none_match_headers == [
            None,
            "1",
            "1",
        ]

    async def test_raises_credentials_error_on_401_without_credentials_file(
        self,
        aiohttp_server,
    ):
        request_count = 0

        async def handler(_: web.Request) -> web.Response:
            nonlocal request_count
            request_count += 1

            return web.Response(status=401)

        app = web.Application()
        app.router.add_get("/data", handler)
        server = await aiohttp_server(app)

        http_getter = GetterFactory.from_string(str(server.make_url("/data")))

        with pytest.raises(CredentialsEnvNotFoundError):
            await http_getter.get()

        assert request_count == 1

    async def test_reuses_aiohttp_session_between_getters(self):
        first = GetterFactory.from_string("https://example.test/one")
        second = GetterFactory.from_string("https://example.test/two")

        first_session = await first._get_aiohttp_session()
        second_session = await second._get_aiohttp_session()

        assert first_session is second_session
        assert not first_session.closed

    def test_credentials_registry_is_shared_between_http_getters(self):
        first_getter: HttpGetter = typing.cast(
            HttpGetter,
            GetterFactory.from_string("https://example.test/one"),
        )
        second_getter: HttpGetter = typing.cast(
            HttpGetter,
            GetterFactory.from_string("https://example.test/two"),
        )

        credentials = Credentials()
        HttpGetter._credentials_registry["https://example.test"] = credentials

        assert first_getter._credentials_registry is second_getter._credentials_registry
        assert first_getter._credentials_registry["https://example.test"] is credentials
        assert second_getter._credentials_registry["https://example.test"] is credentials


class TestRefreshableGetter:
    async def test_refresh_continues_after_callback_failure(self, caplog):
        getter: HttpGetter = typing.cast(
            HttpGetter,
            GetterFactory.from_string("https://example.test/data"),
        )

        getter.shared.initialized = True
        getter.shared.refresh_interval = 0
        getter.shared.timeout_interval = 60

        failing_callback = mock.AsyncMock(side_effect=RuntimeError("callback failed"))
        succeeding_callback = mock.AsyncMock()

        getter.add_callback("failing", failing_callback)
        getter.add_callback("succeeding", succeeding_callback)

        with mock.patch.object(
            HttpGetter,
            "_update_cache",
            new=mock.AsyncMock(return_value=True),
        ):
            await getter._refresh()

        failing_callback.assert_awaited_once()
        succeeding_callback.assert_awaited_once()

        assert getter.shared.refreshing is False
        assert "refresh callback failed" in caplog.text

    async def test_refresh_callback_reads_updated_cache_without_refreshing_again(self):
        getter: HttpGetter = typing.cast(
            HttpGetter,
            GetterFactory.from_string("https://example.test/data"),
        )

        getter.shared.initialized = True
        getter.shared.refresh_interval = 0
        getter.shared.timeout_interval = 60
        getter.cache = b'{"value": 1}'
        getter.content_type = "application/json"

        callback_result = None

        async def callback():
            nonlocal callback_result
            callback_result = await getter.get_json()

        getter.add_callback("test", callback)

        update_cache = mock.AsyncMock(return_value=True)

        with mock.patch.object(
            HttpGetter,
            "_update_cache",
            new=update_cache,
        ):
            await getter._refresh()

        update_cache.assert_awaited_once()
        assert callback_result == {"value": 1}

    async def test_concurrent_cache_updates_share_single_request(self):
        first_getter: HttpGetter = typing.cast(
            HttpGetter,
            GetterFactory.from_string("https://example.test/data"),
        )
        second_getter: HttpGetter = typing.cast(
            HttpGetter,
            GetterFactory.from_string("https://example.test/data"),
        )

        first_getter.shared.initialized = True
        first_getter.shared.refresh_interval = 0
        first_getter.shared.timeout_interval = 60

        request_started = asyncio.Event()
        release_request = asyncio.Event()

        async def get_from_target():
            request_started.set()
            await release_request.wait()
            return b'{"value": 1}', "application/json", True

        with mock.patch.object(
            HttpGetter,
            "_get_from_target",
            new=mock.AsyncMock(side_effect=get_from_target),
        ) as get_from_target_mock:
            first_request = asyncio.create_task(first_getter.get_json())

            await request_started.wait()

            second_request = asyncio.create_task(second_getter.get_json())

            await asyncio.sleep(0)

            release_request.set()

            first_result, second_result = await asyncio.gather(
                first_request,
                second_request,
            )

        assert first_result == {"value": 1}
        assert second_result == {"value": 1}
        assert get_from_target_mock.await_count == 1

    async def test_remove_callbacks_for_tag_removes_orphaned_cached_target(self):
        getter: HttpGetter = typing.cast(
            HttpGetter,
            GetterFactory.from_string("https://example.test/data"),
        )

        getter.shared.cache = b'{"value": 1}'
        getter.shared.scheduler = AsyncScheduler()

        callback = mock.AsyncMock()
        getter.add_callback("processor", callback)

        assert getter.target in RefreshableGetter._target_to_data_caches
        assert getter.shared.cache is not None
        assert getter.shared.scheduler is not None

        RefreshableGetter.remove_callbacks_for_tag("processor")

        assert getter.target not in RefreshableGetter._target_to_data_caches

    async def test_remove_callbacks_for_tag_keeps_target_used_by_other_tag(self):
        getter: HttpGetter = typing.cast(
            HttpGetter,
            GetterFactory.from_string("https://example.test/data"),
        )

        getter.shared.cache = b'{"value": 1}'
        getter.shared.scheduler = AsyncScheduler()

        getter.add_callback("processor-a", mock.AsyncMock())
        getter.add_callback("processor-b", mock.AsyncMock())

        RefreshableGetter.remove_callbacks_for_tag("processor-a")

        assert getter.target in RefreshableGetter._target_to_data_caches
        assert len(getter.shared.callbacks) == 1
        assert getter.shared.callbacks[0]["tag"] == "processor-b"

    async def test_cancelled_cache_update_is_cleaned_up_after_completion(self):
        getter = HttpGetter(protocol="http", target="http://example.com/data")

        update_started = asyncio.Event()
        allow_update_to_finish = asyncio.Event()

        async def update_cache_once(_):
            update_started.set()
            await allow_update_to_finish.wait()
            return True

        with mock.patch.object(
            HttpGetter,
            "_update_cache_once",
            autospec=True,
            side_effect=update_cache_once,
        ):
            task = asyncio.create_task(getter._update_cache())

            await update_started.wait()

            update_task = getter.shared.update_task
            assert update_task is not None

            task.cancel()

            with pytest.raises(asyncio.CancelledError):
                await task

            assert getter.shared.update_task is update_task

            allow_update_to_finish.set()
            await update_task
            await asyncio.sleep(0)

            assert getter.shared.update_task is None

    async def test_reset_does_not_recreate_target_during_running_refresh(self):
        getter = HttpGetter(protocol="http", target="http://example.com/data")
        shared = getter.shared
        shared.initialized = True
        shared.refresh_interval = 0
        shared.timeout_interval = 60

        update_started = asyncio.Event()
        allow_update_to_finish = asyncio.Event()

        async def get_from_target(_):
            update_started.set()
            await allow_update_to_finish.wait()
            return b"updated", "text/plain", True

        with mock.patch.object(
            HttpGetter,
            "_get_from_target",
            autospec=True,
            side_effect=get_from_target,
        ):
            refresh_task = asyncio.create_task(getter._refresh())

            await update_started.wait()

            RefreshableGetter.reset()

            assert getter.target not in RefreshableGetter._target_to_data_caches

            allow_update_to_finish.set()

            await refresh_task

            assert refresh_task.cancelled() is False
            assert getter.target not in RefreshableGetter._target_to_data_caches

    async def test_refresh_keeps_timed_out_target_while_update_is_running(self):
        getter = HttpGetter(protocol="http", target="http://example.com/data")
        shared = getter.shared

        shared.timeout_interval = 0
        shared.last_called = 0

        update_task = asyncio.create_task(asyncio.Event().wait())
        shared.update_task = update_task

        await RefreshableGetter.refresh()

        assert getter.target in RefreshableGetter._target_to_data_caches

        update_task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await update_task

    async def test_concurrent_initialization_shares_single_config_load(self):
        first_getter = HttpGetter(
            protocol="http",
            target="http://example.com/data",
        )
        second_getter = HttpGetter(
            protocol="http",
            target="http://example.com/data",
        )

        config_load_started = asyncio.Event()
        allow_config_load_to_finish = asyncio.Event()
        config_load_count = 0

        async def get_getter_config_entry(_):
            nonlocal config_load_count
            config_load_count += 1
            config_load_started.set()
            await allow_config_load_to_finish.wait()

            return {
                "refresh_interval": 0,
                "timeout_interval": 60,
            }

        with mock.patch.object(
            HttpGetter,
            "_get_getter_config_entry",
            autospec=True,
            side_effect=get_getter_config_entry,
        ):
            first_task = asyncio.create_task(first_getter._ensure_initialized())

            await config_load_started.wait()

            second_task = asyncio.create_task(second_getter._ensure_initialized())
            await asyncio.sleep(0)

            assert config_load_count == 1

            allow_config_load_to_finish.set()

            await asyncio.gather(
                first_task,
                second_task,
            )

        assert first_getter.shared is second_getter.shared
        assert first_getter.shared.initialized is True

    async def test_reset_cancels_running_shared_initialization(self):
        getter = HttpGetter(
            protocol="http",
            target="http://example.com/data",
        )

        config_load_started = asyncio.Event()
        allow_config_load_to_finish = asyncio.Event()

        async def get_getter_config_entry(_):
            config_load_started.set()
            await allow_config_load_to_finish.wait()

            return {
                "refresh_interval": 0,
                "timeout_interval": 60,
            }

        with mock.patch.object(
            HttpGetter,
            "_get_getter_config_entry",
            autospec=True,
            side_effect=get_getter_config_entry,
        ):
            initialization = asyncio.create_task(getter._ensure_initialized())

            await config_load_started.wait()

            shared = getter.shared

            RefreshableGetter.reset()

            assert getter.target not in RefreshableGetter._target_to_data_caches

            with pytest.raises(asyncio.CancelledError):
                await initialization

            await asyncio.sleep(0)

            assert shared.initialization_task is None
            assert getter.target not in RefreshableGetter._target_to_data_caches

    async def test_uses_environment_settings_for_http_session(self, aiohttp_server):
        async def handler(_: web.Request) -> web.Response:
            return web.Response(
                text="content",
                content_type="text/plain",
            )

        app = web.Application()
        app.router.add_get("/data", handler)
        server = await aiohttp_server(app)

        getter = GetterFactory.from_string(str(server.make_url("/data")))

        client_session = aiohttp.ClientSession
        session_kwargs = []

        def create_session(*args, **kwargs):
            session_kwargs.append(kwargs)
            return client_session(*args, **kwargs)

        with mock.patch(
            "logprep.util.credentials.aiohttp.ClientSession",
            side_effect=create_session,
        ):
            await getter.get()

        assert session_kwargs
        assert session_kwargs[0]["trust_env"] is True

    async def test_refresh_runs_target_schedulers_concurrently(self):
        first_getter = HttpGetter(
            protocol="http",
            target="http://example.com/first",
        )
        second_getter = HttpGetter(
            protocol="http",
            target="http://example.com/second",
        )

        first_started = asyncio.Event()
        second_started = asyncio.Event()
        allow_first_to_finish = asyncio.Event()

        async def run_first():
            first_started.set()
            await allow_first_to_finish.wait()

        async def run_second():
            second_started.set()

        first_scheduler = mock.Mock()
        first_scheduler.run_pending = mock.AsyncMock(side_effect=run_first)

        second_scheduler = mock.Mock()
        second_scheduler.run_pending = mock.AsyncMock(side_effect=run_second)

        first_getter.scheduler = first_scheduler
        second_getter.scheduler = second_scheduler

        refresh_task = asyncio.create_task(RefreshableGetter.refresh())

        await first_started.wait()
        await asyncio.sleep(0)

        try:
            assert second_started.is_set()
        finally:
            allow_first_to_finish.set()
            await refresh_task

        first_scheduler.run_pending.assert_awaited_once()
        second_scheduler.run_pending.assert_awaited_once()

    async def test_target_cleanup_does_not_cancel_global_refresh(self):
        getter = HttpGetter(
            protocol="http",
            target="http://example.com/data",
        )

        shared = getter.shared
        shared.initialized = True

        update_started = asyncio.Event()
        allow_update_to_finish = asyncio.Event()

        async def update_cache_once(_):
            update_started.set()
            await allow_update_to_finish.wait()
            return True

        scheduler = mock.Mock()
        scheduler.run_pending = mock.AsyncMock(side_effect=getter._refresh)
        shared.scheduler = scheduler

        with mock.patch.object(
            HttpGetter,
            "_update_cache_once",
            autospec=True,
            side_effect=update_cache_once,
        ):
            refresh_task = asyncio.create_task(RefreshableGetter.refresh())

            await update_started.wait()

            RefreshableGetter._discard_target(
                getter.target,
                shared,
            )

            await refresh_task

        assert getter.target not in RefreshableGetter._target_to_data_caches


CREDENTIAL_URLS = [
    "https://user:secret@example.com/data",
    "https://user@example.com/data",
    "https://:secret@example.com/data",
    "https://@example.com/data",
    "https://user:p@ss@example.com/data",
    "https://example.com\\@evil.com/data",
]

URLS_WITHOUT_CREDENTIALS = [
    "https://example.com/users/foo@bar.com",
    "https://example.com:8443/list?owner=a@b.org",
    "https://example.com/data#fragment@x",
]


@pytest.mark.parametrize("url", CREDENTIAL_URLS)
def test_http_getter_rejects_credentials_in_url(url):
    with pytest.raises(NotImplementedError, match="Basic auth credentials"):
        GetterFactory.from_string(url)


@pytest.mark.parametrize("url", URLS_WITHOUT_CREDENTIALS)
def test_http_getter_accepts_url_without_credentials(url):
    assert GetterFactory.from_string(url).target == url


def test_http_getter_rejects_invalid_host():
    with pytest.raises(ValueError, match="Invalid IPv6 URL"):
        GetterFactory.from_string("https://[::1/data")


def test_getter_factory_splits_protocol_at_first_separator():
    getter = GetterFactory.from_string("https://example.com/fetch?url=http://other.example/a")
    assert isinstance(getter, HttpGetter)
    assert getter.protocol == "https"
    assert getter.target == "https://example.com/fetch?url=http://other.example/a"


@pytest.mark.parametrize("getter_string", ["", "https://"])
def test_getter_factory_raises_if_getter_could_not_be_parsed(getter_string):
    with pytest.raises(GetterNotFoundError, match="Could not parse"):
        GetterFactory.from_string(getter_string)


async def test_timeout_without_message_names_target_and_cause():
    session = mock.MagicMock()
    session.get.side_effect = TimeoutError()
    getter = HttpGetter(protocol="https", target="https://example.com/data")
    with mock.patch.object(HttpGetter, "_get_aiohttp_session", return_value=session):
        with pytest.raises(RefreshableGetterError) as error:
            await getter.get_raw()
    assert str(error.value) == "https://example.com/data: TimeoutError"
    assert isinstance(error.value.__cause__, TimeoutError)
    assert session.get.call_count > 1, "timeouts are retried before giving up"


async def test_cache_warning_supports_percent_encoded_uris(caplog):
    caplog.set_level("WARNING")
    getter = GetterFactory.from_string("https://example.com/a%20b")
    getter.cache = b"cached"
    error = RefreshableGetterError("unavailable")
    with mock.patch.object(HttpGetter, "_get_from_target", side_effect=error):
        assert await getter.get() == "cached"
    assert "cache with URI 'https://example.com/a%20b' due to: unavailable" in caplog.messages[0]
