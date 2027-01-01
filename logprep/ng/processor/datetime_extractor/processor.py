"""
|PROCESSOR_NAME|
================

The `datetime_extractor` is a processor that can extract timestamps from a field and
split it into its parts.

Processor Configuration
^^^^^^^^^^^^^^^^^^^^^^^
..  code-block:: yaml
    :linenos:

    - datetimeextractorname:
        type: datetime_extractor
        rules:
            - tests/testdata/rules/rules

.. autoclass:: logprep.ng.processor.datetime_extractor.processor.DatetimeExtractor.Config
   :members:
   :undoc-members:
   :inherited-members:
   :noindex:

.. automodule:: logprep.processor.datetime_extractor.rule
"""

import typing
from datetime import datetime, tzinfo

from logprep.ng.processor.field_manager.processor import FieldManager
from logprep.processor.base.exceptions import ProcessingWarning
from logprep.processor.base.rule import Rule
from logprep.processor.datetime_extractor.rule import DatetimeExtractorRule
from logprep.util.helper import FieldValue, get_dotted_field_value
from logprep.util.time import TimeParser, TimeParserException


class DatetimeExtractor(FieldManager):
    """Split timestamps into fields containing their parts."""

    _local_timezone_name: str

    rule_class = DatetimeExtractorRule

    @staticmethod
    def _get_timezone_name(local_timezone: tzinfo) -> str:
        tz_name = datetime.now(local_timezone).strftime("%z")
        local_timezone_name = "UTC"
        if tz_name != "+0000":
            local_timezone_name += f"{tz_name[:-2]}:{tz_name[-2:]}"
        return local_timezone_name

    async def _apply_rules(self, event: dict[str, FieldValue], rule: Rule) -> None:
        rule = typing.cast(DatetimeExtractorRule, rule)
        datetime_field = rule.source_fields[0]
        destination_field = rule.target_field

        datetime_value = get_dotted_field_value(event, datetime_field)
        if self._handle_missing_fields(event, rule, rule.source_fields, [datetime_value]):
            return

        if destination_field:
            if not isinstance(datetime_value, str):
                raise ProcessingWarning(
                    f"expected string as source field value, got {type(datetime_value)}",
                    rule,
                    event,
                )

            try:
                parsed_timestamp = TimeParser.from_string(datetime_value)
            except TimeParserException as error:
                raise ProcessingWarning("Could not parse timestamp", rule, event) from error

            if parsed_timestamp.tzname() == "UTC":
                timezone = "UTC"
            else:
                timezone = str(parsed_timestamp.tzinfo)

            split_timestamp = {
                "year": parsed_timestamp.year,
                "month": parsed_timestamp.month,
                "day": parsed_timestamp.day,
                "hour": parsed_timestamp.hour,
                "minute": parsed_timestamp.minute,
                "second": parsed_timestamp.second,
                "microsecond": parsed_timestamp.microsecond,
                "weekday": parsed_timestamp.strftime("%A"),
                "timezone": timezone,
            }

            if split_timestamp:
                self._write_target_field(event, rule, split_timestamp)
