"""Typed errors raised by the planner.

Every routing failure is expressed as a :class:`RoutingFailure` so callers can
see *which* constraint family blocked the request and, for each candidate
route or candidate pair, how it was blocked.  ``kind`` is stable enough to
assert on in tests.
"""

from __future__ import annotations

import enum


class FailureKind(str, enum.Enum):
    """Why a request could not be given a protected plan."""

    ENDPOINT_UNREACHABLE = "endpoint-unreachable"
    """Source and destination are disconnected even with other constraints relaxed."""

    NETWORK_DISJOINT = "network-disjoint"
    """No pair of candidate paths is router- and virtual-link-disjoint."""

    RISK_DISJOINT = "risk-disjoint"
    """No pair is disjoint at the physical cable/span level; one cut kills both."""

    CAPACITY = "capacity"
    """A diverse path or pair exists on paper but cannot carry the bandwidth."""

    PROTECTION = "protection"
    """Only one usable path exists; no standby of any kind can be formed."""

    JOINT = "joint-constraints"
    """Two constraint groups are each satisfiable alone, never together."""

    MAINTENANCE = "maintenance-restrictions"
    """Maintenance exclusions sever every otherwise-usable protected pair."""


class RoutingFailure(Exception):
    """Structured routing failure.

    Parameters
    ----------
    kind:
        Which constraint layer rejected the request.
    message:
        Human readable one-liner.
    details:
        JSON-serialisable diagnosis: probes, blocked candidate pairs, the
        capacity deficiencies or maintenance hits that bind, and a snapshot of
        reservations proving the failed operation changed no state.
    """

    def __init__(
        self,
        kind: FailureKind,
        message: str,
        *,
        details: dict | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.details = details or {}

    def to_dict(self) -> dict:
        return {
            "kind": self.kind.value,
            "message": self.message,
            "details": self.details,
        }

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"[{self.kind.value}] {self.message}"
