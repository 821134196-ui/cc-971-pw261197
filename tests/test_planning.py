"""Planning tests: disjointness levels, the shared-cable trade-off, failures."""

from __future__ import annotations

import unittest

import support

from topopath import FailureKind, Planner, Request, Restriction, RoutingFailure


class NetworkProtectionTests(unittest.TestCase):
    def test_router_disjoint_pair_on_square(self):
        planner = Planner(support.square_topology())
        plan = planner.plan(Request("r1", "A", "D", 4, mode="network"))
        self.assertTrue(plan.network_disjoint)
        self.assertTrue(plan.risk_disjoint)  # independent cables here
        self.assertFalse(set(plan.primary.link_ids) & set(plan.secondary.link_ids))
        self.assertFalse(
            (set(plan.primary.nodes) & set(plan.secondary.nodes)) - {"A", "D"}
        )

    def test_cheapest_pair_is_chosen(self):
        planner = Planner(support.square_topology())
        plan = planner.plan(Request("r1", "A", "D", 4, mode="network"))
        self.assertEqual(plan.total_cost, 4.0)

    def test_network_mode_accepts_shared_cable_pair(self):
        planner = Planner(support.load("shared_cable_detour"))
        plan = planner.plan(Request("r1", "A", "Z", 4, mode="network"))
        self.assertTrue(plan.network_disjoint)
        # The cheap pair is router-disjoint but rides one physical cable.
        self.assertFalse(plan.risk_disjoint)
        self.assertEqual(plan.shared_cables, ["C_SHARED"])
        self.assertEqual(plan.shared_spans, ["SPAN_SHARED"])
        self.assertEqual(plan.total_cost, 9.0)


class RiskProtectionTests(unittest.TestCase):
    def test_risk_mode_detours_around_shared_cable(self):
        planner = Planner(support.load("shared_cable_detour"))
        plan = planner.plan(Request("r1", "A", "Z", 4, mode="risks"))
        self.assertTrue(plan.network_disjoint)
        self.assertTrue(plan.risk_disjoint)
        self.assertEqual(plan.primary.link_ids, ("L_AB", "L_BC", "L_CZ"))
        self.assertEqual(
            plan.secondary.link_ids, ("L_AF", "L_FG", "L_GE", "L_EZ")
        )
        self.assertEqual(plan.shared_cables, [])
        self.assertEqual(plan.shared_spans, [])

    def test_risk_protection_costs_more_than_network_protection(self):
        topo = support.load("shared_cable_detour")
        cheap = Planner(topo).plan(Request("r1", "A", "Z", 4, mode="network"))
        guarded = Planner(topo).plan(Request("r1", "A", "Z", 4, mode="risks"))
        self.assertGreater(guarded.total_cost, cheap.total_cost)
        self.assertEqual(guarded.total_cost - cheap.total_cost, 10.0)
        self.assertNotEqual(plan_links(cheap), plan_links(guarded))

    def test_no_risk_disjoint_pair_is_reported_as_risk_failure(self):
        planner = Planner(support.load("cable_island"))
        with self.assertRaises(RoutingFailure) as ctx:
            planner.plan(Request("r1", "A", "Z", 4, mode="risks"))
        failure = ctx.exception
        self.assertEqual(failure.kind, FailureKind.RISK_DISJOINT)
        self.assertIn("physical", failure.details["blocking_constraint"])
        pairs = failure.details["blocked_pairs"]
        self.assertTrue(pairs)
        self.assertEqual(pairs[0]["conflicts"]["cable"], ["C_SHARED"])
        self.assertEqual(pairs[0]["conflicts"]["span"], ["SPAN_SHARED"])

    def test_risk_failure_offers_the_network_only_downgrade(self):
        planner = Planner(support.load("cable_island"))
        with self.assertRaises(RoutingFailure) as ctx:
            planner.plan(Request("r1", "A", "Z", 4, mode="risks"))
        degraded = ctx.exception.details["degraded_alternative"]
        self.assertEqual(degraded["mode"], "network")
        self.assertEqual(degraded["shared_cables"], ["C_SHARED"])
        self.assertEqual(degraded["shared_spans"], ["SPAN_SHARED"])
        self.assertEqual(degraded["pair"]["total_cost"], 9.0)

    def test_same_island_is_fine_at_network_level(self):
        planner = Planner(support.load("cable_island"))
        plan = planner.plan(Request("r1", "A", "Z", 4, mode="network"))
        self.assertTrue(plan.network_disjoint)
        self.assertFalse(plan.risk_disjoint)


class FailureDiagnosisTests(unittest.TestCase):
    def test_unreachable_endpoint(self):
        planner = Planner(support.single_path_topology())
        with self.assertRaises(RoutingFailure) as ctx:
            planner.plan(Request("r1", "A", "NOPE", 1, mode="network"))
        self.assertEqual(ctx.exception.kind, FailureKind.ENDPOINT_UNREACHABLE)

    def test_single_usable_path_is_protection_failure(self):
        planner = Planner(support.single_path_topology())
        with self.assertRaises(RoutingFailure) as ctx:
            planner.plan(Request("r1", "A", "C", 1, mode="network"))
        failure = ctx.exception
        self.assertEqual(failure.kind, FailureKind.PROTECTION)

    def test_capacity_shortfall_names_the_links_and_holders(self):
        planner = Planner(support.load("cable_island"))
        planner.plan(Request("r1", "A", "Z", 6, mode="network"))
        with self.assertRaises(RoutingFailure) as ctx:
            planner.plan(Request("r2", "A", "Z", 5, mode="network"))
        failure = ctx.exception
        self.assertEqual(failure.kind, FailureKind.CAPACITY)
        shortfalls = failure.details["insufficient_capacity"]
        self.assertTrue(shortfalls)
        deficiencies = shortfalls[0]["insufficient"]
        self.assertTrue(all(item["holders"] == ["r1"] for item in deficiencies))
        self.assertEqual(deficiencies[0]["free"], 4)
        self.assertEqual(deficiencies[0]["required"], 5)
        self.assertNotIn("r2", failure.details["reservations"])

    def test_maintenance_exclusion_names_the_hit(self):
        planner = Planner(support.load("shared_cable_detour"))
        planner.plan(Request("r1", "A", "Z", 4, mode="risks"))
        with self.assertRaises(RoutingFailure) as ctx:
            planner.replan(
                "r1",
                restrictions=[
                    Restriction("exclude-cable", "C_AF", "conduit work"),
                    Restriction("exclude-cable", "C_AH", "submarine fault"),
                ],
            )
        failure = ctx.exception
        self.assertEqual(failure.kind, FailureKind.MAINTENANCE)
        hits = failure.details["restriction_hits"]["hits"]
        # Both exclusions bind: each removes one of the two remaining detours.
        self.assertEqual(
            {h["restriction"]["target"] for h in hits}, {"C_AF", "C_AH"}
        )
        blocked = set(failure.details["restriction_hits"]["blocked_links"])
        self.assertTrue({"L_AF", "L_FA", "L_AH", "L_HA"} <= blocked)

    def test_network_disjoint_failure_on_star(self):
        # A star with a single hub cannot offer two router-disjoint paths.
        topo = support.square_topology()
        from topopath import Topology

        star = Topology("star")
        for router in ("A", "H", "B", "C"):
            star.add_router(router)
        for cable in ("cAH", "cHB", "cHC"):
            star.add_cable(cable)
        star.add_link("AH", "A", "H", 10, cables=["cAH"])
        star.add_link("HB", "H", "B", 10, cables=["cHB"])
        star.add_link("HC", "H", "C", 10, cables=["cHC"])
        planner = Planner(star)
        with self.assertRaises(RoutingFailure) as ctx:
            planner.plan(Request("r1", "A", "B", 1, mode="network"))
        self.assertEqual(ctx.exception.kind, FailureKind.PROTECTION)

    def test_capacity_and_maintenance_bind_jointly(self):
        planner = Planner(support.joint_squeeze_topology())
        with self.assertRaises(RoutingFailure) as ctx:
            planner.plan(
                Request(
                    "r1", "A", "C", 5, mode="network",
                    restrictions=[Restriction("exclude-link", "AD", "splice")],
                )
            )
        failure = ctx.exception
        self.assertEqual(failure.kind, FailureKind.JOINT)
        self.assertIn("jointly", failure.details["blocking_constraint"])
        probes = failure.details["probes"]
        self.assertGreater(probes["paths_ignoring_capacity"], 0)
        self.assertGreater(probes["paths_ignoring_restrictions"], 0)
        # The capacity probe points at the narrow corridor ...
        self.assertEqual(
            failure.details["insufficient_capacity"][0]["insufficient"][0]["link"], "AB"
        )
        # ... and the maintenance probe points at the excluded link.
        self.assertEqual(
            failure.details["restriction_hits"]["hits"][0]["restriction"]["target"], "AD"
        )


def plan_links(plan) -> set[str]:
    return set(plan.primary.link_ids) | set(plan.secondary.link_ids)


if __name__ == "__main__":
    unittest.main()
