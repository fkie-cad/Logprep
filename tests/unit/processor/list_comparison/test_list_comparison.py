# pylint: disable=missing-docstring,too-many-lines,protected-access,duplicate-code
import json
import re
import time
from copy import deepcopy
from pathlib import Path
from unittest import mock

import pytest
import responses

from logprep.abc.processor import Processor
from logprep.factory_error import InvalidResourcesError
from logprep.processor.base.exceptions import (
    ProcessingWarning,
)
from logprep.processor.list_comparison.rule import ListComparisonRule
from logprep.util.defaults import ENV_NAME_LOGPREP_GETTER_CONFIG
from logprep.util.getter import (
    HttpGetter,
    RefreshableGetter,
    refresh_getters,
)
from tests.unit.processor.base import BaseProcessorTestCase
from tests.utils import (
    Endpoint,
    File,
    ProcessorFailureTestCase,
    ProcessorTestCase,
    Response,
    mock_env,
)

NOT_SET = object()
"""A sentinel object to indicate that a value has not been provided."""

LOCAL_BASE_PATH = "tests/testdata/unit/list_comparison/rules"
HTTP_BASE_PATH = "http://localhost/${LOGPREP_LIST}"
HTTP_DYNAMIC_BASE_PATH = "http://localhost/${tenant}/${LOGPREP_LIST}"


def _compare_sets(rule: ListComparisonRule, event: dict | None = None) -> dict[str, set]:
    """Materialize a rule's compare sets via its public ``iter_compare_sets`` API.

    Local and static lists are available with an empty event; dynamic lists
    require the event fields that resolve their target URI.
    """
    return dict(rule.iter_compare_sets(event or {}))


def _warning_str(warning) -> str:
    return f"{type(warning).__name__}: {warning}"


# Keep the rule's original relative path traversal when provisioning local lists.
example_test_cases: list[ProcessorTestCase] = [
    ProcessorTestCase(
        id="single value is found in the list",
        rule={
            "filter": "user",
            "list_comparison": {
                "source_fields": ["user"],
                "target_field": "user_results",
                "list_file_paths": ["../lists/user_list.txt"],
                "list_search_base_path": LOCAL_BASE_PATH,
            },
        },
        event={"user": "Franz"},
        expected={"user": "Franz", "user_results": {"in_list": ["user_list.txt"]}},
        context=[
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/user_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/user_list.txt",
            ),
        ],
    ),
    ProcessorTestCase(
        id="single value is not found in the list",
        rule={
            "filter": "user",
            "list_comparison": {
                "source_fields": ["user"],
                "target_field": "user_results",
                "list_file_paths": ["../lists/user_list.txt"],
                "list_search_base_path": LOCAL_BASE_PATH,
            },
        },
        event={"user": "Charlotte"},
        expected={"user": "Charlotte", "user_results": {"not_in_list": ["user_list.txt"]}},
        context=[
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/user_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/user_list.txt",
            ),
        ],
    ),
    ProcessorTestCase(
        id="one value of a list source is found in the list",
        rule={
            "filter": "users",
            "list_comparison": {
                "source_fields": ["users"],
                "target_field": "user_results",
                "list_file_paths": ["../lists/user_list.txt"],
                "list_search_base_path": LOCAL_BASE_PATH,
            },
        },
        event={"users": ["Charlotte", "Franz"]},
        expected={"users": ["Charlotte", "Franz"], "user_results": {"in_list": ["user_list.txt"]}},
        context=[
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/user_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/user_list.txt",
            ),
        ],
    ),
    ProcessorTestCase(
        id="value is found in one of two lists",
        rule={
            "filter": "system",
            "list_comparison": {
                "source_fields": ["system"],
                "target_field": "results",
                "list_file_paths": ["../lists/user_list.txt", "../lists/system_list.txt"],
                "list_search_base_path": LOCAL_BASE_PATH,
            },
        },
        event={"system": "Alpha"},
        expected={"system": "Alpha", "results": {"in_list": ["system_list.txt"]}},
        context=[
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/user_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/user_list.txt",
            ),
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/system_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/system_list.txt",
            ),
        ],
    ),
    ProcessorTestCase(
        id="value is found in both of two lists",
        rule={
            "filter": "system",
            "list_comparison": {
                "source_fields": ["system"],
                "target_field": "results",
                "list_file_paths": ["../lists/user_list.txt", "../lists/system_list.txt"],
                "list_search_base_path": LOCAL_BASE_PATH,
            },
        },
        event={"system": "Franz"},
        expected={"system": "Franz", "results": {"in_list": ["user_list.txt", "system_list.txt"]}},
        context=[
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/user_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/user_list.txt",
            ),
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/system_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/system_list.txt",
            ),
        ],
    ),
    ProcessorTestCase(
        id="dotted target field is created",
        rule={
            "filter": "user",
            "list_comparison": {
                "source_fields": ["user"],
                "target_field": "dotted.user_results",
                "list_file_paths": ["../lists/user_list.txt"],
                "list_search_base_path": LOCAL_BASE_PATH,
            },
        },
        event={"user": "Franz"},
        expected={"user": "Franz", "dotted": {"user_results": {"in_list": ["user_list.txt"]}}},
        context=[
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/user_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/user_list.txt",
            ),
        ],
    ),
    ProcessorTestCase(
        id="source field is deleted when configured",
        rule={
            "filter": "user",
            "list_comparison": {
                "source_fields": ["user"],
                "target_field": "user_results",
                "list_file_paths": ["../lists/user_list.txt"],
                "list_search_base_path": LOCAL_BASE_PATH,
                "delete_source_fields": True,
            },
        },
        event={"user": "Franz"},
        expected={"user_results": {"in_list": ["user_list.txt"]}},
        context=[
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/user_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/user_list.txt",
            ),
        ],
    ),
    ProcessorTestCase(
        id="list_paths mapping reports the configured name on match",
        rule={
            "filter": "user",
            "list_comparison": {
                "source_fields": ["user"],
                "target_field": "user_results",
                "list_paths": {"KNOWN_USERS": "../lists/user_list.txt"},
                "list_search_base_path": LOCAL_BASE_PATH,
            },
        },
        event={"user": "Franz"},
        expected={"user": "Franz", "user_results": {"in_list": ["KNOWN_USERS"]}},
        context=[
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/user_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/user_list.txt",
            ),
        ],
    ),
    ProcessorTestCase(
        id="http list, value found",
        rule={
            "filter": "user",
            "list_comparison": {
                "source_fields": ["user"],
                "target_field": "user_results",
                "list_file_paths": ["users/blocked"],
                "list_search_base_path": "https://api.example/lists/${LOGPREP_LIST}",
            },
        },
        event={"user": "Franz"},
        expected={"user": "Franz", "user_results": {"in_list": ["users/blocked"]}},
        context=[
            Endpoint(
                url="https://api.example/lists/users/blocked",
                body="# a comment\nFranz\nAlpha\nBeta\n",
            ),
        ],
    ),
    ProcessorTestCase(
        id="dynamic http list resolved from event field",
        rule={
            "filter": "user",
            "list_comparison": {
                "source_fields": ["user"],
                "target_field": "user_results",
                "list_paths": {"BLOCKED_USERS": "blocked"},
                "list_search_base_path": "https://api.example/lists/${tenant}/${LOGPREP_LIST}",
            },
        },
        event={"tenant": "acme", "user": "Franz"},
        expected={
            "tenant": "acme",
            "user": "Franz",
            "user_results": {"in_list": ["BLOCKED_USERS"]},
        },
        context=[
            Endpoint(
                url="https://api.example/lists/acme/blocked",
                body="# a comment\nFranz\nAlpha\nBeta\n",
            ),
        ],
    ),
    ProcessorTestCase(
        id="dynamic variable in list_paths resolved from event field",
        rule={
            "filter": "user",
            "list_comparison": {
                "source_fields": ["user"],
                "target_field": "user_results",
                "list_paths": {"BLOCKED_USERS": "${tenant}/blocked"},
                "list_search_base_path": "https://api.example/lists/${LOGPREP_LIST}",
            },
        },
        event={"tenant": "acme", "user": "Charlotte"},
        expected={
            "tenant": "acme",
            "user": "Charlotte",
            "user_results": {"not_in_list": ["BLOCKED_USERS"]},
        },
        context=[
            Endpoint(
                url="https://api.example/lists/acme/blocked",
                body="# a comment\nFranz\nAlpha\nBeta\n",
            ),
        ],
    ),
]


test_cases: list[ProcessorTestCase] = [
    *example_test_cases,
    ProcessorTestCase(
        id="comment lines in the list are ignored",
        rule={
            "filter": "user",
            "list_comparison": {
                "source_fields": ["user"],
                "target_field": "user_results",
                "list_file_paths": ["../lists/user_list.txt"],
                "list_search_base_path": LOCAL_BASE_PATH,
            },
        },
        event={"user": "# This is a doc string for testing"},
        expected={
            "user": "# This is a doc string for testing",
            "user_results": {"not_in_list": ["user_list.txt"]},
        },
        context=[
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/user_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/user_list.txt",
            ),
        ],
    ),
    ProcessorTestCase(
        id="no value of a list source is found in the list",
        rule={
            "filter": "users",
            "list_comparison": {
                "source_fields": ["users"],
                "target_field": "user_results",
                "list_file_paths": ["../lists/user_list.txt"],
                "list_search_base_path": LOCAL_BASE_PATH,
            },
        },
        event={"users": ["Charlotte", "Omega"]},
        expected={
            "users": ["Charlotte", "Omega"],
            "user_results": {"not_in_list": ["user_list.txt"]},
        },
        context=[
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/user_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/user_list.txt",
            ),
        ],
    ),
    ProcessorTestCase(
        id="value is found in neither of two lists",
        rule={
            "filter": "system",
            "list_comparison": {
                "source_fields": ["system"],
                "target_field": "results",
                "list_file_paths": ["../lists/user_list.txt", "../lists/system_list.txt"],
                "list_search_base_path": LOCAL_BASE_PATH,
            },
        },
        event={"system": "Gamma"},
        expected={
            "system": "Gamma",
            "results": {"not_in_list": ["user_list.txt", "system_list.txt"]},
        },
        context=[
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/user_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/user_list.txt",
            ),
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/system_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/system_list.txt",
            ),
        ],
    ),
    ProcessorTestCase(
        id="dotted source subfield is resolved",
        rule={
            "filter": "channel",
            "list_comparison": {
                "source_fields": ["channel.type"],
                "target_field": "channel_results",
                "list_file_paths": ["../lists/user_list.txt", "../lists/system_list.txt"],
                "list_search_base_path": LOCAL_BASE_PATH,
            },
        },
        event={"channel": {"type": "fast"}},
        expected={
            "channel": {"type": "fast"},
            "channel_results": {"not_in_list": ["user_list.txt", "system_list.txt"]},
        },
        context=[
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/user_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/user_list.txt",
            ),
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/system_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/system_list.txt",
            ),
        ],
    ),
    ProcessorTestCase(
        id="deeply dotted target field is created",
        rule={
            "filter": "user",
            "list_comparison": {
                "source_fields": ["user"],
                "target_field": "deeply.nested.user_results",
                "list_file_paths": ["../lists/user_list.txt"],
                "list_search_base_path": LOCAL_BASE_PATH,
            },
        },
        event={"user": "Franz"},
        expected={
            "user": "Franz",
            "deeply": {"nested": {"user_results": {"in_list": ["user_list.txt"]}}},
        },
        context=[
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/user_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/user_list.txt",
            ),
        ],
    ),
    ProcessorTestCase(
        id="empty list yields not_in_list",
        rule={
            "filter": "user",
            "list_comparison": {
                "source_fields": ["user"],
                "target_field": "user_results",
                "list_file_paths": ["../lists/empty_list.txt"],
                "list_search_base_path": LOCAL_BASE_PATH,
            },
        },
        event={"user": "Franz"},
        expected={"user": "Franz", "user_results": {"not_in_list": ["empty_list.txt"]}},
        context=[
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/empty_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/empty_list.txt",
            ),
        ],
    ),
    ProcessorTestCase(
        id="existing in_list target field is extended",
        rule={
            "filter": "user",
            "list_comparison": {
                "source_fields": ["user"],
                "target_field": "dotted.user_results",
                "list_file_paths": ["../lists/user_list.txt"],
                "list_search_base_path": LOCAL_BASE_PATH,
            },
        },
        event={"user": "Franz", "dotted": {"user_results": {"in_list": ["already_present"]}}},
        expected={
            "user": "Franz",
            "dotted": {"user_results": {"in_list": ["already_present", "user_list.txt"]}},
        },
        context=[
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/user_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/user_list.txt",
            ),
        ],
    ),
    ProcessorTestCase(
        id="sibling target subfield is preserved",
        rule={
            "filter": "user",
            "list_comparison": {
                "source_fields": ["user"],
                "target_field": "dotted.user_results",
                "list_file_paths": ["../lists/user_list.txt"],
                "list_search_base_path": LOCAL_BASE_PATH,
            },
        },
        event={
            "user": "Franz",
            "dotted": {"preexistent_output_field": {"in_list": ["already_present"]}},
        },
        expected={
            "user": "Franz",
            "dotted": {
                "preexistent_output_field": {"in_list": ["already_present"]},
                "user_results": {"in_list": ["user_list.txt"]},
            },
        },
        context=[
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/user_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/user_list.txt",
            ),
        ],
    ),
    ProcessorTestCase(
        id="matching list is reported once even with multiple matching values",
        rule={
            "filter": "users",
            "list_comparison": {
                "source_fields": ["users"],
                "target_field": "user_results",
                "list_file_paths": ["../lists/system_list.txt", "../lists/user_list.txt"],
                "list_search_base_path": LOCAL_BASE_PATH,
            },
        },
        event={"users": ["Franz", "Alpha"]},
        expected={
            "users": ["Franz", "Alpha"],
            "user_results": {"in_list": ["system_list.txt", "user_list.txt"]},
        },
        context=[
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/system_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/system_list.txt",
            ),
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/user_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/user_list.txt",
            ),
        ],
    ),
    ProcessorTestCase(
        id="list_paths mapping reports the configured name on no match",
        rule={
            "filter": "user",
            "list_comparison": {
                "source_fields": ["user"],
                "target_field": "user_results",
                "list_paths": {"KNOWN_USERS": "../lists/user_list.txt"},
                "list_search_base_path": LOCAL_BASE_PATH,
            },
        },
        event={"user": "Charlotte"},
        expected={"user": "Charlotte", "user_results": {"not_in_list": ["KNOWN_USERS"]}},
        context=[
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/user_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/user_list.txt",
            ),
        ],
    ),
    ProcessorTestCase(
        id="http list_paths mapping, value not found",
        rule={
            "filter": "user",
            "list_comparison": {
                "source_fields": ["user"],
                "target_field": "user_results",
                "list_paths": {"BLOCKED_USERS": "users/blocked"},
                "list_search_base_path": "https://api.example/lists/${LOGPREP_LIST}",
            },
        },
        event={"user": "Charlotte"},
        expected={"user": "Charlotte", "user_results": {"not_in_list": ["BLOCKED_USERS"]}},
        context=[
            Endpoint(
                url="https://api.example/lists/users/blocked",
                body="# a comment\nFranz\nAlpha\nBeta\n",
            ),
        ],
    ),
    ProcessorTestCase(
        id="dynamic variable in list_file_paths resolved from event field",
        rule={
            "filter": "user",
            "list_comparison": {
                "source_fields": ["user"],
                "target_field": "user_results",
                "list_file_paths": ["${tenant}/blocked"],
                "list_search_base_path": "https://api.example/lists/${LOGPREP_LIST}",
            },
        },
        event={"tenant": "acme", "user": "Franz"},
        expected={
            "tenant": "acme",
            "user": "Franz",
            "user_results": {"in_list": ["${tenant}/blocked"]},
        },
        context=[
            Endpoint(
                url="https://api.example/lists/acme/blocked",
                body="# a comment\nFranz\nAlpha\nBeta\n",
            ),
        ],
    ),
    ProcessorTestCase(
        id="dotted event field in list_search_base_path",
        rule={
            "filter": "user",
            "list_comparison": {
                "source_fields": ["user"],
                "target_field": "user_results",
                "list_file_paths": ["blocked"],
                "list_search_base_path": "https://api.example/lists/${tenant.id}/${LOGPREP_LIST}",
            },
        },
        event={"tenant": {"id": "acme"}, "user": "Franz"},
        expected={
            "tenant": {"id": "acme"},
            "user": "Franz",
            "user_results": {"in_list": ["blocked"]},
        },
        context=[
            Endpoint(
                url="https://api.example/lists/acme/blocked",
                body="# a comment\nFranz\nAlpha\nBeta\n",
            ),
        ],
    ),
    ProcessorTestCase(
        id="dotted event field in list_file_paths",
        rule={
            "filter": "user",
            "list_comparison": {
                "source_fields": ["user"],
                "target_field": "user_results",
                "list_file_paths": ["${tenant.id}/blocked"],
                "list_search_base_path": "https://api.example/lists/${LOGPREP_LIST}",
            },
        },
        event={"tenant": {"id": "acme"}, "user": "Franz"},
        expected={
            "tenant": {"id": "acme"},
            "user": "Franz",
            "user_results": {"in_list": ["${tenant.id}/blocked"]},
        },
        context=[
            Endpoint(
                url="https://api.example/lists/acme/blocked",
                body="# a comment\nFranz\nAlpha\nBeta\n",
            ),
        ],
    ),
    ProcessorTestCase(
        id="dynamic list path keeps the HTTP origin fixed",
        rule={
            "filter": "user",
            "list_comparison": {
                "source_fields": ["user"],
                "target_field": "user_results",
                "list_paths": {"BLOCKED_USERS": "tenants/${tenant.id}/users/blocked"},
                "list_search_base_path": "https://lists.example/api/${LOGPREP_LIST}",
            },
        },
        event={"tenant": {"id": "acme"}, "user": "Charlotte"},
        expected={
            "tenant": {"id": "acme"},
            "user": "Charlotte",
            "user_results": {"not_in_list": ["BLOCKED_USERS"]},
        },
        context=[
            Endpoint(
                url="https://lists.example/api/tenants/acme/users/blocked",
                body="# a comment\nFranz\nAlpha\nBeta\n",
            ),
        ],
    ),
]


failure_test_cases: list[ProcessorFailureTestCase] = [
    ProcessorFailureTestCase(
        id="target parent field exists as string and cannot be extended",
        rule={
            "filter": "user",
            "list_comparison": {
                "source_fields": ["user"],
                "target_field": "dotted.user_results",
                "list_file_paths": ["../lists/user_list.txt"],
                "list_search_base_path": LOCAL_BASE_PATH,
            },
        },
        event={"dot_channel": "test", "user": "Franz", "dotted": "dotted_Franz"},
        expected={
            "dot_channel": "test",
            "user": "Franz",
            "dotted": "dotted_Franz",
            "tags": ["_list_comparison_failure"],
        },
        error_message=r"FieldExistsWarning.*could not be extended: dotted.user_results",
        context=[
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/user_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/user_list.txt",
            ),
        ],
    ),
    ProcessorFailureTestCase(
        id="intermediate target field has wrong type",
        rule={
            "filter": "user",
            "list_comparison": {
                "source_fields": ["user"],
                "target_field": "dotted.user_results.do_not_look_here",
                "list_file_paths": ["../lists/user_list.txt"],
                "list_search_base_path": LOCAL_BASE_PATH,
            },
        },
        event={
            "dot_channel": "test",
            "user": "Franz",
            "dotted": {"user_results": ["do_not_look_here"]},
        },
        expected={
            "dot_channel": "test",
            "user": "Franz",
            "dotted": {"user_results": ["do_not_look_here"]},
            "tags": ["_list_comparison_failure"],
        },
        error_message=(
            r"FieldExistsWarning.*could not be extended: dotted.user_results.do_not_look_here"
        ),
        context=[
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/user_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/user_list.txt",
            ),
        ],
    ),
    ProcessorFailureTestCase(
        id="overwrite target fails when target equals source",
        rule={
            "filter": "user",
            "list_comparison": {
                "source_fields": ["user"],
                "target_field": "user",
                "list_file_paths": ["../lists/user_list.txt"],
                "list_search_base_path": LOCAL_BASE_PATH,
                "overwrite_target": True,
            },
        },
        event={"user": "Franz"},
        expected={"user": "Franz", "tags": ["_list_comparison_failure"]},
        error_message=r"FieldExistsWarning.*could not be extended: user",
        context=[
            File(
                path=f"{LOCAL_BASE_PATH}/../lists/user_list.txt",
                source_path="tests/testdata/unit/list_comparison/lists/user_list.txt",
            ),
        ],
    ),
    ProcessorFailureTestCase(
        id="http list is unreachable",
        rule={
            "filter": "user",
            "list_comparison": {
                "source_fields": ["user"],
                "target_field": "user_results",
                "list_file_paths": ["users/blocked"],
                "list_search_base_path": "https://api.example/lists/${LOGPREP_LIST}",
            },
        },
        event={"user": "Franz"},
        expected={"user": "Franz", "tags": ["_list_comparison_failure"]},
        error_message=r"(?si)failed.*load",
        context=[
            Endpoint(url="https://api.example/lists/users/blocked", status=500, repeat=4),
        ],
    ),
]


class TestListComparison(BaseProcessorTestCase):
    CONFIG: dict = {
        "type": "list_comparison",
        "rules": ["tests/testdata/unit/list_comparison/rules"],
        "tree_config": "tests/testdata/unit/shared_data/tree_config.json",
        "list_search_base_path": "tests/testdata/unit/list_comparison/rules",
    }

    def setup_method(self):
        super().setup_method()
        # The inherited base-class tests still use the shared processor.
        self.object.setup()

    def _create_lister(self, rules: list[dict], **extra_config):
        RefreshableGetter.reset()
        config = {"type": "list_comparison", "rules": rules, **extra_config}
        processor = self._create_test_instance({"custom_lister": config})
        processor.setup()
        return processor

    @pytest.mark.parametrize("case", test_cases, ids=lambda c: c.id)
    def test_testcases(self, case: ProcessorTestCase, provision_context):
        config = deepcopy(self.CONFIG)
        config["rules"] = [case.rule]
        config["tree_config"] = str(Path(config["tree_config"]).resolve())
        provision_context(*(deepcopy(case.context) or []))

        RefreshableGetter.reset()
        processor = self._create_test_instance(config={"custom_lister": config})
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

        RefreshableGetter.reset()
        processor = self._create_test_instance(config={"custom_lister": config})
        assert isinstance(processor, Processor)
        processor.setup()

        event = deepcopy(case.event)
        result = processor.process(event)
        assert len(result.warnings) == 1
        assert re.search(case.error_message, _warning_str(result.warnings[0]))
        assert event == case.expected

    def test_multiple_rules_write_independent_target_fields(self):
        document = {"user": "Mark", "system": "Franz"}

        processor = self._create_test_instance(config={"custom_lister": deepcopy(self.CONFIG)})
        processor.setup()
        processor.process(document)

        assert document["user_results"] == {"not_in_list": ["user_list.txt"]}
        assert document["user_and_system_results"] == {
            "in_list": ["user_list.txt", "system_list.txt"]
        }

    def test_multiple_rules_all_not_in_list(self):
        document = {"user": "Mark", "system": "Gamma"}

        processor = self._create_test_instance(config={"custom_lister": deepcopy(self.CONFIG)})
        processor.setup()
        processor.process(document)

        assert document["user_results"] == {"not_in_list": ["user_list.txt"]}
        assert document["user_and_system_results"] == {
            "not_in_list": ["user_list.txt", "system_list.txt"]
        }

    def test_rule_level_base_path_takes_precedence_over_processor_base_path(self):
        document = {"user": "Franz"}
        processor = self._create_lister(
            [
                {
                    "filter": "user",
                    "list_comparison": {
                        "source_fields": ["user"],
                        "target_field": "user_results",
                        "list_search_base_path": LOCAL_BASE_PATH,
                        "list_file_paths": ["../lists/user_list.txt"],
                    },
                }
            ],
            list_search_base_path="some/nonexistent/base/path",
        )
        processor.process(document)
        assert document == {"user": "Franz", "user_results": {"in_list": ["user_list.txt"]}}

    def test_loads_static_http_list_with_template_base_path(self, provision_context):
        url = "http://localhost/tests/testdata/bad_users.list?ref=bla"
        provision_context(Endpoint(url=url, body="Franz\nHeinz\nHans\n", content_type="text/plain"))
        processor = self._create_lister(
            [
                {
                    "filter": "user",
                    "list_comparison": {
                        "source_fields": ["user"],
                        "target_field": "user_results",
                        "list_file_paths": ["bad_users.list"],
                        "list_search_base_path": (
                            "http://localhost/tests/testdata/${LOGPREP_LIST}?ref=bla"
                        ),
                    },
                }
            ]
        )
        assert _compare_sets(processor.rules[0]) == {"bad_users.list": {"Franz", "Heinz", "Hans"}}

    @pytest.mark.parametrize(
        ("json_content", "content_field"),
        [
            pytest.param(["Franz", "Heinz", "Hans"], ""),
            pytest.param(["Franz", "Heinz", "Hans"], None),
            pytest.param(
                ["Franz", "Heinz", "Hans"], NOT_SET, id="no_content_field_entry_in_config"
            ),
            pytest.param({"content": ["Franz", "Heinz", "Hans"]}, "content"),
            pytest.param({"_": ["Franz", "Heinz", "Hans"]}, "_"),
        ],
    )
    def test_loads_json_list_from_http(self, json_content, content_field, provision_context):
        url = "http://localhost:8080/v2/valuestore/test_4/${LOGPREP_LIST}"
        provision_context(
            Endpoint(
                url=url.replace("${LOGPREP_LIST}", "bad_users.list"),
                json=json_content,
                content_type="application/json",
            ),
        )
        list_comparison = {
            "source_fields": ["user"],
            "target_field": "user_results",
            "list_file_paths": ["bad_users.list"],
            "list_search_base_path": url,
        }
        if content_field is not NOT_SET:
            list_comparison["content_field"] = content_field

        processor = self._create_lister([{"filter": "user", "list_comparison": list_comparison}])
        assert _compare_sets(processor.rules[0]) == {"bad_users.list": {"Franz", "Heinz", "Hans"}}

    @pytest.mark.parametrize(
        ("yaml_content", "content_field"),
        [
            pytest.param("- Franz\n- Heinz\n- Hans\n", NOT_SET, id="plain-yaml-list"),
            pytest.param(
                "content:\n  - Franz\n  - Heinz\n  - Hans\n", "content", id="content-field"
            ),
        ],
    )
    def test_loads_yaml_list_from_http(self, yaml_content, content_field, provision_context):
        url = "http://localhost:8080/v2/valuestore/${LOGPREP_LIST}"
        provision_context(
            Endpoint(
                url=url.replace("${LOGPREP_LIST}", "hosts.yml"),
                body=yaml_content,
                content_type="application/yaml",
            ),
        )
        list_comparison = {
            "source_fields": ["user"],
            "target_field": "user_results",
            "list_file_paths": ["hosts.yml"],
            "list_search_base_path": url,
        }
        if content_field is not NOT_SET:
            list_comparison["content_field"] = content_field

        processor = self._create_lister([{"filter": "user", "list_comparison": list_comparison}])
        assert _compare_sets(processor.rules[0]) == {"hosts.yml": {"Franz", "Heinz", "Hans"}}

    @pytest.mark.parametrize(
        ("json_content", "content_field"),
        [
            pytest.param(["Franz", "Heinz", "Hans"], ""),
            pytest.param(["Franz", "Heinz", "Hans"], None),
            pytest.param(
                ["Franz", "Heinz", "Hans"], NOT_SET, id="no_content_field_entry_in_config"
            ),
            pytest.param({"content": ["Franz", "Heinz", "Hans"]}, "content"),
            pytest.param({"_": ["Franz", "Heinz", "Hans"]}, "_"),
        ],
    )
    def test_loads_json_list_from_file(
        self, json_content, content_field, tmp_path, provision_context
    ):
        file_name = "file.json"
        provision_context(File(path=file_name, body=json.dumps(json_content)))
        list_comparison = {
            "source_fields": ["user"],
            "target_field": "user_results",
            "list_file_paths": [file_name],
            "list_search_base_path": str(tmp_path),
        }
        if content_field is not NOT_SET:
            list_comparison["content_field"] = content_field

        processor = self._create_lister([{"filter": "user", "list_comparison": list_comparison}])
        assert _compare_sets(processor.rules[0]) == {"file.json": {"Franz", "Heinz", "Hans"}}

    @pytest.mark.parametrize(
        ("json_content", "content_field"),
        [
            pytest.param({None: ["Franz", "Heinz", "Hans"]}, ""),
            pytest.param({None: ["Franz", "Heinz", "Hans"]}, None),
            pytest.param({"": ["Franz", "Heinz", "Hans"]}, ""),
            pytest.param({"": ["Franz", "Heinz", "Hans"]}, None),
        ],
    )
    def test_fail_on_json_list_load_from_file(
        self, json_content, content_field, tmp_path, provision_context
    ):
        file_name = "file.json"
        provision_context(File(path=file_name, body=json.dumps(json_content)))

        RefreshableGetter.reset()
        processor = self._create_test_instance(
            {
                "custom_lister": {
                    "type": "list_comparison",
                    "rules": [
                        {
                            "filter": "user",
                            "list_comparison": {
                                "source_fields": ["user"],
                                "target_field": "user_results",
                                "list_file_paths": [file_name],
                                "content_field": content_field,
                                "list_search_base_path": str(tmp_path),
                            },
                        }
                    ],
                }
            }
        )
        with pytest.raises(InvalidResourcesError, match="Content is not a list"):
            processor.setup()

    def test_static_http_list_is_updated_by_refresh_callback(self, tmp_path, provision_context):
        url = "http://localhost/tests/testdata/bad_users.list?ref=bla"
        provision_context(
            Endpoint(
                url=url,
                responses=[
                    Response(body="Franz\nHeinz\nHans\n", content_type="text/plain"),
                    Response(body="Franz\nHeinz\n", content_type="text/plain"),
                ],
            ),
        )

        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps({url: {"refresh_interval": 10}}))

        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            processor = self._create_lister(
                [
                    {
                        "filter": "user",
                        "list_comparison": {
                            "source_fields": ["user"],
                            "target_field": "user_results",
                            "list_file_paths": ["bad_users.list"],
                            "list_search_base_path": (
                                "http://localhost/tests/testdata/${LOGPREP_LIST}?ref=bla"
                            ),
                        },
                    }
                ]
            )
            rule = processor.rules[0]
            assert _compare_sets(rule) == {"bad_users.list": {"Franz", "Heinz", "Hans"}}

            HttpGetter(target=url, protocol="http").scheduler.run_all()
            assert _compare_sets(rule) == {"bad_users.list": {"Franz", "Heinz"}}

    def test_resolves_dynamic_http_template_from_event_lazily(self, provision_context):
        document = {"tenant": "acme", "user": "Foo"}
        url = "http://localhost/acme/bad_users.list"
        endpoint = Endpoint(url=url, body="Foo\nBar\n", content_type="text/plain")
        provision_context(endpoint)

        processor = self._create_lister(
            [
                {
                    "filter": "user",
                    "list_comparison": {
                        "source_fields": ["user"],
                        "target_field": "user_results",
                        "list_file_paths": ["bad_users.list"],
                        "list_search_base_path": HTTP_DYNAMIC_BASE_PATH,
                    },
                }
            ]
        )
        rule = processor.rules[0]

        assert endpoint.call_count == 0

        processor.process(document)

        assert document["user_results"] == {"in_list": ["bad_users.list"]}
        assert _compare_sets(rule, {"tenant": "acme"}) == {"bad_users.list": {"Foo", "Bar"}}
        assert endpoint.call_count == 1

    @pytest.mark.parametrize(
        "list_path, environment",
        [
            pytest.param("${tenant.id}/bad_users.list", {}, id="event-field"),
            pytest.param(
                "${LIST_TENANT}/${tenant.id}/bad_users.list",
                {"LIST_TENANT": "customers"},
                id="environment-and-event-field",
            ),
        ],
    )
    def test_resolves_dynamic_template_in_list_file_path(
        self, list_path, environment, provision_context
    ):
        document = {"tenant": {"id": "acme"}, "user": "Foo"}
        path_prefix = "customers/" if environment else ""
        url = f"http://localhost/{path_prefix}acme/bad_users.list"
        endpoint = Endpoint(url=url, body="Foo\nBar\n", content_type="text/plain")
        provision_context(endpoint)

        with mock_env(environment):
            processor = self._create_lister(
                [
                    {
                        "filter": "user",
                        "list_comparison": {
                            "source_fields": ["user"],
                            "target_field": "user_results",
                            "list_file_paths": [list_path],
                            "list_search_base_path": HTTP_BASE_PATH,
                        },
                    }
                ]
            )
            rule = processor.rules[0]

            assert endpoint.call_count == 0
            processor.setup()
            processor.process(document)
            assert _compare_sets(rule, {"tenant": {"id": "acme"}}) == {list_path: {"Foo", "Bar"}}

        assert document["user_results"] == {"in_list": [list_path]}
        assert endpoint.call_count == 1

    def test_resolves_environment_template_in_list_file_path_during_setup(self, provision_context):
        url = "http://localhost/acme/bad_users.list"
        endpoint = Endpoint(url=url, body="Foo\nBar\n", content_type="text/plain")
        provision_context(endpoint)

        with mock_env({"LIST_TENANT": "acme"}):
            processor = self._create_lister(
                [
                    {
                        "filter": "user",
                        "list_comparison": {
                            "source_fields": ["user"],
                            "target_field": "user_results",
                            "list_file_paths": ["${LIST_TENANT}/bad_users.list"],
                            "list_search_base_path": HTTP_BASE_PATH,
                        },
                    }
                ]
            )
            processor.setup()
            assert _compare_sets(processor.rules[0]) == {
                "${LIST_TENANT}/bad_users.list": {"Foo", "Bar"}
            }

        assert endpoint.call_count == 1

    def test_loads_static_and_dynamic_list_file_paths_lazily(self, provision_context):
        document = {"tenant": {"id": "acme"}, "user": "Foo"}
        static_url = "http://localhost/common.list"
        dynamic_url = "http://localhost/acme/bad_users.list"
        static_endpoint = Endpoint(url=static_url, body="Foo\n", content_type="text/plain")
        dynamic_endpoint = Endpoint(url=dynamic_url, body="Foo\nBar\n", content_type="text/plain")
        provision_context(static_endpoint, dynamic_endpoint)

        processor = self._create_lister(
            [
                {
                    "filter": "user",
                    "list_comparison": {
                        "source_fields": ["user"],
                        "target_field": "user_results",
                        "list_file_paths": ["common.list", "${tenant.id}/bad_users.list"],
                        "list_search_base_path": HTTP_BASE_PATH,
                    },
                }
            ]
        )
        rule = processor.rules[0]

        assert _compare_sets(rule, {"tenant": {"id": "acme"}}) == {
            "common.list": {"Foo"},
            "${tenant.id}/bad_users.list": {"Foo", "Bar"},
        }

        processor.process(document)

        assert document["user_results"] == {
            "in_list": ["common.list", "${tenant.id}/bad_users.list"]
        }
        assert static_endpoint.call_count + dynamic_endpoint.call_count == 2

    @pytest.mark.parametrize(
        "document, url_template",
        [
            pytest.param(
                {"tenant": {"id": "acme"}, "user": "Foo"},
                "http://localhost/${tenant.id}/${LOGPREP_LIST}",
                id="nested-field",
            ),
            pytest.param(
                {"tenants": ["acme"], "user": "Foo"},
                "http://localhost/${tenants.0}/${LOGPREP_LIST}",
                id="list-index",
            ),
            pytest.param(
                {"tenants": ["beta", "acme"], "user": "Foo"},
                "http://localhost/${tenants.-1}/${LOGPREP_LIST}",
                id="negative-list-index",
            ),
            pytest.param(
                {"tenant.id": "acme", "user": "Foo"},
                r"http://localhost/${tenant\.id}/${LOGPREP_LIST}",
                id="escaped-dot",
            ),
            pytest.param(
                {r"tenant\.id": "acme", "user": "Foo"},
                r"http://localhost/${tenant\\\.id}/${LOGPREP_LIST}",
                id="escaped-backslash-and-dot",
            ),
        ],
    )
    def test_resolves_dynamic_http_template_with_field_syntax(
        self, document, url_template, provision_context
    ):
        list_name = "bad_users.list"
        url = "http://localhost/acme/bad_users.list"
        endpoint = Endpoint(url=url, body="Foo\nBar\n", content_type="text/plain")
        provision_context(endpoint)

        processor = self._create_lister(
            [
                {
                    "filter": "user",
                    "list_comparison": {
                        "source_fields": ["user"],
                        "target_field": "user_results",
                        "list_file_paths": [list_name],
                        "list_search_base_path": url_template,
                    },
                }
            ]
        )

        assert endpoint.call_count == 0

        processor.process(document)

        assert document["user_results"] == {"in_list": [list_name]}
        assert endpoint.call_count == 1

    def test_dynamic_http_template_rejects_non_scalar_slice_value(self, provision_context):
        endpoint = Endpoint(url_pattern=r"https?://.*", repeat=0)
        provision_context(endpoint)
        document = {"tenants": ["acme", "beta"], "user": "Foo"}
        expected = {**document, "tags": ["_list_comparison_failure"]}

        processor = self._create_lister(
            [
                {
                    "filter": "user",
                    "list_comparison": {
                        "source_fields": ["user"],
                        "target_field": "user_results",
                        "list_file_paths": ["bad_users.list"],
                        "list_search_base_path": "http://localhost/${tenants.0:2}/${LOGPREP_LIST}",
                    },
                }
            ]
        )

        result = processor.process(document)

        assert document == expected
        assert len(result.warnings) == 1
        assert re.search(
            r"value for.*\'tenants\.0\:2\'.*not.*scalar",
            _warning_str(result.warnings[0]),
        )
        assert endpoint.call_count == 0

    def test_dynamic_http_template_rejects_non_scalar_event_value(self, provision_context):
        endpoint = Endpoint(url_pattern=r"https?://.*", repeat=0)
        provision_context(endpoint)
        document = {"tenant": ["acme"], "user": "Foo"}
        expected = {"tenant": ["acme"], "user": "Foo", "tags": ["_list_comparison_failure"]}

        processor = self._create_lister(
            [
                {
                    "filter": "user",
                    "list_comparison": {
                        "source_fields": ["user"],
                        "target_field": "user_results",
                        "list_file_paths": ["bad_users.list"],
                        "list_search_base_path": HTTP_DYNAMIC_BASE_PATH,
                    },
                }
            ]
        )

        result = processor.process(document)

        assert document == expected
        assert len(result.warnings) == 1
        assert isinstance(result.warnings[0], ProcessingWarning)
        assert re.search(r"value for.*'tenant'.*not.*scalar", _warning_str(result.warnings[0]))
        assert endpoint.call_count == 0

    def test_dynamic_http_template_adds_failure_tag_if_event_field_is_missing(
        self, provision_context
    ):
        endpoint = Endpoint(url_pattern=r"https?://.*", repeat=0)
        provision_context(endpoint)
        document = {"user": "Foo"}
        expected = {"user": "Foo", "tags": ["_list_comparison_failure"]}

        processor = self._create_lister(
            [
                {
                    "filter": "user",
                    "list_comparison": {
                        "source_fields": ["user"],
                        "target_field": "user_results",
                        "list_file_paths": ["bad_users.list"],
                        "list_search_base_path": HTTP_DYNAMIC_BASE_PATH,
                    },
                }
            ]
        )

        result = processor.process(document)

        assert document == expected
        assert len(result.warnings) == 1
        assert isinstance(result.warnings[0], ProcessingWarning)
        assert re.search(r"missing.*\'tenant\'", _warning_str(result.warnings[0]))
        assert endpoint.call_count == 0

    def test_reuses_dynamic_http_compare_set_and_signals_activity(self, provision_context):
        first_document = {"tenant": "acme", "user": "Foo"}
        second_document = {"tenant": "acme", "user": "Bar"}
        url = "http://localhost/acme/bad_users.list"
        endpoint = Endpoint(url=url, body="Foo\nBar\n", content_type="text/plain")
        provision_context(endpoint)
        processor = self._create_lister(
            [
                {
                    "filter": "user",
                    "list_comparison": {
                        "source_fields": ["user"],
                        "target_field": "user_results",
                        "list_file_paths": ["bad_users.list"],
                        "list_search_base_path": HTTP_DYNAMIC_BASE_PATH,
                    },
                }
            ]
        )
        with mock.patch("logprep.util.getter.time.monotonic", return_value=100.0):

            processor.process(first_document)
            assert endpoint.call_count == 1

            assert HttpGetter._target_to_data_caches[url].last_called == 100.0

        with mock.patch("logprep.util.getter.time.monotonic", return_value=125.0):

            processor.process(second_document)
            assert endpoint.call_count == 1

            assert HttpGetter._target_to_data_caches[url].last_called == 125.0

        assert first_document["user_results"] == {"in_list": ["bad_users.list"]}
        assert second_document["user_results"] == {"in_list": ["bad_users.list"]}

    def test_dynamic_not_in_list_uses_current_event_compare_set(self, provision_context):
        first_document = {"tenant": "acme", "user": "Foo"}
        second_document = {"tenant": "beta", "user": "Missing"}
        list_name = "bad_users.list"
        first_url = "http://localhost/acme/bad_users.list"
        second_url = "http://localhost/beta/bad_users.list"
        provision_context(
            Endpoint(url=first_url, body="Foo\n", content_type="text/plain"),
            Endpoint(url=second_url, body="Bar\n", content_type="text/plain"),
        )

        processor = self._create_lister(
            [
                {
                    "filter": "user",
                    "list_comparison": {
                        "source_fields": ["user"],
                        "target_field": "user_results",
                        "list_file_paths": [list_name],
                        "list_search_base_path": HTTP_DYNAMIC_BASE_PATH,
                    },
                }
            ]
        )
        rule = processor.rules[0]

        processor.process(first_document)
        processor.process(second_document)

        assert first_document["user_results"] == {"in_list": [list_name]}
        assert second_document["user_results"] == {"not_in_list": [list_name]}
        assert _compare_sets(rule, {"tenant": "acme"}) == {list_name: {"Foo"}}
        assert _compare_sets(rule, {"tenant": "beta"}) == {list_name: {"Bar"}}

    def test_dynamic_empty_http_list_is_used_for_not_in_list(self, provision_context):
        document = {"tenant": "acme", "user": "Foo"}
        list_name = "bad_users.list"
        url = "http://localhost/acme/bad_users.list"
        provision_context(Endpoint(url=url, body="", content_type="text/plain"))

        processor = self._create_lister(
            [
                {
                    "filter": "user",
                    "list_comparison": {
                        "source_fields": ["user"],
                        "target_field": "user_results",
                        "list_file_paths": [list_name],
                        "list_search_base_path": HTTP_DYNAMIC_BASE_PATH,
                    },
                }
            ]
        )
        rule = processor.rules[0]

        processor.process(document)

        assert document == {
            "tenant": "acme",
            "user": "Foo",
            "user_results": {"not_in_list": [list_name]},
        }
        assert _compare_sets(rule, {"tenant": "acme"}) == {list_name: set()}

    def test_dynamic_http_failure_does_not_mark_rule_failed(self, provision_context):
        failed_document = {"tenant": "acme", "user": "Foo"}
        successful_document = {"tenant": "beta", "user": "Foo"}
        list_name = "bad_users.list"
        failed_url = "http://localhost/acme/bad_users.list"
        successful_url = "http://localhost/beta/bad_users.list"
        provision_context(
            Endpoint(url=failed_url, status=500, repeat=4, content_type="text/plain"),
            Endpoint(url=successful_url, body="Foo\n", content_type="text/plain"),
        )

        processor = self._create_lister(
            [
                {
                    "filter": "user",
                    "list_comparison": {
                        "source_fields": ["user"],
                        "target_field": "user_results",
                        "list_file_paths": [list_name],
                        "list_search_base_path": HTTP_DYNAMIC_BASE_PATH,
                    },
                }
            ]
        )
        rule = processor.rules[0]

        result = processor.process(failed_document)

        assert failed_document == {
            "tenant": "acme",
            "user": "Foo",
            "tags": ["_list_comparison_failure"],
        }
        assert len(result.warnings) == 1
        assert isinstance(result.warnings[0], ProcessingWarning)
        assert rule.data_error is None
        assert len(HttpGetter._target_to_data_caches[failed_url].callbacks) == 1
        assert len(HttpGetter._target_to_data_caches[failed_url].cleanup_callbacks) == 1

        processor.process(successful_document)

        assert successful_document == {
            "tenant": "beta",
            "user": "Foo",
            "user_results": {"in_list": [list_name]},
        }
        assert rule.data_error is None
        assert _compare_sets(rule, {"tenant": "beta"}) == {list_name: {"Foo"}}

    def test_removes_timed_out_dynamic_compare_set(self, provision_context):
        document = {"tenant": "acme", "user": "Foo"}
        url = "http://localhost/acme/bad_users.list"
        endpoint = Endpoint(url=url, body="Foo\n", content_type="text/plain", repeat=2)
        provision_context(endpoint)

        processor = self._create_lister(
            [
                {
                    "filter": "user",
                    "list_comparison": {
                        "source_fields": ["user"],
                        "target_field": "user_results",
                        "list_file_paths": ["bad_users.list"],
                        "list_search_base_path": HTTP_DYNAMIC_BASE_PATH,
                    },
                }
            ]
        )
        with mock.patch("logprep.util.getter.time.monotonic", return_value=100.0):
            processor.process(document)

        assert url in HttpGetter._target_to_data_caches
        assert endpoint.call_count == 1

        with mock.patch("logprep.util.getter.time.monotonic", return_value=161.1):
            refresh_getters()

        assert url not in HttpGetter._target_to_data_caches

        processor.process(document)
        assert endpoint.call_count == 2

    @pytest.mark.parametrize(
        "http_list_content, expected_content",
        [
            pytest.param("", set(), id="empty-body"),
            pytest.param("\n", {""}, id="single-empty-line"),
        ],
    )
    def test_static_http_empty_body_or_empty_line_updates_compare_set(
        self, http_list_content, expected_content, provision_context
    ):
        document = {"user": "Foo"}
        list_name = "bad_users.list"
        url = "http://localhost/tests/testdata/bad_users.list?ref=bla"
        endpoint = Endpoint(url=url, body=http_list_content, content_type="text/plain")
        provision_context(endpoint)

        processor = self._create_lister(
            [
                {
                    "filter": "user",
                    "list_comparison": {
                        "source_fields": ["user"],
                        "target_field": "user_results",
                        "list_file_paths": [list_name],
                        "list_search_base_path": (
                            "http://localhost/tests/testdata/${LOGPREP_LIST}?ref=bla"
                        ),
                    },
                }
            ]
        )
        rule = processor.rules[0]

        processor.process(document)

        assert document == {"user": "Foo", "user_results": {"not_in_list": [list_name]}}
        assert endpoint.call_count == 1
        assert _compare_sets(rule) == {list_name: expected_content}

    @responses.activate
    def test_process_adds_failure_tag_if_http_list_returns_500(self, caplog):
        document = {"user": "Foo"}
        list_name = "bad_users.list"
        url = "http://localhost/tests/testdata/bad_users.list?ref=bla"
        responses.add(responses.GET, url=url, status=500)

        captured_sessions = []
        original_get_requests_session = HttpGetter._get_requests_session

        def capture_session(self):
            session = original_get_requests_session(self)
            captured_sessions.append(session)
            return session

        RefreshableGetter.reset()
        processor = self._create_test_instance(
            {
                "custom_lister": {
                    "type": "list_comparison",
                    "rules": [
                        {
                            "filter": "user",
                            "list_comparison": {
                                "source_fields": ["user"],
                                "target_field": "user_results",
                                "list_file_paths": [list_name],
                                "list_search_base_path": (
                                    "http://localhost/tests/testdata/${LOGPREP_LIST}?ref=bla"
                                ),
                            },
                        }
                    ],
                }
            }
        )
        rule = processor.rules[0]
        assert rule.data_error is None

        with mock.patch.object(
            HttpGetter, "_get_requests_session", autospec=True, side_effect=capture_session
        ):
            processor.setup()

        assert isinstance(rule.data_error, InvalidResourcesError)
        assert captured_sessions

        retries = captured_sessions[0].get_adapter(url).max_retries
        assert retries.total == 3
        assert 500 in retries.status_forcelist

        assert "Caused by ResponseError('too many 500 error responses'))" in caplog.text
        assert "ListComparisonRule failed" in caplog.text

        processor.process(document)

        assert document == {"user": "Foo", "tags": ["_list_comparison_failure"]}
        assert len(responses.calls) == retries.total + 1
        assert responses.calls[0].request.url == url

    @responses.activate
    def test_recovers_after_failed_http_getter_setup(self):
        list_name = "bad_users.list"
        url = "http://localhost/tests/testdata/bad_users.list?ref=bla"
        rules = [
            {
                "filter": "user",
                "list_comparison": {
                    "source_fields": ["user"],
                    "target_field": "user_results",
                    "list_file_paths": [list_name],
                    "list_search_base_path": (
                        "http://localhost/tests/testdata/${LOGPREP_LIST}?ref=bla"
                    ),
                },
            }
        ]

        responses.add(responses.GET, url=url, status=500)
        processor = self._create_lister(rules)
        rule = processor.rules[0]

        document = {"user": "Foo"}
        processor.process(document)

        assert isinstance(rule.data_error, InvalidResourcesError)
        assert document == {"user": "Foo", "tags": ["_list_comparison_failure"]}
        assert responses.calls[-1].request.url == url
        assert responses.calls[-1].response.status_code == 500

        responses.replace(responses.GET, url=url, body="Foo\n", status=200)

        processor = self._create_lister(rules)
        rule = processor.rules[0]

        document = {"user": "Foo"}
        processor.process(document)

        assert rule.data_error is None
        assert document == {"user": "Foo", "user_results": {"in_list": [list_name]}}
        assert _compare_sets(rule) == {list_name: {"Foo"}}
        assert responses.calls[-1].request.url == url
        assert responses.calls[-1].response.status_code == 200

    @responses.activate
    def test_recovers_after_failed_http_getter_while_processing(self, tmp_path):
        list_name = "bad_users.list"
        url = "http://localhost/tests/testdata/bad_users.list?ref=bla"
        responses.add(responses.GET, url=url, status=500)

        http_getter_conf: Path = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps({url: {"refresh_interval": 1}}))

        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            processor = self._create_lister(
                [
                    {
                        "filter": "user",
                        "list_comparison": {
                            "source_fields": ["user"],
                            "target_field": "user_results",
                            "list_file_paths": [list_name],
                            "list_search_base_path": (
                                "http://localhost/tests/testdata/${LOGPREP_LIST}?ref=bla"
                            ),
                        },
                    }
                ]
            )
            rule = processor.rules[0]

            document = {"user": "Foo"}
            processor.process(document)

            assert isinstance(rule.data_error, InvalidResourcesError)
            assert document == {"user": "Foo", "tags": ["_list_comparison_failure"]}
            assert responses.calls[-1].request.url == url
            assert responses.calls[-1].response.status_code == 500

            responses.replace(responses.GET, url=url, body="Foo\n", status=200)
            time.sleep(2)
            refresh_getters()
            assert rule.data_error is None
            assert _compare_sets(rule) == {list_name: {"Foo"}}
            assert responses.calls[-1].request.url == url
            assert responses.calls[-1].response.status_code == 200
