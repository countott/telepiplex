#!/usr/bin/env bash
# Local Telepiplex development only. No Git writes or release operations.
set -euo pipefail

cd -- "$(dirname -- "$0")/.."
data="$HOME/.local/share/telepiplex"
venv="$data/venv"
cache="$HOME/.cache/telepiplex"
export PYTHONDONTWRITEBYTECODE=1
# The CLI can mount /tmp with noexec. Test fixtures need executable files.
export TMPDIR="$cache/tmp"
mkdir -p "$TMPDIR"

usage() {
    echo 'bash scripts/dev.sh setup'
    echo 'bash scripts/dev.sh test [host|download|search|rename|sync|caption] [test paths...] [pytest options...]'
}

if [[ ${1:-} == setup && $# == 1 ]]; then
    if [[ ! -x "$venv/bin/python" ]]; then
        if command -v python3.12 >/dev/null; then
            python3.12 -m venv "$venv"
        else
            # Keep the bootstrap tool and managed Python outside the checkout.
            export UV_PYTHON_INSTALL_DIR="$data/python"
            export PATH="$data/bootstrap/bin:$PATH"
            if ! command -v uv >/dev/null; then
                python3 -m venv "$data/bootstrap"
                "$data/bootstrap/bin/python" -m pip install uv
            fi
            uv venv --python 3.12 --seed "$venv"
        fi
    fi
    "$venv/bin/python" -c 'import sys
if sys.version_info[:2] != (3, 12):
    sys.exit("Telepiplex requires Python 3.12 for local tests")'
    requirements=(-r requirements.txt)
    for file in features/*/requirements-feature.txt; do
        requirements+=(-r "$file")
    done
    "$venv/bin/python" -m pip install "${requirements[@]}" pytest build setuptools wheel ./sdk
    "$venv/bin/python" -m pip check
    exit 0
fi

if [[ ${1:-} != test ]]; then
    usage >&2
    exit 2
fi
if [[ ! -x "$venv/bin/python" ]]; then
    echo 'Run bash scripts/dev.sh setup first.' >&2
    exit 1
fi
export VIRTUAL_ENV="$venv" PATH="$venv/bin:$PATH" PYTEST_DISABLE_PLUGIN_AUTOLOAD=1
export PYTHONPATH=.:sdk/src

run_suite() (
    case "$1" in
        host) ;;
        download|search|rename|sync|caption)
            cd "features/$1"
            export PYTHONPATH=src:../../sdk/src
            ;;
        *) usage >&2; exit 2 ;;
    esac
    echo "=== Telepiplex $1 ==="
    shift
    if [[ $# == 0 || $1 == -* ]]; then set -- tests "$@"; fi
    python -m pytest -q -p no:cacheprovider "$@"
)

shift
if [[ $# == 0 ]]; then
    python scripts/generate_config_templates.py --check
    for suite in host download search rename sync caption; do
        run_suite "$suite"
    done
else
    run_suite "$@"
fi
