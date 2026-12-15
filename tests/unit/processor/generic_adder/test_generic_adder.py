# pylint: disable=protected-access
# pylint: disable=missing-docstring
import json
import re
from copy import deepcopy
from typing import cast

import pytest

from logprep.abc.processor import Processor
from logprep.factory_error import InvalidResourcesError
from logprep.processor.base.exceptions import ProcessingWarning
from logprep.processor.generic_adder.processor import GenericAdder
from logprep.util.getter import HttpGetter
from logprep.util.helper import JsonObject
from tests.conftest import FIELD_VALUE_TEST_CASES
from tests.unit.processor.base import BaseProcessorTestCase
from tests.utils import (
    Endpoint,
    File,
    ProcessorFailureTestCase,
    ProcessorTestCase,
    mock_env,
)

RULES_DIR_MISSING = "tests/testdata/unit/generic_adder/rules_missing"
RULES_DIR_INVALID = "tests/testdata/unit/generic_adder/rules_invalid"
RULES_DIR_FIRST_EXISTING = "tests/testdata/unit/generic_adder/rules_first_existing"

example_test_cases: list[ProcessorTestCase] = [
    ProcessorTestCase(
        id="Add from URI to target field",
        rule={
            "filter": "*",
            "generic_adder": {
                "add_from_uri": {
                    "uri": "tests/testdata/unit/generic_adder/additions_file.yml",
                    "target_field": "uri_content",
                }
            },
        },
        event={"event_id": 123},
        expected={
            "event_id": 123,
            "uri_content": {
                "some_added_field": "some value",
                "another_added_field": "another_value",
                "dotted.added.field": "yet_another_value",
            },
        },
        context=[
            File(
                path="tests/testdata/unit/generic_adder/additions_file.yml",
                body=json.dumps(
                    {
                        "some_added_field": "some value",
                        "another_added_field": "another_value",
                        "dotted.added.field": "yet_another_value",
                    },
                ),
            ),
        ],
    ),
    ProcessorTestCase(
        id="load event-specific HTTPS content from a fixed origin",
        rule={
            "filter": "*",
            "generic_adder": {
                "add_from_uri": {
                    "uri": "https://values.example/api/tenants/${tenant.id}/enrichment",
                    "target_field": "enrichment",
                }
            },
        },
        event={"tenant": {"id": "acme"}},
        expected={"tenant": {"id": "acme"}, "enrichment": {"risk": {"score": 7}}},
        context=[
            Endpoint(
                url="https://values.example/api/tenants/acme/enrichment",
                json={"risk": {"score": 7}},
                content_type="application/json",
            ),
        ],
    ),
    ProcessorTestCase(
        id="Add from rule definition",
        rule={
            "filter": "add_generic_test",
            "generic_adder": {
                "add": {
                    "some_added_field": "some value",
                    "another_added_field": "another_value",
                    "dotted.added.field": "yet_another_value",
                }
            },
            "description": "",
        },
        event={"add_generic_test": "Test", "event_id": 123},
        expected={
            "add_generic_test": "Test",
            "event_id": 123,
            "some_added_field": "some value",
            "another_added_field": "another_value",
            "dotted": {"added": {"field": "yet_another_value"}},
        },
    ),
    ProcessorTestCase(
        id="Add non-mapping URI response to dotted target field",
        rule={
            "filter": "*",
            "generic_adder": {
                "add_from_uri": {
                    "uri": "tests/testdata/unit/generic_adder/additions_list_1.yml",
                    "target_field": "enrichment.values",
                }
            },
        },
        event={},
        expected={"enrichment": {"values": ["first_uri_value"]}},
        context=[
            File(
                path="tests/testdata/unit/generic_adder/additions_list_1.yml",
                body=json.dumps(["first_uri_value"]),
            ),
        ],
    ),
    ProcessorTestCase(
        id="Merge same field from add and add_from_file",
        rule={
            "filter": "*",
            "generic_adder": {
                "add": {"shared_field": {"from_inline_add": True}},
                "add_from_file": "additions_merge_1.yml",
                "merge_with_target": True,
            },
        },
        event={},
        expected={
            "shared_field": {
                "from_inline_add": True,
                "from_first_source": True,
            }
        },
        context=[
            File(
                path="additions_merge_1.yml",
                source_path="tests/testdata/unit/generic_adder/additions_merge_1.yml",
            ),
        ],
    ),
    ProcessorTestCase(
        id="Merge lists from inline add and ordered URI sources",
        rule={
            "filter": "*",
            "generic_adder": {
                "add": {"shared_list": ["inline_value"]},
                "add_from_uri": [
                    {
                        "uri": "./test_uri_path/additions_list_1.yml",
                        "target_field": "shared_list",
                    },
                    {
                        "uri": "./test_uri_path/additions_list_2.yml",
                        "target_field": "shared_list",
                    },
                ],
                "merge_with_target": True,
            },
        },
        event={},
        expected={"shared_list": ["inline_value", "first_uri_value", "second_uri_value"]},
        context=[
            File(
                path="./test_uri_path/additions_list_1.yml",
                source_path="tests/testdata/unit/generic_adder/additions_list_1.yml",
            ),
            File(
                path="./test_uri_path/additions_list_2.yml",
                source_path="tests/testdata/unit/generic_adder/additions_list_2.yml",
            ),
        ],
    ),
    ProcessorTestCase(
        id="Add from file",
        rule={
            "filter": "add_list_generic_test",
            "generic_adder": {"add_from_file": "additions_file.yml"},
        },
        event={"add_list_generic_test": "Test", "event_id": 123},
        expected={
            "add_list_generic_test": "Test",
            "event_id": 123,
            "some_added_field": "some value",
            "another_added_field": "another_value",
            "dotted": {"added": {"field": "yet_another_value"}},
        },
        context=[
            File(
                path="additions_file.yml",
                source_path="tests/testdata/unit/generic_adder/additions_file.yml",
            ),
        ],
    ),
    ProcessorTestCase(
        id="Add from two files using only first existing file",
        rule={
            "filter": "add_first_existing_generic_test",
            "generic_adder": {
                "add_from_file": [
                    "additions_file.yml",
                    "additions_file_2.yml",
                ],
                "only_first_existing_file": True,
            },
        },
        event={"add_first_existing_generic_test": "Test", "event_id": 123},
        expected={
            "add_first_existing_generic_test": "Test",
            "event_id": 123,
            "some_added_field": "some value",
            "another_added_field": "another_value",
            "dotted": {"added": {"field": "yet_another_value"}},
        },
        context=[
            File(
                path="additions_file.yml",
                source_path="tests/testdata/unit/generic_adder/additions_file.yml",
            ),
            File(
                path="additions_file_2.yml",
                source_path="tests/testdata/unit/generic_adder/additions_file_2.yml",
            ),
        ],
    ),
    ProcessorTestCase(
        id="Add to existing with setting overwrite",
        rule={
            "filter": "add_generic_test",
            "generic_adder": {
                "add": {
                    "some_added_field": "some value",
                    "another_added_field": "another_value",
                    "dotted.added.field": "yet_another_value",
                },
                "overwrite_target": True,
            },
        },
        event={
            "add_generic_test": "Test",
            "event_id": 123,
            "some_added_field": "some_non_dict",
        },
        expected={
            "add_generic_test": "Test",
            "event_id": 123,
            "some_added_field": "some value",
            "another_added_field": "another_value",
            "dotted": {"added": {"field": "yet_another_value"}},
        },
    ),
]


test_cases: list[ProcessorTestCase] = [
    *example_test_cases,
    ProcessorTestCase(
        id="Merge same field from add and add_from_uri",
        rule={
            "filter": "*",
            "generic_adder": {
                "add": {"shared_field": {"from_inline_add": True}},
                "add_from_uri": "additions_merge_1.yml",
                "merge_with_target": True,
            },
        },
        event={},
        expected={
            "shared_field": {
                "from_inline_add": True,
                "from_first_source": True,
            }
        },
        context=[
            File(
                path="additions_merge_1.yml",
                source_path="tests/testdata/unit/generic_adder/additions_merge_1.yml",
            ),
        ],
    ),
    ProcessorTestCase(
        id="Merge same field from two add_from_file sources",
        rule={
            "filter": "*",
            "generic_adder": {
                "add_from_file": [
                    "additions_merge_1.yml",
                    "additions_merge_2.yml",
                ],
                "merge_with_target": True,
            },
        },
        event={},
        expected={
            "shared_field": {
                "from_first_source": True,
                "from_second_source": True,
            }
        },
        context=[
            File(
                path="additions_merge_1.yml",
                source_path="tests/testdata/unit/generic_adder/additions_merge_1.yml",
            ),
            File(
                path="additions_merge_2.yml",
                source_path="tests/testdata/unit/generic_adder/additions_merge_2.yml",
            ),
        ],
    ),
    ProcessorTestCase(
        id="Merge same field from two add_from_uri sources",
        rule={
            "filter": "*",
            "generic_adder": {
                "add_from_uri": [
                    "./test_uri_path/additions_merge_1.yml",
                    "./test_uri_path/additions_merge_2.yml",
                ],
                "merge_with_target": True,
            },
        },
        event={},
        expected={
            "shared_field": {
                "from_first_source": True,
                "from_second_source": True,
            }
        },
        context=[
            File(
                path="./test_uri_path/additions_merge_1.yml",
                source_path="tests/testdata/unit/generic_adder/additions_merge_1.yml",
            ),
            File(
                path="./test_uri_path/additions_merge_2.yml",
                source_path="tests/testdata/unit/generic_adder/additions_merge_2.yml",
            ),
        ],
    ),
    ProcessorTestCase(
        id="Add from file in list",
        rule={
            "filter": "add_lists_one_generic_test",
            "generic_adder": {"add_from_file": ["additions_file.yml"]},
        },
        event={"add_lists_one_generic_test": "Test", "event_id": 123},
        expected={
            "add_lists_one_generic_test": "Test",
            "event_id": 123,
            "some_added_field": "some value",
            "another_added_field": "another_value",
            "dotted": {"added": {"field": "yet_another_value"}},
        },
        context=[
            File(
                path="additions_file.yml",
                source_path="tests/testdata/unit/generic_adder/additions_file.yml",
            ),
        ],
    ),
    ProcessorTestCase(
        id="Add from two files",
        rule={
            "filter": "add_lists_two_generic_test",
            "generic_adder": {
                "add_from_file": [
                    "additions_file.yml",
                    "additions_file_2.yml",
                ]
            },
        },
        event={"add_lists_two_generic_test": "Test", "event_id": 123},
        expected={
            "add_lists_two_generic_test": "Test",
            "event_id": 123,
            "added_from_other_file": "some field from another file",
            "some_added_field": "some value",
            "another_added_field": "another_value",
            "dotted": {"added": {"field": "yet_another_value"}},
        },
        context=[
            File(
                path="additions_file.yml",
                source_path="tests/testdata/unit/generic_adder/additions_file.yml",
            ),
            File(
                path="additions_file_2.yml",
                source_path="tests/testdata/unit/generic_adder/additions_file_2.yml",
            ),
        ],
    ),
    ProcessorTestCase(
        id="Add from two files using only first existing file, but first file doesn't exist",
        rule={
            "filter": "add_first_existing_with_missing_generic_test",
            "generic_adder": {
                "add_from_file": [
                    "I_DO_NOT_EXIST",
                    "additions_file.yml",
                ],
                "only_first_existing_file": True,
            },
        },
        event={
            "add_first_existing_with_missing_generic_test": "Test",
            "event_id": 123,
        },
        expected={
            "add_first_existing_with_missing_generic_test": "Test",
            "event_id": 123,
            "some_added_field": "some value",
            "another_added_field": "another_value",
            "dotted": {"added": {"field": "yet_another_value"}},
        },
        context=[
            File(
                path="additions_file.yml",
                source_path="tests/testdata/unit/generic_adder/additions_file.yml",
            ),
        ],
    ),
    ProcessorTestCase(
        id="Add to existing dict without conflict",
        rule={
            "filter": "add_generic_test",
            "generic_adder": {
                "add": {
                    "some_added_field": "some value",
                    "another_added_field": "another_value",
                    "dotted.added.field": "yet_another_value",
                }
            },
            "description": "",
        },
        event={
            "add_generic_test": "Test",
            "event_id": 123,
            "dotted": {"i_exist": "already"},
        },
        expected={
            "add_generic_test": "Test",
            "event_id": 123,
            "some_added_field": "some value",
            "another_added_field": "another_value",
            "dotted": {"added": {"field": "yet_another_value"}, "i_exist": "already"},
        },
    ),
    ProcessorTestCase(
        id="Extend list field with 'merge_with_target' enabled",
        rule={
            "filter": "extend_generic_test",
            "generic_adder": {
                "add": {
                    "some_added_field": "some value",
                    "another_added_field": "another_value",
                    "dotted.added.field": "yet_another_value",
                },
                "merge_with_target": True,
            },
        },
        event={"extend_generic_test": "Test", "event_id": 123, "some_added_field": []},
        expected={
            "extend_generic_test": "Test",
            "event_id": 123,
            "some_added_field": ["some value"],
            "another_added_field": "another_value",
            "dotted": {"added": {"field": "yet_another_value"}},
        },
    ),
    ProcessorTestCase(
        id="Add list value to a missing field",
        rule={
            "filter": "*",
            "generic_adder": {
                "add": {
                    "some_added_field": ["some value"],
                },
            },
        },
        event={"extend_generic_test": "Test"},
        expected={"extend_generic_test": "Test", "some_added_field": ["some value"]},
    ),
    ProcessorTestCase(
        id="Add bool value",
        rule={
            "filter": "*",
            "generic_adder": {"add": {"bool_field": True}},
        },
        event={"bool_value_test": "Test"},
        expected={"bool_value_test": "Test", "bool_field": True},
    ),
    ProcessorTestCase(
        id="Add string value",
        rule={
            "filter": "*",
            "generic_adder": {"add": {"string_field": "123"}},
        },
        event={"string_value_test": "Test"},
        expected={"string_value_test": "Test", "string_field": "123"},
    ),
    ProcessorTestCase(
        id="Add integer value",
        rule={
            "filter": "*",
            "generic_adder": {"add": {"integer_field": 123}},
        },
        event={"integer_value_test": "Test"},
        expected={"integer_value_test": "Test", "integer_field": 123},
    ),
    ProcessorTestCase(
        id="Add float value",
        rule={"filter": "*", "generic_adder": {"add": {"float_field": 12.3}}},
        event={"float_value_test": "Test"},
        expected={"float_value_test": "Test", "float_field": 12.3},
    ),
    *[
        ProcessorTestCase(
            id=f"Add single value: {test_case.id}",
            rule={"filter": "*", "generic_adder": {"add": {"some_field": test_case.values[0]}}},
            event={"message": "Test"},
            expected={"message": "Test", "some_field": test_case.values[0]},
        )
        for test_case in FIELD_VALUE_TEST_CASES
    ],
    ProcessorTestCase(
        id="Add from file with escaping",
        rule={
            "filter": "add_list_generic_test",
            "generic_adder": {"add_from_file": "additions_file_escaping.yml"},
        },
        event={"add_list_generic_test": "Test", "event_id": 123},
        expected={
            "add_list_generic_test": "Test",
            "event_id": 123,
            "comp\\lex.field": "value",
            "comp\\lex.quoted.field": "quoted",
            "comp\\lex.nested": {"field": 42},
            "nested": {"comp\\lex.field": 1337},
            "\\u\\0\\1\\x\\y": 1338,
        },
        context=[
            File(
                path="additions_file_escaping.yml",
                source_path="tests/testdata/unit/generic_adder/additions_file_escaping.yml",
            ),
        ],
    ),
    ProcessorTestCase(
        id="Add from rule definition with escaping",
        rule={
            "filter": "\\\\u\\\\0\\\\1\\\\x\\\\z",  # pylint: disable=anomalous-backslash-in-string
            "generic_adder": {
                "add": {
                    "comp\\\\lex\\.field": "value",
                    "comp\\\\lex\\.nested.field": 42,
                    "nested.comp\\\\lex\\.field": 1337,
                    "\\\\u\\\\0\\\\1\\\\x\\\\y": 1338,  # pylint: disable=anomalous-backslash-in-string
                }
            },
            "description": "",
        },
        event={
            "add_generic_test": "Test",
            "event_id": 123,
            "\\u\\0\\1\\x\\z": "whatever",
        },
        expected={
            "add_generic_test": "Test",
            "event_id": 123,
            "comp\\lex.field": "value",
            "comp\\lex.nested": {"field": 42},
            "nested": {"comp\\lex.field": 1337},
            "\\u\\0\\1\\x\\y": 1338,
            "\\u\\0\\1\\x\\z": "whatever",
        },
    ),
]


failure_test_cases: list[ProcessorFailureTestCase] = [
    ProcessorFailureTestCase(
        id="Add to existing value with 'overwrite_target' disabled",
        rule={
            "filter": "add_generic_test",
            "generic_adder": {
                "add": {
                    "some_added_field": "some value",
                    "another_added_field": "another_value",
                    "dotted.added.field": "yet_another_value",
                },
                "overwrite_target": False,
            },
        },
        event={
            "add_generic_test": "Test",
            "event_id": 123,
            "some_added_field": "some_non_dict",
        },
        expected={
            "add_generic_test": "Test",
            "event_id": 123,
            "some_added_field": "some_non_dict",
            "another_added_field": "another_value",
            "dotted": {"added": {"field": "yet_another_value"}},
            "tags": ["_generic_adder_failure"],
        },
        error_message=(
            r".*FieldExistsWarning.*subfields existed and could not be extended: some_added_field"
        ),
    ),
    ProcessorFailureTestCase(
        id="Extend list field with 'merge_with_target' disabled",
        rule={
            "filter": "extend_generic_test",
            "generic_adder": {
                "add": {
                    "some_added_field": "some value",
                    "another_added_field": "another_value",
                    "dotted.added.field": "yet_another_value",
                },
                "merge_with_target": False,
            },
        },
        event={"extend_generic_test": "Test", "event_id": 123, "some_added_field": []},
        expected={
            "extend_generic_test": "Test",
            "event_id": 123,
            "some_added_field": [],
            "another_added_field": "another_value",
            "dotted": {"added": {"field": "yet_another_value"}},
            "tags": ["_generic_adder_failure"],
        },
        error_message=(
            r".*FieldExistsWarning.*subfields existed and could not be extended: some_added_field"
        ),
    ),
    ProcessorFailureTestCase(
        id="Extend list field with 'merge_with_target' enabled, but non-list target",
        rule={
            "filter": "extend_generic_test",
            "generic_adder": {
                "add": {
                    "some_added_field": "some value",
                    "another_added_field": "another_value",
                    "dotted.added.field": "yet_another_value",
                },
                "merge_with_target": True,
            },
        },
        event={"extend_generic_test": "Test", "event_id": 123, "some_added_field": "not_a_list"},
        expected={
            "extend_generic_test": "Test",
            "event_id": 123,
            "some_added_field": "not_a_list",
            "another_added_field": "another_value",
            "dotted": {"added": {"field": "yet_another_value"}},
            "tags": ["_generic_adder_failure"],
        },
        error_message=(
            r".*FieldExistsWarning.*subfields existed and could not be extended: some_added_field"
        ),
    ),
    ProcessorFailureTestCase(
        id="Reject non-scalar dynamic URI field",
        rule={
            "filter": "*",
            "generic_adder": {
                "add_from_uri": {
                    "uri": "https://values.example/${tenant}",
                    "target_field": "enrichment",
                }
            },
        },
        event={"tenant": ["not", "scalar"]},
        expected={"tenant": ["not", "scalar"], "tags": ["_generic_adder_failure"]},
        error_message="value for dynamic URI field 'tenant' is not a scalar value",
    ),
    ProcessorFailureTestCase(
        id="Missing dynamic URL field adds warning without clearing event",
        rule={
            "filter": "*",
            "generic_adder": {
                "add_from_uri": {
                    "uri": "https://values.example/${tenant.id}",
                    "target_field": "enrichment",
                }
            },
        },
        event={"message": "preserved"},
        expected={"message": "preserved", "tags": ["_generic_adder_failure"]},
        error_message=r"missing event field 'tenant\.id'",
    ),
]


invalid_setup_test_cases: list[ProcessorFailureTestCase] = [
    ProcessorFailureTestCase(
        id="Reject dynamic file URI",
        rule={
            "filter": "*",
            "generic_adder": {
                "add_from_uri": {
                    "uri": "tests/testdata/unit/generic_adder/${filename}.yml",
                    "target_field": "enrichment",
                }
            },
        },
        event={},
        expected=None,
        error_message="Dynamic file URIs are not supported",
        expected_error=InvalidResourcesError,
    ),
]


class TestGenericAdder(BaseProcessorTestCase):
    CONFIG: dict = {
        "type": "generic_adder",
        "rules": ["tests/testdata/unit/generic_adder/rules"],
    }

    @pytest.mark.parametrize("case", test_cases, ids=lambda c: c.id)
    def test_testcases(self, case: ProcessorTestCase, provision_context):
        provision_context(*(deepcopy(case.context) or []))
        config = deepcopy(self.CONFIG)
        config["rules"] = [case.rule]
        processor = self._create_test_instance(config={"generic_adder": config})
        assert isinstance(processor, Processor)
        processor.setup()

        event = deepcopy(case.event)
        processor.process(event)
        assert event == case.expected

    @pytest.mark.parametrize("case", failure_test_cases, ids=lambda c: c.id)
    def test_failure_testcases(self, case: ProcessorFailureTestCase):
        config = deepcopy(self.CONFIG)
        config["rules"] = [case.rule]
        processor = self._create_test_instance(config={"generic_adder": config})
        assert isinstance(processor, Processor)
        processor.setup()

        event = deepcopy(case.event)
        result = processor.process(event)
        assert result.errors == []
        assert len(result.warnings) == 1
        assert re.search(case.error_message, str(result.warnings[0]))
        assert event == case.expected

    @pytest.mark.parametrize("case", invalid_setup_test_cases, ids=lambda c: c.id)
    def test_setup_failure_handling(self, case: ProcessorFailureTestCase):
        config = deepcopy(self.CONFIG)
        config["rules"] = [case.rule]
        processor = self._create_test_instance(config={"generic_adder": config})
        assert case.expected_error is not None
        with pytest.raises(case.expected_error, match=case.error_message):
            processor.setup()

    def test_add_generic_fields_from_file_missing_and_existing_with_all_required(self):
        config = deepcopy(self.CONFIG)
        config["rules"] = [RULES_DIR_MISSING]
        with pytest.raises(InvalidResourcesError, match=r"'I_DO_NOT_EXIST'.*No.*file"):
            processor = self._create_test_instance(config={"test_instance_name": config})
            processor.setup()

    def test_add_generic_fields_from_file_invalid(self):
        config = deepcopy(self.CONFIG)
        config["rules"] = [RULES_DIR_INVALID]
        processor = self._create_test_instance(config={"test processor": config})
        processor.setup()

        result = processor.process({"add_list_invalid_generic_test": True})

        assert len(result.warnings) == 1
        assert isinstance(result.warnings[0], ProcessingWarning)
        assert "without target_field must contain a mapping" in str(result.warnings[0])

    def test_add_only_copies(self):
        config = deepcopy(self.CONFIG)
        config["rules"] = [
            {
                "filter": "*",
                "generic_adder": {
                    "add": {
                        "some_list_field": ["some_value"],
                        "some_dict_field": {"some_key": "some_value"},
                    }
                },
            }
        ]
        instance = cast(
            GenericAdder, self._create_test_instance(config={"some_generic_adder": config})
        )

        event = {}
        instance.process(event)

        rule_add = instance.rules[0].add({})

        assert event["some_list_field"] == ["some_value"]
        assert event["some_list_field"] is not rule_add["some_list_field"], "only copies in events"

        assert event["some_dict_field"] == {"some_key": "some_value"}
        assert event["some_dict_field"] is not rule_add["some_dict_field"], "only copies in events"

    def test_adds_response_from_event_templated_url(self, provision_context):
        resolved_url = "https://values.example/acme"
        response_content: JsonObject = {"user": {"name": "Alice"}, "risk": {"score": 7}}
        endpoint = Endpoint(
            url=resolved_url, json=response_content, content_type="application/json"
        )
        provision_context(endpoint)
        config = deepcopy(self.CONFIG)
        config["rules"] = [
            {
                "filter": "*",
                "generic_adder": {
                    "add_from_uri": {
                        "uri": "https://${GENERIC_ADDER_HOST}/${tenant.id}",
                        "target_field": "enrichment",
                    }
                },
            }
        ]

        with mock_env({"GENERIC_ADDER_HOST": "values.example"}):
            processor = cast(
                GenericAdder, self._create_test_instance(config={"dynamic_generic_adder": config})
            )
            processor.setup()

            try:
                first_event = {"tenant": {"id": "acme"}}
                second_event = {"tenant": {"id": "acme"}}
                first_result = processor.process(first_event)
                second_result = processor.process(second_event)
            finally:
                processor.shut_down()

        assert first_result.errors == []
        assert second_result.errors == []
        assert first_event == {
            "tenant": {"id": "acme"},
            "enrichment": response_content,
        }
        assert second_event == first_event
        assert endpoint.call_count == 1

    def test_shutdown_removes_dynamic_uri_callbacks(self, provision_context):
        url = "https://values.example/acme"
        endpoint = Endpoint(url=url, json={"value": 1}, content_type="application/json")
        provision_context(endpoint)
        config = deepcopy(self.CONFIG)
        config["rules"] = [
            {
                "filter": "*",
                "generic_adder": {
                    "add_from_uri": {
                        "uri": "https://values.example/${tenant}",
                        "target_field": "enrichment",
                    }
                },
            }
        ]
        processor = cast(
            GenericAdder, self._create_test_instance(config={"dynamic_generic_adder": config})
        )
        processor.setup()

        try:
            processor.process({"tenant": "acme"})

            shared = HttpGetter._target_to_data_caches[url]
            assert len(shared.callbacks) == 1
            assert len(shared.cleanup_callbacks) == 1
        finally:
            processor.shut_down()

        assert shared.callbacks == []
        assert shared.cleanup_callbacks == []
        assert endpoint.call_count == 1

    def test_dynamic_url_failure_is_event_scoped(self, provision_context):
        failed_url = "https://values.example/acme"
        successful_url = "https://values.example/beta"
        failed_endpoint = Endpoint(
            url=failed_url,
            status=500,
            content_type="text/plain",
            repeat=2,
        )
        successful_endpoint = Endpoint(
            url=successful_url, json={"risk": {"score": 7}}, content_type="application/json"
        )
        provision_context(failed_endpoint, successful_endpoint)
        config = deepcopy(self.CONFIG)
        config["rules"] = [
            {
                "filter": "*",
                "generic_adder": {
                    "add_from_uri": {
                        "uri": "https://values.example/${tenant}",
                        "target_field": "enrichment",
                    }
                },
            }
        ]
        processor = cast(
            GenericAdder, self._create_test_instance(config={"dynamic_generic_adder": config})
        )
        processor.setup()
        try:
            rule = processor.rules[0]
            failed_event = {"tenant": "acme"}
            successful_event = {"tenant": "beta"}

            failed_result = processor.process(failed_event)
            successful_result = processor.process(successful_event)

            assert failed_result.errors == []
            assert len(failed_result.warnings) == 1
            assert isinstance(failed_result.warnings[0], ProcessingWarning)
            assert failed_event == {
                "tenant": "acme",
                "tags": ["_generic_adder_failure"],
            }
            assert rule.data_error is None
            assert len(HttpGetter._target_to_data_caches[failed_url].callbacks) == 1
            assert len(HttpGetter._target_to_data_caches[failed_url].cleanup_callbacks) == 1

            assert successful_result.errors == []
            assert successful_result.warnings == []
            assert successful_event == {
                "tenant": "beta",
                "enrichment": {"risk": {"score": 7}},
            }
            assert successful_endpoint.call_count == 1
        finally:
            processor.shut_down()
