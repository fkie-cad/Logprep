# pylint: disable=missing-docstring
import pytest
from attrs import define, field, validators

from logprep.factory_error import InvalidConfigurationError


@define
class Validated:
    number: int = field(default=0, validator=validators.instance_of(int))
    level: str = field(default="a", validator=validators.in_(["a", "b"]))
    positive: int = field(default=1, validator=validators.ge(1))


def raised_by(**kwargs) -> Exception:
    with pytest.raises((TypeError, ValueError)) as error:
        Validated(**kwargs)
    return error.value


@pytest.mark.parametrize(
    "error, message",
    [
        (
            raised_by(number="1"),
            "'number' must be <class 'int'> (got '1' that is a <class 'str'>).",
        ),
        (raised_by(level="c"), "'level' must be in ['a', 'b'] (got 'c')"),
        (raised_by(positive=0), "'positive' must be >= 1: 0"),
        (ValueError("plain message"), "plain message"),
        (ValueError("first", "second"), "('first', 'second')"),
        (
            UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed"),
            "'utf-8' codec can't encode character '\\ud800' in position 0: surrogates not allowed",
        ),
        (TypeError(), ""),
    ],
)
def test_from_error_prefixes_context_and_keeps_readable_message(error, message):
    created = InvalidConfigurationError.from_error("context", error)
    assert isinstance(created, InvalidConfigurationError)
    assert str(created) == f"context: {message}"
