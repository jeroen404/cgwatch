#!/bin/bash
# Stand-in for cgwatch-cli that answers from ../fixtures instead of the live
# system, so the widget can be worked on and shown without real limited apps.
# Point the widget's "Helper command" setting at this file, then choose what
# it answers with a scenario file:
#
#   echo critical > ~/.cache/cgwatch/scenario
#
#   calm warning critical throttled many   what "dump" returns
#   badjson     "dump" returns JSON that is cut off halfway
#   fail        every command crashes: a line on stderr, exit 1
#   missing     every command exits 127, like a helper that is not installed
#   applyfail   "apply" is refused; "dump" is calm
#   applywarn   "apply" succeeds with a warning; "dump" is calm
#
# No scenario file, or a name not listed here, means calm. "unlimit" always
# succeeds. Exit codes and output shapes follow cgwatch/jsonapi.py.
set -u

fixtures="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")/../fixtures"
scenario_file="${XDG_CACHE_HOME:-$HOME/.cache}/cgwatch/scenario"

scenario=""
if [ -r "$scenario_file" ]; then
    read -r scenario < "$scenario_file" || true
fi

case "$scenario" in
    fail)
        echo "mock-cgwatch-cli: simulated crash (scenario 'fail')" >&2
        exit 1
        ;;
    missing)
        echo "cgwatch-cli: command not found" >&2
        exit 127
        ;;
esac

# throttled.json and many.json carry bare @USAGE@/@PERIODS@/@THROTTLED@ tokens
# in one cgroup's cpu_stat. They are filled from the clock, so that cgroup
# shows a steady 70% CPU and two throttled periods a second whatever the poll
# interval is. plasmoid/tools/test-logic.js substitutes the same tokens.
dump_fixture() {
    local now_ms periods
    now_ms=$(( $(date +%s%N) / 1000000 ))
    periods=$(( now_ms / 100 ))          # the kernel's 100 ms cpu period
    sed -e "s/@USAGE@/$(( periods * 70000 ))/g" \
        -e "s/@PERIODS@/$periods/g" \
        -e "s/@THROTTLED@/$(( periods / 5 ))/g" \
        -e "s/\"ts_ms\": [0-9]*/\"ts_ms\": $now_ms/" \
        "$fixtures/$1.json"
}

case "${1:-}" in
    dump)
        case "$scenario" in
            badjson)
                cat "$fixtures/badjson.txt"
                exit 0
                ;;
            warning|critical|throttled|many) fixture="$scenario" ;;
            *) fixture=calm ;;
        esac
        if [[ " $* " == *" --no-candidates "* ]]; then
            # Like the real helper: leave the key out, not empty.
            dump_fixture "$fixture" | python3 -c '
import json, sys
dump = json.load(sys.stdin)
dump.pop("candidates", None)
json.dump(dump, sys.stdout)'
        else
            dump_fixture "$fixture"
        fi
        ;;
    apply)
        case "$scenario" in
            applyfail) cat "$fixtures/apply-fail.json" ;;
            applywarn) cat "$fixtures/apply-warn.json" ;;
            *) cat "$fixtures/apply-ok.json" ;;
        esac
        ;;
    unlimit)
        cat "$fixtures/unlimit-ok.json"
        ;;
    *)
        echo "usage: mock-cgwatch-cli.sh {dump [--no-candidates] | apply UNIT ... | unlimit UNIT}" >&2
        exit 2
        ;;
esac
