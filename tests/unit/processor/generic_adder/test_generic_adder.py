# pylint: disable=protected-access
# pylint: disable=missing-docstring
# pylint: disable=unused-argument
# pylint: disable=too-many-arguments
import re
import typing
from copy import deepcopy

import pytest
import responses

from logprep.factory import Factory
from logprep.factory_error import InvalidResourcesError
from logprep.processor.base.exceptions import (
    ProcessingWarning,
)
from logprep.processor.generic_adder.processor import GenericAdder
from logprep.util.getter import HttpGetter
from tests.conftest import FIELD_VALUE_TEST_CASES, normalize_test_cases
from tests.unit.processor.base import BaseProcessorTestCase
from tests.utils import mock_env

RULES_DIR_MISSING = "tests/testdata/unit/generic_adder/rules_missing"
RULES_DIR_INVALID = "tests/testdata/unit/generic_adder/rules_invalid"
RULES_DIR_FIRST_EXISTING = "tests/testdata/unit/generic_adder/rules_first_existing"

example_test_cases = [
    pytest.param(
        {
            "filter": "*",
            "generic_adder": {
                "add_from_uri": {
                    "uri": "tests/testdata/unit/generic_adder/additions_file.yml",
                    "target_field": "uri_content",
                }
            },
        },
        {"event_id": 123},
        {
            "event_id": 123,
            "uri_content": {
                "some_added_field": "some value",
                "another_added_field": "another_value",
                "dotted.added.field": "yet_another_value",
            },
        },
        {
            "tests/testdata/unit/generic_adder/additions_file.yml": {
                "body": {
                    "some_added_field": "some value",
                    "another_added_field": "another_value",
                    "dotted.added.field": "yet_another_value",
                }
            }
        },
        id="Add from URI to target field",
    ),
    pytest.param(
        {
            "filter": "*",
            "generic_adder": {
                "add_from_uri": {
                    "uri": "https://values.example/api/tenants/${tenant.id}/enrichment",
                    "target_field": "enrichment",
                }
            },
        },
        {"tenant": {"id": "acme"}},
        {"tenant": {"id": "acme"}, "enrichment": {"risk": {"score": 7}}},
        {
            "https://values.example/api/tenants/acme/enrichment": {
                "body": {"risk": {"score": 7}},
            }
        },
        id="load event-specific HTTPS content from a fixed origin",
    ),
    pytest.param(
        {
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
        {"add_generic_test": "Test", "event_id": 123},
        {
            "add_generic_test": "Test",
            "event_id": 123,
            "some_added_field": "some value",
            "another_added_field": "another_value",
            "dotted": {"added": {"field": "yet_another_value"}},
        },
        id="Add from rule definition",
    ),
    pytest.param(
        {
            "filter": "*",
            "generic_adder": {
                "add_from_uri": {
                    "uri": "tests/testdata/unit/generic_adder/additions_list_1.yml",
                    "target_field": "enrichment.values",
                }
            },
        },
        {},
        {"enrichment": {"values": ["first_uri_value"]}},
        {
            "tests/testdata/unit/generic_adder/additions_list_1.yml": {
                "body": ["first_uri_value"],
            }
        },
        id="Add non-mapping URI response to dotted target field",
    ),
]


test_cases = normalize_test_cases(  # rule, event, expected, context
    *example_test_cases,
    pytest.param(
        {
            "filter": "*",
            "generic_adder": {
                "add": {"shared_field": {"from_inline_add": True}},
                "add_from_file": "additions_merge_1.yml",
                "merge_with_target": True,
            },
        },
        {},
        {
            "shared_field": {
                "from_inline_add": True,
                "from_first_source": True,
            }
        },
        {
            "additions_merge_1.yml": {
                "source": "tests/testdata/unit/generic_adder/additions_merge_1.yml"
            }
        },
        id="Merge same field from add and add_from_file",
    ),
    pytest.param(
        {
            "filter": "*",
            "generic_adder": {
                "add": {"shared_field": {"from_inline_add": True}},
                "add_from_uri": "additions_merge_1.yml",
                "merge_with_target": True,
            },
        },
        {},
        {
            "shared_field": {
                "from_inline_add": True,
                "from_first_source": True,
            }
        },
        {
            "additions_merge_1.yml": {
                "source": "tests/testdata/unit/generic_adder/additions_merge_1.yml"
            }
        },
        id="Merge same field from add and add_from_uri",
    ),
    pytest.param(
        {
            "filter": "*",
            "generic_adder": {
                "add_from_file": [
                    "additions_merge_1.yml",
                    "additions_merge_2.yml",
                ],
                "merge_with_target": True,
            },
        },
        {},
        {
            "shared_field": {
                "from_first_source": True,
                "from_second_source": True,
            }
        },
        {
            "additions_merge_1.yml": {
                "source": "tests/testdata/unit/generic_adder/additions_merge_1.yml"
            },
            "additions_merge_2.yml": {
                "source": "tests/testdata/unit/generic_adder/additions_merge_2.yml"
            },
        },
        id="Merge same field from two add_from_file sources",
    ),
    pytest.param(
        {
            "filter": "*",
            "generic_adder": {
                "add_from_uri": [
                    "./test_uri_path/additions_merge_1.yml",
                    "./test_uri_path/additions_merge_2.yml",
                ],
                "merge_with_target": True,
            },
        },
        {},
        {
            "shared_field": {
                "from_first_source": True,
                "from_second_source": True,
            }
        },
        {
            "./test_uri_path/additions_merge_1.yml": {
                "source": "tests/testdata/unit/generic_adder/additions_merge_1.yml"
            },
            "./test_uri_path/additions_merge_2.yml": {
                "source": "tests/testdata/unit/generic_adder/additions_merge_2.yml"
            },
        },
        id="Merge same field from two add_from_uri sources",
    ),
    pytest.param(
        {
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
        {},
        {"shared_list": ["inline_value", "first_uri_value", "second_uri_value"]},
        {
            "./test_uri_path/additions_list_1.yml": {
                "source": "tests/testdata/unit/generic_adder/additions_list_1.yml"
            },
            "./test_uri_path/additions_list_2.yml": {
                "source": "tests/testdata/unit/generic_adder/additions_list_2.yml"
            },
        },
        id="Merge lists from inline add and ordered URI sources",
    ),
    pytest.param(
        {
            "filter": "add_list_generic_test",
            "generic_adder": {"add_from_file": "additions_file.yml"},
        },
        {"add_list_generic_test": "Test", "event_id": 123},
        {
            "add_list_generic_test": "Test",
            "event_id": 123,
            "some_added_field": "some value",
            "another_added_field": "another_value",
            "dotted": {"added": {"field": "yet_another_value"}},
        },
        {
            "additions_file.yml": {
                "source": "tests/testdata/unit/generic_adder/additions_file.yml"
            },
        },
        id="Add from file",
    ),
    pytest.param(
        {
            "filter": "add_lists_one_generic_test",
            "generic_adder": {"add_from_file": ["additions_file.yml"]},
        },
        {"add_lists_one_generic_test": "Test", "event_id": 123},
        {
            "add_lists_one_generic_test": "Test",
            "event_id": 123,
            "some_added_field": "some value",
            "another_added_field": "another_value",
            "dotted": {"added": {"field": "yet_another_value"}},
        },
        {
            "additions_file.yml": {
                "source": "tests/testdata/unit/generic_adder/additions_file.yml"
            },
        },
        id="Add from file in list",
    ),
    pytest.param(
        {
            "filter": "add_lists_two_generic_test",
            "generic_adder": {
                "add_from_file": [
                    "additions_file.yml",
                    "additions_file_2.yml",
                ]
            },
        },
        {"add_lists_two_generic_test": "Test", "event_id": 123},
        {
            "add_lists_two_generic_test": "Test",
            "event_id": 123,
            "added_from_other_file": "some field from another file",
            "some_added_field": "some value",
            "another_added_field": "another_value",
            "dotted": {"added": {"field": "yet_another_value"}},
        },
        {
            "additions_file.yml": {
                "source": "tests/testdata/unit/generic_adder/additions_file.yml"
            },
            "additions_file_2.yml": {
                "source": "tests/testdata/unit/generic_adder/additions_file_2.yml"
            },
        },
        id="Add from two files",
    ),
    pytest.param(
        {
            "filter": "add_first_existing_generic_test",
            "generic_adder": {
                "add_from_file": [
                    "additions_file.yml",
                    "additions_file_2.yml",
                ],
                "only_first_existing_file": True,
            },
        },
        {"add_first_existing_generic_test": "Test", "event_id": 123},
        {
            "add_first_existing_generic_test": "Test",
            "event_id": 123,
            "some_added_field": "some value",
            "another_added_field": "another_value",
            "dotted": {"added": {"field": "yet_another_value"}},
        },
        {
            "additions_file.yml": {
                "source": "tests/testdata/unit/generic_adder/additions_file.yml"
            },
            "additions_file_2.yml": {
                "source": "tests/testdata/unit/generic_adder/additions_file_2.yml"
            },
        },
        id="Add from two files using only first existing file",
    ),
    pytest.param(
        {
            "filter": "add_first_existing_with_missing_generic_test",
            "generic_adder": {
                "add_from_file": [
                    "I_DO_NOT_EXIST",
                    "additions_file.yml",
                ],
                "only_first_existing_file": True,
            },
        },
        {
            "add_first_existing_with_missing_generic_test": "Test",
            "event_id": 123,
        },
        {
            "add_first_existing_with_missing_generic_test": "Test",
            "event_id": 123,
            "some_added_field": "some value",
            "another_added_field": "another_value",
            "dotted": {"added": {"field": "yet_another_value"}},
        },
        {
            "additions_file.yml": {
                "source": "tests/testdata/unit/generic_adder/additions_file.yml"
            },
        },
        id="Add from two files using only first existing file, but first file doesn't exist",
    ),
    pytest.param(
        {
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
        {
            "add_generic_test": "Test",
            "event_id": 123,
            "dotted": {"i_exist": "already"},
        },
        {
            "add_generic_test": "Test",
            "event_id": 123,
            "some_added_field": "some value",
            "another_added_field": "another_value",
            "dotted": {"added": {"field": "yet_another_value"}, "i_exist": "already"},
        },
        id="Add to existing dict without conflict",
    ),
    pytest.param(
        {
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
        {
            "add_generic_test": "Test",
            "event_id": 123,
            "some_added_field": "some_non_dict",
        },
        {
            "add_generic_test": "Test",
            "event_id": 123,
            "some_added_field": "some value",
            "another_added_field": "another_value",
            "dotted": {"added": {"field": "yet_another_value"}},
        },
        id="Add to existing with setting overwrite",
    ),
    pytest.param(
        {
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
        {"extend_generic_test": "Test", "event_id": 123, "some_added_field": []},
        {
            "extend_generic_test": "Test",
            "event_id": 123,
            "some_added_field": ["some value"],
            "another_added_field": "another_value",
            "dotted": {"added": {"field": "yet_another_value"}},
        },
        id="Extend list field with 'merge_with_target' enabled",
    ),
    pytest.param(
        {
            "filter": "*",
            "generic_adder": {
                "add": {
                    "some_added_field": ["some value"],
                },
            },
        },
        {"extend_generic_test": "Test"},
        {"extend_generic_test": "Test", "some_added_field": ["some value"]},
        id="Extend list field with 'merge_with_target' enabled",
    ),
    pytest.param(
        {
            "filter": "*",
            "generic_adder": {"add": {"bool_field": True}},
        },
        {"bool_value_test": "Test"},
        {"bool_value_test": "Test", "bool_field": True},
        id="Add bool value",
    ),
    pytest.param(
        {
            "filter": "*",
            "generic_adder": {"add": {"string_field": "123"}},
        },
        {"string_value_test": "Test"},
        {"string_value_test": "Test", "string_field": "123"},
        id="Add string value",
    ),
    pytest.param(
        {
            "filter": "*",
            "generic_adder": {"add": {"integer_field": 123}},
        },
        {"integer_value_test": "Test"},
        {"integer_value_test": "Test", "integer_field": 123},
        id="Add integer value",
    ),
    pytest.param(
        {"filter": "*", "generic_adder": {"add": {"float_field": 12.3}}},
        {"float_value_test": "Test"},
        {"float_value_test": "Test", "float_field": 12.3},
        id="Add float value",
    ),
    *[
        pytest.param(
            {"filter": "*", "generic_adder": {"add": {"some_field": test_case.values[0]}}},
            {"message": "Test"},
            {"message": "Test", "some_field": test_case.values[0]},
            id=f"Add single value: {test_case.id}",
        )
        for test_case in FIELD_VALUE_TEST_CASES
    ],
    pytest.param(
        {
            "filter": "add_list_generic_test",
            "generic_adder": {"add_from_file": "additions_file_escaping.yml"},
        },
        {"add_list_generic_test": "Test", "event_id": 123},
        {
            "add_list_generic_test": "Test",
            "event_id": 123,
            "comp\\lex.field": "value",
            "comp\\lex.quoted.field": "quoted",
            "comp\\lex.nested": {"field": 42},
            "nested": {"comp\\lex.field": 1337},
            "\\u\\0\\1\\x\\y": 1338,
        },
        {
            "additions_file_escaping.yml": {
                "source": "tests/testdata/unit/generic_adder/additions_file_escaping.yml"
            },
        },
        id="Add from file with escaping",
    ),
    pytest.param(
        {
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
        {
            "add_generic_test": "Test",
            "event_id": 123,
            "\\u\\0\\1\\x\\z": "whatever",
        },
        {
            "add_generic_test": "Test",
            "event_id": 123,
            "comp\\lex.field": "value",
            "comp\\lex.nested": {"field": 42},
            "nested": {"comp\\lex.field": 1337},
            "\\u\\0\\1\\x\\y": 1338,
            "\\u\\0\\1\\x\\z": "whatever",
        },
        id="Add from rule definition with escaping",
    ),
)

failure_test_cases = [
    pytest.param(
        {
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
        {
            "add_generic_test": "Test",
            "event_id": 123,
            "some_added_field": "some_non_dict",
        },
        {
            "add_generic_test": "Test",
            "event_id": 123,
            "some_added_field": "some_non_dict",
            "another_added_field": "another_value",
            "dotted": {"added": {"field": "yet_another_value"}},
            "tags": ["_generic_adder_failure"],
        },
        r"subfields existed and could not be extended: some_added_field",
        id="Add to existing value with 'overwrite_target' disabled",
    ),
    pytest.param(
        {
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
        {"extend_generic_test": "Test", "event_id": 123, "some_added_field": []},
        {
            "extend_generic_test": "Test",
            "event_id": 123,
            "some_added_field": [],
            "another_added_field": "another_value",
            "dotted": {"added": {"field": "yet_another_value"}},
            "tags": ["_generic_adder_failure"],
        },
        r"subfields existed and could not be extended: some_added_field",
        id="Extend list field with 'merge_with_target' disabled",
    ),
    pytest.param(
        {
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
        {"extend_generic_test": "Test", "event_id": 123, "some_added_field": "not_a_list"},
        {
            "extend_generic_test": "Test",
            "event_id": 123,
            "some_added_field": "not_a_list",
            "another_added_field": "another_value",
            "dotted": {"added": {"field": "yet_another_value"}},
            "tags": ["_generic_adder_failure"],
        },
        r"subfields existed and could not be extended: some_added_field",
        id="Extend list field with 'merge_with_target' enabled, but non-list target",
    ),
]

dynamic_uri_failure_test_cases = [
    pytest.param(
        {
            "filter": "*",
            "generic_adder": {
                "add_from_uri": {
                    "uri": "https://values.example/${tenant}",
                    "target_field": "enrichment",
                }
            },
        },
        {"tenant": ["not", "scalar"]},
        "value for dynamic URI field 'tenant' is not a scalar value",
        id="Reject non-scalar dynamic URI field",
    ),
]
invalid_setup_test_cases = [
    pytest.param(
        {
            "filter": "*",
            "generic_adder": {
                "add_from_uri": {
                    "uri": "tests/testdata/unit/generic_adder/${filename}.yml",
                    "target_field": "enrichment",
                }
            },
        },
        "Dynamic file URIs are not supported",
        id="Reject dynamic file URI",
    ),
]


class TestGenericAdder(BaseProcessorTestCase):

    CONFIG = {
        "type": "generic_adder",
        "rules": ["tests/testdata/unit/generic_adder/rules"],
    }

    @pytest.mark.parametrize("rule, event, expected, context", test_cases)
    def test_generic_adder_testcases(self, rule, event, expected, context, provision_context):
        provision_context(context)
        self._load_rule(rule)
        self.object.setup()
        self.object.process(event)
        assert event == expected

    @pytest.mark.parametrize("rule, event, expected, error_message", failure_test_cases)
    def test_generic_adder_testcases_failure_handling(self, rule, event, expected, error_message):
        self._load_rule(rule)
        result = self.object.process(event)
        assert len(result.warnings) == 1
        assert re.match(rf".*FieldExistsWarning.*{error_message}", str(result.warnings[0]))
        assert event == expected

    @pytest.mark.parametrize("rule, event, error_message", dynamic_uri_failure_test_cases)
    def test_dynamic_uri_failure_handling(self, rule, event, error_message):
        self._load_rule(rule)
        self.object.setup()

        result = self.object.process(event)

        assert result.errors == []
        assert len(result.warnings) == 1
        assert error_message in str(result.warnings[0])
        assert event["tags"] == ["_generic_adder_failure"]

    @pytest.mark.parametrize("rule, error_message", invalid_setup_test_cases)
    def test_setup_failure_handling(self, rule, error_message):
        self._load_rule(rule)
        with pytest.raises(InvalidResourcesError, match=error_message):
            self.object.setup()

    def test_add_generic_fields_from_file_missing_and_existing_with_all_required(self):
        with pytest.raises(InvalidResourcesError, match=r"'I_DO_NOT_EXIST'.*No.*file"):
            config = deepcopy(self.CONFIG)
            config["rules"] = [RULES_DIR_MISSING]
            configuration = {"test_instance_name": config}
            Factory.create(configuration).setup()

    def test_add_generic_fields_from_file_invalid(self):
        config = deepcopy(self.CONFIG)
        config["rules"] = [RULES_DIR_INVALID]
        configuration = {"test processor": config}
        processor = Factory.create(configuration)
        processor.setup()

        result = processor.process({"add_list_invalid_generic_test": True})

        assert len(result.warnings) == 1
        assert isinstance(result.warnings[0], ProcessingWarning)
        assert "without target_field must contain a mapping" in str(result.warnings[0])

    def test_add_only_copies(self):
        instance = typing.cast(
            GenericAdder,
            self._create_test_instance(
                {
                    "some_generic_adder": {
                        "type": "generic_adder",
                        "rules": [
                            {
                                "filter": "*",
                                "generic_adder": {
                                    "add": {
                                        "some_list_field": ["some_value"],
                                        "some_dict_field": {"some_key": "some_value"},
                                    }
                                },
                            }
                        ],
                    }
                }
            ),
        )

        event = {}
        instance.process(event)

        rule_add = instance.rules[0].add({})

        assert event["some_list_field"] == ["some_value"]
        assert event["some_list_field"] is not rule_add["some_list_field"], "only copies in events"

        assert event["some_dict_field"] == {"some_key": "some_value"}
        assert event["some_dict_field"] is not rule_add["some_dict_field"], "only copies in events"

    @responses.activate
    def test_adds_response_from_event_templated_url(self):
        resolved_url = "https://values.example/acme"
        response_content = {"user": {"name": "Alice"}, "risk": {"score": 7}}
        responses.add(responses.GET, resolved_url, json=response_content)
        configuration = {
            "dynamic_generic_adder": {
                "type": "generic_adder",
                "rules": [
                    {
                        "filter": "*",
                        "generic_adder": {
                            "add_from_uri": {
                                "uri": "https://${GENERIC_ADDER_HOST}/${tenant.id}",
                                "target_field": "enrichment",
                            }
                        },
                    }
                ],
            }
        }

        with mock_env({"GENERIC_ADDER_HOST": "values.example"}):
            processor = typing.cast(GenericAdder, self._create_test_instance(configuration))
            processor.setup()

            first_event = {"tenant": {"id": "acme"}}
            second_event = {"tenant": {"id": "acme"}}
            first_result = processor.process(first_event)
            second_result = processor.process(second_event)

            processor.shut_down()

        assert first_result.errors == []
        assert second_result.errors == []
        assert first_event == {
            "tenant": {"id": "acme"},
            "enrichment": response_content,
        }
        assert second_event == first_event
        assert len(responses.calls) == 1
        assert responses.calls[0].request.url == resolved_url

    @responses.activate
    def test_shutdown_removes_dynamic_uri_callbacks(self):
        url = "https://values.example/acme"
        responses.add(responses.GET, url, json={"value": 1})
        processor = typing.cast(
            GenericAdder,
            self._create_test_instance(
                {
                    "dynamic_generic_adder": {
                        "type": "generic_adder",
                        "rules": [
                            {
                                "filter": "*",
                                "generic_adder": {
                                    "add_from_uri": {
                                        "uri": "https://values.example/${tenant}",
                                        "target_field": "enrichment",
                                    }
                                },
                            }
                        ],
                    }
                }
            ),
        )
        processor.setup()

        processor.process({"tenant": "acme"})

        shared = HttpGetter._target_to_data_caches[url]
        assert len(shared.callbacks) == 1
        assert len(shared.cleanup_callbacks) == 1

        processor.shut_down()

        assert shared.callbacks == []
        assert shared.cleanup_callbacks == []

    @responses.activate
    def test_dynamic_url_failure_is_event_scoped(self):
        failed_url = "https://values.example/acme"
        successful_url = "https://values.example/beta"
        responses.add(responses.GET, failed_url, status=500)
        responses.add(responses.GET, successful_url, json={"risk": {"score": 7}})
        processor = typing.cast(
            GenericAdder,
            self._create_test_instance(
                {
                    "dynamic_generic_adder": {
                        "type": "generic_adder",
                        "rules": [
                            {
                                "filter": "*",
                                "generic_adder": {
                                    "add_from_uri": {
                                        "uri": "https://values.example/${tenant}",
                                        "target_field": "enrichment",
                                    }
                                },
                            }
                        ],
                    }
                }
            ),
        )
        processor.setup()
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

        processor.shut_down()

    def test_missing_dynamic_url_field_adds_warning_without_clearing_event(self):
        processor = typing.cast(
            GenericAdder,
            self._create_test_instance(
                {
                    "dynamic_generic_adder": {
                        "type": "generic_adder",
                        "rules": [
                            {
                                "filter": "*",
                                "generic_adder": {
                                    "add_from_uri": {
                                        "uri": "https://values.example/${tenant.id}",
                                        "target_field": "enrichment",
                                    }
                                },
                            }
                        ],
                    }
                }
            ),
        )
        processor.setup()
        event = {"message": "preserved"}

        result = processor.process(event)

        assert result.errors == []
        assert len(result.warnings) == 1
        assert "missing event field 'tenant.id'" in str(result.warnings[0])
        assert event == {
            "message": "preserved",
            "tags": ["_generic_adder_failure"],
        }
