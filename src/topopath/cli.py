"""Command-line interface for topopath.

Typical use::

    python -m topopath plan   fixtures/shared_cable_detour.json -s A -d Z -b 4 -m risks
    python -m topopath replan fixtures/shared_cable_detour.json -r r1 --exclude-link L_FG
    python -m topopath scenario fixtures/shared_cable_detour.json

Every command accepts ``--json`` for machine-readable output.  A routing failure
exits with status 2 and prints the structured diagnosis; the diagnosis always
names the constraint group that blocked the request.
"""

from __future__ import annotations

import argparse
import json
import sys

from .engine import Planner
from .errors import RoutingFailure
from .model import Request, Restriction, Topology


def _load(path: str) -> Topology:
    return Topology.from_json(path)


def _restriction_args_to_objects(args: argparse.Namespace) -> list[Restriction]:
    restrictions: list[Restriction] = []
    for target in getattr(args, "exclude_router", []) or []:
        restrictions.append(Restriction("exclude-router", target, args.reason or ""))
    for target in getattr(args, "exclude_link", []) or []:
        restrictions.append(Restriction("exclude-link", target, args.reason or ""))
    for target in getattr(args, "exclude_cable", []) or []:
        restrictions.append(Restriction("exclude-cable", target, args.reason or ""))
    return restrictions


def _emit(text: str, payload: dict | None, as_json: bool) -> None:
    if as_json and payload is not None:
        print(json.dumps(payload, indent=2, sort_keys=False))
    else:
        print(text)


def _render_plan(plan) -> str:
    lines = [f"request {plan.request_id}  mode={plan.mode}  BW={plan.request['bandwidth']}"]
    for role in ("primary", "secondary"):
        detail = plan.path_details[role]
        lines.append(
            f"  {role:9s} {' -> '.join(detail['nodes'])}"
            f"   hops={detail['hops']} cost={detail['cost']}"
        )
        lines.append(f"            cables={detail['cables'] or '-'}  spans={detail['spans'] or '-'}")
    lines.append(
        f"  disjoint: network={plan.network_disjoint}  physical-risk={plan.risk_disjoint}"
    )
    if plan.shared_cables or plan.shared_spans:
        lines.append(
            f"  shared physical resources: cables={plan.shared_cables} spans={plan.shared_spans}"
        )
    for warning in plan.as_dict()["warnings"]:
        lines.append(f"  WARNING: {warning}")
    preserved = plan.preserved
    if preserved.get("replaced_previous_plan"):
        lines.append(
            "  preserved: other requests unchanged={unchanged}; "
            "reused={reused}; released={released}; new={new}".format(
                unchanged=preserved["unchanged"],
                reused=preserved["reused_own_links"] or "-",
                released=preserved["released_own_links"] or "-",
                new=preserved["newly_reserved_links"] or "-",
            )
        )
    return "\n".join(lines)


def _render_failure(failure: RoutingFailure) -> str:
    lines = [
        f"ROUTING FAILED [{failure.kind.value}]",
        f"  {failure.message}",
    ]
    blocking = failure.details.get("blocking_constraint")
    if blocking:
        lines.append(f"  blocking constraint group: {blocking}")
    probes = failure.details.get("probes")
    if probes:
        lines.append(
            "  probes: "
            + ", ".join(f"{k}={v}" for k, v in probes.items())
        )
    blocked_pairs = failure.details.get("blocked_pairs")
    if blocked_pairs:
        lines.append("  closest candidate pairs and what they share:")
        for entry in blocked_pairs:
            conflicts = ", ".join(
                f"{dim}={ids}" for dim, ids in entry["conflicts"].items()
            )
            lines.append(
                f"    {entry['a']['links']} vs {entry['b']['links']}  -> {conflicts}"
            )
    insufficient = failure.details.get("insufficient_capacity")
    if insufficient:
        lines.append("  capacity shortfalls:")
        for entry in insufficient[:4]:
            for item in entry["insufficient"]:
                lines.append(
                    f"    {item['link']}: free={item['free']} required={item['required']}"
                    f" held_by={item['holders']}"
                )
    hits = failure.details.get("restriction_hits")
    if hits and hits.get("hits"):
        lines.append("  maintenance exclusions that bind:")
        for hit in hits["hits"]:
            r = hit["restriction"]
            lines.append(
                f"    {r['kind']} {r['target']} ({r['reason'] or 'no reason given'})"
                f" matched {hit['matched']}"
            )
    degraded = failure.details.get("degraded_alternative")
    if degraded:
        pair = degraded["pair"]
        lines.append(
            "  if you accept weaker (network-only) protection: "
            f"{pair['a']['links']} vs {pair['b']['links']}, "
            f"total cost {pair['total_cost']:g}, "
            f"but shares cables={degraded['shared_cables']} "
            f"spans={degraded['shared_spans']}"
        )
    if failure.details.get("state_unchanged"):
        lines.append("  state: unchanged (no reservations were modified)")
    return "\n".join(lines)


def _plan_payload(planner: Planner, plan) -> dict:
    return {"ok": True, "plan": plan.as_dict()}


# ----------------------------------------------------------------------
# Commands
# ----------------------------------------------------------------------


def cmd_plan(args: argparse.Namespace) -> int:
    topo = _load(args.topology)
    planner = Planner(topo)
    request = Request(
        id=args.request_id,
        src=args.source,
        dst=args.dest,
        bandwidth=args.bandwidth,
        mode=args.mode,
    )
    try:
        plan = planner.plan(request, k=args.k)
    except RoutingFailure as failure:
        _emit(_render_failure(failure), {"ok": False, "failure": failure.to_dict()}, args.json)
        return 2
    _emit(_render_plan(plan), _plan_payload(planner, plan), args.json)
    return 0


def cmd_replan(args: argparse.Namespace) -> int:
    topo = _load(args.topology)
    planner = Planner(topo)
    # Rebuild the working state by planning the given request ids in order.
    # The CLI is stateless, so the request geometry must be supplied.
    if not args.source or not args.dest:
        print("replan needs --source/--dest (the CLI has no persisted state)", file=sys.stderr)
        return 1
    seed = Request(
        id=args.request_id,
        src=args.source,
        dst=args.dest,
        bandwidth=args.bandwidth,
        mode=args.mode,
    )
    try:
        planner.plan(seed, k=args.k)
    except RoutingFailure as failure:
        _emit(_render_failure(failure), {"ok": False, "failure": failure.to_dict()}, args.json)
        return 2

    restrictions = _restriction_args_to_objects(args)
    try:
        plan = planner.replan(
            args.request_id,
            restrictions=restrictions,
            bandwidth=None if args.bandwidth is None else args.bandwidth,
            k=args.k,
        )
    except RoutingFailure as failure:
        _emit(_render_failure(failure), {"ok": False, "failure": failure.to_dict()}, args.json)
        return 2
    _emit(_render_plan(plan), _plan_payload(planner, plan), args.json)
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    topo = _load(args.topology)
    print(f"topology {topo.name}: {len(topo.routers)} routers, {len(topo.links)} links, "
          f"{len(topo.cables)} cables")
    for cable in topo.cables.values():
        links = sorted(l.id for l in topo.links_of_cable(cable.id))
        print(f"  cable {cable.id} span={cable.effective_span()} medium={cable.medium or '-'} "
              f"links={links}" if links else f"  cable {cable.id} (unused)")
    return 0


def _fmt_bool(value: bool) -> str:
    return "yes" if value else "NO "


def cmd_scenario(args: argparse.Namespace) -> int:
    """Plan the same demand twice, under both protection modes, side by side."""
    topo = _load(args.topology)
    payload: dict = {"ok": True, "topology": topo.name, "modes": {}}
    text_lines: list[str] = [f"topology: {topo.name}", ""]
    rows = []
    for mode in ("network", "risks"):
        planner = Planner(topo)
        try:
            plan = planner.plan(
                Request("demo", args.source, args.dest, args.bandwidth, mode=mode),
                k=args.k,
            )
        except RoutingFailure as failure:
            payload["modes"][mode] = {"ok": False, "failure": failure.to_dict()}
            text_lines.append(f"[{mode}] FAILED: {failure.message}")
            continue
        payload["modes"][mode] = _plan_payload(planner, plan)
        rows.append((mode, plan))
        text_lines.append(f"[{mode}]  total cost {plan.total_cost:g}")
        text_lines.append(f"  primary   {' -> '.join(plan.primary.nodes)}")
        text_lines.append(f"  secondary {' -> '.join(plan.secondary.nodes)}")
        text_lines.append(
            f"  router-disjoint {_fmt_bool(plan.network_disjoint)}   "
            f"physical-disjoint {_fmt_bool(plan.risk_disjoint)}"
        )
        if plan.shared_cables or plan.shared_spans:
            text_lines.append(
                f"  shared: cables={plan.shared_cables} spans={plan.shared_spans}"
            )
        text_lines.append("")

    if len(rows) == 2:
        cheap, guarded = rows[0][1], rows[1][1]
        delta = guarded.total_cost - cheap.total_cost
        text_lines.append(
            f"trade-off: requesting physical-failure disjointness costs +{delta:g} "
            f"({cheap.total_cost:g} -> {guarded.total_cost:g}) and replaces "
            f"{list(cheap.secondary.link_ids)} with {list(guarded.secondary.link_ids)}"
        )
        payload["trade_off"] = {
            "cost_delta": round(delta, 6),
            "network_secondary": list(cheap.secondary.link_ids),
            "risks_secondary": list(guarded.secondary.link_ids),
        }
    _emit("\n".join(text_lines), payload, args.json)
    return 0


# ----------------------------------------------------------------------
# Parser
# ----------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="topopath", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("topology", help="path to a topology JSON fixture")
        p.add_argument("-s", "--source", required=True)
        p.add_argument("-d", "--dest", required=True)
        p.add_argument("-b", "--bandwidth", type=int, default=1)
        p.add_argument("-m", "--mode", choices=("network", "risks"), default="risks")
        p.add_argument("-k", type=int, default=24, help="candidate paths to enumerate")
        p.add_argument("--json", action="store_true")

    plan_p = sub.add_parser("plan", help="plan a new protected request")
    common(plan_p)
    plan_p.add_argument("--request-id", default="r1")
    plan_p.set_defaults(func=cmd_plan)

    replan_p = sub.add_parser("replan", help="re-plan after maintenance exclusions")
    common(replan_p)
    replan_p.add_argument("-r", "--request-id", default="r1")
    replan_p.add_argument("--exclude-router", action="append", default=[])
    replan_p.add_argument("--exclude-link", action="append", default=[])
    replan_p.add_argument("--exclude-cable", action="append", default=[])
    replan_p.add_argument("--reason", default="maintenance")
    replan_p.set_defaults(func=cmd_replan)

    show_p = sub.add_parser("show", help="summarise a topology")
    show_p.add_argument("topology")
    show_p.set_defaults(func=cmd_show)

    scenario_p = sub.add_parser(
        "scenario", help="compare network vs physical protection on one demand"
    )
    common(scenario_p)
    scenario_p.set_defaults(func=cmd_scenario)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
