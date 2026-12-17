"""
Configuration of refreshable getters.

The path in :code:`LOGPREP_GETTER_CONFIG` is loaded once at startup via :code:`GetterConfig.load`.
Getters only perform in-memory lookups afterwards.
"""

import json
from pathlib import Path
from types import MappingProxyType
from typing import Any, ClassVar, Mapping, Self

from attrs import define, field, fields, validators
from ruamel.yaml import YAML, YAMLError

from logprep.factory_error import InvalidConfigurationError
from logprep.util.environ import ENV_VARS, EnvTemplate

yaml = YAML(typ="safe", pure=True)


@define(frozen=True, kw_only=True)
class GetterConfigEntry:
    """Settings for a single URI target"""

    refresh_interval: int = field(
        default=0, validator=[validators.instance_of(int), validators.ge(0)]
    )
    """Seconds between refreshes, 0 disables refreshing"""

    timeout_interval: int = field(
        default=60, validator=[validators.instance_of(int), validators.ge(0)]
    )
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
            raise ValueError(f"Getter config for '{target}' must be a mapping, got {type(entry)}")
        if unknown := entry.keys() - {attribute.name for attribute in fields(cls)}:
            raise ValueError(f"Unknown getter config keys for '{target}': {sorted(unknown)}")
        return cls(**entry)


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
        except (OSError, ValueError, TypeError, YAMLError) as error:
            raise InvalidConfigurationError(f"Invalid getter config '{path}': {error}") from error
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
        return {
            target: GetterConfigEntry.from_dict(target, entry) for target, entry in config.items()
        }
