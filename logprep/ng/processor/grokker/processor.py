"""
|PROCESSOR_NAME|
================

The `grokker` processor dissects a message on a basis of grok patterns. This processor is based
of the ideas of the logstash grok filter plugin.
(see: https://www.elastic.co/guide/en/logstash/current/plugins-filters-grok.html)

The default builtin grok patterns shipped with logprep are the same than in logstash.


Processor Configuration
^^^^^^^^^^^^^^^^^^^^^^^
..  code-block:: yaml
    :linenos:

    - my_grokker:
        type: grokker
        rules:
            - tests/testdata/rules/rules
        custom_patterns_dir: "http://the.patterns.us/patterns.zip"

.. autoclass:: logprep.processor.grokker.processor.Grokker.Config
   :members:
   :undoc-members:
   :inherited-members:
   :noindex:

.. automodule:: logprep.processor.grokker.rule
"""

import asyncio
import logging
import re
import tempfile
import typing
from collections.abc import Sequence
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from aiofiles.tempfile import TemporaryDirectory
from attrs import define, field, validators

from logprep.ng.processor.field_manager.processor import FieldManager
from logprep.ng.util.getter import GetterFactory
from logprep.processor.base.exceptions import ProcessingError, ProcessingWarning
from logprep.processor.base.rule import Rule
from logprep.processor.grokker.rule import GrokkerRule
from logprep.util.helper import FieldValue, add_fields_to, get_dotted_field_value

logger = logging.getLogger("Grokker")


class Grokker(FieldManager):
    """A processor that dissects a message by grok patterns"""

    rule_class = GrokkerRule  # type: ignore
    # TBD, inheritance hierarchy needs to be refactored

    _config: "Grokker.Config"

    @define(kw_only=True)
    class Config(FieldManager.Config):
        """Config of Grokker"""

        custom_patterns_dir: str = field(default="", validator=validators.instance_of(str))
        """(Optional) A directory or URI to load patterns from. All files in all subdirectories
        will be loaded recursively. If an uri is given, the target file has to be a zip file with a
        directory structure in it.
        """

    @property
    def config(self) -> Config:
        """Provides the properly typed configuration object"""
        return typing.cast(Grokker.Config, self._config)

    @property
    def rules(self) -> Sequence[GrokkerRule]:
        """Returns all rules"""
        return typing.cast(Sequence[GrokkerRule], super().rules)

    async def _apply_rules(self, event: dict[str, FieldValue], rule: Rule) -> None:
        """Apply the configured grok patterns to an event"""
        rule = typing.cast(GrokkerRule, rule)
        any_match = False
        source_values = []
        non_string_fields = []
        for dotted_field, grok in rule.actions.items():
            field_value = get_dotted_field_value(event, dotted_field)
            source_values.append(field_value)
            if field_value is None:
                continue
            if not isinstance(field_value, str):
                non_string_fields.append(dotted_field)
                continue
            try:
                result = grok.match(field_value)
            except TimeoutError as error:
                self._handle_missing_fields(event, rule, list(rule.actions.keys()), source_values)
                raise ProcessingError(
                    f"Grok pattern timeout for source field: '{dotted_field}' in rule '{rule}', "
                    f"the grok pattern might be too complex.",
                    rule,
                ) from error
            if result is None:
                continue
            any_match = True
            if result == {}:
                continue
            add_fields_to(
                event,
                result,
                rule=rule,
                merge_with_target=rule.merge_with_target,
                overwrite_target=rule.overwrite_target,
            )
        if self._handle_missing_fields(event, rule, list(rule.actions.keys()), source_values):
            return
        if non_string_fields:
            raise ProcessingWarning(
                f"source fields are not strings: {non_string_fields}", rule, event
            )
        if not any_match:
            raise ProcessingWarning("no grok pattern matched", rule, event)

    async def setup(self) -> None:
        """Loads the action mapping. Has to be called before processing"""
        await super().setup()

        custom_patterns_dir = self.config.custom_patterns_dir

        if re.search(r"http(s)?:\/\/.*?\.zip", custom_patterns_dir):
            async with TemporaryDirectory(suffix="grok") as patterns_tmp_path:
                await self._download_zip_file(
                    source_file=custom_patterns_dir,
                    target_dir=Path(patterns_tmp_path),
                )

                for rule in self.rules:
                    rule.set_mapping_actions(patterns_tmp_path)
            return

        if custom_patterns_dir:
            for rule in self.rules:
                rule.set_mapping_actions(custom_patterns_dir)
            return

        for rule in self.rules:
            rule.set_mapping_actions()

    async def _download_zip_file(self, source_file: str, target_dir: Path):
        """Download and extract a ZIP archive containing custom grok patterns"""
        logger.debug("start grok pattern download...")

        getter = GetterFactory.from_string(source_file)
        raw = await getter.get_raw()
        logger.debug("finished grok pattern download.")

        await self._extract_zip_file(raw, target_dir)

    @staticmethod
    async def _extract_zip_file(archive_content: bytes, target_dir: Path) -> None:
        """Extract ZIP archive content into the target directory."""

        def sync_extract() -> None:
            with ZipFile(BytesIO(archive_content), mode="r") as zip_file:
                zip_file.extractall(target_dir)

        await asyncio.to_thread(sync_extract)
