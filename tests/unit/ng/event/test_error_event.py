# pylint: disable=missing-docstring
# pylint: disable=protected-access
# pylint: disable=too-few-public-methods
# pylint: disable=redefined-slots-in-subclass
# pylint: disable=attribute-defined-outside-init


import json

from attrs import define

from logprep.ng.abc.event import ErrorEvent, ExtraDataEvent, InputMeta, LogEvent
from logprep.processor.base.exceptions import ProcessingWarning
from tests.unit.ng.event.test_event import TestEventClass


@define
class DummyChildEvent(ExtraDataEvent):
    pass


class TestErrorEvents(TestEventClass):

    def _create_test_event(self, data):
        return ErrorEvent(data, input_meta=InputMeta())

    def setup_method(self):

        self.child1_event = DummyChildEvent({"c1": 1}, output_name="whatever", output_target=None)
        self.child2_event = DummyChildEvent(
            {"c2": 2}, output_name="whatever", output_target="custom"
        )

        self.log_event = LogEvent(
            data={"foo": "bar"}, original=b"raw", extra_data=[], input_meta=InputMeta()
        )

    def test_event_initializes(self):
        self.log_event.extra_data = [self.child2_event]
        self.log_event.errors.append(ValueError("Some value is wrong"))
        error_event = ErrorEvent.from_failed_event(self.log_event)

        assert isinstance(error_event.data["@timestamp"], str)
        assert error_event.data["original"] == "raw"
        assert isinstance(error_event.data["event"], str)
        assert error_event.data["event"] == '{"foo": "bar"}'
        assert isinstance(error_event.data["errors"], str)
        assert "Some value is wrong" in error_event.data["errors"]
        assert error_event.data["event"] == json.dumps(self.log_event.data)

    def test_from_failed_event_contains_warnings(self):
        self.log_event.warnings.append(ProcessingWarning("field is missing", None, None))

        error_event = ErrorEvent.from_failed_event(self.log_event)

        assert "field is missing" in error_event.reason

    def test_from_failed_event_contains_errors_and_warnings(self):
        self.log_event.mark_failed(ValueError("Some value is wrong"))
        self.log_event.warnings.append(ProcessingWarning("field is missing", None, None))

        error_event = ErrorEvent.from_failed_event(self.log_event)

        assert "Some value is wrong" in error_event.reason
        assert "field is missing" in error_event.reason

    def test_from_failed_event_without_cause(self):
        assert ErrorEvent.from_failed_event(self.log_event).reason == "Unknown error"
