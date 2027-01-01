# pylint: disable=protected-access
# pylint: disable=missing-module-docstring
# pylint: disable=wrong-import-position
# pylint: disable=wrong-import-order

import re

import pytest
from dateutil.tz import tzutc

from logprep.processor.base.exceptions import FieldExistsWarning
from logprep.processor.datetime_extractor.processor import DatetimeExtractor
from tests.unit.processor.base import BaseProcessorTestCase

failure_test_cases = [
    pytest.param(
        {"message": "foo"},
        {"message": "foo", "tags": ["_datetime_extractor_missing_field_warning"]},
        r"missing source_fields: \['timestamp'\]",
        id="source field does not exist",
    ),
    pytest.param(
        {"message": "foo", "timestamp": None},
        {
            "message": "foo",
            "timestamp": None,
            "tags": ["_datetime_extractor_missing_field_warning"],
        },
        r"missing source_fields: \['timestamp'\]",
        id="source field is null",
    ),
    pytest.param(
        {"message": "foo", "timestamp": 1564497462},
        {"message": "foo", "timestamp": 1564497462, "tags": ["_datetime_extractor_failure"]},
        "expected string as source field value, got <class 'int'>",
        id="source field is not a string",
    ),
    pytest.param(
        {"message": "foo", "timestamp": "not a timestamp"},
        {"message": "foo", "timestamp": "not a timestamp", "tags": ["_datetime_extractor_failure"]},
        "Could not parse timestamp",
        id="source field is not a timestamp",
    ),
]


class TestDatetimeExtractor(BaseProcessorTestCase):
    CONFIG = {
        "type": "datetime_extractor",
        "rules": ["tests/testdata/unit/datetime_extractor/rules"],
    }

    def test_an_event_extracted_datetime_utc(self):
        timestamp = "2019-07-30T14:37:42.861Z"
        document = {"@timestamp": timestamp, "winlog": {"event_id": 123}}

        self.object.process(document)

        expected = {
            "@timestamp": timestamp,
            "winlog": {"event_id": 123},
            "split_@timestamp": {
                "day": 30,
                "hour": 14,
                "microsecond": 861000,
                "minute": 37,
                "month": 7,
                "second": 42,
                "timezone": "UTC",
                "weekday": "Tuesday",
                "year": 2019,
            },
        }
        assert document == expected

    def test_an_event_extracted_datetime_plus_one(self):
        timestamp = "2019-07-30T14:37:42.861+01:00"
        document = {"@timestamp": timestamp, "winlog": {"event_id": 123}}

        self.object.process(document)

        expected = {
            "@timestamp": timestamp,
            "winlog": {"event_id": 123},
            "split_@timestamp": {
                "day": 30,
                "hour": 14,
                "microsecond": 861000,
                "minute": 37,
                "month": 7,
                "second": 42,
                "timezone": "UTC+01:00",
                "weekday": "Tuesday",
                "year": 2019,
            },
        }
        assert document == expected

    def test_an_event_extracted_datetime_and_local_utc_without_delta(self):
        self.object._local_timezone = tzutc()
        self.object._local_timezone_name = DatetimeExtractor._get_timezone_name(
            self.object._local_timezone
        )

        timestamp = "2019-07-30T14:37:42.861+00:00"
        document = {"@timestamp": timestamp, "winlog": {"event_id": 123}}

        self.object.process(document)

        tz_local_name = "+0000"
        local_hour_delta, local_minute_delta, local_timezone = self._parse_local_tz(tz_local_name)

        expected = {
            "@timestamp": timestamp,
            "winlog": {"event_id": 123},
            "split_@timestamp": {
                "day": 30,
                "hour": 14 + local_hour_delta,
                "microsecond": 861000,
                "minute": 37 + local_minute_delta,
                "month": 7,
                "second": 42,
                "timezone": local_timezone,
                "weekday": "Tuesday",
                "year": 2019,
            },
        }
        assert document == expected

    def test_deletes_source_field(self):
        document = {"@timestamp": "2019-07-30T14:37:42.861+00:00", "winlog": {"event_id": 123}}
        rule = {
            "filter": "@timestamp",
            "datetime_extractor": {
                "source_fields": ["@timestamp"],
                "target_field": "split_@timestamp",
                "delete_source_fields": True,
            },
            "description": "",
        }
        self._load_rule(rule)
        self.object._local_timezone = tzutc()
        self.object._local_timezone_name = DatetimeExtractor._get_timezone_name(
            self.object._local_timezone
        )
        self.object.process(document)
        expected = {
            "winlog": {"event_id": 123},
            "split_@timestamp": {
                "year": 2019,
                "month": 7,
                "day": 30,
                "hour": 14,
                "minute": 37,
                "second": 42,
                "microsecond": 861000,
                "weekday": "Tuesday",
                "timezone": "UTC",
            },
        }
        assert document == expected

    def test_overwrite_target(self):
        document = {"@timestamp": "2019-07-30T14:37:42.861+00:00", "winlog": {"event_id": 123}}
        rule = {
            "filter": "@timestamp",
            "datetime_extractor": {
                "source_fields": ["@timestamp"],
                "target_field": "@timestamp",
                "overwrite_target": True,
            },
            "description": "",
        }
        self._load_rule(rule)
        self.object._local_timezone = tzutc()
        self.object._local_timezone_name = DatetimeExtractor._get_timezone_name(
            self.object._local_timezone
        )
        self.object.process(document)
        expected = {
            "winlog": {"event_id": 123},
            "@timestamp": {
                "year": 2019,
                "month": 7,
                "day": 30,
                "hour": 14,
                "minute": 37,
                "second": 42,
                "microsecond": 861000,
                "weekday": "Tuesday",
                "timezone": "UTC",
            },
        }
        assert document == expected

    def test_existing_target_raises_if_not_overwrite_target(self):
        document = {"@timestamp": "2019-07-30T14:37:42.861+00:00", "winlog": {"event_id": 123}}
        rule = {
            "filter": "@timestamp",
            "datetime_extractor": {
                "source_fields": ["@timestamp"],
                "target_field": "@timestamp",
                "overwrite_target": False,
            },
            "description": "",
        }
        self._load_rule(rule)
        result = self.object.process(document)
        assert len(result.warnings) == 1
        assert isinstance(result.warnings[0], FieldExistsWarning)

    @pytest.mark.parametrize("event, expected, error", failure_test_cases)
    def test_testcases_failure_handling(self, event, expected, error):
        rule = {
            "filter": "message",
            "datetime_extractor": {"source_fields": ["timestamp"], "target_field": "split"},
        }
        self._load_rule(rule)
        result = self.object.process(event)
        assert not result.errors
        assert len(result.warnings) == 1
        assert re.match(rf".*{error}", str(result.warnings[0]))
        assert event == expected

    @staticmethod
    def _parse_local_tz(tz_local_name):
        sign = tz_local_name[:1]
        hour = tz_local_name[1:-2]
        minute = tz_local_name[3:]
        timezone_utc = f"UTC{sign}{hour}:{minute}" if hour != "00" or minute != "00" else "UTC"
        return int(f"{sign}{hour}"), int(f"{sign}{minute}"), timezone_utc
