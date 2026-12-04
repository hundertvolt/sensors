#!/usr/bin/env bash
# Runs one Cosmic Ray session over one module: init, the allowlist and operator filters, N HTTP workers in git
# worktrees of HEAD (each its own loopback TEST_TWIN_HOST, port 53 held here as scripts/test.sh holds it), exec,
# then the report. Needs build/mutation/map.json (scripts/_mutation_map.py) and a committed tree.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."

usage() {
    cat <<'EOF'
Usage: scripts/_mutation_run.sh MODULE [--reduced | --complement] [--changed-since REF] [--workers N] [--session NAME] [--resume]
  MODULE      the file to mutate, e.g. src/asy_config_manager.py or buildgen/schema_ast.py
  --reduced   only the reduced operator set (scripts/mutation_operators.toml's exclude pattern)
  --complement  only the operators the reduced set leaves out: with a --reduced session, the full set once
  --changed-since  only the lines changed against REF, e.g. a PR's base (Cosmic Ray's cr-filter-git)
  --workers   parallel workers (default: the core count)
  --session   session name under build/mutation/ (default: the module's stem, plus -reduced or -complement)
  --resume    run what the session left pending, keeping its results (no init, no filters)
Exit codes: 0 the session ran (survivors are listed, not failures); 1 a setup or worker failure; 2 a usage error.
EOF
}

module="" reduced=0 workers="$(nproc)" session="" resume=0 changed_since=""
while [ $# -gt 0 ]; do
    case "$1" in
        --reduced) reduced=1 ;;
        --complement) reduced=2 ;;
        --resume) resume=1 ;;
        --changed-since) changed_since="${2:?--changed-since needs a git ref}"; shift ;;
        --workers) workers="${2:?--workers needs a number}"; shift ;;
        --session) session="${2:?--session needs a name}"; shift ;;
        -h | --help) usage; exit 0 ;;
        -*) echo "error: unknown option $1" >&2; exit 2 ;;
        *) module="$1" ;;
    esac
    shift
done
if [ -z "$module" ] || [ ! -f "$module" ]; then
    usage >&2
    exit 2
fi
if ! git diff --quiet HEAD -- src buildgen tests scripts; then
    echo "error: the workers check out HEAD - commit src/, buildgen/, tests/ and scripts/ first" >&2
    exit 1
fi
stem="${module##*/}"
suffixes=("" -reduced -complement)
session="${session:-${stem%.py}${suffixes[$reduced]}}"
repo="$PWD"
home="$repo/build/mutation"
dir="$home/$session"
[ -f "$home/map.json" ] || { echo "error: no $home/map.json - run uv run scripts/_mutation_map.py first" >&2; exit 1; }
if [ "$resume" = 0 ]; then
    rm -rf "$dir"
elif [ ! -f "$dir/session.sqlite" ]; then
    echo "error: --resume: no session at $dir" >&2
    exit 1
fi
mkdir -p "$dir"

# shellcheck source=/dev/null  # linted on its own, as one of scripts/*.sh
source scripts/_port_lock.sh
port_lock_take 53 scripts/_mutation_run.sh
# shellcheck source=/dev/null
source scripts/_unix_port.sh
unix_port_check standard
micropython_bin="$(unix_port_bin standard)"
python_bin="$PWD/.venv/bin/python"

urls=()
for ((i = 0; i < workers; i++)); do
    urls+=("'http://127.0.0.1:$((9876 + i))'")
done
exclude=""
if [ "$reduced" != 0 ]; then
    exclude="$("$python_bin" -c 'import tomllib; print(tomllib.load(open("scripts/mutation_operators.toml", "rb"))["reduced"]["exclude"])')"
    # The complement excludes what the reduced set keeps: cr-filter-operators re.match()es, so a lookahead negates it.
    [ "$reduced" = 1 ] || exclude="(?!$exclude)"
fi
cat >"$dir/config.toml" <<EOF
[cosmic-ray]
module-path = "$module"
timeout = 3600.0
excluded-modules = []
test-command = "$python_bin $PWD/scripts/_mutation_test.py"

[cosmic-ray.distributor]
name = "http"

[cosmic-ray.distributor.http]
worker-urls = [$(IFS=,; echo "${urls[*]}")]

[cosmic-ray.filters.operators-filter]
exclude-operators = [$([ -n "$exclude" ] && printf "'%s'" "$exclude")]

[cosmic-ray.filters.git-filter]
branch = "${changed_since:-HEAD}"
EOF

pids=()
cleanup() {
    local pid i
    for pid in "${pids[@]}"; do
        kill "$pid" 2>/dev/null || true
    done
    wait 2>/dev/null || true
    for ((i = 0; i < workers; i++)); do
        git worktree remove --force "$dir/worker$i" 2>/dev/null || true
    done
    port_lock_release_all
}
trap cleanup EXIT
trap 'exit 143' TERM INT

if [ "$resume" = 0 ]; then
    "$PWD/.venv/bin/cosmic-ray" init "$dir/config.toml" "$dir/session.sqlite"
    "$PWD/.venv/bin/cr-filter-operators" "$dir/session.sqlite" "$dir/config.toml"
    [ -z "$changed_since" ] || "$PWD/.venv/bin/cr-filter-git" --config "$dir/config.toml" "$dir/session.sqlite"
fi
# On a resume too: an entry added since skips the pending mutants it proves equivalent.
"$python_bin" scripts/_mutation_allowlist.py "$dir/session.sqlite" | tee -a "$dir/allowlist.txt"

for ((i = 0; i < workers; i++)); do
    git worktree add --quiet --detach "$dir/worker$i" HEAD
    mkdir -p "$dir/worker$i/build"
    cp -a build/generated_src "$dir/worker$i/build/"
    [ ! -d build/portable_src ] || cp -a build/portable_src "$dir/worker$i/build/"
    cp -a frozen_modules/. "$dir/worker$i/frozen_modules/"
    (cd "$dir/worker$i" && exec env TEST_TWIN_HOST="127.0.0.$((101 + i))" MUTATION_HOME="$home" MUTATION_LOG="$dir/mutants.jsonl" \
        MUTATION_MICROPYTHON="$micropython_bin" "$repo/.venv/bin/cosmic-ray" http-worker --port $((9876 + i)) >"$dir/worker$i.log" 2>&1) &
    pids+=($!)
done
for ((i = 0; i < workers; i++)); do
    until (exec 3<>"/dev/tcp/127.0.0.1/$((9876 + i))") 2>/dev/null; do
        kill -0 "${pids[$i]}" 2>/dev/null || { echo "error: worker $i ended before listening ($dir/worker$i.log)" >&2; exit 1; }
        sleep 0.2
    done
done

start=$SECONDS
"$PWD/.venv/bin/cosmic-ray" exec "$dir/config.toml" "$dir/session.sqlite"
echo "== $session: $((SECONDS - start))s wall with $workers worker(s)"
"$PWD/.venv/bin/cr-report" "$dir/session.sqlite" --show-pending >"$dir/report.txt" || true
tail -n 4 "$dir/report.txt"
