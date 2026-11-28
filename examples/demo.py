#!/usr/bin/env python3
"""End-to-end walkthrough of the protected-path planner.

Run from anywhere::

    PYTHONPATH=src python3 examples/demo.py

The script prints the four things the planner is meant to make legible:

1. Network-disjoint but physically-shared: the cheap active/standby pair.
2. Physical-failure-disjoint: the longer detour and what it costs.
3. Maintenance re-planning with pre-existing traffic preserved.
4. A deliberately unsatisfiable re-plan, naming the binding constraints.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from topopath import Planner, Request, Restriction, RoutingFailure, Topology  # noqa: E402

FIXTURES = ROOT / "fixtures"


def rule(title: str) -> None:
    print()
    print(title)
    print("-" * len(title))


def show_plan(plan) -> None:
    for role in ("primary", "secondary"):
        detail = plan.path_details[role]
        print(
            f"  {role:9s} {' -> '.join(detail['nodes'])}"
            f"   (cost {detail['cost']:g}, cables {detail['cables'] or '-'})"
        )
    print(
        f"  router-disjoint={plan.network_disjoint}"
        f"  physical-disjoint={plan.risk_disjoint}"
        f"  total cost={plan.total_cost:g}"
    )
    for warning in plan.as_dict()["warnings"]:
        print(f"  ! {warning}")


def section_degrade() -> None:
    rule("1. Same topology, two protection levels")
    topo = Topology.from_json(FIXTURES / "shared_cable_detour.json")
    print("  Demand A -> Z, 4 units.")
    for mode in ("network", "risks"):
        plan = Planner(topo).plan(Request("demo", "A", "Z", 4, mode=mode))
        print(f"\n  mode={mode}")
        show_plan(plan)


def section_tradeoff() -> None:
    rule("2. What the stricter guarantee costs")
    topo = Topology.from_json(FIXTURES / "shared_cable_detour.json")
    cheap = Planner(topo).plan(Request("demo", "A", "Z", 4, mode="network"))
    guarded = Planner(topo).plan(Request("demo", "A", "Z", 4, mode="risks"))
    print(
        f"  network-only: cost {cheap.total_cost:g}, shared cable {cheap.shared_cables}"
    )
    print(
        f"  failure-safe: cost {guarded.total_cost:g}, detour {list(guarded.secondary.link_ids)}"
    )
    print(
        f"  price of true failure independence: +{guarded.total_cost - cheap.total_cost:g}"
    )


def section_replan_preserves() -> None:
    rule("3. Maintenance re-plan preserves other traffic")
    topo = Topology.from_json(FIXTURES / "shared_cable_detour.json")
    planner = Planner(topo)
    planner.plan(Request("voice", "A", "Z", 3, mode="risks"))
    planner.plan(Request("backup", "A", "E", 2, mode="network"))
    print("  before repair:")
    for rid, links in planner.book.summary().items():
        print(f"    {rid}: {links}")
    plan = planner.replan(
        "backup", restrictions=[Restriction("exclude-link", "L_DE", "cable repair")]
    )
    print("  after re-planning 'backup' around the L_DE outage:")
    print(f"    backup now: {list(plan.primary.link_ids)} / {list(plan.secondary.link_ids)}")
    print(
        "    'voice' reservations unchanged: "
        f"{plan.preserved['unchanged']}  ->  {planner.book.summary()['voice']}"
    )


def section_unsatisfiable() -> None:
    rule("4. Unsatisfiable re-plan names the binding constraints")
    topo = Topology.from_json(FIXTURES / "shared_cable_detour.json")
    planner = Planner(topo)
    planner.plan(Request("voice", "A", "Z", 4, mode="risks"))
    try:
        planner.replan(
            "voice",
            restrictions=[
                Restriction("exclude-cable", "C_AF", "conduit work"),
                Restriction("exclude-cable", "C_AH", "submarine fault"),
            ],
        )
    except RoutingFailure as failure:
        print(f"  {failure.kind.value}: {failure.message}")
        hits = failure.details.get("restriction_hits", {}).get("hits", [])
        for hit in hits:
            r = hit["restriction"]
            print(f"    binds: {r['kind']} {r['target']} ({r['reason']})")
        degraded = failure.details.get("degraded_alternative")
        if degraded:
            print(
                "    would require accepting a shared cable: "
                f"{degraded['shared_cables']}"
            )
        print(f"    state unchanged: {failure.details['state_unchanged']}")
    print(
        "  previous plan still in force: "
        f"{list(planner.plans['voice'].secondary.link_ids)}"
    )


def main() -> int:
    section_degrade()
    section_tradeoff()
    section_replan_preserves()
    section_unsatisfiable()
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
