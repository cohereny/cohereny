"""Whoever is asking, as the kernel sees them (kernel.identity.Caller).

`resolve_actor` provisions an unknown caller with the role its groups name, so
a test gets a real actor row by asking — the same path a first login takes.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import uuid4


@dataclass
class Caller:
    sub: str
    username: str
    groups: list[str] | None
    #: The `name` claim (CHY-281). Set, so a signature in GxP mode has a name
    #: to show; the tests of a missing claim set None.
    full_name: str | None = "It Person"
    #: The last sign-in (auth_time, amr, acr; CHY-280). None, as a token from
    #: the session's sign-in is no sign-in for a signature; the tests that sign
    #: set it after their signing request (tests/integration/_signing.py).
    authenticated_at: datetime | None = None
    authentication_methods: list[str] | None = None
    authentication_context: str | None = None


def caller(role: str) -> Caller:
    """A new caller in the chy-<role>s group, unique per call."""
    return Caller(sub=f"it-{role}-{uuid4().hex}", username=f"it {role}",
                  groups=[f"chy-{role}s"])
