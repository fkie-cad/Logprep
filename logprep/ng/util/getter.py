"""Content getters provide a shared interface to get content from targets.
They are returned by the GetterFactory.
"""

# TODO(async-followup): Remove mypy ignore after completing the async migration.
# mypy: disable-error-code="override"

import asyncio
import logging
import time
from abc import ABC, abstractmethod
from collections import defaultdict
from collections.abc import Awaitable, Callable
from functools import cached_property, partial
from importlib.metadata import version
from pathlib import Path
from string import Template
from typing import Any, ClassVar, Iterable, TypeAlias
from urllib.parse import urlparse

import aiohttp
from attrs import define, field, validators
from urllib3 import Retry

from logprep.abc.getter import GetterNotFoundError, RefreshableGetterError
from logprep.ng.abc.getter import ContentType, Getter
from logprep.util.async_scheduler import AsyncScheduler
from logprep.util.credentials import (
    Credentials,
    CredentialsEnvNotFoundError,
    CredentialsFactory,
)
from logprep.util.defaults import ENV_NAME_LOGPREP_CREDENTIALS_FILE
from logprep.util.environ import ENV_VARS
from logprep.util.getter_config import GetterConfig, GetterConfigEntry
from logprep.util.tls import TlsConfigurationError
from logprep.util.url.url import has_scheme, split_uri

logger = logging.getLogger("Getter")

rg_logger = logging.getLogger("RefreshableGetter")

AsyncCallback: TypeAlias = Callable[..., Awaitable[Any]]
CleanupCallback: TypeAlias = Callable[..., None]


class GetterFactory:
    """Provides methods to create getters"""

    @classmethod
    def from_string(cls, getter_string: str, expand_env: bool = True) -> "Getter":
        """Factory method to return a getter from a string in format :code:`<protocol>://<target>`.
        If no protocol is given, then the file protocol is assumed.

        Parameters
        ----------
        getter_string : str
            A string describing the getter protocol and target information.
        expand_env: bool
            If set to True uri-templates variables will be resolved from the
            environment variables.

        Returns
        -------
        Getter
            The generated getter.
        """
        protocol, target = cls._dissect(getter_string)
        if expand_env:
            target = cls._expand_variables(target, ENV_VARS)
        # get credentials
        if protocol is None:
            protocol = "file"
        if protocol == "file":
            return FileGetter(protocol=protocol, target=target)
        if protocol == "http" or protocol == "https":
            return HttpGetter(protocol=protocol, target=f"{protocol}://{target}")
        raise GetterNotFoundError(f"No getter for protocol '{protocol}'")

    @staticmethod
    def _expand_variables(posix_expr, context):
        env = defaultdict(lambda: "")
        env.update(context)
        return Template(posix_expr).substitute(env)

    @staticmethod
    def _dissect(getter_string: str) -> tuple[str | None, str]:
        scheme = split_uri(getter_string).scheme
        if scheme is not None and getter_string.startswith(f"{scheme}://"):
            protocol, target = scheme, getter_string.removeprefix(f"{scheme}://")
        else:
            protocol, target = None, getter_string
        if not target:
            raise GetterNotFoundError(f"Could not parse '{getter_string}'")
        return protocol, target


@define(kw_only=True)
class DataSharedPerTarget:
    """Contains data that is shared for getters with the same target"""

    target: str
    """The target for which this objects caches data"""

    cache: bytes | None = None
    """Value of the resource when it was last obtained"""

    content_type: ContentType | None = None
    """Content type of the resource when it was last obtained"""

    scheduler: AsyncScheduler | None = None
    """Scheduler used to trigger getter refreshes"""

    config: GetterConfigEntry
    """Getter configuration for this target"""

    callbacks: list = field(factory=list)
    """Callbacks called after a resource has changed and was successfully obtained"""

    cleanup_callbacks: list = field(factory=list)
    """Callbacks called after a resource has timed out"""

    refreshing: bool = False
    """Used to check if getters are refreshing to prevent the scheduler running multiple times"""

    update_task: asyncio.Task[bool] | None = field(
        default=None,
        repr=False,
    )
    """Currently running cache update task"""

    hash: str | None = None
    """Hash value of the obtained resource"""

    last_called: float | None = None
    """Last called monotonic timestamp for timing out"""

    @property
    def timed_out(self) -> bool:
        """
        Whether the cached object has timed out,
        meaning :code:`timeout_interval` has passed since the last access
        """
        if self.last_called is None:
            return False
        return time.monotonic() - self.last_called > self.config.timeout_interval

    def keep_alive(self) -> None:
        """Signal a data access, rendering :code:`timeout_interval` to reset for this target"""
        rg_logger.debug("target signaled as still in use: %s", self.target)
        self.last_called = time.monotonic()


@define(kw_only=True)
class RefreshableGetter(Getter, ABC):
    """Interface for getters that refresh their value periodically"""

    _target_to_data_caches: ClassVar[dict[str, DataSharedPerTarget]] = {}
    """Dictionary to store DataSharedPerTarget objects per getter target"""

    _shared: DataSharedPerTarget = field(init=False, repr=False, eq=False)
    """Shared data of this getter target"""

    def __attrs_post_init__(self) -> None:
        """
        Creates or retrieves the shared data entity for this target.
        Subclasses adjusting :code:`target` must do so before calling this.
        """
        shared = self._target_to_data_caches.get(self.target)
        if shared is None:
            shared = DataSharedPerTarget(
                target=self.target, config=GetterConfig.entry_for(self.uri)
            )
            if shared.config.refresh_interval > 0:
                shared.scheduler = AsyncScheduler()
                shared.scheduler.every(shared.config.refresh_interval).seconds.do(self._refresh)
            self._target_to_data_caches[self.target] = shared
        self._shared = shared

    @property
    def shared(self) -> DataSharedPerTarget:
        """Returns the shared data of the current target"""
        return self._shared

    @property
    def scheduler(self) -> AsyncScheduler | None:
        """Returns the scheduler for the current target"""
        return self.shared.scheduler

    @scheduler.setter
    def scheduler(self, value: AsyncScheduler) -> None:
        """Sets the scheduler for the target"""
        self.shared.scheduler = value

    @property
    def cache(self) -> bytes | None:
        """Returns the cache for the current target"""
        return self.shared.cache

    @cache.setter
    def cache(self, value: bytes) -> None:
        """Sets the cache for the target"""
        self.shared.cache = value

    @property
    def content_type(self) -> ContentType | None:
        """Returns the content_type for the current target"""
        return self.shared.content_type

    @content_type.setter
    def content_type(self, value: ContentType | None) -> None:
        """Sets the content_type for the target"""
        self.shared.content_type = value

    @property
    def hash(self) -> str | None:
        """Returns the hash of the current targets value"""
        return self.shared.hash

    @hash.setter
    def hash(self, value: str) -> None:
        """Sets the hash of the current targets value"""
        self.shared.hash = value

    @cached_property
    def uri(self) -> str:
        """Returns the URI of the target"""
        # Protocol already in target
        if has_scheme(self.target):
            return self.target
        return f"{self.protocol}://{self.target}"

    @property
    def _callbacks(self) -> list:
        """Returns the callbacks for the current target"""
        return self.shared.callbacks

    @_callbacks.setter
    def _callbacks(self, value: list) -> None:
        """Sets callbacks for the current target"""
        self.shared.callbacks = value

    @property
    def _refresh_interval(self) -> int:
        """Get the refresh interval for the current target"""
        return self.shared.config.refresh_interval

    @property
    def _timeout_interval(self) -> int:
        """Get the timeout interval for the current target"""
        return self.shared.config.timeout_interval

    @property
    def _default_return_value(self) -> bytes | None:
        """Get the configured default return value"""
        return self.shared.config.default_return_value

    @staticmethod
    def _build_callback(
        tag: str,
        fnc: Callable[..., Any],
        fnc_args: Iterable[Any] | None,
        fnc_kwargs: dict[str, Any] | None,
    ) -> dict[str, Any]:
        return {
            "tag": tag,
            "function": fnc,
            "args": fnc_args or [],
            "kwargs": fnc_kwargs or {},
        }

    @classmethod
    def _add_callback_to_shared(
        cls,
        shared: DataSharedPerTarget,
        callback_list_name: str,
        tag: str,
        fnc: Callable[..., Any],
        deduplication_key: tuple | None,
        fnc_args: Iterable[Any] | None,
        fnc_kwargs: dict[str, Any] | None,
    ) -> None:
        callbacks = getattr(shared, callback_list_name)
        callback = cls._build_callback(tag, fnc, fnc_args, fnc_kwargs)

        if deduplication_key is not None:
            if any(existing.get("key") == deduplication_key for existing in callbacks):
                return
            callback["key"] = deduplication_key

        callbacks.append(callback)

    def add_callback(
        self,
        tag: str,
        fnc: AsyncCallback,
        *,
        deduplication_key: tuple | None = None,
        fnc_args: Iterable[Any] | None = None,
        fnc_kwargs: dict[str, Any] | None = None,
    ):
        """Register a callback for successful refreshed data.

        If ``deduplication_key`` is set, an existing callback with the same key is kept
        and the new callback is ignored. The ``tag`` is used for later bulk removal and
        is independent from the deduplication key.
        """
        self._add_callback_to_shared(
            self.shared,
            "callbacks",
            tag,
            fnc,
            deduplication_key,
            fnc_args,
            fnc_kwargs,
        )

    @classmethod
    def add_callback_for_target(
        cls,
        target: str,
        tag: str,
        fnc: AsyncCallback,
        *,
        deduplication_key: tuple | None = None,
        fnc_args: Iterable[Any] | None = None,
        fnc_kwargs: dict[str, Any] | None = None,
    ):
        """Register a refresh callback for an already initialized target.

        This is a no-op if the target has no shared getter state. ``deduplication_key``
        prevents duplicate callback registration without affecting tag-based removal.
        """
        shared = cls._target_to_data_caches.get(target)
        if shared is None:
            return

        cls._add_callback_to_shared(
            shared,
            "callbacks",
            tag,
            fnc,
            deduplication_key,
            fnc_args,
            fnc_kwargs,
        )

    def add_cleanup_callback(
        self,
        tag: str,
        fnc: CleanupCallback,
        *,
        deduplication_key: tuple | None = None,
        fnc_args: Iterable[Any] | None = None,
        fnc_kwargs: dict[str, Any] | None = None,
    ):
        """Register a callback that runs when the target times out and is removed.

        If ``deduplication_key`` is set, an existing cleanup callback with the same key
        is kept and the new callback is ignored.
        """
        self._add_callback_to_shared(
            self.shared,
            "cleanup_callbacks",
            tag,
            fnc,
            deduplication_key,
            fnc_args,
            fnc_kwargs,
        )

    async def _refresh(self) -> None:
        """Refresh the current HTTP getter"""
        shared = self.shared

        if shared.refreshing:
            return

        shared.refreshing = True

        try:
            try:
                was_modified = await self._update_cache()
            except asyncio.CancelledError:
                current_task = asyncio.current_task()

                if (
                    current_task is not None
                    and current_task.cancelling() == 0
                    and self._target_to_data_caches.get(self.target) is not shared
                ):
                    rg_logger.debug(
                        "refresh cancelled because target was removed: %s",
                        self.target,
                    )
                    return

                raise
            except RefreshableGetterError as error:
                self._log_cache_warning(error)
                was_modified = False

            if not was_modified:
                rg_logger.debug(
                    "target has not been modified, cache is up-to-date: %s",
                    self.target,
                )
                return

            rg_logger.debug(
                "target was modified, cache updated and running callbacks: %s",
                self.target,
            )

            for callback in shared.callbacks:
                try:
                    await callback["function"](
                        *callback["args"],
                        **callback["kwargs"],
                    )
                except Exception:  # pylint: disable=broad-except
                    rg_logger.exception(
                        "refresh callback failed for target '%s' with tag '%s'",
                        self.target,
                        callback["tag"],
                    )
        finally:
            shared.refreshing = False

    @staticmethod
    def _clear_update_task(
        shared: DataSharedPerTarget,
        update_task: asyncio.Task[bool],
    ) -> None:
        """Clear the shared update task after it has finished"""
        if shared.update_task is update_task:
            shared.update_task = None

    async def _update_cache(self) -> bool:
        """Update the cache while sharing concurrent updates for the same target"""
        shared = self.shared
        update_task = shared.update_task

        if update_task is None:
            update_task = asyncio.create_task(self._update_cache_once())
            shared.update_task = update_task
            update_task.add_done_callback(
                partial(
                    self._clear_update_task,
                    shared,
                )
            )

        return await asyncio.shield(update_task)

    async def _update_cache_once(self) -> bool:
        """Update the cache of the current http getter"""
        content, content_type, was_modified = await self._get_from_target()

        if was_modified and content is not None:
            self.content_type = content_type
            self.cache = content

        if self.cache is None:
            raise ValueError(f"{type(self).__name__} cache is empty")

        return was_modified

    @abstractmethod
    async def _get_from_target(
        self,
    ) -> tuple[bytes | None, ContentType | None, bool]:
        """Get value from target and return if it changed or not since it was last obtained"""

    def _handle_cache_error(self, error: RefreshableGetterError | ValueError):
        """Return default value if it was configured else raise error"""
        if self._default_return_value is None:
            raise error

        self.content_type = None
        self.cache = self._default_return_value

    def _log_cache_warning(self, error: Exception):
        rg_logger.warning(
            f"Not updating {type(self).__name__} cache with URI '{self.uri}' due to: %s", error
        )

    async def _get_raw(self) -> tuple[bytes, ContentType | None]:
        """Gets the content from cache and update cache if needed"""
        if self.shared.refreshing and self.cache is not None:
            return self.cache, self.content_type

        if self._refresh_interval > 0 and self.scheduler:
            await self.scheduler.run_pending()

            if self.cache is None:
                try:
                    await self._update_cache()
                except RefreshableGetterError as error:
                    self._handle_cache_error(error)
                    self._log_cache_warning(error)
        else:
            try:
                await self._update_cache()
            except RefreshableGetterError as error:
                if self.cache is None:
                    self._handle_cache_error(error)

                self._log_cache_warning(error)

        if self.cache is None:
            raise ValueError(f"Cache is empty for {type(self).__name__} with URI '{self.uri}'")

        return self.cache, self.content_type

    def keep_alive(self):
        """Signal a data access, rendering :code:`timeout_interval` to reset for this target"""
        self.shared.keep_alive()

    def timed_out(self) -> bool:
        """Whether this target has timed out"""
        return self.shared.timed_out

    @classmethod
    def timed_out_for_target(cls, target: str) -> bool:
        """Whether this target has timed out"""
        target_shared = cls._target_to_data_caches.get(target)
        if target_shared is None:
            return False

        return target_shared.timed_out

    @classmethod
    def remove_callbacks_for_tag(cls, tag: str) -> None:
        """Remove update and cleanup callbacks for the given tag and discard orphaned targets"""
        orphaned_targets: list[tuple[str, DataSharedPerTarget]] = []

        for target, shared in cls._target_to_data_caches.items():
            had_tagged_callbacks = any(
                callback.get("tag") == tag
                for callback in shared.callbacks + shared.cleanup_callbacks
            )

            shared.callbacks = [
                callback for callback in shared.callbacks if callback.get("tag") != tag
            ]
            shared.cleanup_callbacks = [
                callback for callback in shared.cleanup_callbacks if callback.get("tag") != tag
            ]

            if had_tagged_callbacks and not shared.callbacks and not shared.cleanup_callbacks:
                orphaned_targets.append((target, shared))

        for target, shared in orphaned_targets:
            cls._discard_target(target, shared)

    @classmethod
    def _discard_target(
        cls,
        target: str,
        shared: DataSharedPerTarget,
    ) -> bool:
        """Remove shared target state and cancel its running tasks"""
        if cls._target_to_data_caches.get(target) is not shared:
            return False

        cls._target_to_data_caches.pop(target, None)

        if shared.update_task is not None and not shared.update_task.done():
            shared.update_task.cancel()

        return True

    @classmethod
    def keep_alive_for_target(cls, target: str):
        """Signal a data access, rendering :code:`timeout_interval` to reset for this target"""

        shared = cls._target_to_data_caches.get(target)
        if shared is None:
            rg_logger.warning("attempted to keep alive an already deleted target: %s", target)
            return

        shared.keep_alive()

    @classmethod
    async def refresh(cls) -> None:
        """Run pending refresh schedulers and clean up timed-out targets"""
        schedulers: list[AsyncScheduler] = []

        for target, shared_target_data in list(cls._target_to_data_caches.items()):
            if shared_target_data.timed_out:
                update_task = shared_target_data.update_task

                if update_task is not None and not update_task.done():
                    continue

                rg_logger.debug(
                    "target has timed out and will be cleaned up: %s",
                    target,
                )

                if not cls._discard_target(target, shared_target_data):
                    continue

                for callback in shared_target_data.cleanup_callbacks:
                    callback["function"](*callback["args"], **callback["kwargs"])

                continue

            if shared_target_data.scheduler:
                schedulers.append(shared_target_data.scheduler)

        if schedulers:
            await asyncio.gather(*(scheduler.run_pending() for scheduler in schedulers))

    @classmethod
    def reset(cls, cleanup: bool = False):
        """Wipe the cache and optionally run cleanup callbacks"""
        for target, shared_target_data in list(cls._target_to_data_caches.items()):
            if not cls._discard_target(target, shared_target_data):
                continue

            if cleanup:
                for callback in shared_target_data.cleanup_callbacks:
                    callback["function"](
                        *callback["args"],
                        **callback["kwargs"],
                    )


@define(kw_only=True)
class FileGetter(Getter):
    """Get files (and only files) from a filesystem.

    Matching string examples:

    * :code:`/yourpath/yourfile.extension`
    * :code:`file://yourpath/yourfile.extension`
    """

    async def _get_raw(self) -> tuple[bytes, ContentType | None]:
        """Open file and return its binary content and detected content type"""
        path = Path(self.target)
        raw_content = path.read_bytes()

        match path.suffix:
            case ".txt":
                return raw_content, "text/plain"
            case ".json":
                return raw_content, "application/json"
            case ".yml":
                return raw_content, "application/yaml"
            case _:
                return raw_content, None


@define(kw_only=True)
class HttpGetter(RefreshableGetter):
    """Get files from an api or simple web server.

     Matching string examples:

     * Simple http target: :code:`http://your.target/file.yml`
     * Simple https target: :code:`https://your.target/file.json`

    .. security-best-practice::
       :title: HttpGetter
       :location: any http resource
       :suggested-value: MTLSCredential or OAuth2PasswordFlowCredentials

       If recourses are loaded via HttpGetters it is recommended to

       - use a credential file to securely manage authentication
       - use preferably the :code:`MTLSCredentials` or :code:`OAuth2PasswordFlowCredentials` (with
         client-auth)
       - use always HTTPS connections as HTTPS is not enforced by logprep
       - consider that the HttpGetter does not support pagination. If the resource is provided by
         an endpoint with pagination it could lead to a loss of data.

    .. automodule:: logprep.util.credentials
        :no-index:

    Refreshing, Timeouts and Default Values
    ---------------------------------------

    Settings per target are read from the YAML or JSON file in :code:`LOGPREP_GETTER_CONFIG`.
    They only apply to http(s) targets.
    The file is loaded once at startup.
    Invalid values or unknown keys stop Logprep with a configuration error.

    .. code-block:: yaml

        https://your.target/file.yml:
          refresh_interval: 300
        your.target/lists/*:
          timeout_interval: 600
          default_return_value: "[]"

    * :code:`refresh_interval`: seconds between refreshes, :code:`0` (default) disables them
    * :code:`timeout_interval`: seconds after the last access until the cached content is
      discarded, default :code:`60`
    * :code:`default_return_value`: content returned if the target cannot be fetched

    Targets are given with or without :code:`http://` or :code:`https://`.
    A trailing :code:`*` matches all targets with that prefix.
    Exact matches take precedence over such prefixes.
    Environment variables like :code:`${LOGPREP_TOKEN}` are substituted as in other config files.
    """

    # Intentionally shared across HttpGetter instances to reuse credentials per domain.
    _credentials_registry: ClassVar[dict[str, Credentials]] = {}  # shared

    _headers: dict = field(validator=validators.instance_of(dict), factory=dict)

    def __attrs_post_init__(self) -> None:
        self._headers |= {"User-Agent": f"Logprep version {version('logprep')}"}
        if "@" in (split_uri(self.uri).authority or ""):
            raise NotImplementedError(
                "Basic auth credentials via commandline are not supported."
                "Please use the credential file in connection with the "
                f"environment variable '{ENV_NAME_LOGPREP_CREDENTIALS_FILE}' to authenticate."
            )
        super().__attrs_post_init__()

    @property
    def credentials(self) -> Credentials:
        """Get credentials for target from environment variable"""
        creds = None
        if ENV_NAME_LOGPREP_CREDENTIALS_FILE in ENV_VARS:
            creds = CredentialsFactory.from_target(self.uri)
        return creds if creds else Credentials()

    def _get_credentials(self) -> Credentials:
        """Get credentials for the current target"""
        domain = urlparse(self.uri).netloc
        scheme = urlparse(self.uri).scheme
        domain_uri = f"{scheme}://{domain}"
        if domain_uri not in self._credentials_registry:
            self._credentials_registry.update({domain_uri: self.credentials})
        return self._credentials_registry[domain_uri]

    async def _get_aiohttp_session(self) -> aiohttp.ClientSession:
        """Get the shared aiohttp session for the current target"""
        credentials = self._get_credentials()
        return await credentials.get_aiohttp_session()

    def _get_retry_config(self) -> Retry:
        """Get the retry configuration for the current target"""
        credentials = self._get_credentials()
        return credentials.get_retry_config()

    async def _get_from_target(
        self,
    ) -> tuple[bytes | None, ContentType | None, bool]:
        content, content_type, status = await self._do_request()
        return content, content_type, status != 304

    async def _do_request(self) -> tuple[bytes, ContentType | None, int]:
        """Get the content from a http server via a URI"""
        if self.hash:
            self._headers.update({"If-None-Match": self.hash})

        try:
            session = await self._get_aiohttp_session()
        except (aiohttp.ClientError, TimeoutError, TlsConfigurationError) as error:
            raise RefreshableGetterError.from_error(self.uri, error) from error

        retry_config = self._get_retry_config()
        max_retries = retry_config.total if isinstance(retry_config.total, int) else 0

        for attempt in range(max_retries + 1):
            try:
                async with session.get(
                    url=self.uri,
                    allow_redirects=True,
                    headers=self._headers,
                    timeout=aiohttp.ClientTimeout(5),
                ) as response:
                    if retry_config.is_retry(
                        method="GET",
                        status_code=response.status,
                    ):
                        if attempt < max_retries:
                            continue

                    try:
                        response.raise_for_status()
                    except aiohttp.ClientResponseError as error:
                        self._handle_http_error(error)

                    content = await response.read()
                    content_type_header = response.headers.get("Content-Type")
                    content_type = (
                        content_type_header.split(";", 1)[0].strip()
                        if content_type_header
                        else None
                    )

                    logger.debug(
                        "querying %s with etag=%s yielded status=%d",
                        self.uri,
                        self.hash,
                        response.status,
                    )

                    if "etag" in response.headers:
                        self.hash = response.headers["etag"]

                    return content, content_type, response.status

            except aiohttp.ClientConnectorCertificateError as error:
                raise RefreshableGetterError.from_error(self.uri, error) from error
            except (
                aiohttp.ClientConnectionError,
                aiohttp.ClientPayloadError,
                asyncio.TimeoutError,
            ) as error:
                if attempt < max_retries:
                    continue
                raise RefreshableGetterError.from_error(self.uri, error) from error
            except aiohttp.ClientError as error:
                raise RefreshableGetterError.from_error(self.uri, error) from error

        raise RuntimeError("Unexpected retry state")

    def _handle_http_error(self, error: aiohttp.ClientResponseError) -> None:
        if error.status != 401:
            raise RefreshableGetterError.from_error(self.uri, error) from error
        if ENV_VARS.get(ENV_NAME_LOGPREP_CREDENTIALS_FILE):
            raise RefreshableGetterError.from_error(self.uri, error) from error
        raise CredentialsEnvNotFoundError(
            (
                "Credentials file not found. Please set the environment variable "
                f"'{ENV_NAME_LOGPREP_CREDENTIALS_FILE}'"
            )
        ) from error


async def refresh_getters():
    """Refreshes all refreshable getters"""
    await RefreshableGetter.refresh()
