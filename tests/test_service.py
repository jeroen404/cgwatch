"""Unit tests for cgwatch.service: the resolve/validate/apply decision
logic (resolve_and_apply/apply_limits), the candidate-listing helpers
(limited_templates/candidate_service_names/candidate_services), scope
units (naming, drop-in section), and following a service's limits onto
the scope its main process escaped into.

Follows the established pattern from tests/test_jsonapi.py: a fake
sysfs tree under a TemporaryDirectory plus a monkeypatched
cgwatch.cgroup.SYSFS_CGROUP_PATH, and service.* functions that would
otherwise shell out (list_running_units/get_description/
find_running_instance/unit_exists/ServiceManager) are stubbed so
nothing real is ever invoked.
"""

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import cgwatch.cgroup as cgroup
import cgwatch.service as service


def _write_cgroup(root: Path, name: str, *, memory_max="max", memory_current="0",
                   cpu_max="max 100000") -> None:
    d = root / "user.slice" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "memory.max").write_text(memory_max)
    (d / "memory.current").write_text(memory_current)
    (d / "cpu.max").write_text(cpu_max)


class _ExplodingServiceManager:
    """Stand-in for service.ServiceManager that fails the test if
    constructed -- used to assert a short-circuit path never reaches
    the actual apply/unlimit machinery."""

    def __init__(self, *a, **kw):
        raise AssertionError("ServiceManager must not be constructed on this path")


def _ok_manager(expected_method="apply"):
    """A mock ServiceManager class whose .apply()/.unlimit() returns a
    successful ApplyResult, for exercising the success path without
    shelling out."""
    fake_result = service.ApplyResult(
        ok=True, wrote_dropin=True, reloaded=True, set_runtime=True, messages=[],
    )
    instance = mock.MagicMock()
    getattr(instance, expected_method).return_value = fake_result
    manager_class = mock.MagicMock(return_value=instance)
    return manager_class, instance


class ResolveAndApplyTests(unittest.TestCase):
    def test_service_suffix_appended_when_missing(self):
        manager_class, instance = _ok_manager()
        with mock.patch.object(service, "find_running_instance", lambda unit: "myapp.service"), \
             mock.patch.object(service, "ServiceManager", manager_class):
            outcome = service.resolve_and_apply("myapp", "2G", None)
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.unit, "myapp.service")
        instance.apply.assert_called_once_with("myapp.service", "2G", None)

    def test_already_suffixed_unit_unchanged(self):
        manager_class, instance = _ok_manager()
        with mock.patch.object(service, "find_running_instance", lambda unit: "myapp.service"), \
             mock.patch.object(service, "ServiceManager", manager_class):
            outcome = service.resolve_and_apply("myapp.service", "2G", None)
        self.assertEqual(outcome.unit, "myapp.service")

    def test_edit_true_skips_unknown_unit_rejection(self):
        manager_class, instance = _ok_manager()
        with mock.patch.object(service, "find_running_instance", lambda unit: None), \
             mock.patch.object(service, "unit_exists", lambda unit: False), \
             mock.patch.object(service, "ServiceManager", manager_class):
            outcome = service.resolve_and_apply("unknownsvc.service", "1G", None, edit=True)
        self.assertTrue(outcome.ok)
        instance.apply.assert_called_once_with("unknownsvc.service", "1G", None)

    def test_edit_false_rejects_unknown_unit(self):
        with mock.patch.object(service, "find_running_instance", lambda unit: None), \
             mock.patch.object(service, "unit_exists", lambda unit: False), \
             mock.patch.object(service, "ServiceManager", _ExplodingServiceManager):
            outcome = service.resolve_and_apply("unknownsvc.service", "1G", None, edit=False)
        self.assertFalse(outcome.ok)
        self.assertIn("doesn't know unit", outcome.error)

    def test_blank_unit_rejected_before_anything_else(self):
        with mock.patch.object(service, "find_running_instance",
                                side_effect=AssertionError("must not be called")), \
             mock.patch.object(service, "ServiceManager", _ExplodingServiceManager):
            outcome = service.resolve_and_apply("", "2G", None)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.error, "pick or type a unit name")

    def test_whitespace_only_unit_rejected(self):
        with mock.patch.object(service, "find_running_instance",
                                side_effect=AssertionError("must not be called")), \
             mock.patch.object(service, "ServiceManager", _ExplodingServiceManager):
            outcome = service.resolve_and_apply("   ", "2G", None)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.error, "pick or type a unit name")

    def test_both_mem_and_cpu_none_short_circuits(self):
        with mock.patch.object(service, "find_running_instance", lambda unit: "myapp.service"), \
             mock.patch.object(service, "ServiceManager", _ExplodingServiceManager):
            outcome = service.resolve_and_apply("myapp.service", None, None)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.error, "set at least one of MemoryMax / CPUQuota")

    def test_custom_empty_message_used(self):
        with mock.patch.object(service, "find_running_instance", lambda unit: "myapp.service"), \
             mock.patch.object(service, "ServiceManager", _ExplodingServiceManager):
            outcome = service.resolve_and_apply(
                "myapp.service", None, None, empty_message="nothing to change (both fields empty)",
            )
        self.assertEqual(outcome.error, "nothing to change (both fields empty)")

    def test_invalid_memory_value_error_prefix(self):
        with mock.patch.object(service, "find_running_instance", lambda unit: "myapp.service"), \
             mock.patch.object(service, "ServiceManager", _ExplodingServiceManager):
            outcome = service.resolve_and_apply("myapp.service", "not-a-number", None)
        self.assertFalse(outcome.ok)
        self.assertTrue(outcome.error.startswith("MemoryMax: "))
        self.assertIn("invalid memory value", outcome.error)

    def test_invalid_cpu_quota_error_prefix(self):
        with mock.patch.object(service, "find_running_instance", lambda unit: "myapp.service"), \
             mock.patch.object(service, "ServiceManager", _ExplodingServiceManager):
            outcome = service.resolve_and_apply("myapp.service", None, "not-valid")
        self.assertFalse(outcome.ok)
        self.assertTrue(outcome.error.startswith("CPUQuota: "))


class ApplyLimitsDirectTests(unittest.TestCase):
    """apply_limits() is resolve_and_apply's shared tail (parse -> both-
    None check -> ServiceManager().apply()) -- test it directly too,
    since it's also called straight from the TUI's CGModalScreen."""

    def test_both_none_uses_default_empty_message(self):
        with mock.patch.object(service, "ServiceManager", _ExplodingServiceManager):
            outcome = service.apply_limits("myapp.service", None, None)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.error, "set at least one of MemoryMax / CPUQuota")

    def test_both_blank_strings_treated_as_none(self):
        with mock.patch.object(service, "ServiceManager", _ExplodingServiceManager):
            outcome = service.apply_limits("myapp.service", "", "")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.error, "set at least one of MemoryMax / CPUQuota")

    def test_memory_error_short_circuits_before_service_manager(self):
        with mock.patch.object(service, "ServiceManager", _ExplodingServiceManager):
            outcome = service.apply_limits("myapp.service", "bogus", None)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.error, "MemoryMax: invalid memory value")

    def test_cpu_error_short_circuits_before_service_manager(self):
        with mock.patch.object(service, "ServiceManager", _ExplodingServiceManager):
            outcome = service.apply_limits("myapp.service", None, "bogus")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.error, "CPUQuota: invalid CPU quota (use e.g. 200% or max)")

    def test_success_calls_service_manager_apply_with_normalized_values(self):
        manager_class, instance = _ok_manager()
        with mock.patch.object(service, "ServiceManager", manager_class):
            outcome = service.apply_limits("myapp.service", "2G", "200%")
        self.assertTrue(outcome.ok)
        instance.apply.assert_called_once_with("myapp.service", "2G", "200%")


class CandidateListingTests(unittest.TestCase):
    """limited_templates/candidate_service_names/candidate_services over
    a fake cgroup tree -- filtering (memory OR cpu limited excluded) and
    sort order (memory_current descending)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

        # Memory-limited only -> excluded from candidates.
        _write_cgroup(self.root, "app-mem@1.service", memory_max="100000000", memory_current="1000")
        # CPU-limited only -> excluded from candidates.
        _write_cgroup(self.root, "app-cpu@2.service", cpu_max="50000 100000", memory_current="2000")
        # Both limited -> excluded from candidates.
        _write_cgroup(self.root, "app-both@3.service",
                      memory_max="200000000", cpu_max="75000 100000", memory_current="3000")
        # Unlimited, running -> candidates, with distinct memory_current
        # values to check descending sort.
        _write_cgroup(self.root, "app-low@4.service", memory_current="500")
        _write_cgroup(self.root, "app-high@5.service", memory_current="90000")

        self._patches = [
            mock.patch.object(cgroup, "SYSFS_CGROUP_PATH", str(self.root)),
            mock.patch.object(
                service, "list_running_units",
                lambda: [
                    "app-mem@1.service", "app-cpu@2.service", "app-both@3.service",
                    "app-low@4.service", "app-high@5.service",
                    "app-ghost@6.service",  # running, no matching cgroup dir
                ],
            ),
            mock.patch.object(service, "get_description", lambda name: f"Desc({name})"),
        ]
        for p in self._patches:
            p.start()
            self.addCleanup(p.stop)

    def _tree(self):
        return cgroup.CGroupTree("user.slice")

    def test_limited_templates_includes_memory_and_cpu_and_both(self):
        templates = service.limited_templates(self._tree())
        self.assertEqual(
            templates,
            {"app-mem@.service", "app-cpu@.service", "app-both@.service"},
        )

    def test_candidate_service_names_excludes_limited_sorted_by_memory_desc(self):
        names = service.candidate_service_names(self._tree())
        # app-ghost has no backing cgroup dir -> memory_current 0, sorts last.
        self.assertEqual(
            names,
            ["app-high@5.service", "app-low@4.service", "app-ghost@6.service"],
        )

    def test_candidate_service_names_accepts_precomputed_already_set(self):
        tree = self._tree()
        already = service.limited_templates(tree)
        names_precomputed = service.candidate_service_names(tree, already)
        names_default = service.candidate_service_names(tree)
        self.assertEqual(names_precomputed, names_default)

    def test_candidate_services_shape_and_sort(self):
        candidates = service.candidate_services(self._tree())
        self.assertEqual(
            [c["unit"] for c in candidates],
            ["app-high@5.service", "app-low@4.service", "app-ghost@6.service"],
        )
        self.assertEqual(candidates[0]["template"], "app-high@.service")
        self.assertEqual(candidates[0]["memory_current"], 90000)
        self.assertEqual(candidates[0]["description"], "Desc(app-high@5.service)")
        # Ghost has no matching cgroup dir -> memory_current falls back to 0.
        self.assertEqual(candidates[2]["memory_current"], 0)


# --- scopes as first-class units ----------------------------------------------


class UnitNamingTests(unittest.TestCase):
    def test_scope_named_after_a_pid_maps_to_the_dash_prefix_form(self):
        self.assertEqual(
            service.cgroup_name_to_unit("app-com.google.Chrome-1234.scope"),
            "app-com.google.Chrome-.scope",
        )

    def test_scope_prefix_form_maps_to_itself(self):
        self.assertEqual(
            service.cgroup_name_to_unit("app-com.google.Chrome-.scope"),
            "app-com.google.Chrome-.scope",
        )

    def test_scope_without_a_trailing_pid_is_unchanged(self):
        for name in ("run-p12-i34.scope", "init.scope"):
            with self.subTest(name=name):
                self.assertEqual(service.cgroup_name_to_unit(name), name)

    def test_service_mapping_is_unchanged(self):
        self.assertEqual(
            service.cgroup_name_to_unit("app-firefox\\x2desr@abc.service"),
            "app-firefox\\x2desr@.service",
        )
        self.assertEqual(service.cgroup_name_to_unit("plain.service"), "plain.service")
        self.assertEqual(service.cgroup_name_to_unit("claude.slice"), "claude.slice")

    def test_is_template(self):
        self.assertTrue(service.is_template("app-foo@.service"))
        self.assertTrue(service.is_template("app-foo-.scope"))
        self.assertFalse(service.is_template("app-foo@abc.service"))
        self.assertFalse(service.is_template("app-foo-12.scope"))
        self.assertFalse(service.is_template("plain.service"))

    def test_unit_section_follows_the_unit_type(self):
        self.assertEqual(service.unit_section("app-foo@.service"), "Service")
        self.assertEqual(service.unit_section("app-foo-.scope"), "Scope")
        self.assertEqual(service.unit_section("claude.slice"), "Slice")

    def test_display_unit_collapses_uuid_and_pid(self):
        self.assertEqual(service.display_unit("app-foo@1234abcd.service"), "app-foo@….service")
        self.assertEqual(service.display_unit("app-foo-1234.scope"), "app-foo-….scope")
        self.assertEqual(service.display_unit("app-foo-.scope"), "app-foo-.scope")
        self.assertEqual(service.display_unit("plain.service"), "plain.service")


class DropinSectionTests(unittest.TestCase):
    """read_dropin/write_dropin put the keys in the section systemd reads
    them from for that unit type; list_limited_units finds all of them."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.unit_dir = Path(self._tmp.name) / "user"
        p = mock.patch.object(service, "USER_UNIT_DIR", self.unit_dir)
        p.start()
        self.addCleanup(p.stop)

    def _text(self, unit):
        return (self.unit_dir / f"{unit}.d" / service.DROPIN_FILENAME).read_text()

    def test_scope_dropin_uses_the_scope_section(self):
        service.write_dropin("app-foo-.scope", memory_max="2G", cpu_quota="150%")
        text = self._text("app-foo-.scope")
        self.assertIn("[Scope]", text)
        self.assertNotIn("[Service]", text)
        self.assertEqual(
            service.read_dropin("app-foo-.scope"), {"MemoryMax": "2G", "CPUQuota": "150%"},
        )

    def test_service_dropin_still_uses_the_service_section(self):
        service.write_dropin("app-foo@.service", memory_max="2G")
        self.assertIn("[Service]", self._text("app-foo@.service"))
        self.assertEqual(service.read_dropin("app-foo@.service"), {"MemoryMax": "2G"})

    def test_slice_dropin_uses_the_slice_section(self):
        service.write_dropin("claude.slice", memory_max="4G")
        self.assertIn("[Slice]", self._text("claude.slice"))
        self.assertEqual(service.read_dropin("claude.slice"), {"MemoryMax": "4G"})

    def test_list_limited_units_finds_services_and_scopes_with_our_dropin(self):
        service.write_dropin("app-foo@.service", memory_max="2G")
        service.write_dropin("app-foo-.scope", memory_max="2G")
        # Someone else's drop-in for a unit we never touched.
        other = self.unit_dir / "app-other@.service.d"
        other.mkdir(parents=True)
        (other / "override.conf").write_text("[Service]\nMemoryMax=1G\n")
        # Not a unit drop-in directory at all.
        stray = self.unit_dir / "notaunit.d"
        stray.mkdir()
        (stray / service.DROPIN_FILENAME).write_text("[Service]\n")
        self.assertEqual(
            sorted(service.list_limited_units()), ["app-foo-.scope", "app-foo@.service"],
        )

    def test_list_limited_units_without_a_unit_dir(self):
        self.assertEqual(service.list_limited_units(), [])


class ScopeResolveTests(unittest.TestCase):
    def test_scope_name_is_not_given_a_service_suffix(self):
        manager_class, instance = _ok_manager()
        with mock.patch.object(service, "find_running_instance", lambda unit: "app-foo-77.scope"), \
             mock.patch.object(service, "ServiceManager", manager_class):
            outcome = service.resolve_and_apply("app-foo-.scope", "2G", None)
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.unit, "app-foo-.scope")
        instance.apply.assert_called_once_with("app-foo-77.scope", "2G", None)

    def test_scope_prefix_without_a_running_instance_is_accepted(self):
        manager_class, instance = _ok_manager()
        with mock.patch.object(service, "find_running_instance", lambda unit: None), \
             mock.patch.object(service, "unit_exists",
                               side_effect=AssertionError("a prefix name is not a loadable unit")), \
             mock.patch.object(service, "ServiceManager", manager_class):
            outcome = service.resolve_and_apply("app-foo-.scope", "2G", None)
        self.assertTrue(outcome.ok)
        instance.apply.assert_called_once_with("app-foo-.scope", "2G", None)

    def test_find_running_instance_matches_a_scope_by_its_prefix(self):
        with mock.patch.object(service, "list_running_units",
                               lambda: ["app-bar@1.service", "app-foo-77.scope"]):
            self.assertEqual(service.find_running_instance("app-foo-.scope"), "app-foo-77.scope")
            self.assertEqual(service.find_running_instance("app-foo-77.scope"), "app-foo-77.scope")
            self.assertIsNone(service.find_running_instance("app-nope-.scope"))


class ListRunningUnitsTests(unittest.TestCase):
    def test_services_and_scopes_listed_init_scope_and_other_types_dropped(self):
        stdout = (
            "app-a@1.service loaded active running A\n"
            "init.scope loaded active running System and Service Manager\n"
            "app-x-12.scope loaded active running X\n"
            "weird.socket loaded active running S\n"
            "\n"
        )
        done = subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")
        with mock.patch.object(service.subprocess, "run", return_value=done) as run:
            self.assertEqual(service.list_running_units(), ["app-a@1.service", "app-x-12.scope"])
        self.assertIn("--type=service,scope", run.call_args.args[0])

    def test_no_systemctl(self):
        with mock.patch.object(service.subprocess, "run", side_effect=FileNotFoundError):
            self.assertEqual(service.list_running_units(), [])


class ScopeCandidateTests(unittest.TestCase):
    """A running, unlimited scope is offered like a service; a limited one is not."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        _write_cgroup(self.root, "app-chrome-55.scope", memory_current="70000")
        _write_cgroup(self.root, "app-penned-66.scope", memory_max="100000000", memory_current="5")
        _write_cgroup(self.root, "app-svc@1.service", memory_current="900")
        for p in (
            mock.patch.object(cgroup, "SYSFS_CGROUP_PATH", str(self.root)),
            mock.patch.object(
                service, "list_running_units",
                lambda: ["app-svc@1.service", "app-chrome-55.scope", "app-penned-66.scope"],
            ),
            mock.patch.object(service, "get_description", lambda name: ""),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_unlimited_scope_is_a_candidate_with_its_prefix_template(self):
        candidates = service.candidate_services(cgroup.CGroupTree("user.slice"))
        self.assertEqual(
            [(c["unit"], c["template"]) for c in candidates],
            [("app-chrome-55.scope", "app-chrome-.scope"), ("app-svc@1.service", "app-svc@.service")],
        )


# --- following ----------------------------------------------------------------

MANAGER = "/user.slice/user-1000.slice/user@1000.service"
SERVICE = "app-pen@abc.service"
SCOPE = "app-esc-1234.scope"
SERVICE_CG = f"{MANAGER}/app.slice/{SERVICE}"
SCOPE_CG = f"{MANAGER}/app.slice/{SCOPE}"
TEN_G = str(10 * 1024 ** 3)
EIGHT_G = str(8 * 1024 ** 3)


def _write_cgroup_path(root: Path, cgroup_path: str, *, memory_max="max",
                        cpu_max="max 100000") -> None:
    d = Path(str(root) + cgroup_path)
    d.mkdir(parents=True, exist_ok=True)
    (d / "memory.max").write_text(memory_max + "\n")
    (d / "cpu.max").write_text(cpu_max + "\n")


def _done(returncode=0, stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout="", stderr=stderr)


class ShowUnitsTests(unittest.TestCase):
    def test_one_call_for_all_units_parsed_into_one_dict_each(self):
        stdout = (
            "MainPID=42\nControlGroup=/a/b\nId=one.service\n"
            "\n"
            "MainPID=0\nControlGroup=\nId=two.service\n"
        )
        done = subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")
        with mock.patch.object(service.subprocess, "run", return_value=done) as run:
            blocks = service._show_units(["one.service", "two.service"])
        self.assertEqual(blocks, [
            {"MainPID": "42", "ControlGroup": "/a/b", "Id": "one.service"},
            {"MainPID": "0", "ControlGroup": "", "Id": "two.service"},
        ])
        run.assert_called_once()
        argv = run.call_args.args[0]
        self.assertEqual(argv[:3], ["systemctl", "--user", "show"])
        self.assertEqual(argv[-3:], ["--", "one.service", "two.service"])

    def test_no_systemctl(self):
        with mock.patch.object(service.subprocess, "run", side_effect=FileNotFoundError):
            self.assertEqual(service._show_units(["one.service"]), [])


class EscapedScopesTests(unittest.TestCase):
    def _escapes(self, pid_cgroup, *, main_pid="42", instances=(SERVICE,)):
        shown = [{"Id": SERVICE, "MainPID": main_pid, "ControlGroup": SERVICE_CG}]
        with mock.patch.object(service, "_show_units", return_value=shown), \
             mock.patch.object(service, "_pid_cgroup", return_value=pid_cgroup):
            return service.escaped_scopes(list(instances))

    def test_main_process_in_another_scope_is_an_escape(self):
        self.assertEqual(
            self._escapes(SCOPE_CG),
            [service.Escape(SERVICE, SCOPE, SERVICE_CG, SCOPE_CG)],
        )

    def test_main_process_still_in_the_service(self):
        self.assertEqual(self._escapes(SERVICE_CG), [])

    def test_main_process_in_a_subgroup_of_the_service(self):
        self.assertEqual(self._escapes(SERVICE_CG + "/sub"), [])

    def test_subgroup_inside_the_scope_resolves_to_the_scope(self):
        self.assertEqual(
            self._escapes(SCOPE_CG + "/sub/leaf"),
            [service.Escape(SERVICE, SCOPE, SERVICE_CG, SCOPE_CG)],
        )

    def test_no_main_process(self):
        self.assertEqual(self._escapes(SCOPE_CG, main_pid="0"), [])
        self.assertEqual(self._escapes(SCOPE_CG, main_pid=""), [])

    def test_process_already_gone(self):
        self.assertEqual(self._escapes(None), [])

    def test_scope_outside_the_user_manager_is_ignored(self):
        # A login session scope belongs to the system manager:
        # `systemctl --user` could not change it.
        self.assertEqual(self._escapes("/user.slice/user-1000.slice/session-3.scope"), [])

    def test_the_managers_own_scope_is_ignored(self):
        self.assertEqual(self._escapes(MANAGER + "/init.scope"), [])

    def test_main_process_in_a_plain_slice_is_not_an_escape(self):
        self.assertEqual(self._escapes(MANAGER + "/app.slice"), [])

    def test_templates_and_non_services_are_not_looked_up(self):
        with mock.patch.object(service, "_show_units") as show:
            self.assertEqual(service.escaped_scopes(["app-pen@.service", "app-x-1.scope"]), [])
        show.assert_not_called()

    def test_each_instance_is_asked_about_once(self):
        with mock.patch.object(service, "_show_units", return_value=[]) as show:
            service.escaped_scopes([SERVICE, SERVICE])
        show.assert_called_once_with([SERVICE])


class _FollowFixture(unittest.TestCase):
    """Fake sysfs with one service and one scope cgroup, a temp unit dir,
    set-property mocked, and the owner mark kept in a dict (the real one
    is a cgroupfs xattr; whether the temp filesystem has user xattrs is
    not something these tests should depend on)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "sysfs"
        self.unit_dir = Path(self._tmp.name) / "user"
        self.owners = {}

        def set_owner(cgroup_path, owner):
            if owner is None:
                self.owners.pop(cgroup_path, None)
            else:
                self.owners[cgroup_path] = owner

        self.set_prop = mock.MagicMock(return_value=_done())
        for p in (
            mock.patch.object(cgroup, "SYSFS_CGROUP_PATH", str(self.root)),
            mock.patch.object(service, "USER_UNIT_DIR", self.unit_dir),
            mock.patch.object(service, "set_property_runtime", self.set_prop),
            mock.patch.object(service, "_get_owner", lambda path: self.owners.get(path)),
            mock.patch.object(service, "_set_owner", set_owner),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _cgroups(self, *, service_mem="max", service_cpu="max 100000",
                 scope_mem="max", scope_cpu="max 100000"):
        _write_cgroup_path(self.root, SERVICE_CG, memory_max=service_mem, cpu_max=service_cpu)
        _write_cgroup_path(self.root, SCOPE_CG, memory_max=scope_mem, cpu_max=scope_cpu)

    def _esc(self):
        return service.Escape(SERVICE, SCOPE, SERVICE_CG, SCOPE_CG)


class FollowEscapeTests(_FollowFixture):
    def test_unlimited_scope_gets_the_services_limits_and_is_marked(self):
        self._cgroups(service_mem=TEN_G, service_cpu="200000 100000")
        change, error = service.follow_escape(self._esc())
        self.set_prop.assert_called_once_with(SCOPE, MemoryMax=TEN_G, CPUQuota="200%")
        self.assertEqual(self.owners, {SCOPE_CG: "app-pen@.service"})
        self.assertIsNone(error)
        self.assertIn(SCOPE, change)
        self.assertIn("MemoryMax=10G", change)
        self.assertIn("CPUQuota=200%", change)
        self.assertIn(SERVICE, change)

    def test_memory_only_limit_leaves_cpu_unlimited(self):
        self._cgroups(service_mem=TEN_G)
        service.follow_escape(self._esc())
        self.set_prop.assert_called_once_with(SCOPE, MemoryMax=TEN_G, CPUQuota="")

    def test_scope_that_already_matches_is_left_alone(self):
        self._cgroups(service_mem=TEN_G, service_cpu="200000 100000",
                      scope_mem=TEN_G, scope_cpu="200000 100000")
        self.owners[SCOPE_CG] = "app-pen@.service"
        self.assertEqual(service.follow_escape(self._esc()), (None, None))
        self.set_prop.assert_not_called()

    def test_same_quota_with_a_different_period_counts_as_matching(self):
        self._cgroups(service_mem=TEN_G, service_cpu="200000 100000",
                      scope_mem=TEN_G, scope_cpu="400000 200000")
        self.owners[SCOPE_CG] = "app-pen@.service"
        self.assertEqual(service.follow_escape(self._esc()), (None, None))
        self.set_prop.assert_not_called()

    def test_scope_with_a_pen_of_its_own_is_left_alone(self):
        self._cgroups(service_mem=TEN_G)
        service.write_dropin("app-esc-.scope", memory_max="1G")
        self.assertEqual(service.follow_escape(self._esc()), (None, None))
        self.set_prop.assert_not_called()

    def test_scope_with_someone_elses_limit_is_left_alone(self):
        self._cgroups(service_mem=TEN_G, scope_mem="5000003584")
        self.assertEqual(service.follow_escape(self._esc()), (None, None))
        self.set_prop.assert_not_called()
        self.assertEqual(self.owners, {})

    def test_marked_scope_tracks_a_changed_limit(self):
        self._cgroups(service_mem=EIGHT_G, scope_mem=TEN_G)
        self.owners[SCOPE_CG] = "app-pen@.service"
        change, error = service.follow_escape(self._esc())
        self.set_prop.assert_called_once_with(SCOPE, MemoryMax=EIGHT_G, CPUQuota="")
        self.assertIn("MemoryMax=8G", change)
        self.assertIsNone(error)

    def test_marked_scope_is_released_when_the_service_is_unlimited(self):
        self._cgroups(scope_mem=TEN_G, scope_cpu="200000 100000")
        self.owners[SCOPE_CG] = "app-pen@.service"
        service.follow_escape(self._esc())
        self.set_prop.assert_called_once_with(SCOPE, MemoryMax="infinity", CPUQuota="")
        self.assertEqual(self.owners, {})

    def test_unlimited_service_and_unlimited_scope_is_nothing_to_do(self):
        self._cgroups()
        self.assertEqual(service.follow_escape(self._esc()), (None, None))
        self.set_prop.assert_not_called()

    def test_dry_run_reports_without_changing_anything(self):
        self._cgroups(service_mem=TEN_G)
        change, error = service.follow_escape(self._esc(), dry_run=True)
        self.assertIn("MemoryMax=10G", change)
        self.assertIsNone(error)
        self.set_prop.assert_not_called()
        self.assertEqual(self.owners, {})

    def test_failed_set_property_is_reported_and_not_marked(self):
        self._cgroups(service_mem=TEN_G)
        self.set_prop.return_value = _done(returncode=1, stderr="Unit not found.\n")
        change, error = service.follow_escape(self._esc())
        self.assertIsNone(change)
        self.assertIn("Unit not found.", error)
        self.assertIn(SCOPE, error)
        self.assertEqual(self.owners, {})

    def test_vanished_cgroup_is_ignored(self):
        _write_cgroup_path(self.root, SERVICE_CG, memory_max=TEN_G)
        self.assertEqual(service.follow_escape(self._esc()), (None, None))
        self.set_prop.assert_not_called()

    def test_odd_byte_count_is_passed_on_unrounded_and_described_in_bytes(self):
        self._cgroups(service_mem="2043674624")  # 1949M, as the kernel reports it
        change, _ = service.follow_escape(self._esc())
        self.set_prop.assert_called_once_with(SCOPE, MemoryMax="2043674624", CPUQuota="")
        self.assertIn("MemoryMax=1949M", change)


class OwnerMarkTests(unittest.TestCase):
    def test_mark_is_an_xattr_on_the_scopes_cgroup_directory(self):
        with mock.patch.object(cgroup, "SYSFS_CGROUP_PATH", "/fake"), \
             mock.patch.object(service.os, "setxattr") as setx, \
             mock.patch.object(service.os, "removexattr") as rmx, \
             mock.patch.object(service.os, "getxattr", return_value=b"app-pen@.service") as getx:
            service._set_owner(SCOPE_CG, "app-pen@.service")
            self.assertEqual(service._get_owner(SCOPE_CG), "app-pen@.service")
            service._set_owner(SCOPE_CG, None)
        path = "/fake" + SCOPE_CG
        setx.assert_called_once_with(path, "user.cgwatch_owner", b"app-pen@.service")
        getx.assert_called_once_with(path, "user.cgwatch_owner")
        rmx.assert_called_once_with(path, "user.cgwatch_owner")

    def test_no_xattr_support_fails_soft(self):
        with mock.patch.object(service.os, "setxattr", side_effect=OSError(95, "not supported")), \
             mock.patch.object(service.os, "removexattr", side_effect=OSError(61, "no data")), \
             mock.patch.object(service.os, "getxattr", side_effect=OSError(61, "no data")):
            service._set_owner(SCOPE_CG, "app-pen@.service")
            service._set_owner(SCOPE_CG, None)
            self.assertIsNone(service._get_owner(SCOPE_CG))


class SyncFollowedScopesTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        for name in ("app-pen@abc.service", "app-solo.service", "app-free@def.service",
                     "app-x-12.scope"):
            _write_cgroup(self.root, name)
        p = mock.patch.object(cgroup, "SYSFS_CGROUP_PATH", str(self.root))
        p.start()
        self.addCleanup(p.stop)
        self.tree = cgroup.CGroupTree("user.slice")

    def test_only_running_penned_services_are_looked_up(self):
        penned = ["app-pen@.service", "app-solo.service", "app-x-.scope", "app-gone@.service"]
        with mock.patch.object(service, "list_limited_units", return_value=penned), \
             mock.patch.object(service, "escaped_scopes", return_value=[]) as escaped:
            self.assertEqual(service.sync_followed_scopes(self.tree), [])
        self.assertEqual(sorted(escaped.call_args.args[0]), ["app-pen@abc.service", "app-solo.service"])

    def test_no_penned_service_means_systemd_is_not_asked(self):
        with mock.patch.object(service, "list_limited_units", return_value=["app-x-.scope"]), \
             mock.patch.object(service, "escaped_scopes") as escaped:
            self.assertEqual(service.sync_followed_scopes(self.tree), [])
        escaped.assert_not_called()

    def test_changes_and_failures_come_back_as_lines(self):
        first = service.Escape(SERVICE, SCOPE, SERVICE_CG, SCOPE_CG)
        second = service.Escape("app-solo.service", "app-y-9.scope", "/s", "/y")
        with mock.patch.object(service, "list_limited_units", return_value=["app-pen@.service"]), \
             mock.patch.object(service, "escaped_scopes", return_value=[first, second]), \
             mock.patch.object(service, "follow_escape",
                               side_effect=[("changed one", None), (None, "failed two")]) as follow:
            lines = service.sync_followed_scopes(self.tree, dry_run=True)
        self.assertEqual(lines, ["changed one", "failed two"])
        self.assertEqual(follow.call_args_list, [mock.call(first, True), mock.call(second, True)])


class ServiceManagerFollowTests(unittest.TestCase):
    """apply()/unlimit() carry a service's new live limits over to its
    escaped scope straight away, and refuse to unlimit a followed scope."""

    def setUp(self):
        self.esc = service.Escape(SERVICE, SCOPE, SERVICE_CG, SCOPE_CG)
        self.write = mock.MagicMock()
        self.delete = mock.MagicMock()
        self.set_prop = mock.MagicMock(return_value=_done())
        self.escaped = mock.MagicMock(return_value=[self.esc])
        self.follow = mock.MagicMock(return_value=("changed", None))
        self.owner = mock.MagicMock(return_value=None)
        for p in (
            mock.patch.object(service, "write_dropin", self.write),
            mock.patch.object(service, "delete_dropin", self.delete),
            mock.patch.object(service, "daemon_reload", lambda: _done()),
            mock.patch.object(service, "set_property_runtime", self.set_prop),
            mock.patch.object(service, "escaped_scopes", self.escaped),
            mock.patch.object(service, "follow_escape", self.follow),
            mock.patch.object(service, "followed_owner", self.owner),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_apply_follows_the_escaped_scope(self):
        res = service.ServiceManager().apply(SERVICE, "2G", None)
        self.assertTrue(res.ok)
        self.assertEqual(res.messages, [])
        self.escaped.assert_called_once_with([SERVICE])
        self.follow.assert_called_once_with(self.esc)

    def test_apply_reports_a_failed_follow_as_a_warning(self):
        self.follow.return_value = (None, "could not limit the scope")
        res = service.ServiceManager().apply(SERVICE, "2G", None)
        self.assertTrue(res.ok)
        self.assertEqual(res.messages, ["could not limit the scope"])

    def test_apply_does_not_follow_when_the_runtime_apply_failed(self):
        self.set_prop.return_value = _done(returncode=1, stderr="nope")
        res = service.ServiceManager().apply(SERVICE, "2G", None)
        self.assertFalse(res.set_runtime)
        self.escaped.assert_not_called()

    def test_unlimit_releases_the_escaped_scope(self):
        res = service.ServiceManager().unlimit(SERVICE)
        self.assertTrue(res.ok)
        self.delete.assert_called_once_with("app-pen@.service")
        self.escaped.assert_called_once_with([SERVICE])
        self.follow.assert_called_once_with(self.esc)

    def test_unlimit_of_a_followed_scope_is_refused(self):
        self.owner.return_value = "app-pen@.service"
        res = service.ServiceManager().unlimit(SCOPE)
        self.assertFalse(res.ok)
        self.assertEqual(len(res.messages), 1)
        self.assertIn("follows pen", res.messages[0])
        self.delete.assert_not_called()
        self.set_prop.assert_not_called()

    def test_unlimit_of_an_unfollowed_scope_goes_ahead(self):
        res = service.ServiceManager().unlimit(SCOPE)
        self.assertTrue(res.ok)
        self.delete.assert_called_once_with("app-esc-.scope")
        self.set_prop.assert_called_once()
        self.assertEqual(self.set_prop.call_args.args[0], SCOPE)


class FollowedOwnerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.show = mock.MagicMock(return_value=[{"Id": SCOPE, "ControlGroup": SCOPE_CG}])
        self.mark = "app-pen@.service"
        for p in (
            mock.patch.object(service, "USER_UNIT_DIR", Path(self._tmp.name)),
            mock.patch.object(service, "_show_units", self.show),
            mock.patch.object(service, "_get_owner", lambda path: self.mark),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_marked_scope_of_a_still_penned_service(self):
        service.write_dropin("app-pen@.service", memory_max="1G")
        self.assertEqual(service.followed_owner(SCOPE), "app-pen@.service")

    def test_owner_no_longer_penned(self):
        self.assertIsNone(service.followed_owner(SCOPE))

    def test_unmarked_scope(self):
        service.write_dropin("app-pen@.service", memory_max="1G")
        self.mark = None
        self.assertIsNone(service.followed_owner(SCOPE))

    def test_scope_with_a_pen_of_its_own_is_not_followed(self):
        service.write_dropin("app-pen@.service", memory_max="1G")
        service.write_dropin("app-esc-.scope", memory_max="1G")
        self.assertIsNone(service.followed_owner(SCOPE))
        self.show.assert_not_called()

    def test_services_and_templates_are_never_followed(self):
        self.assertIsNone(service.followed_owner(SERVICE))
        self.assertIsNone(service.followed_owner("app-esc-.scope"))
        self.show.assert_not_called()


if __name__ == "__main__":
    unittest.main()
