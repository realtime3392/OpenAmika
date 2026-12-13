#!/usr/bin/env bash
# Update a git checkout in place and keep its memory and user changes.
# started with sh (dash on Ubuntu, bash's POSIX mode on Arch): this is a bash script (scripts/setup_linux.sh says more)
if [ -z "${BASH_VERSION:-}" ] || shopt -oq posix; then unset POSIXLY_CORRECT; exec bash "$0" "$@"; fi
set -euo pipefail

root=$(CDPATH= cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")" && pwd -P)   # through a link too
cd -- "$root"
source "$root/scripts/setup_linux.sh"
openamika_refuse_foreign_root "$root" || exit 1    # sudo in someone's folder: backups/ would belong to root

# The person's own changes wait in a git stash while the update is pulled. If the update ends in between (Ctrl+C, a
# closed terminal, a git error), say where they are and how to put them back: nothing else would.
stash_pending=
stash_reminder() {
    if [[ -n $stash_pending ]]; then
        printf '\nThe update stopped before your own changes were put back. They are safe in git stash %s:\n' "$stash_pending" >&2
        printf 'run "git stash pop" in %s to restore them.\n' "$root" >&2
    fi
}
trap stash_reminder EXIT

printf 'OpenAmika update - %s\n' "$root"
if ./stop_openamika.sh --check; then
    :
else
    status=$?
    if (( status == 1 )); then
        printf '%s\n' 'Stop OpenAmika first with ./stop_openamika.sh or Ctrl+C in her terminal.' >&2
    else
        printf '%s\n' 'Could not check whether OpenAmika is running.' >&2
    fi
    exit 1
fi

tool_python=$(openamika_tool_python)
stamp=$(date +%Y%m%d-%H%M)
backup=$("$tool_python" -I - "$root" "$stamp" <<'PY'
import os
import stat
import sys
import tempfile
import zipfile
from pathlib import Path

root = Path(sys.argv[1])
backup_dir = root / "backups"
stamp = sys.argv[2]
items = (
    "memory_f", "brain/memories", "settings.json", "brain/.env", "config/seed.json",
    "config/ollama.json", "config/openai_compat.json", "config/voice_map.json",
    "config/tools.json", "config/messengers.json", "config/build_f.json",
    "config/word_replace.json", "config/llm_roles.json", "brain/scenes.json",
)


def collect(path, files):
    # Do not dereference links into an unrelated user's files or another checkout.
    if path.is_symlink() or path.resolve() != path:
        return
    try:
        mode = path.stat().st_mode
    except FileNotFoundError:
        return
    if stat.S_ISDIR(mode):
        for child in path.iterdir():
            collect(child, files)
    elif stat.S_ISREG(mode):
        files.add(path)


try:
    if backup_dir.is_symlink():
        raise OSError("backups/ is a symlink")
    backup_dir.mkdir(mode=0o700, exist_ok=True)
    files = set()
    for item in items:
        collect(root / item, files)
    for path in (root / "brain").glob("*.txt"):
        collect(path, files)
    # A private temporary file (0600), published only once complete. Two updates in the same minute must keep both
    # backups: a hard link never replaces a name. On a file system without hard links (some FUSE or CIFS mounts) the
    # name is taken first, empty and private, and the finished zip then replaces it.
    fd, tmp_name = tempfile.mkstemp(dir=backup_dir, suffix=".tmp")
    try:
        with os.fdopen(fd, "w+b") as tmp:
            with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for file in sorted(files):
                    archive.write(file, file.relative_to(root))
        attempt = 1
        while True:
            suffix = "" if attempt == 1 else f"-{attempt}"
            destination = backup_dir / f"update-{stamp}{suffix}.zip"
            try:
                os.link(tmp_name, destination)
                break
            except FileExistsError:
                attempt += 1
            except OSError:
                try:
                    os.close(os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
                except FileExistsError:
                    attempt += 1
                    continue
                try:
                    os.replace(tmp_name, destination)
                except OSError:
                    os.unlink(destination)          # never an empty zip left where the backup would be
                    raise
                break
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
    print(destination)
except (OSError, RuntimeError, ValueError, zipfile.BadZipFile) as error:
    sys.exit(f"Could not back up OpenAmika ({error}). Git was left untouched.")
PY
)
printf 'Backed up her memory and your settings: %s\n' "$backup"

if [[ ! -e .git ]]; then
    printf '%s\n' 'This folder is not a git clone. To update a ZIP installation, see "Updating her" in README.md.' >&2
    exit 2
fi
if ! command -v git >/dev/null; then
    printf '%s\n' 'Git is missing. Ubuntu/Debian: sudo apt install git; Arch: sudo pacman -S git. Then run this again.' >&2
    exit 2
fi
# Git's own words when it refuses the folder (a clone that belongs to another user, a damaged one): they name the fix.
# Only its answer names the folder: a warning it prints on the way (stderr) is not part of it.
if ! top=$(git rev-parse --show-toplevel 2>/dev/null); then
    reason=$(git rev-parse --show-toplevel 2>&1 >/dev/null) || true
    printf 'Git cannot update this folder: %s\n' "$reason" >&2
    exit 2
fi
if [[ ! $top -ef $root ]]; then      # GIT_DIR or GIT_WORK_TREE set in this terminal, say
    printf 'Git cannot update this folder: it takes it for part of %s\n' "$top" >&2
    exit 2
fi

before=$(git rev-parse HEAD)
dirty=$(git status --porcelain --untracked-files=no)
stash=
if [[ -n $dirty ]]; then
    previous_stash=$(git rev-parse -q --verify refs/stash || true)
    git stash push -m "OpenAmika update $stamp"
    stash=$(git rev-parse -q --verify refs/stash || true)
    if [[ -z $stash || $stash == "$previous_stash" ]]; then
        printf '%s\n' 'Git did not save a new stash. The update stopped before pulling.' >&2
        exit 1
    fi
    stash_pending=$stash
    printf 'Your changes are saved in stash %s.\n' "$stash"
fi

pulled=1
git pull --ff-only || pulled=0
if [[ -n $stash ]]; then
    stash_list=$(git stash list --format='%H %gd')
    stash_ref=
    while read -r hash ref; do
        if [[ $hash == "$stash" ]]; then
            stash_ref=$ref
            break
        fi
    done <<< "$stash_list"
    if [[ -z $stash_ref ]]; then
        stash_pending=      # this message says where they are: "git stash pop" could take another entry
        printf 'Could not locate stash %s in the stash list. The backup is at %s.\n' "$stash" "$backup" >&2
        exit 1
    fi
    pop_options=()
    if (( ! pulled )); then
        pop_options+=(--index)
    fi
    if ! git stash pop "${pop_options[@]}" "$stash_ref"; then
        # The stash is kept by Git on conflict. Restore its exact contents for
        # unmerged paths, including deletions, without resetting other paths.
        if [[ -z $(git diff --name-only --diff-filter=U) ]]; then
            stash_pending=
            printf 'Could not restore your changes. They are still in git stash %s.\n' "$stash" >&2
            exit 1
        fi
        printf '%s\n' 'The update changed these files too. Keeping your versions:'
        while IFS= read -r -d '' file; do
            printf '  %s\n' "$file"
            if git cat-file -e "$stash:$file" 2>/dev/null; then
                git restore --source="$stash" --staged --worktree -- ":(literal)$file"
            else
                git rm -f -- ":(literal)$file"
            fi
            git restore --staged -- ":(literal)$file"
        done < <(git diff --name-only --diff-filter=U -z)
        printf 'Git also kept your stash %s.\n' "$stash"
    fi
    stash_pending=          # put back (or, for a file both sides changed, kept as the person had it)
fi
if (( ! pulled )); then
    printf '%s\n' 'git pull --ff-only failed. Your memory and settings are in the backup above.' >&2
    exit 1
fi

changed_core=$(git diff --name-only "$before" HEAD -- brain/requirements.txt brain/requirements-embedder.txt \
    speech/requirements.txt vision/requirements.txt)
changed_voice=$(git diff --name-only "$before" HEAD -- vendor/tts-engine/requirements-tts.txt \
    scripts/MekaHime_Amika.manifest.json scripts/setup_tts.py)
status=0
printf '\n%s\n' 'Checking her setup...'
if ! ./scripts/setup_linux.sh --check || [[ -n $changed_core ]]; then
    ./scripts/setup_linux.sh --no-token-prompt || status=1
fi
if brain_python=$(openamika_brain_python "$tool_python" "$root"); then
    if [[ -x $brain_python && -f $brain_python ]]; then
        if ! "$brain_python" -X utf8 scripts/setup_tts.py --verify || [[ -n $changed_voice ]]; then
            printf '%s\n' 'Running the voice setup. Read the license and decide whether to accept if the setup asks.'
            "$brain_python" -X utf8 scripts/setup_tts.py || status=1
        fi
    else
        printf 'Cannot run the voice setup with %s. Run ./scripts/setup_linux.sh or fix brain_python in settings.json.\n' "$brain_python" >&2
        status=1
    fi
else
    status=1
fi
if (( status )); then
    printf 'Git updated, but setup needs attention. Her memory backup: %s\n' "$backup" >&2
    exit "$status"
fi
printf '\nUpdated. Start her with ./start_openamika.sh. Her memory backup: %s\n' "$backup"
