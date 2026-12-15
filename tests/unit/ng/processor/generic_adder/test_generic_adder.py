# pylint: disable=duplicate-code
# pylint: disable=missing-docstring
# pylint: disable=protected-access
import re
from copy import deepcopy
from uuid import uuid4

import pytest

from logprep.factory_error import InvalidResourcesError
from logprep.ng.abc.event import InputMeta, LogEvent
from logprep.ng.processor.generic_adder.processor import GenericAdder
from logprep.ng.util.getter import HttpGetter
from logprep.processor.base.exceptions import ProcessingWarning
from logprep.util.helper import JsonObject
from tests.unit.ng.processor.base import BaseProcessorTestCase
from tests.unit.processor.generic_adder.test_generic_adder import (
    failure_test_cases as non_ng_failure_test_cases,
)
from tests.unit.processor.generic_adder.test_generic_adder import (
    invalid_setup_test_cases as non_ng_invalid_setup_test_cases,
)
from tests.unit.processor.generic_adder.test_generic_adder import (
    test_cases as non_ng_test_cases,
)
from tests.utils import Endpoint, ProcessorFailureTestCase, ProcessorTestCase

RULES_DIR_MISSING = "tests/testdata/unit/generic_adder/rules_missing"
RULES_DIR_INVALID = "tests/testdata/unit/generic_adder/rules_invalid"

test_cases: list[ProcessorTestCase] = deepcopy(non_ng_test_cases)
failure_test_cases: list[ProcessorFailureTestCase] = deepcopy(non_ng_failure_test_cases)
invalid_setup_test_cases: list[ProcessorFailureTestCase] = deepcopy(non_ng_invalid_setup_test_cases)


class TestGenericAdder(BaseProcessorTestCase[GenericAdder]):
    CONFIG = {
        "type": "generic_adder",
        "rules": ["tests/testdata/unit/generic_adder/rules"],
    }

    @pytest.mark.parametrize("case", test_cases, ids=lambda c: c.id)
    async def test_testcases(self, case: ProcessorTestCase, provision_context):
        provision_context(*(deepcopy(case.context) or []))
        config = deepcopy(self.CONFIG)
        config["rules"] = [case.rule]
        event = LogEvent(deepcopy(case.event), original=b"", input_meta=InputMeta())

        async with self.create_and_setup_processor(config_patch=config) as processor:
            await processor.process(event)

        assert event.data == case.expected

    @pytest.mark.parametrize("case", failure_test_cases, ids=lambda c: c.id)
    async def test_failure_testcases(self, case: ProcessorFailureTestCase):
        config = deepcopy(self.CONFIG)
        config["rules"] = [case.rule]
        event = LogEvent(deepcopy(case.event), original=b"", input_meta=InputMeta())

        async with self.create_and_setup_processor(config_patch=config) as processor:
            result = await processor.process(event)

        assert result.errors == []
        assert len(result.warnings) == 1
        assert re.search(case.error_message, str(result.warnings[0]))
        assert event.data == case.expected

    @pytest.mark.parametrize("case", invalid_setup_test_cases, ids=lambda c: c.id)
    async def test_setup_failure_handling(self, case: ProcessorFailureTestCase):
        config = deepcopy(self.CONFIG)
        config["rules"] = [case.rule]
        assert case.expected_error is not None

        with pytest.raises(case.expected_error, match=case.error_message):
            async with self.create_and_setup_processor(config_patch=config):
                pass

    async def test_add_generic_fields_from_file_missing_and_existing_with_all_required(self):
        with pytest.raises(InvalidResourcesError, match=r"'I_DO_NOT_EXIST'.*No.*file"):
            async with self.create_and_setup_processor(config_patch={"rules": [RULES_DIR_MISSING]}):
                pass

    async def test_add_generic_fields_from_file_invalid(self):
        event = LogEvent(
            {"add_list_invalid_generic_test": True}, original=b"", input_meta=InputMeta()
        )

        async with self.create_and_setup_processor(
            config_patch={"rules": [RULES_DIR_INVALID]}
        ) as processor:
            result = await processor.process(event)

        assert len(result.warnings) == 1
        assert isinstance(result.warnings[0], ProcessingWarning)
        assert "without target_field must contain a mapping" in str(result.warnings[0])

    async def test_add_only_copies(self):
        rule = {
            "filter": "*",
            "generic_adder": {
                "add": {
                    "some_list_field": ["some_value"],
                    "some_dict_field": {"some_key": "some_value"},
                }
            },
        }
        event = LogEvent({}, original=b"", input_meta=InputMeta())

        async with self.create_and_setup_processor(config_patch={"rules": [rule]}) as processor:
            await processor.process(event)
            rule_add = await processor.rules[0].add({})

            assert event.data["some_list_field"] == ["some_value"]
            assert (
                event.data["some_list_field"] is not rule_add["some_list_field"]
            ), "only copies in events"
            assert event.data["some_dict_field"] == {"some_key": "some_value"}
            assert (
                event.data["some_dict_field"] is not rule_add["some_dict_field"]
            ), "only copies in events"

    async def test_adds_response_from_event_templated_url(self, provision_context):
        base_url = f"http://{uuid4()}.dd"
        response_content: JsonObject = {
            "user": {"name": "Alice"},
            "risk": {"score": 7},
        }
        provision_context(Endpoint(url=f"{base_url}/acme", json=response_content))
        rule = {
            "filter": "*",
            "generic_adder": {
                "add_from_uri": {
                    "uri": f"{base_url}/${{tenant.id}}",
                    "target_field": "enrichment",
                }
            },
        }
        event = LogEvent({"tenant": {"id": "acme"}}, original=b"", input_meta=InputMeta())

        async with self.create_and_setup_processor(config_patch={"rules": [rule]}) as processor:
            result = await processor.process(event)

        assert result.errors == []
        assert event.data == {
            "tenant": {"id": "acme"},
            "enrichment": response_content,
        }

    async def test_shutdown_removes_dynamic_uri_callbacks(self, provision_context):
        base_url = "https://example.dd"
        resolved_url = f"{base_url}/acme"
        endpoint = Endpoint(url=resolved_url, json={"value": 1})
        provision_context(endpoint)
        rule = {
            "filter": "*",
            "generic_adder": {
                "add_from_uri": {
                    "uri": f"{base_url}/${{tenant}}",
                    "target_field": "enrichment",
                }
            },
        }
        event = LogEvent({"tenant": "acme"}, original=b"", input_meta=InputMeta())

        async with self.create_and_setup_processor(config_patch={"rules": [rule]}) as processor:
            result = await processor.process(event)
            assert result.data == {
                "tenant": "acme",
                "enrichment": {"value": 1},
            }
            assert endpoint.call_count == 1
            shared = HttpGetter._target_to_data_caches[resolved_url]
            assert len(shared.callbacks) == 1
            assert len(shared.cleanup_callbacks) == 1

        assert shared.callbacks == []
        assert shared.cleanup_callbacks == []

    async def test_dynamic_url_failure_is_event_scoped(self, provision_context):
        base_url = f"http://{uuid4()}.dd"
        failed_url = f"{base_url}/acme"
        successful_url = f"{base_url}/beta"
        provision_context(
            Endpoint(url=failed_url, status=500, repeat=2),
            Endpoint(url=successful_url, json={"risk": {"score": 7}}),
        )
        rule_config = {
            "filter": "*",
            "generic_adder": {
                "add_from_uri": {
                    "uri": f"{base_url}/${{tenant}}",
                    "target_field": "enrichment",
                }
            },
        }
        failed_event = LogEvent({"tenant": "acme"}, original=b"", input_meta=InputMeta())
        successful_event = LogEvent({"tenant": "beta"}, original=b"", input_meta=InputMeta())

        async with self.create_and_setup_processor(
            config_patch={"rules": [rule_config]}
        ) as processor:
            rule = processor.rules[0]
            failed_result = await processor.process(failed_event)
            successful_result = await processor.process(successful_event)

            assert failed_result.errors == []
            assert len(failed_result.warnings) == 1
            assert isinstance(failed_result.warnings[0], ProcessingWarning)
            assert failed_event.data == {
                "tenant": "acme",
                "tags": ["_generic_adder_failure"],
            }
            assert rule.data_error is None
            assert len(HttpGetter._target_to_data_caches[failed_url].callbacks) == 1
            assert len(HttpGetter._target_to_data_caches[failed_url].cleanup_callbacks) == 1

            assert successful_result.errors == []
            assert successful_result.warnings == []
            assert successful_event.data == {
                "tenant": "beta",
                "enrichment": {"risk": {"score": 7}},
            }

    async def test_has_async_io(self):
        processor = self._create_test_instance(deepcopy(self.CONFIG))
        assert processor.has_asyncio() is True
