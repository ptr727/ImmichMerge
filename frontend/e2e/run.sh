#!/usr/bin/env bash
# Runs the browser tests against the synthetic stub, entirely inside containers on a private network.
#
# The stub and Playwright each run in a container on a network created for this run and removed after it.
# Nothing is published to the host and no existing network is joined.
#
# Four stubs can run, each in its own container with its own library.
# A spec that merges therefore never changes another's data.
# The large stub serves the large corpus for the scale test and the screenshots (E2E_LARGE_URL).
# The merge stub runs --live with --merge-delay 1, for the merge specs that start real runs (E2E_MERGE_URL).
# The mergefail stub runs --live with --merge-fail-positions 2,4, so the second and fourth people of the first anchor fail (E2E_MERGE_FAIL_URL).
set -Eeuo pipefail

usage() {
    cat <<'USAGE'
Usage: frontend/e2e/run.sh [options] [-- playwright args]

The small stub (E2E_SMALL_URL) is the default stub in dry run.
Its specs change only its Orientation suspect queue and its duplicate answers, which no route removes.

Options:
  --out DIR        where screenshots and traces go, made absolute (default: frontend/test-results)
  --grep PATTERN   run only the tests whose title matches
  --no-large       skip the large corpus, and with it the scale test, the screenshots, and the specs that need its volume
  --no-merge       skip the two live stubs, and with them the merge specs
  --timeout SECS   upper bound for the whole run: build, containers, and tests together (default 1500).
                   The run is stopped and cleaned up when it is exceeded, and the exit status is 124.
                   A run still going 120 s after that is killed outright (exit status 137, or a kill signal), so the script ends within
                   SECS + 120 s even when a child ignores TERM. A killed run cannot clean up, so look for leftover ipm-e2e-* containers.
  --no-build       reuse frontend/dist instead of building it first
  --help           show this text

Exit status: 0 when the tests pass, 64 when an argument is refused (nothing was started), 124 when the
bound is exceeded, and non-zero when cleanup leaves a container or network behind. SIGINT or SIGTERM cleans up, then ends the script by that signal.
USAGE
}

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
out="$root/frontend/test-results"
grep_pattern=""
use_large=1
use_merge=1
limit=1500
kill_grace="${E2E_KILL_GRACE:-120}"
build=1
extra=()

refuse() {
    echo "run.sh: $1" >&2
    exit 64
}

value_of() {
    if (($# < 2)) || [[ "$2" == --* ]]; then
        refuse "$1 needs a value"
    fi
}

# Bounding the whole script from outside covers every step, and the trap below still cleans up on the signal.
args_copy=("$@")
for argument in "${args_copy[@]}"; do
    if [[ "$argument" == --help || "$argument" == -h ]]; then
        usage
        exit 0
    fi
done

while (($#)); do
    case "$1" in
    --out)
        value_of "$@"
        out="$(realpath -m -- "$2")"
        shift 2
        ;;
    --grep)
        value_of "$@"
        grep_pattern="$2"
        shift 2
        ;;
    --no-large)
        use_large=0
        shift
        ;;
    --no-merge)
        use_merge=0
        shift
        ;;
    --timeout)
        value_of "$@"
        [[ "$2" =~ ^[1-9][0-9]*$ ]] || refuse "--timeout needs a positive whole number of seconds, not: $2"
        limit="$2"
        shift 2
        ;;
    --no-build)
        build=0
        shift
        ;;
    --help | -h)
        usage
        exit 0
        ;;
    --)
        shift
        extra=("$@")
        break
        ;;
    *)
        usage >&2
        refuse "unknown argument: $1"
        ;;
    esac
done

if [[ -z "${E2E_RUN_BOUNDED:-}" ]]; then
    E2E_RUN_BOUNDED=1 exec timeout --kill-after="$kill_grace" "$limit" "${BASH_SOURCE[0]}" "${args_copy[@]}"
fi

version="$(node -p "require('$root/frontend/package.json').devDependencies['@playwright/test']")"
playwright_image="mcr.microsoft.com/playwright:v${version}-noble"
python_image="python:3.15-slim"
uv_version="$(sed -nE 's|^FROM ghcr\.io/astral-sh/uv:([^[:space:]]+) AS uv$|\1|p' "$root/Docker/Dockerfile")"
name="ipm-e2e-$(date +%s)-$$"
containers=()
docker_bound=30

cleanup() {
    local status=$?
    trap - EXIT
    trap "" INT TERM
    set +e
    if ((status == 64)); then
        status=1
    fi
    local container leftover
    for container in "${containers[@]}"; do
        if timeout "$docker_bound" docker container inspect "$container" >/dev/null 2>&1; then
            timeout "$docker_bound" docker rm -f "$container" || echo "run.sh: could not remove container $container" >&2
        fi
    done
    if timeout "$docker_bound" docker network inspect "$name" >/dev/null 2>&1; then
        timeout "$docker_bound" docker network rm "$name" || echo "run.sh: could not remove network $name" >&2
    fi
    echo "--- left over after the run (both lists must be empty)"
    leftover="$(timeout "$docker_bound" docker ps -a --filter "name=^$name-" --format '{{.Names}}')" || leftover="could not list containers"
    [[ -z "$leftover" ]] || {
        echo "$leftover"
        status=$((status == 0 ? 1 : status))
    }
    leftover="$(timeout "$docker_bound" docker network ls --filter "name=^$name\$" --format '{{.Name}}')" || leftover="could not list networks"
    [[ -z "$leftover" ]] || {
        echo "$leftover"
        status=$((status == 0 ? 1 : status))
    }
    exit "$status"
}
trap cleanup EXIT

on_signal() {
    local signame="$1" number="$2"
    echo "run.sh: interrupted by SIG$signame" >&2
    trap - "$signame"
    kill -s "$signame" "$$"
    exit $((128 + number))
}
trap 'on_signal INT 2' INT
trap 'on_signal TERM 15' TERM

# Starts a stub container named after its label, as start_stub LABEL CORPUS MEMORY [stub_server.py options].
start_stub() {
    local label="$1" corpus="$2" memory="$3"
    shift 3
    local container="$name-$label"
    containers+=("$container")
    docker run -d --name "$container" --network "$name" \
        --user "$(id -u):$(id -g)" --memory "$memory" --pids-limit 512 \
        --tmpfs /tmp:exec,size=1g --tmpfs /venv:exec,size=2g --tmpfs /tool:exec,size=512m \
        -e HOME=/tmp -e UV_CACHE_DIR=/tmp/uv -e UV_LINK_MODE=copy -e UV_PROJECT_ENVIRONMENT=/venv \
        -e PIP_DISABLE_PIP_VERSION_CHECK=1 -e PYTHONDONTWRITEBYTECODE=1 -e PYTHONPATH=/work/src:/work/tests \
        -v "$root:/work:ro" -w /work "$python_image" \
        sh -c "python -m venv /tool && /tool/bin/pip install -q uv==$uv_version \
      && /tool/bin/uv sync -q --frozen --no-dev --no-install-project --python /usr/local/bin/python \
      && exec /venv/bin/python tests/stub_server.py --corpus $corpus --host 0.0.0.0 --stub-port 2283 --app-port 8080 \
        --static-dir frontend/dist $*" >/dev/null
}

wait_listening() {
    local container="$1" waited=0 running logs
    while ((waited < 240)); do
        running="$(docker ps --filter "name=^$container\$" --format '{{.Names}}')"
        if [[ -z "$running" ]]; then
            echo "run.sh: $container exited early:" >&2
            docker logs "$container" >&2 || true
            return 1
        fi
        logs="$(docker logs "$container" 2>&1)"
        if [[ $'\n'"$logs" == *$'\napp: '* ]]; then
            return 0
        fi
        sleep 1
        waited=$((waited + 1))
    done
    echo "run.sh: $container did not start listening within 240 s" >&2
    return 1
}

if ((build)); then
    (cd "$root/frontend" && npm run build)
fi
mkdir -p "$out"

docker network create "$name" >/dev/null
start_stub small small 6g
((use_large)) && start_stub large large 16g
((use_merge)) && start_stub merge small 6g --live --merge-delay 1
((use_merge)) && start_stub mergefail small 6g --live --merge-fail-positions 2,4
wait_listening "$name-small"
((use_large)) && wait_listening "$name-large"
((use_merge)) && wait_listening "$name-merge"
((use_merge)) && wait_listening "$name-mergefail"

args=(npx playwright test)
[[ -n "$grep_pattern" ]] && args+=(--grep "$grep_pattern")
args+=("${extra[@]}")

env_args=(-e "E2E_SMALL_URL=http://$name-small:8080" -e E2E_OUT=/out)
((use_large)) && env_args+=(-e "E2E_LARGE_URL=http://$name-large:8080")
if ((use_merge)); then
    env_args+=(-e "E2E_MERGE_URL=http://$name-merge:8080" -e "E2E_MERGE_FAIL_URL=http://$name-mergefail:8080")
fi

containers+=("$name-playwright")
docker run --rm --name "$name-playwright" --network "$name" \
    --user "$(id -u):$(id -g)" --shm-size 1g --memory 8g --pids-limit 2048 \
    --tmpfs /tmp:exec,size=1g -e HOME=/tmp "${env_args[@]}" \
    -v "$root/frontend:/work/frontend:ro" -v "$out:/out" -w /work/frontend \
    "$playwright_image" "${args[@]}"
