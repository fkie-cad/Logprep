# pylint: disable=protected-access
# pylint: disable=missing-module-docstring
# pylint: disable=wrong-import-position
# pylint: disable=wrong-import-order
import re
from copy import deepcopy

import pytest
from dateutil.tz import tzoffset, tzutc  # type: ignore

from logprep.ng.abc.event import InputMeta, LogEvent
from logprep.ng.processor.datetime_extractor.processor import DatetimeExtractor
from logprep.processor.base.exceptions import FieldExistsWarning
from tests.unit.ng.processor.base import BaseProcessorTestCase
from tests.unit.processor.datetime_extractor.test_datetime_extractor import (
    failure_test_cases as non_ng_failure_test_cases,
)

failure_test_cases = deepcopy(non_ng_failure_test_cases)


class TestDatetimeExtractor(BaseProcessorTestCase[DatetimeExtractor]):
    CONFIG = {
        "type": "datetime_extractor",
        "rules": ["tests/testdata/unit/datetime_extractor/rules"],
    }

    async def test_an_event_extracted_datetime_utc(self):
        timestamp = "2019-07-30T14:37:42.861Z"
        document = LogEvent(
            {"@timestamp": timestamp, "winlog": {"event_id": 123}},
            original=b"",
            input_meta=InputMeta(),
        )

        await self.object.setup()
        await self.object.process(document)

        expected = LogEvent(
            {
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
            },
            original=b"",
            input_meta=InputMeta(),
        )
        assert document == expected

    @pytest.mark.parametrize("event, expected, error", failure_test_cases)
    async def test_testcases_failure_handling(self, event, expected, error):
        document = LogEvent(event, original=b"", input_meta=InputMeta())
        rule = {
            "filter": "message",
            "datetime_extractor": {"source_fields": ["timestamp"], "target_field": "split"},
        }
        config = deepcopy(self.CONFIG)
        config["rules"] = [rule]

        async with self.create_and_setup_processor(config_patch=config) as instance:
            result = await instance.process(document)

        assert not result.errors
        assert len(result.warnings) == 1
        assert re.match(rf".*{error}", str(result.warnings[0]))
        assert document.data == expected

    async def test_an_event_extracted_datetime_plus_one(self):
        timestamp = "2019-07-30T14:37:42.861+01:00"
        document = LogEvent(
            {"@timestamp": timestamp, "winlog": {"event_id": 123}},
            original=b"",
            input_meta=InputMeta(),
        )

        await self.object.setup()
        await self.object.process(document)

        expected = LogEvent(
            {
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
            },
            original=b"",
            input_meta=InputMeta(),
        )
        assert document == expected

    async def test_an_event_extracted_datetime_and_local_utc_without_delta(self):
        self.object._local_timezone = tzutc()
        self.object._local_timezone_name = DatetimeExtractor._get_timezone_name(
            self.object._local_timezone
        )

        timestamp = "2019-07-30T14:37:42.861+00:00"
        document = LogEvent(
            {"@timestamp": timestamp, "winlog": {"event_id": 123}},
            original=b"",
            input_meta=InputMeta(),
        )

        await self.object.setup()
        await self.object.process(document)

        tz_local_name = "+0000"
        local_hour_delta, local_minute_delta, local_timezone = self._parse_local_tz(tz_local_name)

        expected = LogEvent(
            {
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
            },
            original=b"",
            input_meta=InputMeta(),
        )
        assert document == expected

    async def test_non_utc_timezone(self):
        tz_plus3 = tzoffset(None, 3 * 3600)
        result = DatetimeExtractor._get_timezone_name(tz_plus3)
        assert result == "UTC+03:00"

    async def test_deletes_source_field(self):
        document = LogEvent(
            {"@timestamp": "2019-07-30T14:37:42.861+00:00", "winlog": {"event_id": 123}},
            original=b"test_message",
            input_meta=InputMeta(),
        )
        rule = {
            "filter": "@timestamp",
            "datetime_extractor": {
                "source_fields": ["@timestamp"],
                "target_field": "split_@timestamp",
                "delete_source_fields": True,
            },
            "description": "",
        }
        config = deepcopy(self.CONFIG)
        config["rules"] = [rule]

        async with self.create_and_setup_processor(config_patch=config) as instance:
            instance._local_timezone = tzutc()
            instance._local_timezone_name = DatetimeExtractor._get_timezone_name(
                instance._local_timezone
            )
            await instance.process(document)

        expected = LogEvent(
            {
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
            },
            original=b"test_message",
            input_meta=InputMeta(),
        )
        assert document == expected

    async def test_overwrite_target(self):
        document = LogEvent(
            {"@timestamp": "2019-07-30T14:37:42.861+00:00", "winlog": {"event_id": 123}},
            original=b"",
            input_meta=InputMeta(),
        )
        rule = {
            "filter": "@timestamp",
            "datetime_extractor": {
                "source_fields": ["@timestamp"],
                "target_field": "@timestamp",
                "overwrite_target": True,
            },
            "description": "",
        }
        config = deepcopy(self.CONFIG)
        config["rules"] = [rule]

        async with self.create_and_setup_processor(config_patch=config) as instance:
            instance._local_timezone = tzutc()
            instance._local_timezone_name = DatetimeExtractor._get_timezone_name(
                instance._local_timezone
            )
            await instance.process(document)

        expected = LogEvent(
            {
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
            },
            original=b"",
            input_meta=InputMeta(),
        )
        assert document == expected

    async def test_existing_target_raises_if_not_overwrite_target(self):
        document = LogEvent(
            {"@timestamp": "2019-07-30T14:37:42.861+00:00", "winlog": {"event_id": 123}},
            original=b"",
            input_meta=InputMeta(),
        )
        rule = {
            "filter": "@timestamp",
            "datetime_extractor": {
                "source_fields": ["@timestamp"],
                "target_field": "@timestamp",
                "overwrite_target": False,
            },
            "description": "",
        }
        config = deepcopy(self.CONFIG)
        config["rules"] = [rule]

        async with self.create_and_setup_processor(config_patch=config) as instance:
            result = await instance.process(document)

        assert len(result.warnings) == 1
        assert isinstance(result.warnings[0], FieldExistsWarning)

    @staticmethod
    def _parse_local_tz(tz_local_name):
        sign = tz_local_name[:1]
        hour = tz_local_name[1:-2]
        minute = tz_local_name[3:]
        timezone_utc = f"UTC{sign}{hour}:{minute}" if hour != "00" or minute != "00" else "UTC"
        return int(f"{sign}{hour}"), int(f"{sign}{minute}"), timezone_utc
