# pylint: disable=duplicate-code
# pylint: disable=protected-access
# pylint: disable=missing-docstring
# pylint: disable=too-many-lines
import json
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

import pytest
from schedule import Scheduler

from logprep.abc.processor import Processor
from logprep.processor.base.exceptions import FieldExistsWarning
from logprep.processor.generic_resolver.processor import GenericResolver
from logprep.util.defaults import ENV_NAME_LOGPREP_GETTER_CONFIG
from logprep.util.getter import HttpGetter
from tests.conftest import FIELD_VALUE_TEST_CASES
from tests.unit.processor.base import BaseProcessorTestCase
from tests.utils import (
    Endpoint,
    File,
    ProcessorFailureTestCase,
    ProcessorTestCase,
    Response,
    mock_env,
)

EXAMPLE_URL = "http://localhost/resolve-mapping"


example_test_cases: list[ProcessorTestCase] = [
    ProcessorTestCase(
        id="resolve_list matches a regex pattern",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_list": {".*HELLO\\d": "Greeting"},
            },
        },
        event={"to_resolve": "something HELLO1"},
        expected={"to_resolve": "something HELLO1", "resolved": "Greeting"},
    ),
    ProcessorTestCase(
        id="resolve_list can resolve to a mapping value",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_list": {".*HELLO\\d": {"Greeting": "Hello"}},
            },
        },
        event={"to_resolve": "something HELLO1"},
        expected={"to_resolve": "something HELLO1", "resolved": {"Greeting": "Hello"}},
    ),
    ProcessorTestCase(
        id="no match leaves the event unchanged",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_list": {".*HELLO\\d": "Greeting"},
            },
        },
        event={"to_resolve": "something without a match"},
        expected={"to_resolve": "something without a match"},
    ),
    ProcessorTestCase(
        id="resolve a dotted source field",
        rule={
            "filter": "to.resolve",
            "generic_resolver": {
                "field_mapping": {"to.resolve": "resolved"},
                "resolve_list": {".*HELLO\\d": "Greeting"},
            },
        },
        event={"to": {"resolve": "something HELLO1"}},
        expected={"to": {"resolve": "something HELLO1"}, "resolved": "Greeting"},
    ),
    ProcessorTestCase(
        id="resolve from a file",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_from_file": {
                    "path": "resolve_mapping.yml",
                    "pattern": r"\d*(?P<mapping>[a-z]+)\d*",
                },
            },
        },
        event={"to_resolve": "ab"},
        expected={"to_resolve": "ab", "resolved": "ab_server_type"},
        context=[
            File(
                path="resolve_mapping.yml",
                body=json.dumps({"ab": "ab_server_type", "de": "de_server_type"}),
            ),
        ],
    ),
    ProcessorTestCase(
        id="resolve from a URL and content field",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_from_file": {
                    "path": EXAMPLE_URL,
                    "pattern": r"\d*(?P<mapping>[a-z]+)\d*",
                },
                "content_field": "content",
            },
        },
        event={"to_resolve": "12ab34"},
        expected={"to_resolve": "12ab34", "resolved": "ab_server_type"},
        context=[
            Endpoint(
                url=EXAMPLE_URL,
                json={"content": {"ab": "ab_server_type", "de": "de_server_type"}},
                content_type="application/json",
            ),
        ],
    ),
    ProcessorTestCase(
        id="content_field also works when the server sends text/plain",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_from_file": {
                    "path": "http://localhost/resolve-mapping-text-plain",
                    "pattern": r"\d*(?P<mapping>[a-z]+)\d*",
                },
                "content_field": "content",
            },
        },
        event={"to_resolve": "12ab34"},
        expected={"to_resolve": "12ab34", "resolved": "ab_server_type"},
        context=[
            Endpoint(
                url="http://localhost/resolve-mapping-text-plain",
                json={"content": {"ab": "ab_server_type"}},
                content_type="text/plain",
            ),
        ],
    ),
    ProcessorTestCase(
        id="resolve from an event-dynamic URL and content field",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_from_file": {
                    "path": "http://localhost/${user.id}",
                    "pattern": r"\d*(?P<mapping>[a-z]+)\d*",
                },
                "content_field": "content",
            },
        },
        event={"to_resolve": "12ab34", "user": {"id": "acme"}},
        expected={"to_resolve": "12ab34", "resolved": "ab_server_type", "user": {"id": "acme"}},
        context=[
            Endpoint(
                url="http://localhost/acme",
                json={"content": {"ab": "ab_server_type", "de": "de_server_type"}},
                content_type="application/json",
            ),
        ],
    ),
    ProcessorTestCase(
        id="resolve from a file, case-insensitive",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_from_file": {
                    "path": "resolve_mapping.yml",
                    "pattern": r"\d*(?P<mapping>[a-zA-Z]+)\d*",
                },
                "ignore_case": True,
            },
        },
        event={"to_resolve": "Ab"},
        expected={"to_resolve": "Ab", "resolved": "ab_server_type"},
        context=[
            File(
                path="resolve_mapping.yml",
                body=json.dumps({"ab": "ab_server_type", "de": "de_server_type"}),
            ),
        ],
    ),
    ProcessorTestCase(
        id="resolve a numeric source value",
        rule={
            "filter": "*",
            "generic_resolver": {
                "field_mapping": {"event.code": "event_description"},
                "resolve_list": {
                    "4624": "An account was successfully logged on.",
                    "4625": "An account failed to log on.",
                    "4634": "An account was logged off.",
                },
            },
        },
        event={"event": {"code": 4625}},
        expected={"event": {"code": 4625}, "event_description": "An account failed to log on."},
    ),
    ProcessorTestCase(
        id="resolve a mapping value from a file and merge it into the target",
        rule={
            "filter": "foo.bar",
            "generic_resolver": {
                "field_mapping": {"foo.bar": "foo"},
                "resolve_from_file": {
                    "path": "resolve_mapping_dict.yml",
                    "pattern": r"\d*(?P<mapping>[a-z]+)\d*",
                },
                "merge_with_target": True,
            },
        },
        event={"foo": {"bar": "12ab34"}},
        expected={"foo": {"bar": "12ab34", "foo": "ab"}},
        context=[
            File(
                path="resolve_mapping_dict.yml",
                body=json.dumps({"ab": {"foo": "ab"}, "de": {"foo": "de", "bar": "de"}}),
            ),
        ],
    ),
    ProcessorTestCase(
        id="resolve_from_file and resolve_list combined for different fields",
        rule={
            "filter": "to_resolve_1 AND to_resolve_2",
            "generic_resolver": {
                "field_mapping": {
                    "to_resolve_1": "resolved_1",
                    "to_resolve_2": "resolved_2",
                },
                "resolve_from_file": {
                    "path": "resolve_mapping.yml",
                    "pattern": r"\d*(?P<mapping>[a-z]+)\d*",
                },
                "resolve_list": {"fg": "fg_server_type"},
            },
        },
        event={"to_resolve_1": "ab", "to_resolve_2": "fg"},
        expected={
            "to_resolve_1": "ab",
            "to_resolve_2": "fg",
            "resolved_1": "ab_server_type",
            "resolved_2": "fg_server_type",
        },
        context=[
            File(
                path="resolve_mapping.yml",
                body=json.dumps({"ab": "ab_server_type", "de": "de_server_type"}),
            ),
        ],
    ),
    ProcessorTestCase(
        id="overwrite_target replaces an existing destination field",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_list": {"12ab34": {"baz": "test"}},
                "overwrite_target": True,
            },
        },
        event={"to_resolve": "12ab34", "resolved": "foo"},
        expected={"to_resolve": "12ab34", "resolved": {"baz": "test"}},
    ),
]


test_cases: list[ProcessorTestCase] = [
    *example_test_cases,
    ProcessorTestCase(
        id="missing source field adds a warning tag",
        rule={
            "filter": "to.other_field",
            "generic_resolver": {
                "field_mapping": {"to.resolve": "resolved"},
                "resolve_list": {".*HELLO\\d": "Greeting"},
            },
        },
        event={"to": {"other_field": "something without the source field"}},
        expected={
            "to": {"other_field": "something without the source field"},
            "tags": ["_generic_resolver_missing_field_warning"],
        },
    ),
    ProcessorTestCase(
        id="empty content_field reads the resolve mapping from the root",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_from_file": {
                    "path": EXAMPLE_URL,
                    "pattern": r"\d*(?P<mapping>[a-z]+)\d*",
                },
                "content_field": "",
            },
        },
        event={"to_resolve": "12ab34"},
        expected={"to_resolve": "12ab34", "resolved": "ab_server_type"},
        context=[
            Endpoint(
                url=EXAMPLE_URL,
                json={"ab": "ab_server_type"},
                content_type="application/json",
            ),
        ],
    ),
    ProcessorTestCase(
        id="resolve into a dotted target field",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "re.solved"},
                "resolve_list": {".*HELLO\\d": "Greeting"},
            },
        },
        event={"to_resolve": "something HELLO1"},
        expected={"to_resolve": "something HELLO1", "re": {"solved": "Greeting"}},
    ),
    ProcessorTestCase(
        id="resolve from a dotted source into a dotted target field",
        rule={
            "filter": "to.resolve",
            "generic_resolver": {
                "field_mapping": {"to.resolve": "re.solved"},
                "resolve_list": {".*HELLO\\d": "Greeting"},
            },
        },
        event={"to": {"resolve": "something HELLO1"}},
        expected={"to": {"resolve": "something HELLO1"}, "re": {"solved": "Greeting"}},
    ),
    ProcessorTestCase(
        id="only the first matching pattern is applied",
        rule={
            "filter": "to.resolve",
            "generic_resolver": {
                "field_mapping": {"to.resolve": "re.solved"},
                "resolve_list": {
                    ".*HELLO\\d": "Greeting",
                    ".*HELL.\\d": "Greeting2",
                    ".*HEL..\\d": "Greeting3",
                },
            },
        },
        event={"to": {"resolve": "something HELLO1"}},
        expected={"to": {"resolve": "something HELLO1"}, "re": {"solved": "Greeting"}},
    ),
    ProcessorTestCase(
        id="a null source value adds a warning tag",
        rule={
            "filter": "*",
            "generic_resolver": {
                "field_mapping": {"event.code": "event_description"},
                "resolve_list": {"4624": "An account was successfully logged on."},
            },
        },
        event={"event": {"code": None}},
        expected={"event": {"code": None}, "tags": ["_generic_resolver_missing_field_warning"]},
    ),
    ProcessorTestCase(
        id="no match when resolving from a file",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_from_file": {
                    "path": "resolve_mapping.yml",
                    "pattern": r"\d*(?P<mapping>[a-z]+)\d*",
                },
            },
        },
        event={"to_resolve": "not_in_list"},
        expected={"to_resolve": "not_in_list"},
        context=[
            File(
                path="resolve_mapping.yml",
                body=json.dumps({"ab": "ab_server_type", "de": "de_server_type"}),
            ),
        ],
    ),
    ProcessorTestCase(
        id="resolve_list is case-sensitive by default",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_list": {".*HELLO\\d": "Greeting"},
            },
        },
        event={"to_resolve": "something hello1"},
        expected={"to_resolve": "something hello1"},
    ),
    ProcessorTestCase(
        id="an escaped dotted field name is resolved correctly",
        rule={
            "filter": r"to\.resolve.s\\ub",
            "generic_resolver": {
                "field_mapping": {r"to\.resolve.s\\ub": "resolved"},
                "resolve_list": {".*HELLO\\d": "Greeting"},
            },
        },
        event={"to.resolve": {"s\\ub": "something HELLO1"}},
        expected={"to.resolve": {"s\\ub": "something HELLO1"}, "resolved": "Greeting"},
    ),
    ProcessorTestCase(
        id="resolve_from_file is case-sensitive by default",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_from_file": {
                    "path": "resolve_mapping.yml",
                    "pattern": r"\d*(?P<mapping>[a-zA-Z]+)\d*",
                },
            },
        },
        event={"to_resolve": "Ab"},
        expected={"to_resolve": "Ab"},
        context=[
            File(
                path="resolve_mapping.yml",
                body=json.dumps({"ab": "ab_server_type", "de": "de_server_type"}),
            ),
        ],
    ),
    ProcessorTestCase(
        id="merge_with_target wraps a new resolved value in a list",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_from_file": {
                    "path": "resolve_mapping.yml",
                    "pattern": r"\d*(?P<mapping>[a-z]+)\d*",
                },
                "merge_with_target": True,
            },
        },
        event={"to_resolve": "12ab34"},
        expected={"to_resolve": "12ab34", "resolved": ["ab_server_type"]},
        context=[
            File(
                path="resolve_mapping.yml",
                body=json.dumps({"ab": "ab_server_type", "de": "de_server_type"}),
            ),
        ],
    ),
    ProcessorTestCase(
        id="merge_with_target appends a new resolved value to an existing list",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_from_file": {
                    "path": "resolve_mapping.yml",
                    "pattern": r"\d*(?P<mapping>[a-z]+)\d*",
                },
                "merge_with_target": True,
            },
        },
        event={"to_resolve": "12ab34", "resolved": ["aa_server_type"]},
        expected={"to_resolve": "12ab34", "resolved": ["aa_server_type", "ab_server_type"]},
        context=[
            File(
                path="resolve_mapping.yml",
                body=json.dumps({"ab": "ab_server_type", "de": "de_server_type"}),
            ),
        ],
    ),
    ProcessorTestCase(
        id="merge_with_target merges a resolved mapping into an existing dict",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"resolved.foo": "resolved"},
                "resolve_list": {"bar": {"baz": "test"}},
                "merge_with_target": True,
            },
        },
        event={"to_resolve": "12ab34", "resolved": {"foo": "bar"}},
        expected={"to_resolve": "12ab34", "resolved": {"foo": "bar", "baz": "test"}},
    ),
    ProcessorTestCase(
        id="an existing destination field without overwrite_target causes a failure tag",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_list": {"12ab34": {"baz": "test"}},
            },
        },
        event={"to_resolve": "12ab34", "resolved": "foo"},
        expected={
            "to_resolve": "12ab34",
            "resolved": "foo",
            "tags": ["_generic_resolver_failure"],
        },
    ),
    ProcessorTestCase(
        id="a dotted source field without a match is left untouched",
        rule={
            "filter": "to.resolve",
            "generic_resolver": {
                "field_mapping": {"to.resolve": "resolved"},
                "resolve_list": {".*HELLO\\d": "Greeting"},
            },
        },
        event={"to": {"resolve": "something no"}},
        expected={"to": {"resolve": "something no"}},
    ),
    ProcessorTestCase(
        id="a dotted destination field without a match is left untouched",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "re.solved"},
                "resolve_list": {".*HELLO\\d": "Greeting"},
            },
        },
        event={"to_resolve": "something no"},
        expected={"to_resolve": "something no"},
    ),
    ProcessorTestCase(
        id="ignore_case still matches the original case in resolve_list",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_list": {".*HELLO\\d": "Greeting"},
                "ignore_case": True,
            },
        },
        event={"to_resolve": "something HELLO1"},
        expected={"to_resolve": "something HELLO1", "resolved": "Greeting"},
    ),
    ProcessorTestCase(
        id="ignore_case matches a different case in resolve_list",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_list": {".*HELLO\\d": "Greeting"},
                "ignore_case": True,
            },
        },
        event={"to_resolve": "something hello1"},
        expected={"to_resolve": "something hello1", "resolved": "Greeting"},
    ),
    ProcessorTestCase(
        id="the first of several independent resolve_list patterns can match",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_list": {".*HELLO\\d": "Greeting", ".*BYE\\d": "Farewell"},
            },
        },
        event={"to_resolve": "something HELLO1"},
        expected={"to_resolve": "something HELLO1", "resolved": "Greeting"},
    ),
    ProcessorTestCase(
        id="the second of several independent resolve_list patterns can match",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_list": {".*HELLO\\d": "Greeting", ".*BYE\\d": "Farewell"},
            },
        },
        event={"to_resolve": "something BYE1"},
        expected={"to_resolve": "something BYE1", "resolved": "Farewell"},
    ),
    ProcessorTestCase(
        id="content_field defaults to the mapping root when omitted",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_from_file": {
                    "path": "resolve.json",
                    "pattern": r"\d*(?P<mapping>[a-z]+)\d*",
                },
            },
        },
        event={"to_resolve": "12ab34"},
        expected={"to_resolve": "12ab34", "resolved": "ab_server_type"},
        context=[
            File(path="resolve.json", body=json.dumps({"ab": "ab_server_type"})),
        ],
    ),
    ProcessorTestCase(
        id="content_field works regardless of the file's suffix",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_from_file": {
                    "path": "resolve.txt",
                    "pattern": r"\d*(?P<mapping>[a-z]+)\d*",
                },
                "content_field": "content",
            },
        },
        event={"to_resolve": "12ab34"},
        expected={"to_resolve": "12ab34", "resolved": "ab_server_type"},
        context=[
            File(path="resolve.txt", body=json.dumps({"content": {"ab": "ab_server_type"}})),
        ],
    ),
    ProcessorTestCase(
        id="content_field selects among multiple sibling keys",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_from_file": {
                    "path": "resolve.json",
                    "pattern": r"\d*(?P<mapping>[a-z]+)\d*",
                },
                "content_field": "b",
            },
        },
        event={"to_resolve": "12ab34"},
        expected={"to_resolve": "12ab34", "resolved": "from_b"},
        context=[
            File(
                path="resolve.json",
                body=json.dumps({"a": {"ab": "from_a"}, "b": {"ab": "from_b"}}),
            ),
        ],
    ),
    ProcessorTestCase(
        id="content_field works together with ignore_case",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_from_file": {
                    "path": "resolve.json",
                    "pattern": r"\d*(?P<mapping>[a-z]+)\d*",
                },
                "content_field": "content",
                "ignore_case": True,
            },
        },
        event={"to_resolve": "12AB34"},
        expected={"to_resolve": "12AB34", "resolved": "ab_server_type"},
        context=[
            File(path="resolve.json", body=json.dumps({"content": {"ab": "ab_server_type"}})),
        ],
    ),
    ProcessorTestCase(
        id="content_field also accepts a list of single-key mappings",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_from_file": {
                    "path": "resolve.json",
                    "pattern": r"\d*(?P<mapping>[a-z]+)\d*",
                },
                "content_field": "content",
            },
        },
        event={"to_resolve": "12ab34"},
        expected={"to_resolve": "12ab34", "resolved": "ab_server_type"},
        context=[
            File(
                path="resolve.json",
                body=json.dumps({"content": [{"ab": "ab_server_type"}, {"de": "de_server_type"}]}),
            ),
        ],
    ),
    *[
        ProcessorTestCase(
            id=f"resolve a value from resolve_list: {case.id}",
            rule={
                "filter": "to_resolve",
                "generic_resolver": {
                    "field_mapping": {"to_resolve": "resolved"},
                    "resolve_list": {r".*HELLO\d": case.values[0]},
                },
            },
            event={"to_resolve": "something HELLO1"},
            expected={"to_resolve": "something HELLO1", "resolved": case.values[0]},
        )
        for case in FIELD_VALUE_TEST_CASES
    ],
    *[
        ProcessorTestCase(
            id=f"resolve a value from a file: {case.id}",
            rule={
                "filter": "to_resolve",
                "generic_resolver": {
                    "field_mapping": {"to_resolve": "resolved"},
                    "resolve_from_file": {
                        "path": "rule.json",
                        "pattern": r"(?P<mapping>.+)",
                    },
                },
            },
            event={"to_resolve": "abc"},
            expected={"to_resolve": "abc", "resolved": case.values[0]},
            context=[File(path="rule.json", body=json.dumps({"abc": case.values[0]}))],
        )
        for case in FIELD_VALUE_TEST_CASES
    ],
]


failure_test_cases: list[ProcessorFailureTestCase] = [
    ProcessorFailureTestCase(
        id="content_field set but content root is a list",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_from_file": {
                    "path": EXAMPLE_URL,
                    "pattern": r"\d*(?P<mapping>[a-z]+)\d*",
                },
                "content_field": "content",
            },
        },
        event={"to_resolve": "bla"},
        expected=None,
        context=[
            Endpoint(url=EXAMPLE_URL, json=["ab", "de"], content_type="application/json"),
        ],
        error_message="Expected mapping type when content_field is set",
    ),
    ProcessorFailureTestCase(
        id="content_field key absent from the loaded mapping",
        rule={
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_from_file": {
                    "path": EXAMPLE_URL,
                    "pattern": r"\d*(?P<mapping>[a-z]+)\d*",
                },
                "content_field": "missing",
            },
        },
        event={"to_resolve": "bla"},
        expected=None,
        context=[
            Endpoint(
                url=EXAMPLE_URL,
                json={"content": {"ab": "ab_server_type"}},
                content_type="application/json",
            ),
        ],
        error_message="Failed to load static resources",
    ),
    ProcessorFailureTestCase(
        id="resolve dotted source and target fields with an existing target",
        rule={
            "filter": "to.resolve",
            "generic_resolver": {
                "field_mapping": {"to.resolve": "re.solved"},
                "resolve_list": {".*HELLO\\d": "Greeting"},
            },
        },
        event={
            "to": {"resolve": "something HELLO1"},
            "re": {"solved": "I already exist!"},
        },
        expected={
            "tags": ["_generic_resolver_failure"],
            "to": {"resolve": "something HELLO1"},
            "re": {"solved": "I already exist!"},
        },
        error_message="",
        expected_error=FieldExistsWarning,
    ),
]


class TestGenericResolver(BaseProcessorTestCase):
    CONFIG: dict = {
        "type": "generic_resolver",
        "rules": ["tests/testdata/unit/generic_resolver/rules"],
        "tree_config": "tests/testdata/unit/shared_data/tree_config.json",
    }

    expected_metrics = [
        "logprep_generic_resolver_new_results",
        "logprep_generic_resolver_cached_results",
        "logprep_generic_resolver_num_cache_entries",
        "logprep_generic_resolver_cache_load",
    ]

    def test_resolve_generic_instantiates(self):
        config = deepcopy(self.CONFIG)
        config["rules"] = [
            {
                "filter": "anything",
                "generic_resolver": {"field_mapping": {}},
            },
        ]
        processor = self._create_test_instance(config={"generic_resolver": config})
        assert isinstance(processor, GenericResolver)

    @pytest.mark.parametrize("case", test_cases, ids=lambda c: c.id)
    def test_testcases(self, case: ProcessorTestCase, provision_context):
        config = deepcopy(self.CONFIG)
        config["rules"] = [case.rule]
        # File provisioning may change the current working directory.
        config["tree_config"] = str(Path(config["tree_config"]).resolve())
        provision_context(*(deepcopy(case.context) or []))
        processor = self._create_test_instance(config={"generic_resolver": config})
        assert isinstance(processor, Processor)
        processor.setup()

        event = deepcopy(case.event)
        processor.process(event)
        assert event == case.expected

    @pytest.mark.parametrize("case", failure_test_cases, ids=lambda c: c.id)
    def test_failure_testcases(self, case: ProcessorFailureTestCase, provision_context):
        config = deepcopy(self.CONFIG)
        config["rules"] = [case.rule]
        config["tree_config"] = str(Path(config["tree_config"]).resolve())
        provision_context(*(deepcopy(case.context) or []))
        processor = self._create_test_instance(config={"generic_resolver": config})
        assert isinstance(processor, Processor)
        processor.setup()

        event = deepcopy(case.event)
        result = processor.process(event)
        assert len(result.warnings) == 1
        if case.expected_error is not None:
            assert isinstance(result.warnings[0], case.expected_error)
        if case.error_message:
            assert case.error_message in str(result.warnings[0])
        if case.expected is not None:
            assert event == case.expected

    def test_resolve_dotted_field_no_conflict_match_from_file_and_list_has_conflict(
        self,
    ):
        config = deepcopy(self.CONFIG)
        config["rules"] = [
            {
                "filter": "to_resolve",
                "generic_resolver": {
                    "field_mapping": {"to_resolve": "resolved"},
                    "resolve_from_file": {
                        "path": "tests/testdata/unit/generic_resolver/resolve_mapping.yml",
                        "pattern": r"\d*(?P<mapping>[a-z]+)\d*",
                    },
                    "merge_with_target": True,
                },
            },
        ]
        processor = self._create_test_instance(config={"generic_resolver": config})

        expected = {"to_resolve": "12ab34", "resolved": ["ab_server_type"]}

        document = {"to_resolve": "12ab34"}
        processor.setup()
        processor.process(document)
        processor.process(document)

        assert document == expected

    def test_resolve_dotted_field_no_conflict_match_from_file_and_list_has_conflict_and_diff_inputs(
        self,
    ):
        config = deepcopy(self.CONFIG)
        config["rules"] = [
            {
                "filter": "to_resolve",
                "generic_resolver": {
                    "field_mapping": {
                        "to_resolve": "resolved",
                        "other_to_resolve": "resolved",
                    },
                    "resolve_from_file": {
                        "path": "tests/testdata/unit/generic_resolver/resolve_mapping.yml",
                        "pattern": r"\d*(?P<mapping>[a-z]+)\d*",
                    },
                    "merge_with_target": True,
                },
            },
        ]
        processor = self._create_test_instance(config={"generic_resolver": config})

        expected = {
            "to_resolve": "12ab34",
            "other_to_resolve": "00de11",
            "resolved": ["ab_server_type", "de_server_type"],
        }

        document = {"to_resolve": "12ab34", "other_to_resolve": "00de11"}
        processor.setup()
        processor.process(document)
        processor.process(document)

        assert document == expected

    def test_resolve_from_http(self, tmp_path: Path, provision_context):
        target = f"{uuid4()}.dd"
        url = f"http://{target}"

        provision_context(
            Endpoint(
                url=url,
                responses=[
                    Response(json={"ab": {"new1": "1"}}, content_type="application/json"),
                    Response(
                        json={"ab": {"new1": "1", "new2": "2"}},
                        content_type="application/json",
                    ),
                ],
            ),
        )

        getter_file_content = {url: {"refresh_interval": 10}}
        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))
        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            scheduler = HttpGetter(protocol="http", target=url).scheduler
            config = deepcopy(self.CONFIG)
            config["rules"] = [
                {
                    "filter": "to_resolve",
                    "generic_resolver": {
                        "field_mapping": {"to_resolve": "resolved"},
                        "resolve_from_file": {
                            "path": url,
                            "pattern": r"\d*(?P<mapping>[a-z]+)\d*",
                        },
                        "overwrite_target": True,
                    },
                },
            ]
            processor = self._create_test_instance(config={"generic_resolver": config})

            expected_1 = {"to_resolve": "12ab34", "resolved": {"new1": "1"}}
            expected_2 = {"to_resolve": "12ab34", "resolved": {"new1": "1", "new2": "2"}}
            document = {"to_resolve": "12ab34"}
            assert isinstance(processor, Processor)

            processor.setup()

            processor.process(document)
            assert document == expected_1

            HttpGetter.refresh()  # Try refresh, but no time to update yet
            processor.process(document)
            assert document == expected_1

            assert isinstance(scheduler, Scheduler)
            scheduler.run_all()  # Force update
            processor.process(document)
            assert document == expected_2

    def test_resolve_from_cache_with_large_enough_cache(self):
        config = deepcopy(self.CONFIG)
        config["max_cache_entries"] = 10

        event = {"to_resolve": "foo"}
        config["rules"] = [
            {
                "filter": "to_resolve",
                "generic_resolver": {
                    "field_mapping": {"to_resolve": "resolved"},
                    "resolve_list": {".+ar": "res_bar", ".+oo": "res_foo"},
                },
            },
        ]
        processor = self._create_test_instance(config={"generic_resolver": config})
        assert isinstance(processor, Processor)
        processor.setup()

        processor.process(event)

        assert processor.metrics.new_results.value == 1
        assert processor.metrics.cached_results.value == 0
        assert processor.metrics.num_cache_entries.value == 1

        processor.process(event)

        assert processor.metrics.new_results.value == 1
        assert processor.metrics.cached_results.value == 1
        assert processor.metrics.num_cache_entries.value == 1

        processor.process({"to_resolve": "bar"})

        assert processor.metrics.new_results.value == 2
        assert processor.metrics.cached_results.value == 1
        assert processor.metrics.num_cache_entries.value == 2

    def test_resolve_from_cache_with_cache_smaller_than_results(self):
        config = deepcopy(self.CONFIG)
        config["max_cache_entries"] = 1

        event = {"to_resolve": "foo"}
        config["rules"] = [
            {
                "filter": "to_resolve",
                "generic_resolver": {
                    "field_mapping": {"to_resolve": "resolved"},
                    "resolve_list": {".+ar": "res_bar", ".+oo": "res_foo"},
                },
            },
        ]
        processor = self._create_test_instance(config={"generic_resolver": config})
        assert isinstance(processor, Processor)
        processor.setup()

        processor.process(event)

        assert processor.metrics.new_results.value == 1
        assert processor.metrics.cached_results.value == 0
        assert processor.metrics.num_cache_entries.value == 1

        processor.process(event)

        assert processor.metrics.new_results.value == 1
        assert processor.metrics.cached_results.value == 1
        assert processor.metrics.num_cache_entries.value == 1

        processor.process({"to_resolve": "bar"})

        assert processor.metrics.new_results.value == 2
        assert processor.metrics.cached_results.value == 1
        assert processor.metrics.num_cache_entries.value == 1

    def test_resolve_without_cache(self):
        config = deepcopy(self.CONFIG)
        config["max_cache_entries"] = 0

        event = {"to_resolve": "foo"}
        config["rules"] = [
            {
                "filter": "to_resolve",
                "generic_resolver": {
                    "field_mapping": {"to_resolve": "resolved"},
                    "resolve_list": {".+ar": "res_bar", ".+oo": "res_foo"},
                },
            },
        ]
        processor = self._create_test_instance(config={"generic_resolver": config})
        assert isinstance(processor, Processor)
        processor.setup()

        processor.process(event)

        assert processor.metrics.new_results.value == 0
        assert processor.metrics.cached_results.value == 0
        assert processor.metrics.num_cache_entries.value == 0

        processor.process(event)

        assert processor.metrics.new_results.value == 0
        assert processor.metrics.cached_results.value == 0
        assert processor.metrics.num_cache_entries.value == 0

        processor.process({"to_resolve": "bar"})

        assert processor.metrics.new_results.value == 0
        assert processor.metrics.cached_results.value == 0
        assert processor.metrics.num_cache_entries.value == 0

    def test_resolve_from_cache_with_update_interval(self):
        config = deepcopy(self.CONFIG)
        config["cache_metrics_interval"] = 2
        config["max_cache_entries"] = 10

        event = {"to_resolve": "foo"}
        other_event = {"to_resolve": "bar"}
        config["rules"] = [
            {
                "filter": "to_resolve",
                "generic_resolver": {
                    "field_mapping": {"to_resolve": "resolved"},
                    "resolve_list": {".+ar": "res_bar", ".+oo": "res_foo"},
                },
            },
        ]
        processor = self._create_test_instance(config={"generic_resolver": config})
        assert isinstance(processor, Processor)
        processor.setup()

        processor.process(event)

        assert processor.metrics.new_results.value == 0
        assert processor.metrics.cached_results.value == 0
        assert processor.metrics.num_cache_entries.value == 0

        processor.process(event)

        assert processor.metrics.new_results.value == 1
        assert processor.metrics.cached_results.value == 1
        assert processor.metrics.num_cache_entries.value == 1

        processor.process(other_event)

        assert processor.metrics.new_results.value == 1
        assert processor.metrics.cached_results.value == 1
        assert processor.metrics.num_cache_entries.value == 1

        processor.process(other_event)

        assert processor.metrics.new_results.value == 2
        assert processor.metrics.cached_results.value == 2
        assert processor.metrics.num_cache_entries.value == 2
