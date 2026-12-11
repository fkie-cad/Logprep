"""Decoders for RFC 3164 syslog lines, with and without a host field."""

import re

from logprep.processor.decoder.decoders.common import (
    RFC3339_TIMESTAMP,
    parse_with_regexes,
)

_MONTH_DAY = r"(?i:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) {1,2}+[0-9]{1,2}+"
_CLOCK = r"[0-9]{2}:[0-9]{2}:[0-9]{2}(?:[.,][0-9]++)?"
_YEAR = r"[0-9]{4}"

# Mmm dd[ yyyy] hh:mm:ss
_BSD_TIMESTAMP = rf"{_MONTH_DAY}(?: {_YEAR})? {_CLOCK}"

# Classic BSD-style timestamp (with optional year for Cisco variants)
# or more modern (and RFC 5424 style) timestamp in form of RFC 3339.
# Optional trailing colon for some legacy Cisco systems.
_TIME = rf"(?P<time>{_BSD_TIMESTAMP}|{RFC3339_TIMESTAMP}):?+"

_PRI = r"\<(?P<pri>[0-9]{1,3}+)\>"
_HOST = r"(?P<host>[^ ]++)"
_TAG_PID = r"(?:(?:(?P<ident>[a-zA-Z0-9_()\/\.\-]++)(?:\[(?P<pid>[^\]]++)\])?)?: ++)?"
_MESSAGE = r"(?P<message>(?s:.*))"

# Example: <86>Nov 27 09:14:03 webserver01 sshd[4721]: Accepted publickey for ...
# <PRI>TIMESTAMP HOSTNAME TAG[PID]: CONTENT
# <PRI>TIMESTAMP HOSTNAME TAG: CONTENT
# <PRI>TIMESTAMP HOSTNAME : CONTENT (cisco quirk)
# <PRI>TIMESTAMP HOSTNAME CONTENT
REGEX_SYSLOG_RFC3164 = (re.compile(rf"^{_PRI} *+{_TIME} ++{_HOST} ++{_TAG_PID}{_MESSAGE}$"),)
REGEX_SYSLOG_RFC3164_LOCAL = (re.compile(rf"^{_PRI} *+{_TIME} ++{_TAG_PID}{_MESSAGE}$"),)


def parse_syslog_rfc3164(log_line: str) -> dict[str, str | None]:
    """Parses an RFC 3164 syslog line."""
    return parse_with_regexes(log_line.rstrip("\r\n"), REGEX_SYSLOG_RFC3164)


def parse_syslog_rfc3164_local(log_line: str) -> dict[str, str | None]:
    """Parses an RFC 3164 syslog line without a host field."""
    return parse_with_regexes(log_line.rstrip("\r\n"), REGEX_SYSLOG_RFC3164_LOCAL)
