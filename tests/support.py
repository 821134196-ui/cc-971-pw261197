"""Helpers shared by the test-suite: path builders and fixture loaders."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
FIXTURES = ROOT / "fixtures"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from topopath import Topology  # noqa: E402


def load(name: str) -> Topology:
    return Topology.from_json(FIXTURES / f"{name}.json")


def square_topology() -> Topology:
    """A->C->D vs A->B->D, four routers, four independent cables."""
    topo = Topology("square")
    for router in ("A", "B", "C", "D"):
        topo.add_router(router)
    for cable in ("cAB", "cAC", "cCD", "cBD"):
        topo.add_cable(cable)
    topo.add_link("AB", "A", "B", 10, cables=["cAB"])
    topo.add_link("BA", "B", "A", 10, cables=["cAB"])
    topo.add_link("AC", "A", "C", 10, cables=["cAC"])
    topo.add_link("CA", "C", "A", 10, cables=["cAC"])
    topo.add_link("CD", "C", "D", 10, cables=["cCD"])
    topo.add_link("DC", "D", "C", 10, cables=["cCD"])
    topo.add_link("BD", "B", "D", 10, cables=["cBD"])
    topo.add_link("DB", "D", "B", 10, cables=["cBD"])
    return topo


def single_path_topology() -> Topology:
    """A single A->B->C chain: one usable path, no standby possible."""
    topo = Topology("chain")
    for router in ("A", "B", "C"):
        topo.add_router(router)
    for cable in ("cAB", "cBC"):
        topo.add_cable(cable)
    topo.add_link("AB", "A", "B", 10, cables=["cAB"])
    topo.add_link("BC", "B", "C", 10, cables=["cBC"])
    return topo


def joint_squeeze_topology() -> Topology:
    """Two A->C corridors where each fails a *different* constraint.

    Corridor 1 (A-B-C) has a bottleneck of 2 units free on A-B.
    Corridor 2 (A-D-C) is wide open but its A-D link is put under maintenance
    by the test.  Each corridor is viable when the other constraint is
    relaxed; neither survives both, which is the joint-constraints case.
    """
    topo = Topology("joint-squeeze")
    for router in ("A", "B", "C", "D"):
        topo.add_router(router)
    for cable in ("cAB", "cBC", "cAD", "cDC"):
        topo.add_cable(cable)
    topo.add_link("AB", "A", "B", 2, cables=["cAB"])
    topo.add_link("BC", "B", "C", 2, cables=["cBC"])
    topo.add_link("AD", "A", "D", 10, cables=["cAD"])
    topo.add_link("DC", "D", "C", 10, cables=["cDC"])
    return topo
