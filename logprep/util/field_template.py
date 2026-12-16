"""Compile field templates against static context and evaluate runtime context."""

import re
from collections.abc import Collection, Mapping
from copy import deepcopy
from enum import Enum, auto
from typing import Final, TypeAlias, TypeVar, assert_never, cast

from attr import field
from attrs import define

from logprep.abc.exceptions import LogprepException
from logprep.util.field_template_helpers import DEFAULT_FUNCTIONS, Function
from logprep.util.helper import (
    MISSING,
    FieldValue,
    JsonObject,
    Missing,
    get_field_value,
)

T = TypeVar("T")
ReadonlyList: TypeAlias = tuple[T, ...]

_EXPRESSION_START: Final[str] = "${"
_EXPRESSION_END: Final[str] = "}"
_ESCAPE_CHARACTER: Final[str] = "\\"
_PATH_SEPARATOR: Final[str] = "."
_COMMA_CHARACTER: Final[str] = ","
_EQUAL_CHARACTER: Final[str] = "="
_LPAREN_CHARACTER: Final[str] = "("
_RPAREN_CHARACTER: Final[str] = ")"
_CONVERSION_SEPARATOR: Final[str] = "|"
_SINGLE_QUOTE_CHARACTER: Final[str] = "'"
_DOUBLE_QUOTE_CHARACTER: Final[str] = '"'
_TRUE_VALUE_STRINGS: ReadonlyList[str] = ("true", "True")
_FALSE_VALUE_STRINGS: ReadonlyList[str] = ("false", "False")
_BOOLEAN_VALUE_STRINGS: ReadonlyList[str] = (*_TRUE_VALUE_STRINGS, *_FALSE_VALUE_STRINGS)
_NONE_VALUE_STRINGS: ReadonlyList[str] = ("none", "None")

# Right now all _CHARACTERS and the SEPARATOR must be only one Character
for x in (
    _ESCAPE_CHARACTER,
    _PATH_SEPARATOR,
    _COMMA_CHARACTER,
    _EQUAL_CHARACTER,
    _LPAREN_CHARACTER,
    _RPAREN_CHARACTER,
    _CONVERSION_SEPARATOR,
    _SINGLE_QUOTE_CHARACTER,
    _DOUBLE_QUOTE_CHARACTER,
):
    assert len(x) == 1

_NUMBER_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"[+-]?[0-9](?:_?[0-9])*" r"(?:\.[0-9](?:_?[0-9])*)?" r"(?:[eE][+-]?[0-9]+)?"
)


class FieldTemplateConfigError(LogprepException):
    """Invalid configuration with an optional zero-based template source position.

    ``position`` is relative to the complete string being scanned or parsed.
    It is ``None`` when the location is unknown
    or the error is not associated with a source character.
    """

    def __init__(self, message: str, *, position: int | None = None) -> None:
        """Store the diagnostic message and its optional source position."""
        super().__init__(message)
        self.position = position


class FieldTemplateEvaluationError(LogprepException):
    """A compiled field template could not be evaluated."""


class FieldTemplateFunctionError(FieldTemplateEvaluationError):
    """A runtime template function failed; the original exception is the cause."""


class FieldTemplateLookupError(FieldTemplateEvaluationError):
    """A required runtime context root or field path could not be resolved.

    Missing fields and context roots raise this error, as does a function that
    returns ``MISSING`` during evaluation. An explicit ``None`` is a valid value.
    """


class TokenKind(Enum):
    """Distinguish text, expression boundaries and unescaped expression delimiters."""

    TEXT = auto()
    EXPRESSION_START = auto()
    EXPRESSION_END = auto()
    DOT = auto()
    PIPE = auto()
    WHITESPACE = auto()
    LEFT_PAREN = auto()
    RIGHT_PAREN = auto()
    COMMA = auto()
    EQUALS = auto()
    STRING = auto()
    INTEGER = auto()
    FLOAT = auto()
    BOOLEAN = auto()
    NONE = auto()


DELIMITER_TOKENS = {
    _COMMA_CHARACTER: TokenKind.COMMA,
    _EQUAL_CHARACTER: TokenKind.EQUALS,
    _LPAREN_CHARACTER: TokenKind.LEFT_PAREN,
    _RPAREN_CHARACTER: TokenKind.RIGHT_PAREN,
    _PATH_SEPARATOR: TokenKind.DOT,
    _CONVERSION_SEPARATOR: TokenKind.PIPE,
}


@define(frozen=True)
class Token:
    """A scanned value with its kind and zero-based source position."""

    kind: TokenKind
    value: str
    position: int


class Lexer:
    """Scan template strings into tokens for the parser."""

    def __init__(self, template: str, *, key_mode: bool = False) -> None:
        """Start scanning a template; key mode also tokenizes unescaped literal dots."""
        self._template = template
        self._position = 0
        self._tokens: list[Token] = []
        self._key_mode = key_mode

    def _at_value_start(self) -> bool:
        for token in reversed(self._tokens):
            if token.kind is TokenKind.WHITESPACE:
                continue

            return token.kind in (
                TokenKind.EXPRESSION_START,
                TokenKind.LEFT_PAREN,
                TokenKind.COMMA,
                TokenKind.EQUALS,
            )

        return False

    def _scan_text(self, *, in_expression: bool, at_value_start: bool) -> Token:
        start = self._position
        characters: list[str] = []

        while self._position < len(self._template):
            character = self._template[self._position]

            if character == _ESCAPE_CHARACTER:
                if self._position + 1 == len(self._template):
                    raise FieldTemplateConfigError("Trailing backslash", position=self._position)

                characters.append(self._template[self._position + 1])
                self._position += 2
                continue

            if self._key_mode and not in_expression and character == _PATH_SEPARATOR:
                break

            if self._template.startswith(_EXPRESSION_START, self._position):
                break

            if in_expression:
                if (
                    self._template.startswith(_EXPRESSION_END, self._position)
                    or character in DELIMITER_TOKENS
                    or character.isspace()
                    or character in (_SINGLE_QUOTE_CHARACTER, _DOUBLE_QUOTE_CHARACTER)
                ):
                    break

            characters.append(character)
            self._position += 1

        value = "".join(characters)
        kind = TokenKind.TEXT

        followed_by_path_separator = (
            self._position < len(self._template)
            and self._template[self._position] == _PATH_SEPARATOR
        )

        if in_expression and at_value_start and not followed_by_path_separator:
            if value in _BOOLEAN_VALUE_STRINGS:
                kind = TokenKind.BOOLEAN
            elif value in _NONE_VALUE_STRINGS:
                kind = TokenKind.NONE

        return Token(kind, value, start)

    def _scan_quoted_string(self) -> Token:
        start = self._position
        quote = self._template[self._position]
        characters: list[str] = []
        self._position += 1

        while self._position < len(self._template):
            character = self._template[self._position]

            if character == quote:
                self._position += 1
                return Token(TokenKind.STRING, "".join(characters), start)

            if character == _ESCAPE_CHARACTER:
                if self._position + 1 == len(self._template):
                    raise FieldTemplateConfigError("Trailing backslash", position=self._position)

                self._position += 1
                character = self._template[self._position]

            characters.append(character)
            self._position += 1

        raise FieldTemplateConfigError("Unclosed string", position=start)

    def _scan_number(self) -> Token | None:
        number = _NUMBER_PATTERN.match(self._template, self._position)
        if number is None:
            return None

        end = number.end()

        if end < len(self._template):
            following = self._template[end]
            is_delimiter = following in DELIMITER_TOKENS and following != "."

            if not (
                following.isspace()
                or is_delimiter
                or self._template.startswith(_EXPRESSION_END, end)
            ):
                return None

        start = self._position
        value = number.group()
        self._position = end

        if "." in value or "e" in value or "E" in value:
            kind = TokenKind.FLOAT
        else:
            kind = TokenKind.INTEGER

        return Token(kind, value, start)

    def _scan_expression_token(self) -> Token:
        character = self._template[self._position]

        if character in (_SINGLE_QUOTE_CHARACTER, _DOUBLE_QUOTE_CHARACTER):
            return self._scan_quoted_string()

        if self._at_value_start():
            number = self._scan_number()
            if number is not None:
                return number

        if self._template.startswith(_EXPRESSION_END, self._position):
            token = Token(TokenKind.EXPRESSION_END, _EXPRESSION_END, self._position)
            self._position += len(_EXPRESSION_END)
            return token

        kind = DELIMITER_TOKENS.get(character)

        if kind is None and character.isspace():
            kind = TokenKind.WHITESPACE

        if kind is not None:
            token = Token(kind, character, self._position)
            self._position += 1
            return token

        return self._scan_text(in_expression=True, at_value_start=self._at_value_start())

    def scan(self) -> ReadonlyList[Token]:
        """Consume the template, returning tokens with zero-based source positions.

        Backslashes escape the following character without translating escape
        sequences. Unquoted expression punctuation and whitespace become separate
        tokens. Quoted strings and numeric, boolean and none literals have their
        own token kinds; token values remain strings.

        Incomplete escapes and unclosed strings raise
        ``FieldTemplateConfigError``. Expression structure is validated
        by the parser.
        """

        in_expression = False
        while self._position < len(self._template):
            if self._template.startswith(_EXPRESSION_START, self._position):

                token = Token(TokenKind.EXPRESSION_START, _EXPRESSION_START, self._position)
                in_expression = True
                self._position += len(_EXPRESSION_START)
            elif in_expression:
                token = self._scan_expression_token()
                in_expression = token.kind is not TokenKind.EXPRESSION_END
            elif self._key_mode and self._template[self._position] == _PATH_SEPARATOR:
                token = Token(TokenKind.DOT, _PATH_SEPARATOR, self._position)
                self._position += 1
            else:
                token = self._scan_text(in_expression=False, at_value_start=False)

            self._tokens.append(token)

        return tuple(self._tokens)


@define(frozen=True)
class Constant:
    """A prepared value; evaluation deep-copies mutable dict/list values."""

    value: FieldValue

    def compile(
        self, _static_context: dict[str, JsonObject], _functions: Mapping[str, Function]
    ) -> "Constant":
        """Return this already prepared constant unchanged."""
        return self

    def evaluate(self, _runtime_context: dict[str, JsonObject]) -> FieldValue:
        """Return the prepared value, deep-copying mutable dictionaries and lists."""
        if isinstance(self.value, (dict, list)):
            return deepcopy(self.value)
        return self.value


@define(frozen=True)
class Lookup:
    """A context root and unescaped field path with a compiled copy policy.

    ``copy_result`` deep-copies runtime dictionaries and lists by default.
    Compilation disables it for arguments of functions that can borrow input.
    """

    context: str
    path: tuple[str, ...]
    copy_result: bool = True

    def compile(
        self, static_context: dict[str, JsonObject], _functions: Mapping[str, Function]
    ) -> "Constant | Lookup":
        """Resolve static lookups, copying mutable values; retain runtime lookups.

        Raise ``FieldTemplateConfigError`` if a static path is missing.
        """
        if self.context in static_context:
            value = get_field_value(static_context[self.context], self.path)
            if value is MISSING:
                raise FieldTemplateConfigError(
                    f"Cannot resolve lookup path {self.path!r} "
                    f"in static context root {self.context!r} during constant folding"
                )
            if isinstance(value, (dict, list)):
                value = deepcopy(value)
            return Constant(value)
        return self

    def evaluate(self, runtime_context: dict[str, JsonObject]) -> FieldValue:
        """Resolve a runtime field and copy mutable values unless borrowing is enabled.

        Missing roots and fields raise ``FieldTemplateLookupError``.
        """
        if self.context not in runtime_context:
            raise FieldTemplateLookupError(
                f"Missing runtime context root {self.context!r} for lookup path {self.path!r}"
            )

        value = get_field_value(runtime_context[self.context], self.path)
        if value is MISSING:
            raise FieldTemplateLookupError(
                f"Cannot resolve lookup path {self.path!r} "
                f"in runtime context root {self.context!r}"
            )

        if self.copy_result and isinstance(value, (dict, list)):
            return deepcopy(value)

        return value


@define(frozen=True)
class ParsedCall:
    """An unresolved function name and arguments produced by parsing.

    Validation checks its name and signature; compilation replaces it with a
    ``Call`` or a folded ``Constant``.
    """

    name: str
    args: tuple["Operation", ...]
    kwargs: Mapping[str, "Operation"]

    def compile(
        self, static_context: dict[str, JsonObject], functions: Mapping[str, Function]
    ) -> "Call | Constant":
        """Prepare a validated call and apply its argument borrowing and missing policies.

        Direct lookup arguments of parameters in ``allowed_missing_params`` become
        ``OptionalLookup`` operations. Fold calls only when the function opts in and
        all arguments are constant or statically missing. Function failures during
        folding raise ``FieldTemplateConfigError`` with the original exception as
        the cause. A folded result of ``MISSING`` also raises ``FieldTemplateConfigError``.
        """
        function = functions[self.name]

        def compile_argument(
            argument: "Operation",
            accepts_missing: bool,
        ) -> "Argument":
            can_copy_result: bool = not function.can_borrow_input

            arg = (
                OptionalLookup(
                    context=argument.context,
                    path=argument.path,
                    copy_result=can_copy_result,
                )
                if isinstance(argument, Lookup) and accepts_missing
                else argument
            )

            compiled = arg.compile(static_context, functions)

            if isinstance(compiled, Lookup):
                return Lookup(
                    context=compiled.context,
                    path=compiled.path,
                    copy_result=can_copy_result,
                )

            return compiled

        compiled_args = [
            compile_argument(arg, function.accepts_missing(i)) for i, arg in enumerate(self.args)
        ]
        compiled_kwargs = {
            key: compile_argument(arg, function.accepts_missing(key))
            for key, arg in self.kwargs.items()
        }

        if function.foldable:

            def constant_value(arg: "Constant | MissingValue") -> FieldValue | Missing:
                return MISSING if isinstance(arg, MissingValue) else arg.value

            arg_values = [
                constant_value(arg)
                for arg in compiled_args
                if isinstance(arg, (Constant, MissingValue))
            ]
            kwarg_values = {
                key: constant_value(arg)
                for key, arg in compiled_kwargs.items()
                if isinstance(arg, (Constant, MissingValue))
            }

            if len(arg_values) == len(compiled_args) and len(kwarg_values) == len(compiled_kwargs):
                try:
                    result = function.fn(*arg_values, **kwarg_values)
                except Exception as error:
                    raise FieldTemplateConfigError(
                        f"Function {self.name!r} failed during constant folding: "
                        f"{type(error).__name__}: {error}"
                    ) from error

                if result is MISSING:
                    raise FieldTemplateConfigError(
                        f"Function {self.name!r} cannot produce a value: its arguments are always missing"
                    )
                return Constant(result)

        return Call(function, tuple(compiled_args), compiled_kwargs, name=self.name)

    def evaluate(self, _runtime_context: dict[str, JsonObject]) -> FieldValue:
        """Raise ``RuntimeError`` because unresolved calls must be compiled first."""
        raise RuntimeError(
            f"Internal error: unresolved ParsedCall {self.name!r} encountered during evaluation; "
            "compile the operation before evaluating"
        )


@define(frozen=True)
class MissingValue:
    """A call argument whose static lookup path does not exist."""

    def evaluate(self, _runtime_context) -> Missing:
        """Return ``MISSING``."""
        return MISSING


@define(frozen=True)
class OptionalLookup:
    """A call argument lookup that yields ``MISSING`` for an absent field.

    It is only created for parameters listed in ``allowed_missing_params`` and is
    never part of an ``Operation`` outside a call. A missing context root still
    raises.
    """

    context: str
    path: tuple[str, ...]
    copy_result: bool = True

    def compile(
        self, static_context: dict[str, JsonObject], _functions: Mapping[str, Function]
    ) -> "Constant | MissingValue | OptionalLookup":
        """Resolve static lookups to a copied ``Constant`` or ``MissingValue``.

        Runtime lookups are retained.
        """
        if self.context in static_context:
            value = get_field_value(static_context[self.context], self.path)
            if value is MISSING:
                return MissingValue()
            return Constant(deepcopy(value) if isinstance(value, (dict, list)) else value)
        return self

    def evaluate(self, runtime_context: dict[str, JsonObject]) -> FieldValue | Missing:
        """Resolve a runtime field, returning ``MISSING`` if the path does not exist.

        Mutable values are copied unless borrowing is enabled. A missing root raises
        ``FieldTemplateLookupError``.
        """
        if self.context not in runtime_context:
            raise FieldTemplateLookupError(
                f"Missing runtime context root {self.context!r} for lookup path {self.path!r}"
            )

        value = get_field_value(runtime_context[self.context], self.path)
        if self.copy_result and isinstance(value, (dict, list)):
            return deepcopy(value)

        return value


@define(frozen=True)
class Call:
    """A resolved function and compiled arguments ready for evaluation."""

    function: Function
    args: ReadonlyList["Argument"]
    kwargs: Mapping[str, "Argument"]
    name: str = "<anonymous>"

    def compile(
        self, _static_context: dict[str, JsonObject], _functions: Mapping[str, Function]
    ) -> "Operation":
        """Raise ``RuntimeError`` because resolved calls must not be compiled again."""
        raise RuntimeError(
            "Internal error: resolved Call encountered during compilation; expected ParsedCall"
        )

    def evaluate(self, runtime_context: dict[str, JsonObject]) -> FieldValue:
        """Evaluate positional arguments, then kwargs, and invoke the function.

        A missing argument raises ``FieldTemplateLookupError`` without invoking
        the function, unless its parameter is listed in ``allowed_missing_params``.
        Such parameters receive ``MISSING`` instead. Exceptions raised by the
        function are wrapped in ``FieldTemplateFunctionError`` with the original
        exception as the cause. A result of ``MISSING`` raises
        ``FieldTemplateLookupError``.
        """
        args = [arg.evaluate(runtime_context) for arg in self.args]
        kwargs = {key: arg.evaluate(runtime_context) for key, arg in self.kwargs.items()}

        try:
            result = self.function.fn(*args, **kwargs)
        except Exception as error:
            raise FieldTemplateFunctionError(
                f"Function {self.name!r} failed during evaluation: "
                f"{type(error).__name__}: {error}"
            ) from error

        if result is MISSING:
            raise FieldTemplateLookupError(
                f"Function {self.name!r} returned a missing value during evaluation"
            )
        return result


def _resolved_key_path(key: FieldValue, error: type[LogprepException]) -> ReadonlyList[str]:
    """Turn a resolved key into an output path; only lists create nesting."""
    if isinstance(key, str):
        return (key,)

    if not isinstance(key, list):
        raise error(
            f"Mapping keys must resolve to strings or lists of strings, got {type(key).__name__}"
        )
    if not key:
        raise error("Mapping keys must not resolve to an empty list")

    multi_segment = len(key) > 1
    for segment in key:
        if not isinstance(segment, str):
            raise error(
                f"Mapping key lists must contain only strings, got {type(segment).__name__}"
            )
        if multi_segment and segment.isnumeric():
            raise error(
                "Numeric mapping path segment is not supported "
                f"in a multi-segment path: {tuple(key)!r}"
            )
    return cast("ReadonlyList[str]", tuple(key))


@define(frozen=True)
class MappingOperation:
    """Build a dictionary from evaluated key and value operations."""

    entries: tuple[tuple["KeyPath | Operation", "Operation"], ...]
    generated_paths: frozenset[ReadonlyList[str]] = field(factory=frozenset)

    def compile(
        self, static_context: dict[str, JsonObject], functions: Mapping[str, Function]
    ) -> "Constant | MappingOperation":
        """Compile entries, combine known path prefixes and fold static branches.

        Constant template keys become paths, respecting backslash-escaped dots.
        Dynamic keys remain operations. Duplicate or overlapping known paths
        raise ``FieldTemplateConfigError``, regardless of value types.
        Numeric names are allowed only as standalone keys, not as path segments.
        """
        entries = self._compile_entries(static_context, functions)
        return self._prepare_entries(entries)

    @staticmethod
    def _prepare_entries(
        entries: list[tuple["KeyPath | Operation", "Operation"]],
        *,
        prefix: ReadonlyList[str] = (),
    ) -> "Constant | MappingOperation":
        """Group known path segments recursively, rejecting overlapping destinations."""
        groups: dict[str, list[tuple[ReadonlyList[str], Operation]]] = {}

        for key, value in entries:
            if isinstance(key, KeyPath):
                name = key.segments[0]
                remaining = key.segments[1:]
                groups.setdefault(name, []).append((remaining, value))

        prepared_entries: list[tuple[KeyPath | Operation, Operation]] = []
        emitted_names: set[str] = set()

        # Preserve generated prefixes even when their children fold into constants.
        generated_paths = frozenset(
            key.segments[:length]
            for key, _ in entries
            if isinstance(key, KeyPath)
            for length in range(1, len(key.segments))
        )

        for key, value in entries:
            if not isinstance(key, KeyPath):
                prepared_entries.append((key, value))
                continue

            name = key.segments[0]
            if name in emitted_names:
                continue

            emitted_names.add(name)
            group = groups[name]
            full_path = (*prefix, name)

            prepared_value: Operation
            if any(len(remaining) == 0 for remaining, _ in group):
                # An explicit assignment owns its entire path.
                if len(group) != 1:
                    raise FieldTemplateConfigError(f"Conflicting mapping path {full_path!r}")

                prepared_value = group[0][1]
            else:
                child_entries: list[tuple[KeyPath | Operation, Operation]] = [
                    (KeyPath(remaining), child_value) for remaining, child_value in group
                ]
                prepared_value = MappingOperation._prepare_entries(child_entries, prefix=full_path)

            prepared_entries.append((KeyPath((name,)), prepared_value))

        return MappingOperation._fold_entries(prepared_entries, generated_paths=generated_paths)

    @staticmethod
    def _fold_entries(
        entries: list[tuple["KeyPath | Operation", "Operation"]],
        *,
        generated_paths: frozenset[ReadonlyList[str]],
    ) -> "Constant | MappingOperation":
        """Fold a mapping only when every prepared key and value is constant."""
        constant_entries: list[tuple[str, FieldValue]] = []

        for key, value in entries:
            if isinstance(key, KeyPath) and isinstance(value, Constant):
                # Prepared key paths hold exactly one name.
                constant_entries.append((key.segments[0], value.value))

        if len(constant_entries) != len(entries):
            return MappingOperation(
                entries=tuple(entries),
                generated_paths=generated_paths,
            )

        return Constant(dict(constant_entries))

    def _compile_entries(
        self, static_context: dict[str, JsonObject], functions: Mapping[str, Function]
    ) -> list[tuple["KeyPath | Operation", "Operation"]]:
        """Compile keys and values, converting constant string keys to parsed paths."""
        compiled_mapping_entries: list[tuple[Operation | KeyPath, Operation]] = []

        for key, value in self.entries:
            compiled_key: KeyPath | Operation
            if not isinstance(key, KeyPath):
                compiled_key = key.compile(static_context, functions)
            else:
                compiled_key = key

            if isinstance(compiled_key, Constant):
                compiled_key = KeyPath(
                    _resolved_key_path(compiled_key.value, FieldTemplateConfigError)
                )

            if isinstance(compiled_key, KeyPath) and (
                len(compiled_key.segments) > 1
                and any(segment.isnumeric() for segment in compiled_key.segments)
            ):
                raise FieldTemplateConfigError(
                    "Numeric mapping path segment is not supported in a multi-segment path: "
                    f"{compiled_key.segments!r}; use an explicit nested mapping instead"
                )

            compiled_mapping_entries.append(
                (
                    compiled_key,
                    value.compile(static_context, functions),
                )
            )

        return compiled_mapping_entries

    def evaluate(self, runtime_context: dict[str, JsonObject]) -> FieldValue:
        """Build a fresh mapping, expanding runtime paths.

        Only generated containers may be shared. Non-string keys, numeric names
        in multi-segment paths and conflicting destinations raise
        ``FieldTemplateEvaluationError``.
        """
        result: JsonObject = {}
        # Explicit dictionary values are never registered as shared containers.
        containers: set[ReadonlyList[str]] = set()

        for key_op, value_op in self.entries:
            path: ReadonlyList[str]
            if isinstance(key_op, KeyPath):
                path = key_op.segments
            else:
                path = _resolved_key_path(
                    key_op.evaluate(runtime_context), FieldTemplateEvaluationError
                )

            value = value_op.evaluate(runtime_context)

            self._insert_value(
                result,
                containers,
                path,
                value,
                generated=isinstance(key_op, KeyPath) and path in self.generated_paths,
            )

        return result

    def _insert_value(
        self,
        result: JsonObject,
        containers: set[ReadonlyList[str]],
        path: ReadonlyList[str],
        value: FieldValue,
        *,
        generated: bool,
    ) -> None:
        """Insert values through generated containers without merging explicit mappings."""
        pending: list[tuple[ReadonlyList[str], FieldValue, bool]] = [
            (
                path,
                value,
                generated,
            )
        ]

        while pending:
            destination, value, generated = pending.pop()
            target = result

            # Generated branches open their destination, values stop at the parent.
            container_path = destination if generated else destination[:-1]

            for length, segment in enumerate(container_path, start=1):
                prefix = destination[:length]

                if segment not in target:
                    target[segment] = {}
                    containers.add(prefix)
                elif prefix not in containers:
                    raise FieldTemplateEvaluationError(
                        f"Duplicate resolved mapping key or conflicting path " f"{destination!r}"
                    )

                child = target[segment]
                if not isinstance(child, dict):
                    raise RuntimeError("Internal error: generated container must be a mapping")
                target = child

            name = destination[-1]

            if generated:
                if not isinstance(value, dict):
                    raise RuntimeError("Internal error: generated branch must contain a mapping")

                # The stack pops last first, so reverse to preserve field order.
                for child_name, child_value in reversed(tuple(value.items())):
                    child_path = (*destination, child_name)
                    pending.append(
                        (
                            child_path,
                            child_value,
                            child_path in self.generated_paths,
                        )
                    )
            else:
                name = destination[-1]
                if name in target:
                    raise FieldTemplateEvaluationError(
                        f"Duplicate resolved mapping key or conflicting path " f"{destination!r}"
                    )

                target[name] = value


@define(frozen=True)
class ListOperation:
    """Build a list by evaluating its entries in order."""

    entries: tuple["Operation", ...]

    def compile(
        self, static_context: dict[str, JsonObject], functions: Mapping[str, Function]
    ) -> "Constant | ListOperation":
        """Compile each element and fold the list when every element is constant."""
        compiled_list_entries: list[Operation] = []
        for list_entry in self.entries:
            compiled_list_entries.append(list_entry.compile(static_context, functions))

        constant_values = [
            entry.value for entry in compiled_list_entries if isinstance(entry, Constant)
        ]

        if len(constant_values) == len(compiled_list_entries):
            return Constant(constant_values)

        return ListOperation(tuple(compiled_list_entries))

    def evaluate(self, runtime_context: dict[str, JsonObject]) -> FieldValue:
        """Build a fresh list, raising a lookup error if any element is missing."""
        res: list[FieldValue] = []
        for child in self.entries:
            list_entry = child.evaluate(runtime_context)
            res.append(list_entry)
        return res


Operation: TypeAlias = Constant | Lookup | ParsedCall | Call | MappingOperation | ListOperation
Argument: TypeAlias = Operation | OptionalLookup | MissingValue


@define(frozen=True)
class KeyPath:
    """A mapping key whose path separators have already been parsed."""

    segments: ReadonlyList[str]


class Parser:
    """Parse scanned tokens using a shared cursor and explicit whitespace rules.

    Reads beyond EOF and invalid syntax raise ``FieldTemplateConfigError``.
    Parsing builds unresolved calls without invoking or resolving functions.
    """

    def __init__(self, tokens: tuple[Token, ...]) -> None:
        """Start a parser at the beginning of the supplied token tuple."""
        self._tokens = tokens
        self._index = 0

    def _check_eof(self) -> None:
        if self._index >= len(self._tokens):
            raise FieldTemplateConfigError("Unexpected end of template")

    def peek(self) -> Token:
        """Return the current token without consuming it or skipping whitespace."""
        self._check_eof()
        return self._tokens[self._index]

    def advance(self) -> Token:
        """Consume and return exactly one token, including whitespace tokens."""
        self._check_eof()
        token = self._tokens[self._index]
        self._index += 1
        return token

    def expect(self, kind: TokenKind) -> Token:
        """Consume the required kind, raising a configuration error on mismatch."""
        self._check_eof()

        if self._tokens[self._index].kind != kind:
            token = self._tokens[self._index]
            raise FieldTemplateConfigError(
                f"Expected {kind.name}, got {token.kind.name} ({token.value!r})",
                position=token.position,
            )

        return self.advance()

    def skip_whitespace(self) -> None:
        """Consume whitespace only; reaching EOF is allowed."""
        while self._index < len(self._tokens) and self.peek().kind is TokenKind.WHITESPACE:
            self.advance()

    def token_at(self, index: int) -> Token:
        """Read an absolute token index without changing the parser cursor."""
        if index >= len(self._tokens):
            raise FieldTemplateConfigError("Unexpected end of template during lookahead")
        return self._tokens[index]

    def is_sequence(self, kinds: tuple[TokenKind, ...], allow_whitespace: bool = True) -> bool:
        """Check kinds at the cursor without consuming tokens.

        Optionally ignore whitespace before and between matched tokens. Empty
        sequences match; incomplete sequences at EOF do not.
        """
        if len(kinds) == 0:
            return True

        index = self._index
        kind_index = 0
        while True:
            if index >= len(self._tokens):
                return False

            if allow_whitespace and self.token_at(index).kind is TokenKind.WHITESPACE:
                index += 1
                continue

            if self.token_at(index).kind is not kinds[kind_index]:
                return False

            index += 1
            kind_index += 1

            if kind_index >= len(kinds):
                return True

    def parse_key(self) -> KeyPath | Operation:
        """Parse a literal dotted key path or a whole-value template expression.

        Tokens must come from a lexer in key mode. Escaped dots remain inside
        their segment. Mixing literal path segments with expressions is rejected.
        """
        if self._index < len(self._tokens) and self.peek().kind is TokenKind.EXPRESSION_START:
            return self.parse_template()

        path_segments: list[str] = [""]

        while self._index < len(self._tokens):
            token = self.advance()

            match token.kind:
                case TokenKind.TEXT:
                    path_segments[-1] += token.value
                case TokenKind.DOT:
                    path_segments.append("")
                case _:

                    raise FieldTemplateConfigError(
                        f"Unexpected token {token.value!r} in mapping key; "
                        "expected literal text or a dot",
                        position=token.position,
                    )
        return KeyPath(tuple(path_segments))

    def parse_lookup(self, context: str) -> Lookup:
        """Read one or more adjacent ``.field`` segments after a consumed root.

        Leave the first non-path token unread. Whitespace around dots is rejected.
        """
        path: list[str] = []

        while self.peek().kind is TokenKind.DOT:
            self.advance()
            segment = self.expect(TokenKind.TEXT)
            path.append(segment.value)

        if not path:
            token = self.peek()
            raise FieldTemplateConfigError(
                f"Expected at least one field name after context root {context!r}; "
                f"got {token.value!r}",
                position=token.position,
            )

        return Lookup(context=context, path=tuple(path))

    def parse_value(self) -> Operation:
        """Read a literal, lookup or call after optional leading whitespace.

        Function names must immediately precede their opening parenthesis.
        """
        self.skip_whitespace()
        token = self.advance()

        match token.kind:
            case TokenKind.STRING:
                return Constant(token.value)
            case TokenKind.INTEGER:
                return Constant(int(token.value))
            case TokenKind.FLOAT:
                return Constant(float(token.value))
            case TokenKind.BOOLEAN:
                return Constant(token.value in _TRUE_VALUE_STRINGS)
            case TokenKind.NONE:
                return Constant(None)
            case TokenKind.TEXT:
                name = token.value

                if self.peek().kind is TokenKind.LEFT_PAREN:
                    args, kwargs = self.parse_arguments()
                    return ParsedCall(name=name, args=args, kwargs=kwargs)
                return self.parse_lookup(context=name)
            case _:
                raise FieldTemplateConfigError(
                    "Expected a literal, lookup or function call, "
                    f"got {token.kind.name} ({token.value!r})",
                    position=token.position,
                )

    def parse_expression(self) -> Operation:
        """Read a value and left-associative pipes, leaving its delimiter unread.

        Each pipe prepends the preceding value to the next call's positional
        arguments. A pipe function with no explicit arguments may omit ``()``.
        """
        operation = self.parse_value()

        self.skip_whitespace()
        while self.peek().kind is TokenKind.PIPE:
            self.expect(TokenKind.PIPE)
            self.skip_whitespace()
            name = self.expect(TokenKind.TEXT).value

            if self.peek().kind is TokenKind.LEFT_PAREN:
                args, kwargs = self.parse_arguments()
            else:
                args, kwargs = (), {}

            operation = ParsedCall(
                name=name,
                args=(operation, *args),
                kwargs=kwargs,
            )

            self.skip_whitespace()

        return operation

    def parse_arguments(self) -> tuple[tuple[Operation, ...], Mapping[str, Operation]]:
        """Consume parentheses enclosing positional arguments and kwargs.

        Arguments are expressions and may contain calls or pipes. Positional
        arguments must precede unique identifier-named kwargs. Empty calls are
        allowed; trailing commas are rejected.
        """
        self.expect(TokenKind.LEFT_PAREN)
        self.skip_whitespace()

        args: list[Operation] = []
        kwargs: dict[str, Operation] = {}

        if self.peek().kind is TokenKind.RIGHT_PAREN:
            self.advance()
            return tuple(args), kwargs

        while True:
            if self.is_sequence((TokenKind.TEXT, TokenKind.EQUALS)):
                keyword_token = self.advance()
                keyword_name = keyword_token.value
                self.skip_whitespace()
                self.expect(TokenKind.EQUALS)

                if keyword_name in kwargs:
                    raise FieldTemplateConfigError(
                        f"Duplicate keyword argument {keyword_name!r}",
                        position=keyword_token.position,
                    )

                if not keyword_name.isidentifier():
                    raise FieldTemplateConfigError(
                        f"Invalid keyword argument name {keyword_name!r}",
                        position=keyword_token.position,
                    )

                kwargs[keyword_name] = self.parse_expression()
            else:
                if len(kwargs) > 0:
                    token = self.peek()
                    raise FieldTemplateConfigError(
                        "Positional arguments must precede keyword arguments; "
                        f"got {token.value!r}",
                        position=token.position,
                    )

                args.append(self.parse_expression())

            self.skip_whitespace()
            if self.peek().kind is TokenKind.RIGHT_PAREN:
                self.advance()
                return tuple(args), kwargs

            self.expect(TokenKind.COMMA)
            self.skip_whitespace()

    def parse_template(self) -> Operation:
        """Read literal text or a complete ``${ expression }`` and require EOF.

        Empty input becomes an empty string. Text interpolation is unsupported.
        """
        if len(self._tokens) <= 0:
            return Constant("")

        if self.peek().kind is TokenKind.TEXT:
            text = self.advance().value
            if self._index < len(self._tokens):
                token = self.peek()
                raise FieldTemplateConfigError(
                    f"Unexpected token {token.value!r} "
                    "after literal text; interpolation is not supported",
                    position=token.position,
                )

            return Constant(text)

        self.skip_whitespace()
        if self.peek().kind is TokenKind.EXPRESSION_START:
            self.expect(TokenKind.EXPRESSION_START)
            self.skip_whitespace()

            token = self.peek()
            if token.kind is not TokenKind.TEXT:
                raise FieldTemplateConfigError(
                    "Expected a lookup or function call, "
                    f"got {token.kind.name} ({token.value!r})",
                    position=token.position,
                )

            operation = self.parse_expression()
            self.skip_whitespace()
            self.expect(TokenKind.EXPRESSION_END)

            if self._index < len(self._tokens):
                token = self.peek()
                raise FieldTemplateConfigError(
                    f"Unexpected token {token.value!r} after the expression",
                    position=token.position,
                )
            return operation

        token = self.peek()
        raise FieldTemplateConfigError(
            f"Expected literal text or {_EXPRESSION_START!r}, got {token.value!r}",
            position=token.position,
        )


def _parse_recursive(value: FieldValue) -> Operation:
    """Build operations recursively from mappings, lists and scalar values.

    String values and mapping keys are scanned and parsed as templates.
    Integers, booleans, floats and ``None`` become constants.

    Raises
    ------
    FieldTemplateConfigError
        If a value has an unsupported type, a mapping key is not a string, or a
        string contains an invalid template.
    """
    match value:
        case str():
            tokens = Lexer(value).scan()
            operation = Parser(tokens).parse_template()
            return operation
        case int() | float() | bool() | None:
            return Constant(value)
        case Mapping():
            mapping_operations: list[tuple[Operation | KeyPath, Operation]] = []
            for k, v in value.items():
                if not isinstance(k, str):
                    raise FieldTemplateConfigError(
                        f"Mapping keys must be strings, got {type(k).__name__}"
                    )
                key = Parser(Lexer(k, key_mode=True).scan()).parse_key()
                mapping_operations.append((key, _parse_recursive(v)))
            return MappingOperation(entries=tuple(mapping_operations))
        case list():
            return ListOperation(tuple(_parse_recursive(v) for v in value))
        case _:
            assert_never(value)


def _validate_operation(
    op: Operation,
    static_context: dict[str, dict[str, FieldValue]],
    runtime_roots: Collection[str],
    functions: Mapping[str, Function],
    accepts_missing: bool = False,
) -> None:
    """Check lookup paths, function names and signatures in a parsed tree.

    Runtime field existence is deferred until evaluation. Static values containing
    ``None`` are valid. Only missing paths fail validation. Callers must check that
    static and runtime roots do not overlap before calling this function.

    ``accepts_missing`` marks a direct argument of a parameter listed in
    ``allowed_missing_params``. A static lookup in that position may be missing.
    Its root must still be declared.

    Raises
    ------
    FieldTemplateConfigError
        If a lookup references an undeclared root or an unresolved static path
        outside a missing-accepting argument, or a call references an unknown
        function or cannot bind its arguments.
    RuntimeError
        If an already compiled ``Call`` reaches this phase.

    Registered callables must support ``inspect.signature``. This phase never
    invokes them and does not check argument or result value types.
    """
    match op:
        case Constant():
            return
        case Lookup():
            if op.context not in static_context and op.context not in runtime_roots:
                raise FieldTemplateConfigError(
                    f"Unknown context root {op.context!r} for lookup path {op.path!r}; "
                    "the root must be declared in static_context or runtime_roots"
                )

            if (
                not op.context in runtime_roots
                and not accepts_missing
                and get_field_value(static_context[op.context], op.path) is MISSING
            ):
                raise FieldTemplateConfigError(
                    f"Cannot resolve lookup path {op.path!r} "
                    f"in static context root {op.context!r}"
                )

            return
        case ParsedCall():
            if op.name not in functions:
                raise FieldTemplateConfigError(f"Unknown function {op.name!r}")

            function = functions[op.name]

            try:
                function.signature.bind(*op.args, **op.kwargs)
            except TypeError as error:
                raise FieldTemplateConfigError(
                    f"Invalid arguments for function {op.name!r}: {error}"
                ) from error

            arguments: list[tuple[int | str, Operation]] = [*enumerate(op.args), *op.kwargs.items()]
            for arg, value in arguments:
                accepts_missing = function.accepts_missing(arg)

                _validate_operation(
                    value, static_context, runtime_roots, functions, accepts_missing=accepts_missing
                )
            return

        case MappingOperation():
            for key, value in op.entries:
                if not isinstance(key, KeyPath):
                    _validate_operation(key, static_context, runtime_roots, functions)
                _validate_operation(value, static_context, runtime_roots, functions)
        case ListOperation():
            for operation in op.entries:
                _validate_operation(operation, static_context, runtime_roots, functions)
        case Call():
            raise RuntimeError(
                "Internal error: resolved Call encountered during validation; expected ParsedCall"
            )
        case _:
            assert_never(op)


@define(frozen=True)
class FieldTemplate:
    """A reusable mapping template prepared with ``compile`` and run with ``evaluate``.

    References use dotted context paths, such as ``${source_event.@timestamp}``
    and ``${rule.description}``. Functions accept positional arguments and kwargs,
    including nested calls: ``${str(source_event.id)}``. A pipe supplies the
    preceding value as the first positional argument: ``${source_event.id | str}``.
    Pipes chain left to right; ``${source_event.id | add(20) | str}`` means
    ``str(add(source_event.id, 20))`` when both functions are registered.

    Default functions are ``str``, ``int``, ``float``, ``lower``, ``upper``,
    ``strip``, ``join``, ``concat``, ``dotted_field``, and ``default``. ``str``
    accepts any field value, including mappings, lists, and ``None``. ``int`` and
    ``float`` use Python conversion rules. ``lower``, ``upper``, and ``strip``
    operate on strings. ``join`` takes a sequence of strings followed by a
    separator, and ``concat`` takes any number of string arguments.
    ``dotted_field`` splits a string in dot notation into a list of field names.
    ``default(value, fallback)`` returns ``fallback``, ``None`` unless given, when
    the lookup passed directly as ``value`` is missing. A present ``None`` is kept
    and ``fallback`` must exist. Lookups nested inside other calls, such as
    ``${source_event.id | str | default}``, still raise when missing. Defaulting
    a static lookup is resolved during compilation and gives the same result for
    every evaluation. Conversion and type errors are wrapped in
    ``FieldTemplateConfigError`` during constant folding or
    ``FieldTemplateFunctionError`` during evaluation, preserving their cause.

    Passing ``functions`` to ``compile`` supplies the complete registry instead.
    Standalone calls require parentheses;
    pipe calls with no explicit arguments can omit them. A function name must
    immediately precede ``(``. Keyword names are identifiers, duplicates are
    invalid, and positional arguments must precede kwargs. Trailing commas are
    unsupported.

    Function arguments support single- and double-quoted strings, signed decimal
    integers and floats (including scientific notation and digit separators),
    ``true``, ``false`` and ``none``. Title-case boolean and none spellings are
    also accepted. Bare literals such as ``${24}`` or ``${"hello"}`` are not
    template expressions. Numeric path segments, such as ``source_event.items.0``,
    remain lookup segments. Backslash escapes the following character, including
    inside quoted strings; it does not translate sequences such as ``\\n`` into
    control characters. Literal text and whole-value expressions are supported;
    interpolation is not supported.

    Mapping keys use the same template syntax as string values, including in
    nested mappings and mappings inside lists. Literal dotted keys create nested
    mappings: ``{"event.test": "test"}`` produces ``{"event": {"test": "test"}}``.
    Expression keys resolving to a string are a single verbatim field name;
    those resolving to a non-empty list of strings are a path, e.g.
    ``${source_event.path | dotted_field}``. This includes list fields of the
    event: ``${source_event.tags}`` with ``["a", "b"]`` creates ``a.b``. Use an
    explicit conversion such as ``${source_event.id | str}`` for other types.
    Shared path prefixes are combined, and fully static branches are folded.
    Numeric names are allowed as standalone mapping keys, including in explicit
    nested mappings. Multi-segment output paths containing numeric names, such
    as ``event.0`` or ``0.test``, are rejected even when the number is escaped.
    Escape a dot with a backslash to keep it within a literal field name; escape
    the dollar sign to use expression syntax as literal key text. Resolved
    strings are neither parsed as templates nor as dotted paths. Runtime paths
    may share generated containers, but cannot descend into or overwrite
    explicitly assigned values.

    Static non-string keys and duplicate or overlapping known paths fail during
    compilation, including when values require runtime evaluation. For example,
    ``event`` and ``event.test`` conflict even if ``event`` contains a mapping.
    Runtime non-string keys, numeric names in multi-segment paths and conflicting
    destinations fail during evaluation.

    For example, ``{"${source_event.name}": "${source_event.value}"}`` evaluated
    with ``{"source_event": {"name": "status", "value": 200}}`` produces
    ``{"status": 200}``.
    """

    root_operation: Operation

    @classmethod
    def compile(
        cls,
        mapping: JsonObject,
        *,
        static_context: dict[str, JsonObject],
        runtime_roots: Collection[str],
        functions: Mapping[str, Function] | None = None,
    ) -> "FieldTemplate":
        """Validate and prepare a mapping, folding expressions known at configuration time.

        Parameters
        ----------
        mapping : dict[str, FieldValue]
            Template configuration containing JSON-compatible values. Nested
            dictionaries and lists are supported. String values and mapping
            keys can contain whole-value expressions; keys must resolve to strings.
        static_context : dict[str, JsonObject]
            Named context roots whose paths are validated and resolved now.
            Resolved dictionaries and lists are deep-copied, so subsequent changes
            to this context do not affect the compiled template.
        runtime_roots : Collection[str]
            Names of roots supplied during evaluation. Their fields are checked
            only when evaluated. Names must not overlap with static roots.
        functions : Mapping[str, Function] | None
            Complete function registry, replacing ``DEFAULT_FUNCTIONS`` when
            supplied. An empty mapping disables all functions. Callables
            must expose inspectable signatures and return ``FieldValue`` values.
            Functions opting into folding may execute during compilation;
            others execute on every evaluation, even with constant arguments.

        Returns
        -------
        FieldTemplate
            A prepared template that can be evaluated repeatedly.

        Raises
        ------
        FieldTemplateConfigError
            If the configuration, root declarations, static references or function
            calls are invalid, a static key resolves to a non-string value, or
            known mapping paths duplicate or overlap one another, or a function
            fails during constant folding.

        Function failures preserve the original exception as their cause.
        Exceptions from signature introspection propagate unchanged.
        """
        if functions is None:
            functions = DEFAULT_FUNCTIONS

        overlapping_roots = static_context.keys() & set(runtime_roots)
        if overlapping_roots:
            raise FieldTemplateConfigError(
                "Context roots must not be declared as both static and runtime; "
                f"overlapping roots: {sorted(overlapping_roots)!r}"
            )

        root_operation = _parse_recursive(mapping)

        if not isinstance(root_operation, MappingOperation):
            raise FieldTemplateConfigError(
                f"Template root must be a mapping, got {type(mapping).__name__!r}"
            )

        _validate_operation(root_operation, static_context, runtime_roots, functions)

        compiled_root = root_operation.compile(static_context, functions)

        return cls(compiled_root)

    def evaluate(
        self,
        *,
        runtime_context: dict[str, dict[str, FieldValue]],
    ) -> dict[str, FieldValue]:
        """Resolve the compiled template against runtime context and return its mapping.

        Parameters
        ----------
        runtime_context : dict[str, dict[str, FieldValue]]
            Named runtime roots. Each root referenced by the template must be
            present and contain the requested fields; explicit ``None`` is valid.

        Returns
        -------
        dict[str, FieldValue]
            A fresh result mapping. Mutable constants and direct runtime lookup
            values are deep-copied on every call, including nested dictionaries
            and lists. Runtime functions may borrow lookup values if they
            neither mutate nor retain or return mutable input references.
            Changing the result does not change the source context, and
            evaluation itself does not modify the supplied context.

        Raises
        ------
        FieldTemplateLookupError
            If a runtime root or field is missing, including in mapping keys,
            list elements, and function arguments, or if a function returns
            ``MISSING``. Fields passed directly to a parameter listed in
            ``allowed_missing_params`` may be missing. No partial result is returned.
        FieldTemplateEvaluationError
            If a key resolves to a non-string value, a runtime multi-segment path
            contains a numeric name, or resolved paths collide or overlap.
        TypeError
            If the compiled root does not produce a dictionary.
        FieldTemplateFunctionError
            If a runtime function raises an exception. The original exception
            is preserved as the cause.

        Function result types are the responsibility of registered implementations.
        """
        result = self.root_operation.evaluate(runtime_context)

        if not isinstance(result, dict):
            raise TypeError("Compiled template root did not produce a mapping")

        return result
