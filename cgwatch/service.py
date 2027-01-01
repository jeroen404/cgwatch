"""Manage systemd --user service limit drop-ins.

This module is the write-side counterpart to ``cgwatch/cgroup.py`` (which
only reads sysfs). It writes a dedicated drop-in file
``zz-cgwatch.conf`` into each ``<unit>.d/`` directory so it does not
collide with user-authored files (notably ``override.conf``). Because
``zz-`` sorts last, systemd applies our values after any user drop-in,
so TUI edits take effect even when the user has another drop-in with
the same keys.

Services and scopes are both handled. A scope is usually a transient
``app-<id>-<pid>.scope``; its drop-in lives in systemd's dash-prefix
directory ``app-<id>-.scope.d/`` (which matches every pid) and uses a
``[Scope]`` section.

"Following": some apps (Chromium and everything built on it) move their
main process out of the ``app-…@<uuid>.service`` the desktop started them
in, into a scope they create themselves. A limit on the service then no
longer covers them. :func:`sync_followed_scopes` copies a penned service's
live limits onto that scope, see the "following" section below.
"""

import configparser
import io
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import cgwatch.cgroup as _cgroup
from cgwatch.cgroup import CGroup, CGroupTree, OWNER_XATTR, short_unit_name


DROPIN_FILENAME = "zz-cgwatch.conf"
USER_UNIT_DIR = Path("~/.config/systemd/user").expanduser()

_UNIT_SUFFIXES = (".service", ".scope", ".slice")

# "app-foo-1234.scope": a scope whose last dash-separated segment is a pid.
_SCOPE_INSTANCE_RE = re.compile(r"^(.+-)\d+\.scope$")


def cgroup_name_to_unit(cgroup_dir_name: str) -> str:
    """Convert a cgroup directory name to the unit name its drop-in goes
    under.

    Template instances have their instance id stripped so the drop-in
    affects every instance of the template:

        ``app-firefox\\x2desr@<uuid>.service`` -> ``app-firefox\\x2desr@.service``

    Scopes named after a pid get systemd's dash-prefix form, which matches
    the scope whatever pid the app has next time:

        ``app-com.google.Chrome-1234.scope`` -> ``app-com.google.Chrome-.scope``

    Other names are returned unchanged. The literal ``\\x2d`` escape is
    preserved (it matches systemd's own escaping for ``-`` in filenames
    and in ``~/.config/systemd/user/``).
    """
    if cgroup_dir_name.endswith(".scope"):
        m = _SCOPE_INSTANCE_RE.match(cgroup_dir_name)
        return m.group(1) + ".scope" if m else cgroup_dir_name
    if not cgroup_dir_name.endswith(".service"):
        return cgroup_dir_name
    at = cgroup_dir_name.find("@")
    if at == -1:
        return cgroup_dir_name
    return cgroup_dir_name[: at + 1] + ".service"


def is_template(unit: str) -> bool:
    """True for a name that stands for every instance (``foo@.service``,
    ``app-foo-.scope``) rather than one running unit."""
    return unit.endswith("@.service") or unit.endswith("-.scope")


def unit_section(unit: str) -> str:
    """The unit-file section resource limits belong in for this unit type."""
    if unit.endswith(".scope"):
        return "Scope"
    if unit.endswith(".slice"):
        return "Slice"
    return "Service"


def display_unit(name: str) -> str:
    """Collapse an instance's uuid/pid for display:
    ``app-foo@1234abcd.service`` -> ``app-foo@….service``,
    ``app-foo-1234.scope`` -> ``app-foo-….scope``.
    Mirrored by ``collapseUnit()`` in the plasmoid's logic.js.
    """
    at = name.find("@")
    if at != -1 and name.endswith(".service"):
        return name[: at + 1] + "….service"
    m = _SCOPE_INSTANCE_RE.match(name)
    if m:
        return m.group(1) + "….scope"
    return name


def unit_to_dropin_dir(unit: str) -> Path:
    return USER_UNIT_DIR / f"{unit}.d"


def dropin_path(unit: str) -> Path:
    return unit_to_dropin_dir(unit) / DROPIN_FILENAME


def list_running_units() -> list[str]:
    """Return instance unit names of currently-running user services and
    scopes (the user manager's own ``init.scope`` excluded)."""
    try:
        cp = subprocess.run(
            [
                "systemctl", "--user", "list-units",
                "--type=service,scope", "--state=running",
                "--plain", "--no-legend", "--no-pager",
            ],
            capture_output=True, text=True, check=False,
        )
    except FileNotFoundError:
        return []
    if cp.returncode != 0:
        return []
    names = []
    for line in cp.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        # "<unit> loaded active running <description>"
        name = line.split()[0]
        if name == "init.scope":
            continue
        if name.endswith((".service", ".scope")):
            names.append(name)
    return names


def list_limited_units() -> list[str]:
    """Return unit names (templates included) that currently have a
    cgwatch drop-in."""
    try:
        entries = list(USER_UNIT_DIR.iterdir())
    except OSError:
        return []
    units = []
    for entry in entries:
        unit = entry.name[: -len(".d")]
        if not entry.name.endswith(".d") or not unit.endswith(_UNIT_SUFFIXES):
            continue
        if (entry / DROPIN_FILENAME).is_file():
            units.append(unit)
    return units


def _new_parser() -> configparser.ConfigParser:
    # Preserve case of keys (systemd keys are CamelCase) and disable
    # %-interpolation so values like ``200%`` can be written verbatim.
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str  # type: ignore[assignment]
    return cp


def read_dropin(unit: str) -> dict[str, str]:
    path = dropin_path(unit)
    if not path.is_file():
        return {}
    cp = _new_parser()
    try:
        cp.read(path)
    except configparser.Error:
        return {}
    section = unit_section(unit)
    if not cp.has_section(section):
        return {}
    return {k: v for k, v in cp.items(section)}


def write_dropin(
    unit: str,
    memory_max: str | None = None,
    cpu_quota: str | None = None,
) -> None:
    """Merge values into our drop-in file.

    ``None`` means "leave that key as-is". Use empty string to clear a
    key (writes ``Key=`` which resets the property in systemd).
    """
    path = dropin_path(unit)
    path.parent.mkdir(parents=True, exist_ok=True)

    section = unit_section(unit)
    cp = _new_parser()
    if path.is_file():
        cp.read(path)
    if not cp.has_section(section):
        cp.add_section(section)

    # MemoryHigh was written by old versions; scrub it on rewrite.
    cp.remove_option(section, "MemoryHigh")

    if memory_max is not None:
        cp.set(section, "MemoryMax", memory_max)
    if cpu_quota is not None:
        cp.set(section, "CPUQuota", cpu_quota)

    buf = io.StringIO()
    cp.write(buf)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(buf.getvalue())
    os.replace(tmp, path)


def delete_dropin(unit: str) -> None:
    path = dropin_path(unit)
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    # Remove parent .d/ if empty.
    parent = path.parent
    try:
        parent.rmdir()
    except OSError:
        pass


def daemon_reload() -> subprocess.CompletedProcess:
    return subprocess.run(
        ["systemctl", "--user", "daemon-reload"],
        capture_output=True, text=True, check=False,
    )


def set_property_runtime(instance_unit: str, **props: str) -> subprocess.CompletedProcess:
    """Apply properties immediately to a running instance via systemctl.

    Empty string values are allowed; systemd treats ``Key=`` as
    "reset to default/unlimited".
    """
    args = ["systemctl", "--user", "set-property", "--runtime", instance_unit]
    for k, v in props.items():
        args.append(f"{k}={v}")
    return subprocess.run(args, capture_output=True, text=True, check=False)


def find_running_instance(template_or_instance: str) -> str | None:
    """Return a running instance unit matching the given template or
    instance name, or ``None`` if nothing matches.

    If the argument is already a specific instance (``foo@xxx.service``),
    it is returned when currently running. Otherwise the template form
    is computed and any running instance matching it is returned.
    """
    tpl = cgroup_name_to_unit(template_or_instance)
    for running in list_running_units():
        if running == template_or_instance:
            return running
        if cgroup_name_to_unit(running) == tpl:
            return running
    return None


def _unit_file_search_paths() -> list[Path]:
    """Directories systemd --user searches for unit files, in priority order.

    Transient units (most desktop ``app-*@<uuid>.service`` entries) live
    in ``/run/user/<uid>/systemd/transient/`` and are keyed by the full
    instance name — that's where ``Description=`` actually is.
    """
    uid = os.getuid()
    return [
        Path(f"/run/user/{uid}/systemd/transient"),
        Path.home() / ".config/systemd/user",
        Path("/etc/systemd/user"),
        Path("/run/systemd/user"),
        Path("/usr/lib/systemd/user"),
        Path("/lib/systemd/user"),
    ]


def _find_unit_file(unit: str) -> Path | None:
    template = cgroup_name_to_unit(unit)
    names = [unit] if template == unit else [unit, template]
    for base in _unit_file_search_paths():
        for name in names:
            p = base / name
            if p.is_file():
                return p
    return None


def get_description(unit: str) -> str:
    """Return the systemd ``Description=`` value for a unit, or ''.

    Reads the unit file directly (transient first, then the user/system
    unit dirs). No subprocess.
    """
    path = _find_unit_file(unit)
    if path is None:
        return ""
    try:
        with path.open() as f:
            in_unit_section = False
            for line in f:
                stripped = line.strip()
                if not stripped or stripped.startswith(("#", ";")):
                    continue
                if stripped.startswith("[") and stripped.endswith("]"):
                    in_unit_section = stripped == "[Unit]"
                    continue
                if in_unit_section and stripped.startswith("Description="):
                    return stripped.split("=", 1)[1].strip()
    except OSError:
        pass
    return ""


def unit_exists(unit: str) -> bool:
    """True if systemd knows this unit (template or instance)."""
    cp = subprocess.run(
        ["systemctl", "--user", "show", "-p", "LoadState", "--value", unit],
        capture_output=True, text=True, check=False,
    )
    if cp.returncode != 0:
        return False
    state = cp.stdout.strip()
    return state in ("loaded", "stub")  # stub = exists on disk, not yet loaded


# --- candidate listing -----------------------------------------------------


def limited_templates(tree: CGroupTree) -> set[str]:
    """Templates of services currently memory- or CPU-limited.

    Shared by the CLI (``jsonapi._dump``) and the TUI
    (``CGroupWatcherApp._limited_templates``) to filter the add-service
    picker down to units that aren't already limited.
    """
    templates: set[str] = set()
    for cg in tree.get_memory_limited_cgroups():
        templates.add(cgroup_name_to_unit(cg.name))
    for cg in tree.get_cpu_limited_cgroups():
        templates.add(cgroup_name_to_unit(cg.name))
    return templates


def candidate_service_names(tree: CGroupTree, already: set[str] | None = None) -> list[str]:
    """Running services not already memory/CPU-limited, as instance unit
    names sorted by current memory usage descending.

    ``already`` defaults to :func:`limited_templates` but can be passed
    in by a caller that already computed it (e.g. the TUI, which reuses
    the same set for other filtering). This is the shared filter+sort
    core behind :func:`candidate_services` (JSON-shaped, for the CLI) and
    the TUI's ``AddServiceModal.compose`` (which builds its own
    humanized-memory ``Option`` labels on top of it).
    """
    if already is None:
        already = limited_templates(tree)
    running = list_running_units()
    names = [r for r in running if cgroup_name_to_unit(r) not in already]
    cg_by_name = {cg.name: cg for cg in tree.all_cgroups()}
    names.sort(
        key=lambda n: int(cg_by_name[n].get_current_memory_usage())
        if n in cg_by_name else 0,
        reverse=True,
    )
    return names


def candidate_services(tree: CGroupTree, already: set[str] | None = None) -> list[dict]:
    """Running-but-unlimited services for the add-service flow, as plain
    dicts (the CLI's ``dump.candidates[]`` shape)."""
    names = candidate_service_names(tree, already)
    cg_by_name = {cg.name: cg for cg in tree.all_cgroups()}
    result = []
    for name in names:
        cg = cg_by_name.get(name)
        memory_current = int(cg.get_current_memory_usage()) if cg is not None else 0
        result.append({
            "unit": name,
            "template": cgroup_name_to_unit(name),
            "description": get_description(name),
            "memory_current": memory_current,
        })
    return result


# --- validation -----------------------------------------------------------

_MEM_RE = re.compile(
    r"^\s*(?:(max|infinity)|(\d+(?:\.\d+)?)\s*([KMGTP])?(i?B)?)\s*$",
    re.IGNORECASE,
)

# Largest-to-smallest so callers that want "the biggest suffix that
# evenly divides a byte count" (e.g. the TUI's edit-box prefill) can
# just walk this tuple. `_SUFFIX_FACTORS` (used for parsing) is derived
# from the same values so the two directions can't drift apart.
MEMORY_SUFFIXES: tuple[tuple[str, int], ...] = (
    ("P", 1024 ** 5),
    ("T", 1024 ** 4),
    ("G", 1024 ** 3),
    ("M", 1024 ** 2),
    ("K", 1024),
)

_SUFFIX_FACTORS = {"": 1, **dict(MEMORY_SUFFIXES)}


def parse_memory(s: str) -> tuple[str | None, str | None]:
    """Parse/normalize a MemoryMax input.

    Returns ``(normalized, None)`` on success, ``(None, error)`` on
    error. An empty input yields ``(None, None)`` meaning
    "leave key untouched".
    """
    if s is None or s.strip() == "":
        return None, None
    m = _MEM_RE.match(s)
    if not m:
        return None, "invalid memory value"
    if m.group(1):
        return "infinity", None
    num = float(m.group(2))
    suffix = (m.group(3) or "").upper()
    bytes_val = int(num * _SUFFIX_FACTORS[suffix])
    if bytes_val < 1024 * 1024:
        return None, "value below 1 MiB — likely wrong"
    # Re-emit in systemd's compact form, preferring the input suffix when
    # it was integer, otherwise falling back to bytes.
    if suffix and num == int(num):
        return f"{int(num)}{suffix}", None
    return f"{bytes_val}", None


_CPU_RE = re.compile(r"^\s*(max|(\d+)\s*%?)\s*$", re.IGNORECASE)


def parse_cpu_quota(s: str) -> tuple[str | None, str | None]:
    """Parse/normalize a CPUQuota input.

    Returns empty-string for ``max`` so callers can write ``CPUQuota=``
    to reset the property. Empty input yields ``(None, None)``.
    """
    if s is None or s.strip() == "":
        return None, None
    m = _CPU_RE.match(s)
    if not m:
        return None, "invalid CPU quota (use e.g. 200% or max)"
    if m.group(1).lower() == "max":
        return "", None
    n = int(m.group(2))
    if n < 1 or n > 10000:
        return None, "CPUQuota out of range (1..10000%)"
    return f"{n}%", None


# --- edit-box prefill formatting -------------------------------------------


def _fmt_memory_for_edit(cgroup: CGroup) -> str:
    """Show an existing memory limit in a form the user can re-edit."""
    raw = cgroup.get_memory_limit()
    if raw == "max":
        return "max"
    try:
        n = int(raw)
    except (ValueError, TypeError):
        return ""
    # 0 is a multiple of every factor, so it would match the first
    # (largest) suffix in the loop below; the pre-refactor formatter
    # emitted "0G" for a zero MemoryMax, so preserve that here.
    if n == 0:
        return "0G"
    for suffix, factor in MEMORY_SUFFIXES:
        if n % factor == 0:
            return f"{n // factor}{suffix}"
    return str(n)


def _fmt_cpu_for_edit(cgroup: CGroup) -> str:
    q = cgroup.get_cpu_quotum()
    if q == "max":
        return "max"
    try:
        return f"{int(round(float(q)))}%"
    except (ValueError, TypeError):
        return ""


# --- following ----------------------------------------------------------------
#
# Chromium-based apps (Chrome, and Electron/CEF apps such as Signal, Slack or
# Spotify) are started by the desktop as ``app-<name>@<uuid>.service`` and then
# move their main process -- and whatever it forks afterwards -- into a scope
# they create themselves, ``app-<their own id>-<pid>.scope``. Memory used there
# is outside the service's cgroup, so a limit on the service does not see it.
#
# The fix is to give that scope the same limits as the service it came from.
# This is done on the running scope only (``set-property --runtime``): its
# name is the app's choice, several apps share one (Spotify's is
# ``app-org.chromium.Chromium-…``), so a persistent drop-in on the name would
# hit the wrong things. The link service -> scope comes from systemd itself:
# it still knows the service's MainPID, and /proc says which cgroup that
# process is in now.
#
# Rules, in order:
#   * a scope with a cgwatch drop-in of its own is left alone -- the user gave
#     it a pen explicitly, that wins;
#   * a scope that already has limits cgwatch did not put there is left alone;
#   * otherwise its live limits are made equal to the service's, and the
#     scope's cgroup is marked (OWNER_XATTR) with the service's template name.
#     The mark is what lets a later change or removal of the service's limit
#     be carried over, and what the UIs use to name the scope after its app.
#     (Where cgroup xattrs are not available the first copy still happens, but
#     later changes to the service's limit are not carried over.)


@dataclass
class Escape:
    """A running service whose main process lives in a scope outside it."""
    service: str          # instance unit name, app-foo@<uuid>.service
    scope: str            # unit name of the scope, app-bar-1234.scope
    service_cgroup: str   # cgroup paths relative to the cgroup root
    scope_cgroup: str


_UNLIMITED = ("max", None)


def _show_units(units: list[str]) -> list[dict[str, str]]:
    """Id/MainPID/ControlGroup of several units from one ``systemctl
    --user show`` call: one dict per unit systemd answered for."""
    try:
        cp = subprocess.run(
            [
                "systemctl", "--user", "show",
                "-p", "Id", "-p", "MainPID", "-p", "ControlGroup",
                "--", *units,
            ],
            capture_output=True, text=True, check=False,
        )
    except FileNotFoundError:
        return []
    blocks = []
    for chunk in cp.stdout.split("\n\n"):
        props = {}
        for line in chunk.splitlines():
            key, sep, value = line.partition("=")
            if sep:
                props[key] = value
        if props:
            blocks.append(props)
    return blocks


def _pid_cgroup(pid: int) -> str | None:
    """cgroup-v2 path of a process, relative to the cgroup root."""
    try:
        with open(f"/proc/{pid}/cgroup") as f:
            for line in f:
                if line.startswith("0::"):
                    return line[3:].rstrip("\n")
    except OSError:
        pass
    return None


def _manager_root(cgroup_path: str) -> str | None:
    """The user manager's own cgroup (``…/user@<uid>.service``) that
    `cgroup_path` is under. Only units below it can be changed with
    ``systemctl --user``."""
    parts = cgroup_path.split("/")
    for i, part in enumerate(parts):
        if part.startswith("user@") and part.endswith(".service"):
            return "/".join(parts[: i + 1])
    return None


def escaped_scopes(instances: list[str]) -> list[Escape]:
    """Which of these running service instances have their main process
    in a scope outside the service's own cgroup."""
    units = list(dict.fromkeys(
        u for u in instances if u.endswith(".service") and not is_template(u)
    ))
    if not units:
        return []
    escapes = []
    for props in _show_units(units):
        unit = props.get("Id", "")
        service_cgroup = props.get("ControlGroup", "")
        try:
            pid = int(props.get("MainPID") or 0)
        except ValueError:
            continue
        if not unit or not service_cgroup or pid <= 0:
            continue
        pid_cgroup = _pid_cgroup(pid)
        if (
            not pid_cgroup
            or pid_cgroup == service_cgroup
            or pid_cgroup.startswith(service_cgroup + "/")
        ):
            continue
        root = _manager_root(service_cgroup)
        if root is None or not pid_cgroup.startswith(root + "/"):
            continue
        # The scope may have sub-cgroups of its own (Delegate=yes): take the
        # deepest path component that is a scope unit.
        parts = pid_cgroup[len(root) + 1:].split("/")
        for i in range(len(parts) - 1, -1, -1):
            if parts[i].endswith(".scope") and parts[i] != "init.scope":
                escapes.append(Escape(
                    service=unit,
                    scope=parts[i],
                    service_cgroup=service_cgroup,
                    scope_cgroup=root + "/" + "/".join(parts[: i + 1]),
                ))
                break
    return escapes


def _cgroup_dir(cgroup_path: str) -> str:
    return _cgroup.SYSFS_CGROUP_PATH + cgroup_path


def _live_limits(cgroup_path: str) -> tuple[str, float | None] | None:
    """``(memory.max as the kernel reports it, CPU quota in percent or
    None)`` of a cgroup; None if it is gone or has no memory controller."""
    base = Path(_cgroup_dir(cgroup_path))
    try:
        mem = (base / "memory.max").read_text().strip()
    except OSError:
        return None
    try:
        quota, _, period = (base / "cpu.max").read_text().strip().partition(" ")
        cpu = None if quota == "max" else round(int(quota) / int(period) * 100, 2)
    except (OSError, ValueError, ZeroDivisionError):
        cpu = None
    return mem, cpu


def _limits_to_props(limits: tuple[str, float | None]) -> dict[str, str]:
    """systemd property values that reproduce `limits` on another unit."""
    mem, cpu = limits
    return {
        "MemoryMax": "infinity" if mem == "max" else mem,
        "CPUQuota": "" if cpu is None else f"{cpu:.2f}".rstrip("0").rstrip(".") + "%",
    }


def _describe_limits(limits: tuple[str, float | None]) -> str:
    mem, cpu = limits
    if mem != "max":
        try:
            n = int(mem)
        except ValueError:
            n = 0
        for suffix, factor in MEMORY_SUFFIXES:
            if n and n % factor == 0:
                mem = f"{n // factor}{suffix}"
                break
    props = _limits_to_props((mem, cpu))
    return f"MemoryMax={mem} CPUQuota={props['CPUQuota'] or 'max'}"


def _get_owner(cgroup_path: str) -> str | None:
    try:
        raw = os.getxattr(_cgroup_dir(cgroup_path), OWNER_XATTR)
    except (OSError, AttributeError):
        return None
    return raw.decode("utf-8", "replace") or None


def _set_owner(cgroup_path: str, owner: str | None) -> None:
    try:
        if owner is None:
            os.removexattr(_cgroup_dir(cgroup_path), OWNER_XATTR)
        else:
            os.setxattr(_cgroup_dir(cgroup_path), OWNER_XATTR, owner.encode())
    except (OSError, AttributeError):
        pass


def follow_escape(esc: Escape, dry_run: bool = False) -> tuple[str | None, str | None]:
    """Make an escaped scope's live limits equal its service's (see the
    rules at the top of this section).

    Returns ``(change, error)``: a line saying what was changed (or, with
    `dry_run`, would be), and a message if changing it failed. Both None
    when there is nothing to do.
    """
    if dropin_path(cgroup_name_to_unit(esc.scope)).is_file():
        return None, None
    want = _live_limits(esc.service_cgroup)
    have = _live_limits(esc.scope_cgroup)
    if want is None or have is None or want == have:
        return None, None
    if have != _UNLIMITED and _get_owner(esc.scope_cgroup) is None:
        return None, None
    change = f"{esc.scope}: {_describe_limits(want)}, following {esc.service}"
    if dry_run:
        return change, None
    cp = set_property_runtime(esc.scope, **_limits_to_props(want))
    if cp.returncode != 0:
        return None, (
            f"could not limit {esc.scope} (main process of {esc.service}): "
            + cp.stderr.strip()
        )
    _set_owner(
        esc.scope_cgroup,
        None if want == _UNLIMITED else cgroup_name_to_unit(esc.service),
    )
    return change, None


def sync_followed_scopes(tree: CGroupTree, dry_run: bool = False) -> list[str]:
    """Carry the limits of every running, cgwatch-penned service over to
    the scope its main process escaped into, if it did.

    Idempotent: a scope that already matches is not touched. Returns one
    line per change made (or, with `dry_run`, that would be made) and per
    failure -- the daemon prints them to the journal.
    """
    penned = {u for u in list_limited_units() if u.endswith(".service")}
    if not penned:
        return []
    instances = [
        cg.name for cg in tree.all_cgroups()
        if cg.name.endswith(".service") and cgroup_name_to_unit(cg.name) in penned
    ]
    lines = []
    for esc in escaped_scopes(instances):
        change, error = follow_escape(esc, dry_run)
        if change:
            lines.append(change)
        if error:
            lines.append(error)
    return lines


def followed_owner(scope_unit: str) -> str | None:
    """Template of the service a running scope's limit currently follows,
    or None: the scope carries the owner mark, has no pen of its own, and
    that service is still penned."""
    if not scope_unit.endswith(".scope") or is_template(scope_unit):
        return None
    if dropin_path(cgroup_name_to_unit(scope_unit)).is_file():
        return None
    for props in _show_units([scope_unit]):
        cgroup_path = props.get("ControlGroup", "")
        owner = _get_owner(cgroup_path) if cgroup_path else None
        if owner and dropin_path(owner).is_file():
            return owner
    return None


# --- orchestration --------------------------------------------------------


@dataclass
class ApplyResult:
    ok: bool = True
    wrote_dropin: bool = False
    reloaded: bool = False
    set_runtime: bool = False
    messages: list[str] = field(default_factory=list)

    def fail(self, msg: str) -> "ApplyResult":
        self.ok = False
        self.messages.append(msg)
        return self

    def warn(self, msg: str) -> "ApplyResult":
        self.messages.append(msg)
        return self


class ServiceManager:
    """High-level operations on a unit's cgwatch drop-in."""

    def _follow_running(self, instance_unit: str, res: ApplyResult) -> None:
        """A running service's live limits just changed: carry them over
        to the scope its main process escaped into, if it did, without
        waiting for the daemon's next rescan."""
        for esc in escaped_scopes([instance_unit]):
            _, error = follow_escape(esc)
            if error:
                res.warn(error)

    def apply(
        self,
        instance_unit: str,
        memory_max: str | None,
        cpu_quota: str | None,
    ) -> ApplyResult:
        """Write drop-in + reload + set-property for immediate effect.

        ``memory_max`` / ``cpu_quota`` are already-normalized values
        from :func:`parse_memory` / :func:`parse_cpu_quota`. ``None``
        means "don't touch that key"; empty string means "clear".
        """
        res = ApplyResult()
        if memory_max is None and cpu_quota is None:
            return res.fail("nothing to apply")

        template = cgroup_name_to_unit(instance_unit)

        try:
            write_dropin(template, memory_max=memory_max, cpu_quota=cpu_quota)
            res.wrote_dropin = True
        except OSError as e:
            return res.fail(f"write failed: {e}")

        reload_cp = daemon_reload()
        res.reloaded = reload_cp.returncode == 0
        if not res.reloaded:
            res.warn(f"daemon-reload failed: {reload_cp.stderr.strip()}")

        props: dict[str, str] = {}
        if memory_max is not None:
            props["MemoryMax"] = memory_max
        if cpu_quota is not None:
            props["CPUQuota"] = cpu_quota
        set_cp = set_property_runtime(instance_unit, **props)
        res.set_runtime = set_cp.returncode == 0
        if not res.set_runtime:
            res.warn(
                "runtime apply failed (persisted, applies on next start): "
                + set_cp.stderr.strip()
            )
        else:
            self._follow_running(instance_unit, res)
        return res

    def unlimit(self, instance_unit: str) -> ApplyResult:
        res = ApplyResult()
        owner = followed_owner(instance_unit)
        if owner:
            # Its limit is a copy of that service's; resetting it here would
            # only last until the next sync puts it back.
            return res.fail(
                f"this scope follows {short_unit_name(owner)}: unlimit that "
                "instead, or edit this one to give the scope its own limit"
            )
        template = cgroup_name_to_unit(instance_unit)

        try:
            delete_dropin(template)
            res.wrote_dropin = True
        except OSError as e:
            res.warn(f"delete failed: {e}")

        reload_cp = daemon_reload()
        res.reloaded = reload_cp.returncode == 0
        if not res.reloaded:
            res.warn(f"daemon-reload failed: {reload_cp.stderr.strip()}")

        set_cp = set_property_runtime(
            instance_unit, MemoryMax="infinity", CPUQuota="", MemoryHigh=""
        )
        res.set_runtime = set_cp.returncode == 0
        if not res.set_runtime:
            res.warn(
                "runtime unlimit failed: " + set_cp.stderr.strip()
            )
        else:
            self._follow_running(instance_unit, res)
        return res


# --- apply decision logic ---------------------------------------------------
#
# Shared "resolve a typed/passed unit name -> validate MemoryMax/CPUQuota ->
# ServiceManager().apply()" sequence behind ``jsonapi._cmd_apply`` and the
# TUI's ``AddServiceModal._save``/``CGModalScreen._apply_limits``. This is
# pure decision logic -- no presentation. Each caller turns the returned
# ``ResolveOutcome`` into its own user-facing form (JSON for the CLI,
# ``_show_error``/``app.notify`` for the TUI).


@dataclass
class ResolveOutcome:
    """Structured outcome of the shared unit-resolve/validate/apply flow.

    Exactly one of ``error`` / ``apply_result`` is meaningful:
    ``error`` is set when resolution or validation failed *before*
    :meth:`ServiceManager.apply` ran (``apply_result`` is ``None`` then);
    otherwise ``apply_result`` carries the (possibly itself failed)
    :class:`ApplyResult` from the actual apply call.
    """
    ok: bool
    unit: str
    error: str | None = None
    apply_result: ApplyResult | None = None


def apply_limits(
    target: str,
    mem_raw: str | None,
    cpu_raw: str | None,
    *,
    empty_message: str = "set at least one of MemoryMax / CPUQuota",
) -> ResolveOutcome:
    """Parse MemoryMax/CPUQuota input and apply them to `target`.

    The shared "parse -> both-None check -> ``ServiceManager().apply()``"
    tail of the apply sequence: used directly by the TUI's
    ``CGModalScreen._apply_limits`` (for both ``AddServiceModal`` and
    ``EditLimitsModal``) and as the second half of :func:`resolve_and_apply`
    below (used by the CLI and ``AddServiceModal``).
    """
    mem, err = parse_memory(mem_raw)
    if err:
        return ResolveOutcome(ok=False, unit=target, error=f"MemoryMax: {err}")
    cpu, err = parse_cpu_quota(cpu_raw)
    if err:
        return ResolveOutcome(ok=False, unit=target, error=f"CPUQuota: {err}")
    if mem is None and cpu is None:
        return ResolveOutcome(ok=False, unit=target, error=empty_message)
    res = ServiceManager().apply(target, mem, cpu)
    return ResolveOutcome(ok=res.ok, unit=target, apply_result=res)


def resolve_and_apply(
    unit_raw: str,
    mem_raw: str | None,
    cpu_raw: str | None,
    *,
    edit: bool = False,
    empty_message: str = "set at least one of MemoryMax / CPUQuota",
) -> ResolveOutcome:
    """Full "resolve a typed unit name -> validate it's known -> parse
    MemoryMax/CPUQuota -> apply" decision sequence, shared by the CLI's
    ``apply`` command and the TUI's ``AddServiceModal._save``.

    ``unit_raw`` is used as-is apart from the blank check (callers that
    pre-strip user input, like the TUI's ``Input.value.strip()``, and
    callers that don't, like the CLI's raw ``args.unit``, both keep their
    existing behavior).

    ``edit=True`` mirrors ``EditLimitsModal``'s save path: skip the
    unit-existence rejection for an unknown unit (so the persistent
    drop-in still gets written even if the instance already exited) while
    still consulting :func:`find_running_instance` to pick the runtime
    target. Default (``edit=False``, the add-service path) keeps the
    rejection.
    """
    unit = unit_raw
    if not unit.strip():
        return ResolveOutcome(ok=False, unit=unit, error="pick or type a unit name")
    if not unit.endswith(_UNIT_SUFFIXES):
        unit = unit + ".service"

    runtime_target = find_running_instance(unit)
    if (
        not edit
        and runtime_target is None
        and not is_template(unit)
        and not unit_exists(unit)
    ):
        return ResolveOutcome(ok=False, unit=unit, error=f"systemd doesn't know unit '{unit}'")

    outcome = apply_limits(
        runtime_target or unit, mem_raw, cpu_raw, empty_message=empty_message,
    )
    outcome.unit = unit
    return outcome
