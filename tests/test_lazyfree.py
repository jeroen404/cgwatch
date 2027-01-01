"""Unit tests for cgwatch.lazyfree (MADV_FREE accounting).

Everything runs against a fake /proc and a fake cgroup directory under a
temp dir, with XDG_RUNTIME_DIR pointed at another temp dir: no test reads a
real process or touches the real cache file.
"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cgwatch.lazyfree as lazyfree


def _rollup(lazyfree_kb=None):
    lines = ["55d0c0000000-7ffd0e5fe000 ---p 00000000 00:00 0    [rollup]",
             "Rss:              812340 kB",
             "Anonymous:        650000 kB"]
    if lazyfree_kb is not None:
        lines.append(f"LazyFree:         {lazyfree_kb:>8} kB")
    lines.append("Swap:                  0 kB")
    return "\n".join(lines) + "\n"


class _FakeSystem(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.proc = base / "proc"
        self.proc.mkdir()
        self.runtime = base / "run"
        self.runtime.mkdir()
        self.cg = base / "cgroup" / "app-firefox@abc.service"
        self.cg.mkdir(parents=True)
        (self.cg / "cgroup.procs").write_text("")
        for patcher in (
            mock.patch.object(lazyfree, "PROC_PATH", str(self.proc)),
            mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.runtime)}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.cache = self.runtime / "cgwatch" / "lazyfree.json"

    def add_process(self, pid, lazyfree_kb, cgroup_dir=None):
        d = self.proc / str(pid)
        d.mkdir()
        (d / "smaps_rollup").write_text(_rollup(lazyfree_kb))
        procs = (cgroup_dir or self.cg) / "cgroup.procs"
        existing = procs.read_text() if procs.exists() else ""
        procs.write_text(existing + f"{pid}\n")


class MeasureTests(_FakeSystem):
    def test_sums_lazyfree_of_every_process_in_bytes(self):
        self.add_process(100, 2048)
        self.add_process(101, 1024)
        self.assertEqual(lazyfree.measure(str(self.cg)), 3072 * 1024)

    def test_includes_processes_in_child_cgroups(self):
        self.add_process(100, 1000)
        child = self.cg / "tab-1"
        child.mkdir()
        self.add_process(200, 500, cgroup_dir=child)
        self.assertEqual(lazyfree.measure(str(self.cg)), 1500 * 1024)

    def test_process_without_a_lazyfree_line_counts_zero(self):
        self.add_process(100, None)
        self.add_process(101, 4)
        self.assertEqual(lazyfree.measure(str(self.cg)), 4 * 1024)

    def test_process_that_is_gone_counts_zero(self):
        # Listed in cgroup.procs, exited before its smaps_rollup was opened.
        (self.cg / "cgroup.procs").write_text("999\n")
        self.add_process(100, 8)
        self.assertEqual(lazyfree.measure(str(self.cg)), 8 * 1024)

    def test_unparsable_rollup_counts_zero(self):
        self.add_process(100, 8)
        (self.proc / "100" / "smaps_rollup").write_text("LazyFree: lots kB\n")
        self.assertEqual(lazyfree.measure(str(self.cg)), 0)

    def test_empty_cgroup_is_zero(self):
        self.assertEqual(lazyfree.measure(str(self.cg)), 0)

    def test_missing_cgroup_is_zero(self):
        self.assertEqual(lazyfree.measure(str(self.cg) + "-gone"), 0)

    def test_stops_when_the_budget_is_used_up_and_keeps_the_partial_sum(self):
        # A partial sum is a lower bound: safe, it only makes usage read high.
        self.add_process(100, 10)
        self.add_process(101, 20)
        self.add_process(102, 40)
        self.assertEqual(lazyfree.measure(str(self.cg), budget_sec=0), 10 * 1024)


class GetTests(_FakeSystem):
    def test_measures_and_remembers(self):
        self.add_process(100, 2048)
        with mock.patch.object(lazyfree.time, "time", return_value=1000.0):
            self.assertEqual(lazyfree.get(str(self.cg)), 2048 * 1024)
        self.assertEqual(json.loads(self.cache.read_text()),
                         {str(self.cg): [1000.0, 2048 * 1024]})

    def test_fresh_entry_is_returned_without_measuring(self):
        self.add_process(100, 2048)
        with mock.patch.object(lazyfree.time, "time", return_value=1000.0):
            lazyfree.get(str(self.cg))
        with mock.patch.object(lazyfree.time, "time",
                               return_value=1000.0 + lazyfree.REFRESH_SEC - 1), \
             mock.patch.object(lazyfree, "measure") as measure:
            self.assertEqual(lazyfree.get(str(self.cg)), 2048 * 1024)
        measure.assert_not_called()

    def test_entry_is_measured_again_once_it_is_too_old(self):
        self.add_process(100, 2048)
        with mock.patch.object(lazyfree.time, "time", return_value=1000.0):
            lazyfree.get(str(self.cg))
        (self.proc / "100" / "smaps_rollup").write_text(_rollup(16))
        later = 1000.0 + lazyfree.REFRESH_SEC
        with mock.patch.object(lazyfree.time, "time", return_value=later):
            self.assertEqual(lazyfree.get(str(self.cg)), 16 * 1024)
        self.assertEqual(json.loads(self.cache.read_text())[str(self.cg)],
                         [later, 16 * 1024])

    def test_entry_from_the_future_is_measured_again(self):
        # Clock was set back: the entry must not stay "fresh" for hours.
        self.add_process(100, 16)
        self.cache.parent.mkdir()
        self.cache.write_text(json.dumps({str(self.cg): [5000.0, 999999]}))
        with mock.patch.object(lazyfree.time, "time", return_value=1000.0):
            self.assertEqual(lazyfree.get(str(self.cg)), 16 * 1024)

    def test_refresh_is_claimed_before_it_is_paid_for(self):
        # While one process measures, another asking for the same cgroup must
        # find a fresh entry (the previous value) instead of measuring too.
        self.cache.parent.mkdir()
        self.cache.write_text(json.dumps({str(self.cg): [1000.0, 777]}))
        later = 1000.0 + lazyfree.REFRESH_SEC + 5
        seen = {}

        def fake_measure(cgroup_dir):
            seen["during"] = json.loads(self.cache.read_text())[cgroup_dir]
            return 4096

        with mock.patch.object(lazyfree.time, "time", return_value=later), \
             mock.patch.object(lazyfree, "measure", side_effect=fake_measure):
            self.assertEqual(lazyfree.get(str(self.cg)), 4096)
        self.assertEqual(seen["during"], [later, 777])
        self.assertEqual(json.loads(self.cache.read_text())[str(self.cg)], [later, 4096])

    def test_claim_does_not_carry_a_value_that_is_long_out_of_date(self):
        self.cache.parent.mkdir()
        self.cache.write_text(json.dumps({str(self.cg): [1000.0, 777]}))
        later = 1000.0 + 2 * lazyfree.REFRESH_SEC
        seen = {}

        def fake_measure(cgroup_dir):
            seen["during"] = json.loads(self.cache.read_text())[cgroup_dir]
            return 4096

        with mock.patch.object(lazyfree.time, "time", return_value=later), \
             mock.patch.object(lazyfree, "measure", side_effect=fake_measure):
            lazyfree.get(str(self.cg))
        self.assertEqual(seen["during"], [later, 0])

    def test_none_and_no_measurement_without_a_runtime_dir(self):
        self.add_process(100, 2048)
        with mock.patch.dict(os.environ), mock.patch.object(lazyfree, "measure") as measure:
            del os.environ["XDG_RUNTIME_DIR"]
            self.assertIsNone(lazyfree.get(str(self.cg)))
        measure.assert_not_called()

    def test_none_and_no_measurement_when_the_cache_cannot_be_written(self):
        # Nowhere to remember the result: measuring on every poll instead
        # would cost half a second of CPU each time for a big browser.
        self.add_process(100, 2048)
        blocker = self.runtime / "not-a-dir"
        blocker.write_text("")
        with mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(blocker)}), \
             mock.patch.object(lazyfree, "measure") as measure:
            self.assertIsNone(lazyfree.get(str(self.cg)))
        measure.assert_not_called()

    def test_unreadable_cache_file_is_replaced(self):
        self.add_process(100, 4)
        self.cache.parent.mkdir()
        for garbage in ("{not json", "[1, 2, 3]", json.dumps({str(self.cg): "soon"})):
            self.cache.write_text(garbage)
            with mock.patch.object(lazyfree.time, "time", return_value=1000.0):
                self.assertEqual(lazyfree.get(str(self.cg)), 4 * 1024)
            self.assertEqual(json.loads(self.cache.read_text()),
                             {str(self.cg): [1000.0, 4 * 1024]})

    def test_keeps_other_cgroups_and_drops_the_ones_that_are_gone(self):
        other = self.cg.parent / "app-slack@def.service"
        other.mkdir()
        gone = str(self.cg.parent / "app-closed@123.service")
        self.cache.parent.mkdir()
        self.cache.write_text(json.dumps({str(other): [990.0, 5], gone: [990.0, 6]}))
        self.add_process(100, 4)
        with mock.patch.object(lazyfree.time, "time", return_value=1000.0):
            lazyfree.get(str(self.cg))
        self.assertEqual(json.loads(self.cache.read_text()),
                         {str(other): [990.0, 5], str(self.cg): [1000.0, 4 * 1024]})

    def test_leaves_no_temp_file_behind(self):
        self.add_process(100, 4)
        lazyfree.get(str(self.cg))
        self.assertEqual(sorted(p.name for p in self.cache.parent.iterdir()),
                         ["lazyfree.json"])


if __name__ == "__main__":
    unittest.main()
