# pylint: disable=missing-docstring
# pylint: disable=protected-access
import re
import typing
import uuid
from copy import deepcopy
from datetime import datetime, timezone
from typing import Any
from unittest import mock

import pytest

from logprep.abc.processor import ProcessorResult
from logprep.processor.base.exceptions import ProcessingCriticalError, ProcessingWarning
from logprep.processor.selective_extractor.processor import SelectiveExtractor
from logprep.processor.selective_extractor.rule import SelectiveExtractorRule
from logprep.util.field_template import FieldTemplateFunctionError
from logprep.util.helper import FieldValue
from tests.conftest import (
    File,
    ProcessorFailureTestCase,
    ProcessorTestCase,
    to_pytest_params,
)
from tests.unit.processor.base import BaseProcessorTestCase

example_test_cases = [
    ProcessorTestCase(
        rule={
            "filter": "message",
            "selective_extractor": {
                "source_fields": ["other.message", "not.exists", "message"],
                "outputs": [{"opensearch": "index"}],
                "ignore_missing_fields": False,
            },
        },
        event={"message": "test_message", "other": {"message": "my message value"}},
        expected={},
        id="test process extracts dotted fields and complains on missing fields",
    ),
    ProcessorTestCase(
        rule={
            "filter": "message",
            "selective_extractor": {
                "event_template": {"value": "foo", "status": "SUCCESS"},
                "outputs": [{"opensearch": "index"}],
            },
        },
        event={"message": "test_message"},
        expected={"value": "foo", "status": "SUCCESS"},
        id="event template creates an extra event from constant values",
    ),
    ProcessorTestCase(
        rule={
            "filter": "message",
            "selective_extractor": {
                "event_template": {
                    "content": {
                        "message": "${source_event.message}",
                        "other_message": "${source_event.other.message}",
                    }
                },
                "outputs": [{"opensearch": "index"}],
            },
        },
        event={"message": "test_message", "other": {"message": "my message value"}},
        expected={"content": {"message": "test_message", "other_message": "my message value"}},
        id="event template substitutes field values and dotted field values",
    ),
    ProcessorTestCase(
        rule={
            "filter": "list_update",
            "selective_extractor": {
                "event_template": {
                    "@timestamp": "${source_event.@timestamp}",
                    "status": "NEW",
                    "list_name": "some_list_name",
                    "command_type": "WRITE_ENTRY",
                    "command_arguments": {
                        "content": {
                            "${source_event.set}": {
                                "${source_event.key}": {
                                    "value": "${source_event.value}",
                                }
                            }
                        }
                    },
                },
                "outputs": [{"opensearch": "list-updates"}],
            },
        },
        event={
            "list_update": True,
            "@timestamp": "2026-09-28T10:00:00Z",
            "set": "my_subset",
            "key": "my_key",
            "value": 42,
        },
        expected={
            "@timestamp": "2026-09-28T10:00:00Z",
            "status": "NEW",
            "list_name": "some_list_name",
            "command_type": "WRITE_ENTRY",
            "command_arguments": {"content": {"my_subset": {"my_key": {"value": 42}}}},
        },
        id="event template creates a nested extra event and preserves value types with key substitution",
    ),
    ProcessorTestCase(
        rule={
            "filter": "list_update",
            "selective_extractor": {
                "event_template": {
                    "@timestamp": "${source_event.@timestamp}",
                    "status": "NEW",
                    "list_name": "some_list_name",
                    "command_type": "WRITE_ENTRY",
                    "command_arguments": {
                        "content": {
                            "${source_event.set}": {
                                "${source_event.key}": {
                                    "value": "${source_event.int_value|str}",
                                    "ttl": "${source_event.ttl}",
                                }
                            },
                            "${source_event.set2}": {
                                "${source_event.key2}": {
                                    "value": "${source_event.value|str}",
                                    "ttl": "${source_event.ttl}",
                                }
                            },
                            "ttl": "${source_event.default_ttl}",
                        }
                    },
                },
                "outputs": [{"opensearch": "list-updates"}],
            },
        },
        event={
            "list_update": True,
            "@timestamp": "2026-09-28T10:00:00Z",
            "set": "my_subset",
            "set2": "my_subset_2",
            "key": "my_key",
            "key2": "my_key2",
            "ttl": 12,
            "value": "string_value",
            "int_value": 42,
            "default_ttl": 12345,
        },
        expected={
            "@timestamp": "2026-09-28T10:00:00Z",
            "status": "NEW",
            "list_name": "some_list_name",
            "command_type": "WRITE_ENTRY",
            "command_arguments": {
                "content": {
                    "my_subset": {"my_key": {"value": "42", "ttl": 12}},
                    "my_subset_2": {"my_key2": {"value": "string_value", "ttl": 12}},
                    "ttl": 12345,
                }
            },
        },
        id="event template creates a nested extra event and converts selected values to string with key substitution",
    ),
    ProcessorTestCase(
        id="test_process_returns_extracted_fields",
        rule={
            "filter": "message",
            "selective_extractor": {
                "source_fields": ["message"],
                "outputs": [{"opensearch": "index"}],
            },
        },
        event={"message": "test_message", "other": "field"},
        expected={"message": "test_message", "other": "field"},
        expected_extras=[
            ({"message": "test_message"}, [("opensearch", "index")]),
        ],
    ),
    ProcessorTestCase(
        id="test_process_extracts_dotted_fields",
        rule={
            "filter": "message",
            "selective_extractor": {
                "source_fields": ["other.message", "message"],
                "outputs": [{"opensearch": "index"}],
            },
        },
        event={"message": "test_message", "other": {"message": "my message value"}},
        expected={"message": "test_message", "other": {"message": "my message value"}},
        expected_extras=[
            (
                {"message": "test_message", "other": {"message": "my message value"}},
                [("opensearch", "index")],
            ),
        ],
    ),
]

missing_field_selections: list[tuple[str, dict[str, Any]]] = [
    ("selected field", {"source_fields": ["present", "missing"]}),
    (
        "file field",
        {"extract_from_file": "tests/testdata/unit/selective_extractor/test_extraction_list.txt"},
    ),
    (
        "template value",
        {
            "event_template": {
                "present": "${source_event.present}",
                "missing": "${source_event.missing}",
            }
        },
    ),
    (
        "list element",
        {"event_template": {"values": ["${source_event.present}", "${source_event.missing}"]}},
    ),
    ("function argument", {"event_template": {"value": "${str(source_event.missing)}"}}),
    ("template key", {"event_template": {"${source_event.missing}": 42}}),
]

test_cases = [
    *example_test_cases,
    ProcessorTestCase(
        rule={
            "filter": "condition",
            "description": "Literal ${source_event.value}",
            "selective_extractor": {
                "id": "audit",
                "event_template": {
                    "${rule.id}": {
                        "description": "${rule.description}",
                        "filter": "${rule.filter}",
                        "value": "${source_event.value}",
                        "source_rule": "${source_event.rule.id}",
                    }
                },
                "outputs": [{"opensearch": "index"}],
            },
        },
        event={"condition": True, "value": 7, "rule": {"id": "source-rule"}},
        expected={
            "audit": {
                "description": "Literal ${source_event.value}",
                "filter": "condition: *",
                "value": 7,
                "source_rule": "source-rule",
            }
        },
        id="event template combines rule metadata and source values without reinterpreting metadata",
    ),
    ProcessorTestCase(
        rule={
            "filter": "condition",
            "selective_extractor": {
                "id": 42,
                "event_template": {
                    "rule_id": "${rule.id}",
                    "description": "${rule.description}",
                },
                "outputs": [{"opensearch": "index"}],
            },
        },
        event={"condition": True},
        expected={"rule_id": "42", "description": ""},
        id="event template exposes numeric rule id as string and default description",
    ),
    ProcessorTestCase(
        rule={
            "filter": "message",
            "selective_extractor": {
                "source_fields": ["other.message", "message", "not.exists"],
                "outputs": [{"opensearch": "index"}],
                "ignore_missing_fields": True,
            },
        },
        event={"message": "test_message", "other": {"message": "my message value"}},
        expected={
            "message": "test_message",
            "other": {"message": "my message value"},
            "tags": ["_selective_extractor_missing_field_warning"],
        },
        id="test process extracts dotted fields and ignores missing fields",
    ),
    ProcessorTestCase(
        rule={
            "filter": "condition",
            "selective_extractor": {
                "event_template": {
                    "integer": "${source_event.integer}",
                    "float": "${source_event.float}",
                    "boolean": "${source_event.boolean}",
                    "string": "${source_event.string}",
                    "mapping": "${source_event.mapping}",
                    "list": "${source_event.list}",
                },
                "outputs": [{"opensearch": "index"}],
            },
        },
        event={
            "condition": True,
            "integer": 42,
            "float": 3.5,
            "boolean": True,
            "string": "foo",
            "mapping": {"key": "value"},
            "list": [1, 2, 3],
        },
        expected={
            "integer": 42,
            "float": 3.5,
            "boolean": True,
            "string": "foo",
            "mapping": {"key": "value"},
            "list": [1, 2, 3],
        },
        id="event template preserves substituted field value types",
    ),
    ProcessorTestCase(
        rule={
            "filter": "condition",
            "selective_extractor": {
                "event_template": {
                    "integer": "${source_event.integer|str}",
                    "float": "${source_event.float|str}",
                    "string": "${source_event.string|str}",
                    "boolean": "${source_event.boolean}",
                },
                "outputs": [{"opensearch": "index"}],
            },
        },
        event={"condition": True, "integer": 42, "float": 3.5, "string": "foo", "boolean": True},
        expected={"integer": "42", "float": "3.5", "string": "foo", "boolean": True},
        id="event template converts explicitly selected values to strings",
    ),
    ProcessorTestCase(
        rule={
            "filter": "condition",
            "selective_extractor": {
                "event_template": {
                    "original": "${source_event.value}",
                    "converted": "${source_event.value|str}",
                },
                "outputs": [{"opensearch": "index"}],
            },
        },
        event={
            "condition": True,
            "value": 42,
        },
        expected={
            "original": 42,
            "converted": "42",
        },
        id="event template converts individual placeholders using str modifier",
    ),
    ProcessorTestCase(
        rule={
            "filter": "condition",
            "selective_extractor": {
                "event_template": {
                    "escaped_placeholder": r"\${source_event.value}",
                    "escaped_modifier": r"\${source_event.value|unknown}",
                    "escaped_dollar": r"\$",
                    "resolved": "${source_event.value}",
                },
                "outputs": [{"opensearch": "index"}],
            },
        },
        event={"condition": True, "value": 42},
        expected={
            "escaped_placeholder": "${source_event.value}",
            "escaped_modifier": "${source_event.value|unknown}",
            "escaped_dollar": "$",
            "resolved": 42,
        },
        id="event template supports escaping",
    ),
    ProcessorTestCase(
        rule={
            "filter": "condition",
            "selective_extractor": {
                "event_template": {"value": "${source_event.value}"},
                "outputs": [{"opensearch": "index"}],
            },
        },
        event={"condition": True, "value": None},
        expected={"value": None},
        id="event template preserves None/null values",
    ),
    ProcessorTestCase(
        rule={
            "filter": "condition",
            "selective_extractor": {
                "event_template": {"mapping": "${source_event.mapping|str}"},
                "outputs": [{"opensearch": "index"}],
            },
        },
        event={"condition": True, "mapping": {"key": "value"}},
        expected={"mapping": "{'key': 'value'}"},
        id="event template converts mappings to strings",
    ),
    ProcessorTestCase(
        rule={
            "filter": "condition",
            "selective_extractor": {
                "event_template": {"values": "${source_event.values|str}"},
                "outputs": [{"opensearch": "index"}],
            },
        },
        event={"condition": True, "values": [1, 2, 3]},
        expected={"values": "[1, 2, 3]"},
        id="event template converts lists to strings",
    ),
    ProcessorTestCase(
        rule={
            "filter": "condition",
            "selective_extractor": {
                "event_template": {"value": "${source_event.value|str}"},
                "outputs": [{"opensearch": "index"}],
            },
        },
        event={"condition": True, "value": None},
        expected={"value": "None"},
        id="event template converts None to string",
    ),
    ProcessorTestCase(
        rule={
            "filter": "condition",
            "selective_extractor": {
                "event_template": {},
                "outputs": [{"opensearch": "index"}],
            },
        },
        event={"condition": True},
        expected={},
        id="empty event template emits no extra event",
    ),
    ProcessorTestCase(
        rule={
            "filter": "condition",
            "selective_extractor": {
                "event_template": {
                    "first": "${source_event.value}",
                    "second": "${source_event.value}",
                },
                "outputs": [{"opensearch": "index"}],
            },
        },
        event={"condition": True, "value": "foo"},
        expected={"first": "foo", "second": "foo"},
        id="event template can substitute the same source field multiple times",
    ),
    ProcessorTestCase(
        rule={
            "filter": "condition",
            "selective_extractor": {
                "event_template": {
                    "values": [
                        "static_value",
                        "${source_event.value}",
                        "${source_event.other.value}",
                    ]
                },
                "outputs": [{"opensearch": "index"}],
            },
        },
        event={"condition": True, "value": 42, "other": {"value": True}},
        expected={"values": ["static_value", 42, True]},
        id="event template preserves substituted list value types",
    ),
    *[
        ProcessorTestCase(
            rule={
                "filter": "present",
                "selective_extractor": {
                    **selection,
                    "ignore_missing_fields": ignore_missing_fields,
                    "outputs": [{"opensearch": "index"}],
                },
            },
            event={"present": 42, "message": "available"},
            expected=(
                {
                    "present": 42,
                    "message": "available",
                    "tags": ["_selective_extractor_missing_field_warning"],
                }
                if ignore_missing_fields
                else {}
            ),
            context=(
                [
                    File(
                        path=selection["extract_from_file"],
                        source_path=selection["extract_from_file"],
                    )
                ]
                if "extract_from_file" in selection
                else None
            ),
            id=f"missing {name} causes {'warning' if ignore_missing_fields else 'critical error'}",
        )
        for name, selection in missing_field_selections
        for ignore_missing_fields in [True, False]
    ],
]

failure_test_cases = [
    ProcessorFailureTestCase(
        rule={
            "filter": "condition",
            "selective_extractor": {
                "event_template": {"value": "${source_event.not.exists}"},
                "outputs": [{"opensearch": "index"}],
            },
        },
        event={"condition": True},
        expected={
            "condition": True,
            "tags": ["_selective_extractor_missing_field_warning"],
        },
        error_message=".*ProcessingWarning.*",
        expected_error=ProcessingWarning,
        id="missing field in template causes processing warning and no extra event",
    ),
    *[
        ProcessorFailureTestCase(
            rule={
                "filter": "condition",
                "selective_extractor": {
                    "event_template": {"value": expression},
                    "ignore_missing_fields": ignore_missing_fields,
                    "outputs": [{"opensearch": "index"}],
                },
            },
            event={"condition": True, "value": typing.cast(FieldValue, value)},
            expected={},
            error_message=f"Function '{function}' failed during evaluation: {error_type.__name__}:",
            expected_error=ProcessingCriticalError,
            id=f"{function} failure is critical with ignore_missing_fields={ignore_missing_fields}",
        )
        for expression, value, function, error_type in [
            ("${int(source_event.value)}", "invalid", "int", ValueError),
            ("${lower(source_event.value)}", 42, "lower", TypeError),
        ]
        for ignore_missing_fields in [True, False]
    ],
]


class TestSelectiveExtractor(BaseProcessorTestCase):
    CONFIG = {
        "type": "selective_extractor",
        "rules": ["tests/testdata/unit/selective_extractor/rules"],
    }

    @pytest.mark.parametrize("case", to_pytest_params(test_cases))
    def test_testcases(self, case: ProcessorTestCase, provision_context):
        rule, event, expected = case.rule, case.event, case.expected
        provision_context(case.context if case.context is not None else {})

        config = deepcopy(self.CONFIG)
        config["rules"] = [case.rule]
        processor = self._create_test_instance(config={"Test Instance Name": config})
        assert isinstance(processor, SelectiveExtractor)

        result = processor.process(event)

        if case.expected_extras:
            assert event == expected
            assert result.data == [
                (extra_event, tuple({name: target} for name, target in outputs))
                for extra_event, outputs in case.expected_extras
            ]
            return

        if expected == {} and rule["selective_extractor"].get("ignore_missing_fields") is False:
            assert event == {}
            assert result.data == []
            assert result.warnings == []
            assert len(result.errors) == 1
            assert isinstance(result.errors[0], ProcessingCriticalError)
            return
        if "_selective_extractor_missing_field_warning" in expected.get("tags", []):
            assert event == expected
            assert result.data == []
            assert result.errors == []
            assert len(result.warnings) == 1
            assert isinstance(result.warnings[0], ProcessingWarning)
            return
        if "event_template" in rule["selective_extractor"]:
            expected_data = (
                [(expected, tuple(rule["selective_extractor"]["outputs"]))] if expected else []
            )
            assert result.data == expected_data
            assert result.errors == []
        else:
            assert event == expected

    @pytest.mark.parametrize("case", to_pytest_params(failure_test_cases))
    def test_template_failures(self, case: ProcessorFailureTestCase):
        rule, event, expected = case.rule, case.event, case.expected
        message, expected_error = case.error_message, case.expected_error
        assert expected_error is not None

        config = deepcopy(self.CONFIG)
        config["rules"] = [case.rule]
        processor = self._create_test_instance(config={"Test Instance Name": config})
        assert isinstance(processor, SelectiveExtractor)

        result = processor.process(event)

        assert event == expected
        assert result.data == []
        if expected_error is ProcessingCriticalError:
            assert result.warnings == []
            assert len(result.errors) == 1
            error = result.errors[0]
            assert isinstance(error, ProcessingCriticalError)
            assert re.search(message, str(error))
            assert isinstance(error.__cause__, FieldTemplateFunctionError)
            assert isinstance(error.__cause__.__cause__, (ValueError, TypeError))
        else:
            assert result.errors == []
            assert any(
                isinstance(warning, expected_error) and re.search(message, str(warning))
                for warning in result.warnings
            )

    @pytest.mark.parametrize(
        "template, expected_events, expected_calls",
        [
            pytest.param(
                {"rule_id": "${rule.id}", "value": "${source_event.value}"},
                [{"rule_id": "audit", "value": 1}, {"rule_id": "audit", "value": 2}],
                (0, 0),
                id="unused context values are not generated",
            ),
            pytest.param(
                {"now": "${context.now}", "same_now": "${context.now}"},
                [
                    {
                        "now": "2026-11-03T12:00:00Z",
                        "same_now": "2026-11-03T12:00:00Z",
                    },
                    {
                        "now": "2026-11-03T12:00:01Z",
                        "same_now": "2026-11-03T12:00:01Z",
                    },
                ],
                (2, 0),
                id="context timestamp is cached per event and refreshed for next event",
            ),
            pytest.param(
                {"id": "${context.id}", "same_id": "${context.id}"},
                [
                    {
                        "id": "00000000-0000-4000-8000-000000000001",
                        "same_id": "00000000-0000-4000-8000-000000000001",
                    },
                    {
                        "id": "00000000-0000-4000-8000-000000000002",
                        "same_id": "00000000-0000-4000-8000-000000000002",
                    },
                ],
                (0, 2),
                id="context id is cached per event and refreshed for next event",
            ),
            pytest.param(
                {
                    "${rule.id}": {
                        "generated_id": "${context.id}",
                        "created_at": "${context.now}",
                        "value": "${source_event.value}",
                        "source_id": "${source_event.context.id}",
                    }
                },
                [
                    {
                        "audit": {
                            "generated_id": "00000000-0000-4000-8000-000000000001",
                            "created_at": "2026-11-03T12:00:00Z",
                            "value": 1,
                            "source_id": "source-id",
                        }
                    },
                    {
                        "audit": {
                            "generated_id": "00000000-0000-4000-8000-000000000002",
                            "created_at": "2026-11-03T12:00:01Z",
                            "value": 2,
                            "source_id": "source-id",
                        }
                    },
                ],
                (2, 2),
                id="rule context and source event combine without shadowing context",
            ),
        ],
    )
    def test_template_runtime_context(self, template, expected_events, expected_calls):
        processor_module = "logprep.processor.selective_extractor.processor"
        with (
            mock.patch(f"{processor_module}.datetime") as clock,
            mock.patch(f"{processor_module}.uuid4") as generate_id,
        ):
            clock.now.side_effect = [
                datetime(2026, 11, 3, 12, 0, 0, tzinfo=timezone.utc),
                datetime(2026, 11, 3, 12, 0, 1, tzinfo=timezone.utc),
            ]
            generate_id.side_effect = [
                uuid.UUID("00000000-0000-4000-8000-000000000001"),
                uuid.UUID("00000000-0000-4000-8000-000000000002"),
            ]
            rule = {
                "filter": "condition",
                "selective_extractor": {
                    "id": "audit",
                    "event_template": template,
                    "outputs": [{"opensearch": "index"}],
                },
            }
            config = deepcopy(self.CONFIG)
            config["rules"] = [rule]
            processor = self._create_test_instance(config={"Test Instance Name": config})
            assert isinstance(processor, SelectiveExtractor)
            for value, expected in enumerate(expected_events, start=1):
                event = {"condition": True, "value": value, "context": {"id": "source-id"}}
                result = processor.process(event)
                assert result.errors == []
                assert result.data == [(expected, ({"opensearch": "index"},))]
                assert event == {
                    "condition": True,
                    "value": value,
                    "context": {"id": "source-id"},
                }

            now_calls, id_calls = expected_calls
            assert clock.now.call_args_list == [mock.call(timezone.utc)] * now_calls
            assert generate_id.call_args_list == [mock.call()] * id_calls

    def test_selective_extractor_does_not_change_orig_doc(self):
        processor = self._create_test_instance()
        assert isinstance(processor, SelectiveExtractor)
        document = {"user": "test_user", "other": "field"}
        exp_document = {"user": "test_user", "other": "field"}

        processor.process(document)

        assert document == exp_document

    def test_process_returns_list_of_tuples(self):
        processor = self._create_test_instance()
        assert isinstance(processor, SelectiveExtractor)
        document = {"message": "test_message", "field1": 1, "field2": 2}
        tuple_list = processor.process(document)
        assert isinstance(tuple_list, ProcessorResult)
        assert len(tuple_list.data) > 0

    def test_process_returns_tuple_list_with_extraction_fields_from_rule(self):
        processor = self._create_test_instance()
        assert isinstance(processor, SelectiveExtractor)
        field_name = f"{uuid.uuid4()}"
        rule = SelectiveExtractorRule.create_from_dict(
            {
                "filter": field_name,
                "selective_extractor": {
                    "source_fields": [field_name],
                    "outputs": [{"kafka": "topic"}],
                },
            }
        )
        processor._rule_tree.add_rule(rule)
        document = {field_name: "the value"}
        tuple_list = processor.process(document)
        for extracted_event, _ in tuple_list.data:
            if field_name in extracted_event:
                break
        else:
            assert False

    def test_process_returns_selective_extractor_target_topic(self):
        field_name = f"{uuid.uuid4()}"
        rule = {
            "filter": field_name,
            "selective_extractor": {
                "source_fields": [field_name],
                "outputs": [{"opensearch": "my topic"}],
            },
        }
        config = deepcopy(self.CONFIG)
        config["rules"] = [rule]
        processor = self._create_test_instance(config={"Test Instance Name": config})
        assert isinstance(processor, SelectiveExtractor)
        document = {field_name: "test_message", "other": "field"}
        result = processor.process(document)
        output = result.data[0][1][0]
        assert "my topic" in output.values()

    def test_process_returns_selective_extractor_target_output(self):
        field_name = f"{uuid.uuid4()}"
        rule = {
            "filter": field_name,
            "selective_extractor": {
                "source_fields": [field_name],
                "outputs": [{"opensearch": "index"}],
            },
        }
        config = deepcopy(self.CONFIG)
        config["rules"] = [rule]
        processor = self._create_test_instance(config={"Test Instance Name": config})
        assert isinstance(processor, SelectiveExtractor)
        document = {field_name: "test_message", "other": "field"}
        result = processor.process(document)
        output = result.data[0][1][0]
        assert "opensearch" in output.keys()

    def test_process_returns_none_when_no_extraction_field_matches(self):
        processor = self._create_test_instance()
        assert isinstance(processor, SelectiveExtractor)
        document = {"nomessage": "test_message", "other": "field"}
        result = processor.process(document)
        assert isinstance(result, ProcessorResult)
        assert result.data == []
        assert result.errors == []
        assert result.processor_name == "Test Instance Name"

    def test_gets_matching_rules_from_rules_tree(self):
        processor = self._create_test_instance()
        assert isinstance(processor, SelectiveExtractor)
        matching_rules = processor._rule_tree.get_matching_rules({"message": "the message"})
        assert isinstance(matching_rules, list)
        assert len(matching_rules) > 0

    def test_apply_rules_is_called(self):
        processor = self._create_test_instance()
        assert isinstance(processor, SelectiveExtractor)
        with mock.patch(
            f"{processor.__module__}.{processor.__class__.__name__}._apply_rules"
        ) as mock_apply_rules:
            processor.process({"message": "the message"})
            mock_apply_rules.assert_called()

    def test_process_clears_internal_extracted_events_list_before_every_event(self):
        document = {"message": "test_message", "field1": 1, "field2": 2}

        processor = self._create_test_instance()
        assert isinstance(processor, SelectiveExtractor)
        _ = processor.process(document)
        assert len(processor.result.data) == 1
        _ = processor.process(document)
        assert len(processor.result.data) == 1
