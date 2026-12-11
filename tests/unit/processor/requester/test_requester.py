# pylint: disable=missing-docstring
# pyling: disable=redefined-outer-name
# pylint: disable=no-member

import re
from copy import deepcopy

import pytest
import responses
from requests import ConnectTimeout, HTTPError

from tests.unit.processor.base import BaseProcessorTestCase
from tests.utils import Endpoint, ProcessorTestCase

test_cases = [
    ProcessorTestCase(
        id="simple request",
        rule={"filter": "message", "requester": {"url": "http://mock-mock", "method": "GET"}},
        event={"message": "the message"},
        expected={"message": "the message"},
        context=[Endpoint(url="http://mock-mock")],
    ),
    ProcessorTestCase(
        id="request with url from field",
        rule={"filter": "message", "requester": {"url": "${url}", "method": "GET"}},
        event={"message": "the message", "url": "http://mock-mock"},
        expected={"message": "the message", "url": "http://mock-mock"},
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
        id="post request with templated data",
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

failure_test_cases = [
    pytest.param(
        {"filter": "message", "requester": {"url": "http://failure_mock", "method": "GET"}},
        {"message": "the message"},
        {"message": "the message", "tags": ["_requester_failure"]},
        {
            "method": "GET",
            "url": "http://failure_mock",
            "body": HTTPError("404"),
            "content_type": "text/plain",
            "status": 404,
        },
        ".*ProcessingWarning.*",
        id="handles HTTPError",
    ),
    pytest.param(
        {
            "filter": "message",
            "requester": {"url": "http://failure_mock", "method": "GET", "timeout": 0.2},
        },
        {"message": "the message"},
        {"message": "the message", "tags": ["_requester_failure"]},
        {
            "method": "GET",
            "url": "http://failure_mock",
            "body": ConnectTimeout(),
            "content_type": "text/plain",
            "status": 200,
        },
        ".*ProcessingWarning.*",
        id="timout error",
    ),
    pytest.param(
        {
            "filter": "message",
            "requester": {
                "url": "http://failure_mock",
                "method": "GET",
                "target_field": "result",
            },
        },
        {"message": "the message", "result": "preexisting"},
        {"message": "the message", "result": "preexisting", "tags": ["_requester_failure"]},
        {
            "method": "GET",
            "url": "http://failure_mock",
            "body": "the body",
            "content_type": "text/plain",
            "status": 200,
        },
        ".*FieldExistsWarning.*",
        id="does not overwrite if not permitted",
    ),
    pytest.param(
        {
            "filter": "message",
            "requester": {"url": "http://${missingfield}", "method": "GET"},
        },
        {"message": "the message"},
        {"message": "the message", "tags": ["_requester_missing_field_warning"]},
        {},
        ".*ProcessingWarning.*",
        id="errors on missing fields",
    ),
]  # testcase, rule, event, expected, mock, error_message


class TestRequester(BaseProcessorTestCase):
    CONFIG: dict = {
        "type": "requester",
        "rules": ["tests/testdata/unit/requester/rules"],
    }

    @pytest.mark.parametrize("testcase", test_cases, ids=lambda c: c.id)
    def test_testcases(self, testcase, provision_context):
        provision_context(testcase.context)
        self._load_rule(testcase.rule)
        event = deepcopy(testcase.event)
        result = self.object.process(event)
        assert not result.errors
        assert event == testcase.expected

    @responses.activate
    @pytest.mark.parametrize(
        "rule, event, expected, response_kwargs, error_message", failure_test_cases
    )
    def test_requester_testcases_failure_handling(
        self, rule, event, expected, response_kwargs, error_message
    ):
        if response_kwargs:
            responses.add(responses.Response(**response_kwargs))
        self._load_rule(rule)
        result = self.object.process(event)
        assert len(result.warnings) == 1
        assert re.match(error_message, str(result.warnings[0]))
        assert event == expected
