# pylint: disable=protected-access
# pylint: disable=missing-docstring
# pylint: disable=R0801

from copy import deepcopy

import pytest

from logprep.ng.abc.event import InputMeta, LogEvent
from logprep.ng.processor.domain_label_extractor.processor import DomainLabelExtractor
from logprep.processor.base.exceptions import (
    FieldExistsWarning,
    ProcessingCriticalError,
)
from tests.unit.ng.processor.base import BaseProcessorTestCase
from tests.unit.processor.domain_label_extractor.test_domain_label_extractor import (
    failure_test_cases as non_ng_failure_test_cases,
)
from tests.unit.processor.domain_label_extractor.test_domain_label_extractor import (
    multi_rule_test_cases as non_ng_multi_rule_test_cases,
)
from tests.unit.processor.domain_label_extractor.test_domain_label_extractor import (
    test_cases as non_ng_test_cases,
)
from tests.utils import ProcessorFailureTestCase, ProcessorTestCase

test_cases: list[ProcessorTestCase] = deepcopy(non_ng_test_cases)
failure_test_cases: list[ProcessorFailureTestCase] = deepcopy(non_ng_failure_test_cases)
multi_rule_test_cases = deepcopy(non_ng_multi_rule_test_cases)


class TestDomainLabelExtractor(BaseProcessorTestCase[DomainLabelExtractor]):
    CONFIG = {
        "type": "domain_label_extractor",
        "rules": ["tests/testdata/unit/domain_label_extractor/rules"],
        "tree_config": "tests/testdata/unit/shared_data/tree_config.json",
    }

    @pytest.mark.parametrize("case", test_cases, ids=lambda c: c.id)
    async def test_testcases(self, case: ProcessorTestCase):
        event = LogEvent(deepcopy(case.event), original=b"", input_meta=InputMeta())
        async with self.create_and_setup_processor(
            config_patch={"rules": [case.rule]}
        ) as processor:
            result = await processor.process(event)
        assert result.data == case.expected

    @pytest.mark.parametrize("case", failure_test_cases, ids=lambda c: c.id)
    async def test_failure_testcases(self, case: ProcessorFailureTestCase):
        event = LogEvent(deepcopy(case.event), original=b"", input_meta=InputMeta())
        async with self.create_and_setup_processor(
            config_patch={"rules": [case.rule]}
        ) as processor:
            result = await processor.process(event)
        assert len(result.warnings) == 1
        assert case.expected_error is not None
        assert isinstance(result.warnings[0], case.expected_error)

    @pytest.mark.parametrize(
        ("document", "expected_output"),
        multi_rule_test_cases,
        ids=[
            "two invalid domains",
            "two domains one is invalid",
            "two domains one is invalid one has ip",
        ],
    )
    async def test_domain_extractor_multi_rule(self, document, expected_output):
        event = LogEvent(deepcopy(document), original=b"test_message", input_meta=InputMeta())
        async with self.create_and_setup_processor() as processor:
            result = await processor.process(event)
        assert result.data == expected_output

    async def test_new_non_default_tagging_field(self):
        document = {"url": {"domain": "http://["}}
        expected_output = {
            "url": {"domain": "http://["},
            "special_tags": ["invalid_domain_in_url_domain"],
        }
        event = LogEvent(document, original=b"test_message", input_meta=InputMeta())
        async with self.create_and_setup_processor(
            config_patch={"tagging_field_name": "special_tags"}
        ) as processor:
            await processor.process(event)
        assert event.data == expected_output

    async def test_append_to_non_default_tagging_field(self):
        document = {"url": {"domain": "http://["}, "special_tags": ["source"]}
        expected_output = {
            "url": {"domain": "http://["},
            "special_tags": ["source", "invalid_domain_in_url_domain"],
        }
        event = LogEvent(document, original=b"test_message", input_meta=InputMeta())
        async with self.create_and_setup_processor(
            config_patch={"tagging_field_name": "special_tags"}
        ) as processor:
            await processor.process(event)
        assert event.data == expected_output

    async def test_domain_extraction_with_existing_output_field(self):
        document = {"url": {"domain": "test.domain.de", "subdomain": "exists already"}}
        event = LogEvent(document, original=b"test_message", input_meta=InputMeta())
        async with self.create_and_setup_processor() as processor:
            result = await processor.process(event)
        assert len(result.warnings) == 1
        assert isinstance(result.warnings[0], FieldExistsWarning)

    async def test_raises_on_invalid_tagging_field(self):
        document = {"url": {"domain": "http://["}, "special_tags": False}
        event = LogEvent(document, original=b"", input_meta=InputMeta())
        async with self.create_and_setup_processor(
            config_patch={"tagging_field_name": "special_tags"}
        ) as processor:
            result = await processor.process(event)
        assert len(result.errors) == 1
        assert isinstance(result.errors[0], ProcessingCriticalError)

    async def test_raises_field_exists_warning_if_target_field_exists(self):
        document = {"url": {"domain": "test.domain.de", "subdomain": "exists already"}}
        expected = {
            "tags": ["_domain_label_extractor_failure"],
            "url": {
                "domain": "test.domain.de",
                "subdomain": "exists already",
                "registered_domain": "domain.de",
                "top_level_domain": "de",
            },
        }
        event = LogEvent(document, original=b"test_message", input_meta=InputMeta())
        async with self.create_and_setup_processor() as processor:
            result = await processor.process(event)
        assert len(result.warnings) == 1
        assert isinstance(result.warnings[0], FieldExistsWarning)
        assert event.data == expected
