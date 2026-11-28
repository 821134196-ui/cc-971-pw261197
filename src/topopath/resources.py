"""Resource bookkeeping: reservations and the overlap dimensions.

Two routes are *network disjoint* when they do not share a router (other than
the endpoints) and do not share a virtual link.  They are *failure disjoint*
(risk disjoint) when they share no physical risk unit: a cable, a span above
cables, or -- for links with no cable annotation -- the link itself.  The
planner tracks the dimensions separately because a pair of routes can be
router-disjoint yet still die together when one cable is cut.

Reservations
------------
A route consumes capacity on every directed link it traverses.  Re-planning
a request preserves its own reservation for reuse and, more importantly,
never evicts reservations owned by other requests.  The transaction only
commits when a complete protected plan has been found; a failed replan
leaves the book exactly as it was.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Iterable

from .model import Link, Request, Topology

#: Prefix used when a link has no physical cable annotation: the link itself
#: becomes its own risk unit so risk-disjointness is never vacuously true.
SYNTHETIC_RISK_PREFIX = "link:"


def link_risk_units(topo: Topology, link: Link) -> set[str]:
    """Physical resources whose failure takes ``link`` down."""
    if link.cables:
        return set(link.cables)
    return {SYNTHETIC_RISK_PREFIX + link.id}


@dataclass
class Reservation:
    """Capacity held by one request along one virtual link (directed)."""

    request_id: str
    link_id: str
    amount: int
    direction: str  # "primary" | "secondary"

    def to_dict(self) -> dict:
        return {
            "request_id": self.request_id,
            "link_id": self.link_id,
            "amount": self.amount,
            "direction": self.direction,
        }


@dataclass
class Overlap:
    """Resources shared by two paths, dimension by dimension."""

    routers: set[str] = field(default_factory=set)
    links: set[str] = field(default_factory=set)
    cables: set[str] = field(default_factory=set)
    spans: set[str] = field(default_factory=set)

    def any(self) -> bool:
        return bool(self.routers or self.links or self.cables or self.spans)

    def as_blockers(self) -> dict[str, set[str]]:
        return {
            "router": self.routers,
            "link": self.links,
            "cable": self.cables,
            "span": self.spans,
        }

    def describe(self) -> str:
        parts = []
        for dim, ids in self.as_blockers().items():
            if ids:
                parts.append(f"{dim}: {', '.join(sorted(ids))}")
        return "; ".join(parts) or "none"

    def to_dict(self) -> dict:
        return {dim: sorted(ids) for dim, ids in self.as_blockers().items()}


class ReservationBook:
    """Tracks capacity reservations and answers availability questions."""

    def __init__(self, topo: Topology) -> None:
        self.topo = topo
        self._by_link: dict[str, list[Reservation]] = defaultdict(list)
        self._by_request: dict[str, list[Reservation]] = defaultdict(list)

    # -- mutation -------------------------------------------------------

    def reserve(self, request: Request, link: Link, direction: str) -> None:
        res = Reservation(
            request_id=request.id,
            link_id=link.id,
            amount=request.bandwidth,
            direction=direction,
        )
        self._by_link[link.id].append(res)
        self._by_request[request.id].append(res)

    def release_request(self, request_id: str) -> int:
        """Drop every reservation owned by ``request_id``.  Returns count."""
        reservations = self._by_request.pop(request_id, [])
        for res in reservations:
            try:
                self._by_link[res.link_id].remove(res)
            except ValueError:  # pragma: no cover - defensive
                pass
            if not self._by_link[res.link_id]:
                del self._by_link[res.link_id]
        return len(reservations)

    # -- queries --------------------------------------------------------

    def used(self, link_id: str) -> int:
        return sum(r.amount for r in self._by_link.get(link_id, ()))

    def used_excluding(self, link_id: str, exclude_request_id: str | None) -> int:
        """Capacity used by requests *other than* ``exclude_request_id``."""
        return sum(
            r.amount
            for r in self._by_link.get(link_id, ())
            if r.request_id != exclude_request_id
        )

    def free_for(
        self,
        link: Link,
        *,
        exclude_request_id: str | None = None,
        reuse_own: bool = True,
    ) -> int:
        """Free capacity visible to a request.

        With ``reuse_own`` the request's own existing reservation is not
        counted as used: a re-plan may keep the capacity it already holds.
        Reservations of every other request always count.
        """
        excluded = exclude_request_id if reuse_own else None
        return link.capacity - self.used_excluding(link.id, excluded)

    def holders(self, link_id: str) -> list[str]:
        return sorted({r.request_id for r in self._by_link.get(link_id, ())})

    def held_by(self, request_id: str) -> list[Reservation]:
        return list(self._by_request.get(request_id, ()))

    def reservations(self) -> list[Reservation]:
        return [r for rs in self._by_request.values() for r in rs]

    def summary(self) -> dict[str, dict[str, int]]:
        """``{request_id: {link_id: amount}}`` for reporting preserved traffic."""
        out: dict[str, dict[str, int]] = defaultdict(dict)
        for res in self.reservations():
            key = f"{res.direction}:{res.link_id}"
            out[res.request_id][key] = out[res.request_id].get(key, 0) + res.amount
        return {rid: dict(links) for rid, links in sorted(out.items())}


def path_resources(
    topo: Topology,
    link_ids: Iterable[str],
) -> dict[str, set[str]]:
    """Resource footprint of a path, split by dimension.

    Routers include both endpoints of every traversed link.  Cables and spans
    come from every cable carried by the traversed links; links with no cable
    annotation contribute a synthetic ``link:<id>`` risk unit so that
    failure-disjointness remains meaningful on unannotated topologies.
    """
    links = [topo.require_link(lid) for lid in link_ids]
    routers: set[str] = set()
    cable_ids: set[str] = set()
    span_ids: set[str] = set()
    for link in links:
        routers.add(link.src)
        routers.add(link.dst)
        if link.cables:
            cable_ids.update(link.cables)
            span_ids.update(topo.require_cable(cid).effective_span() for cid in link.cables)
        else:
            synthetic = SYNTHETIC_RISK_PREFIX + link.id
            cable_ids.add(synthetic)
            span_ids.add(synthetic)
    return {
        "routers": routers,
        "links": {l.id for l in links},
        "cables": cable_ids,
        "spans": span_ids,
    }


def overlap_between(
    topo: Topology,
    path_a: Iterable[str],
    path_b: Iterable[str],
) -> Overlap:
    ra = path_resources(topo, path_a)
    rb = path_resources(topo, path_b)
    return Overlap(
        routers=ra["routers"] & rb["routers"],
        links=ra["links"] & rb["links"],
        cables=ra["cables"] & rb["cables"],
        spans=ra["spans"] & rb["spans"],
    )
