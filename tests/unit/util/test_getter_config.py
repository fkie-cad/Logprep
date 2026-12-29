# pylint: disable=missing-docstring,protected-access
import inspect
import json
from pathlib import Path

import pytest
from attrs import define

from logprep.factory_error import InvalidConfigurationError
from logprep.ng.util import getter as ng_getter_module
from logprep.ng.util.getter import FileGetter as NGFileGetter
from logprep.ng.util.getter import GetterFactory as NGGetterFactory
from logprep.ng.util.getter import HttpGetter as NGHttpGetter
from logprep.ng.util.getter import RefreshableGetter as NGRefreshableGetter
from logprep.util import getter as getter_module
from logprep.util.getter import FileGetter, GetterFactory, HttpGetter, RefreshableGetter
from logprep.util.getter_config import GetterConfig, GetterConfigEntry
from tests.utils import mock_env

URI = "https://example.com/data"


def entry_for(uri: str = URI) -> GetterConfigEntry:
    return GetterConfig.entry_for(uri)


@define(kw_only=True)
class MinimalRefreshableGetter(RefreshableGetter):
    def _get_from_target(self):
        raise NotImplementedError


@define(kw_only=True)
class MinimalNGRefreshableGetter(NGRefreshableGetter):
    async def _get_from_target(self):
        raise NotImplementedError


@pytest.fixture(name="write_config")
def fixture_write_config(tmp_path: Path):
    def write_config(content: dict | str, name: str = "getters.json") -> str:
        path = tmp_path / name
        path.write_text(content if isinstance(content, str) else json.dumps(content))
        return str(path)

    return write_config


class TestGetterConfigEntry:
    def test_defaults(self):
        assert GetterConfigEntry() == GetterConfigEntry(
            refresh_interval=0, timeout_interval=60, default_return_value=None
        )

    def test_encodes_default_return_value(self):
        entry = GetterConfigEntry.from_dict(URI, {"default_return_value": "fallback"})
        assert entry.default_return_value == b"fallback"

    @pytest.mark.parametrize("key", ["refresh_interval", "timeout_interval"])
    def test_rejects_negative_intervals(self, key):
        with pytest.raises(InvalidConfigurationError, match=rf"'{key}' must be >= 0: -1"):
            GetterConfigEntry.from_dict(URI, {key: -1})

    def test_rejects_unknown_keys(self):
        with pytest.raises(
            InvalidConfigurationError, match=r"Unknown getter config keys .*\['refresh_intervall'\]"
        ):
            GetterConfigEntry.from_dict(URI, {"refresh_intervall": 10})

    def test_keeps_message_of_errors_not_raised_by_validators(self):
        with pytest.raises(InvalidConfigurationError, match="surrogates not allowed"):
            GetterConfigEntry.from_dict(URI, {"default_return_value": "\ud800"})

    def test_rejects_non_mapping_entry(self):
        with pytest.raises(InvalidConfigurationError, match="must be a mapping"):
            GetterConfigEntry.from_dict(URI, [1, 2])

    @pytest.mark.parametrize(
        "entry, message",
        [
            ({"refresh_interval": "10"}, "'refresh_interval' must be <class 'int'>"),
            ({"timeout_interval": 1.5}, "'timeout_interval' must be <class 'int'>"),
            ({"refresh_interval": True}, "intervals must be integers, not booleans"),
            ({"timeout_interval": False}, "intervals must be integers, not booleans"),
            ({"default_return_value": 1}, "'default_return_value' must be <class 'bytes'>"),
        ],
    )
    def test_rejects_wrong_types_with_readable_message(self, entry, message):
        with pytest.raises(InvalidConfigurationError) as error:
            GetterConfigEntry.from_dict(URI, entry)
        assert str(error.value).startswith(f"Invalid entry for '{URI}': {message}")
        assert "Attribute(" not in str(error.value)


class TestGetterConfig:
    def test_load_none_yields_defaults(self):
        GetterConfig.load(None)
        assert entry_for() == GetterConfigEntry()

    def test_loads_json(self, write_config):
        GetterConfig.load(write_config({URI: {"refresh_interval": 10}}))
        assert entry_for().refresh_interval == 10

    def test_loads_yaml(self, write_config):
        GetterConfig.load(write_config(f"{URI}:\n  refresh_interval: 10\n", "getters.yml"))
        assert entry_for().refresh_interval == 10

    def test_empty_file_yields_defaults(self, write_config):
        GetterConfig.load(write_config("", "getters.yml"))
        assert entry_for() == GetterConfigEntry()

    @mock_env({"LOGPREP_TEST_FALLBACK": "from-env"})
    def test_substitutes_environment_variables(self, write_config):
        GetterConfig.load(write_config({URI: {"default_return_value": "${LOGPREP_TEST_FALLBACK}"}}))
        assert entry_for().default_return_value == b"from-env"

    @mock_env({})
    def test_substitutes_missing_environment_variables_with_empty_string(self, write_config):
        GetterConfig.load(write_config({URI: {"default_return_value": "a${LOGPREP_MISSING}b"}}))
        assert entry_for().default_return_value == b"ab"

    @pytest.mark.parametrize(
        "content, message",
        [
            ({URI: {"refresh_interval": -1}}, "'refresh_interval' must be >= 0: -1"),
            ({URI: {"unknown": 1}}, "Unknown getter config keys"),
            ([URI], "must be a mapping"),
            ("{not json", "Invalid getter config"),
        ],
    )
    def test_load_raises_invalid_configuration_error(self, write_config, content, message):
        with pytest.raises(InvalidConfigurationError, match=message):
            GetterConfig.load(write_config(content))

    @pytest.mark.parametrize(
        "content", ["2024:\n  refresh_interval: 10\n", "~:\n  refresh_interval: 10\n"]
    )
    def test_load_rejects_non_string_targets(self, write_config, content):
        with pytest.raises(InvalidConfigurationError, match="targets must be strings"):
            GetterConfig.load(write_config(content, "getters.yml"))

    def test_load_raises_for_missing_file(self, tmp_path):
        with pytest.raises(InvalidConfigurationError, match="Invalid getter config"):
            GetterConfig.load(str(tmp_path / "missing.json"))

    def test_failed_load_keeps_previous_config(self, write_config):
        GetterConfig.load(write_config({URI: {"refresh_interval": 10}}))
        with pytest.raises(InvalidConfigurationError):
            GetterConfig.load(write_config({URI: {"refresh_interval": -1}}, "invalid.json"))
        assert entry_for().refresh_interval == 10

    def test_load_twice_replaces_config(self, write_config):
        GetterConfig.load(write_config({URI: {"refresh_interval": 10}}))
        GetterConfig.load(write_config({URI: {"refresh_interval": 20}}, "other.json"))
        assert entry_for().refresh_interval == 20

    def test_entry_for_raises_after_reset(self):
        GetterConfig.reset()
        with pytest.raises(RuntimeError, match=r"GetterConfig used before load\(\)"):
            entry_for()

    def test_load_after_reset(self):
        GetterConfig.reset()
        GetterConfig.load(None)
        assert entry_for() == GetterConfigEntry()


class TestGetterConfigMatching:
    @pytest.mark.parametrize(
        "configured_target",
        [URI, "example.com/data", "https://example.com/*", "example.com/*"],
    )
    def test_matches(self, write_config, configured_target):
        GetterConfig.load(write_config({configured_target: {"refresh_interval": 10}}))
        assert entry_for().refresh_interval == 10

    @pytest.mark.parametrize(
        "configured_target", ["https://example.com/other", "https://other.com/*", "http://*"]
    )
    def test_does_not_match(self, write_config, configured_target):
        GetterConfig.load(write_config({configured_target: {"refresh_interval": 10}}))
        assert entry_for() == GetterConfigEntry()

    def test_exact_match_wins_over_wildcard(self, write_config):
        GetterConfig.load(
            write_config(
                {
                    "https://example.com/*": {"refresh_interval": 10},
                    URI: {"refresh_interval": 20},
                }
            )
        )
        assert entry_for().refresh_interval == 20

    def test_full_uri_wins_over_legacy_target(self, write_config):
        GetterConfig.load(
            write_config(
                {
                    "example.com/data": {"refresh_interval": 10},
                    URI: {"refresh_interval": 20},
                }
            )
        )
        assert entry_for().refresh_interval == 20


class TestGettersWithoutLoadedConfig:
    @pytest.mark.parametrize("http_getter_class", [HttpGetter, NGHttpGetter])
    def test_http_getter_requires_loaded_config(self, http_getter_class):
        GetterConfig.reset()
        with pytest.raises(RuntimeError, match=r"GetterConfig used before load\(\)"):
            http_getter_class(protocol="http", target="http://example.com/data")

    @pytest.mark.parametrize("factory", [GetterFactory, NGGetterFactory])
    def test_getter_factory_requires_loaded_config_for_http_targets(self, factory):
        GetterConfig.reset()
        with pytest.raises(RuntimeError, match=r"GetterConfig used before load\(\)"):
            factory.from_string("http://example.com/data")

    def test_file_getter_works_without_loaded_config(self, tmp_path):
        GetterConfig.reset()
        path = tmp_path / "content.txt"
        path.write_text("content")
        getter = GetterFactory.from_string(str(path))
        assert isinstance(getter, FileGetter)
        assert getter.get_raw() == b"content"

    async def test_ng_file_getter_works_without_loaded_config(self, tmp_path):
        GetterConfig.reset()
        path = tmp_path / "content.txt"
        path.write_text("content")
        getter = NGGetterFactory.from_string(str(path))
        assert isinstance(getter, NGFileGetter)
        assert await getter.get_raw() == b"content"


def test_getter_modules_share_exception_types():
    assert ng_getter_module.GetterNotFoundError is getter_module.GetterNotFoundError
    assert ng_getter_module.RefreshableGetterError is getter_module.RefreshableGetterError


class TestSharedStateFromGetterConfig:
    @pytest.fixture(autouse=True)
    def refreshing_config(self, write_config):
        GetterConfig.load(write_config({"https://example.com/*": {"refresh_interval": 10}}))

    @pytest.mark.parametrize("http_getter_class", [HttpGetter, NGHttpGetter])
    def test_shared_state_takes_config_entry(self, http_getter_class):
        getter = http_getter_class(protocol="https", target="https://example.com/data")
        assert getter.shared.config == entry_for()

    @pytest.mark.parametrize("http_getter_class", [HttpGetter, NGHttpGetter])
    def test_getters_of_a_target_share_state(self, http_getter_class):
        first = http_getter_class(protocol="https", target="https://example.com/data")
        second = http_getter_class(protocol="https", target="https://example.com/data")
        assert first.shared is second.shared
        assert first.scheduler is not None

    @pytest.mark.parametrize("http_getter_class", [HttpGetter, NGHttpGetter])
    def test_discarded_target_is_not_resurrected_by_old_getter(self, http_getter_class):
        getter = http_getter_class(protocol="https", target="https://example.com/data")
        detached = getter.shared
        http_getter_class._target_to_data_caches.clear()
        assert getter.shared is detached
        assert getter.target not in http_getter_class._target_to_data_caches

    @pytest.mark.parametrize("http_getter_class", [HttpGetter, NGHttpGetter])
    def test_new_getter_creates_fresh_state_after_discard(self, http_getter_class):
        old = http_getter_class(protocol="https", target="https://example.com/data")
        http_getter_class._target_to_data_caches.clear()
        new = http_getter_class(protocol="https", target="https://example.com/data")
        assert new.shared is not old.shared
        assert new.scheduler is not None
        assert http_getter_class._target_to_data_caches[new.target] is new.shared

    @pytest.mark.parametrize("getter_class", [MinimalRefreshableGetter, MinimalNGRefreshableGetter])
    def test_subclass_without_own_post_init_registers_target(self, getter_class):
        getter = getter_class(protocol="https", target="example.com/data")
        assert getter_class._target_to_data_caches[getter.target] is getter.shared
        assert getter.shared.config == entry_for()
        assert getter.scheduler is not None


REFRESHABLE_GETTERS = [HttpGetter, NGHttpGetter]
"""Every concrete refreshable getter, constructed with an https target in the tests below"""


def concrete_subclasses(cls: type) -> set[type]:
    subclasses: set[type] = set()
    subclass: type
    for subclass in cls.__subclasses__():
        subclasses |= concrete_subclasses(subclass)
        if not inspect.isabstract(subclass) and subclass.__module__.startswith("logprep."):
            subclasses.add(subclass)
    return subclasses


class TestRefreshableGetterRegistration:
    def test_all_refreshable_getters_are_covered(self):
        discovered = concrete_subclasses(RefreshableGetter) | concrete_subclasses(
            NGRefreshableGetter
        )
        assert discovered == set(REFRESHABLE_GETTERS), (
            "add new refreshable getters to REFRESHABLE_GETTERS, so their construction is "
            "checked to register the target"
        )

    @pytest.mark.parametrize("getter_class", REFRESHABLE_GETTERS)
    def test_construction_registers_target(self, getter_class):
        getter = getter_class(protocol="https", target="https://example.com/data")
        assert getter_class._target_to_data_caches[getter.target] is getter.shared
