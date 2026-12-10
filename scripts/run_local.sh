#!/usr/bin/env bash
# Run the ClimatePulse pipelines on your own machine (macOS or Linux) and,
# optionally, publish the gold JSON straight to the yashhooda.ai repo.
#
# GitHub Actions (climate-refresh.yml, 04:00 UTC daily) stays the scheduled
# source of truth. This is for an on-demand refresh, or for when Actions is down.
#
#   bash scripts/run_local.sh                       climate + hurricane + sealevel + eia, no publish
#   bash scripts/run_local.sh hurricane             just one (climate|hurricane|sealevel|eia|co2)
#   bash scripts/run_local.sh --publish             ...and push the gold files to the site repo
#   bash scripts/run_local.sh climate --preview     ...then open the site locally on the new gold
#   FULL_REFRESH=true bash scripts/run_local.sh climate   ignore the cache, refetch 1970-present
#
# Secrets: NOAA_TOKEN (climate) and EIA_API_KEY (eia) come from the environment
# or from ~/.config/climatepulse.env (KEY=value lines, never committed).
# The site repo is expected next to this one (../yashhooda); SITE_REPO overrides.
set -o pipefail   # no -u: bash 3.2 treats empty arrays as unset

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
SITE_REPO="${SITE_REPO:-$(dirname "$ROOT")/yashhooda}"
ENV_FILE="${CLIMATEPULSE_ENV:-$HOME/.config/climatepulse.env}"
cd "$ROOT" || exit 1

PUBLISH=0; KEEP_CACHE=0; PREVIEW=0; WANT=()
for a in "$@"; do
    case "$a" in
        --publish)    PUBLISH=1 ;;
        --keep-cache) KEEP_CACHE=1 ;;
        --preview)    PREVIEW=1 ;;
        climate|hurricane|sealevel|eia|co2) WANT+=("$a") ;;
        -h|--help) sed -n 2,17p "$0"; exit 0 ;;
        *) echo "unknown argument: $a" >&2; exit 2 ;;
    esac
done
[ ${#WANT[@]} -eq 0 ] && WANT=(climate hurricane sealevel eia)

if [ -f "$ENV_FILE" ]; then set -a; source "$ENV_FILE"; set +a; fi

# The Action commits cache/ and the climate gold back to this repo daily. Start
# from its latest state, and refuse to run over uncommitted edits.
# data/bronze/inmet holds São Paulo's per-year INMET extracts, which the Action
# also commits — treat them like cache/.
if ! git diff --quiet -- cache data/bronze/inmet public_data_climate_gold.json public_data_co2_gold.json; then
    echo "!! uncommitted changes in cache/, data/bronze/inmet or the gold files; commit or discard them first" >&2
    exit 1
fi
git pull --ff-only -q || echo "!! git pull failed; running against the current checkout"

# Python 3.11+ venv with the same pins the workflow installs.
if [ ! -x .venv/bin/python ]; then
    PY="$(command -v python3.12 || command -v python3.11 || command -v python3)"
    "$PY" -c 'import sys; sys.exit(sys.version_info < (3, 11))' || { echo "need Python 3.11+" >&2; exit 1; }
    "$PY" -m venv .venv
fi
.venv/bin/pip install -q "pandas>=2.2,<3" "numpy>=1.26,<3" "pyarrow>=17,<26" "requests>=2.32,<3"

touch /tmp/climatepulse-run-start
# Plain functions, not associative arrays: macOS's /bin/bash is 3.2.
script_for() { case "$1" in climate) echo climate_pipeline ;; hurricane) echo hurricane_pipeline ;;
               sealevel) echo sealevel_pipeline ;; eia) echo eia_grid_pipeline ;; co2) echo co2_pipeline ;; esac; }
gold_for()   { case "$1" in climate) echo public_data_climate_gold.json ;; hurricane) echo public_data_hurricanes_gold.json ;;
               sealevel) echo public_data_sealevel_gold.json ;; eia) echo public_data_us_grid_gold.json ;;
               co2) echo public_data_co2_gold.json ;; esac; }
FAILED=(); PRODUCED=()
for p in "${WANT[@]}"; do
    if [ "$p" = eia ] && [ -z "${EIA_API_KEY:-}" ]; then echo ">> eia: no EIA_API_KEY, skipped"; continue; fi
    if [ "$p" = climate ] && [ -z "${NOAA_TOKEN:-}" ]; then echo ">> climate: NOAA_TOKEN not set (put it in $ENV_FILE)"; fi
    echo ">> $p"
    if .venv/bin/python "scripts/$(script_for "$p").py"; then
        f="$(gold_for "$p")"
        [ -s "$f" ] && [ "$f" -nt /tmp/climatepulse-run-start ] && PRODUCED+=("$f")
    else
        FAILED+=("$p")
    fi
done

echo
echo "produced: ${PRODUCED[*]:-none}"
[ ${#FAILED[@]} -gt 0 ] && echo "failed:   ${FAILED[*]}"

if [ "$PUBLISH" = 1 ] && [ ${#PRODUCED[@]} -gt 0 ]; then
    [ -d "$SITE_REPO/.git" ] || { echo "!! no site repo at $SITE_REPO (set SITE_REPO)" >&2; exit 1; }
    echo ">> publishing to $SITE_REPO"
    git -C "$SITE_REPO" diff --quiet || { echo "!! $SITE_REPO has uncommitted changes; not publishing" >&2; exit 1; }
    git -C "$SITE_REPO" checkout -q main && git -C "$SITE_REPO" pull --ff-only -q || exit 1
    for f in "${PRODUCED[@]}"; do cp "$f" "$SITE_REPO/$f"; done
    git -C "$SITE_REPO" add "${PRODUCED[@]}"
    if git -C "$SITE_REPO" diff --cached --quiet; then
        echo "   no change vs what the site already has"
    else
        git -C "$SITE_REPO" commit -q -m "chore: refresh ClimatePulse gold data (local run) [skip ci]"
        git -C "$SITE_REPO" push -q && echo "   pushed: ${PRODUCED[*]}"
    fi
fi

# Snapshot this run's gold before the reset below puts the tracked copies back.
PREVIEW_DIR=""
if [ "$PREVIEW" = 1 ]; then
    PREVIEW_DIR="$(mktemp -d -t climatepulse-preview)"
    for f in "${PRODUCED[@]}"; do cp "$f" "$PREVIEW_DIR/"; done
fi

# Leave cache/ and the tracked gold as the Action last committed them, so the
# next `git pull` can't conflict. --keep-cache skips this.
if [ "$KEEP_CACHE" = 0 ]; then
    git checkout -q -- cache data/bronze/inmet public_data_climate_gold.json public_data_co2_gold.json 2>/dev/null
    git clean -fdq -- cache
    # New INMET year extracts go too; the hand-made BDMEP seed never does.
    git clean -fdq -e 83781.csv -- data/bronze/inmet
fi

if [ -n "$PREVIEW_DIR" ]; then
    # Blocks until Ctrl-C. Files this run didn't produce fall back to the site repo's.
    .venv/bin/python scripts/preview_site.py --site "$SITE_REPO" --gold-dir "$PREVIEW_DIR"
fi

[ ${#FAILED[@]} -eq 0 ]
