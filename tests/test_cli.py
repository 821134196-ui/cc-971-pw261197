"""CLI tests: exit codes, JSON output, and the failure explanation text."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest

import support

from topopath.cli import main


def run_cli(*argv: str) -> tuple[int, str]:
    """Invoke the CLI in-process; capture stdout via redirect."""
    import contextlib
    import io

    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        code = main(list(argv))
    return code, buffer.getvalue()


class CliSuccessTests(unittest.TestCase):
    def test_plan_json_reports_both_route_roles(self):
        code, out = run_cli(
            "plan", str(support.FIXTURES / "shared_cable_detour.json"),
            "-s", "A", "-d", "Z", "-b", "4", "-m", "risks", "--json",
        )
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertTrue(payload["ok"])
        plan = payload["plan"]
        self.assertTrue(plan["disjointness"]["network"])
        self.assertTrue(plan["disjointness"]["risk"])
        self.assertEqual(plan["primary"]["links"], ["L_AB", "L_BC", "L_CZ"])
        self.assertEqual(plan["warnings"], [])

    def test_network_mode_warns_about_shared_cable(self):
        code, out = run_cli(
            "plan", str(support.FIXTURES / "shared_cable_detour.json"),
            "-s", "A", "-d", "Z", "-b", "4", "-m", "network", "--json",
        )
        self.assertEqual(code, 0)
        plan = json.loads(out)["plan"]
        self.assertFalse(plan["disjointness"]["risk"])
        self.assertEqual(plan["shared_physical_resources"]["cables"], ["C_SHARED"])
        self.assertTrue(any("single cable cut" in w for w in plan["warnings"]))

    def test_scenario_prints_trade_off(self):
        code, out = run_cli(
            "scenario", str(support.FIXTURES / "shared_cable_detour.json"),
            "-s", "A", "-d", "Z", "-b", "4",
        )
        self.assertEqual(code, 0)
        self.assertIn("trade-off", out)
        self.assertIn("+10", out)


class CliFailureTests(unittest.TestCase):
    def test_risk_failure_exits_2_and_explains(self):
        code, out = run_cli(
            "plan", str(support.FIXTURES / "cable_island.json"),
            "-s", "A", "-d", "Z", "-b", "4", "-m", "risks", "--json",
        )
        self.assertEqual(code, 2)
        payload = json.loads(out)
        self.assertFalse(payload["ok"])
        failure = payload["failure"]
        self.assertEqual(failure["kind"], "risk-disjoint")
        self.assertEqual(
            failure["details"]["blocked_pairs"][0]["conflicts"]["cable"], ["C_SHARED"]
        )
        self.assertTrue(failure["details"]["state_unchanged"])

    def test_maintenance_failure_names_the_excluded_cable(self):
        code, out = run_cli(
            "replan", str(support.FIXTURES / "shared_cable_detour.json"),
            "-s", "A", "-d", "Z", "-b", "4", "-m", "risks",
            "--exclude-cable", "C_AF", "--exclude-cable", "C_AH",
        )
        self.assertEqual(code, 2)
        self.assertIn("maintenance-restrictions", out)
        self.assertIn("C_AF", out)
        self.assertIn("state: unchanged", out)


class ModuleInvocationTests(unittest.TestCase):
    def test_python_m_topopath_runs(self):
        proc = subprocess.run(
            [sys.executable, "-m", "topopath", "show",
             str(support.FIXTURES / "cable_island.json")],
            env={"PYTHONPATH": str(support.SRC), "PATH": "/usr/bin:/bin"},
            capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("C_SHARED", proc.stdout)


if __name__ == "__main__":
    unittest.main()
