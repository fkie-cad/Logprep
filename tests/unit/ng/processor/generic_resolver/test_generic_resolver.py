# pylint: disable=duplicate-code
# pylint: disable=protected-access
# pylint: disable=missing-docstring
import json
from copy import deepcopy
from pathlib import Path
from uuid import uuid4

import pytest

from logprep.ng.abc.event import InputMeta, LogEvent
from logprep.ng.processor.generic_resolver.processor import GenericResolver
from logprep.ng.util.getter import HttpGetter
from logprep.util.defaults import ENV_NAME_LOGPREP_GETTER_CONFIG
from tests.unit.ng.processor.base import BaseProcessorTestCase
from tests.unit.processor.generic_resolver.test_generic_resolver import (
    failure_test_cases as non_ng_failure_test_cases,
)
from tests.unit.processor.generic_resolver.test_generic_resolver import (
    test_cases as non_ng_test_cases,
)
from tests.utils import (
    Endpoint,
    ProcessorFailureTestCase,
    ProcessorTestCase,
    Response,
    mock_env,
)

test_cases: list[ProcessorTestCase] = deepcopy(non_ng_test_cases)
failure_test_cases: list[ProcessorFailureTestCase] = deepcopy(non_ng_failure_test_cases)


class TestGenericResolver(BaseProcessorTestCase[GenericResolver]):
    CONFIG = {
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

    @pytest.mark.parametrize("case", test_cases, ids=lambda c: c.id)
    async def test_testcases(self, case: ProcessorTestCase, provision_context):
        config = deepcopy(self.CONFIG)
        config["rules"] = [case.rule]
        # File provisioning may change the current working directory.
        config["tree_config"] = str(Path(config["tree_config"]).resolve())
        provision_context(*(deepcopy(case.context) or []))
        event = LogEvent(deepcopy(case.event), original=b"", input_meta=InputMeta())

        async with self.create_and_setup_processor(config_patch=config) as processor:
            await processor.process(event)

        assert event.data == case.expected

    @pytest.mark.parametrize("case", failure_test_cases, ids=lambda c: c.id)
    async def test_failure_testcases(self, case: ProcessorFailureTestCase, provision_context):
        config = deepcopy(self.CONFIG)
        config["rules"] = [case.rule]
        config["tree_config"] = str(Path(config["tree_config"]).resolve())
        provision_context(*(deepcopy(case.context) or []))
        event = LogEvent(deepcopy(case.event), original=b"", input_meta=InputMeta())

        async with self.create_and_setup_processor(config_patch=config) as processor:
            result = await processor.process(event)

        assert len(result.warnings) == 1
        if case.expected_error is not None:
            assert isinstance(result.warnings[0], case.expected_error)
        if case.error_message:
            assert case.error_message in str(result.warnings[0])
        if case.expected is not None:
            assert event.data == case.expected

    async def test_resolve_dotted_field_no_conflict_match_from_file_and_list_has_conflict(
        self,
    ):
        rule = {
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_from_file": {
                    "path": "tests/testdata/unit/generic_resolver/resolve_mapping.yml",
                    "pattern": r"\d*(?P<mapping>[a-z]+)\d*",
                },
                "merge_with_target": True,
            },
        }

        expected = {"to_resolve": "12ab34", "resolved": ["ab_server_type"]}
        document = LogEvent(
            {"to_resolve": "12ab34"},
            original=b"",
            input_meta=InputMeta(),
        )

        async with self.create_and_setup_processor(config_patch={"rules": [rule]}) as processor:
            await processor.process(document)
            await processor.process(document)

        assert document.data == expected

    async def test_resolve_dotted_field_no_conflict_match_from_file_and_list_has_conflict_and_diff_inputs(
        self,
    ):
        rule = {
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
        }

        document = LogEvent(
            {"to_resolve": "12ab34", "other_to_resolve": "00de11"},
            original=b"",
            input_meta=InputMeta(),
        )
        expected = {
            "to_resolve": "12ab34",
            "other_to_resolve": "00de11",
            "resolved": ["ab_server_type", "de_server_type"],
        }

        async with self.create_and_setup_processor(config_patch={"rules": [rule]}) as processor:
            await processor.process(document)
            await processor.process(document)

        assert document.data == expected

    async def test_resolve_from_http(self, tmp_path: Path, provision_context):
        url = f"http://{uuid4()}.dd/resolve-mapping"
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
        http_getter_conf = tmp_path / "http_getter.json"
        http_getter_conf.write_text(json.dumps(getter_file_content))

        rule = {
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_from_file": {
                    "path": url,
                    "pattern": r"\d*(?P<mapping>[a-z]+)\d*",
                },
                "overwrite_target": True,
            },
        }
        expected_1 = {"to_resolve": "12ab34", "resolved": {"new1": "1"}}
        expected_2 = {"to_resolve": "12ab34", "resolved": {"new1": "1", "new2": "2"}}
        document = LogEvent({"to_resolve": "12ab34"}, original=b"", input_meta=InputMeta())

        with mock_env({ENV_NAME_LOGPREP_GETTER_CONFIG: str(http_getter_conf)}):
            async with self.create_and_setup_processor(config_patch={"rules": [rule]}) as processor:
                http_getter = HttpGetter(protocol="http", target=url)

                await processor.process(document)
                assert document.data == expected_1

                await HttpGetter.refresh()  # Try refresh, but no time to update yet
                await processor.process(document)
                assert document.data == expected_1

                assert http_getter.scheduler is not None
                await http_getter.scheduler.run_all()  # Force update
                await processor.process(document)
                assert document.data == expected_2

    async def test_resolve_from_cache_with_large_enough_cache(self):
        config = deepcopy(self.CONFIG)
        config["max_cache_entries"] = 10

        event_1 = {"to_resolve": "foo"}
        event_2 = {"to_resolve": "bar"}

        rule = {
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_list": {".+ar": "res_bar", ".+oo": "res_foo"},
            },
        }
        config["rules"] = [rule]

        async with self.create_and_setup_processor(
            config_patch=config, mock_metrics=False
        ) as processor:
            await processor.process(LogEvent(event_1, original=b"", input_meta=InputMeta()))

            assert processor.metrics.new_results.value == 1
            assert processor.metrics.cached_results.value == 0
            assert processor.metrics.num_cache_entries.value == 1

            await processor.process(LogEvent(event_1, original=b"", input_meta=InputMeta()))

            assert processor.metrics.new_results.value == 1
            assert processor.metrics.cached_results.value == 1
            assert processor.metrics.num_cache_entries.value == 1

            await processor.process(LogEvent(event_2, original=b"", input_meta=InputMeta()))

            assert processor.metrics.new_results.value == 2
            assert processor.metrics.cached_results.value == 1
            assert processor.metrics.num_cache_entries.value == 2

    async def test_resolve_from_cache_with_cache_smaller_than_results(self):
        config = deepcopy(self.CONFIG)
        config["max_cache_entries"] = 1
        rule = {
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_list": {".+ar": "res_bar", ".+oo": "res_foo"},
            },
        }
        config["rules"] = [rule]

        event_1 = {"to_resolve": "foo"}
        event_2 = {"to_resolve": "bar"}

        async with self.create_and_setup_processor(
            config_patch=config, mock_metrics=False
        ) as processor:
            await processor.process(LogEvent(event_1, original=b"", input_meta=InputMeta()))

            assert processor.metrics.new_results.value == 1
            assert processor.metrics.cached_results.value == 0
            assert processor.metrics.num_cache_entries.value == 1

            await processor.process(LogEvent(event_1, original=b"", input_meta=InputMeta()))

            assert processor.metrics.new_results.value == 1
            assert processor.metrics.cached_results.value == 1
            assert processor.metrics.num_cache_entries.value == 1

            await processor.process(LogEvent(event_2, original=b"", input_meta=InputMeta()))

            assert processor.metrics.new_results.value == 2
            assert processor.metrics.cached_results.value == 1
            assert processor.metrics.num_cache_entries.value == 1

    async def test_resolve_without_cache(self):
        config = deepcopy(self.CONFIG)
        config["max_cache_entries"] = 0

        event_1 = {"to_resolve": "foo"}
        event_2 = {"to_resolve": "bar"}

        rule = {
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_list": {".+ar": "res_bar", ".+oo": "res_foo"},
            },
        }
        config["rules"] = [rule]

        async with self.create_and_setup_processor(
            config_patch=config, mock_metrics=False
        ) as processor:
            await processor.process(LogEvent(event_1, original=b"", input_meta=InputMeta()))

            assert processor.metrics.new_results.value == 0
            assert processor.metrics.cached_results.value == 0
            assert processor.metrics.num_cache_entries.value == 0

            await processor.process(LogEvent(event_1, original=b"", input_meta=InputMeta()))

            assert processor.metrics.new_results.value == 0
            assert processor.metrics.cached_results.value == 0
            assert processor.metrics.num_cache_entries.value == 0

            await processor.process(LogEvent(event_2, original=b"", input_meta=InputMeta()))

            assert processor.metrics.new_results.value == 0
            assert processor.metrics.cached_results.value == 0
            assert processor.metrics.num_cache_entries.value == 0

    async def test_resolve_from_cache_with_update_interval(self):
        config = deepcopy(self.CONFIG)
        config["cache_metrics_interval"] = 2
        config["max_cache_entries"] = 10

        event_1 = {"to_resolve": "foo"}
        event_2 = {"to_resolve": "bar"}

        rule = {
            "filter": "to_resolve",
            "generic_resolver": {
                "field_mapping": {"to_resolve": "resolved"},
                "resolve_list": {".+ar": "res_bar", ".+oo": "res_foo"},
            },
        }
        config["rules"] = [rule]

        async with self.create_and_setup_processor(
            config_patch=config, mock_metrics=False
        ) as processor:
            await processor.process(LogEvent(event_1, original=b"", input_meta=InputMeta()))

            assert processor.metrics.new_results.value == 0
            assert processor.metrics.cached_results.value == 0
            assert processor.metrics.num_cache_entries.value == 0

            await processor.process(LogEvent(event_1, original=b"", input_meta=InputMeta()))

            assert processor.metrics.new_results.value == 1
            assert processor.metrics.cached_results.value == 1
            assert processor.metrics.num_cache_entries.value == 1

            await processor.process(LogEvent(event_2, original=b"", input_meta=InputMeta()))

            assert processor.metrics.new_results.value == 1
            assert processor.metrics.cached_results.value == 1
            assert processor.metrics.num_cache_entries.value == 1

            await processor.process(LogEvent(event_2, original=b"", input_meta=InputMeta()))

            assert processor.metrics.new_results.value == 2
            assert processor.metrics.cached_results.value == 2
            assert processor.metrics.num_cache_entries.value == 2
