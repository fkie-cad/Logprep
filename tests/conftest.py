# pylint: disable=protected-access
# pylint: disable=broad-exception-caught
# pylint: disable=missing-function-docstring
# pylint: disable=missing-class-docstring
# pylint: disable=broad-exception-caught
# pylint: disable=invalid-name
# pylint: disable=redefined-outer-name
# pylint: disable=too-many-branches
# pylint: disable=too-many-statements
# pylint: disable=unused-import
# pylint: disable=unused-argument

"""Global configuration and fixtures for all pytest-based tests"""

import contextlib
import functools
import gc
import inspect
import json
import re
import shutil
import time
from collections.abc import Iterable, Sequence
from copy import deepcopy
from multiprocessing import active_children, set_start_method
from pathlib import Path
from typing import Any, AsyncGenerator, Callable
from unittest import mock

import pytest
import responses
from _pytest.mark.structures import ParameterSet
from aiointercept import aiointercept
from prometheus_client import REGISTRY

from logprep.ng.util.getter import HttpGetter as NGHttpGetter
from logprep.ng.util.getter import RefreshableGetter as NGRefreshableGetter
from logprep.registry import Registry
from logprep.util.defaults import ENV_NAME_LOGPREP_GETTER_CONFIG
from logprep.util.environ import _ENV_SNAPSHOT
from logprep.util.getter import RefreshableGetter
from logprep.util.getter_config import GetterConfig
from logprep.util.helper import MISSING
from tests.benchmark import Benchmark, BenchmarkSettings
from tests.unit.ng.processor.base import (
    BaseProcessorTestCase as NgBaseProcessorTestCase,
)
from tests.unit.processor.base import BaseProcessorTestCase
from tests.utils import Endpoint, EndpointRuntimeEvaluator, File, ProcessorTestCase


@pytest.fixture(autouse=True)
def remove_interfering_env_variables(monkeypatch):
    """Remove environment variables which might interfere with tests"""
    monkeypatch.delenv("LOGPREP_GETTER_CONFIG", raising=False)
    monkeypatch.delenv(ENV_NAME_LOGPREP_GETTER_CONFIG, raising=False)
    monkeypatch.delenv("PROMETHEUS_MULTIPROC_DIR", raising=False)
    monkeypatch.delenv("prometheus_multiproc_dir", raising=False)


@pytest.fixture(autouse=True)
def clear_prometheus_registry():
    """Clear Prometheus registry before each test to prevent state pollution"""
    collectors = list(REGISTRY._collector_to_names.keys())  # pylint: disable=protected-access
    for collector in collectors:
        try:
            REGISTRY.unregister(collector)
        except Exception:
            pass
    yield


@pytest.fixture(autouse=True)
async def clear_getter_cache():
    """Load an empty getter config, clear getter caches and close shared HTTP sessions."""
    GetterConfig.load(None)
    RefreshableGetter.reset()
    NGRefreshableGetter.reset()

    yield

    NGRefreshableGetter.reset()
    NGHttpGetter._credentials_registry.clear()  # pylint: disable=protected-access
    GetterConfig.reset()


def pytest_sessionstart(session):  # pylint: disable=unused-argument
    """Preload the cache on session start"""
    Registry.get_classes()  # imports non-ng modules
    Registry.set_ng_active(True)
    Registry.get_classes()  # imports non-ng modules
    Registry.set_ng_active(False)


@pytest.fixture(autouse=True, scope="session")
def configure_multiprocess_start_method():
    """Sets the start method to 'fork' for all platforms and python versions"""
    set_start_method("fork", force=True)


@pytest.fixture(autouse=True)
def run_atexit_functions_after_test():
    """Ensure cleanup functions registered through atexit are run after each test end"""
    callbacks = []
    with mock.patch(
        "atexit.register",
        lambda func, *args, **kwargs: callbacks.append(functools.partial(func, *args, **kwargs)),
    ):
        yield
    for callback in callbacks:
        callback()


@pytest.fixture(autouse=True, scope="session")
def cleanup_child_processes():
    """Kill any dangling child processes left by tests"""
    yield
    for child in active_children():
        child.terminate()
        child.join(timeout=2)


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


def to_pytest_params(
    test_cases: Iterable[ProcessorTestCase],
) -> list[ParameterSet]:
    """Convert processor test cases into pytest ParameterSets."""
    return [case.case_to_param() for case in test_cases]


@pytest.fixture
async def provision_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pytestconfig: pytest.Config,
    benchmark_settings: BenchmarkSettings,
) -> AsyncGenerator[Callable[..., None], None]:
    """Provision file and HTTP mocks for sync requests and async aiohttp clients."""
    project_root = pytestconfig.rootpath

    async with contextlib.AsyncExitStack() as stack:
        mocked_responses = stack.enter_context(
            responses.RequestsMock(assert_all_requests_are_fired=False)
        )
        mocked_aiohttp = await stack.enter_async_context(aiointercept(mock_external_urls=True))

        def _apply_provision_element(item: Any) -> bool:
            has_files = False
            if isinstance(item, list):
                for entry in item:
                    has_files |= _apply_provision_element(entry)

            elif isinstance(item, Endpoint):
                evaluator = EndpointRuntimeEvaluator(
                    item,
                    repeat_count=(
                        benchmark_settings.iteration_count if benchmark_settings.in_benchmark else 0
                    ),
                )
                mocked_aiohttp.add(
                    item.get_url(),
                    method=item.method,
                    repeat=True,
                    callback=evaluator.aiointercept_callback,
                )

                mocked_responses.add_callback(
                    method=item.method,
                    url=item.get_url(),
                    callback=evaluator.responses_callback,
                )

            elif isinstance(item, File):
                has_files = True
                file_path = tmp_path / item.path.removeprefix("file://")
                file_path.parent.mkdir(parents=True, exist_ok=True)

                if item.source_path is not None:
                    ref_path = Path(item.source_path)
                    src_path = ref_path if ref_path.is_absolute() else project_root / ref_path
                    shutil.copy(src_path, file_path)
                elif item.json is not MISSING:
                    file_path.write_text(json.dumps(item.json), encoding="utf-8")
                elif isinstance(item.body, bytes):
                    file_path.write_bytes(item.body)
                else:
                    content = item.body or ""
                    assert isinstance(content, str)
                    file_path.write_text(content)

            elif isinstance(item, dict):
                for path, spec in item.items():
                    if path.startswith(("http://", "https://")):
                        body = spec.get("body")
                        assert body is not None

                        content_type = spec.get("content_type", "application/json")
                        method = spec.get("method", "GET")
                        status = spec.get("status", 200)
                        body = json.dumps(body)

                        mocked_responses.add(
                            responses.GET,
                            path,
                            body=body,
                            content_type=content_type,
                        )

                        mocked_aiohttp.add(
                            path,
                            method=method,
                            status=status,
                            body=body,
                            content_type=content_type,
                            repeat=True,
                        )

                    else:
                        has_files = True
                        file_path = tmp_path / path.removeprefix("file://")
                        file_path.parent.mkdir(parents=True, exist_ok=True)

                        if "source" in spec:
                            ref_path = Path(spec["source"])
                            src_path = (
                                ref_path if ref_path.is_absolute() else project_root / ref_path
                            )
                            shutil.copy(src_path, file_path)
                        else:
                            file_path.write_text(json.dumps(spec["body"]), encoding="utf-8")

            return has_files

        def _provision(*args: Any) -> None:
            has_files = False
            for item in args:
                has_files |= _apply_provision_element(item)
            if has_files:
                # TODO(async-followup): unify path handling in tests
                monkeypatch.chdir(tmp_path)

        yield _provision


def normalize_test_cases(*cases: ParameterSet) -> Sequence[ParameterSet]:
    """Pad ``test_cases`` entries that omit the trailing context."""
    padded = []
    for case in cases:
        values = tuple(case.values)
        if len(values) == 3:
            values = (*case.values, {})
        padded.append(pytest.param(*values, id=case.id, marks=case.marks))
    return padded


FIELD_VALUE_TEST_CASES = [
    pytest.param(0, id="int_0_falsy"),
    pytest.param(42, id="int_positive"),
    pytest.param(-1, id="int_negative_1"),
    pytest.param(-42, id="int_negative"),
    pytest.param(0.0, id="float_0.0_falsy"),
    pytest.param(42.1337, id="float_positive"),
    pytest.param(-42.1337, id="float_negative"),
    pytest.param(True, id="bool_true"),
    pytest.param(False, id="bool_false"),
    pytest.param([], id="list_empty_falsy"),
    pytest.param([1, 2, "string", 0.5, [1, 2, 3], {"key": "value"}], id="list_mixed_types"),
    pytest.param({}, id="dict_empty_falsy"),
    pytest.param({"key": "value"}, id="dict_simple"),
    pytest.param(
        {"key": {"str": "value", "int": 0, "float": 0.1, "bool": True, "list": [1, 2]}},
        id="dict_complex",
    ),
    pytest.param(None, id="None"),
]


def _get_benchmark_key(item) -> tuple[str, str] | None:
    parent_class = item.parent.cls
    match = re.match(r".*test_testcases\[(.*)\]$", item.name)
    if (
        not match
        or not parent_class
        or not (
            issubclass(parent_class, BaseProcessorTestCase)
            or issubclass(parent_class, NgBaseProcessorTestCase)
        )
    ):
        return None
    return parent_class.CONFIG.get("type", "???"), match[1]


PROCESSOR_BENCHMARKS_FLAG = "--processor-benchmark"
BENCHMARK_OUTPUT_FLAG = "--benchmark-output"
BENCHMARK_ITERATIONS_FLAG = "--benchmark-iterations"


def pytest_addoption(parser):
    parser.addoption(
        PROCESSOR_BENCHMARKS_FLAG,
        action="store_true",
        help="Perform processor benchmark tests",
    )
    parser.addoption(
        BENCHMARK_OUTPUT_FLAG,
        action="store",
        default="benchmark.csv",
        help="Output file for processor benchmarks",
    )
    parser.addoption(
        BENCHMARK_ITERATIONS_FLAG,
        action="store",
        type=int,
        default=1000,
        help="The nuber of iterations for processor benchmarks",
    )


@pytest.fixture(scope="session")
def benchmark_settings(pytestconfig):

    return BenchmarkSettings(
        in_benchmark=pytestconfig.getoption(PROCESSOR_BENCHMARKS_FLAG),
        output_file=pytestconfig.getoption(BENCHMARK_OUTPUT_FLAG),
        iteration_count=pytestconfig.getoption(BENCHMARK_ITERATIONS_FLAG),
    )


@pytest.hookimpl()
def pytest_collection_modifyitems(session, config, items):
    if not config.getoption(PROCESSOR_BENCHMARKS_FLAG):
        return
    for item in items:
        if _get_benchmark_key(item) is None:
            item.add_marker(pytest.mark.skip)
            continue


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    if not item.session.config.getoption(PROCESSOR_BENCHMARKS_FLAG):
        return (yield)
    processor, test_id = _get_benchmark_key(item)
    test_self = item.obj.__self__
    assert isinstance(test_self, (BaseProcessorTestCase, NgBaseProcessorTestCase))
    if_async = isinstance(test_self, NgBaseProcessorTestCase)
    original_apply_rules = test_self.object._apply_rules
    iter_count = item.session.config.getoption(BENCHMARK_ITERATIONS_FLAG)

    def _apply_rules_wrapper(event, rule):
        event_copies = [deepcopy(event) for _ in range(iter_count)]
        samples_ns = []
        result_backup = deepcopy(test_self.object.result)
        result_copies = [deepcopy(test_self.object.result) for _ in range(iter_count)]
        gc.disable()
        try:
            for event_copy, result_copy in zip(event_copies, result_copies):
                test_self.object.result = result_copy
                start = time.monotonic_ns()
                original_apply_rules(event_copy, rule)
                samples_ns.append(time.monotonic_ns() - start)
        finally:
            gc.enable()

        Benchmark.add_result(processor, test_id, "legacy", samples_ns)

        # original rule needs to be modified in place
        test_self.object.result = result_backup
        original_apply_rules(event, rule)

    async def _apply_rules_wrapper_async(event, rule):
        event_copies = [deepcopy(event) for _ in range(iter_count)]
        meassures_ns = []
        gc.disable()
        try:
            for event_copy in event_copies:
                start = time.monotonic_ns()
                await original_apply_rules(event_copy, rule)
                meassures_ns.append(time.monotonic_ns() - start)
        finally:
            gc.enable()

        Benchmark.add_result(processor, test_id, "ng", meassures_ns)

        # original rule needs to be modified in place
        await original_apply_rules(event, rule)

    with mock.patch.object(
        test_self.object,
        "_apply_rules",
        _apply_rules_wrapper_async if if_async else _apply_rules_wrapper,
    ):
        res = yield

    return res


@pytest.hookimpl(tryfirst=True)
def pytest_sessionfinish(session, exitstatus):
    if not session.config.getoption(PROCESSOR_BENCHMARKS_FLAG):
        return
    output_file = session.config.getoption(BENCHMARK_OUTPUT_FLAG)
    Benchmark.write_csv_file(output_file)
