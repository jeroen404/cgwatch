import os
import re

from cgwatch import lazyfree

SYSFS_CGROUP_PATH = "/sys/fs/cgroup"

_MEMORY_STAT_KEYS = ("file", "shmem", "inactive_file", "active_file")

# Lazily freed memory is only measured for a cgroup where it could amount to
# at least this share of the memory limit: the measurement is expensive.
LAZYFREE_MIN_PERCENT = 1

# Extended attribute cgwatch.service puts on a scope's cgroup directory when
# it limits that scope on behalf of a service (a "followed" scope: the
# service's main process moved itself into it). The value is the owning
# service's template unit name. Read here only to label the scope after the
# app the user actually penned.
OWNER_XATTR = "user.cgwatch_owner"

# "app-foo-1234.scope", or its drop-in prefix form "app-foo-.scope": a scope
# whose last dash-separated segment is a pid (or was, before it was cut off).
_SCOPE_INSTANCE_RE = re.compile(r"^(.+)-\d*\.scope$")


def _list_child_dirs(path):
    """Names of the directories directly under `path`.

    os.scandir reports the entry type straight from the directory listing,
    so this costs no stat() per entry -- a cgroup directory holds ~60 files
    next to its child cgroups, and listdir()+isdir() over a whole user.slice
    was the single most expensive part of every poll.
    """
    with os.scandir(path) as entries:
        return [entry.name for entry in entries if entry.is_dir(follow_symlinks=False)]


def short_unit_name(name):
    """Human-sized name for a unit or cgroup directory name.

    ``app-firefox\\x2desr@<uuid>.service`` -> ``firefox-esr`` (the same for
    the ``@.service`` template form); ``app-com.google.Chrome-1234.scope`` ->
    ``com.google.Chrome`` (the same for the ``-.scope`` prefix form).
    """
    if name.endswith(".scope"):
        m = _SCOPE_INSTANCE_RE.match(name)
        name = m.group(1) if m else name[: -len(".scope")]
    elif "@" in name:
        name = name.split("@")[0]
    if name.startswith("app-"):
        name = name[4:]
    return name.replace("\\x2d", "-")


class CGroup:
    def __init__(self, name, parent=None):
        self.name = name
        self.parent = parent
        self.children = []
        if parent:
            parent.add_child(self)
        self.cpu_usage_history = CGroupCPUUsageHistory(self)

    def add_child(self, child):
        self.children.append(child)
    def get_path(self):
        if self.parent:
            return f"{self.parent.get_path()}/{self.name}"
        return self.name
    def get_sysfs_path(self):
        return f"{SYSFS_CGROUP_PATH}/{self.get_path()}"
    def get_sysfs_children(self):
        # read the sysfs directory to find child cgroups
        try:
            return _list_child_dirs(self.get_sysfs_path())
        except (FileNotFoundError, NotADirectoryError):
            return []
    def build_subtree(self):
        children_names = self.get_sysfs_children()
        for child_name in children_names:
            child_cgroup = CGroup(child_name, parent=self)
            child_cgroup.build_subtree()
    def update_subtree(self):
        # Update existing children and add new ones
        current_children_names = set(self.get_sysfs_children())
        existing_children_names = set(child.name for child in self.children)
        # Remove deleted children
        self.children = [child for child in self.children if child.name in current_children_names]
        # Update existing children
        for child in self.children:
            child.update_subtree()
        # Add new children
        for child_name in current_children_names - existing_children_names:
            child_cgroup = CGroup(child_name, parent=self)
            child_cgroup.build_subtree()
    def get_memory_limit(self):
        limit_file = os.path.join(self.get_sysfs_path(), "memory.max")
        try:
            with open(limit_file, "r") as f:
                limit = f.read().strip()
                return limit
        except FileNotFoundError:
            return "max"
    def has_memory_limit(self):
        limit = self.get_memory_limit()
        return limit != "max"
    def get_current_memory_usage(self):
        usage_file = os.path.join(self.get_sysfs_path(), "memory.current")
        try:
            with open(usage_file, "r") as f:
                usage = f.read().strip()
                return usage
        except FileNotFoundError:
            return "0"
    def _read_memory_stat(self):
        """The memory.stat counters used below; 0 for any that is missing."""
        stat = dict.fromkeys(_MEMORY_STAT_KEYS, 0)
        stat_file = os.path.join(self.get_sysfs_path(), "memory.stat")
        try:
            with open(stat_file, "r") as f:
                for line in f:
                    key, value = line.strip().split()
                    if key in stat:
                        stat[key] = int(value)
        except FileNotFoundError:
            pass
        return stat
    @staticmethod
    def _cache_from(stat):
        # Page cache the kernel can drop: memory.stat's "file" minus "shmem".
        # "file" also counts tmpfs and shared memory, which cannot be dropped
        # (only swapped, like the app's own memory), so that part has to stay
        # in the usage figure. The counters are not read atomically: never go
        # negative.
        return max(0, stat["file"] - stat["shmem"])
    def _lazyfree_from(self, stat):
        # Memory the app handed back with MADV_FREE that the kernel has not
        # taken yet (see cgwatch.lazyfree). Such pages sit on the file list
        # next to the page cache, so what that list holds beyond the page
        # cache is the most there can be -- but pages the app has since
        # reused are still in there too. Only when that is enough to move
        # the percentage is the real number worth its price.
        limit = self.get_memory_limit()
        if limit == "max" or int(limit) == 0:
            return 0
        possible = stat["inactive_file"] + stat["active_file"] - self._cache_from(stat)
        if possible * 100 < int(limit) * LAZYFREE_MIN_PERCENT:
            return 0
        measured = lazyfree.get(self.get_sysfs_path())
        if measured is None:
            return 0
        return max(0, min(measured, possible))
    def get_memory_cache(self):
        return self._cache_from(self._read_memory_stat())
    def get_memory_lazyfree(self):
        return self._lazyfree_from(self._read_memory_stat())
    def get_effective_memory_usage(self):
        # What the app could not do without: everything charged to it, minus
        # what the kernel takes back for free when the cgroup runs short.
        stat = self._read_memory_stat()
        reclaimable = self._cache_from(stat) + self._lazyfree_from(stat)
        return max(0, int(self.get_current_memory_usage()) - reclaimable)
    def get_percent_memory_usage(self):
        limit = self.get_memory_limit()
        usage = self.get_effective_memory_usage()
        if limit == "max" or int(limit) == 0:
            return 0.0
        return (int(usage) / int(limit)) * 100
    def get_cpu_quotum(self):
        quota_file = os.path.join(self.get_sysfs_path(), "cpu.max")
        try:
            with open(quota_file, "r") as f:
                quotaline = f.read().strip()
                quota_value = quotaline.split()[0]
                quota_unit = quotaline.split()[1]
                if quota_value == "max":
                    return "max"
                quota = int(quota_value) / int(quota_unit) * 100
                return quota
        except FileNotFoundError:
            return "max"
    def has_cpu_quota(self):
        quota = self.get_cpu_quotum()
        return quota != "max"
    # usage_usec 212910650
    # user_usec 141909552
    # system_usec 71001097
    # nice_usec 0
    # nr_periods 196783
    # nr_throttled 311
    # throttled_usec 89540730
    # nr_bursts 0
    # burst_usec 0
    def get_cpu_stat(self):
        usage_file = os.path.join(self.get_sysfs_path(), "cpu.stat")
        try:
            with open(usage_file, "r") as f:
                lines = f.readlines()
                usage_dict = {}
                for line in lines:
                    key, value = line.strip().split()
                    usage_dict[key] = value
                return usage_dict
        except FileNotFoundError:
            return {}
    def refresh_cpu_usage_history(self):
        stat = self.get_cpu_stat()
        self.cpu_usage_history.refresh(stat)
    def get_cpu_last_usage_percent(self):
        self.refresh_cpu_usage_history()
        return self.cpu_usage_history.get_last_cpu_usage_percent()
    def throttled_since_last(self):
        return self.cpu_usage_history.throttled_since_last()
    def get_owner_unit(self):
        """Template unit of the service this scope is limited on behalf of
        (see OWNER_XATTR), or None."""
        try:
            raw = os.getxattr(self.get_sysfs_path(), OWNER_XATTR)
        except (OSError, AttributeError):
            return None
        return raw.decode("utf-8", "replace") or None

    def get_short_name(self):
        if self.name.endswith(".scope"):
            # A followed scope is named after the app the user penned:
            # Spotify's main process lives in "app-org.chromium.Chromium-…",
            # which nobody would recognise.
            return f"{short_unit_name(self.get_owner_unit() or self.name)} (scope)"
        return short_unit_name(self.name)

    def __repr__(self):
        return f"CGroup(name={self.name}, children={len(self.children)})"       


class CGroupCPUUsageHistory:
    PERIOD_USEC = 100000  # cgroup cpu period in microseconds    
    def __init__(self, cgroup: CGroup, max_length: int = 60):
        self.cgroup = cgroup
        self.max_length = max_length
        self.usage_history = []
    def refresh(self,stat: dict):
        self.usage_history.append(stat)
        if len(self.usage_history) > self.max_length:
            self.usage_history.pop(0)
    def get_last_cpu_usage_percent(self):
        if len(self.usage_history) >= 2:
            periods_diff = int(self.usage_history[-1].get("nr_periods", 0)) - int(self.usage_history[-2].get("nr_periods", 0))
            usage_diff = int(self.usage_history[-1].get("usage_usec", 0)) - int(self.usage_history[-2].get("usage_usec", 0))
            usec_passed = periods_diff * self.PERIOD_USEC
            cpu_percent = (usage_diff / usec_passed) * 100 if usec_passed > 0 else 0.0
            return cpu_percent
        return 0.0
    def throttled_since_last(self):
        if len(self.usage_history) >= 2:
            throttled_diff = int(self.usage_history[-1].get("nr_throttled", 0)) - int(self.usage_history[-2].get("nr_throttled", 0))
            # Clamp negatives: nr_throttled is a cumulative counter that resets
            # to 0 when the service restarts (new cgroup, fresh counters), which
            # would otherwise yield a bogus negative "throttled since last".
            # Mirrors logic.js throttledDelta()'s clamp.
            return max(0, throttled_diff)
        return 0
            

def _walk(cgroup):
    """Pre-order depth-first traversal of a cgroup subtree: `cgroup`
    itself, then each child's subtree, in child-list order.

    Shared by `CGroupTree.all_cgroups`/`map_cgroups`/`filter_cgroups` and
    `__repr__`, which previously each hand-rolled an identical recursive
    `traverse()` closure.
    """
    yield cgroup
    for child in cgroup.children:
        yield from _walk(child)


def _depth(cgroup):
    """Distance from `cgroup` to the tree root, by walking `.parent`."""
    depth = 0
    node = cgroup.parent
    while node is not None:
        depth += 1
        node = node.parent
    return depth


class CGroupTree:

    def __init__(self, root_name):
        self.root = CGroup(root_name)
        self.build_tree()

    def build_tree(self):
        self.root.build_subtree()
    def update_tree(self):
        self.root.update_subtree()

    def all_cgroups(self):
        return list(_walk(self.root))
    def map_cgroups(self, func):
        return [func(cg) for cg in _walk(self.root)]
    def filter_cgroups(self, predicate):
        return [cg for cg in _walk(self.root) if predicate(cg)]
    def get_memory_limited_cgroups(self):
        return self.filter_cgroups(lambda cg: cg.has_memory_limit())
    def get_cpu_limited_cgroups(self):
        return self.filter_cgroups(lambda cg: cg.has_cpu_quota())
    def __repr__(self):
        result = ""
        for cg in _walk(self.root):
            result += "  " * _depth(cg) + repr(cg) + "\n"
        return result


