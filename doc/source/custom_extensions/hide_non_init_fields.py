"""
Init-Field Class Filter
=======================

This extension hides fields defined with `init=False` on attrs-based classes.
Those fields are either only used internally or explicitly disabled.

It adds the documented :code:`:exclude-members:` option to every :code:`autoclass`
directive targeting an attrs class, in rst sources (:code:`source-read`) and in
docstrings (:code:`autodoc-process-docstring`).
"""

import pkgutil
import re
from typing import Any

import attrs
from sphinx.application import Sphinx

AUTOCLASS_PATTERN = re.compile(r"^(?P<indent>[ \t]*)\.\. autoclass::[ \t]*(?P<target>\S+)[ \t]*$")
OPTION_PATTERN = re.compile(r"^(?P<indent>[ \t]+):(?P<name>[\w-]+):(?P<value>.*)$")


def non_init_fields(target: str) -> list[str]:
    """Return the names of the `init=False` fields of the attrs class at ``target``."""
    try:
        cls = pkgutil.resolve_name(target)
    except (ImportError, AttributeError, ValueError):
        return []
    if not isinstance(cls, type) or not attrs.has(cls):
        return []
    return [field.name for field in attrs.fields(cls) if not field.init]


def add_exclude_members(lines: list[str]) -> None:
    """Add the non-init fields to the :code:`:exclude-members:` option of each autoclass."""
    index = 0
    while index < len(lines):
        match = AUTOCLASS_PATTERN.match(lines[index])
        index += 1
        if match is None or not (names := non_init_fields(match["target"])):
            continue
        option_indent = match["indent"] + "   "
        while index < len(lines) and (option := OPTION_PATTERN.match(lines[index])):
            option_indent = option["indent"]
            if option["name"] == "exclude-members":
                existing = [name.strip() for name in option["value"].split(",")]
                names = [name for name in existing if name] + names
                del lines[index]
                continue
            index += 1
        lines.insert(index, f"{option_indent}:exclude-members: {', '.join(names)}")
        index += 1


def _process_source(_app: Sphinx, _docname: str, source: list[str]) -> None:
    lines = source[0].split("\n")
    add_exclude_members(lines)
    source[0] = "\n".join(lines)


def _process_docstring(
    _app: Sphinx, _what: str, _name: str, _obj: Any, _options: Any, lines: list[str]
) -> None:
    add_exclude_members(lines)


def setup(app: Sphinx) -> dict[str, Any]:
    """Register the extension."""
    app.setup_extension("sphinx.ext.autodoc")
    app.connect("source-read", _process_source)
    app.connect("autodoc-process-docstring", _process_docstring)
    return {"version": "3.0", "parallel_read_safe": True, "parallel_write_safe": True}
