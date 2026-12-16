"""Utility module for handling environment variables"""

import os
import re
from string import Template
from types import MappingProxyType

_ENV_SNAPSHOT = dict(os.environ)

ENV_VARS = MappingProxyType(_ENV_SNAPSHOT)


_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


def get_env_bool(name: str, default: bool = False) -> bool:
    """Read a boolean env var from the cached snapshot; unset means :code:`default`"""
    value = ENV_VARS.get(name)
    if value is None:
        return default
    value = value.strip().lower()
    if value in _TRUE_VALUES:
        return True
    if value in _FALSE_VALUES:
        return False
    raise ValueError(f"Invalid value for {name}: '{value}', expected true or false")


def del_env_var(name: str):
    """Remove an env var from :code:`os.environ` and the cached snapshot"""
    os.environ.pop(name, None)
    _ENV_SNAPSHOT.pop(name)


def set_env_var(name: str, value: str):
    """Set an env var in :code:`os.environ` and in the cache"""
    os.environ[name] = value
    _ENV_SNAPSHOT[name] = value


class EnvTemplate(Template):
    """
    Template class for substituting environment variables in the forms
    `${LOGPREP_VAR}` and `$LOGPREP_VAR`.
    Functionality is restricted to uppercase variables which are prefixed with:
    `LOGPREP_`, `CI_`, `GITHUB_` or `PYTEST_`.
    The variable `LOGPREP_LIST` is specifically excluded as it is being used dynamically
    in processors.
    """

    pattern = r"""
        \$(?:
            (?P<escaped>\$\$\$)|
            (?P<named>(?!LOGPREP_LIST)(?=LOGPREP_|CI_|GITHUB_|PYTEST_)[_A-Z0-9]*)|
            {(?P<braced>(?!LOGPREP_LIST)(?=LOGPREP_|CI_|GITHUB_|PYTEST_)[_A-Z0-9]*)}|
            (?P<invalid>)
        )
    """  # type: ignore[assignment]

    flags = re.VERBOSE
