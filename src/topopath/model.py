"""Topology model: routers, links and the physical cables beneath them.

A *virtual* link is what the routing problem sees: an adjacency between two
routers.  Multiple virtual links may ride on one *physical cable* (a span,
duct or conduit).  Two links that look disjoint at the router level can
therefore fail together when the shared cable is cut, which is exactly the
distinction the planner has to make explicit.

Resource identifiers
--------------------
* routers: ``R1``, ``R2`` ...
* virtual links: ``L1``, ``L2`` ... (directed point-to-point adjacencies)
* cables: ``C1``, ``C2`` ... (one or more cable segments forming a span)
* spans: ``S1``, ``S2`` ... (an optional grouping above cables; defaults to one
  span per cable)
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable


@dataclass(frozen=True)
class Cable:
    """A physical cable that carries one or more virtual links."""

    id: str
    span: str | None = None
    # Free-form provenance: "aerial", "trench", "submarine", ...
    medium: str | None = None
    note: str = ""

    def effective_span(self) -> str:
        return self.span or self.id


@dataclass(frozen=True)
class Link:
    """A directed virtual link between two routers."""

    id: str
    src: str
    dst: str
    capacity: int
    cost: float = 1.0
    cables: tuple[str, ...] = ()
    note: str = ""

    def endpoints(self) -> frozenset[str]:
        return frozenset((self.src, self.dst))

    def is_bidirectional_peer(self, other: "Link") -> bool:
        return {self.src, self.dst} == {other.src, other.dst}


@dataclass
class Restriction:
    """A customer/ops-imposed constraint applied during re-planning."""

    kind: str  # "exclude-router" | "exclude-link" | "exclude-cable"
    target: str
    reason: str = ""


@dataclass
class Request:
    """A primary + secondary routing request."""

    id: str
    src: str
    dst: str
    bandwidth: int = 1
    mode: str = "risks"  # "network" (router-disjoint) | "risks" (physical-failure-disjoint)
    restrictions: list[Restriction] = field(default_factory=list)

    def describe(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "src": self.src,
            "dst": self.dst,
            "bandwidth": self.bandwidth,
            "mode": self.mode,
            "restrictions": [
                {"kind": r.kind, "target": r.target, "reason": r.reason}
                for r in self.restrictions
            ],
        }


class Topology:
    """A mutable-in-name-only topology: nodes, virtual links and cables."""

    def __init__(self, name: str = "topology") -> None:
        self.name = name
        self.routers: dict[str, dict[str, Any]] = {}
        self.links: dict[str, Link] = {}
        self.cables: dict[str, Cable] = {}
        # Link ids incident to each router, kept sorted for determinism.
        self._adj: dict[str, list[str]] = defaultdict(list)
        # Cables ids touched by a link are validated on insert.
        self._link_of_cable: dict[str, set[str]] = defaultdict(set)

    # -- construction ---------------------------------------------------

    def add_router(self, router_id: str, note: str = "") -> None:
        if router_id in self.routers:
            raise ValueError(f"duplicate router {router_id!r}")
        self.routers[router_id] = {"id": router_id, "note": note}

    def add_cable(self, cable_id: str, span: str | None = None, medium: str | None = None, note: str = "") -> Cable:
        if cable_id in self.cables:
            raise ValueError(f"duplicate cable {cable_id!r}")
        cable = Cable(id=cable_id, span=span or cable_id, medium=medium, note=note)
        self.cables[cable_id] = cable
        return cable

    def add_link(
        self,
        link_id: str,
        src: str,
        dst: str,
        capacity: int,
        *,
        cost: float = 1.0,
        cables: Iterable[str] = (),
        note: str = "",
    ) -> Link:
        if link_id in self.links:
            raise ValueError(f"duplicate link {link_id!r}")
        for router in (src, dst):
            if router not in self.routers:
                raise ValueError(f"link {link_id!r} references unknown router {router!r}")
        cable_ids = tuple(cables)
        for cid in cable_ids:
            if cid not in self.cables:
                raise ValueError(f"link {link_id!r} references unknown cable {cid!r}")
        link = Link(
            id=link_id,
            src=src,
            dst=dst,
            capacity=int(capacity),
            cost=float(cost),
            cables=cable_ids,
            note=note,
        )
        self.links[link_id] = link
        self._adj[src].append(link_id)
        self._adj[dst].append(link_id)
        for cid in cable_ids:
            self._link_of_cable[cid].add(link_id)
        return link

    def add_bidirectional_link(self, link_id: str, a: str, b: str, capacity: int, **kwargs: Any) -> tuple[Link, Link]:
        """Convenience helper: add ``a``-to-``b`` and the reverse link.

        The reverse link gets id ``<link_id>-R`` unless the caller passes
        ``reverse_id``.  Both directions share the same cable list unless
        ``reverse_cables`` overrides it (useful to model asymmetric cable use).
        """
        reverse_id = kwargs.pop("reverse_id", f"{link_id}-R")
        reverse_cables = kwargs.pop("reverse_cables", kwargs.get("cables", ()))
        reverse_cost = kwargs.pop("reverse_cost", None)
        kwargs.setdefault("cables", ())
        fwd = self.add_link(link_id, a, b, capacity, **kwargs)
        kwargs["cables"] = reverse_cables
        if reverse_cost is not None:
            kwargs["cost"] = reverse_cost
        rev = self.add_link(reverse_id, b, a, capacity, **kwargs)
        return fwd, rev

    # -- queries --------------------------------------------------------

    def require_router(self, router_id: str) -> None:
        if router_id not in self.routers:
            raise KeyError(f"unknown router {router_id!r}")

    def require_link(self, link_id: str) -> Link:
        try:
            return self.links[link_id]
        except KeyError:
            raise KeyError(f"unknown link {link_id!r}") from None

    def require_cable(self, cable_id: str) -> Cable:
        try:
            return self.cables[cable_id]
        except KeyError:
            raise KeyError(f"unknown cable {cable_id!r}") from None

    def out_links(self, router_id: str) -> list[Link]:
        """All directed links incident to ``router_id`` (in or out)."""
        return [self.links[lid] for lid in self._adj.get(router_id, [])]

    def links_of_cable(self, cable_id: str) -> list[Link]:
        return [
            self.links[lid]
            for lid in sorted(self._link_of_cable.get(cable_id, ()))
            if lid in self.links
        ]

    def cables_on_link(self, link: Link) -> list[Cable]:
        return [self.cables[cid] for cid in link.cables]

    def link_sets_of_cable(self, cable_id: str) -> set[str]:
        return set(self._link_of_cable.get(cable_id, ()))

    # -- serialisation --------------------------------------------------

    @classmethod
    def from_dict(cls, data: dict[str, Any], name: str | None = None) -> "Topology":
        topo = cls(name or data.get("name", "topology"))
        for router in data.get("routers", []):
            if isinstance(router, str):
                topo.add_router(router)
            else:
                topo.add_router(router["id"], note=router.get("note", ""))
        for cable in data.get("cables", []):
            if isinstance(cable, str):
                topo.add_cable(cable)
            else:
                topo.add_cable(
                    cable["id"],
                    span=cable.get("span"),
                    medium=cable.get("medium"),
                    note=cable.get("note", ""),
                )
        for link in data.get("links", []):
            cables = link.get("cables", [])
            if isinstance(cables, str):
                cables = [cables]
            topo.add_link(
                link["id"],
                link["src"],
                link["dst"],
                link.get("capacity", link.get("bandwidth", 1)),
                cost=link.get("cost", 1.0),
                cables=cables,
                note=link.get("note", ""),
            )
        return topo

    @classmethod
    def from_json(cls, path: str | Path, name: str | None = None) -> "Topology":
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return cls.from_dict(data, name=name)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "routers": [{"id": r["id"], "note": r["note"]} for r in self.routers.values()],
            "cables": [
                {"id": c.id, "span": c.span, "medium": c.medium, "note": c.note}
                for c in self.cables.values()
            ],
            "links": [
                {
                    "id": l.id,
                    "src": l.src,
                    "dst": l.dst,
                    "capacity": l.capacity,
                    "cost": l.cost,
                    "cables": list(l.cables),
                    "note": l.note,
                }
                for l in self.links.values()
            ],
        }

    def to_json(self, path: str | Path) -> None:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(self.to_dict(), fh, indent=2, sort_keys=False)
            fh.write("\n")


def apply_restrictions(
    topo: Topology,
    restrictions: Iterable[Restriction],
) -> tuple[set[str], set[str], set[str]]:
    """Translate restrictions into blocked router / link / cable sets.

    Unknown targets are a hard error: a typo in a maintenance window should
    not silently degrade protection.
    """
    routers: set[str] = set()
    links: set[str] = set()
    cables: set[str] = set()
    for r in restrictions:
        if r.kind == "exclude-router":
            topo.require_router(r.target)
            routers.add(r.target)
        elif r.kind == "exclude-link":
            topo.require_link(r.target)
            links.add(r.target)
        elif r.kind == "exclude-cable":
            topo.require_cable(r.target)
            cables.add(r.target)
        else:
            raise ValueError(f"unknown restriction kind {r.kind!r}")
    return routers, links, cables
