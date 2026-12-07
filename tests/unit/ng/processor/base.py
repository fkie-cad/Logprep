# pylint: disable=missing-module-docstring
# pylint: disable=protected-access
# pylint: disable=attribute-defined-outside-init

import itertools
import json
import typing
from copy import deepcopy
from logging import getLogger
from pathlib import Path
from unittest import mock

import pytest
import responses
from attrs import asdict
from ruamel.yaml import YAML

from logprep.factory import Factory
from logprep.framework.rule_tree.rule_tree import RuleTree
from logprep.metrics.metrics import CounterMetric, HistogramMetric
from logprep.ng.abc.event import InputMeta, LogEvent
from logprep.ng.abc.processor import Processor
from logprep.ng.util.getter import RefreshableGetter, RefreshableGetterError
from logprep.processor.base.exceptions import (
    InvalidRuleDefinitionError,
    ProcessingCriticalError,
    ProcessingWarning,
)
from logprep.processor.base.rule import Rule
from logprep.util.defaults import RULE_FILE_EXTENSIONS
from tests.conftest import Endpoint
from tests.unit.ng.component.base import BaseComponentTestCase

yaml = YAML(typ="safe", pure=True)

ProcessorTypeT = typing.TypeVar("ProcessorTypeT", bound=Processor)


class BaseProcessorTestCase(BaseComponentTestCase[ProcessorTypeT], typing.Generic[ProcessorTypeT]):
    mocks: dict = {}

    CONFIG: dict = {}

    logger = getLogger()

    patchers: list | None = None

    rules: list

    @property
    def rules_dirs(self):
        """
        gets the rules_dirs for the processor from CONFIG
        """
        return self.CONFIG.get("rules")

    @staticmethod
    def set_rules(rules_dirs):
        """
        sets the rules from the given rules_dirs
        """
        assert rules_dirs is not None
        assert isinstance(rules_dirs, list)
        rules = []
        for rules_target in rules_dirs:
            if isinstance(rules_target, dict):
                rules.append(rules_target)
                continue

            rule_paths = [
                path
                for path in Path(rules_target).glob("**/*")
                if path.suffix in RULE_FILE_EXTENSIONS and not path.name.endswith("_test.json")
            ]
            for rule_path in rule_paths:
                loaded_rules = []
                with open(str(rule_path), "r", encoding="utf8") as rule_file:
                    if rule_path.suffix in [".yml", ".yaml"]:
                        loaded_rules = yaml.load_all(rule_file)
                    elif rule_path.suffix == ".json":
                        loaded_rules = json.load(rule_file)
                    for rule in loaded_rules:
                        rules.append(rule)
        return rules

    async def _load_rule(self, rule: dict | Rule):
        assert isinstance(self.object, Processor)
        self.object._rule_tree = RuleTree()

        if isinstance(rule, dict):
            assert self.object.rule_class is not None, "rule_class is required if dict is passed"
            rule = self.object.rule_class.create_from_dict(rule)

        self.object._rule_tree.add_rule(rule)

    async def async_setup(self) -> None:
        """
        setUp class for the imported TestCase
        """
        self.patchers = []
        for name, kwargs in self.mocks.items():
            patcher = mock.patch(name, **kwargs)
            patcher.start()
            self.patchers.append(patcher)
        await super().async_setup()
        self.rules = self.set_rules(self.rules_dirs)
        self.match_all_event = LogEvent(
            {
                "message": "event",
                "winlog": {
                    "event_id": 1,
                    "provider_name": "Microsoft-Windows-Sysmon",
                    "event_data": {"IpAddress": "127.0.0.54"},
                },
                "field1": "foo",
                "field2": "bar",
                "another_random_field": "baz",
                "@timestamp": "2021-01-01T00:00:00.000Z",
                "delete_event": "does not matter",
                "irrelevant": "does not matter",
                "url": "http://example.local",
                "drop_me": "does not matter",
                "add_generic_test": "does not matter",
                "anything": "does not matter",
                "client": {"ip": "127.0.0.54"},
                "ips": ["127.0.0.54", "192.168.4.33"],
                "applyrule": "yes",
                "A": "foobarfoo",
            },
            original=b"",
            input_meta=InputMeta(),
        )  # this is an event that can be used in all processor tests, cause it matches everywhere

    async def async_teardown(self) -> None:
        """teardown for all methods"""
        assert isinstance(self.patchers, list)
        while len(self.patchers) > 0:
            patcher = self.patchers.pop()
            patcher.stop()

    def test_is_a_processor_implementation(self):
        assert isinstance(self.object, Processor)

    async def test_rule_tree(self):
        async with self.create_and_setup_processor(override_shared=True) as instance:
            assert isinstance(instance._rule_tree, RuleTree)

    async def test_rule_tree_not_empty(self):
        instance = self._create_test_instance(deepcopy(self.CONFIG))
        await instance.setup()
        assert instance._rule_tree.get_size() > 0

    def test_field_exists(self):
        event = {"a": {"b": "I do not matter"}}
        assert self.object._field_exists(event, "a.b")

    @mock.patch("logging.Logger.isEnabledFor", return_value=True)
    @mock.patch("logging.Logger.debug")
    async def test_load_rules_with_debug(self, mock_debug, _):
        async with self.create_and_setup_processor(config_patch=deepcopy(self.CONFIG)) as instance:
            await instance.load_rules(
                rules_targets=self.rules_dirs,
            )
            mock_debug.assert_called()

    async def test_load_rules(self):
        self.object._rule_tree = RuleTree()
        rules_size = self.object._rule_tree.get_size()
        await self.object.load_rules(self.rules_dirs)
        new_rules_size = self.object._rule_tree.get_size()
        assert new_rules_size > rules_size

    async def test_load_rules_creates_rule_with_processor_name(self):
        async with self.create_and_setup_processor(config_patch=deepcopy(self.CONFIG)) as instance:
            with mock.patch(
                "logprep.processor.base.rule.Rule.create_from_dict"
            ) as mock_create_from_dict:
                await instance.load_rules(rules_targets=self.rules_dirs)
                mock_create_from_dict.assert_called_with(mock.ANY, self.object.name)

    @responses.activate
    def test_accepts_http_in_rules_config(self):
        responses.add(responses.GET, "https://this.is.not.existent/bla.yml", mock.MagicMock())
        responses.add(responses.GET, "http://does.not.matter", mock.MagicMock())
        myconfig = deepcopy(self.CONFIG)
        myconfig.update(
            {"rules": ["http://does.not.matter", "https://this.is.not.existent/bla.yml"]}
        )
        assert isinstance(Factory.create({"http_rule_processor": myconfig}), Processor)

    async def test_no_redundant_rules_are_added_to_rule_tree(self):
        """
        prevents a kind of DDOS where a big amount of same rules are placed into
        in the rules directories
        ensures that every rule in rule tree is unique
        """
        async with self.create_and_setup_processor(config_patch=deepcopy(self.CONFIG)) as instance:
            await instance.load_rules(rules_targets=self.rules_dirs)
            rules_size = instance._rule_tree.get_size()
            await instance.load_rules(rules_targets=self.rules_dirs)
            new_rules_size = instance._rule_tree.get_size()
            assert new_rules_size == rules_size

    async def test_rules_returns_all_rules(self):
        instance = self._create_test_instance(deepcopy(self.CONFIG))
        await instance.setup()

        rules = self.rules
        object_rules = instance.rules
        assert len(rules) == len(object_rules)

    @mock.patch("logging.Logger.debug")
    async def test_process_writes_debug_messages(self, mock_debug):
        event = LogEvent({}, original=b"", input_meta=InputMeta())

        async with self.create_and_setup_processor(config_patch=deepcopy(self.CONFIG)) as instance:
            await instance.process(event)

        mock_debug.assert_called()

    def test_config_attribute_is_config_object(self):
        assert isinstance(self.object._config, self.object.Config)

    def test_config_object_is_kw_only(self):
        attr_attributes = self.object._config.__attrs_attrs__
        for attr in attr_attributes:
            assert attr.kw_only

    @pytest.mark.parametrize("rule_list", ["rules"])
    def test_validation_raises_if_not_a_list(self, rule_list):
        config = deepcopy(self.CONFIG)
        config.update({rule_list: "i am not a list"})
        with pytest.raises(TypeError, match=r"must be <class 'list'>"):
            Factory.create({"test instance": config})

    def test_validation_raises_if_tree_config_is_not_a_str(self):
        config = deepcopy(self.CONFIG)
        config.update({"tree_config": 12})
        with pytest.raises(TypeError, match=r"must be \(<class 'str'>"):
            Factory.create({"test instance": config})

    async def test_validation_raises_if_tree_config_is_not_exist(self):
        config = deepcopy(self.CONFIG)
        config.update({"tree_config": "/i/am/not/a/file/path"})
        processor = Factory.create({"test instance": config})

        with pytest.raises(FileNotFoundError):
            await processor.setup()

    async def test_accepts_tree_config_from_http(self, provision_context):
        url = "https://www.example.de/tree_config.yml"
        config = deepcopy(self.CONFIG)
        config["tree_config"] = url
        tree_config = Path("tests/testdata/unit/tree_config.json").read_text()

        endpoint = Endpoint(
            url=url,
            body=tree_config,
        )
        provision_context(endpoint)

        processor = Factory.create({"test instance": config})
        await processor.setup()
        tree_config = json.loads(tree_config)
        assert processor._rule_tree.tree_config.priority_dict == tree_config.get("priority_dict")

    async def test_raises_http_error_raises_getter_error(self, provision_context):
        url = "https://example.de/tree_config.yml"
        endpoint = Endpoint(
            url=url,
            status=404,
        )
        provision_context(endpoint)

        config = deepcopy(self.CONFIG)
        config["tree_config"] = url

        RefreshableGetter.reset()

        instance = self._create_test_instance(config_patch=config)

        with pytest.raises(RefreshableGetterError, match="404"):
            await instance.setup()

    @pytest.mark.parametrize(
        "metric_name, metric_class",
        [
            ("number_of_processed_events", CounterMetric),
            ("processing_time_per_event", HistogramMetric),
            ("number_of_warnings", CounterMetric),
            ("number_of_errors", CounterMetric),
        ],
    )
    async def test_rule_has_metric(self, metric_name, metric_class):
        processor = Factory.create({"test instance": deepcopy(self.CONFIG)})
        await processor.setup()

        metric_instance = getattr(processor.rules[0].metrics, metric_name)

        assert isinstance(metric_instance, metric_class)

    async def test_no_metrics_with_same_name(self):
        processor = self._create_test_instance(deepcopy(self.CONFIG))
        await processor.setup()

        metric_attributes = asdict(
            processor.rules[0].metrics, filter=self.asdict_filter, recurse=False
        )
        pairs = itertools.combinations(metric_attributes.values(), 2)
        for metric1, metric2 in pairs:
            assert metric1.name != metric2.name, f"{metric1.name} == {metric2.name}"

    async def test_process_return_event_object(self):
        event = LogEvent({"some": "event"}, original=b"", input_meta=InputMeta())

        async with self.create_and_setup_processor(config_patch=deepcopy(self.CONFIG)) as instance:
            result = await instance.process(event)

        assert isinstance(result, LogEvent)

    async def test_process_collects_errors_in_event_object(self):
        processor = self._create_test_instance(deepcopy(self.CONFIG))
        await processor.setup()

        with mock.patch.object(
            processor,
            "_apply_rules",
            side_effect=ProcessingCriticalError("side effect", rule=processor.rules[0]),
        ):
            result = await processor.process(self.match_all_event)

        assert len(result.errors) > 0, "minimum one error should be in result object"

    @pytest.mark.parametrize(
        "tags_field",
        (
            [None],
            True,
            False,
            [False],
            42,
            [42],
            [[]],
            [["foo", "bar"]],
            {},
            [{}],
            [{"foo": "bar"}],
            {"foo": "bar"},
            [{"foo": "bar"}],
            ["ok", {"not": "ok"}],
        ),
    )
    async def test_invalid_tag_type_raises(self, tags_field):
        event = deepcopy(self.match_all_event)
        event.data["tags"] = tags_field
        await self.object.setup()

        with mock.patch.object(
            self.object,
            "_apply_rules",
            side_effect=ProcessingWarning("side effect", rule=self.object.rules[0], event=event),
        ):
            await self.object.process(event)
        assert len(event.errors) > 0
        for error in event.errors:
            assert isinstance(error, ProcessingCriticalError)
            assert "unexpected type in tag" in error.message, error.message

    async def test_invalid_rule_raises(self, caplog):
        rule_definition = {"filter": "test", "does_not_exist": "test"}
        with pytest.raises(ValueError):
            with caplog.at_level(10):
                await self.object.load_rules(rules_targets=[rule_definition])
        assert "ERROR" in caplog.text
        assert "Loading rules from" in caplog.text

    async def test_valid_rule_but_other_processor_raises(self):
        rule_definitions = [
            {"filter": "test", "calculator": "1+1"},
            {"filter": "drop_me", "dropper": {"drop": ["drop_me"]}},
        ]
        with pytest.raises(InvalidRuleDefinitionError):
            await self.object.load_rules(rules_targets=rule_definitions)

    async def test_has_async_io(self):
        assert self.object.has_asyncio() is False

    async def test_setup_is_idempotent_for_rule_tree(self):
        await self.object.setup()

        first_rules = list(self.object.rules)
        first_rule_count = self.object._rule_tree.number_of_rules

        await self.object.setup()

        assert self.object._rule_tree.number_of_rules == first_rule_count
        assert len(self.object.rules) == len(first_rules)
