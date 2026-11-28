"""Model and resource-layer tests: topology construction and overlap maths."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import support

from topopath import Request, Topology
from topopath.model import Restriction, apply_restrictions
from topopath.resources import (
    SYNTHETIC_RISK_PREFIX,
    ReservationBook,
    overlap_between,
    path_resources,
)


class ModelTests(unittest.TestCase):
    def test_fixture_round_trips_through_json(self):
        topo = support.load("shared_cable_detour")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "out.json"
            topo.to_json(path)
            reloaded = Topology.from_json(path)
        self.assertEqual(set(topo.routers), set(reloaded.routers))
        self.assertEqual(set(topo.links), set(reloaded.links))
        self.assertEqual(set(topo.cables), set(reloaded.cables))
        for link_id, link in topo.links.items():
            self.assertEqual(link.cables, reloaded.links[link_id].cables)

    def test_unknown_cable_is_rejected(self):
        topo = Topology("bad")
        topo.add_router("A")
        topo.add_router("B")
        with self.assertRaises(ValueError):
            topo.add_link("AB", "A", "B", 1, cables=["nope"])

    def test_links_of_cable_finds_both_directions(self):
        topo = support.load("shared_cable_detour")
        ids = {link.id for link in topo.links_of_cable("C_SHARED")}
        self.assertEqual(ids, {"L_BC", "L_CB", "L_DE", "L_ED"})

    def test_every_shared_cable_link_lists_it(self):
        topo = support.load("shared_cable_detour")
        for link in topo.links.values():
            if link.id in {"L_BC", "L_CB", "L_DE", "L_ED"}:
                self.assertIn("C_SHARED", link.cables)
            else:
                self.assertNotIn("C_SHARED", link.cables)

    def test_restrictions_must_reference_real_resources(self):
        topo = support.load("shared_cable_detour")
        with self.assertRaises(KeyError):
            apply_restrictions(topo, [Restriction("exclude-cable", "C_MISSING")])
        with self.assertRaises(ValueError):
            apply_restrictions(topo, [Restriction("delete-everything", "A")])

    def test_restrictions_expand_to_links(self):
        topo = support.load("shared_cable_detour")
        routers, links, cables = apply_restrictions(
            topo, [Restriction("exclude-cable", "C_AF"), Restriction("exclude-router", "J")]
        )
        self.assertEqual(routers, {"J"})
        self.assertEqual(cables, {"C_AF"})
        self.assertEqual(links, set())  # expansion happens in the search layer


class OverlapTests(unittest.TestCase):
    def test_square_paths_share_only_endpoints(self):
        topo = support.square_topology()
        left = ["AB", "BD"]
        right = ["AC", "CD"]
        resources = path_resources(topo, left)
        self.assertEqual(resources["routers"], {"A", "B", "D"})
        self.assertEqual(resources["cables"], {"cAB", "cBD"})
        overlap = overlap_between(topo, left, right)
        self.assertEqual(overlap.routers, {"A", "D"})
        self.assertFalse(overlap.links)
        self.assertFalse(overlap.cables)
        self.assertFalse(overlap.spans)

    def test_shared_cable_detected_even_when_links_differ(self):
        topo = support.load("shared_cable_detour")
        cheap_primary = ["L_AB", "L_BC", "L_CZ"]
        cheap_secondary = ["L_AD", "L_DE", "L_EZ"]
        overlap = overlap_between(topo, cheap_primary, cheap_secondary)
        self.assertEqual(overlap.routers, {"A", "Z"})  # only endpoints shared
        self.assertEqual(overlap.links, set())
        self.assertEqual(overlap.cables, {"C_SHARED"})
        self.assertEqual(overlap.spans, {"SPAN_SHARED"})

    def test_detour_is_fully_risk_disjoint(self):
        topo = support.load("shared_cable_detour")
        overlap = overlap_between(
            topo, ["L_AB", "L_BC", "L_CZ"], ["L_AF", "L_FG", "L_GE", "L_EZ"]
        )
        # Only the endpoints are shared; no virtual or physical resource is.
        self.assertEqual(overlap.routers, {"A", "Z"})
        self.assertFalse(overlap.links)
        self.assertFalse(overlap.cables)
        self.assertFalse(overlap.spans)

    def test_unlabeled_link_becomes_its_own_risk_unit(self):
        topo = Topology("plain")
        for router in ("A", "B", "C"):
            topo.add_router(router)
        topo.add_link("AB", "A", "B", 5)
        topo.add_link("BC", "B", "C", 5)
        resources = path_resources(topo, ["AB"])
        self.assertEqual(resources["cables"], {SYNTHETIC_RISK_PREFIX + "AB"})
        overlap = overlap_between(topo, ["AB"], ["BC"])
        self.assertEqual(overlap.cables, set())
        overlap_same = overlap_between(topo, ["AB"], ["AB"])
        self.assertEqual(overlap_same.cables, {SYNTHETIC_RISK_PREFIX + "AB"})


class ReservationBookTests(unittest.TestCase):
    def test_reserve_and_release(self):
        topo = support.square_topology()
        book = ReservationBook(topo)
        request = Request("r1", "A", "D", 3)
        book.reserve(request, topo.require_link("AB"), "primary")
        self.assertEqual(book.used("AB"), 3)
        self.assertEqual(book.holders("AB"), ["r1"])
        self.assertEqual(book.release_request("r1"), 1)
        self.assertEqual(book.used("AB"), 0)
        self.assertEqual(book.holders("AB"), [])

    def test_reuse_own_capacity_ignores_only_own_reservation(self):
        topo = support.square_topology()
        book = ReservationBook(topo)
        book.reserve(Request("r1", "A", "D", 4), topo.require_link("AB"), "primary")
        book.reserve(Request("r2", "A", "D", 2), topo.require_link("AB"), "primary")
        link = topo.require_link("AB")
        self.assertEqual(book.free_for(link, exclude_request_id="r1"), 8)
        self.assertEqual(book.free_for(link, exclude_request_id="r1", reuse_own=False), 4)
        self.assertEqual(book.free_for(link, exclude_request_id="r2"), 6)


if __name__ == "__main__":
    unittest.main()
