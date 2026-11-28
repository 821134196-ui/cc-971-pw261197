"""Protected path planning over a virtual topology.

The planner computes an *active/primary* and a *standby/secondary* route for a
request and then holds capacity reservations for both.  Protection can be
required at two different levels:

``mode="network"``
    The two routes may not share a router (other than the endpoints) and may
    not share a virtual link.  This is the classic *router/interface-diverse*
    guarantee.

``mode="risks"``
    The two routes may additionally not share a physical cable or span.  Two
    links that look disjoint in the virtual graph can ride the same cable, in
    which case ``network`` accepts the pair while ``risks`` rejects it.

Both guarantees are always reported on a plan, so the weaker one is visible
even when it was all that was requested.

The search enumerates the K cheapest capacity-feasible loopless paths with
Yen's algorithm, then selects the cheapest pair satisfying the requested
disjointness.  Small networks make this exhaustive check cheap and makes the
trade-off between a cheap shared-cable pair and a longer true-detour pair
explicit.

Failures are classified by the constraint group that actually binds: endpoint
reachability, maintenance exclusions, capacity, network disjointness, physical
risk disjointness, or an interlocking combination.  See :func:`Planner._diagnose`.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass, replace
from typing import Callable, Sequence

from .errors import FailureKind, RoutingFailure
from .model import Link, Request, Restriction, Topology, apply_restrictions
from .resources import (
    SYNTHETIC_RISK_PREFIX,
    ReservationBook,
    overlap_between,
)

#: Sentinel for "leave the current value unchanged".
_UNSET = object()


@dataclass(frozen=True)
class Path:
    """A loopless path through the virtual topology."""

    nodes: tuple[str, ...]
    link_ids: tuple[str, ...]
    cost: float

    @property
    def src(self) -> str:
        return self.nodes[0]

    @property
    def dst(self) -> str:
        return self.nodes[-1]

    @property
    def hops(self) -> int:
        return len(self.link_ids)

    def path_key(self) -> tuple[float, tuple[str, ...]]:
        return (round(self.cost, 9), self.link_ids)


@dataclass
class Plan:
    """A committed protected plan."""

    request_id: str
    request: dict
    mode: str
    primary: Path
    secondary: Path
    network_disjoint: bool
    risk_disjoint: bool
    shared_cables: list[str]
    shared_spans: list[str]
    total_cost: float
    path_details: dict[str, dict]
    preserved: dict

    def as_dict(self) -> dict:
        return {
            "request": self.request,
            "mode": self.mode,
            "primary": self.path_details["primary"],
            "secondary": self.path_details["secondary"],
            "disjointness": {
                "network": self.network_disjoint,
                "risk": self.risk_disjoint,
            },
            "shared_physical_resources": {
                "cables": self.shared_cables,
                "spans": self.shared_spans,
            },
            "warnings": self._warnings(),
            "total_cost": round(self.total_cost, 6),
            "preserved": self.preserved,
        }

    def _warnings(self) -> list[str]:
        warnings: list[str] = []
        if self.mode == "network" and not self.risk_disjoint:
            extra = []
            if self.shared_cables:
                extra.append("cables " + ", ".join(self.shared_cables))
            if self.shared_spans:
                extra.append("spans " + ", ".join(self.shared_spans))
            detail = "; ".join(extra)
            warnings.append(
                "network-diverse only: the pair shares physical risk resources"
                + (f" ({detail})" if detail else "")
                + "; a single cable cut can take down both routes"
            )
        return warnings


@dataclass
class BatchReport:
    """Outcome of :meth:`Planner.replan_all`, one entry per attempted request."""

    results: list[dict]

    @property
    def failed(self) -> list[dict]:
        return [r for r in self.results if r["status"] == "failed"]

    @property
    def replanned(self) -> list[dict]:
        return [r for r in self.results if r["status"] == "replanned"]

    @property
    def ok(self) -> bool:
        return not self.failed

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "replanned": [r["request_id"] for r in self.replanned],
            "failed": [r["request_id"] for r in self.failed],
            "results": self.results,
        }


class Planner:
    """Stateful planner holding the reservation book and committed plans."""

    def __init__(self, topo: Topology, *, book: ReservationBook | None = None) -> None:
        self.topo = topo
        self.book = book or ReservationBook(topo)
        self.plans: dict[str, Plan] = {}
        self.requests: dict[str, Request] = {}

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def plan(
        self,
        request: Request,
        *,
        k: int = 24,
    ) -> Plan:
        """Plan a new request, reserving capacity for both routes.

        Raises :class:`RoutingFailure` with a structured diagnosis if no
        protected plan exists; the reservation book is left untouched.
        """
        if request.mode not in ("network", "risks"):
            raise ValueError(f"mode must be 'network' or 'risks', got {request.mode!r}")
        if request.id in self.plans:
            raise ValueError(
                f"request {request.id!r} is already planned; use replan() to re-route it"
            )
        try:
            return self._plan_internal(request, k=k)
        except RoutingFailure as failure:
            failure.details.setdefault("state_unchanged", True)
            failure.details.setdefault("reservations", self.book.summary())
            raise

    def replan(
        self,
        request_id: str,
        *,
        restrictions: Sequence[Restriction] | None | object = _UNSET,
        bandwidth: int | None = None,
        k: int = 24,
    ) -> Plan:
        """Re-plan an existing request, preserving everyone else's reservations.

        ``restrictions`` replaces the request's restriction list; pass ``[]``
        after a repair window closes.  Pass ``None``/omit to keep the current
        restrictions.  The request's own held capacity is reusable during the
        search, so a re-route is not artificially blocked by its prior booking.

        The operation is atomic: a failed re-plan leaves both the reservations
        and the previously committed plan exactly as they were.
        """
        if request_id not in self.plans:
            raise KeyError(f"unknown request {request_id!r}")
        old = self.requests[request_id]
        new_restrictions = (
            old.restrictions if restrictions is _UNSET or restrictions is None else list(restrictions)
        )
        new_request = replace(
            old,
            restrictions=new_restrictions,
            bandwidth=old.bandwidth if bandwidth is None else int(bandwidth),
        )
        if new_request.mode not in ("network", "risks"):
            raise ValueError(f"mode must be 'network' or 'risks', got {new_request.mode!r}")
        try:
            return self._plan_internal(new_request, k=k, replacing=True)
        except RoutingFailure as failure:
            failure.details.setdefault("state_unchanged", True)
            failure.details.setdefault("reservations", self.book.summary())
            raise

    def replan_all(
        self,
        request_ids: Sequence[str],
        *,
        restrictions: Sequence[Restriction] | None = None,
        k: int = 24,
    ) -> "BatchReport":
        """Re-plan several requests, each transactionally.

        Requests are re-planned one at a time in the order given.  A failure
        for one request is recorded in the report and leaves that request's
        previous plan and reservations untouched; the remaining requests are
        still attempted.  Requests *not* listed keep their reservations, and
        listed requests keep the capacity they already hold available to
        themselves during the search -- already-reserved traffic is never
        reclaimed to make room for another request.
        """
        results: list[dict] = []
        for request_id in request_ids:
            if request_id not in self.plans:
                raise KeyError(f"unknown request {request_id!r}")
            try:
                plan = self.replan(request_id, restrictions=restrictions, k=k)
            except RoutingFailure as failure:
                results.append(
                    {
                        "request_id": request_id,
                        "status": "failed",
                        "failure": failure.to_dict(),
                    }
                )
            else:
                results.append(
                    {
                        "request_id": request_id,
                        "status": "replanned",
                        "plan": plan.as_dict(),
                    }
                )
        return BatchReport(results)

    # ------------------------------------------------------------------
    # Reporting
    # ------------------------------------------------------------------

    def network_report(self) -> dict:
        """Snapshot of every committed plan and every held reservation."""
        return {
            "topology": self.topo.name,
            "requests": {rid: plan.as_dict() for rid, plan in self.plans.items()},
            "reservations": self.book.summary(),
            "capacity": {
                link.id: {
                    "capacity": link.capacity,
                    "used": self.book.used(link.id),
                    "free": link.capacity - self.book.used(link.id),
                    "holders": self.book.holders(link.id),
                }
                for link in self.topo.links.values()
            },
        }

    # ------------------------------------------------------------------
    # Planning transaction
    # ------------------------------------------------------------------

    def _plan_internal(self, request: Request, *, k: int, replacing: bool = False) -> Plan:
        endpoints = {request.src, request.dst}
        candidates = self._enumerate(
            request, ignore_capacity=False, ignore_restrictions=False, limit=k
        )
        pair = self._choose_pair(request.mode, candidates, endpoints)
        if pair is None:
            raise self._diagnose(request, candidates)

        primary, secondary = pair
        details = {
            "primary": self._path_report(request, primary),
            "secondary": self._path_report(request, secondary),
            "candidates": [
                self._path_report(request, p, index=i) for i, p in enumerate(candidates)
            ],
        }
        net_disjoint, risk_disjoint, shared = self._assess_pair(request, primary, secondary)

        other_before = self._other_reservations(request.id)
        own_before = self.book.held_by(request.id)
        own_before_keys = {(r.direction, r.link_id) for r in own_before}

        # Commit.  Only this request's own bookings are touched; nobody else's
        # reservation is released, so already-carried traffic is preserved.
        self.book.release_request(request.id)
        for link_id in primary.link_ids:
            self.book.reserve(request, self.topo.require_link(link_id), "primary")
        for link_id in secondary.link_ids:
            self.book.reserve(request, self.topo.require_link(link_id), "secondary")

        own_after_keys = {
            (r.direction, r.link_id) for r in self.book.held_by(request.id)
        }
        other_after = self._other_reservations(request.id)
        preserved = {
            "other_requests": other_before,
            "unchanged": other_before == other_after,
            "reused_own_links": sorted(
                f"{d}:{lid}" for d, lid in (own_before_keys & own_after_keys)
            ),
            "released_own_links": sorted(
                f"{d}:{lid}" for d, lid in (own_before_keys - own_after_keys)
            ),
            "newly_reserved_links": sorted(
                f"{d}:{lid}" for d, lid in (own_after_keys - own_before_keys)
            ),
            "replaced_previous_plan": replacing,
        }

        plan = Plan(
            request_id=request.id,
            request=request.describe(),
            mode=request.mode,
            primary=primary,
            secondary=secondary,
            network_disjoint=net_disjoint,
            risk_disjoint=risk_disjoint,
            shared_cables=shared["cables"],
            shared_spans=shared["spans"],
            total_cost=round(primary.cost + secondary.cost, 9),
            path_details=details,
            preserved=preserved,
        )
        self.requests[request.id] = request
        self.plans[request.id] = plan
        return plan

    def _other_reservations(self, exclude_request_id: str) -> dict[str, dict[str, int]]:
        return {
            rid: links
            for rid, links in self.book.summary().items()
            if rid != exclude_request_id
        }

    # ------------------------------------------------------------------
    # Pair assessment
    # ------------------------------------------------------------------

    def _assess_pair(
        self, request: Request, primary: Path, secondary: Path
    ) -> tuple[bool, bool, dict[str, list[str]]]:
        endpoints = {request.src, request.dst}
        ov = overlap_between(self.topo, primary.link_ids, secondary.link_ids)
        router_overlap = ov.routers - endpoints
        net_disjoint = not router_overlap and not ov.links
        risk_units = ov.cables | ov.spans
        risk_disjoint = not router_overlap and not risk_units
        physical_cables = sorted(c for c in ov.cables if not c.startswith(SYNTHETIC_RISK_PREFIX))
        shared_spans = {
            self.topo.require_cable(c).effective_span()
            for c in physical_cables
            if c in self.topo.cables
        }
        return net_disjoint, risk_disjoint, {
            "cables": physical_cables,
            "spans": sorted(shared_spans),
        }

    def _pair_conflicts(
        self, mode: str, a: Path, b: Path, endpoints: set[str]
    ) -> dict[str, set[str]]:
        ov = overlap_between(self.topo, a.link_ids, b.link_ids)
        router_overlap = ov.routers - endpoints
        if mode == "network":
            conflicts = {"router": router_overlap, "link": ov.links}
        else:
            conflicts = {
                "router": router_overlap,
                "link": ov.links,
                "cable": ov.cables,
                "span": ov.spans,
            }
        return {dim: ids for dim, ids in conflicts.items() if ids}

    def _choose_pair(
        self, mode: str, candidates: Sequence[Path], endpoints: set[str]
    ) -> tuple[Path, Path] | None:
        best: tuple[tuple, Path, Path] | None = None
        for i in range(len(candidates)):
            for j in range(i + 1, len(candidates)):
                a, b = candidates[i], candidates[j]
                if self._pair_conflicts(mode, a, b, endpoints):
                    continue
                primary, secondary = (a, b) if a.path_key() <= b.path_key() else (b, a)
                key = (
                    round(primary.cost + secondary.cost, 9),
                    primary.path_key(),
                    secondary.path_key(),
                )
                if best is None or key < best[0]:
                    best = (key, primary, secondary)
        if best is None:
            return None
        return best[1], best[2]

    def _closest_pairs(
        self,
        mode: str,
        candidates: Sequence[Path],
        endpoints: set[str],
        *,
        limit: int = 6,
    ) -> list[dict]:
        entries: list[tuple[tuple, int, int, dict[str, set[str]]]] = []
        for i in range(len(candidates)):
            for j in range(i + 1, len(candidates)):
                conflicts = self._pair_conflicts(mode, candidates[i], candidates[j], endpoints)
                if not conflicts:
                    continue
                weight = sum(len(ids) for ids in conflicts.values())
                key = (
                    weight,
                    round(candidates[i].cost + candidates[j].cost, 9),
                    i,
                    j,
                )
                entries.append((key, i, j, conflicts))
        entries.sort(key=lambda e: e[0])
        out = []
        for _, i, j, conflicts in entries[:limit]:
            out.append(
                {
                    "a": {"index": i, "links": list(candidates[i].link_ids)},
                    "b": {"index": j, "links": list(candidates[j].link_ids)},
                    "conflicts": {dim: sorted(ids) for dim, ids in conflicts.items()},
                    "conflict_resource_count": sum(len(ids) for ids in conflicts.values()),
                }
            )
        return out

    # ------------------------------------------------------------------
    # Graph search
    # ------------------------------------------------------------------

    def _blocked_by_restrictions(
        self, request: Request, *, ignore_restrictions: bool
    ) -> tuple[set[str], set[str], set[str]]:
        if ignore_restrictions:
            return set(), set(), set()
        routers, links, cables = apply_restrictions(self.topo, request.restrictions)
        blocked_links = set(links)
        for cable_id in cables:
            blocked_links.update(link.id for link in self.topo.links_of_cable(cable_id))
        return routers, blocked_links, cables

    def _make_adjacency(
        self,
        request: Request,
        *,
        ignore_capacity: bool,
        blocked_routers: set[str],
        blocked_links: set[str],
        banned_links: frozenset[str] = frozenset(),
        banned_routers: frozenset[str] = frozenset(),
    ) -> dict[str, list[tuple[Link, int]]]:
        skip_routers = blocked_routers | set(banned_routers)
        skip_links = blocked_links | set(banned_links)
        adjacency: dict[str, list[tuple[Link, int]]] = {}
        for router_id in self.topo.routers:
            if router_id in skip_routers:
                continue
            entries: list[tuple[Link, int]] = []
            for link in self.topo.out_links(router_id):
                if link.src != router_id:
                    continue
                if link.id in skip_links or link.dst in skip_routers:
                    continue
                free = self.book.free_for(
                    link, exclude_request_id=request.id, reuse_own=True
                )
                if not ignore_capacity and free < request.bandwidth:
                    continue
                entries.append((link, free))
            entries.sort(key=lambda entry: (round(entry[0].cost, 9), entry[0].dst, entry[0].id))
            adjacency[router_id] = entries
        return adjacency

    def _dijkstra(
        self,
        adjacency: dict[str, list[tuple[Link, int]]],
        src: str,
        dst: str,
    ) -> Path | None:
        if src == dst:
            return Path(nodes=(src,), link_ids=(), cost=0.0)
        best: dict[str, tuple[float, tuple[str, ...]]] = {src: (0.0, ())}
        heap: list[tuple[float, tuple[str, ...], str]] = [(0.0, (), src)]
        while heap:
            cost, link_ids, node = heapq.heappop(heap)
            if best.get(node) != (cost, link_ids):
                continue
            if node == dst:
                return Path(
                    nodes=self._nodes_for(src, link_ids),
                    link_ids=link_ids,
                    cost=cost,
                )
            for link, _free in adjacency.get(node, ()):
                next_cost = round(cost + link.cost, 9)
                next_links = link_ids + (link.id,)
                current = best.get(link.dst)
                if current is not None and (next_cost, next_links) >= current:
                    continue
                best[link.dst] = (next_cost, next_links)
                heapq.heappush(heap, (next_cost, next_links, link.dst))
        return None

    def _nodes_for(self, src: str, link_ids: Sequence[str]) -> tuple[str, ...]:
        nodes = [src]
        for link_id in link_ids:
            nodes.append(self.topo.require_link(link_id).dst)
        return tuple(nodes)

    def _yen(
        self,
        make_adjacency: Callable[[frozenset[str], frozenset[str]], dict[str, list[tuple[Link, int]]]],
        src: str,
        dst: str,
        limit: int,
    ) -> list[Path]:
        first = self._dijkstra(make_adjacency(frozenset(), frozenset()), src, dst)
        if first is None:
            return []
        results: list[Path] = [first]
        accepted_keys = {first.link_ids}
        candidates: dict[tuple[str, ...], Path] = {}
        while len(results) < limit:
            previous = results[-1]
            for i in range(len(previous.link_ids)):
                spur_node = previous.nodes[i]
                root_nodes = previous.nodes[: i + 1]
                root_links = previous.link_ids[:i]
                banned_links: set[str] = set()
                for path in results:
                    if path.nodes[: i + 1] == root_nodes and i < len(path.link_ids):
                        banned_links.add(path.link_ids[i])
                adjacency = make_adjacency(
                    frozenset(banned_links),
                    frozenset(set(root_nodes) - {spur_node}),
                )
                spur_path = self._dijkstra(adjacency, spur_node, dst)
                if spur_path is None:
                    continue
                link_ids = root_links + spur_path.link_ids
                if not link_ids or link_ids in accepted_keys:
                    continue
                nodes = root_nodes + spur_path.nodes[1:]
                cost = round(
                    sum(self.topo.require_link(lid).cost for lid in link_ids), 9
                )
                path = Path(nodes=nodes, link_ids=link_ids, cost=cost)
                existing = candidates.get(link_ids)
                if existing is None or path.cost < existing.cost:
                    candidates[link_ids] = path
            if not candidates:
                break
            next_key = min(candidates, key=lambda key: (candidates[key].cost, key))
            next_path = candidates.pop(next_key)
            results.append(next_path)
            accepted_keys.add(next_path.link_ids)
        return results

    def _enumerate(
        self,
        request: Request,
        *,
        ignore_capacity: bool,
        ignore_restrictions: bool,
        limit: int,
    ) -> list[Path]:
        blocked_routers, blocked_links, _cables = self._blocked_by_restrictions(
            request, ignore_restrictions=ignore_restrictions
        )

        def make_adjacency(
            banned_links: frozenset[str], banned_routers: frozenset[str]
        ) -> dict[str, list[tuple[Link, int]]]:
            return self._make_adjacency(
                request,
                ignore_capacity=ignore_capacity,
                blocked_routers=blocked_routers,
                blocked_links=blocked_links,
                banned_links=banned_links,
                banned_routers=banned_routers,
            )

        return self._yen(make_adjacency, request.src, request.dst, limit)

    # ------------------------------------------------------------------
    # Diagnostics
    # ------------------------------------------------------------------

    def _path_report(
        self, request: Request, path: Path, *, index: int | None = None
    ) -> dict:
        physical_cables: set[str] = set()
        unlabeled_links: list[str] = []
        for link_id in path.link_ids:
            link = self.topo.require_link(link_id)
            if link.cables:
                physical_cables.update(link.cables)
            else:
                unlabeled_links.append(link.id)
        spans = sorted(
            {self.topo.require_cable(c).effective_span() for c in physical_cables}
        )
        free_by_link = {
            link_id: self.book.free_for(
                self.topo.require_link(link_id),
                exclude_request_id=request.id,
                reuse_own=True,
            )
            for link_id in path.link_ids
        }
        report = {
            "links": list(path.link_ids),
            "nodes": list(path.nodes),
            "hops": path.hops,
            "cost": round(path.cost, 6),
            "cables": sorted(physical_cables),
            "spans": spans,
            "unlabeled_links": unlabeled_links,
            "bottleneck_free": min(free_by_link.values()) if free_by_link else None,
        }
        if index is not None:
            report["index"] = index
        return report

    def _insufficient_capacity(self, request: Request, paths: Sequence[Path], *, limit: int = 8) -> list[dict]:
        entries = []
        for path in list(paths)[:limit]:
            deficiencies = []
            for link_id in path.link_ids:
                link = self.topo.require_link(link_id)
                free = self.book.free_for(
                    link, exclude_request_id=request.id, reuse_own=True
                )
                if free < request.bandwidth:
                    deficiencies.append(
                        {
                            "link": link_id,
                            "free": free,
                            "required": request.bandwidth,
                            "holders": self.book.holders(link_id),
                        }
                    )
            if deficiencies:
                entries.append(
                    {
                        "links": list(path.link_ids),
                        "insufficient": deficiencies,
                    }
                )
        return entries

    def _restriction_hits(
        self, request: Request, paths: Sequence[Path], *, limit: int = 8
    ) -> dict:
        """Which maintenance exclusions actually block the given paths."""
        hits: list[dict] = []
        for restriction in request.restrictions:
            matched: list[str] = []
            for path in list(paths)[:limit]:
                if restriction.kind == "exclude-router":
                    if restriction.target in path.nodes:
                        matched.append(f"route {list(path.link_ids)}")
                elif restriction.kind == "exclude-link":
                    if restriction.target in path.link_ids:
                        matched.append(restriction.target)
                elif restriction.kind == "exclude-cable":
                    for link_id in path.link_ids:
                        if restriction.target in self.topo.require_link(link_id).cables:
                            matched.append(f"{restriction.target} via {link_id}")
            if matched:
                hits.append(
                    {
                        "restriction": {
                            "kind": restriction.kind,
                            "target": restriction.target,
                            "reason": restriction.reason,
                        },
                        "matched": matched,
                    }
                )
        blocked_links: set[str] = set()
        for restriction in request.restrictions:
            if restriction.kind == "exclude-link":
                blocked_links.add(restriction.target)
            elif restriction.kind == "exclude-cable" and restriction.target in self.topo.cables:
                blocked_links.update(
                    link.id for link in self.topo.links_of_cable(restriction.target)
                )
        return {
            "hits": hits,
            "blocked_links": sorted(blocked_links),
            "blocked_routers": sorted(
                r.target for r in request.restrictions if r.kind == "exclude-router"
            ),
        }

    def _pair_summary(self, pair: tuple[Path, Path]) -> dict:
        return {
            "a": {"links": list(pair[0].link_ids), "cost": round(pair[0].cost, 6)},
            "b": {"links": list(pair[1].link_ids), "cost": round(pair[1].cost, 6)},
            "total_cost": round(pair[0].cost + pair[1].cost, 6),
        }

    def _diagnose(self, request: Request, candidates: Sequence[Path]) -> RoutingFailure:
        endpoints = {request.src, request.dst}
        cap_relaxed = self._enumerate(
            request, ignore_capacity=True, ignore_restrictions=False, limit=24
        )
        restrictions_relaxed = self._enumerate(
            request, ignore_capacity=False, ignore_restrictions=True, limit=24
        )
        pair_cap_relaxed = self._choose_pair(request.mode, cap_relaxed, endpoints)
        pair_restr_relaxed = self._choose_pair(request.mode, restrictions_relaxed, endpoints)

        details: dict = {
            "request": request.describe(),
            "mode": request.mode,
            "reservations": self.book.summary(),
            "probes": {
                "candidates_with_current_constraints": len(candidates),
                "paths_ignoring_capacity": len(cap_relaxed),
                "paths_ignoring_restrictions": len(restrictions_relaxed),
                "disjoint_pair_ignoring_capacity": pair_cap_relaxed is not None,
                "disjoint_pair_ignoring_restrictions": pair_restr_relaxed is not None,
            },
            "candidate_paths": [
                self._path_report(request, path, index=i)
                for i, path in enumerate(candidates[:12])
            ],
        }

        if not candidates:
            if restrictions_relaxed and cap_relaxed:
                kind = FailureKind.JOINT
                message = (
                    "capacity and maintenance exclusions are each survivable alone, "
                    "but no path satisfies both at once"
                )
                details["blocking_constraint"] = "capacity + maintenance exclusions jointly"
                details["restriction_hits"] = self._restriction_hits(request, restrictions_relaxed)
                details["insufficient_capacity"] = self._insufficient_capacity(request, cap_relaxed)
            elif restrictions_relaxed:
                kind = FailureKind.MAINTENANCE
                message = (
                    "maintenance exclusions remove every capacity-feasible route; "
                    "the blocking restrictions are listed under restriction_hits"
                )
                details["blocking_constraint"] = "maintenance restrictions"
                details["restriction_hits"] = self._restriction_hits(request, restrictions_relaxed)
            elif cap_relaxed:
                kind = FailureKind.CAPACITY
                message = (
                    f"no route can carry {request.bandwidth} unit(s) of bandwidth on every hop"
                )
                details["blocking_constraint"] = "link capacity / existing reservations"
                details["insufficient_capacity"] = self._insufficient_capacity(request, cap_relaxed)
            else:
                kind = FailureKind.ENDPOINT_UNREACHABLE
                message = (
                    "source and destination are disconnected even with capacity and "
                    "maintenance restrictions relaxed"
                )
                details["blocking_constraint"] = "topology connectivity"
            return RoutingFailure(kind, message, details=details)

        # Candidates exist but their disjointness cannot be satisfied.
        if pair_cap_relaxed and pair_restr_relaxed:
            kind = FailureKind.JOINT
            message = (
                "a capacity-feasible disjoint pair exists only when maintenance "
                "exclusions are ignored, and a disjoint candidate pair exists only "
                "when capacity is ignored; the three constraint groups cannot be "
                "satisfied together"
            )
            details["blocking_constraint"] = "capacity + maintenance + disjointness jointly"
        elif pair_cap_relaxed:
            kind = FailureKind.CAPACITY
            message = (
                "a disjoint candidate pair exists if capacity is ignored; the "
                "binding constraint is capacity on that pair"
            )
            details["blocking_constraint"] = "link capacity / existing reservations"
            details["disjoint_pair_if_capacity_ignored"] = self._pair_summary(pair_cap_relaxed)
            details["insufficient_capacity"] = self._insufficient_capacity(
                request, [pair_cap_relaxed[0], pair_cap_relaxed[1]]
            )
        elif pair_restr_relaxed:
            kind = FailureKind.MAINTENANCE
            message = (
                "a protected pair exists when maintenance exclusions are ignored; "
                "excluded resources remove its backup route"
            )
            details["blocking_constraint"] = "maintenance restrictions"
            details["disjoint_pair_if_restrictions_ignored"] = self._pair_summary(
                pair_restr_relaxed
            )
            details["restriction_hits"] = self._restriction_hits(
                request, restrictions_relaxed
            )
        elif len(candidates) == 1:
            kind = FailureKind.PROTECTION
            message = (
                "only one usable path exists between the endpoints; no router/risk "
                "disjoint standby could be formed"
            )
            details["blocking_constraint"] = "lack of a second diverse path"
        else:
            closest = self._closest_pairs(request.mode, candidates, endpoints)
            if request.mode == "network":
                kind = FailureKind.NETWORK_DISJOINT
                group = "virtual network disjointness (routers / links)"
                message = (
                    "no candidate pair is router- and link-disjoint; closest pairs "
                    "share routers or virtual links"
                )
            else:
                kind = FailureKind.RISK_DISJOINT
                group = "physical failure-risk disjointness (cables / spans)"
                message = (
                    "no candidate pair is router- and physical-risk-disjoint; the "
                    "closest pairs share a cable or span, so one cut takes both down"
                )
            details["blocking_constraint"] = group
            details["blocked_pairs"] = closest
            details["candidate_pairs_summary"] = {
                "pairs_considered": len(candidates) * (len(candidates) - 1) // 2,
                "pairs_with_conflicts": len(closest),
            }
        self._attach_degraded_alternative(details, request, candidates, endpoints)
        details["probes"]["capacity_relaxed_pair"] = (
            None if pair_cap_relaxed is None else self._pair_summary(pair_cap_relaxed)
        )
        details["probes"]["restrictions_relaxed_pair"] = (
            None if pair_restr_relaxed is None else self._pair_summary(pair_restr_relaxed)
        )
        return RoutingFailure(kind, message, details=details)

    def _attach_degraded_alternative(
        self,
        details: dict,
        request: Request,
        candidates: Sequence[Path],
        endpoints: set[str],
    ) -> None:
        """When ``risks`` fails, show the cheaper router-disjoint pair it rejects.

        Only attached for ``mode="risks"``; in ``network`` mode there is no
        weaker protection level to fall back to.  The pair is drawn from the
        same capacity- and maintenance-feasible candidate set, so it is a real
        option the operator could accept right now.
        """
        if request.mode != "risks":
            return
        weaker = self._choose_pair("network", candidates, endpoints)
        if weaker is None:
            return
        shared = overlap_between(self.topo, weaker[0].link_ids, weaker[1].link_ids)
        details["degraded_alternative"] = {
            "mode": "network",
            "pair": self._pair_summary(weaker),
            "shared_cables": sorted(
                c for c in shared.cables if not c.startswith(SYNTHETIC_RISK_PREFIX)
            ),
            "shared_spans": sorted(shared.spans),
        }
