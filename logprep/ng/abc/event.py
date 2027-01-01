# pylint: disable=too-few-public-methods

"""abstract module for event"""

import json
import typing
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Protocol

from attrs import define, field

from logprep.abc.exceptions import LogprepExceptionGroup
from logprep.util.helper import FieldValue


@define
class InputMeta:
    """InputMeta Class to define the Interface"""


class _FailableEvent(Protocol):
    def mark_failed(self, error: Exception) -> None:
        """Register an event-related error and hence mark the event as failed"""

    def is_failed(self) -> bool:
        """Checks if an error has been registered with this event"""


class AcknowledgableEvent(_FailableEvent, Protocol):
    """
    Protocol encapsulating the aspects of an event which has been
    received from an `Input` and might therefore be acknowledgedable.
    """

    input_meta: InputMeta


class OutputEvent(_FailableEvent, Protocol):
    """Protocol encapsulating the aspects of an event which can be
    handed to an `Output` for sending."""

    event_id: str | None

    data: dict[str, FieldValue]

    output_target: str | None
    """Indicates to which target inside an output the event should be routed"""

    stored: bool


class ProcessableEvent(_FailableEvent, Protocol):
    """Protocol encapsulating the aspects of an event which can be
    handed to an `Output` for sending."""

    data: dict[str, FieldValue]

    output_target: str | None
    """Indicates to which target inside an output the event should be routed"""


@define
class _BaseFailableEvent(_FailableEvent):
    """
    Base class for events which can fail during processing.
    """

    # TODO change to single item?
    _errors: list[Exception] = field(factory=list, init=False)

    warnings: list[Exception] = field(factory=list, init=False, eq=False)
    """
    Warnings occurred during processing. Deprecated.
    """

    def mark_failed(self, error: Exception) -> None:
        self._errors.append(error)

    def is_failed(self) -> bool:
        return bool(self._errors) or bool(self.warnings)

    @property
    def errors(self) -> Sequence[Exception]:
        """
        Returns all registered errors, empty list if there are none.
        Caution: Might be changed to a single-valued attribute in the future.
        """
        return self._errors


@define
class ExtraDataEvent(_BaseFailableEvent, OutputEvent):
    """
    Abstract base class for events that can contain extra data.
    """

    data: dict[str, FieldValue] = field()

    event_id: str | None = field(default=None)

    output_name: str | None = field(kw_only=True)
    output_target: str | None = field(kw_only=True)

    stored: bool = field(kw_only=True, default=False)


@define
class LogEvent(_BaseFailableEvent, OutputEvent, ProcessableEvent):
    """The primary log event entity"""

    data: dict[str, FieldValue] = field()

    event_id: str | None = field(default=None)

    original: bytes | None = field(kw_only=True)
    input_meta: InputMeta = field(kw_only=True)

    output_name: str | None = field(kw_only=True, default=None)
    output_target: str | None = field(kw_only=True, default=None)

    extra_data: list[ExtraDataEvent] = field(kw_only=True, factory=list)

    stored: bool = field(kw_only=True, default=False)


@define
class ErrorEvent(_BaseFailableEvent, OutputEvent):
    """
    ErrorEvent represents a failed event.
    """

    data: dict[str, FieldValue] = field()

    event_id: str | None = field(default=None)

    input_meta: InputMeta | None = field(kw_only=True, default=None)

    stored: bool = field(kw_only=True, default=False)

    output_target: None = field(kw_only=True, init=False, default=None)
    """Use the default target of the `Output` component"""

    @property
    def reason(self) -> str:
        """Get the textual representation for the error which caused the `ErrorEvent`"""
        return typing.cast(str, self.data["errors"])

    @classmethod
    def from_failed_event(cls, event: LogEvent) -> "ErrorEvent":
        """Helper function to create an `ErrorEvent` from a failed `LogEvent`"""
        causes = [*event.errors, *event.warnings]
        reason = (
            LogprepExceptionGroup("Error during processing", causes)
            if causes
            else Exception("Unknown error")
        )
        return cls(
            data={
                "@timestamp": datetime.now(timezone.utc).isoformat(),
                "errors": str(reason),
                # TODO shouldnt we send the raw bytes? at least handle decoding failures properly
                "original": (
                    event.original.decode("utf-8", errors="ignore")
                    if event.original is not None
                    else None
                ),
                "event": json.dumps(event.data),
            },
            input_meta=event.input_meta,
            event_id=event.event_id,
        )

    @classmethod
    def from_input_failure(
        cls, cause: str | Exception, original: bytes | None, input_meta: InputMeta | None
    ) -> "ErrorEvent":
        """Helper function to create an `ErrorEvent` from an incomplete input event or error"""
        return cls(
            data={
                "@timestamp": datetime.now(timezone.utc).isoformat(),
                "errors": str(cause) if isinstance(cause, Exception) else cause,
                "original": (
                    original.decode("utf-8", errors="ignore") if original is not None else None
                ),
            },
            input_meta=input_meta,
        )
