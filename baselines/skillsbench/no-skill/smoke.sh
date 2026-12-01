#!/usr/bin/env bash
set -euo pipefail

repository=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../../.." && pwd)
tests="$repository/experiments/tau-knowledge/skill-evolution/tests/skill_evolution"
environment=${VENV:-.venv}
if [[ "$environment" != /* ]]; then
    environment="$repository/$environment"
fi
temporary_root=$(cd -- "${TMPDIR:-/tmp}" && pwd)
work_dir=$(mktemp -d "$temporary_root/skill-creation-smoke.XXXXXX")
worker_pid=

cleanup() {
    local status=$?
    trap - EXIT
    trap '' HUP INT TERM
    case "$status" in
        0) printf 'Offline NoSkill smoke passed.\n' ;;
        129|130|143) printf 'Offline NoSkill smoke interrupted (exit %s).\n' "$status" >&2 ;;
        *) printf 'Offline NoSkill smoke failed (exit %s).\n' "$status" >&2 ;;
    esac
    if (( status != 0 )); then
        if [[ -s "$work_dir/smoke.log" ]]; then
            tail -n 25 -- "$work_dir/smoke.log" >&2
        fi
    fi
    if ! rm -rf -- "$work_dir"; then
        printf 'Could not remove smoke workspace %s\n' "$work_dir" >&2
        if (( status == 0 )); then
            status=1
        fi
    fi
    exit "$status"
}

interrupt() {
    trap '' HUP INT TERM
    if [[ -n "$worker_pid" ]]; then
        kill -TERM "$worker_pid" 2>/dev/null || true
        wait "$worker_pid" 2>/dev/null || true
    fi
    exit "$1"
}

trap cleanup EXIT
trap 'interrupt 129' HUP
trap 'interrupt 130' INT
trap 'interrupt 143' TERM

cd -- "$work_dir"
mkdir -- "$work_dir/tmp" "$work_dir/cache"
export TMPDIR="$work_dir/tmp" TEMP="$work_dir/tmp" TMP="$work_dir/tmp"
export XDG_CACHE_HOME="$work_dir/cache"
export PYTHONDONTWRITEBYTECODE=1
export PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
"$environment/bin/python" -m pytest -q -p no:cacheprovider --basetemp "$work_dir/pytest" \
    "$tests/test_no_skill_baseline.py::test_offline_smoke" >"$work_dir/smoke.log" 2>&1 &
worker_pid=$!
wait "$worker_pid"
worker_pid=
cat -- "$work_dir/smoke.log"
