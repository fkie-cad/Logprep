"""Abstract module for processors"""

import logging
import typing
from abc import abstractmethod
from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING, Any, ClassVar, Type

from attrs import define, field, validators

from logprep.abc.component import Component
from logprep.framework.rule_tree.rule_tree import RuleTree
from logprep.metrics.metrics import Metric
from logprep.processor.base.exceptions import (
    ProcessingCriticalError,
    ProcessingError,
    ProcessingWarning,
)
from logprep.util.environ import ENV_VARS
from logprep.util.helper import (
    FieldValue,
    add_and_overwrite,
    add_fields_to,
    get_dotted_field_value,
    has_dotted_field,
    pop_dotted_field_value,
)
from logprep.util.preprocessor import LOGPREP_ID_FIELD, derive_extra_event_id
from logprep.util.rule_loader import RuleLoader
from logprep.util.typing import is_list_of

if TYPE_CHECKING:
    from logprep.processor.base.rule import Rule  # pragma: no cover

logger = logging.getLogger("Processor")


@define(kw_only=True)
class ProcessorResult:
    """
    Result object to be returned by every processor. It contains the processor name, created data
    and errors (incl. warnings).

    Parameters
    ----------


    processor_name : str
        The name of the processor
    event: dict | None
        A reference to the event that was processed
    data : list | None
        The generated extra data
    errors : list | None
        The errors that occurred during processing
    warnings : list | None
        The warnings that occurred during processing
    """

    data: list = field(validator=validators.instance_of(list), factory=list)
    """ The generated extra data """
    errors: list = field(
        validator=validators.deep_iterable(
            member_validator=validators.instance_of(ProcessingError),
            iterable_validator=validators.instance_of(list),
        ),
        factory=list,
    )
    """ The errors that occurred during processing """
    warnings: list = field(
        validator=validators.deep_iterable(
            member_validator=validators.instance_of(ProcessingWarning),
            iterable_validator=validators.instance_of(list),
        ),
        factory=list,
    )
    """ The warnings that occurred during processing """
    event: dict | None = field(validator=validators.instance_of((dict, type(None))), default=None)
    """ A reference to the event that was processed """
    processor_name: str = field(validator=validators.instance_of(str))
    """ The name of the processor """


class Processor(Component):
    """Abstract Processor Class to define the Interface"""

    @define(kw_only=True, slots=False)
    class Config(Component.Config):
        """Common Configurations"""

        rules: list[str] = field(
            validator=validators.deep_iterable(
                member_validator=validators.instance_of((str, dict)),
                iterable_validator=validators.instance_of(list),
            ),
        )
        """List of rule locations to load rules from.
        In addition to paths to file directories it is possible to retrieve rules from a URI.
        For valid URI formats see :ref:`getters`.
        As last option it is possible to define entire rules with all their configuration parameters as list elements.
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
        "_result",
        "_bypass_rule_tree",
    ]

    rule_class: ClassVar[Type["Rule"] | None] = None
    _event: dict
    _rule_tree: RuleTree
    _strategy = None
    _bypass_rule_tree: bool
    _result: ProcessorResult | None

    def __init__(self, name: str, configuration: "Processor.Config"):
        super().__init__(name, configuration)
        self._rule_tree = RuleTree.load_rule_tree(config=self.config.tree_config)
        self.load_rules(rules_targets=self.config.rules)
        self._result = None
        self._bypass_rule_tree = False
        if ENV_VARS.get("LOGPREP_BYPASS_RULE_TREE"):
            self._bypass_rule_tree = True
            logger.debug("Bypassing rule tree for processor %s", self.name)

    @property
    def config(self) -> Config:
        """Provides the properly typed configuration object"""
        return typing.cast("Processor.Config", self._config)

    @property
    def result(self) -> ProcessorResult:
        """Returns the current result object which is guaranteed to be non-None
        during processing of an event.

        Returns
        -------
        ProcessorResult
            The current result to be modified in-place
        """
        return typing.cast(ProcessorResult, self._result)

    @result.setter
    def result(self, value: ProcessorResult):
        self._result = value

    @property
    def rules(self) -> Sequence["Rule"]:
        """Returns all rules

        Returns
        -------
        rules: Sequence[Rule]
        """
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

    def process(self, event: dict) -> ProcessorResult:
        """Process a log event.

        Parameters
        ----------
        event : dict
           A dictionary representing a log event.

        Returns
        -------
        ProcessorResult
            A ProcessorResult object containing the processed event, errors,
            extra data and a list of target outputs.

        """
        self._result = ProcessorResult(processor_name=self.name, event=event)  # type: ignore
        logger.debug("%s processing event %s", self.description, event)
        if self._bypass_rule_tree:
            self._process_all_rules(event)
            return self.result
        self._process_rule_tree(event, self._rule_tree)
        return self.result

    @Metric.measure_time(self_arg=1)
    def _process_rule(self, rule, event):
        self._apply_rules_wrapper(event, rule)
        rule.metrics.number_of_processed_events.inc(1)
        return event

    def _process_rule_tree_multiple_times(self, tree: RuleTree, event: dict) -> None:
        applied_rules = set()
        matching_rules: Iterable[Rule] = tree.get_matching_rules(event)
        while matching_rules:
            for rule in matching_rules:
                self._process_rule(rule, event)
                applied_rules.add(rule)
            matching_rules = set(tree.get_matching_rules(event)).difference(applied_rules)

    def _process_rule_tree_once(self, tree: RuleTree, event: dict) -> None:
        matching_rules = tree.get_matching_rules(event)
        for rule in matching_rules:
            self._process_rule(rule, event)

    def _process_rule_tree(self, event: dict, tree: RuleTree) -> None:
        if self.config.apply_multiple_times:
            self._process_rule_tree_multiple_times(tree, event)
        else:
            self._process_rule_tree_once(tree, event)

    def _process_all_rules(self, event: dict) -> None:
        for rule in self.rules:
            if rule.matches(event):
                self._process_rule(rule, event)

    def _apply_rules_wrapper(self, event: dict[str, FieldValue], rule: "Rule") -> None:
        extra_data_start = len(self.result.data)
        try:
            data_error = rule.data_error
            if data_error is not None:
                self._handle_warning_error(event=event, rule=rule, error=data_error)
                return
            # nested try as _apply_rules might throw ProcessingCriticalError
            try:
                self._apply_rules(event, rule)
            except ProcessingWarning as error:
                self._handle_warning_error(event, rule, error)
        except ProcessingCriticalError as error:
            if self.result is None:
                raise error
            self.result.errors.append(error)  # is needed to prevent wrapping it in itself
            event.clear()
        except Exception as error:  # pylint: disable=broad-except
            if self.result is None:
                raise error
            self.result.errors.append(ProcessingCriticalError(str(error), rule))
            event.clear()
        self._add_extra_event_ids(event, rule, extra_data_start)
        if not hasattr(rule, "delete_source_fields"):
            return
        if getattr(rule, "delete_source_fields", False):
            for dotted_field in getattr(rule, "source_fields", []):
                pop_dotted_field_value(event, dotted_field)

    def _add_extra_event_ids(self, event: dict[str, FieldValue], rule: "Rule", start: int) -> None:
        """Assigns derived ids to the extra data documents the rule created."""
        event_id = event.get(LOGPREP_ID_FIELD)
        if not isinstance(event_id, str):
            return
        for ordinal, (document, _) in enumerate(self.result.data[start:]):
            document[LOGPREP_ID_FIELD] = derive_extra_event_id(
                self.name, rule.id, event_id, str(ordinal)
            )

    @abstractmethod
    def _apply_rules(self, event, rule): ...  # pragma: no cover

    def test_rules(self) -> dict | None:
        """Perform custom rule tests.

        Returns a dict with a list of test results as tuples containing a result and an expected
        result for each rule, i.e. {'RULE REPR': [('Result string', 'Expected string')]}
        Optional: Can be used in addition to regular rule tests.

        """

    def load_rules(self, rules_targets: Sequence[str | dict]) -> None:
        """method to add rules from directories or urls"""
        try:
            rules = RuleLoader(rules_targets, self.name).rules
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
            self.result.warnings.append(error)
        else:
            self.result.warnings.append(ProcessingWarning(str(error), rule, event))

        if not is_list_of(new_tags, str):
            raise ProcessingCriticalError(
                "Element of unexpected type in tag-list."
                " Expected elements of type string, but found: "
                + ", ".join(f"{tag!r}" for tag in new_tags if not isinstance(tag, str)),
                rule=rule,
            )
        new_field = {"tags": sorted(list(set(new_tags)))}
        add_and_overwrite(event, new_field, rule)

    def _has_missing_values(self, event, rule, source_field_dict):
        missing_fields = list(
            dict(filter(lambda x: x[1] in [None, ""], source_field_dict.items())).keys()
        )
        if missing_fields:
            if rule.ignore_missing_fields:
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

    def setup(self):
        super().setup()
        for rule in self.rules:
            _ = rule.metrics  # initialize metrics to show them on startup

    def _shut_down(self):
        super()._shut_down()
        for rule in self.rules:
            rule.shut_down()
