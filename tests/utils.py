# pylint: disable=missing-module-docstring
# pylint: disable=missing-class-docstring
# pylint: disable=missing-function-docstring

import contextlib
import inspect
import json
import re
from collections.abc import Generator, Sequence
from copy import deepcopy
from typing import Any, Literal, TypeAlias
from unittest import mock

import aiointercept
import pytest
from _pytest.mark.structures import ParameterSet
from attrs import define, field

from logprep.util.environ import _ENV_SNAPSHOT
from logprep.util.helper import MISSING, FieldValue, JsonObject, Missing

BaseURL: str = "http://localhost"
BaseIP: str = "http://fdh"


@define(kw_only=True)
class Response:
    status: int = 200
    reason: str | None = None
    body: str | bytes | None = None
    json: FieldValue | Missing = MISSING
    content_type: str | None = None
    headers: dict[str, str] | None = None
    expected_request_body: str | None = None
    expected_request_json: FieldValue | Missing = MISSING

    def get_body(self) -> str | bytes | None:
        if self.json is not MISSING:
            return json.dumps(self.json)
        return self.body or ""

    def get_content_type(self) -> str:
        if self.content_type is not None:
            return self.content_type
        if self.json is not MISSING:
            return "application/json"
        return "text/plain"

    def get_header(self) -> dict[str, str]:
        headers = {} if not self.headers else self.headers.copy()
        if self.content_type is not None:
            headers["Content-Type"] = self.get_content_type()
        return headers


@define(kw_only=True)
class Endpoint(Response):
    url: str | None = None
    url_pattern: str | re.Pattern[str] | None = None
    method: Literal["HEAD", "GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"] = "GET"
    responses: Sequence[Response] | None = None
    repeat: int | None = True
    call_count: int = 0

    def get_url(self) -> str | re.Pattern[str]:
        if self.url_pattern is not None:
            if isinstance(self.url_pattern, str):
                return re.compile(self.url_pattern)
            return self.url_pattern
        if self.url is None:
            return re.compile(r"https?:.*")
        return self.url


class EndpointRuntimeEvaluator:
    def __init__(self, endpoint: Endpoint, repeat_count: int = 0):
        self.endpoint = endpoint
        self.repeat_count = repeat_count
        self._repetitions = 0
        self._request_iterator = self._get_request_iterator()

    def _advance_response(self, url: str) -> Response:
        self.endpoint.call_count += 1
        if self._request_iterator is None:
            self._request_iterator = self._get_request_iterator()
        try:
            response = next(self._request_iterator)
        except StopIteration:
            if self._repetitions < self.repeat_count:
                self._repetitions += 1
                self._request_iterator = self._get_request_iterator()
                response = next(self._request_iterator)
            else:
                raise AssertionError(f"Unexpected call to url {url!r}.")
        return response

    def _get_request_iterator(self) -> Generator[Response]:
        if self.endpoint.responses is None:
            if isinstance(self.endpoint.repeat, int):
                yield from [self.endpoint] * self.endpoint.repeat
            else:
                yield self.endpoint
        else:
            for res in self.endpoint.responses:
                yield res

    def aiohttp_callback(
        self, url: str, json: FieldValue = None, **_kwargs: Any
    ) -> aiointercept.CallbackResult:
        response = self._advance_response(url)
        if response.expected_request_json is not MISSING and json != response.expected_request_json:
            raise AssertionError(
                f"On call to url {url!r} a json request body mismatch:\n"
                f"Expected:\n{response.expected_request_json!r}\n"
                f"Result:\n{json}"
            )
        return aiointercept.CallbackResult(
            status=response.status,
            reason=response.reason,
            body=response.get_body() or "",
            headers=response.get_header(),
            content_type=response.get_content_type(),
        )

    def responses_callback(self, request: Any) -> Any:
        response = self._advance_response(request.url)
        if (
            response.expected_request_json is not MISSING
            and json.loads(request.body) != response.expected_request_json
        ):
            raise AssertionError(
                f"On call to url {request.url!r} a json request body mismatch:\n"
                f"Expected:\n{response.expected_request_json!r}\n"
                f"Result:\n{request.body}"
            )
        return response.status, response.get_header(), response.get_body()


@define(kw_only=True, slots=True)
class File:
    """Mocks a file by providing either a json-body from code or a path to copy a file from"""

    path: str = ""
    source_path: str | None = None
    body: str | bytes | None = None
    json: FieldValue | Missing = MISSING

    def __post_init__(self):
        has_source = self.source_path is not None
        has_body = self.body is not None
        if has_source == has_body:
            if self.source_path is None and self.body is None:
                raise TypeError("Value needed for at least one: source_path, body")

            raise ValueError("Setting both source and body is not allowed.")


Context: TypeAlias = list[Endpoint | File]


@define(kw_only=True, slots=True, frozen=True)
class ProcessorTestCase:
    id: str
    rule: dict[str, Any]
    event: JsonObject
    expected: Any
    expected_extras: list[tuple[JsonObject, list[tuple[str, str]]]] = field(factory=list)
    context: Context | None = None

    def case_to_param(self) -> ParameterSet:
        """Export a ProcessorTestCase as a Pytest-ParameterSet.
        Uses a deepcopy to avoid problems with in-place changes on event.
        """
        return pytest.param(deepcopy(self), id=self.id)


@define(kw_only=True, slots=True, frozen=True)
class ProcessorFailureTestCase(ProcessorTestCase):
    error_message: str


class _MockEnv(contextlib.ContextDecorator, contextlib.AsyncContextDecorator):
    """Context manager and decorator returned by :code:`mock_env`."""

    def __init__(self, env_dict):
        self._env_dict = env_dict
        self._original = None
        self._environ_patch = None

    def _recreate_cm(self):
        return type(self)(self._env_dict)

    def __enter__(self):
        self._original = dict(_ENV_SNAPSHOT)
        _ENV_SNAPSHOT.clear()
        _ENV_SNAPSHOT.update(self._env_dict)
        self._environ_patch = mock.patch("os.environ", self._env_dict)
        self._environ_patch.start()
        return _ENV_SNAPSHOT

    def __exit__(self, *exc_info):
        self._environ_patch.stop()
        _ENV_SNAPSHOT.clear()
        _ENV_SNAPSHOT.update(self._original)
        return False

    async def __aenter__(self):
        return self.__enter__()

    async def __aexit__(self, *exc_info):
        return self.__exit__(*exc_info)

    def __call__(self, func):
        if inspect.iscoroutinefunction(func):
            return contextlib.AsyncContextDecorator.__call__(self, func)
        return contextlib.ContextDecorator.__call__(self, func)


def mock_env(env_dict: dict) -> _MockEnv:
    """
    Mock helper to update the env snapshot.
    Supports sync / async and decorator / context manager use cases.

    Usage:
        @mock_env({"PYTEST_TEST_TOKEN": "mytoken"})
        def test_something():
            ...

        @mock_env({"PYTEST_TEST_TOKEN": "mytoken"})
        async def test_something_async():
            ...

        def test_something_else():
            with mock_env({"PYTEST_TEST_TOKEN": "mytoken"}):
                ...
    """
    return _MockEnv(env_dict)
