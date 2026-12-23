"""This module contains errors related to ProcessorFactory."""

from typing import Self

from attrs import Attribute

from logprep.abc.exceptions import LogprepException


def _readable_message(error: Exception) -> str:
    """
    Return the message of an error without the details attrs validators attach to it.
    attrs validators raise with their message followed by the attribute and further details.
    """
    if len(error.args) > 1 and isinstance(error.args[1], Attribute):
        return str(error.args[0])
    return str(error)


class FactoryError(LogprepException):
    """Base class for ProcessorFactory related exceptions."""


class InvalidConfigurationError(FactoryError):
    """Raise if configuration is invalid."""

    @classmethod
    def from_error(cls, context: str, error: Exception) -> Self:
        """Create an error from a lower-level error, prefixed with what was being configured"""
        return cls(f"{context}: {_readable_message(error)}")


class InvalidResourcesError(InvalidConfigurationError):
    """Raise if static resources fail to load with no chance of recovery"""

    def __init__(self, errors: dict[str, Exception]) -> None:
        self.errors = errors
        super().__init__(
            "Failed to load static resources:\n"
            + "\n".join(f"\t{url!r}: {exc!r} " for url, exc in self.errors.items())
        )


class InvalidConfigSpecificationError(InvalidConfigurationError):
    """Raise if the configuration was not specified as an object."""

    def __init__(self, component=None):
        if component:
            super().__init__(
                f'The configuration for component "{component}" must be specified as an object.'
            )
        else:
            super().__init__("The configuration must be specified as an object.")


class NoTypeSpecifiedError(InvalidConfigurationError):
    """Raise if the type specification is missing."""

    def __init__(self, name=None):
        message = "The type specification is missing"
        if name:
            message += f" for element with name '{name}'"
        super().__init__(message)


class UnknownComponentTypeError(FactoryError):
    """Raise if the type is unknown."""

    def __init__(self, component_name, component_type):
        super().__init__(f"Unknown type '{component_type}' for '{component_name}'")
