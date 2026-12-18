"""Find personal data in text that is about to become public. Findings name the place, never the value."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import unquote

PRIVATE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("an email address", re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}")),
    ("a folder path from someone's computer", re.compile(r"\b[A-Za-z]:[\\/]+(?:Users|Documents and Settings)[\\/]|(?<![\w/.])/(?:home|Users)/[^/\s]+/", re.I)),
    ("an account name", re.compile(r"(?<![\w&#])[^\W\d]\w{2,}#\d{4}(?!\w)")),
    ("a link to someone's account page", re.compile(r"/(?:account|profile)s?/(?:view-profile/|poe2?/)*[^/\s\"'?#]{3,}", re.I)),
    ("a login token", re.compile(r"\bPOESESSID\b|\b(?:ghp|gho|ghs|github_pat|xox[abp]|sk)[-_][A-Za-z0-9_-]{16,}|\bBearer\s+[\w.-]{16,}|\beyJ[\w-]{10,}\.[\w-]{10,}\.", re.I)),
    ("an account or character hash", re.compile(r"\blast(?:Account|Character)Hash\s*=", re.I)),
)


# A build or guide code: compressed, so nothing in it is readable, and its random letters can look like a token by chance.
_ENCODED = re.compile(r"(?:[A-Z0-9]+:)?[A-Za-z0-9_\-+/]{200,}={0,2}")


def kinds_in(text: str) -> list[str]:
    """Which kinds of personal data a text holds."""
    if _ENCODED.fullmatch(text):
        return []
    plain = unquote(text) if "%" in text else text  # links write @ and # as %40 and %23
    return [kind for kind, pattern in PRIVATE_PATTERNS if pattern.search(text) or pattern.search(plain)]


def scan(value: Any, path: tuple[Any, ...] = ()) -> list[tuple[tuple[Any, ...], str]]:
    """(place, kind) for every string inside nested dicts and lists, keys included."""
    if isinstance(value, str):
        return [(path, kind) for kind in kinds_in(value)]
    if isinstance(value, dict):
        out: list[tuple[tuple[Any, ...], str]] = []
        for k, v in value.items():
            in_key = kinds_in(str(k))
            out += [(path, kind) for kind in in_key] + scan(v, (*path, "(name hidden)" if in_key else k))
        return out
    if isinstance(value, (list, tuple)):
        return [hit for i, v in enumerate(value) for hit in scan(v, (*path, i))]
    return []
