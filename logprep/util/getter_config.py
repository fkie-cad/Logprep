"""
Configuration of refreshable getters.

The path in :code:`LOGPREP_GETTER_CONFIG` is loaded once at startup via :code:`GetterConfig.load`.
Getters only perform in-memory lookups afterwards.
"""

import json
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, ClassVar, Mapping, Self

from attrs import Attribute, define, field, fields, validators
from ruamel.yaml import YAML, YAMLError

from logprep.factory_error import InvalidConfigurationError
from logprep.util.environ import ENV_VARS, EnvTemplate

yaml = YAML(typ="safe", pure=True)

_INTERVAL_VALIDATOR: Callable[[Any, Attribute, int], None] = validators.and_(
    validators.instance_of(int),
    validators.not_(validators.instance_of(bool), msg="intervals must be integers, not booleans"),
    validators.ge(0),
)


@define(frozen=True, kw_only=True)
class GetterConfigEntry:
    """Settings for a single URI target"""

    refresh_interval: int = field(default=0, validator=_INTERVAL_VALIDATOR)
    """Seconds between refreshes, 0 disables refreshing"""

    timeout_interval: int = field(default=60, validator=_INTERVAL_VALIDATOR)
    """Seconds after the last access until the cached content is discarded"""

    default_return_value: bytes | None = field(
        default=None,
        converter=lambda value: value.encode("utf-8") if isinstance(value, str) else value,
        validator=validators.optional(validators.instance_of(bytes)),
    )
    """Content returned if the target cannot be fetched"""

    @classmethod
    def from_dict(cls, target: str, entry: Any) -> Self:
        """Create an entry from its configuration, rejecting unknown keys"""
        if not isinstance(entry, dict):
            raise InvalidConfigurationError(
                f"Getter config for '{target}' must be a mapping, got {type(entry)}"
            )
        if unknown := entry.keys() - {attribute.name for attribute in fields(cls)}:
            raise InvalidConfigurationError(
                f"Unknown getter config keys for '{target}': {sorted(unknown)}"
            )
        try:
            return cls(**entry)
        except (TypeError, ValueError) as error:
            raise InvalidConfigurationError.from_error(
                f"Invalid entry for '{target}'", error
            ) from error


_DEFAULT_ENTRY = GetterConfigEntry()


class GetterConfig:
    """Process-wide getter configuration; must be loaded before getters are created"""

    _entries: ClassVar[Mapping[str, GetterConfigEntry] | None] = None

    @classmethod
    def load(cls, path: str | None) -> None:
        """
        Load and validate the getter configuration, replacing a previously loaded configuration.
        :code:`None` loads an empty configuration.
        Load before creating getters: existing targets keep the settings they were created with.
        """
        try:
            entries = cls._read_entries(path) if path else {}
        except (OSError, ValueError, TypeError, YAMLError, InvalidConfigurationError) as error:
            raise InvalidConfigurationError.from_error(
                f"Invalid getter config '{path}'", error
            ) from error
        cls._entries = MappingProxyType(entries)

    @classmethod
    def reset(cls) -> None:
        """Discard the loaded configuration"""
        cls._entries = None

    @classmethod
    def entry_for(cls, uri: str) -> GetterConfigEntry:
        """
        Return the entry for a URI, configured with or without its http(s) scheme.
        Exact matches take precedence over wildcard prefixes (:code:`https://example.com/*`).
        """
        entries = cls._entries
        if entries is None:
            raise RuntimeError("GetterConfig used before load()")
        candidates = (uri, uri.removeprefix("https://").removeprefix("http://"))
        for candidate in candidates:
            if (entry := entries.get(candidate)) is not None:
                return entry
        for configured_target, entry in entries.items():
            if configured_target.endswith("*"):
                prefix = configured_target[:-1]
                if any(candidate.startswith(prefix) for candidate in candidates):
                    return entry
        return _DEFAULT_ENTRY

    @staticmethod
    def _read_entries(path: str) -> dict[str, GetterConfigEntry]:
        file = Path(path)
        template = EnvTemplate(file.read_text(encoding="utf8"))
        missing = {name: "" for name in template.get_identifiers() if name not in ENV_VARS}
        content = template.safe_substitute(ENV_VARS | missing)
        config = json.loads(content) if file.suffix == ".json" else yaml.load(content)
        if config is None:
            return {}
        if not isinstance(config, dict):
            raise ValueError(f"Getter config must be a mapping, got {type(config)}")
        entries = {}
        for target, entry in config.items():
            if not isinstance(target, str):
                raise ValueError(f"Getter config targets must be strings, got {target!r}")
            entries[target] = GetterConfigEntry.from_dict(target, entry)
        return entries
