#!/usr/bin/env bash
# Find a supported Python and run the core setup with every option passed through.
# Started with sh (dash on Ubuntu, where it stops at "Bad substitution"; bash in its POSIX mode on Arch, where sh is
# bash): this is a bash script, so hand over to bash. POSIXLY_CORRECT would put that bash in POSIX mode again.
if [ -z "${BASH_VERSION:-}" ] || shopt -oq posix; then unset POSIXLY_CORRECT; exec bash "$0" "$@"; fi

# Root in a folder that belongs to someone else (sudo out of habit): what the setup, a start or an update makes then
# belongs to root (envs/, settings.json, logs/, backups/, and the models go to root's own cache), and the owner cannot
# change it afterwards. Stopping her stays possible as root (stop_openamika.sh). OPENAMIKA_ALLOW_ROOT=1 goes ahead,
# for a container that mounts the folder, say. The second argument stands in for the user id in tests.
openamika_refuse_foreign_root() {
    local folder=$1 uid=${2:-$EUID} owner
    if (( uid != 0 )) || [[ -O $folder || ${OPENAMIKA_ALLOW_ROOT:-} == 1 ]]; then
        return 0
    fi
    owner=$(stat -c %U -- "$folder" 2>/dev/null) || owner=
    if [[ -z $owner || $owner == UNKNOWN ]]; then
        owner='another user'
    fi
    printf '%s\n' \
        "This OpenAmika folder belongs to $owner, and this runs as root (sudo?): what it makes would belong to root, and $owner could not change it afterwards." \
        'Run it again without sudo. To go ahead as root anyway, set OPENAMIKA_ALLOW_ROOT=1.' >&2
    return 1
}

openamika_has_venv() {
    "$1" -I -c 'import venv' >/dev/null 2>&1 &&
    "$1" -I -m ensurepip --version >/dev/null 2>&1
}

# uv on PATH, else where its installer (curl -LsSf https://astral.sh/uv/install.sh | sh) puts it: $XDG_BIN_HOME or
# ~/.local/bin (~/.cargo/bin before uv 0.5). The installer adds that folder to the shell's profile, so a terminal
# that was open before it does not have uv on PATH yet: without this, that person was told that no Python was found.
openamika_uv() {
    local candidate cargo=${CARGO_HOME:-${HOME:+$HOME/.cargo}}
    for candidate in "$(command -v uv 2>/dev/null)" "${XDG_BIN_HOME:+$XDG_BIN_HOME/uv}" \
                     "${HOME:+$HOME/.local/bin/uv}" "${cargo:+$cargo/bin/uv}"; do
        if [[ -n $candidate && $candidate == /* && -f $candidate && -x $candidate ]]; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    return 1
}

openamika_find_python() {
    local require_venv=${1:-0} minor name candidate prefix manager uv no_venv=""
    for minor in 3.11 3.12; do
        for name in "python$minor" python3 python uv pyenv mise; do
            case "$name" in
                uv)
                    uv=$(openamika_uv) || continue
                    candidate=$("$uv" python find --managed-python --no-python-downloads --no-project "$minor" 2>/dev/null) || continue
                    ;;
                pyenv|mise)
                    if [[ $name == pyenv ]]; then
                        manager=$(pyenv latest "$minor" 2>/dev/null) || continue
                        prefix=$(pyenv prefix "$manager" 2>/dev/null) || continue
                    else
                        prefix=$(mise where "python@$minor" 2>/dev/null) || continue
                    fi
                    candidate="$prefix/bin/python$minor"
                    ;;
                *) candidate=$(command -v "$name" 2>/dev/null) || continue ;;
            esac
            if "$candidate" -I -c 'import sys; sys.exit(".".join(map(str, sys.version_info[:2])) != sys.argv[1])' "$minor" 2>/dev/null; then
                if (( ! require_venv )) || openamika_has_venv "$candidate"; then
                    printf '%s\n' "$candidate"
                    return 0
                fi
                if [[ -z $no_venv ]]; then
                    no_venv=$candidate
                fi
            fi
        done
    done
    if [[ -n $no_venv ]]; then
        printf '%s\n' "$no_venv"
        return 2
    fi
    return 1
}

openamika_python_hint() {
    local minor=${1:-3.11} uv
    printf '%s\n' \
        "Ubuntu/Debian (where available): sudo apt install git python$minor python$minor-venv" \
        "Ubuntu 24.04: sudo apt install git python3.12 python3.12-venv" \
        "Ubuntu 26.04: sudo apt install git curl, then curl -LsSf https://astral.sh/uv/install.sh | sh, then ~/.local/bin/uv python install $minor" \
        "Arch: sudo pacman -S git uv, then uv python install $minor" >&2
    if uv=$(openamika_uv); then
        printf 'uv is installed here (%s): %s python install %s\n' "$uv" "$uv" "$minor" >&2
    else
        printf '%s\n' "With uv installed on any distro: uv python install $minor" >&2
    fi
}

# The desktop scripts only need the standard library. Use the system Python when present,
# including on distros whose system Python is newer than the app supports.
openamika_tool_python() {
    local name candidate
    for name in python3 python; do
        candidate=$(command -v "$name" 2>/dev/null) || continue
        if "$candidate" -I -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    if [[ -n ${root:-} && -x $root/envs/brain/bin/python ]] &&
       "$root/envs/brain/bin/python" -I -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null; then
        printf '%s\n' "$root/envs/brain/bin/python"
        return 0
    fi
    if openamika_find_python; then
        return 0
    fi
    printf '%s\n' 'OpenAmika needs Python to read its settings and manage the checkout.' >&2
    openamika_python_hint
    return 1
}

openamika_brain_python() {
    "$1" -I - "$2" <<'PY'
import json
import sys
from pathlib import Path

root = Path(sys.argv[1])
try:
    settings = json.loads((root / "settings.json").read_text(encoding="utf-8-sig"))
except FileNotFoundError:
    settings = {}
except (OSError, ValueError):
    sys.exit("Could not read settings.json. Fix it before starting OpenAmika.")
configured = settings.get("brain_python") if isinstance(settings, dict) else None
print(root / (configured if isinstance(configured, str) and configured else "envs/brain/bin/python"))
PY
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
    set -euo pipefail

    caller_dir=$PWD
    root=$(CDPATH= cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")/.." && pwd -P)   # through a link too
    cd -- "$root"
    if [[ ! -f launch.py || ! -f scripts/setup_core.py ]]; then
        printf '%s\n' '[setup] This script belongs in the scripts folder of OpenAmika.' >&2
        exit 1
    fi
    openamika_refuse_foreign_root "$root" || exit 1
    if ! command -v git >/dev/null; then
        printf '%s\n' '[setup] Git is required. Ubuntu/Debian: sudo apt install git; Arch: sudo pacman -S git.' >&2
        exit 1
    fi
    # Read-only checks and explicit interpreter overrides do not need this Python's venv.
    needs_venv=1
    for arg in "$@"; do
        case "$arg" in
            --check|-h|--help|--python|--python=*) needs_venv=0 ;;
        esac
    done

    if (( needs_venv )); then
        rc=0
        python=$(openamika_find_python 1) || rc=$?
        if (( rc == 2 )); then
            minor=$("$python" -I -c 'import sys; print(".".join(map(str, sys.version_info[:2])))')
            printf '[setup] %s cannot create a venv with pip. Install its venv support and try again.\n' "$python" >&2
            openamika_python_hint "$minor"
            exit 1
        elif (( rc != 0 )); then
            printf '%s\n' '[setup] Python 3.11 (preferred) or 3.12 was not found.' >&2
            openamika_python_hint
            exit 1
        fi
    elif ! python=$(openamika_find_python) && ! python=$(openamika_tool_python); then
        exit 1
    fi

    export OPENAMIKA_CALLER_DIR="$caller_dir" OPENAMIKA_CALLER_SHELL=bash
    exec "$python" -B -X utf8 "$root/scripts/setup_core.py" "$@"
fi
