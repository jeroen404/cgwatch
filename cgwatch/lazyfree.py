"""Lazily freed memory of a cgroup: pages its processes handed back with
madvise(MADV_FREE) that the kernel has not taken yet.

The kernel takes those pages first, and for free, when the cgroup runs short,
so they are no more "in use" than page cache. memory.current still counts
them, though, and memory.stat cannot tell them apart: a freed page stays on
the cgroup's file list after the app has written to it again, until the
kernel next looks. On a long-running Firefox that list held 5.2 GiB of such
pages while only 2.7 GiB were still free. Only /proc/<pid>/smaps_rollup
knows, and reading it walks the process's page tables: about 35 ms of CPU per
GiB the process has mapped.

So a measurement is taken at most once per REFRESH_SEC per cgroup and kept in
a small file under $XDG_RUNTIME_DIR, shared by the daemon, the TUI and every
cgwatch-cli run. Every failure errs towards "nothing was freed", which counts
the memory as in use: the figure then reads high, never low.
"""

import json
import os
import time

PROC_PATH = "/proc"

# How old a measurement may get. An app that reuses its freed pages inside
# this window reads low for that long, by at most the cached amount.
REFRESH_SEC = 60

# Stop a measurement after this long and keep the sum so far. A partial sum
# is a lower bound, so it is safe; the widget waits 10 s for the helper.
BUDGET_SEC = 1.0


def _cache_path():
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime_dir:
        return None
    return os.path.join(runtime_dir, "cgwatch", "lazyfree.json")


def _load(path):
    try:
        with open(path, "r") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _entry(data, cgroup_dir):
    """(timestamp, bytes) stored for `cgroup_dir`, or None."""
    try:
        stamp, value = data.get(cgroup_dir)
        return float(stamp), int(value)
    except (TypeError, ValueError):
        return None


def _store(path, cgroup_dir, stamp, value):
    """Write one entry into the cache file. False if that is not possible."""
    # Read again: another process may have stored its own entry meanwhile.
    data = _load(path)
    data[cgroup_dir] = [stamp, value]
    # Cgroups come and go with every app start; do not let the file grow.
    data = {key: entry for key, entry in data.items()
            if key == cgroup_dir or os.path.isdir(key)}
    tmp = f"{path}.{os.getpid()}.tmp"
    try:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        with open(tmp, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError:
        return False
    return True


def _pids(cgroup_dir):
    """Pids of every process in the cgroup at `cgroup_dir` and below it."""
    for dirpath, _dirnames, _filenames in os.walk(cgroup_dir):
        try:
            with open(os.path.join(dirpath, "cgroup.procs"), "r") as f:
                fields = f.read().split()
        except OSError:
            continue
        for field in fields:
            if field.isdigit():
                yield int(field)


def _process_lazyfree(pid):
    """LazyFree of one process in bytes; 0 if it is gone or not readable."""
    try:
        with open(f"{PROC_PATH}/{pid}/smaps_rollup", "r") as f:
            for line in f:
                if line.startswith("LazyFree:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


def measure(cgroup_dir, budget_sec=BUDGET_SEC):
    """Lazily freed bytes of the cgroup at `cgroup_dir`, measured now.

    Expensive: see the module docstring. Use get() instead.
    """
    deadline = time.monotonic() + budget_sec
    total = 0
    for pid in _pids(cgroup_dir):
        total += _process_lazyfree(pid)
        if time.monotonic() >= deadline:
            break
    return total


def get(cgroup_dir):
    """Lazily freed bytes of the cgroup at `cgroup_dir`, at most REFRESH_SEC
    old. None when there is nowhere to remember a measurement: measuring on
    every call instead would cost more than the number is worth.
    """
    path = _cache_path()
    if path is None:
        return None
    now = time.time()
    known = _entry(_load(path), cgroup_dir)
    # A timestamp from the future (clock set back) counts as stale.
    if known is not None and 0 <= now - known[0] < REFRESH_SEC:
        return known[1]
    # Claim the refresh before paying for it, so the daemon and the widget
    # helper do not both measure when an entry runs out. Whoever asks while
    # the measurement runs gets the previous value, or 0 if that is too old
    # to mean anything.
    recent = known is not None and 0 <= now - known[0] < 2 * REFRESH_SEC
    if not _store(path, cgroup_dir, now, known[1] if recent else 0):
        return None
    value = measure(cgroup_dir)
    _store(path, cgroup_dir, now, value)
    return value
