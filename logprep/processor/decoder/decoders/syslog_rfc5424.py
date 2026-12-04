"""Decoder for RFC 5424 syslog lines."""

import re

from logprep.processor.decoder.decoders.common import (
    RFC3339_TIMESTAMP,
    parse_with_regexes,
)

_PRI = r"\<(?P<pri>[0-9]{1,3}+)\>"
_TIME = rf"(?P<time>{RFC3339_TIMESTAMP}|-)"  # "-" if the timestamp is unknown
_HOST = r"(?P<host>[^ ]++)"
_IDENT = r"(?P<ident>[^ ]++)"
_PID = r"(?P<pid>[^ ]++)"
_MSGID = r"(?P<msgid>[^ ]++)"
_STRUCTURED_DATA_BLOCK = r"\[(?:[^\]\\]|\\(?s:.))*+\]"  # "]" inside param values is escaped as "\]"
_STRUCTURED_DATA = rf"(?P<extradata>-|(?:{_STRUCTURED_DATA_BLOCK})++)"
_MESSAGE = r"(?: \ufeff?(?P<message>(?s:.*)))?"  # BOM only marks UTF-8 encoding

# <PRI>1 TIMESTAMP HOSTNAME APP-NAME PROCID MSGID STRUCTURED-DATA [MSG]
REGEX_SYSLOG_RFC5424 = (
    re.compile(rf"^{_PRI}1 {_TIME} {_HOST} {_IDENT} {_PID} {_MSGID} {_STRUCTURED_DATA}{_MESSAGE}$"),
)


def parse_syslog_rfc5424(log_line: str) -> dict[str, str | None]:
    """Parses an RFC 5424 syslog line."""
    return parse_with_regexes(log_line.rstrip("\r\n"), REGEX_SYSLOG_RFC5424)
