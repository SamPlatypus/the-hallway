"""Checks for the ``format`` keyword of JSON Schema.

Every checker takes a string and returns whether it is valid. Formats that are
missing here are accepted without a check, as JSON Schema demands.
"""

from __future__ import annotations

import re

from .regex import is_pattern

TYPE_CHECKING = False
if TYPE_CHECKING:
    from collections.abc import Callable

_DATE = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})")
_TIME = re.compile(
    r"([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.[0-9]+)?(?:[zZ]|([+-])([0-9]{2}):([0-9]{2}))"
)
_DURATION = re.compile(
    r"P(?:[0-9]+W|(?=[0-9T])(?:[0-9]+Y(?:[0-9]+M(?:[0-9]+D)?)?|[0-9]+M(?:[0-9]+D)?|[0-9]+D)?"
    r"(?:T(?=[0-9])(?:[0-9]+H(?:[0-9]+M(?:[0-9]+S)?)?|[0-9]+M(?:[0-9]+S)?|[0-9]+S))?)"
)
_ATOM = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
_EMAIL = re.compile(
    rf'(?:{_ATOM}(?:\.{_ATOM})*|"(?:[^"\\\x00-\x1f\x7f-\U0010ffff]|\\[ -~])*")@(.+)', re.DOTALL
)
_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_UUID = re.compile(r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")
_POINTER = re.compile(r"(?:/(?:[^~/]|~[01])*)*")
_RELATIVE_POINTER = re.compile(r"(?:0|[1-9][0-9]*)(?:#|(?:/(?:[^~/]|~[01])*)*)")
_URI_CHARS = r"[A-Za-z0-9._~!$&'()*+,;=:@/?-]|%[0-9A-Fa-f]{2}"
_URI = re.compile(
    rf"(?:(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*):)?"
    rf"(?P<rest>(?://(?P<authority>(?:{_URI_CHARS.replace('/?', '')}|[\[\]])*))?"
    rf"(?:{_URI_CHARS})*)(?:#(?:{_URI_CHARS})*)?"
)
_AUTHORITY = re.compile(r"(?:[^@\[\]]*@)?(?:\[([^\[\]]*)\]|[^@:\[\]]*)(?::[0-9]*)?")


def is_date(text: str) -> bool:
    match = _DATE.fullmatch(text)
    if match is None:
        return False
    year, month, day = map(int, match.groups())
    if not 1 <= month <= 12:
        return False
    leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
    longest = (31, 29 if leap else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)[month - 1]
    return 1 <= day <= longest


def is_time(text: str) -> bool:
    match = _TIME.fullmatch(text)
    if match is None:
        return False
    hour, minute, second = int(match[1]), int(match[2]), int(match[3])
    offset = 0
    if match[4]:
        if int(match[5]) > 23 or int(match[6]) > 59:
            return False
        offset = (int(match[5]) * 60 + int(match[6])) * (1 if match[4] == "+" else -1)
    if hour > 23 or minute > 59 or second > 60:
        return False
    # Leap seconds only happen at midnight UTC.
    return second < 60 or (hour * 60 + minute - offset) % 1440 == 1439


def is_date_time(text: str) -> bool:
    return len(text) > 11 and text[10] in "Tt" and is_date(text[:10]) and is_time(text[11:])


def is_hostname(text: str) -> bool:
    if not text or len(text) > 253:
        return False
    # "--" in the third place is reserved for internationalised names. Their
    # content is not checked, because Python lacks the tables for it.
    return all(
        _LABEL.fullmatch(label) and (label[2:4] != "--" or label[:2].lower() == "xn")
        for label in text.split(".")
    )


def _is_address(text: str, family_name: str) -> bool:
    import socket

    if not text.isascii() or "%" in text:
        return False
    try:
        socket.inet_pton(getattr(socket, family_name), text)
    except (OSError, ValueError):
        return False
    return True


def is_ipv4(text: str) -> bool:
    return re.fullmatch(r"(?:(?:0|[1-9][0-9]{0,2})(?:\.(?!\Z)|\Z)){4}", text) is not None and (
        _is_address(text, "AF_INET")
    )


def is_ipv6(text: str) -> bool:
    return _is_address(text, "AF_INET6")


def is_email(text: str) -> bool:
    match = _EMAIL.fullmatch(text)
    if match is None:
        return False
    domain = match[1]
    if domain.startswith("[") and domain.endswith("]"):
        inner = domain[1:-1]
        return is_ipv6(inner[5:]) if inner.startswith("IPv6:") else is_ipv4(inner)
    return is_hostname(domain)


def is_uri_reference(text: str) -> bool:
    match = _URI.fullmatch(text)
    if match is None:
        return False
    if match["authority"] is not None:
        authority = _AUTHORITY.fullmatch(match["authority"])
        if authority is None:
            return False
        if authority[1] is not None and not authority[1].lower().startswith("v"):
            return is_ipv6(authority[1])
        return True
    # Without a scheme, a colon in the first segment would look like one.
    return match["scheme"] is not None or ":" not in match["rest"].split("/")[0].split("?")[0]


def is_uri(text: str) -> bool:
    match = _URI.fullmatch(text)
    return match is not None and match["scheme"] is not None and is_uri_reference(text)


#: Format name: checker, and an example for error messages.
def is_uri_template(text: str) -> bool:
    from ..protocol.uri_template import Template, TemplateError

    try:
        Template(text)
    except TemplateError:
        return False
    return True


FORMATS: dict[str, tuple[Callable[[str], bool], str]] = {
    "date": (is_date, "2026-12-31"),
    "time": (is_time, "18:30:00Z"),
    "date-time": (is_date_time, "2026-12-31T18:30:00Z"),
    "duration": (lambda text: _DURATION.fullmatch(text) is not None, "PT1H30M"),
    "email": (is_email, "ada@example.org"),
    "hostname": (is_hostname, "example.org"),
    "ipv4": (is_ipv4, "192.168.1.10"),
    "ipv6": (is_ipv6, "2001:db8::1"),
    "uri": (is_uri, "https://example.org/page"),
    "uri-reference": (is_uri_reference, "/page?x=1"),
    "uri-template": (is_uri_template, "/page{?x}"),
    "uuid": (
        lambda text: _UUID.fullmatch(text) is not None,
        "123e4567-e89b-12d3-a456-426614174000",
    ),
    "json-pointer": (lambda text: _POINTER.fullmatch(text) is not None, "/a/0"),
    "relative-json-pointer": (lambda text: _RELATIVE_POINTER.fullmatch(text) is not None, "1/a"),
    "regex": (is_pattern, "^[a-z]+$"),
}
