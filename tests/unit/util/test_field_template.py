"""Field templates compile configuration and evaluate event context."""

from collections.abc import Collection

import pytest

from logprep.util import field_template
from logprep.util.field_template import (
    Call,
    Constant,
    FieldTemplate,
    FieldTemplateConfigError,
    FieldTemplateEvaluationError,
    FieldTemplateFunctionError,
    FieldTemplateLookupError,
    Function,
    ParsedCall,
)
from logprep.util.field_template_helpers import source_fields_to_field_template
from logprep.util.helper import MISSING, FieldValue, JsonObject

STATIC_CONTEXT: dict[str, JsonObject] = {
    "rule": {
        "description": "Example rule",
        "id": 42,
        "optional": None,
        "defaults": {"tags": ["example"]},
        "output_path": "event.test",
        "literal_path": r"event\.test",
        "payload": {"literal.key": 1},
        "empty_list": [],
    }
}
RUNTIME_CONTEXT: dict[str, JsonObject] = {
    "source_event": {
        "@timestamp": "2026-10-27T12:00:00Z",
        "event": {"id": 123, "id ": 456, "id|": 789, "a.b": "literal dot"},
        "optional": None,
        "enabled": False,
        "items": ["first", "second"],
        "output_path": "event.test",
        "container_name": "event",
        "id_path": "event.id",
        "literal_path": r"event\.test",
        "numeric_path": "event.0",
        "numeric_prefix_path": "0.test",
        "escaped_numeric_path": r"event.\0",
        "escaped_numeric_prefix_path": r"\0.test",
        "numeric_key": "0",
        "url": "https://example.com/a.b?c=1.2",
        "windows_path": "C:\\temp\\",
        "empty_segment_path": "event..test",
        "empty_list": [],
        "int_list": [1, 2],
        "numeric_list": ["0"],
        "url_list": ["https://example.com/a.b?c=1.2"],
        "back\\slash": "backslash field",
        "closing}": "closing brace field",
        "a\tb": "tab field",
        "back\\|slash": "backslash and pipe field",
        "a(b,c='d')}": "delimiter field",
    }
}
RUNTIME_ROOTS: Collection[str] = {"source_event", "target_event"}


def _assert_value_types(actual: FieldValue, expected: FieldValue) -> None:
    assert type(actual) is type(expected)
    if isinstance(expected, dict):
        assert isinstance(actual, dict)
        for key, value in expected.items():
            _assert_value_types(actual[key], value)
    elif isinstance(expected, list):
        assert isinstance(actual, list)
        for actual_value, expected_value in zip(actual, expected):
            _assert_value_types(actual_value, expected_value)


@pytest.mark.parametrize(
    ["mapping", "expected"],
    [
        pytest.param(
            source_fields_to_field_template(["event.id "]),
            {"event": {"id ": 456}},
            id="source_field_space",
        ),
        pytest.param(
            source_fields_to_field_template(["event.id|"]),
            {"event": {"id|": 789}},
            id="source_field_pipe",
        ),
        pytest.param(
            source_fields_to_field_template(["a\tb"]),
            {"a\tb": "tab field"},
            id="source_field_tab",
        ),
        pytest.param(
            source_fields_to_field_template([r"event.a\.b"]),
            {"event": {"a.b": "literal dot"}},
            id="source_field_escaped_dot",
        ),
        pytest.param(
            source_fields_to_field_template([r"event.id\|"]),
            {"event": {"id|": 789}},
            id="source_field_escaped_pipe",
        ),
        pytest.param(
            source_fields_to_field_template(["event.id\\ "]),
            {"event": {"id ": 456}},
            id="source_field_escaped_space",
        ),
        pytest.param(
            source_fields_to_field_template([r"back\\|slash"]),
            {"back\\|slash": "backslash and pipe field"},
            id="source_field_escaped_backslash_before_pipe",
        ),
        pytest.param(
            source_fields_to_field_template(["a(b,c='d')}"]),
            {"a(b,c='d')}": "delimiter field"},
            id="source_field_expression_delimiters",
        ),
        pytest.param(
            {"text": "hello", "empty": "", "space": "  \t "},
            {"text": "hello", "empty": "", "space": "  \t "},
            id="literal_strings",
        ),
        pytest.param(
            {"int": 7, "float": 1.5, "bool": False, "null": None},
            {"int": 7, "float": 1.5, "bool": False, "null": None},
            id="literal_scalar_types",
        ),
        pytest.param({}, {}, id="empty_root"),
        pytest.param(
            {"value": '${join(source_event.items, separator=", ")}'},
            {"value": "first, second"},
            id="join_separator_keyword",
        ),
        pytest.param(
            {"value": '${source_event.items | join(separator=", ")}'},
            {"value": "first, second"},
            id="join_separator_keyword_in_pipe",
        ),
        pytest.param(
            {"${rule.description}": "${rule.id}"},
            {"Example rule": 42},
            id="static_key_and_value",
        ),
        pytest.param(
            {"${source_event.items.0}": "${source_event.event.id}"},
            {"first": 123},
            id="runtime_key_and_value",
        ),
        pytest.param(
            {"${rule.id | str}": "${source_event.event.id}"},
            {"42": 123},
            id="converted_static_key_runtime_value",
        ),
        pytest.param(
            {"${source_event.event.id | str}": "${rule.id}"},
            {"123": 42},
            id="converted_runtime_key_static_value",
        ),
        pytest.param(
            {"nested": [{"${rule.description}": {"${source_event.items.0}": 1}}]},
            {"nested": [{"Example rule": {"first": 1}}]},
            id="keys_in_nested_mapping_and_list",
        ),
        pytest.param(
            {r"\${source_event\.event\.id}": 1, r"back\\slash": 2, "": 3},
            {"${source_event.event.id}": 1, "back\\slash": 2, "": 3},
            id="escaped_and_empty_literal_keys",
        ),
        pytest.param(
            {r"${source_event.event.a\.b}": 1},
            {"literal dot": 1},
            id="escaped_path_in_key",
        ),
        pytest.param(
            {"items": [{"${rule.description}": 1}, {"${rule.description}": 2}]},
            {"items": [{"Example rule": 1}, {"Example rule": 2}]},
            id="same_key_in_separate_mappings",
        ),
        pytest.param({"dict": {}, "list": []}, {"dict": {}, "list": []}, id="empty_containers"),
        pytest.param(
            {"nested": [{"value": [1, True, None]}, []]},
            {"nested": [{"value": [1, True, None]}, []]},
            id="nested_static_containers",
        ),
        pytest.param(
            {"value": "${rule.description}"},
            {"value": "Example rule"},
            id="static_lookup",
        ),
        pytest.param({"value": "${rule.optional}"}, {"value": None}, id="static_null_is_present"),
        pytest.param({"value": "${rule.id | str}"}, {"value": "42"}, id="static_conversion"),
        pytest.param(
            {"value": ["${rule.defaults}", {"id": "${rule.id}"}]},
            {"value": [{"tags": ["example"]}, {"id": 42}]},
            id="static_lookups_in_containers",
        ),
        pytest.param(
            {"value": "${source_event.@timestamp}"},
            {"value": "2026-10-27T12:00:00Z"},
            id="timestamp_is_an_ordinary_field",
        ),
        pytest.param(
            {"value": "${source_event.event.id}"},
            {"value": 123},
            id="runtime_lookup_preserves_integer",
        ),
        pytest.param(
            {"value": "${source_event.enabled}"},
            {"value": False},
            id="runtime_lookup_preserves_boolean",
        ),
        pytest.param(
            {"value": "${source_event.optional}"},
            {"value": None},
            id="runtime_null_is_present",
        ),
        pytest.param(
            {"value": "${source_event.event.id|str}"}, {"value": "123"}, id="runtime_conversion"
        ),
        pytest.param(
            {"value": "${source_event.event.id | str | str()}"},
            {"value": "123"},
            id="chained_functions",
        ),
        pytest.param(
            {"${str(rule.id)}": ["${str(source_event.event.id)}"]},
            {"42": ["123"]},
            id="function_key_and_list_value",
        ),
        pytest.param(
            {"value": "${source_event.event.id | str }"},
            {"value": "123"},
            id="conversion_with_spaces",
        ),
        pytest.param(
            {"value": "${source_event.event.id\t|\tstr\t}"},
            {"value": "123"},
            id="conversion_with_tabs",
        ),
        pytest.param(
            {"value": [{"id": "${source_event.event.id}"}, ["${rule.id}", 1]]},
            {"value": [{"id": 123}, [42, 1]]},
            id="mixed_nested_containers",
        ),
        pytest.param(
            {"static": "${rule.id}", "dynamic": "${source_event.event.id}"},
            {"static": 42, "dynamic": 123},
            id="mixed_static_and_runtime_mapping",
        ),
        pytest.param(
            {
                "rule": {
                    "${rule.description}": "${rule.id | str}",
                    "defaults": "${rule.defaults}",
                },
                "events": [
                    {
                        "${source_event.event.id | str}": {
                            "timestamp": "${source_event.@timestamp}",
                            "items": "${source_event.items}",
                            "text": "${source_event.items | str}",
                            "enabled": "${source_event.enabled}",
                            "optional": "${source_event.optional}",
                            "literal": r"\${source_event.items}",
                        }
                    },
                    ["${rule.id}", "${source_event.items.0}", 1, None],
                ],
            },
            {
                "rule": {"Example rule": "42", "defaults": {"tags": ["example"]}},
                "events": [
                    {
                        "123": {
                            "timestamp": "2026-10-27T12:00:00Z",
                            "items": ["first", "second"],
                            "text": "['first', 'second']",
                            "enabled": False,
                            "optional": None,
                            "literal": "${source_event.items}",
                        }
                    },
                    [42, "first", 1, None],
                ],
            },
            id="complete_nested_mapping",
        ),
        pytest.param(
            {"literal": r"\${source_event.event.id}", "slash": r"\\"},
            {"literal": "${source_event.event.id}", "slash": "\\"},
            id="escaped_expression_and_backslash",
        ),
        pytest.param({"value": r"${source_event.event.id\ }"}, {"value": 456}, id="escaped_space"),
        pytest.param(
            {"value": r"${source_event.event.a\.b}"},
            {"value": "literal dot"},
            id="escaped_dot",
        ),
        pytest.param(
            {"value": r"${source_event.back\\slash}"},
            {"value": "backslash field"},
            id="escaped_backslash",
        ),
        pytest.param(
            {"value": r"${source_event.closing\}}"},
            {"value": "closing brace field"},
            id="escaped_closing_brace",
        ),
        pytest.param({"value": "${source_event.items.1}"}, {"value": "second"}, id="list_index"),
        pytest.param(
            {"value": r"${source_event.event.id\||str}"},
            {"value": "789"},
            id="escaped_pipe_before_conversion",
        ),
        pytest.param({"event.test": "test"}, {"event": {"test": "test"}}, id="dotted_literal_key"),
        pytest.param({"0": "test"}, {"0": "test"}, id="direct_numeric_key_is_allowed"),
        pytest.param(
            {"event": {"0": "test"}},
            {"event": {"0": "test"}},
            id="explicit_nested_numeric_key_is_allowed",
        ),
        pytest.param(
            {"0": {"test": "value"}},
            {"0": {"test": "value"}},
            id="explicit_numeric_parent_key_is_allowed",
        ),
        pytest.param(
            {"event.test": "test", "event.id": 42},
            {"event": {"test": "test", "id": 42}},
            id="dotted_keys_share_container",
        ),
        pytest.param(
            {"event.user.name": "test", "other": 0, "event.user.id": 42, "event.id": 1},
            {"event": {"user": {"name": "test", "id": 42}, "id": 1}, "other": 0},
            id="dotted_keys_share_deep_containers",
        ),
        pytest.param(
            {"event.test": "${source_event.event.id}", "event.id": "${rule.id}"},
            {"event": {"test": 123, "id": 42}},
            id="dotted_keys_with_runtime_values",
        ),
        pytest.param(
            {"items": [{"event.test": 1}, {"event.test": 2}]},
            {"items": [{"event": {"test": 1}}, {"event": {"test": 2}}]},
            id="dotted_keys_in_separate_list_mappings",
        ),
        pytest.param(
            {"outer": {"event.test": 1, "event.id": 2}},
            {"outer": {"event": {"test": 1, "id": 2}}},
            id="dotted_keys_in_nested_mapping",
        ),
        pytest.param(
            {"event.test": ["${source_event.event.id}", {"user.id": 42}]},
            {"event": {"test": [123, {"user": {"id": 42}}]}},
            id="dotted_key_with_runtime_list",
        ),
        pytest.param(
            {r"event\.test": 1, "event.test": 2},
            {"event.test": 1, "event": {"test": 2}},
            id="escaped_dot_is_distinct_from_path",
        ),
        pytest.param(
            {r"event\.test.id": 1},
            {"event.test": {"id": 1}},
            id="escaped_dot_inside_path_segment",
        ),
        pytest.param(
            {"${concat('event.', 'test') | dotted_field}": 1, "event.id": 2},
            {"event": {"test": 1, "id": 2}},
            id="folded_template_path_shares_container",
        ),
        pytest.param(
            {"${concat('event.', 'test') | dotted_field}": "${source_event.event.id}"},
            {"event": {"test": 123}},
            id="folded_template_path_with_runtime_value",
        ),
        pytest.param(
            {"${rule.output_path | dotted_field}": 1, "event.id": 2},
            {"event": {"test": 1, "id": 2}},
            id="static_lookup_path_shares_container",
        ),
        pytest.param(
            {"${rule.literal_path | dotted_field}": 1, "event.test": 2},
            {"event.test": 1, "event": {"test": 2}},
            id="escaped_dot_from_static_lookup",
        ),
        pytest.param(
            {"event.test": "${rule.payload}"},
            {"event": {"test": {"literal.key": 1}}},
            id="lookup_dictionary_keys_are_not_expanded",
        ),
        pytest.param(
            {r"${concat('event\\.test') | dotted_field}": 1, "event.test": 2},
            {"event.test": 1, "event": {"test": 2}},
            id="escaped_dot_from_folded_template",
        ),
        pytest.param(
            {"event.test": "literal.value"},
            {"event": {"test": "literal.value"}},
            id="dotted_string_value_stays_literal",
        ),
        pytest.param(
            {"${source_event.output_path | dotted_field}": 1},
            {"event": {"test": 1}},
            id="runtime_template_dotted_path",
        ),
        pytest.param(
            {"${source_event.output_path | dotted_field}": 1, "event.id": 2},
            {"event": {"test": 1, "id": 2}},
            id="runtime_template_path_shares_container",
        ),
        pytest.param(
            {"event.id": 2, "${source_event.output_path | dotted_field}": 1},
            {"event": {"id": 2, "test": 1}},
            id="runtime_template_path_shares_container_reversed",
        ),
        pytest.param(
            {
                "${source_event.id_path | dotted_field}": 1,
                "${source_event.output_path | dotted_field}": 2,
            },
            {"event": {"id": 1, "test": 2}},
            id="runtime_paths_share_container",
        ),
        pytest.param(
            {
                "${source_event.output_path | dotted_field}": 2,
                "${source_event.id_path | dotted_field}": 1,
            },
            {"event": {"test": 2, "id": 1}},
            id="runtime_paths_share_container_reversed",
        ),
        pytest.param(
            {"${source_event.numeric_key}": "value"},
            {"0": "value"},
            id="runtime_standalone_numeric_key_is_allowed",
        ),
        pytest.param(
            {"${source_event.literal_path | dotted_field}": 1},
            {"event.test": 1},
            id="runtime_escaped_dot_is_literal",
        ),
        pytest.param(
            {
                "${source_event.literal_path | dotted_field}": 1,
                "${source_event.output_path | dotted_field}": 2,
            },
            {"event.test": 1, "event": {"test": 2}},
            id="runtime_escaped_dot_is_distinct_from_path",
        ),
        pytest.param(
            {"${source_event.url}": 1},
            {"https://example.com/a.b?c=1.2": 1},
            id="runtime_key_is_atomic",
        ),
        pytest.param(
            {"${source_event.windows_path}": 1},
            {"C:\\temp\\": 1},
            id="runtime_key_keeps_backslashes",
        ),
        pytest.param(
            {"${source_event.output_path}": 1, "${source_event.output_path | dotted_field}": 2},
            {"event.test": 1, "event": {"test": 2}},
            id="atomic_key_is_distinct_from_dotted_field",
        ),
        pytest.param(
            {"${source_event.numeric_path}": 1},
            {"event.0": 1},
            id="atomic_key_allows_numeric_text",
        ),
        pytest.param(
            {"${concat('see ', '1.2.3')}": 1},
            {"see 1.2.3": 1},
            id="folded_key_is_atomic",
        ),
        pytest.param(
            {"${source_event.items}": 1, "${rule.defaults.tags}": 2},
            {"first": {"second": 1}, "example": 2},
            id="list_key_is_path",
        ),
        pytest.param(
            {"${source_event.numeric_list}": 1},
            {"0": 1},
            id="single_numeric_list_key_is_allowed",
        ),
        pytest.param(
            {"${source_event.empty_segment_path | dotted_field}": 1, "x..y": 2},
            {"event": {"": {"test": 1}}, "x": {"": {"y": 2}}},
            id="empty_segments_match_literal_keys",
        ),
        pytest.param(
            {"value": "${source_event.literal_path | dotted_field}"},
            {"value": ["event.test"]},
            id="dotted_field_as_value",
        ),
        pytest.param(
            {"value": '${source_event.event.id | default("its missing")}'},
            {"value": 123},
            id="default_present_field",
        ),
        pytest.param(
            {"value": '${source_event.missing | default("its missing")}'},
            {"value": "its missing"},
            id="default_missing_field",
        ),
        pytest.param(
            {"value": "${source_event.missing | default}"},
            {"value": None},
            id="default_without_replacement",
        ),
        pytest.param(
            {"value": '${source_event.optional | default("its missing")}'},
            {"value": None},
            id="default_keeps_explicit_none",
        ),
        pytest.param(
            {"value": '${default(value=source_event.missing, fallback="its missing")}'},
            {"value": "its missing"},
            id="default_keyword_value",
        ),
        pytest.param(
            {"value": '${source_event.missing | default(default(source_event.other, "last"))}'},
            {"value": "last"},
            id="default_nested_replacement",
        ),
        pytest.param(
            {"value": "${rule.id | default(0)}"},
            {"value": 42},
            id="default_static_present_field",
        ),
        pytest.param(
            {"value": '${rule.missing | default("its missing")}'},
            {"value": "its missing"},
            id="default_static_missing_field",
        ),
        pytest.param(
            {'${source_event.missing | default("key")}': 1},
            {"key": 1},
            id="default_in_key",
        ),
    ],
)
def test_compile_and_evaluate(mapping: JsonObject, expected: JsonObject) -> None:
    """Evaluate literal and templated mappings, including dotted output paths."""
    template = FieldTemplate.compile(
        mapping,
        static_context=STATIC_CONTEXT,
        runtime_roots=RUNTIME_ROOTS,
    )

    actual = template.evaluate(runtime_context=RUNTIME_CONTEXT)

    assert actual == expected
    _assert_value_types(actual, expected)


@pytest.mark.parametrize(
    ["mapping", "runtime_roots", "expected_exception", "match"],
    [
        pytest.param(
            {"nested": [{"${unknown.name}": 1}]},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Unknown context root",
            id="key_unknown_root",
        ),
        pytest.param(
            {"${rule.missing}": 1},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Cannot resolve lookup path",
            id="key_missing_static_field",
        ),
        pytest.param(
            {"nested": [{"${rule.missing | str}": 1}]},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Cannot resolve lookup path",
            id="key_missing_nested_converted_static_field",
        ),
        pytest.param(
            {"prefix ${rule.id}": 1},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "expected literal text or a dot",
            id="key_interpolation",
        ),
        pytest.param(
            {"${rule.id": 1},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Unexpected end of template",
            id="key_unclosed_expression",
        ),
        pytest.param(
            {"${rule.id}": 1},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Mapping keys must resolve to strings",
            id="key_static_int",
        ),
        pytest.param(
            {"${rule.optional}": 1},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Mapping keys must resolve to strings",
            id="key_static_null",
        ),
        pytest.param(
            {"${rule.defaults}": 1},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Mapping keys must resolve to strings",
            id="key_static_dict",
        ),
        pytest.param(
            {"${source_event.event.id}": 1},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "Mapping keys must resolve to strings",
            id="key_runtime_int",
        ),
        pytest.param(
            {"${source_event.enabled}": 1},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "Mapping keys must resolve to strings",
            id="key_runtime_bool",
        ),
        pytest.param(
            {"${source_event.optional}": 1},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "Mapping keys must resolve to strings",
            id="key_runtime_null",
        ),
        pytest.param(
            {"${source_event.event}": 1},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "Mapping keys must resolve to strings",
            id="key_runtime_dict",
        ),
        pytest.param(
            {"${target_event.name}": 1},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "Missing runtime context root",
            id="key_missing_runtime_root",
        ),
        pytest.param(
            {"nested": [{"${source_event.missing}": 1}]},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "Cannot resolve lookup path",
            id="key_missing_runtime_field",
        ),
        pytest.param(
            {"name": 1, r"\name": 2},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Conflicting mapping path",
            id="key_collision_escaped_literal",
        ),
        pytest.param(
            {"${rule.description}": 1, "Example rule": 2},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Conflicting mapping path",
            id="key_collision_static",
        ),
        pytest.param(
            {"${rule.id|str}": 1, "${rule.id | str}": 2},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Conflicting mapping path",
            id="key_collision_equivalent_expressions",
        ),
        pytest.param(
            {"${source_event.items.0}": 1, "first": 2},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "Duplicate resolved mapping key",
            id="key_collision_runtime",
        ),
        pytest.param(
            {"${source_event.event.id | str}": 1, "123": 2},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "Duplicate resolved mapping key",
            id="key_collision_converted",
        ),
        pytest.param(
            {"${rule.description}": "${source_event.event.id}", "Example rule": 2},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Conflicting mapping path",
            id="key_collision_static_keys_runtime_value",
        ),
        pytest.param(
            {"nested": [{"name": 1, r"\name": 2}]},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Conflicting mapping path",
            id="key_collision_nested_in_list",
        ),
        pytest.param(
            {"event.0": "hello world"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Numeric mapping path segment",
            id="numeric_output_segment_is_rejected",
        ),
        pytest.param(
            {r"event.\0": "hello world"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Numeric mapping path segment",
            id="escaped_numeric_output_segment_is_rejected",
        ),
        pytest.param(
            {"event.1": "second", "event.0": "first"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Numeric mapping path segment",
            id="numeric_output_siblings_are_rejected",
        ),
        pytest.param(
            {"event.0.name": "example"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Numeric mapping path segment",
            id="numeric_intermediate_output_segment_is_rejected",
        ),
        pytest.param(
            {"${concat('event.', '0') | dotted_field}": "hello world"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Numeric mapping path segment",
            id="folded_template_numeric_output_segment_is_rejected",
        ),
        pytest.param(
            {"0.test": "value"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Numeric mapping path segment",
            id="numeric_leading_output_segment_is_rejected",
        ),
        pytest.param(
            {r"\0.test": "value"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Numeric mapping path segment",
            id="escaped_numeric_leading_output_segment_is_rejected",
        ),
        pytest.param(
            {"${concat('0.', 'test') | dotted_field}": "value"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Numeric mapping path segment",
            id="folded_template_numeric_leading_output_segment_is_rejected",
        ),
        pytest.param(
            {"event": 1, "event.test": 2},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Conflicting mapping path",
            id="dotted_path_conflicts_with_parent",
        ),
        pytest.param(
            {"event.test": 2, "event": 1},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Conflicting mapping path",
            id="dotted_path_conflicts_with_parent_reversed",
        ),
        pytest.param(
            {"event": {"id": 1}, "event.test": 2},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Conflicting mapping path",
            id="dotted_path_conflicts_with_explicit_mapping",
        ),
        pytest.param(
            {"event.test": 2, "event": {}},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Conflicting mapping path",
            id="dotted_path_conflicts_with_empty_mapping_reversed",
        ),
        pytest.param(
            {"event.test": 1, "event.test.id": 2},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Conflicting mapping path.*event.*test",
            id="dotted_path_conflicts_with_deep_parent",
        ),
        pytest.param(
            {"event.test.id": 2, "event.test": None},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Conflicting mapping path.*event.*test",
            id="dotted_path_conflicts_with_deep_parent_reversed",
        ),
        pytest.param(
            {"event": "${source_event.event}", "event.test": 2},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Conflicting mapping path",
            id="dotted_path_conflicts_with_runtime_parent_value",
        ),
        pytest.param(
            {"${rule.output_path | dotted_field}": 1, "event.test": "${source_event.event.id}"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Conflicting mapping path",
            id="static_lookup_path_duplicates_literal_path",
        ),
        pytest.param(
            {"${concat('event.', 'test') | dotted_field}": 1, "event.test": 2},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Conflicting mapping path",
            id="folded_template_path_duplicates_literal_path",
        ),
        pytest.param(
            {"event.test": 1, "${concat('event')}": 2},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Conflicting mapping path",
            id="folded_template_path_overlaps_literal_path",
        ),
        pytest.param(
            {"outer": [{"event.test": 1, "${rule.output_path | dotted_field}": 2}]},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Conflicting mapping path",
            id="dotted_path_collision_in_nested_list",
        ),
        pytest.param(
            {"event.test": "${rule.missing}"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Cannot resolve lookup path",
            id="dotted_key_value_validation",
        ),
        pytest.param(
            {"event.test": "${str(1, 2)}"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Invalid arguments for function",
            id="dotted_key_value_signature_validation",
        ),
        pytest.param(
            {"event.${rule.description}": 1},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "expected literal text or a dot",
            id="expression_inside_literal_path_is_interpolation",
        ),
        pytest.param(
            {"${source_event.container_name}": {"id": 1}, "event.test": 2},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "Duplicate resolved mapping key",
            id="runtime_container_cannot_merge_with_known_container",
        ),
        pytest.param(
            {"event.test": 2, "${source_event.container_name}": {"id": 1}},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "Duplicate resolved mapping key",
            id="runtime_container_cannot_merge_with_known_container_reversed",
        ),
        pytest.param(
            {"event.test": 1, "${source_event.output_path | dotted_field}": 2},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "Conflicting|Duplicate",
            id="runtime_dotted_path_duplicates_known_destination",
        ),
        pytest.param(
            {"${source_event.output_path | dotted_field}": 2, "event": 1},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "Conflicting|Duplicate",
            id="runtime_dotted_path_overlaps_known_parent",
        ),
        pytest.param(
            {"event": {"id": 1}, "${source_event.output_path | dotted_field}": 2},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "Duplicate resolved mapping key",
            id="runtime_path_cannot_descend_into_explicit_mapping",
        ),
        pytest.param(
            {"${source_event.output_path | dotted_field}": 2, "event": {"id": 1}},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "Duplicate resolved mapping key",
            id="explicit_mapping_cannot_overwrite_runtime_container",
        ),
        pytest.param(
            {
                "${source_event.output_path | dotted_field}": 1,
                "${source_event.output_path | str | dotted_field}": 2,
            },
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "Duplicate resolved mapping key",
            id="runtime_paths_resolve_to_same_destination",
        ),
        pytest.param(
            {
                "${source_event.output_path | str | dotted_field}": 2,
                "${source_event.output_path | dotted_field}": 1,
            },
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "Duplicate resolved mapping key",
            id="runtime_paths_resolve_to_same_destination_reversed",
        ),
        pytest.param(
            {
                "${source_event.container_name}": {"id": 1},
                "${source_event.output_path | dotted_field}": 2,
            },
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "Duplicate resolved mapping key",
            id="runtime_child_path_cannot_descend_into_runtime_parent_value",
        ),
        pytest.param(
            {
                "${source_event.output_path | dotted_field}": 2,
                "${source_event.container_name}": {"id": 1},
            },
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "Duplicate resolved mapping key",
            id="runtime_parent_value_cannot_overwrite_runtime_child_path",
        ),
        pytest.param(
            {"${source_event.numeric_path | dotted_field}": "value"},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "Numeric mapping path segment",
            id="runtime_numeric_output_segment_is_rejected",
        ),
        pytest.param(
            {"${source_event.numeric_prefix_path | dotted_field}": "value"},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "Numeric mapping path segment",
            id="runtime_numeric_leading_output_segment_is_rejected",
        ),
        pytest.param(
            {"${source_event.escaped_numeric_path | dotted_field}": "value"},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "Numeric mapping path segment",
            id="runtime_escaped_numeric_output_segment_is_rejected",
        ),
        pytest.param(
            {"${source_event.escaped_numeric_prefix_path | dotted_field}": "value"},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "Numeric mapping path segment",
            id="runtime_escaped_numeric_leading_output_segment_is_rejected",
        ),
        pytest.param(
            {"${source_event.empty_list}": 1},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "must not resolve to an empty list",
            id="runtime_empty_list_key_is_rejected",
        ),
        pytest.param(
            {"${rule.empty_list}": 1},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "must not resolve to an empty list",
            id="static_empty_list_key_is_rejected",
        ),
        pytest.param(
            {"${source_event.int_list}": 1},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "must contain only strings, got int",
            id="runtime_non_string_list_key_is_rejected",
        ),
        pytest.param(
            {"${source_event.url}": 1, "${source_event.url_list}": 2},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "Duplicate resolved mapping key",
            id="string_and_single_item_list_key_collide",
        ),
        pytest.param(
            {"${source_event.event.id | dotted_field}": 1},
            RUNTIME_ROOTS,
            FieldTemplateFunctionError,
            "expected a string",
            id="dotted_field_requires_string",
        ),
        pytest.param(
            {"value": "text\\"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Trailing backslash",
            id="trailing_backslash",
        ),
        pytest.param(
            {"value": "${source_event.id"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Unexpected end of template",
            id="unclosed_expression",
        ),
        pytest.param(
            {"value": "${source_event.${id}}"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Expected TEXT, got EXPRESSION_START",
            id="nested_expression",
        ),
        pytest.param(
            {"value": "${}"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Expected a lookup or function call",
            id="empty_expression",
        ),
        pytest.param(
            {"value": "${source_event}"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Expected at least one field name",
            id="root_without_field",
        ),
        pytest.param(
            {"value": "${source_event..id}"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Expected TEXT",
            id="empty_path_segment",
        ),
        pytest.param(
            {"value": "${source_event.id.}"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Expected TEXT",
            id="trailing_dot",
        ),
        pytest.param(
            {"value": "${source_event. id}"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Expected TEXT",
            id="space_after_dot",
        ),
        pytest.param(
            {"value": "${source_event.id|}"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Expected TEXT",
            id="empty_conversion",
        ),
        pytest.param(
            {"value": "${source_event.id|unknown}"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Unknown function 'unknown'",
            id="unknown_conversion",
        ),
        pytest.param(
            {"value": "${source_event.id|str|}"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Expected TEXT",
            id="missing_function_after_second_pipe",
        ),
        pytest.param(
            {"value": "${ 24 }"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Expected a lookup or function call",
            id="bare_integer_is_not_an_expression",
        ),
        pytest.param(
            {"value": '${ "hello world" }'},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Expected a lookup or function call",
            id="bare_string_is_not_an_expression",
        ),
        pytest.param(
            {"value": "prefix ${source_event.id}"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "interpolation is not supported",
            id="prefixed_expression",
        ),
        pytest.param(
            {"value": "${source_event.id}suffix"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "after the expression",
            id="suffix_after_lookup",
        ),
        pytest.param(
            {"value": "${source_event.id|str}suffix"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "after the expression",
            id="suffix_after_conversion",
        ),
        pytest.param(
            {"value": "${source_event.id|str}${rule.id}"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "after the expression",
            id="second_expression",
        ),
        pytest.param(
            {"value": "${unknown.id}"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Unknown context root 'unknown'",
            id="unknown_root",
        ),
        pytest.param(
            {"value": "${rule.missing}"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "in static context root 'rule'",
            id="missing_static_field",
        ),
        pytest.param(
            {"value": "${rule.id.child}"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "in static context root 'rule'",
            id="static_scalar_traversal",
        ),
        pytest.param(
            {"nested": [{"value": "${rule.missing|str}"}]},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "in static context root 'rule'",
            id="validation_visits_nested_conversion",
        ),
        pytest.param(
            {},
            {"rule"},
            FieldTemplateConfigError,
            "overlapping roots: .*rule",
            id="overlapping_roots_even_without_lookups",
        ),
        pytest.param(
            [],
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Template root must be a mapping",
            id="root_must_be_mapping",
        ),
        pytest.param(
            {"nested": [{1: "value"}]},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Mapping keys must be strings",
            id="nested_mapping_key_must_be_string",
        ),
        pytest.param(
            {"nested": [{"value": "${target_event.id}"}]},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "Missing runtime context root 'target_event'",
            id="missing_runtime_root",
        ),
        pytest.param(
            {"nested": [{"value": "${source_event.missing}"}]},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "in runtime context root 'source_event'",
            id="missing_runtime_field",
        ),
        pytest.param(
            {"nested": [{"value": "${source_event.missing|str}"}]},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "in runtime context root 'source_event'",
            id="missing_converted_field",
        ),
        pytest.param(
            {"nested": [{"value": "${source_event.event.id.child}"}]},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "in runtime context root 'source_event'",
            id="runtime_scalar_traversal",
        ),
        pytest.param(
            {"nested": [{"value": "${source_event.items.99}"}]},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "in runtime context root 'source_event'",
            id="runtime_index_out_of_bounds",
        ),
        pytest.param(
            {"value": '${unknown.id | default("its missing")}'},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Unknown context root",
            id="default_unknown_root",
        ),
        pytest.param(
            {"value": "${source_event.missing | default(rule.missing)}"},
            RUNTIME_ROOTS,
            FieldTemplateConfigError,
            "Cannot resolve lookup path",
            id="default_missing_static_replacement",
        ),
        pytest.param(
            {"value": '${target_event.id | default("its missing")}'},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "Missing runtime context root 'target_event'",
            id="default_missing_runtime_root",
        ),
        pytest.param(
            {"value": "${source_event.event.id | default(source_event.missing)}"},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "in runtime context root 'source_event'",
            id="default_missing_runtime_replacement",
        ),
        pytest.param(
            {"value": '${source_event.missing | str | default("its missing")}'},
            RUNTIME_ROOTS,
            FieldTemplateEvaluationError,
            "in runtime context root 'source_event'",
            id="default_does_not_cover_nested_call",
        ),
    ],
)
def test_compile_and_evaluate_errors(
    mapping,
    runtime_roots: Collection[str],
    expected_exception: type[Exception],
    match: str,
) -> None:
    """Reject invalid templates at compilation or evaluation according to their phase."""
    if expected_exception is FieldTemplateConfigError:
        with pytest.raises(expected_exception, match=match):
            FieldTemplate.compile(
                mapping, static_context=STATIC_CONTEXT, runtime_roots=runtime_roots
            )
    else:
        template = FieldTemplate.compile(
            mapping, static_context=STATIC_CONTEXT, runtime_roots=runtime_roots
        )
        with pytest.raises(expected_exception, match=match):
            template.evaluate(runtime_context=RUNTIME_CONTEXT)


@pytest.mark.parametrize(
    ["source", "message", "position"],
    [
        pytest.param("\\", "Trailing backslash", 0, id="escape_at_start"),
        pytest.param("text\\", "Trailing backslash", 4, id="escape_in_text"),
        pytest.param('${f("abc' + "\\", "Trailing backslash", 8, id="escape_in_string"),
        pytest.param('${ "bla }', "Unclosed string", 3, id="unclosed_string"),
        pytest.param('prefix ${ "bla }', "Unclosed string", 10, id="full_source_offset"),
        pytest.param(
            "${source_event.${id}}",
            "Expected TEXT, got EXPRESSION_START",
            15,
            id="nested_expression",
        ),
        pytest.param(
            "${f(,)}",
            "Expected a literal, lookup or function call",
            4,
            id="invalid_argument",
        ),
        pytest.param("${}", "Expected a lookup or function call", 2, id="empty_expression"),
        pytest.param("${rule.id", "Unexpected end of template", None, id="unknown_eof_position"),
        pytest.param(
            "${unknown.id}", "Unknown context root", None, id="validation_without_position"
        ),
    ],
)
def test_config_error_position(source: str, message: str, position: int | None) -> None:
    """Configuration errors carry source offsets separately from their messages."""
    with pytest.raises(FieldTemplateConfigError, match=message) as error:
        FieldTemplate.compile(
            {"nested": [{"value": source}]},
            static_context=STATIC_CONTEXT,
            runtime_roots=RUNTIME_ROOTS,
        )

    assert error.value.position == position
    assert error.value.message == str(error.value)
    assert "at position" not in str(error.value)


@pytest.mark.parametrize("foldable", [False, True])
@pytest.mark.parametrize(
    ["expression", "expected", "constant", "call_count"],
    [
        pytest.param("${f(42)}", 42, True, 1, id="integer_argument"),
        pytest.param("${f(-20)}", -20, True, 1, id="negative_integer"),
        pytest.param("${f(+20)}", 20, True, 1, id="positive_sign"),
        pytest.param("${f(123_456)}", 123456, True, 1, id="integer_separators"),
        pytest.param("${f(1.25)}", 1.25, True, 1, id="float_argument"),
        pytest.param("${f(-1.25)}", -1.25, True, 1, id="negative_float"),
        pytest.param("${f(1e3)}", 1000.0, True, 1, id="scientific_integer"),
        pytest.param("${f(1.5E-3)}", 0.0015, True, 1, id="signed_exponent"),
        pytest.param("${f(1_234.5_6)}", 1234.56, True, 1, id="float_separators"),
        pytest.param("${f(true)}", True, True, 1, id="true_argument"),
        pytest.param("${f(False)}", False, True, 1, id="title_case_false"),
        pytest.param("${f(none)}", None, True, 1, id="none_argument"),
        pytest.param("${f(None)}", None, True, 1, id="title_case_none"),
        pytest.param('${f("123")}', "123", True, 1, id="quoted_number"),
        pytest.param("${f('false')}", "false", True, 1, id="quoted_boolean"),
        pytest.param('${f("")}', "", True, 1, id="empty_string"),
        pytest.param(
            '${f("} ${nested} | (),=.")}',
            "} ${nested} | (),=.",
            True,
            1,
            id="quoted_delimiters",
        ),
        pytest.param(r"""${f("a\"b\\c")}""", 'a"b\\c', True, 1, id="escaped_double_quote"),
        pytest.param(r"${f('a\'b')}", "a'b", True, 1, id="escaped_single_quote"),
        pytest.param("${f()}", None, True, 1, id="zero_arguments"),
        pytest.param("${f( )}", None, True, 1, id="empty_argument_whitespace"),
        pytest.param("${f(rule.id)}", 42, True, 1, id="static_lookup"),
        pytest.param("${f(source_event.event.id)}", 123, False, 1, id="runtime_lookup"),
        pytest.param("${f(source_event.items.0)}", "first", False, 1, id="numeric_path_segment"),
        pytest.param("${f(value=rule.id)}", 42, True, 1, id="static_kwargs_only"),
        pytest.param("${f(value=source_event.event.id)}", 123, False, 1, id="runtime_kwargs_only"),
        pytest.param(
            "${f(source_event.event.id, other=rule.id)}", [123, 42], False, 1, id="mixed_arguments"
        ),
        pytest.param(
            "${f(rule.id, other=source_event.event.id)}", [42, 123], False, 1, id="runtime_keyword"
        ),
        pytest.param("${f( value  =  rule.id )}", 42, True, 1, id="keyword_whitespace"),
        pytest.param("${f(f(rule.id))}", 42, True, 2, id="nested_static_calls"),
        pytest.param("${f(f(source_event.event.id))}", 123, False, 2, id="nested_runtime_calls"),
        pytest.param(
            "${source_event.event.id | f(other=rule.id)}", [123, 42], False, 1, id="piped_keyword"
        ),
        pytest.param("${source_event.event.id | f | str()}", "123", False, 1, id="pipe_chain"),
        pytest.param(
            "${f(value=source_event.event.id | str)}", "123", False, 1, id="pipe_in_argument"
        ),
        pytest.param("${str(f())}", "None", True, 1, id="outer_foldable_inner_dynamic"),
    ],
)
def test_function_calls(
    expression: str, expected: FieldValue, constant: bool, call_count: int, foldable: bool
) -> None:
    calls: list[tuple[FieldValue, FieldValue]] = []

    def f(value: FieldValue = None, other: FieldValue = None) -> FieldValue:
        calls.append((value, other))
        return value if other is None else [value, other]

    template = FieldTemplate.compile(
        {"nested": [{"value": expression}]},
        static_context=STATIC_CONTEXT,
        runtime_roots=RUNTIME_ROOTS,
        functions={
            "f": Function(f, foldable=foldable),
            "str": Function(lambda x: str(x), can_borrow_input=True, foldable=True),
        },
    )
    folded = constant and foldable
    assert len(calls) == (call_count if folded else 0)
    assert isinstance(template.root_operation, Constant) is folded

    for _ in range(2):
        actual = template.evaluate(runtime_context=RUNTIME_CONTEXT)
        expected_mapping: JsonObject = {"nested": [{"value": expected}]}
        assert actual == expected_mapping
        _assert_value_types(actual, expected_mapping)

    assert len(calls) == call_count * (1 if folded else 2)


def _bound(**arguments: object) -> FieldValue:
    """Report received arguments with ``MISSING`` replaced by a marker string."""

    def show(value: object) -> FieldValue:
        if value is MISSING:
            return "<missing>"
        if isinstance(value, dict):
            return {key: show(item) for key, item in value.items()}
        if isinstance(value, tuple):
            return [show(item) for item in value]
        return value  # type: ignore[return-value]

    return show(arguments)


def _positional_or_keyword(a, b, c=None, d=None, e=None):
    return _bound(a=a, b=b, c=c, d=d, e=e)


def _positional_only_with_kwargs(a, /, **kwargs):
    return _bound(a=a, kwargs=kwargs)


def _keyword_only(a=None, *, b=None):
    return _bound(a=a, b=b)


def _variadic_after_allowed(a, *rest):
    return _bound(a=a, rest=rest)


def _keyword_only_after_variadic(*rest, b=None):
    return _bound(rest=rest, b=b)


@pytest.mark.parametrize("foldable", [False, True])
@pytest.mark.parametrize(
    ["fn", "allowed", "expression", "expected"],
    [
        pytest.param(
            _positional_or_keyword,
            {"a", "c"},
            "${f(1, 2, b=3, d=5, e=4)}",
            (FieldTemplateConfigError, "multiple values for argument 'b'"),
            id="keyword_repeats_positional",
        ),
        pytest.param(
            _positional_or_keyword,
            {"a", "c"},
            "${source_event.missing | f(2, b=3)}",
            (FieldTemplateConfigError, "multiple values for argument 'b'"),
            id="piped_shift_makes_keyword_repeat_positional",
        ),
        pytest.param(
            _positional_or_keyword,
            {"a", "c"},
            "${f(source_event.missing, 2, c=source_event.missing)}",
            {"a": "<missing>", "b": 2, "c": "<missing>", "d": None, "e": None},
            id="allowed_positional_and_keyword",
        ),
        pytest.param(
            _positional_or_keyword,
            {"a", "c"},
            "${f(1, 2, source_event.missing)}",
            {"a": 1, "b": 2, "c": "<missing>", "d": None, "e": None},
            id="allowed_third_positional",
        ),
        pytest.param(
            _positional_or_keyword,
            {"a", "c"},
            "${source_event.missing | f(2, e=source_event.event.id)}",
            {"a": "<missing>", "b": 2, "c": None, "d": None, "e": 123},
            id="allowed_piped_first_positional",
        ),
        pytest.param(
            _positional_or_keyword,
            {"a", "c"},
            "${f(e=5, c=source_event.missing, b=2, a=source_event.missing)}",
            {"a": "<missing>", "b": 2, "c": "<missing>", "d": None, "e": 5},
            id="allowed_keywords_out_of_order",
        ),
        pytest.param(
            _positional_or_keyword,
            {"a", "c"},
            "${f(rule.missing, 2)}",
            {"a": "<missing>", "b": 2, "c": None, "d": None, "e": None},
            id="allowed_static_missing",
        ),
        pytest.param(
            _positional_or_keyword,
            {"a", "c"},
            "${f(1, source_event.missing)}",
            (FieldTemplateLookupError, "Cannot resolve lookup path"),
            id="disallowed_second_positional",
        ),
        pytest.param(
            _positional_or_keyword,
            {"a", "c"},
            "${f(source_event.missing, b=source_event.missing)}",
            (FieldTemplateLookupError, "Cannot resolve lookup path"),
            id="disallowed_keyword_next_to_allowed_positional",
        ),
        pytest.param(
            _positional_or_keyword,
            {"a", "c"},
            "${f(1, 2, d=source_event.missing)}",
            (FieldTemplateLookupError, "Cannot resolve lookup path"),
            id="disallowed_keyword",
        ),
        pytest.param(
            _positional_or_keyword,
            {"a", "c"},
            "${f(1, rule.missing)}",
            (FieldTemplateConfigError, "Cannot resolve lookup path"),
            id="disallowed_static_missing",
        ),
        pytest.param(
            _positional_or_keyword,
            {"a", "c"},
            "${f(source_event.missing | str, 2)}",
            (FieldTemplateLookupError, "Cannot resolve lookup path"),
            id="allowed_parameter_nested_lookup",
        ),
        pytest.param(
            _positional_or_keyword,
            {"a", "c"},
            "${f(1, 2, 3, 4, 5, source_event.missing)}",
            (FieldTemplateConfigError, "too many positional arguments"),
            id="too_many_positional",
        ),
        pytest.param(
            _positional_or_keyword,
            {"a", "c"},
            "${f(1, 2, z=source_event.missing)}",
            (FieldTemplateConfigError, "unexpected keyword argument 'z'"),
            id="unknown_keyword",
        ),
        pytest.param(
            _positional_only_with_kwargs,
            {"a"},
            "${f(source_event.missing)}",
            {"a": "<missing>", "kwargs": {}},
            id="allowed_positional_only",
        ),
        pytest.param(
            _positional_only_with_kwargs,
            {"a"},
            "${f(1, a=source_event.missing)}",
            (FieldTemplateLookupError, "Cannot resolve lookup path"),
            id="variadic_keyword_named_like_positional_only",
        ),
        pytest.param(
            _positional_only_with_kwargs,
            {"a"},
            "${f(source_event.missing, z=1)}",
            {"a": "<missing>", "kwargs": {"z": 1}},
            id="variadic_keyword_without_matching_parameter",
        ),
        pytest.param(
            _positional_only_with_kwargs,
            {"a"},
            "${f(a=1)}",
            (FieldTemplateConfigError, "Invalid arguments.*positional.only"),
            id="positional_only_passed_as_keyword",
        ),
        pytest.param(
            _keyword_only,
            {"b"},
            "${f(1, b=source_event.missing)}",
            {"a": 1, "b": "<missing>"},
            id="allowed_keyword_only",
        ),
        pytest.param(
            _keyword_only,
            {"b"},
            "${f(1, source_event.missing)}",
            (FieldTemplateConfigError, "too many positional arguments"),
            id="keyword_only_passed_positionally",
        ),
        pytest.param(
            _variadic_after_allowed,
            {"a"},
            "${f(source_event.missing, 1)}",
            {"a": "<missing>", "rest": [1]},
            id="allowed_before_variadic",
        ),
        pytest.param(
            _variadic_after_allowed,
            {"a"},
            "${f(1, source_event.missing)}",
            (FieldTemplateLookupError, "Cannot resolve lookup path"),
            id="variadic_positional",
        ),
        pytest.param(
            _keyword_only_after_variadic,
            {"b"},
            "${f(source_event.missing)}",
            (FieldTemplateLookupError, "Cannot resolve lookup path"),
            id="variadic_index_matches_keyword_only_position",
        ),
    ],
)
def test_function_argument_binding_with_missing(
    fn, allowed: set[str], expression: str, expected: object, foldable: bool
) -> None:
    def compile_and_evaluate() -> JsonObject:
        template = FieldTemplate.compile(
            {"value": expression},
            static_context=STATIC_CONTEXT,
            runtime_roots=RUNTIME_ROOTS,
            functions={
                "f": Function(fn, foldable=foldable, allowed_missing_params=frozenset(allowed)),
                "str": Function(lambda x: str(x), can_borrow_input=True, foldable=True),
            },
        )
        return template.evaluate(runtime_context=RUNTIME_CONTEXT)

    if isinstance(expected, tuple):
        exception, match = expected
        with pytest.raises(exception, match=match):
            compile_and_evaluate()
    else:
        assert compile_and_evaluate() == {"value": expected}


@pytest.mark.parametrize(
    ["expression", "phase", "expected_exception", "match"],
    [
        pytest.param(
            '${int("invalid")}',
            "compile",
            FieldTemplateConfigError,
            "Function 'int' failed during constant folding: ValueError:",
            id="folded_conversion_failure",
        ),
        pytest.param(
            "${lower(42)}",
            "compile",
            FieldTemplateConfigError,
            "Function 'lower' failed during constant folding: TypeError:",
            id="folded_type_failure",
        ),
        pytest.param(
            "${int(source_event.optional)}",
            "runtime",
            FieldTemplateFunctionError,
            "Function 'int' failed during evaluation: TypeError:",
            id="runtime_type_failure",
        ),
        pytest.param(
            "${int(source_event.event.id | str | concat('invalid'))}",
            "runtime",
            FieldTemplateFunctionError,
            "Function 'int' failed during evaluation: ValueError:",
            id="runtime_conversion_failure",
        ),
        pytest.param(
            "${str(int(source_event.optional))}",
            "runtime",
            FieldTemplateFunctionError,
            "Function 'int' failed during evaluation: TypeError:",
            id="nested_failure_retains_inner_function",
        ),
        pytest.param(
            "${str(source_event.missing)}",
            "runtime",
            FieldTemplateLookupError,
            "Cannot resolve",
            id="missing_argument_remains_lookup_error",
        ),
        pytest.param(
            "${str()}",
            "compile",
            FieldTemplateConfigError,
            "Invalid arguments.*missing",
            id="missing_argument",
        ),
        pytest.param(
            "${str(1, 2)}",
            "compile",
            FieldTemplateConfigError,
            "Invalid arguments.*too many positional",
            id="extra_argument",
        ),
        pytest.param(
            "${str(other=1)}",
            "compile",
            FieldTemplateConfigError,
            "Invalid arguments",
            id="unsupported_keyword",
        ),
        pytest.param(
            "${rule.id | str(x=2)}",
            "compile",
            FieldTemplateConfigError,
            "Invalid arguments.*multiple values",
            id="pipe_keyword_collision",
        ),
        pytest.param(
            "${str(x=1, x=2)}",
            "compile",
            FieldTemplateConfigError,
            "Duplicate keyword argument",
            id="duplicate_keyword",
        ),
        pytest.param(
            "${str(a-b=1)}",
            "compile",
            FieldTemplateConfigError,
            "Invalid keyword argument name",
            id="invalid_keyword",
        ),
        pytest.param(
            "${str(x=1, 2)}",
            "compile",
            FieldTemplateConfigError,
            "Positional arguments must precede",
            id="positional_after_keyword",
        ),
        pytest.param(
            "${str(1,)}",
            "compile",
            FieldTemplateConfigError,
            "Expected a literal",
            id="trailing_comma",
        ),
        pytest.param(
            "${str(,1)}",
            "compile",
            FieldTemplateConfigError,
            "Expected a literal",
            id="leading_comma",
        ),
        pytest.param(
            "${str(1 2)}",
            "compile",
            FieldTemplateConfigError,
            "Expected COMMA",
            id="missing_comma",
        ),
        pytest.param(
            "${str(x=)}",
            "compile",
            FieldTemplateConfigError,
            "Expected a literal",
            id="missing_keyword_value",
        ),
        pytest.param(
            "${str(1}",
            "compile",
            FieldTemplateConfigError,
            "Expected COMMA",
            id="missing_parenthesis",
        ),
        pytest.param(
            "${str (1)}",
            "compile",
            FieldTemplateConfigError,
            "Expected at least one field",
            id="space_before_parenthesis",
        ),
        pytest.param(
            "${rule.id | str (2)}",
            "compile",
            FieldTemplateConfigError,
            "Expected EXPRESSION_END",
            id="piped_space_before_parenthesis",
        ),
        pytest.param(
            "${str(unknown.id)}",
            "compile",
            FieldTemplateConfigError,
            "Unknown context root",
            id="nested_unknown_lookup",
        ),
        pytest.param(
            "${str(x=rule.missing)}",
            "compile",
            FieldTemplateConfigError,
            "Cannot resolve lookup path",
            id="missing_static_keyword",
        ),
        pytest.param(
            '${str("unfinished)}',
            "compile",
            FieldTemplateConfigError,
            "Unclosed string",
            id="unclosed_string",
        ),
        pytest.param(
            "${str()}",
            "validation",
            RuntimeError,
            "resolved Call.*during validation",
            id="compiled_node_in_validation",
        ),
        pytest.param(
            "${str()}",
            "compilation",
            RuntimeError,
            "resolved Call.*during compilation",
            id="compiled_node_in_compilation",
        ),
        pytest.param(
            "${str()}",
            "evaluation",
            RuntimeError,
            "unresolved ParsedCall.*during evaluation",
            id="parsed_node_in_evaluation",
        ),
    ],
)
def test_function_errors(
    expression: str, phase: str, expected_exception: type[Exception], match: str
) -> None:
    with pytest.raises(expected_exception, match=match) as caught:
        if phase == "compile":
            FieldTemplate.compile(
                {"value": expression}, static_context=STATIC_CONTEXT, runtime_roots=RUNTIME_ROOTS
            )
        elif phase == "validation":
            field_template._validate_operation(Call(Function(lambda: ""), (), {}), {}, (), {})
        elif phase == "compilation":
            Call(Function(lambda: ""), (), {}).compile({}, {})
        elif phase == "runtime":
            template = FieldTemplate.compile(
                {"value": expression}, static_context=STATIC_CONTEXT, runtime_roots=RUNTIME_ROOTS
            )
            template.evaluate(runtime_context=RUNTIME_CONTEXT)
        else:
            ParsedCall("str", (), {}).evaluate({})
    if "failed during" in match:
        assert isinstance(caught.value.__cause__, (ValueError, TypeError))
