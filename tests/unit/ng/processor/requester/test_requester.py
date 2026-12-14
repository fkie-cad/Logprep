# pylint: disable=duplicate-code
# pylint: disable=missing-docstring
# pylint: disable=protected-access
# pylint: disable=redefined-outer-name

import re
from copy import deepcopy
from typing import Any
from unittest import mock

import aiohttp
import pytest

from logprep.ng.abc.event import InputMeta, LogEvent
from logprep.ng.processor.requester.processor import Requester
from tests.unit.ng.processor.base import BaseProcessorTestCase
from tests.unit.processor.requester.test_requester import (
    failure_test_cases as non_ng_failure_test_cases,
)
from tests.unit.processor.requester.test_requester import (
    test_cases as non_ng_test_cases,
)
from tests.unit.processor.requester.test_requester import (
    timeout_test_case as non_ng_timeout_test_case,
)
from tests.utils import Endpoint, ProcessorFailureTestCase, ProcessorTestCase

test_cases: list[ProcessorTestCase] = deepcopy(non_ng_test_cases)
failure_test_cases: list[ProcessorFailureTestCase] = deepcopy(non_ng_failure_test_cases)

timeout_test_case = deepcopy(non_ng_timeout_test_case)


class TestRequester(BaseProcessorTestCase[Requester]):
    CONFIG: dict = {
        "type": "requester",
        "rules": ["tests/testdata/unit/requester/rules"],
    }

    @pytest.mark.parametrize("case", test_cases, ids=lambda c: c.id)
    async def test_testcases(self, case: ProcessorTestCase, provision_context):
        case = deepcopy(case)
        provision_context(*(case.context or []))
        event = LogEvent(case.event, original=b"", input_meta=InputMeta())

        async with self.create_and_setup_processor(
            config_patch={"rules": [case.rule]},
            override_shared=True,
        ) as processor:
            await processor.process(event)

        assert event.data == case.expected

    @pytest.mark.parametrize("case", failure_test_cases, ids=lambda c: c.id)
    async def test_requester_testcases_failure_handling(
        self, case: ProcessorFailureTestCase, provision_context
    ):
        case = deepcopy(case)
        provision_context(*(case.context or []))
        event = LogEvent(case.event, original=b"", input_meta=InputMeta())

        async with self.create_and_setup_processor(
            config_patch={"rules": [case.rule]},
            override_shared=True,
        ) as processor:
            result = await processor.process(event)

        assert len(result.warnings) == 1
        assert re.match(case.error_message, str(result.warnings[0]))
        assert event.data == case.expected
        for endpoint in case.context or []:
            if isinstance(endpoint, Endpoint):
                assert endpoint.call_count == 1

    async def test_handles_connection_timeout(self):
        case = deepcopy(timeout_test_case)
        event = LogEvent(case.event, original=b"", input_meta=InputMeta())

        async with self.create_and_setup_processor(
            config_patch={"rules": [case.rule]},
            override_shared=True,
        ) as processor:
            with mock.patch.object(
                processor._session,
                "request",
                side_effect=aiohttp.ConnectionTimeoutError(),
            ) as request_mock:
                result = await processor.process(event)

            request_mock.assert_called_once()

        assert len(result.warnings) == 1
        assert re.match(case.error_message, str(result.warnings[0]))
        assert event.data == case.expected

    async def test_has_async_io(self):
        processor = self._create_test_instance(deepcopy(self.CONFIG))
        assert processor.has_asyncio() is True

    async def test_setup_and_shutdown_http_session(self):
        instance = self._create_test_instance(deepcopy(self.CONFIG))

        assert instance._session is None

        await instance.setup()
        session = instance._session

        try:
            assert isinstance(session, aiohttp.ClientSession)
            assert session.closed is False
        finally:
            await instance.shut_down()

        assert session.closed is True
        assert instance._session is None

    def test_convert_timeout_splits_connect_and_read_timeout(self):
        kwargs = {"timeout": (2, 7)}

        Requester._convert_timeout(kwargs)

        timeout = kwargs["timeout"]

        assert isinstance(timeout, aiohttp.ClientTimeout)
        assert timeout.sock_connect == 2  # pylint: disable=no-member
        assert timeout.sock_read == 7  # pylint: disable=no-member

    def test_convert_ssl_uses_verify_path_as_ca_bundle(self):
        ssl_context = mock.Mock()

        with mock.patch(
            "logprep.ng.processor.requester.processor.ssl.create_default_context",
            return_value=ssl_context,
        ) as create_default_context:
            kwargs = {"verify": "/path/to/ca.pem"}

            Requester._convert_ssl(kwargs)

        create_default_context.assert_called_once_with(
            cafile="/path/to/ca.pem",
        )
        assert kwargs == {"ssl": ssl_context}

    def test_convert_ssl_loads_client_certificate_tuple(self):
        ssl_context = mock.Mock()

        with mock.patch(
            "logprep.ng.processor.requester.processor.ssl.create_default_context",
            return_value=ssl_context,
        ):
            kwargs = {
                "cert": (
                    "/path/to/client.pem",
                    "/path/to/client.key",
                )
            }

            Requester._convert_ssl(kwargs)

        ssl_context.load_cert_chain.assert_called_once_with(
            certfile="/path/to/client.pem",
            keyfile="/path/to/client.key",
        )
        assert kwargs == {"ssl": ssl_context}

    async def test_setup_creates_session_with_trust_env_enabled(self):
        async with self.create_and_setup_processor() as processor:
            assert processor._session is not None
            assert processor._session.trust_env is True

    async def test_setup_closes_existing_session_before_replacing_it(self):
        async with self.create_and_setup_processor() as processor:
            first_session = processor._session

            await processor.setup()

            assert first_session is not None
            assert first_session.closed is True
            assert processor._session is not first_session
