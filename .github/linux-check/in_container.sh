#!/usr/bin/env bash
# linux-check in a fresh container (.github/workflows/linux-check.yml): ubuntu:24.04, ubuntu:26.04 or archlinux:latest,
# run as root, with the checkout at /src (read-only) and the output folder at /out. It installs what the README's line
# for that distribution installs, and besides only what the check itself uses or what a fresh desktop has anyway (the
# CA certificates, the time-zone database, sudo so that the check can see the scripts refuse it, curl, ps and free, and
# on Ubuntu 26.04 its python3): no compiler and no Python headers, so a package that comes without a wheel for her
# Python and needs one to build stops the setup here as it would on a desktop. It makes a normal user and runs stack.sh
# as that user, with the Python the README names: on Ubuntu 24.04 the system's python3.12 (no python3 command, no
# 3.11); on Ubuntu 26.04 Python 3.11 from uv, which uv's own installer put in ~/.local/bin, next to the system's newer
# python3 (stack.sh runs without ~/.local/bin on PATH, as the terminal that ran the installer is); on Arch 3.11 from
# uv (no system python at all). stack.sh checks that every environment it made runs that Python, from there.
set -euo pipefail

. /etc/os-release
case $ID-${VERSION_ID:-} in
    ubuntu-24.04)
        want_python=3.12 want_from=apt
        printf '::group::the README'"'"'s packages (Ubuntu 24.04: git python3.12 python3.12-venv)\n'
        export DEBIAN_FRONTEND=noninteractive
        apt-get update
        apt-get install -y git python3.12 python3.12-venv
        apt-get install -y ca-certificates tzdata sudo curl procps     # on every desktop; curl and free for the check
        unset DEBIAN_FRONTEND
        ;;
    ubuntu-26.04)
        want_python=3.11 want_from=uv
        printf '::group::the README'"'"'s packages (Ubuntu 26.04: git curl), and python3, which every Ubuntu desktop has\n'
        export DEBIAN_FRONTEND=noninteractive
        apt-get update
        apt-get install -y git curl
        apt-get install -y python3 ca-certificates tzdata sudo procps  # on every desktop; free for the check
        unset DEBIAN_FRONTEND
        ;;
    arch-*)
        want_python=3.11 want_from=uv
        printf '::group::the README'"'"'s packages (Arch: git, uv)\n'
        # curl, iproute2 and procps-ng (which the check itself uses) are part of Arch's base anyway
        pacman -Syu --noconfirm --needed git uv curl iproute2 procps-ng sudo
        ;;
    *)
        printf 'linux-check runs in ubuntu:24.04, ubuntu:26.04 or archlinux:latest, not in %s\n' "${PRETTY_NAME:-$ID}" >&2
        exit 1
        ;;
esac
printf '::endgroup::\n'

useradd --create-home --shell /bin/bash amika
printf 'amika ALL=(ALL) NOPASSWD: ALL\n' >/etc/sudoers.d/amika     # passwordless, as on GitHub's own runners
chmod 0440 /etc/sudoers.d/amika
mkdir -p /work
cp -a /src /work/src                     # a copy the user owns: the checkout belongs to the runner's user
chown -R amika:amika /work
chmod 0777 /out

export OA_VOICE=${OA_VOICE:-engine} OA_EXPECT_PYTHON=$want_python OA_EXPECT_PYTHON_FROM=$want_from LANG=C.UTF-8
as_amika() {    # the container's environment (OA_VOICE, HF_TOKEN when set) goes along; HOME and the names are hers
    runuser -u amika -- env HOME=/home/amika USER=amika LOGNAME=amika SHELL=/bin/bash "$@"
}

case $ID in
    arch)
        printf '::group::uv python install 3.11 (README, Arch)\n'
        as_amika uv python install 3.11
        printf '::endgroup::\n'
        ;;
    ubuntu)
        if [[ $want_from == uv ]]; then
            # the README's two lines, as she types them: uv's installer puts uv in ~/.local/bin and adds that folder to
            # her shell's profile, which this shell (and stack.sh) does not read, as a terminal opened before it
            printf '::group::uv from its installer, then ~/.local/bin/uv python install 3.11 (README, Ubuntu 26.04)\n'
            as_amika sh -c 'curl -LsSf https://astral.sh/uv/install.sh | sh' 2>&1 | tee /out/uv-install.txt
            as_amika /home/amika/.local/bin/uv python install 3.11 2>&1 | tee -a /out/uv-install.txt
            printf '::endgroup::\n'
        fi
        ;;
esac
cd /work
as_amika bash /work/src/.github/linux-check/stack.sh /work/src /work /out
