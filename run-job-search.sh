#!/bin/sh
set -eu
umask 077

project=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
report_dir="$project/.aihawk/reports"
mkdir -p "$report_dir"
report="$report_dir/latest-us-it-search.md"

export_report() {
    if [ ! -f "$report" ]; then
        echo 'No completed broad search report is saved yet.'
        return 1
    fi
    printf '%s' 'REPORT_B64 '
    base64 -w0 "$report"
    printf '\n'
}

if [ "${1:-}" = --latest ]; then
    export_report
    exit
fi

# The desktop shortcut and the chat command share one on-demand search.
exec 9>"$report_dir/job-search.lock"
if ! flock -n 9; then
    echo 'An AIHawk search is already running.'
    exit 1
fi

if [ "${1:-}" = --background ]; then
    nohup timeout 35m sh "$project/run-micro.sh" --job-search --report "$report" >"$report_dir/latest-search.log" 2>&1 </dev/null &
    echo 'AIHawk started a U.S. search. New 5/5 matches will be sent to the configured Discord channel.'
    exit
fi
if [ "${1:-}" = --query ]; then
    exec sh "$project/run-micro.sh" --job-search --report "$report" --job-query "$2"
fi
sh "$project/run-micro.sh" --job-search --report "$report"
if [ "${1:-}" = --export ]; then
    export_report
fi
