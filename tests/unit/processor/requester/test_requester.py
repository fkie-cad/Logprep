# pylint: disable=missing-docstring
# pylint: disable=redefined-outer-name
# pylint: disable=no-member

import re
from copy import deepcopy

import pytest
import responses
from requests import ConnectTimeout

from logprep.abc.processor import Processor
from tests.unit.processor.base import BaseProcessorTestCase
from tests.utils import Endpoint, ProcessorFailureTestCase, ProcessorTestCase

example_test_cases: list[ProcessorTestCase] = [
    ProcessorTestCase(
        id="simple request",
        rule={"filter": "message", "requester": {"url": "http://mock-mock", "method": "GET"}},
        event={"message": "the message"},
        expected={"message": "the message"},
        context=[Endpoint(url="http://mock-mock")],
    ),
    ProcessorTestCase(
        id="request with url from different fields",
        rule={"filter": "message", "requester": {"url": "${url}/${file}", "method": "GET"}},
        event={"message": "the message", "url": "http://mock-mock", "file": "file.yml"},
        expected={"message": "the message", "url": "http://mock-mock", "file": "file.yml"},
        context=[Endpoint(url="http://mock-mock/file.yml")],
    ),
    ProcessorTestCase(
        id="post request with json",
        rule={
            "filter": "message",
            "requester": {
                "url": "http://mock-mock",
                "method": "POST",
                "json": {"the": "json value"},
            },
        },
        event={"message": "the message", "url": "http://mock-mock"},
        expected={"message": "the message", "url": "http://mock-mock"},
        context=[
            Endpoint(
                method="POST", url="http://mock-mock", expected_request_json={"the": "json value"}
            )
        ],
    ),
    ProcessorTestCase(
        id="post request with json from fields",
        rule={
            "filter": "message",
            "requester": {
                "url": "http://mock-mock",
                "method": "POST",
                "json": {"the": "${message}"},
            },
        },
        event={"message": "the message", "url": "http://mock-mock"},
        expected={"message": "the message", "url": "http://mock-mock"},
        context=[
            Endpoint(
                method="POST",
                url="http://mock-mock/",
                expected_request_json={"the": "the message"},
            )
        ],
    ),
    ProcessorTestCase(
        id="get request with auth from kwargs",
        rule={
            "filter": "message",
            "requester": {
                "url": "http://mock-mock/",
                "method": "GET",
                "auth": ["username", "password"],
            },
        },
        event={"message": "the message"},
        expected={"message": "the message"},
        context=[Endpoint(url="http://mock-mock")],
    ),
    ProcessorTestCase(
        id="parses json result to target field",
        rule={
            "filter": "message",
            "requester": {"url": "http://mock-mock/", "method": "GET", "target_field": "result"},
        },
        event={"message": "the message"},
        expected={"message": "the message", "result": {"testkey": "testresult"}},
        context=[Endpoint(url="http://mock-mock/", json={"testkey": "testresult"})],
    ),
    ProcessorTestCase(
        id="parses text result to target field",
        rule={
            "filter": "message",
            "requester": {"url": "http://mock-mock/", "method": "GET", "target_field": "result"},
        },
        event={"message": "the message"},
        expected={"message": "the message", "result": "the body"},
        context=[Endpoint(url="http://mock-mock", body="the body")],
    ),
    ProcessorTestCase(
        id="parses json result with simple target field mapping",
        rule={
            "filter": "message",
            "requester": {
                "url": "http://mock-mock/",
                "method": "GET",
                "target_field_mapping": {"key1.key2.key3": "result.custom"},
            },
        },
        event={"message": "the message"},
        expected={"message": "the message", "result": {"custom": "value"}},
        context=[
            Endpoint(
                url="http://mock-mock/",
                json={"key1": {"key2": {"key3": "value"}}},
            )
        ],
    ),
    ProcessorTestCase(
        id="parses json result with simple target field mapping and overwrite target",
        rule={
            "filter": "message",
            "requester": {
                "url": "http://mock-mock/",
                "method": "GET",
                "target_field_mapping": {"key1.key2.key3": "result.custom"},
                "overwrite_target": True,
            },
        },
        event={"message": "the message", "result": {"custom": "preexisting"}},
        expected={"message": "the message", "result": {"custom": "value"}},
        context=[
            Endpoint(
                url="http://mock-mock/",
                json={"key1": {"key2": {"key3": "value"}}},
            )
        ],
    ),
    ProcessorTestCase(
        id="deletes source fields",
        rule={
            "filter": "message",
            "requester": {
                "url": "http://${domain}/",
                "method": "GET",
                "json": {"${field1}": "the other ${field2}"},
                "target_field": "result",
                "delete_source_fields": True,
            },
        },
        event={"message": "the message", "domain": "mock-mock", "field1": "key", "field2": "value"},
        expected={"message": "the message", "result": "the body"},
        context=[Endpoint(url="http://mock-mock", body="the body")],
    ),
    ProcessorTestCase(
        id="merge response with existing dict",
        rule={
            "filter": "data",
            "requester": {
                "url": "http://localhost/",
                "method": "GET",
                "target_field": "data",
                "delete_source_fields": True,
                "merge_with_target": True,
            },
        },
        event={"data": {"existing": "data"}},
        expected={"data": {"existing": "data", "new-data": {"dict": "value"}}},
        context=[
            Endpoint(
                url="http://localhost/",
                json={"new-data": {"dict": "value"}},
            )
        ],
    ),
]

test_cases: list[ProcessorTestCase] = [
    *example_test_cases,
    ProcessorTestCase(
        id="request with url from field",
        rule={"filter": "message", "requester": {"url": "${url}", "method": "GET"}},
        event={"message": "the message", "url": "http://mock-mock"},
        expected={"message": "the message", "url": "http://mock-mock"},
        context=[Endpoint(url="http://mock-mock")],
    ),
    ProcessorTestCase(
        id="request with url from different escaped fields",
        rule={
            "filter": "message",
            "requester": {"url": "${m\\\\y\\.url}/${my\\.file}", "method": "GET"},
        },
        event={"message": "the message", "m\\y.url": "http://mock-mock", "my.file": "file.yml"},
        expected={"message": "the message", "m\\y.url": "http://mock-mock", "my.file": "file.yml"},
        context=[Endpoint(url="http://mock-mock/file.yml")],
    ),
    ProcessorTestCase(
        id="request with url from escaped fields and special characters",
        rule={
            "filter": 'value\\.nl: "\n" AND value\\.tab: "\t" AND value\\.backslash: "\\"',
            "requester": {"url": "${url}/${file}", "method": "GET"},
        },
        event={
            "value.nl": "\n",
            "value.tab": "\t",
            "value.backslash": "\\",
            "url": "http://mock-mock",
            "file": "file.yml",
        },
        expected={
            "value.nl": "\n",
            "value.tab": "\t",
            "value.backslash": "\\",
            "url": "http://mock-mock",
            "file": "file.yml",
        },
        context=[Endpoint(url="http://mock-mock/file.yml")],
    ),
    ProcessorTestCase(
        id="post request with complex json and url from dotted fields",
        rule={
            "filter": "message",
            "requester": {
                "url": "http://${message.url}",
                "method": "POST",
                "json": {"${message.key}": "${message.value}"},
            },
        },
        event={"message": {"url": "mock-mock", "key": "keyvalue", "value": "valuevalue"}},
        expected={"message": {"url": "mock-mock", "key": "keyvalue", "value": "valuevalue"}},
        context=[
            Endpoint(
                method="POST",
                url="http://mock-mock/",
                expected_request_json={"keyvalue": "valuevalue"},
            )
        ],
    ),
    ProcessorTestCase(
        id="post request with complex json and url from escaped dotted fields",
        rule={
            "filter": "message",
            "requester": {
                "url": "http://${message.action\\.url}",
                "method": "POST",
                "json": {"${message.comp\\\\lex\\.key}": "${message.complex\\.value}"},
            },
        },
        event={
            "message": {"action.url": "mock-mock", "comp\\lex.key": "key", "complex.value": "value"}
        },
        expected={
            "message": {"action.url": "mock-mock", "comp\\lex.key": "key", "complex.value": "value"}
        },
        context=[
            Endpoint(
                method="POST",
                url="http://mock-mock/",
                expected_request_json={"key": "value"},
            )
        ],
    ),
    ProcessorTestCase(
        id="get request with templated data",
        rule={
            "filter": "message",
            "requester": {
                "url": "http://mock-mock/",
                "method": "GET",
                "data": "fielddata ${message}",
            },
        },
        event={"message": "the message"},
        expected={"message": "the message"},
        context=[Endpoint(url="http://mock-mock")],
    ),
    ProcessorTestCase(
        id="use target_field and target_field_mapping at the same time, with error in target_field",
        rule={
            "filter": "message",
            "requester": {
                "url": "http://mock-mock/",
                "method": "GET",
                "target_field": "message",  # will fail as it is already present
                "target_field_mapping": {"key1.key2.key3": "result.custom"},
            },
        },
        event={"message": "the message"},
        expected={
            "message": "the message",
            "result": {"custom": "value"},
            "tags": ["_requester_failure"],
        },
        context=[
            Endpoint(
                url="http://mock-mock/",
                json={"key1": {"key2": {"key3": "value"}}},
            )
        ],
    ),
    ProcessorTestCase(
        id="parses json list result with simple target field mapping and overwrite target",
        rule={
            "filter": "message",
            "requester": {
                "url": "http://mock-mock/",
                "method": "GET",
                "target_field_mapping": {"key1.0.key2.key3": "result.custom"},
                "overwrite_target": True,
            },
        },
        event={"message": "the message", "result": {"custom": "preexisting"}},
        expected={"message": "the message", "result": {"custom": "value"}},
        context=[
            Endpoint(
                url="http://mock-mock/",
                json={"key1": [{"key2": {"key3": "value"}}]},
            )
        ],
    ),
    ProcessorTestCase(
        id="parses text result to preexisting target field",
        rule={
            "filter": "message",
            "requester": {
                "url": "http://mock-mock/",
                "method": "GET",
                "target_field": "result",
                "overwrite_target": True,
            },
        },
        event={"message": "the message", "result": "preexisting"},
        expected={"message": "the message", "result": "the body"},
        context=[
            Endpoint(
                url="http://mock-mock/",
                body="the body",
            )
        ],
    ),
]

failure_test_cases: list[ProcessorFailureTestCase] = [
    ProcessorFailureTestCase(
        id="handles HTTPError",
        rule={
            "filter": "message",
            "requester": {"url": "http://failure_mock", "method": "GET"},
        },
        event={"message": "the message"},
        expected={"message": "the message", "tags": ["_requester_failure"]},
        context=[
            Endpoint(
                method="GET",
                url="http://failure_mock",
                body="",
                content_type="text/plain",
                status=404,
            ),
        ],
        error_message=r".*ProcessingWarning.*",
    ),
    ProcessorFailureTestCase(
        id="does not overwrite if not permitted",
        rule={
            "filter": "message",
            "requester": {
                "url": "http://failure_mock",
                "method": "GET",
                "target_field": "result",
            },
        },
        event={"message": "the message", "result": "preexisting"},
        expected={
            "message": "the message",
            "result": "preexisting",
            "tags": ["_requester_failure"],
        },
        context=[
            Endpoint(
                method="GET",
                url="http://failure_mock",
                body="the body",
                content_type="text/plain",
                status=200,
            ),
        ],
        error_message=r".*FieldExistsWarning.*",
    ),
    ProcessorFailureTestCase(
        id="errors on missing fields",
        rule={
            "filter": "message",
            "requester": {"url": "http://${missingfield}", "method": "GET"},
        },
        event={"message": "the message"},
        expected={"message": "the message", "tags": ["_requester_missing_field_warning"]},
        error_message=r".*ProcessingWarning.*",
    ),
]

# Connection timeouts require client-specific exception mocking.
timeout_test_case = ProcessorFailureTestCase(
    id="timeout error",
    rule={
        "filter": "message",
        "requester": {"url": "http://failure_mock", "method": "GET", "timeout": 0.2},
    },
    event={"message": "the message"},
    expected={"message": "the message", "tags": ["_requester_failure"]},
    error_message=r".*ProcessingWarning.*",
)


class TestRequester(BaseProcessorTestCase):
    CONFIG: dict = {
        "type": "requester",
        "rules": ["tests/testdata/unit/requester/rules"],
    }

    @pytest.mark.parametrize("case", test_cases, ids=lambda c: c.id)
    def test_testcases(self, case: ProcessorTestCase, provision_context):
        case = deepcopy(case)
        provision_context(*(case.context or []))
        config = deepcopy(self.CONFIG)
        config["rules"] = [deepcopy(case.rule)]
        processor = self._create_test_instance(config={"requester": config})
        assert isinstance(processor, Processor)
        processor.setup()

        event = deepcopy(case.event)
        result = processor.process(event)
        assert not result.errors
        assert event == case.expected

    @pytest.mark.parametrize("case", failure_test_cases, ids=lambda c: c.id)
    def test_requester_testcases_failure_handling(
        self, case: ProcessorFailureTestCase, provision_context
    ):
        case = deepcopy(case)
        provision_context(*(case.context or []))
        config = deepcopy(self.CONFIG)
        config["rules"] = [deepcopy(case.rule)]
        processor = self._create_test_instance(config={"requester": config})
        assert isinstance(processor, Processor)
        processor.setup()

        event = deepcopy(case.event)
        result = processor.process(event)
        assert len(result.warnings) == 1
        assert re.match(case.error_message, str(result.warnings[0]))
        assert event == case.expected
        for endpoint in case.context or []:
            if isinstance(endpoint, Endpoint):
                assert endpoint.call_count == 1

    @responses.activate
    def test_handles_connection_timeout(self):
        case = deepcopy(timeout_test_case)
        responses.add(
            responses.Response(
                method="GET",
                url="http://failure_mock",
                body=ConnectTimeout(),
                content_type="text/plain",
                status=200,
            )
        )
        config = deepcopy(self.CONFIG)
        config["rules"] = [deepcopy(case.rule)]
        processor = self._create_test_instance(config={"requester": config})
        processor.setup()

        event = deepcopy(case.event)
        result = processor.process(event)
        assert len(result.warnings) == 1
        assert re.match(case.error_message, str(result.warnings[0]))
        assert event == case.expected
