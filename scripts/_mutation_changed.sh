#!/usr/bin/env bash
# Mutates only the lines this branch changed against BASE: each changed src/ or buildgen/ module in turn through
# scripts/_mutation_run.sh --changed-since, inside one wall-time budget. Advisory: survivors are listed, never failed;
# the CI job mutation.yml runs it by hand on a PR (SPECIFICATION.md E.11).
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

usage() {
    cat <<'EOF'
Usage: scripts/_mutation_changed.sh BASE [--budget-min N]
  BASE          the git ref the branch is compared with (its merge base), e.g. origin/main
  --budget-min  wall minutes for all modules together, the map excluded (default: 150)
Exit codes: 0 every module ran or the budget ran out (survivors are listed, not failures); 1 a setup failure;
2 a usage error. With GITHUB_STEP_SUMMARY set, each module's report is appended to it.
EOF
}

base=""
# @tunable mutation.changed_budget_min = 150
budget_min=150
while [ $# -gt 0 ]; do
    case "$1" in
        --budget-min) budget_min="${2:?--budget-min needs minutes}"; shift ;;
        -h | --help) usage; exit 0 ;;
        -*) echo "error: unknown option $1" >&2; exit 2 ;;
        *) base="$1" ;;
    esac
    shift
done
if [ -z "$base" ] || ! [[ "$budget_min" =~ ^[1-9][0-9]*$ ]]; then
    usage >&2
    exit 2
fi
merge_base="$(git merge-base "$base" HEAD)" || { echo "error: no merge base of $base and HEAD (fetch full history)" >&2; exit 1; }
mapfile -t modules < <(git diff --name-only --diff-filter=AM "$merge_base" HEAD -- 'src/*.py' 'buildgen/*.py')
summary="${GITHUB_STEP_SUMMARY:-/dev/null}"
if [ "${#modules[@]}" -eq 0 ]; then
    echo "No src/ or buildgen/ module changed against $base: nothing to mutate." | tee -a "$summary"
    exit 0
fi
[ -f build/mutation/map.json ] || .venv/bin/python scripts/_mutation_map.py
deadline=$((SECONDS + budget_min * 60))
for module in "${modules[@]}"; do
    left=$((deadline - SECONDS))
    if [ "$left" -le 60 ]; then
        echo "Budget spent: $module not run." | tee -a "$summary"
        continue
    fi
    status=0
    timeout --signal=TERM "$left" scripts/_mutation_run.sh "$module" --changed-since "$merge_base" || status=$?
    [ "$status" = 0 ] || [ "$status" = 124 ] || [ "$status" = 143 ] || exit 1
    stem="${module##*/}"
    {
        echo "### $module$([ "$status" = 0 ] || echo " (stopped at the budget)")"
        echo '```'
        .venv/bin/python scripts/_mutation_report.py "build/mutation/${stem%.py}" || true
        echo '```'
    } | tee -a "$summary"
done
