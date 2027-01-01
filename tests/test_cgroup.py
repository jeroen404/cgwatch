"""Unit tests for cgwatch.cgroup (the sysfs read layer).

Follows the established pattern from tests/test_jsonapi.py: build a fake
sysfs tree under a TemporaryDirectory (dirs with memory.max/current,
cpu.max/stat files) and monkeypatch cgwatch.cgroup.SYSFS_CGROUP_PATH. No
real /sys/fs/cgroup access, no subprocesses.
"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cgwatch.cgroup as cgroup

# The sorted-order tests below wrap cgroup._list_child_dirs (the one place
# the tree reads a directory). They must call through this saved reference
# (captured before any patching) instead of the by-then-patched attribute,
# or the lambda would recurse into its own mock.
_real_list_child_dirs = cgroup._list_child_dirs


def _write_cgroup(root: Path, rel_path: str, *, memory_max=None, memory_current=None,
                   cpu_max=None, cpu_stat=None, memory_stat=None) -> Path:
    """Create a fake cgroup directory at root/rel_path.

    Only writes the files whose value is given (None means "leave that
    file absent", exercising the FileNotFoundError fallback paths).
    `rel_path` may contain '/' to create nested cgroups directly (for
    tree-traversal tests) without going through CGroup.build_subtree.
    """
    d = root / rel_path
    d.mkdir(parents=True, exist_ok=True)
    if memory_max is not None:
        (d / "memory.max").write_text(memory_max)
    if memory_current is not None:
        (d / "memory.current").write_text(memory_current)
    if cpu_max is not None:
        (d / "cpu.max").write_text(cpu_max)
    if cpu_stat is not None:
        lines = "\n".join(f"{k} {v}" for k, v in cpu_stat.items()) + "\n"
        (d / "cpu.stat").write_text(lines)
    if memory_stat is not None:
        lines = "\n".join(f"{k} {v}" for k, v in memory_stat.items()) + "\n"
        (d / "memory.stat").write_text(lines)
    return d


class MemoryGettersTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._patch = mock.patch.object(cgroup, "SYSFS_CGROUP_PATH", str(self.root))
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def test_memory_limit_max(self):
        _write_cgroup(self.root, "user.slice/app-a.service", memory_max="max", memory_current="0")
        cg = cgroup.CGroup("app-a.service", parent=cgroup.CGroup("user.slice"))
        self.assertEqual(cg.get_memory_limit(), "max")
        self.assertFalse(cg.has_memory_limit())

    def test_memory_limit_numeric(self):
        _write_cgroup(self.root, "user.slice/app-b.service",
                      memory_max="2147483648", memory_current="1073741824")
        cg = cgroup.CGroup("app-b.service", parent=cgroup.CGroup("user.slice"))
        self.assertEqual(cg.get_memory_limit(), "2147483648")
        self.assertTrue(cg.has_memory_limit())
        self.assertEqual(cg.get_current_memory_usage(), "1073741824")
        self.assertAlmostEqual(cg.get_percent_memory_usage(), 50.0)

    def test_memory_limit_missing_file_defaults_to_max(self):
        _write_cgroup(self.root, "user.slice/app-c.service")  # no files at all
        cg = cgroup.CGroup("app-c.service", parent=cgroup.CGroup("user.slice"))
        self.assertEqual(cg.get_memory_limit(), "max")
        self.assertEqual(cg.get_current_memory_usage(), "0")

    def test_percent_usage_zero_when_limit_is_zero(self):
        _write_cgroup(self.root, "user.slice/app-d.service", memory_max="0", memory_current="0")
        cg = cgroup.CGroup("app-d.service", parent=cgroup.CGroup("user.slice"))
        self.assertEqual(cg.get_percent_memory_usage(), 0.0)

    def test_percent_usage_zero_when_limit_is_max(self):
        _write_cgroup(self.root, "user.slice/app-e.service", memory_max="max", memory_current="500")
        cg = cgroup.CGroup("app-e.service", parent=cgroup.CGroup("user.slice"))
        self.assertEqual(cg.get_percent_memory_usage(), 0.0)


class MemoryCacheTests(unittest.TestCase):
    """get_memory_cache / get_effective_memory_usage / the now-cache-free
    get_percent_memory_usage."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._patch = mock.patch.object(cgroup, "SYSFS_CGROUP_PATH", str(self.root))
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def test_get_memory_cache_is_file_minus_shmem(self):
        # "file" includes tmpfs/shared memory, which is not droppable cache.
        _write_cgroup(
            self.root, "user.slice/app-a.service",
            memory_max="max", memory_current="0",
            memory_stat={"anon": "361000000", "file": "6200000000", "shmem": "1000000"},
        )
        cg = cgroup.CGroup("app-a.service", parent=cgroup.CGroup("user.slice"))
        self.assertEqual(cg.get_memory_cache(), 6200000000 - 1000000)

    def test_get_memory_cache_is_whole_file_when_shmem_line_missing(self):
        _write_cgroup(
            self.root, "user.slice/app-a2.service",
            memory_max="max", memory_current="0",
            memory_stat={"anon": "361000000", "file": "6200000000"},
        )
        cg = cgroup.CGroup("app-a2.service", parent=cgroup.CGroup("user.slice"))
        self.assertEqual(cg.get_memory_cache(), 6200000000)

    def test_get_memory_cache_reads_shmem_listed_before_file(self):
        _write_cgroup(
            self.root, "user.slice/app-a3.service",
            memory_max="max", memory_current="0",
            memory_stat={"shmem": "300", "anon": "5", "file": "1000"},
        )
        cg = cgroup.CGroup("app-a3.service", parent=cgroup.CGroup("user.slice"))
        self.assertEqual(cg.get_memory_cache(), 700)

    def test_get_memory_cache_clamps_to_zero_when_shmem_exceeds_file(self):
        # The two counters are not updated atomically.
        _write_cgroup(
            self.root, "user.slice/app-a4.service",
            memory_max="max", memory_current="0",
            memory_stat={"file": "1000", "shmem": "1200"},
        )
        cg = cgroup.CGroup("app-a4.service", parent=cgroup.CGroup("user.slice"))
        self.assertEqual(cg.get_memory_cache(), 0)

    def test_get_memory_cache_ignores_similarly_named_counters(self):
        # file_mapped, shmem_thp etc. must not be mistaken for file/shmem.
        _write_cgroup(
            self.root, "user.slice/app-a5.service",
            memory_max="max", memory_current="0",
            memory_stat={"file": "1000", "file_mapped": "900", "file_dirty": "50",
                         "shmem": "100", "shmem_thp": "64", "inactive_file": "7"},
        )
        cg = cgroup.CGroup("app-a5.service", parent=cgroup.CGroup("user.slice"))
        self.assertEqual(cg.get_memory_cache(), 900)

    def test_get_memory_cache_zero_when_memory_stat_missing(self):
        _write_cgroup(self.root, "user.slice/app-b.service", memory_max="max", memory_current="0")
        cg = cgroup.CGroup("app-b.service", parent=cgroup.CGroup("user.slice"))
        self.assertEqual(cg.get_memory_cache(), 0)

    def test_get_memory_cache_zero_when_file_line_missing(self):
        _write_cgroup(
            self.root, "user.slice/app-c.service",
            memory_max="max", memory_current="0",
            memory_stat={"anon": "361000000", "shmem": "1000000"},
        )
        cg = cgroup.CGroup("app-c.service", parent=cgroup.CGroup("user.slice"))
        self.assertEqual(cg.get_memory_cache(), 0)

    def test_get_effective_memory_usage_subtracts_cache(self):
        _write_cgroup(
            self.root, "user.slice/app-d.service",
            memory_max="max", memory_current="7000000000",
            memory_stat={"anon": "361000000", "file": "6200000000", "shmem": "1000000"},
        )
        cg = cgroup.CGroup("app-d.service", parent=cgroup.CGroup("user.slice"))
        self.assertEqual(cg.get_effective_memory_usage(), 7000000000 - (6200000000 - 1000000))

    def test_get_effective_memory_usage_clamps_to_zero_when_cache_exceeds_current(self):
        # Can happen transiently on a sysfs race between the two reads.
        _write_cgroup(
            self.root, "user.slice/app-e.service",
            memory_max="max", memory_current="100",
            memory_stat={"file": "500"},
        )
        cg = cgroup.CGroup("app-e.service", parent=cgroup.CGroup("user.slice"))
        self.assertEqual(cg.get_effective_memory_usage(), 0)

    def test_percent_memory_usage_is_cache_free(self):
        # VLC-shaped: 6.6G current, 6.2G of which is page cache -> effective
        # ~0.4G, a low percent against a 7G limit despite current sitting
        # near the limit.
        current = 6_600_000_000
        cache = 6_200_000_000
        limit = 7_000_000_000
        _write_cgroup(
            self.root, "user.slice/app-vlc.service",
            memory_max=str(limit), memory_current=str(current),
            memory_stat={"anon": "361000000", "file": str(cache), "shmem": "2000000"},
        )
        cg = cgroup.CGroup("app-vlc.service", parent=cgroup.CGroup("user.slice"))
        effective = current - (cache - 2_000_000)
        self.assertEqual(cg.get_effective_memory_usage(), effective)
        self.assertAlmostEqual(cg.get_percent_memory_usage(), (effective / limit) * 100)
        self.assertLess(cg.get_percent_memory_usage(), 10.0)

    def test_percent_memory_usage_counts_shared_memory(self):
        # Shared-memory-heavy app: 9G current against a 10G limit, of which
        # 8.5G is "file" -- but 8G of that is shmem, which cannot be dropped.
        # Only the 0.5G of real page cache comes off: 85%, not 5%.
        current = 9_000_000_000
        limit = 10_000_000_000
        _write_cgroup(
            self.root, "user.slice/app-shm.service",
            memory_max=str(limit), memory_current=str(current),
            memory_stat={"anon": "500000000", "file": "8500000000", "shmem": "8000000000"},
        )
        cg = cgroup.CGroup("app-shm.service", parent=cgroup.CGroup("user.slice"))
        self.assertEqual(cg.get_memory_cache(), 500_000_000)
        self.assertEqual(cg.get_effective_memory_usage(), 8_500_000_000)
        self.assertAlmostEqual(cg.get_percent_memory_usage(), 85.0)

    def test_percent_memory_usage_still_zero_when_limit_is_max(self):
        _write_cgroup(
            self.root, "user.slice/app-f.service",
            memory_max="max", memory_current="1000",
            memory_stat={"file": "200"},
        )
        cg = cgroup.CGroup("app-f.service", parent=cgroup.CGroup("user.slice"))
        self.assertEqual(cg.get_percent_memory_usage(), 0.0)

    def test_percent_memory_usage_still_zero_when_limit_is_zero(self):
        _write_cgroup(
            self.root, "user.slice/app-g.service",
            memory_max="0", memory_current="1000",
            memory_stat={"file": "200"},
        )
        cg = cgroup.CGroup("app-g.service", parent=cgroup.CGroup("user.slice"))
        self.assertEqual(cg.get_percent_memory_usage(), 0.0)


class LazyFreeTests(unittest.TestCase):
    """Memory handed back with MADV_FREE comes off the usage figure, by the
    measured amount (cgwatch.lazyfree, mocked here), never by more than the
    cgroup's own counters allow, and only where it is worth measuring."""

    G = 1_000_000_000

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._patch = mock.patch.object(cgroup, "SYSFS_CGROUP_PATH", str(self.root))
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def _firefox(self, *, memory_max=None, inactive_file=4_900_000_000, active_file=1_300_000_000):
        # Firefox-shaped: 17G charged; 1.5G "file" of which 0.5G is shmem, so
        # 1G page cache; 6.2G on the file list, so 5.2G of it is not page
        # cache: memory that was lazily freed at some point.
        _write_cgroup(
            self.root, "user.slice/app-firefox@abc.service",
            memory_max=str(40 * self.G) if memory_max is None else memory_max,
            memory_current=str(17 * self.G),
            memory_stat={"anon": str(15 * self.G), "file": "1500000000", "shmem": "500000000",
                         "inactive_file": str(inactive_file), "active_file": str(active_file)},
        )
        return cgroup.CGroup("app-firefox@abc.service", parent=cgroup.CGroup("user.slice"))

    def test_measured_lazyfree_comes_off_usage_and_percent(self):
        cg = self._firefox()
        with mock.patch.object(cgroup.lazyfree, "get", return_value=2_700_000_000) as get:
            self.assertEqual(cg.get_memory_lazyfree(), 2_700_000_000)
            self.assertEqual(cg.get_memory_cache(), 1 * self.G)
            self.assertEqual(cg.get_effective_memory_usage(), 13_300_000_000)
            self.assertAlmostEqual(cg.get_percent_memory_usage(), 33.25)
        get.assert_called_with(str(self.root / "user.slice" / "app-firefox@abc.service"))

    def test_pages_the_app_reused_stay_counted(self):
        # The counters alone would allow 5.2G; 2.5G of that was written to
        # again and is live data. Only what was measured comes off.
        cg = self._firefox()
        with mock.patch.object(cgroup.lazyfree, "get", return_value=2_700_000_000):
            self.assertGreater(cg.get_effective_memory_usage(), 17 * self.G - 1 * self.G - 5_200_000_000)

    def test_never_more_than_the_file_list_holds_beyond_page_cache(self):
        # A stale or foreign measurement (processes that moved cgroups keep
        # their old pages charged elsewhere) cannot take off more than this
        # cgroup's own counters allow.
        cg = self._firefox()
        with mock.patch.object(cgroup.lazyfree, "get", return_value=9 * self.G):
            self.assertEqual(cg.get_memory_lazyfree(), 5_200_000_000)
            self.assertEqual(cg.get_effective_memory_usage(), 17 * self.G - 1 * self.G - 5_200_000_000)

    def test_not_measured_when_it_could_not_move_the_percentage(self):
        # 1.3G on the file list, 1G of it page cache: 0.3G could be lazily
        # freed, under 1% of the 40G limit. Not worth a page-table walk.
        cg = self._firefox(inactive_file=1_000_000_000, active_file=300_000_000)
        with mock.patch.object(cgroup.lazyfree, "get") as get:
            self.assertEqual(cg.get_memory_lazyfree(), 0)
            self.assertEqual(cg.get_effective_memory_usage(), 16 * self.G)
        get.assert_not_called()

    def test_measured_from_one_percent_of_the_limit(self):
        cg = self._firefox(inactive_file=1_000_000_000, active_file=400_000_000)
        with mock.patch.object(cgroup.lazyfree, "get", return_value=123) as get:
            self.assertEqual(cg.get_memory_lazyfree(), 123)
        get.assert_called_once()

    def test_page_cache_alone_never_triggers_a_measurement(self):
        # VLC-shaped: a file list full of page cache and nothing else.
        _write_cgroup(
            self.root, "user.slice/app-vlc.service",
            memory_max="7000000000", memory_current="6600000000",
            memory_stat={"anon": "361000000", "file": "6200000000", "shmem": "0",
                         "inactive_file": "5000000000", "active_file": "1200000000"},
        )
        cg = cgroup.CGroup("app-vlc.service", parent=cgroup.CGroup("user.slice"))
        with mock.patch.object(cgroup.lazyfree, "get") as get:
            self.assertEqual(cg.get_effective_memory_usage(), 400_000_000)
        get.assert_not_called()

    def test_not_measured_without_a_memory_limit(self):
        cg = self._firefox(memory_max="max")
        with mock.patch.object(cgroup.lazyfree, "get") as get:
            self.assertEqual(cg.get_memory_lazyfree(), 0)
            self.assertEqual(cg.get_effective_memory_usage(), 16 * self.G)
        get.assert_not_called()

    def test_counts_as_used_when_it_cannot_be_measured(self):
        cg = self._firefox()
        with mock.patch.object(cgroup.lazyfree, "get", return_value=None):
            self.assertEqual(cg.get_memory_lazyfree(), 0)
            self.assertEqual(cg.get_effective_memory_usage(), 16 * self.G)

    def test_file_list_counters_missing_means_nothing_to_measure(self):
        _write_cgroup(
            self.root, "user.slice/app-old.service",
            memory_max="10000000000", memory_current="9000000000",
            memory_stat={"anon": "8000000000", "file": "1000000000", "shmem": "0"},
        )
        cg = cgroup.CGroup("app-old.service", parent=cgroup.CGroup("user.slice"))
        with mock.patch.object(cgroup.lazyfree, "get") as get:
            self.assertEqual(cg.get_effective_memory_usage(), 8_000_000_000)
        get.assert_not_called()


class CpuQuotumTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._patch = mock.patch.object(cgroup, "SYSFS_CGROUP_PATH", str(self.root))
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def test_cpu_quota_max(self):
        _write_cgroup(self.root, "user.slice/app-a.service", cpu_max="max 100000")
        cg = cgroup.CGroup("app-a.service", parent=cgroup.CGroup("user.slice"))
        self.assertEqual(cg.get_cpu_quotum(), "max")
        self.assertFalse(cg.has_cpu_quota())

    def test_cpu_quota_numeric(self):
        _write_cgroup(self.root, "user.slice/app-b.service", cpu_max="200000 100000")
        cg = cgroup.CGroup("app-b.service", parent=cgroup.CGroup("user.slice"))
        self.assertEqual(cg.get_cpu_quotum(), 200.0)
        self.assertTrue(cg.has_cpu_quota())

    def test_cpu_quota_missing_file_defaults_to_max(self):
        _write_cgroup(self.root, "user.slice/app-c.service")
        cg = cgroup.CGroup("app-c.service", parent=cgroup.CGroup("user.slice"))
        self.assertEqual(cg.get_cpu_quotum(), "max")


class CpuStatTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._patch = mock.patch.object(cgroup, "SYSFS_CGROUP_PATH", str(self.root))
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def test_cpu_stat_parses_all_fields(self):
        stat = {
            "usage_usec": "212910650", "user_usec": "141909552", "system_usec": "71001097",
            "nice_usec": "0", "nr_periods": "196783", "nr_throttled": "311",
            "throttled_usec": "89540730", "nr_bursts": "0", "burst_usec": "0",
        }
        _write_cgroup(self.root, "user.slice/app-a.service", cpu_stat=stat)
        cg = cgroup.CGroup("app-a.service", parent=cgroup.CGroup("user.slice"))
        self.assertEqual(cg.get_cpu_stat(), stat)

    def test_cpu_stat_missing_file_returns_empty_dict(self):
        _write_cgroup(self.root, "user.slice/app-b.service")
        cg = cgroup.CGroup("app-b.service", parent=cgroup.CGroup("user.slice"))
        self.assertEqual(cg.get_cpu_stat(), {})


class ShortNameTests(unittest.TestCase):
    """No sysfs needed -- get_short_name() only looks at .name."""

    def test_template_instance_strips_at_and_app_prefix(self):
        cg = cgroup.CGroup("app-firefox@abc123.service")
        self.assertEqual(cg.get_short_name(), "firefox")

    def test_escaped_dash_unescaped(self):
        cg = cgroup.CGroup("app-firefox\\x2desr@abc123.service")
        self.assertEqual(cg.get_short_name(), "firefox-esr")

    def test_app_prefix_stripped_without_instance(self):
        cg = cgroup.CGroup("app-standalone.service")
        self.assertEqual(cg.get_short_name(), "standalone.service")

    def test_no_at_no_app_prefix_unchanged(self):
        cg = cgroup.CGroup("syncthing.service")
        self.assertEqual(cg.get_short_name(), "syncthing.service")

    def test_at_without_app_prefix(self):
        cg = cgroup.CGroup("getty@tty1.service")
        self.assertEqual(cg.get_short_name(), "getty")

    def test_template_form_shortens_like_an_instance(self):
        self.assertEqual(cgroup.short_unit_name("app-firefox\\x2desr@.service"), "firefox-esr")
        self.assertEqual(cgroup.short_unit_name("app-com.google.Chrome-.scope"), "com.google.Chrome")

    def test_scope_strips_app_prefix_and_pid_and_is_tagged(self):
        cg = cgroup.CGroup("app-com.google.Chrome-1234.scope")
        self.assertEqual(cg.get_short_name(), "com.google.Chrome (scope)")

    def test_scope_escaped_dash_unescaped(self):
        cg = cgroup.CGroup("app-signal\\x2ddesktop-77.scope")
        self.assertEqual(cg.get_short_name(), "signal-desktop (scope)")

    def test_scope_without_trailing_pid(self):
        cg = cgroup.CGroup("run-p12-i34.scope")
        self.assertEqual(cg.get_short_name(), "run-p12-i34 (scope)")

    def test_followed_scope_is_named_after_its_owner(self):
        # Spotify's main process lives in a scope called "…chromium.Chromium…".
        cg = cgroup.CGroup("app-org.chromium.Chromium-1420.scope")
        with mock.patch.object(cgroup.os, "getxattr", return_value=b"app-spotify@.service") as getx:
            self.assertEqual(cg.get_owner_unit(), "app-spotify@.service")
            self.assertEqual(cg.get_short_name(), "spotify (scope)")
        getx.assert_called_with(cg.get_sysfs_path(), "user.cgwatch_owner")

    def test_scope_without_owner_mark_falls_back_to_its_own_name(self):
        cg = cgroup.CGroup("app-org.chromium.Chromium-1420.scope")
        with mock.patch.object(cgroup.os, "getxattr", side_effect=OSError(61, "No data available")):
            self.assertIsNone(cg.get_owner_unit())
            self.assertEqual(cg.get_short_name(), "org.chromium.Chromium (scope)")

    def test_service_name_never_reads_the_owner_mark(self):
        cg = cgroup.CGroup("app-firefox@abc123.service")
        with mock.patch.object(cgroup.os, "getxattr", side_effect=AssertionError("not for services")):
            self.assertEqual(cg.get_short_name(), "firefox")


class ChildDirListingTests(unittest.TestCase):
    """get_sysfs_children(): child cgroups are the sub-directories; the
    control files next to them are not, and a vanished cgroup has none."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        p = mock.patch.object(cgroup, "SYSFS_CGROUP_PATH", str(self.root))
        p.start()
        self.addCleanup(p.stop)

    def test_only_directories_are_children(self):
        _write_cgroup(self.root, "user.slice/a.service")
        _write_cgroup(self.root, "user.slice/b.scope")
        _write_cgroup(self.root, "user.slice")
        cg = cgroup.CGroup("user.slice")
        self.assertEqual(sorted(cg.get_sysfs_children()), ["a.service", "b.scope"])

    def test_missing_cgroup_has_no_children(self):
        self.assertEqual(cgroup.CGroup("gone.slice").get_sysfs_children(), [])

    def test_path_that_is_a_file_has_no_children(self):
        (self.root / "notadir").write_text("")
        self.assertEqual(cgroup.CGroup("notadir").get_sysfs_children(), [])


class CGroupTreeBuildAndTraversalTests(unittest.TestCase):
    """Builds a real multi-level fake sysfs tree and verifies build_tree()
    + _walk()/all_cgroups() perform a pre-order depth-first traversal in
    child-list (i.e. directory listing) order.

    Directory listing order isn't guaranteed by the filesystem, and
    get_sysfs_children() doesn't sort -- so to test the *traversal
    algorithm's* order-preserving property deterministically (rather
    than accidentally depending on filesystem order, which is not part
    of the algorithm's contract), cgroup._list_child_dirs is wrapped to
    return a fixed, known (sorted) order for the duration of this test.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

        # test-tree.slice/
        #   alpha.service/
        #     beta.service/      (nested two levels deep)
        #   gamma.service/
        _write_cgroup(self.root, "test-tree.slice/alpha.service/beta.service",
                      memory_max="max", cpu_max="max 100000")
        _write_cgroup(self.root, "test-tree.slice/gamma.service",
                      memory_max="max", cpu_max="max 100000")
        # alpha.service itself also needs the standard files.
        _write_cgroup(self.root, "test-tree.slice/alpha.service",
                      memory_max="max", cpu_max="max 100000")
        _write_cgroup(self.root, "test-tree.slice",
                      memory_max="max", cpu_max="max 100000")

        self._patches = [
            mock.patch.object(cgroup, "SYSFS_CGROUP_PATH", str(self.root)),
            mock.patch.object(cgroup, "_list_child_dirs", side_effect=lambda path: sorted(_real_list_child_dirs(path))),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)

    def test_build_tree_and_preorder_traversal_order(self):
        tree = cgroup.CGroupTree("test-tree.slice")
        names = [cg.name for cg in tree.all_cgroups()]
        self.assertEqual(names, ["test-tree.slice", "alpha.service", "beta.service", "gamma.service"])

    def test_map_cgroups_applies_func_in_same_order(self):
        tree = cgroup.CGroupTree("test-tree.slice")
        self.assertEqual(
            tree.map_cgroups(lambda cg: cg.name),
            ["test-tree.slice", "alpha.service", "beta.service", "gamma.service"],
        )

    def test_filter_cgroups_preserves_traversal_order(self):
        tree = cgroup.CGroupTree("test-tree.slice")
        matches = tree.filter_cgroups(lambda cg: cg.name != "test-tree.slice")
        self.assertEqual([cg.name for cg in matches], ["alpha.service", "beta.service", "gamma.service"])


class LimitedCGroupFilteringTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

        _write_cgroup(self.root, "user.slice", memory_max="max", cpu_max="max 100000")
        # memory-limited only
        _write_cgroup(self.root, "user.slice/app-mem.service",
                      memory_max="100000000", cpu_max="max 100000")
        # cpu-limited only
        _write_cgroup(self.root, "user.slice/app-cpu.service",
                      memory_max="max", cpu_max="50000 100000")
        # both limited
        _write_cgroup(self.root, "user.slice/app-both.service",
                      memory_max="200000000", cpu_max="75000 100000")
        # neither
        _write_cgroup(self.root, "user.slice/app-free.service",
                      memory_max="max", cpu_max="max 100000")

        self._patches = [
            mock.patch.object(cgroup, "SYSFS_CGROUP_PATH", str(self.root)),
            mock.patch.object(cgroup, "_list_child_dirs", side_effect=lambda path: sorted(_real_list_child_dirs(path))),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)

    def test_get_memory_limited_cgroups(self):
        tree = cgroup.CGroupTree("user.slice")
        names = {cg.name for cg in tree.get_memory_limited_cgroups()}
        self.assertEqual(names, {"app-mem.service", "app-both.service"})

    def test_get_cpu_limited_cgroups(self):
        tree = cgroup.CGroupTree("user.slice")
        names = {cg.name for cg in tree.get_cpu_limited_cgroups()}
        self.assertEqual(names, {"app-cpu.service", "app-both.service"})


class CGroupCPUUsageHistoryTests(unittest.TestCase):
    """Direct delta-math tests (Python side); see tests/test_parity.py for
    the cross-language guard against plasmoid/contents/ui/logic.js."""

    def _history(self):
        return cgroup.CGroupCPUUsageHistory(cgroup.CGroup("dummy"))

    def test_first_sample_returns_zero_not_error(self):
        h = self._history()
        h.refresh({"usage_usec": "100", "nr_periods": "1", "nr_throttled": "0"})
        self.assertEqual(h.get_last_cpu_usage_percent(), 0.0)
        self.assertEqual(h.throttled_since_last(), 0)

    def test_normal_delta(self):
        h = self._history()
        h.refresh({"usage_usec": "1000000", "nr_periods": "100", "nr_throttled": "10"})
        h.refresh({"usage_usec": "1350000", "nr_periods": "105", "nr_throttled": "14"})
        self.assertAlmostEqual(h.get_last_cpu_usage_percent(), 70.0)
        self.assertEqual(h.throttled_since_last(), 4)

    def test_no_periods_elapsed_is_zero(self):
        h = self._history()
        h.refresh({"usage_usec": "100", "nr_periods": "50", "nr_throttled": "5"})
        h.refresh({"usage_usec": "100", "nr_periods": "50", "nr_throttled": "5"})
        self.assertEqual(h.get_last_cpu_usage_percent(), 0.0)
        self.assertEqual(h.throttled_since_last(), 0)

    def test_periods_counter_reset_folds_to_zero_percent(self):
        h = self._history()
        h.refresh({"usage_usec": "200", "nr_periods": "80", "nr_throttled": "20"})
        h.refresh({"usage_usec": "100", "nr_periods": "70", "nr_throttled": "12"})
        self.assertEqual(h.get_last_cpu_usage_percent(), 0.0)
        # throttled_since_last() clamps a negative diff (nr_throttled counter
        # reset on service restart) to 0, matching logic.js's throttledDelta().
        self.assertEqual(h.throttled_since_last(), 0)

    def test_history_trims_to_max_length(self):
        h = cgroup.CGroupCPUUsageHistory(cgroup.CGroup("dummy"), max_length=3)
        for i in range(5):
            h.refresh({"usage_usec": str(i), "nr_periods": str(i), "nr_throttled": str(i)})
        self.assertEqual(len(h.usage_history), 3)
        self.assertEqual(h.usage_history[0]["nr_periods"], "2")
        self.assertEqual(h.usage_history[-1]["nr_periods"], "4")


if __name__ == "__main__":
    unittest.main()
