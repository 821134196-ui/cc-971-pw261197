"""Re-planning tests: preservation of other traffic, atomicity, batch reports."""

from __future__ import annotations

import unittest

import support

from topopath import FailureKind, Planner, Request, Restriction, RoutingFailure


class ReplanPreservationTests(unittest.TestCase):
    def _two_demand_planner(self) -> Planner:
        """Two demands sharing the crowded cable-island topology."""
        topo = support.load("shared_cable_detour")
        planner = Planner(topo)
        planner.plan(Request("keep", "A", "Z", 3, mode="risks"))
        planner.plan(Request("move", "A", "E", 3, mode="network"))
        return planner

    def test_replan_never_releases_other_requests(self):
        planner = self._two_demand_planner()
        before = {
            rid: links
            for rid, links in planner.book.summary().items()
            if rid != "move"
        }
        planner.replan("move", restrictions=[Restriction("exclude-link", "L_DE", "repair")])
        after = {
            rid: links
            for rid, links in planner.book.summary().items()
            if rid != "move"
        }
        self.assertEqual(before, after)
        self.assertTrue(planner.plans["move"].preserved["unchanged"])

    def test_replan_preserves_own_capacity_while_searching(self):
        # "keep" nearly fills the only risk-disjoint pair; "move" can still
        # re-plan because its own earlier booking remains usable.
        topo = support.load("cable_island")
        planner = Planner(topo)
        planner.plan(Request("keep", "A", "Z", 6, mode="network"))
        planner.plan(Request("move", "A", "Z", 4, mode="network"))
        # Both directions of every link are now at 10/10.
        self.assertEqual(planner.book.free_for(topo.require_link("L_AB")), 0)
        plan = planner.replan("move")
        self.assertEqual(plan.primary.link_ids, ("L_AB", "L_BC", "L_CZ"))

    def test_failed_replan_leaves_plan_and_book_untouched(self):
        topo = support.load("shared_cable_detour")
        planner = Planner(topo)
        original = planner.plan(Request("r1", "A", "Z", 4, mode="risks"))
        original_links = (original.primary.link_ids, original.secondary.link_ids)
        book_before = planner.book.summary()
        with self.assertRaises(RoutingFailure) as ctx:
            planner.replan(
                "r1",
                restrictions=[
                    Restriction("exclude-cable", "C_AF"),
                    Restriction("exclude-cable", "C_AH"),
                ],
            )
        self.assertTrue(ctx.exception.details["state_unchanged"])
        self.assertEqual(ctx.exception.details["reservations"], book_before)
        self.assertEqual(planner.book.summary(), book_before)
        current = planner.plans["r1"]
        self.assertEqual(
            (current.primary.link_ids, current.secondary.link_ids), original_links
        )

    def test_replan_between_modes_reports_new_risk_level(self):
        topo = support.load("shared_cable_detour")
        planner = Planner(topo)
        planner.plan(Request("r1", "A", "Z", 4, mode="network"))
        self.assertFalse(planner.plans["r1"].risk_disjoint)
        plan = planner.replan("r1")  # keeps network mode
        self.assertFalse(plan.risk_disjoint)

    def test_unknown_request_id_is_a_key_error(self):
        planner = Planner(support.square_topology())
        with self.assertRaises(KeyError):
            planner.replan("ghost")


class BatchReplanTests(unittest.TestCase):
    def test_batch_continues_past_a_failure(self):
        topo = support.load("shared_cable_detour")
        planner = Planner(topo)
        planner.plan(Request("r1", "A", "Z", 4, mode="risks"))
        planner.plan(Request("r2", "A", "E", 4, mode="network"))
        report = planner.replan_all(
            ["r1", "r2"],
            # Blocking both detours leaves r1 only the cable-sharing pair, which
            # risk mode rejects.  r2 is a network-mode demand and is unaffected.
            restrictions=[
                Restriction("exclude-cable", "C_AF", "fiber splice"),
                Restriction("exclude-cable", "C_AH", "submarine fault"),
            ],
        )
        self.assertFalse(report.ok)
        self.assertEqual([r["request_id"] for r in report.failed], ["r1"])
        self.assertEqual([r["request_id"] for r in report.replanned], ["r2"])
        self.assertEqual(report.failed[0]["failure"]["kind"], FailureKind.MAINTENANCE.value)

    def test_batch_keeps_previously_planned_demands(self):
        topo = support.load("shared_cable_detour")
        planner = Planner(topo)
        planner.plan(Request("r1", "A", "Z", 4, mode="risks"))
        planner.plan(Request("r2", "A", "E", 4, mode="network"))
        untouched = planner.book.summary()["r1"]
        planner.replan_all(["r2"], restrictions=[Restriction("exclude-link", "L_DE")])
        self.assertEqual(planner.book.summary()["r1"], untouched)

    def test_batch_unknown_id_raises(self):
        planner = Planner(support.square_topology())
        with self.assertRaises(KeyError):
            planner.replan_all(["ghost"])


class MaintenanceRepairTests(unittest.TestCase):
    def test_traffic_returns_to_cheap_pair_after_repair(self):
        topo = support.load("shared_cable_detour")
        planner = Planner(topo)
        planner.plan(Request("r1", "A", "Z", 4, mode="risks"))
        # Both physical detours out of service: only the cable-sharing pair is
        # left, which risk mode must refuse.
        with self.assertRaises(RoutingFailure) as ctx:
            planner.replan(
                "r1",
                restrictions=[
                    Restriction("exclude-cable", "C_AF", "repair"),
                    Restriction("exclude-cable", "C_AH", "repair"),
                ],
            )
        self.assertEqual(ctx.exception.kind, FailureKind.MAINTENANCE)
        self.assertTrue(planner.plans["r1"].risk_disjoint)  # old plan untouched
        # After repair, the request returns to the cheapest risk-disjoint plan.
        plan = planner.replan("r1", restrictions=[])
        self.assertEqual(plan.secondary.link_ids, ("L_AF", "L_FG", "L_GE", "L_EZ"))
        self.assertTrue(plan.risk_disjoint)

    def test_one_excluded_detour_falls_back_to_the_other(self):
        topo = support.load("shared_cable_detour")
        planner = Planner(topo)
        planner.plan(Request("r1", "A", "Z", 4, mode="risks"))
        # Excluding only the F-G detour still leaves the H-J detour, which is
        # also risk-disjoint -- the planner should use it rather than fail.
        plan = planner.replan(
            "r1", restrictions=[Restriction("exclude-cable", "C_AF", "repair")]
        )
        self.assertEqual(plan.secondary.link_ids, ("L_AH", "L_HJ", "L_JZ"))
        self.assertTrue(plan.risk_disjoint)


if __name__ == "__main__":
    unittest.main()
