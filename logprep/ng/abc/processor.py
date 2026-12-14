"""Abstract module for processors"""

import logging
import typing
from abc import abstractmethod
from collections.abc import Iterable, Sequence
from typing import Any, ClassVar

from attrs import define, field, validators

from logprep.framework.rule_tree.rule_tree import RuleTree
from logprep.metrics.metrics import Metric
from logprep.ng.abc.component import NgComponent as Component
from logprep.ng.abc.event import ExtraDataEvent, LogEvent
from logprep.ng.util.getter import GetterFactory
from logprep.ng.util.rule_loader import RuleLoader
from logprep.processor.base.exceptions import ProcessingCriticalError, ProcessingWarning
from logprep.processor.base.rule import Rule
from logprep.util.environ import ENV_VARS
from logprep.util.helper import (
    FieldValue,
    add_and_overwrite,
    add_fields_to,
    get_dotted_field_value,
    has_dotted_field,
    pop_dotted_field_value,
)
from logprep.util.typing import is_list_of
from logprep.util.preprocessor import derive_extra_event_id


@define
class OutputSpec:
    """
    Specifies an output by name and which target (e.g. topic for kafka, index for opensearch)
    should be addressed.
    """

    output_name: str = field(validator=(validators.instance_of(str), validators.min_len(1)))
    output_target: str = field(validator=(validators.instance_of(str), validators.min_len(1)))


logger = logging.getLogger("Processor")


class ProcessingStopped(Exception):
    """Internal signal that processing was aborted"""


class Processor(Component):
    """Abstract Processor Class to define the Interface"""

    @define(kw_only=True, slots=False)
    class Config(Component.Config):
        """Common Configurations"""

        rules: list[str] = field(
            validator=[
                validators.instance_of(list),
                validators.deep_iterable(member_validator=validators.instance_of((str, dict))),
            ]
        )
        """List of rule locations to load rules from.
        In addition to paths to file directories it is possible to retrieve rules from a URI.
        For valid URI formats see :ref:`getters`.
        As last option it is possible to define entire rules with all their configuration parameters
        as list elements.
        """
        tree_config: str | None = field(
            default=None, validator=validators.instance_of((str, type(None)))
        )
        """Path to a JSON file with a valid :ref:`Rule Tree Configuration`.
        For string format see :ref:`getters`."""
        apply_multiple_times: bool = field(default=False, validator=validators.instance_of(bool))
        """Set if the processor should be applied multiple times. This enables further processing
        of an output with the same processor."""

    __slots__ = [
        "_event",
        "_rule_tree",
        "_bypass_rule_tree",
        "_current_rule",
        "_extra_data_ordinal",
    ]

    rule_class: ClassVar[type[Rule] | None] = None
    _event: LogEvent
    _rule_tree: RuleTree
    _strategy = None
    _bypass_rule_tree: bool
    _current_rule: Rule
    _extra_data_ordinal: int

    @property
    def config(self) -> Config:
        """Provides the properly typed configuration object"""
        return typing.cast("Processor.Config", self._config)

    @property
    def rules(self) -> Sequence[Rule]:
        """Returns all rules"""
        return self._rule_tree.rules

    @property
    def metric_labels(self) -> dict:
        """Return metric labels."""
        return {
            "component": "processor",
            "description": self.description,
            "type": self.config.type,
            "name": self.name,
        }

    def has_asyncio(self) -> bool:
        """Return whether the processor performs asynchronous I/O operations."""

        return False

    async def process(self, event: LogEvent) -> LogEvent:
        """Process a log event.

        Parameters
        ----------
        event : dict
           A dictionary representing a log event.

        Returns
        -------
        LogEvent
            A LogEvent object containing the processed event, errors, warnings and
            extra data

        """
        self._event = event
        logger.debug("%s processing event %s", self.description, event)
        try:
            if self._bypass_rule_tree:
                await self._process_all_rules(event.data)
                return self._event
            await self._process_rule_tree(event.data, self._rule_tree)
        except ProcessingStopped:
            pass
        return self._event

    @Metric.measure_time(self_arg=1)
    async def _process_rule(self, rule, event):
        await self._apply_rules_wrapper(event, rule)
        rule.metrics.number_of_processed_events.inc(1)
        return event

    async def _process_rule_tree_multiple_times(self, tree: RuleTree, event: dict) -> None:
        applied_rules = set()
        matching_rules: Iterable[Rule] = tree.get_matching_rules(event)
        while matching_rules:
            for rule in matching_rules:
                await self._process_rule(rule, event)
                applied_rules.add(rule)
            matching_rules = set(tree.get_matching_rules(event)).difference(applied_rules)

    async def _process_rule_tree_once(self, tree: RuleTree, event: dict) -> None:
        matching_rules = tree.get_matching_rules(event)
        for rule in matching_rules:
            await self._process_rule(rule, event)

    async def _process_rule_tree(self, event: dict, tree: RuleTree) -> None:
        if self.config.apply_multiple_times:
            await self._process_rule_tree_multiple_times(tree, event)
        else:
            await self._process_rule_tree_once(tree, event)

    async def _process_all_rules(self, event: dict) -> None:
        for rule in self.rules:
            if rule.matches(event):
                await self._process_rule(rule, event)

    async def _apply_rules_wrapper(self, event: dict[str, FieldValue], rule: "Rule") -> None:
        self._current_rule = rule
        self._extra_data_ordinal = 0
        try:
            data_error = rule.data_error
            if data_error is not None:
                self._handle_warning_error(event=event, rule=rule, error=data_error)
                return
            # nested try as _apply_rules might throw ProcessingCriticalError
            try:
                await self._apply_rules(event, rule)
            except ProcessingWarning as error:
                self._handle_warning_error(event, rule, error)
        except ProcessingCriticalError as error:
            if self._event is not None:
                self._event.mark_failed(error)  # is needed to prevent wrapping it in itself
            raise ProcessingStopped()
        except Exception as error:  # pylint: disable=broad-except
            if self._event is None:
                raise error
            self._event.mark_failed(ProcessingCriticalError(str(error), rule))
        if not hasattr(rule, "delete_source_fields"):
            return
        if getattr(rule, "delete_source_fields", False):
            for dotted_field in getattr(rule, "source_fields", []):
                pop_dotted_field_value(self._event.data, dotted_field)

    def _add_extra_data(
        self,
        event_class: type[ExtraDataEvent],
        data: dict[str, FieldValue],
        outputs: Sequence[OutputSpec],
    ) -> None:
        """Adds an extra document that is sent to each of the given outputs. If the processed
        event has an id, all extra events of the document share an id derived from it."""
        event_id = None
        if self._event.event_id is not None:
            event_id = derive_extra_event_id(
                self.name, self._current_rule.id, self._event.event_id, self._extra_data_ordinal
            )
            self._extra_data_ordinal += 1
        for spec in outputs:
            self._event.extra_data.append(
                event_class(
                    data,
                    event_id=event_id,
                    output_name=spec.output_name,
                    output_target=spec.output_target,
                )
            )

    @abstractmethod
    async def _apply_rules(self, event: dict, rule: "Rule"): ...  # pragma: no cover

    def test_rules(self) -> dict | None:
        """Perform custom rule tests.

        Returns a dict with a list of test results as tuples containing a result and an expected
        result for each rule, i.e. {'RULE REPR': [('Result string', 'Expected string')]}
        Optional: Can be used in addition to regular rule tests.

        """

    async def load_rules(self, rules_targets: Sequence[str | dict]) -> None:
        """method to add rules from directories or urls"""
        try:
            rules = await RuleLoader(
                rules_targets,
                self.name,
            ).load_rules()
        except ValueError as error:
            logger.error("Loading rules from %s failed: %s ", rules_targets, error)
            raise error

        for rule in rules:
            self._rule_tree.add_rule(rule)

        if logger.isEnabledFor(logging.DEBUG):
            number_rules = self._rule_tree.number_of_rules
            logger.debug("%s loaded %s rules", self.description, number_rules)

    @staticmethod
    def _field_exists(event: dict, dotted_field: str) -> bool:
        return has_dotted_field(event, dotted_field)

    def _handle_warning_error(
        self,
        event: dict[str, FieldValue],
        rule: "Rule",
        error: Exception,
        failure_tags: list[str] | None = None,
    ):
        tags = get_dotted_field_value(event, "tags")
        new_tags: list[FieldValue] = []
        if failure_tags is None:
            new_tags.extend(rule.failure_tags)
        else:
            new_tags.extend(failure_tags)
        if isinstance(tags, list):
            new_tags.extend(tags)
        elif tags is not None:
            new_tags.append(tags)

        if isinstance(error, ProcessingWarning):
            if isinstance(error.tags, list):
                new_tags.extend(error.tags)
            elif error.tags is not None:
                new_tags.append(error.tags)
            self._event.warnings.append(error)
        else:
            self._event.warnings.append(ProcessingWarning(str(error), rule, event))

        if not is_list_of(new_tags, str):
            raise ProcessingCriticalError(
                "Element of unexpected type in tag-list."
                " Expected elements of type string, but found: "
                + ", ".join(f"{tag!r}" for tag in new_tags if not isinstance(tag, str)),
                rule=rule,
            )
        new_field = {"tags": sorted(list(set(new_tags)))}
        add_and_overwrite(event, new_field, rule)

    def _has_missing_values(self, event: dict, rule: "Rule", source_field_dict: dict) -> bool:
        missing_fields = list(
            dict(filter(lambda x: x[1] in [None, ""], source_field_dict.items())).keys()
        )
        if missing_fields:
            if getattr(rule, "ignore_missing_fields", False):
                return True
            error = Exception(f"{self.name}: no value for fields: {missing_fields}")
            self._handle_warning_error(event, rule, error)
            return True
        return False

    def _write_target_field(self, event: dict, rule: "Rule", result: Any) -> None:
        if hasattr(rule, "target_field"):
            add_fields_to(
                event,
                fields={getattr(rule, "target_field"): result},
                merge_with_target=getattr(rule, "merge_with_target", False),
                overwrite_target=getattr(rule, "overwrite_target", False),
            )

    async def setup(self) -> None:
        """Set up the processor."""

        await super().setup()

        self._bypass_rule_tree = False
        if ENV_VARS.get("LOGPREP_BYPASS_RULE_TREE"):
            self._bypass_rule_tree = True
            logger.debug("Bypassing rule tree for processor %s", self.name)

        if self.config.tree_config:
            rule_tree_config_data = await GetterFactory.from_string(
                self.config.tree_config
            ).get_dict()
            rule_tree_config = RuleTree.Config(**rule_tree_config_data)
        else:
            rule_tree_config = RuleTree.Config()

        self._rule_tree = RuleTree(config=rule_tree_config)
        await self.load_rules(rules_targets=self.config.rules)

        for rule in self.rules:
            _ = rule.metrics  # initialize metrics to show them on startup

    def _shut_down(self):
        super()._shut_down()

        rule_tree = getattr(self, "_rule_tree", None)
        if rule_tree is not None:
            for rule in rule_tree.rules:
                rule.shut_down()
