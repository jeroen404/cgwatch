"""Tests for plasmoid/tools/mock-cgwatch-cli.sh, the fixture-backed stand-in
for cgwatch-cli that the README's "Mock mode" section and the widget's
settings page point people at.

It runs the real script, with XDG_CACHE_HOME pointed at a temp dir so the
scenario file is the test's own. The README's scenario list is checked
against the script too: a documented scenario the script does not know
silently behaves like "calm".

Skipped where the script is not next to the tests (the Debian build's
pybuild tree holds only the ``cgwatch`` package and ``tests/``) -- the same
guard as tests/test_parity.py.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
MOCK = REPO_ROOT / "plasmoid" / "tools" / "mock-cgwatch-cli.sh"
README = REPO_ROOT / "README.md"


@unittest.skipUnless(MOCK.is_file(), "plasmoid/tools/mock-cgwatch-cli.sh not co-located (e.g. isolated pybuild tree)")
@unittest.skipUnless(shutil.which("bash"), "bash not available in this environment")
class MockHelperTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cache = Path(self._tmp.name)

    def run_mock(self, *args, scenario=None, script=MOCK):
        if scenario is not None:
            (self.cache / "cgwatch").mkdir(exist_ok=True)
            (self.cache / "cgwatch" / "scenario").write_text(scenario + "\n")
        env = dict(os.environ, XDG_CACHE_HOME=str(self.cache))
        return subprocess.run(["bash", str(script), *args], env=env,
                              capture_output=True, text=True, timeout=20)

    def dump(self, *args, scenario=None):
        result = self.run_mock("dump", *args, scenario=scenario)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def names(self, dump):
        return [cg["short_name"] for cg in dump["cgroups"]]

    def test_no_scenario_file_is_calm(self):
        dump = self.dump()
        self.assertEqual((dump["schema"], dump["kind"], dump["ok"]), (1, "dump", True))
        calm = json.loads((REPO_ROOT / "plasmoid" / "fixtures" / "calm.json").read_text())
        self.assertEqual(self.names(dump), self.names(calm))

    def test_unknown_and_empty_scenarios_are_calm(self):
        calm = self.names(self.dump())
        for scenario in ("nonsense", ""):
            self.assertEqual(self.names(self.dump(scenario=scenario)), calm, scenario)

    def test_each_dump_scenario_serves_its_own_fixture(self):
        for scenario in ("calm", "warning", "critical", "throttled", "many"):
            dump = self.dump(scenario=scenario)
            text = (REPO_ROOT / "plasmoid" / "fixtures" / f"{scenario}.json").read_text()
            fixture = json.loads(re.sub(r"@[A-Z]+@", "0", text))
            self.assertEqual(self.names(dump), self.names(fixture), scenario)
            self.assertIn("candidates", dump, scenario)

    def test_no_candidates_leaves_the_key_out_like_the_real_helper(self):
        for scenario in ("calm", "many"):
            dump = self.dump("--no-candidates", scenario=scenario)
            self.assertNotIn("candidates", dump)
            self.assertTrue(dump["cgroups"])

    def test_timestamp_is_now(self):
        before = int(time.time() * 1000)
        dump = self.dump(scenario="warning")
        self.assertGreaterEqual(dump["ts_ms"], before)
        self.assertLessEqual(dump["ts_ms"], int(time.time() * 1000))

    def test_tokenized_cgroup_shows_seventy_percent_cpu_between_two_polls(self):
        def steam(dump):
            return next(cg for cg in dump["cgroups"] if cg["short_name"] == "steam")["cpu_stat"]

        first = steam(self.dump(scenario="many"))
        time.sleep(0.25)
        second = steam(self.dump(scenario="many"))
        periods = second["nr_periods"] - first["nr_periods"]
        usage = second["usage_usec"] - first["usage_usec"]
        self.assertGreater(periods, 0)
        # Same formula as logic.js cpuPercentFrom / CGroupCPUUsageHistory.
        self.assertEqual(usage / (periods * 100000) * 100, 70.0)
        self.assertGreaterEqual(second["nr_throttled"], first["nr_throttled"])

    def test_badjson_is_not_json_but_exits_cleanly(self):
        result = self.run_mock("dump", scenario="badjson")
        self.assertEqual(result.returncode, 0)
        with self.assertRaises(ValueError):
            json.loads(result.stdout)

    def test_fail_crashes_every_command_with_a_line_on_stderr(self):
        for args in (("dump",), ("apply", "app-x@.service", "--mem=1G"), ("unlimit", "app-x@.service")):
            result = self.run_mock(*args, scenario="fail")
            self.assertEqual(result.returncode, 1, args)
            self.assertEqual(result.stdout, "")
            self.assertTrue(result.stderr.strip())

    def test_missing_exits_like_a_command_that_is_not_installed(self):
        result = self.run_mock("dump", scenario="missing")
        self.assertEqual(result.returncode, 127)
        self.assertEqual(result.stdout, "")

    def test_apply_outcomes(self):
        cases = {None: (True, []), "applyfail": (False, None), "applywarn": (True, None)}
        for scenario, (ok, messages) in cases.items():
            result = self.run_mock("apply", "app-x@.service", "--mem=1G", scenario=scenario)
            # ok:false still exits 0: the widget tells "refused" from "crashed" by that.
            self.assertEqual(result.returncode, 0, scenario)
            reply = json.loads(result.stdout)
            self.assertEqual((reply["schema"], reply["kind"], reply["ok"]), (1, "apply", ok), scenario)
            if messages is None:
                self.assertTrue(reply["messages"], scenario)
            else:
                self.assertEqual(reply["messages"], messages, scenario)

    def test_dump_is_calm_while_an_apply_scenario_is_set(self):
        calm = self.names(self.dump())
        self.assertEqual(self.names(self.dump(scenario="applyfail")), calm)

    def test_unlimit_always_succeeds(self):
        for scenario in (None, "applyfail", "critical"):
            reply = json.loads(self.run_mock("unlimit", "app-x@.service", scenario=scenario).stdout)
            self.assertEqual((reply["kind"], reply["ok"]), ("unlimit", True), scenario)

    def test_unknown_command_is_a_usage_error(self):
        result = self.run_mock("frobnicate")
        self.assertEqual(result.returncode, 2)
        self.assertIn("usage", result.stderr)

    def test_works_through_a_symlink_from_any_directory(self):
        # "Helper command" may point at a link in ~/bin; the fixtures are
        # found from the script's real location, not from $PWD or the link.
        link = self.cache / "cgwatch-cli"
        link.symlink_to(MOCK)
        env = dict(os.environ, XDG_CACHE_HOME=str(self.cache))
        result = subprocess.run([str(link), "dump"], env=env, cwd="/",
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["kind"], "dump")

    def test_holds_no_path_into_anyones_home(self):
        self.assertNotRegex(MOCK.read_text(), r"/home/|/Users/")

    def test_every_scenario_the_readme_lists_is_one_the_script_knows(self):
        readme = README.read_text()
        self.assertIn("\nScenarios:", readme, "README no longer has the mock mode scenario list")
        # The list is one paragraph: "Scenarios: `calm`, `warning`, ...".
        listed = readme.split("\nScenarios:", 1)[1].split("\n\n", 1)[0]
        documented = set(re.findall(r"`([a-z]+)`", listed))
        documented -= {"apply", "unlimit"}      # commands named in the prose
        self.assertGreaterEqual(len(documented), 10, documented)
        script = MOCK.read_text()
        known = set(re.findall(r"^\s+([a-z|]+)\)", script, flags=re.M))
        known = {name for group in known for name in group.split("|")}
        self.assertEqual(documented - known - {"calm"}, set())
        self.assertIn("fixture=calm", script)


if __name__ == "__main__":
    unittest.main()
