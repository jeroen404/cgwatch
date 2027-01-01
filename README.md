
# Tame the desktop

Put all browsers in a pen!

Stop one application from using all memory and slowing down the entire computer/desktop and possibly killing random processes.
Uses Linux CGroups. ( https://en.wikipedia.org/wiki/Cgroups )

## Compatibility / Requirements

This project only works when applications are launched as user systemd
services/scopes (so they can be discovered and controlled with
`systemctl --user`).

| Environment | Support Level | Note |
|---|---|---|
| KDE Plasma | Native | Works out of the box. Apps are launched as individual units in modern Plasma systemd startup. |
| GNOME | Partial | Works for Flatpaks or apps launched via `systemd-run --user`. Many standard app launches are not tracked as discrete units. |
| Others (XFCE, i3, etc.) | Manual | Usually requires launching apps via `systemd-run --user` for cgwatch to see them as separate units/scopes. |

The TUI also needs a recent `textual` version. It works with Debian 13's
package, but not with the older Debian 12 package.

# Install

Every release is published as a `.deb`, built on Debian 13, in a small apt
repository:

```shell
echo "deb [trusted=yes] https://jeroen404.github.io/cgwatch ./" | sudo tee /etc/apt/sources.list.d/cgwatch.list
sudo apt update
sudo apt install cgwatch
```

The repository is not signed. `trusted=yes` tells apt to accept it without
checking a signature, so you are relying on HTTPS and GitHub Pages alone.

The package holds the daemon (`cgwatcherd`), the TUI (`cgwatcher`), the Plasma
widget and its helper (`cgwatch-cli`). It does not start the daemon, which
runs per user:

```shell
systemctl --user enable --now cgwatcherd.service
```

An upgrade does not restart what is already running. To get the new version:

```shell
systemctl --user restart cgwatcherd.service
systemctl --user restart plasma-plasmashell.service   # only if you use the widget
```

The `.deb` files of the three latest releases are also on the
[releases page](https://github.com/jeroen404/cgwatch/releases). To run from a
checkout instead, see [Install daemon](#install-daemon) and the widget's
[Install](#install-1).

# Daemon
## Notification Popup

Gives a warning when apps are using too much memory.

![Notification Popup](doc/popup.png)

## What counts as used memory

The percentage in the notifications, the TUI and the widget is the memory the
app could not do without, against its limit. That is everything the kernel
charges to the app's cgroup (`memory.current`), minus what the kernel takes
back for free the moment the app runs short:

- page cache: files the app read or wrote. Not tmpfs or shared memory, which
  cannot be dropped and stay counted.
- memory the app has already handed back with `MADV_FREE` and the kernel has
  not collected yet. A long-running Firefox holds gigabytes of this.

The second one is expensive to measure: the cgroup's own counters cannot tell
it apart from freed pages the app has since reused, so it has to be read from
every process (`/proc/<pid>/smaps_rollup`). cgwatch does that only for an app
where it could amount to 1% of the limit or more, and then at most once a
minute, which costs about half a second of CPU for a 15 GiB Firefox. In
between, that part of the figure is up to a minute old. Hover the memory line
in the widget to see the breakdown.

## Install daemon

If manually installing

Edit cgwatcherd.service for right path and copy to ~/.config/systemd/user/cgwatcherd.service
```shell
systemctl --user daemon-reload
```

Enable it
```shell
systemctl --user enable cgwatcherd.service
systemctl --user start cgwatcherd.service
```

## Config

~/.config/cgwatch/cgwatcherd.ini

This file is auto-created with defaults on first run. Example:

```ini
[Thresholds]
warning_percent = 80
critical_percent = 90
reset_hysteresis = 5

[Timing]
check_interval_sec = 2
process_list_multiplier = 5
notification_timeout_ms = 15000

[Look]
myname = CGWatcherd
icon = face-worried-symbolic.symbolic.png

[Scopes]
follow = true
```

`warning_percent`: send a normal warning notification when a limited app reaches this percentage of its `MemoryMax`.

`critical_percent`: send a critical notification when a limited app reaches this percentage of its `MemoryMax`.

`reset_hysteresis`: suppress repeat notifications until usage rises by this many additional percentage points; notification state is also reset once usage drops below `warning_percent - reset_hysteresis`.

`check_interval_sec`: how often the daemon re-checks memory usage for already tracked limited apps.

`process_list_multiplier`: how many check intervals to wait before rescanning the cgroup tree for the current list of limited apps. The effective rescan period is `check_interval_sec * process_list_multiplier`.

`notification_timeout_ms`: how long the popup notification stays visible, in milliseconds.

`myname`: application name shown in the desktop notification.

`icon`: icon name or icon path passed to `notify-send` for the notification.

`follow`: also limit the scope a limited app moved its main process into (see
[Apps that leave their service](#apps-that-leave-their-service)). Set to
`false` to make the daemon notify only and never change a limit. A config file
written by an older version has no `[Scopes]` section; that means `true`.



## see status
```shell
systemctl --user status cgwatcherd
journalctl --user -u cgwatcherd -f
```

# CLI
## CLI Interface
![CLI Interface](doc/cli.png)

## Run cli

```shell
cgwatcher
```

## Setting limits

Use the interactive TUI to add and manage memory/CPU limits for desktop services.

| Key | Action |
|-----|--------|
| `↑` / `↓` | Navigate between services (highlight fades after 3 s) |
| `enter` | Edit limits for the focused service |
| `+` / `-` | Increase or decrease MemoryMax by 10% |
| `a` | Add a limit to a new service |
| `delete` | Remove the cgwatch limit from the focused service |
| `n` | Toggle between service description and short name |
| `q` | Quit |

Limits are stored as drop-in files at
`~/.config/systemd/user/<service>.d/zz-cgwatch.conf` and take effect
immediately on the running instance via `systemctl --user set-property`.
The `zz-` prefix ensures they override any other drop-ins in the same
directory without touching those files.

Scopes can be limited the same way as services. A scope named after a pid
(`app-org.kde.konsole-12345.scope`) is stored under systemd's prefix form,
`app-org.kde.konsole-.scope.d/zz-cgwatch.conf`, so the limit applies to
every such scope, including ones started later. In the list a scope is
shown as `name (scope)`.

## Apps that leave their service

Chrome and apps built on it (seen with Signal, Slack and Spotify) are
started by the desktop as `app-<name>@<id>.service`, and then move their
main process into a scope they create themselves, such as
`app-com.google.Chrome-<pid>.scope`. A limit on the service alone does not
cover what runs there. For Chrome that is the whole browser.

cgwatch handles this by *following*: when a service you limited has its main
process in such a scope, the scope gets the same MemoryMax and CPUQuota as
the service. It appears in the list as its own row, named after the app
(`google-chrome (scope)`), and changes whenever you change or remove the
service's limit.

- It happens when you save a limit, and for apps started later from
  `cgwatcherd`, at its next rescan (every `check_interval_sec *
  process_list_multiplier` seconds, 10 by default). Until then a freshly
  started app's scope is not limited, and without the daemon running nothing
  follows new starts.
- Service and scope are two cgroups, each with its own copy of the limit: an
  app that fills both can use up to twice the number you set.
- To size a followed scope differently, edit its row. It then has a limit of
  its own (stored like any other scope's) and is no longer changed by
  following; "unlimit" on that row returns it to following.
- A scope that already has a limit cgwatch did not set is never touched.

The TUI config file is `~/.config/cgwatch/cgwatch.ini` and is created on first
run if it does not already exist. Optional settings:

```ini
[cgwatcher]
show_descriptions = false
```

`show_descriptions = false` starts the list with short unit names. If you
toggle descriptions with `n`, cgwatch saves the current setting on exit and
uses it as the next startup default.

# Plasma widget

A small KDE Plasma 6 panel widget (`plasmoid/`) — a native third client
alongside the TUI and the notification daemon. The panel shows a compact
gauge (calm/warning/critical, throttle badge); its popup lists the same
limited cgroups as the TUI with live CPU%/throttle deltas, and offers the
same actions: edit a limit inline, unlimit a service, or add a limit to a
running-but-unlimited service.

![Plasma widget popup](doc/plasmoid.png)

It talks to a small stateless helper, `cgwatch-cli` (`cgwatch/jsonapi.py`),
run on a timer — the widget itself never touches systemd/cgroups directly.

## Install

The Debian package already installs the widget for every user. From a
checkout:

```shell
./plasmoid/install.sh          # copy install
./plasmoid/install.sh --link   # dev mode: symlink the repo in as the package
./plasmoid/install.sh --uninstall
```

Then add it from panel right-click -> *Add Widgets…* -> **CGWatch**.
Plasma picks up a brand-new widget live, but its QML component cache is
process-wide, so after editing the widget's code (`--link` dev mode) or
updating an already-installed copy, restart Plasma to load it:

```shell
systemctl --user restart plasma-plasmashell.service
```

## Settings

Right-click the widget -> *Configure CGWatch…*.

`cgwatch-cli` must be resolvable at the point plasmashell invokes it, which
**may not include `~/.local/bin`** even if your login shell's `PATH` does —
if the widget reports "cgwatch-cli not found", set **Helper command** to an
absolute path (e.g. `~/.local/bin/cgwatch-cli` or wherever `pip`/`setup.py`
installed the entry point) in the General settings page. Leave it at the
`cgwatch-cli` default otherwise.

Poll interval, request timeout, and the warning/critical memory thresholds
are also configurable there; the Display page toggles descriptions vs. unit
names in the popup and the panel's throttle badge.

## Mock mode (no live systemd session needed)

Point **Helper command** at the bundled mock script and drive it with a
scenario file. The script answers from `plasmoid/fixtures/`, so it only works
from a checkout (the Debian package does not ship it):

```shell
# Helper command (widget settings): /path/to/cgwatch/plasmoid/tools/mock-cgwatch-cli.sh
mkdir -p ~/.cache/cgwatch
echo critical > ~/.cache/cgwatch/scenario
```

Scenarios: `calm`, `warning`, `critical`, `throttled`, `many`, `fail`
(simulated crash), `missing` (simulated missing helper), `badjson`,
`applyfail` and `applywarn` (`apply` action outcomes; `unlimit` always
succeeds in mock mode). Unset/unknown falls back to `calm`.

# Build
```shell
debuild -us -uc -b
```
