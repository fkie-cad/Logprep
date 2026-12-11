# pylint: disable=missing-docstring
# pylint: disable=protected-access
import uuid
from copy import deepcopy
from unittest import mock

import pytest

from logprep.ng.abc.event import InputMeta, LogEvent
from logprep.ng.processor.selective_extractor.extracted_event import ExtractedEvent
from logprep.ng.processor.selective_extractor.processor import SelectiveExtractor
from logprep.processor.base.exceptions import ProcessingCriticalError, ProcessingWarning
from logprep.util.field_template import FieldTemplateFunctionError
from tests.conftest import ProcessorFailureTestCase, ProcessorTestCase, to_pytest_params
from tests.unit.ng.processor.base import BaseProcessorTestCase
from tests.unit.processor.selective_extractor.test_selective_extractor import (
    failure_test_cases as non_ng_failure_test_cases,
)
from tests.unit.processor.selective_extractor.test_selective_extractor import (
    test_cases as non_ng_test_cases,
)

test_cases = deepcopy(non_ng_test_cases)
failure_test_cases = deepcopy(non_ng_failure_test_cases)


class TestSelectiveExtractor(BaseProcessorTestCase[SelectiveExtractor]):
    CONFIG = {
        "type": "selective_extractor",
        "rules": ["tests/testdata/unit/selective_extractor/rules"],
    }

    @pytest.mark.parametrize("case", test_cases, ids=lambda c: c.id)
    async def test_testcases(self, case: ProcessorTestCase, provision_context):
        rule, expected = case.rule, case.expected
        provision_context(case.context if case.context is not None else {})

        original_data = deepcopy(case.event)
        event = LogEvent(case.event, original=b"", input_meta=InputMeta())

        async with self.create_and_setup_processor(config_patch={"rules": [rule]}) as processor:
            await processor.process(event)

        if case.expected_extras:
            expected_events = [
                ExtractedEvent(extra_event, output_name=output_name, output_target=output_target)
                for extra_event, outputs in case.expected_extras
                for output_name, output_target in outputs
            ]
            assert all(isinstance(extra, ExtractedEvent) for extra in event.extra_data)
            assert event.extra_data == expected_events
            assert event.data == expected
            return
        if expected == {} and rule["selective_extractor"].get("ignore_missing_fields") is False:
            assert event.data == original_data
            assert event.extra_data == []
            assert event.warnings == []
            assert len(event.errors) == 1
            assert isinstance(event.errors[0], ProcessingCriticalError)
            return
        if "_selective_extractor_missing_field_warning" in expected.get("tags", []):
            assert event.data == expected
            assert event.extra_data == []
            assert event.errors == []
            assert len(event.warnings) == 1
            assert isinstance(event.warnings[0], ProcessingWarning)
            return
        if "event_template" in rule["selective_extractor"]:
            expected_events = [
                ExtractedEvent(expected, output_name=output_name, output_target=output_target)
                for output in rule["selective_extractor"]["outputs"]
                for output_name, output_target in output.items()
                if expected
            ]
            assert event.extra_data == expected_events
            assert event.data == original_data
            assert event.errors == []
            assert event.warnings == []
        else:
            assert event.data == expected

    @pytest.mark.parametrize("case", failure_test_cases, ids=lambda c: c.id)
    async def test_template_failures(self, case: ProcessorFailureTestCase):
        expected_error = case.expected_error
        assert expected_error is not None

        original_data = deepcopy(case.event)
        event = LogEvent(case.event, original=b"", input_meta=InputMeta())

        async with self.create_and_setup_processor(
            config_patch={"rules": [case.rule]}
        ) as processor:
            await processor.process(event)

        if expected_error is ProcessingCriticalError:
            assert event.data == original_data
            assert event.extra_data == []
            assert event.warnings == []
            assert len(event.errors) == 1
            error = event.errors[0]
            assert isinstance(error, ProcessingCriticalError)
            assert case.error_message in str(error)
            assert isinstance(error.__cause__, FieldTemplateFunctionError)
            assert isinstance(error.__cause__.__cause__, (ValueError, TypeError))
            return
        assert expected_error is ProcessingWarning
        assert event.data == case.expected
        assert event.extra_data == []
        assert event.errors == []
        assert len(event.warnings) == 1
        assert isinstance(event.warnings[0], ProcessingWarning)

    async def test_selective_extractor_does_not_change_orig_doc(self):
        document = {"user": "test_user", "other": "field"}
        exp_document = {"user": "test_user", "other": "field"}
        event = LogEvent(document, original=document, input_meta=InputMeta())

        async with self.create_and_setup_processor() as processor:
            await processor.process(event)

        assert document == exp_document

    async def test_process_adds_extracted_event_to_extra_data(self):
        document = {"message": "test_message", "field1": 1, "field2": 2}
        event = LogEvent(document, original=document, input_meta=InputMeta())

        async with self.create_and_setup_processor() as processor:
            result = await processor.process(event)

        assert len(result.extra_data) == 1
        extracted_event = result.extra_data[0]
        assert isinstance(extracted_event, ExtractedEvent)

    async def test_process_returns_event_extra_data_with_extraction_fields_from_rule(self):
        field_name = f"{uuid.uuid4()}"
        rule = {
            "filter": field_name,
            "selective_extractor": {
                "source_fields": [field_name],
                "outputs": [{"kafka": "topic"}],
            },
        }
        document = {field_name: "the value"}
        event = LogEvent(document, original=document, input_meta=InputMeta())

        async with self.create_and_setup_processor(config_patch={"rules": [rule]}) as processor:
            result = await processor.process(event)

        extracted_event = result.extra_data[0]
        assert field_name in extracted_event.data

    async def test_process_returns_selective_extractor_outputs(self):
        field_name = f"{uuid.uuid4()}"
        rule = {
            "filter": field_name,
            "selective_extractor": {
                "source_fields": [field_name],
                "outputs": [{"opensearch": "my topic"}],
            },
        }
        document = {field_name: "test_message", "other": "field"}
        event = LogEvent(document, original=document, input_meta=InputMeta())

        async with self.create_and_setup_processor(config_patch={"rules": [rule]}) as processor:
            result = await processor.process(event)

        extracted_event = result.extra_data[0]
        assert extracted_event.output_name == "opensearch"
        assert extracted_event.output_target == "my topic"

    async def test_process_returns_none_when_no_extraction_field_matches(self):
        document = {"nomessage": "test_message", "other": "field"}
        event = LogEvent(document, original=document, input_meta=InputMeta())

        async with self.create_and_setup_processor() as processor:
            result = await processor.process(event)

        assert isinstance(result, LogEvent)
        assert result.extra_data == []
        assert result.errors == []

    async def test_gets_matching_rules_from_rules_tree(self):
        async with self.create_and_setup_processor() as processor:
            matching_rules = processor._rule_tree.get_matching_rules({"message": "the message"})

        assert isinstance(matching_rules, list)
        assert len(matching_rules) > 0

    async def test_apply_rules_is_called(self):
        async with self.create_and_setup_processor() as processor:
            with mock.patch(
                f"{processor.__module__}.{processor.__class__.__name__}._apply_rules"
            ) as mock_apply_rules:
                event = LogEvent({"message": "the message"}, original=b"", input_meta=InputMeta())
                await processor.process(event)
                mock_apply_rules.assert_called()

    async def test_process_clears_internal_extracted_events_list_before_every_event(self):
        document = {"message": "test_message", "field1": 1, "field2": 2}
        event = LogEvent(document, original=document, input_meta=InputMeta())

        async with self.create_and_setup_processor() as processor:
            await processor.process(event)

            assert len(processor._event.extra_data) == 1
            event = LogEvent(document, original=document, input_meta=InputMeta())

            await processor.process(event)

            assert len(processor._event.extra_data) == 1
