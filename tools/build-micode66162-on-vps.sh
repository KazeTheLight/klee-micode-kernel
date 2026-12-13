#!/usr/bin/env bash
# Full MiCode 6.6.162 common-kernel build ON a VPS (compilation happens here).
#
# USER DECISION (2026-12-13): build the 6.6.162 variant on this VPS as an
# alternative to the GitHub Actions workflow (micode-66162.yml). The repo
# rule "kernels build only on GitHub Actions" is excepted for this host by
# that decision; all other boundaries still apply:
#   - sources stay at pinned revisions, unpatched (stock_ci.py gates)
#   - no device DTB/DTBO generation/export, no standalone vbmeta
#     partitions; only the kernel-internal empty_root.dtb from the build
#   - no device access, flashing, or partition writes
#   - packaging produces ONE kernel-only boot.img (embedded AVB testkey);
#     it contains no modules and is not Android-boot proof by itself
#
# Usage:
#   bash tools/build-micode66162-on-vps.sh
#   INSTALL_DEPS=0 bash tools/build-micode66162-on-vps.sh   # no sudo hosts
#   WORKDIR=/opt/klee-micode-kernel RUNNER_TEMP=/opt/micode-tmp \
#     bash tools/build-micode66162-on-vps.sh
#   CLEAN_WORKSPACE=1 bash tools/build-micode66162-on-vps.sh  # delete old ws
#   (re-running without CLEAN_WORKSPACE=1 auto-resumes a synced workspace)
#   PACKAGE_BOOT=0 bash tools/build-micode66162-on-vps.sh     # compile only
#
# Note: Bazel parallelism defaults to 2 in ci/stock_ci.py (CI behaviour).
# This script defaults MICODE_JOBS to nproc+2 (slight oversubscription,
# like ROM builds): I/O-bound Bazel actions benefit, CPU-bound phases stay
# quota-bound. Override with MICODE_JOBS=N to experiment (e.g. 8 or 12);
# watch /sys/fs/cgroup/cpu.stat throttled_usec to see quota stalls.

set -euo pipefail

REPO_SLUG="KazeTheLight/klee-micode-kernel"
REPO_URL="https://github.com/${REPO_SLUG}.git"
WORKDIR="${WORKDIR:-${HOME}/klee-micode-kernel}"
RUNNER_TEMP="${RUNNER_TEMP:-${HOME}/klee-runner-tmp}"
case "${KERNEL_ROOT:-}" in
  "${RUNNER_TEMP}/micode-66162"|"${RUNNER_TEMP}/micode-66162/"*) ;;
  "")
    KERNEL_ROOT="${RUNNER_TEMP}/micode-66162" ;;
  *)
    echo "WARN: ignoring preset KERNEL_ROOT=${KERNEL_ROOT} (not a micode-66162 workspace; likely leftover ACK612 session)" >&2
    KERNEL_ROOT="${RUNNER_TEMP}/micode-66162" ;;
esac
BRANCH="${BRANCH:-main}"
MIN_FREE_GB="${MIN_FREE_GB:-80}"
MIN_MEM_GB="${MIN_MEM_GB:-16}"
DOCROOT="${DOCROOT:-/var/www/html/kazethelight}"
BASE_URL="${BASE_URL:-https://ferrari.serverhive.in/kazethelight}"

fail() { echo "ERROR: $*" >&2; exit 2; }

[ "$(uname -s)" = "Linux" ] || fail "this script builds on Linux only"
[ "$(uname -m)" = "x86_64" ] || fail "pinned prebuilts require Linux x86_64 (got: $(uname -m))"
case "${KERNEL_ROOT}" in
  "${RUNNER_TEMP}"/*) ;;
  *) fail "KERNEL_ROOT must be under RUNNER_TEMP" ;;
esac
[ "${KERNEL_ROOT}" != "${RUNNER_TEMP}" ] || fail "KERNEL_ROOT must not equal RUNNER_TEMP"

# --- Resource preflight -------------------------------------------------------
mkdir -p "${RUNNER_TEMP}"
free_gb="$(df -BG "${RUNNER_TEMP}" | awk 'NR==2 {gsub(/G/,"",$4); print $4}')"
mem_gb=0
if [ -r /proc/meminfo ]; then
  mem_kb="$(awk '/^MemTotal:/ {print $2}' /proc/meminfo)"
  mem_gb=$(( mem_kb / 1024 / 1024 ))
fi
echo "==> Host: $(uname -m), RAM ${mem_gb}GB, free disk at ${RUNNER_TEMP}: ${free_gb}GB, nproc=$(nproc 2>/dev/null || echo '?')"
[ "${free_gb}" -ge "${MIN_FREE_GB}" ] || \
  fail "need >=${MIN_FREE_GB}GB free disk for sync+Bazel outputs (have ${free_gb}GB)"
[ "${mem_gb}" -ge "${MIN_MEM_GB}" ] || \
  echo "WARN: RAM ${mem_gb}GB < ${MIN_MEM_GB}GB recommended; build may OOM or be very slow" >&2

# --- Host prerequisites -------------------------------------------------------
missing=""
for tool in git python3 rsync; do
  command -v "${tool}" >/dev/null 2>&1 || missing="${missing} ${tool}"
done
if [ -n "${missing}" ] || [ "${INSTALL_DEPS:-1}" = "1" ]; then
  if command -v apt-get >/dev/null 2>&1; then
    echo "==> Installing host prerequisites via apt-get (missing:${missing:- none})"
    sudo_env=""
    [ "$(id -u)" -ne 0 ] && sudo_env="sudo"
    DEBIAN_FRONTEND=noninteractive ${sudo_env} apt-get update
    DEBIAN_FRONTEND=noninteractive ${sudo_env} apt-get install -y --no-install-recommends \
      ca-certificates git gnupg python3 rsync curl wget unzip zip \
      build-essential bc flex bison libssl-dev libelf-dev cpio kmod \
      lz4 xz-utils zstd openssl device-tree-compiler
  else
    [ -z "${missing}" ] || fail "missing tools:${missing} and apt-get is unavailable"
    echo "==> apt-get unavailable; assuming CI-like host tools are present"
  fi
fi

# --- Clone or fast-forward-update the checkout ------------------------------
if [ -d "${WORKDIR}/.git" ]; then
  echo "==> Updating existing checkout in ${WORKDIR}"
  cd "${WORKDIR}"
  [ -z "$(git status --porcelain --untracked-files=no)" ] || \
    fail "checkout has tracked modifications; refusing to overwrite"
  git fetch origin "${BRANCH}"
  git checkout "${BRANCH}"
  git merge --ff-only "origin/${BRANCH}"
else
  echo "==> Cloning ${REPO_URL} into ${WORKDIR}"
  git clone --branch "${BRANCH}" "${REPO_URL}" "${WORKDIR}"
  cd "${WORKDIR}"
fi
echo "==> HEAD: $(git rev-parse --short HEAD) ($(git log -1 --format=%s))"

RESUME=0
if [ -e "${KERNEL_ROOT}" ]; then
  if [ "${CLEAN_WORKSPACE:-0}" = "1" ]; then
    echo "==> CLEAN_WORKSPACE=1: removing old workspace ${KERNEL_ROOT}"
    rm -rf "${KERNEL_ROOT}"
  elif [ -d "${KERNEL_ROOT}/.repo/manifests" ]; then
    RESUME=1
    echo "==> Existing synced workspace found, auto-resuming (no re-sync): ${KERNEL_ROOT}"
  else
    fail "workspace ${KERNEL_ROOT} exists but has no .repo/manifests (partial bootstrap?). Re-run with CLEAN_WORKSPACE=1 to delete it."
  fi
fi
if [ "${RESUME}" -ne 1 ]; then
  [ ! -e "boot-artifacts" ] || fail "./boot-artifacts already exists; move it aside first"
  [ ! -e "artifacts" ] || fail "./artifacts already exists; move it aside first"
fi

# --- Helper tests + validation for BOTH variants (before the long sync) -------
echo "==> Running helper tests and validating both variants"
python3 -B -m py_compile ci/stock_ci.py ci/test_stock_ci.py ci/package_boot.py
env -u MICODE_VARIANT -u MICODE_JOBS python3 -B -m unittest discover -s ci -p 'test_*.py'
env -u MICODE_VARIANT -u MICODE_JOBS python3 ci/stock_ci.py validate
MICODE_VARIANT=66162 python3 ci/stock_ci.py validate

# --- CI-like environment so ci/stock_ci.py accepts this host ------------------
export GITHUB_ACTIONS=true
export GITHUB_REPOSITORY="${REPO_SLUG}"
export RUNNER_TEMP
export KERNEL_ROOT
export MICODE_VARIANT=66162
if [ -z "${MICODE_JOBS:-}" ]; then
  MICODE_JOBS=$(( $(nproc) + 2 ))
  # User-requested floor: at least 32 concurrent actions on this VPS.
  # The cgroup quota is still 4 cores, so watch memory and
  # /sys/fs/cgroup/cpu.stat throttled_usec during the first run.
  [ "${MICODE_JOBS}" -lt 32 ] && MICODE_JOBS=32
fi
export MICODE_JOBS
echo "==> Bazel jobs: ${MICODE_JOBS} (override with MICODE_JOBS=N)"
if [ "${RESUME}" -eq 1 ]; then
  export GITHUB_SHA="$(git -C "${KERNEL_ROOT}/.repo/manifests" rev-parse HEAD)"
  echo "==> Resume mode: GITHUB_SHA from synced manifests (${GITHUB_SHA})"
else
  export GITHUB_SHA="$(git rev-parse HEAD)"
fi
export GITHUB_RUN_ID="vps-manual"
export GITHUB_RUN_ATTEMPT="1"

echo "==> Workspace: ${KERNEL_ROOT}"
echo "==> Variant: 66162 (xiaomi-klee-devs/android_kernel pin, MiCode Kleaf)"
echo "==> Steps: policy -> bootstrap -> sync -> preflight -> query -> config -> compile -> export -> package"

# Live log publishing: while the build runs, republish the combined
# *-command.log stream to the docroot every few seconds so progress can be
# followed in a browser (like GitHub Actions live logs), not only after the
# run finishes. Terminal output is already streamed live by stock_ci.py.
LIVE_PID=""
publish_live_once() {
  local tmp="${DOCROOT}/.micode66162-build.log.txt.tmp"
  {
    echo "=== micode66162 live build log $(date -Is) ==="
    shopt -s nullglob
    for f in "${WORKDIR}"/ci-evidence/*-command.log; do
      echo "----- $(basename "${f}") -----"
      tr '\r' '\n' < "${f}"
    done
  } > "${tmp}" 2>/dev/null || return 0
  mv "${tmp}" "${DOCROOT}/micode66162-build.log.txt" 2>/dev/null || true
}
start_live_publish() {
  mkdir -p "${DOCROOT}" 2>/dev/null || return 0
  (
    while true; do
      publish_live_once
      sleep 5
    done
  ) &
  LIVE_PID=$!
  echo "==> LIVE LOG: ${BASE_URL}/micode66162-build.log.txt"
}
stop_live_publish() {
  if [ -n "${LIVE_PID}" ]; then
    kill "${LIVE_PID}" 2>/dev/null || true
    LIVE_PID=""
  fi
  publish_live_once
}
trap stop_live_publish EXIT
start_live_publish

step_rc=0
run_step() {
  if [ "${step_rc}" -ne 0 ]; then
    return 0
  fi
  set +e
  "$@"
  rc=$?
  set -e
  if [ "${rc}" -ne 0 ]; then
    echo "WARN: step failed (rc=${rc}): $*" >&2
    step_rc="${rc}"
  fi
}

run_step python3 ci/stock_ci.py policy
if [ "${RESUME}" -eq 1 ]; then
  echo "==> Resume: skipping bootstrap+sync (workspace and Bazel cache kept)"
else
  run_step python3 ci/stock_ci.py bootstrap
  run_step python3 ci/stock_ci.py sync
fi
run_step python3 ci/stock_ci.py preflight
run_step python3 ci/stock_ci.py query
run_step python3 ci/stock_ci.py config
run_step python3 ci/stock_ci.py compile
if [ "${RESUME}" -eq 1 ] && [ -e "artifacts" ]; then
  mv artifacts "artifacts.bak-$(date +%H%M%S)"
  echo "==> Moved previous artifacts aside for re-export"
fi
run_step python3 ci/stock_ci.py export
if [ "${PACKAGE_BOOT:-1}" != "0" ]; then
  if [ "${RESUME}" -eq 1 ] && [ -e "boot-artifacts" ]; then
    mv boot-artifacts "boot-artifacts.bak-$(date +%H%M%S)"
    echo "==> Moved previous boot-artifacts aside for re-package"
  fi
  run_step python3 ci/stock_ci.py package
fi

set +e
python3 ci/stock_ci.py diagnostics
diag_rc=$?
set -e

# --- Always publish the diagnostics log after a run ---------------------------
upload_logs() {
  local stamp out
  stamp="$(date +%Y%m%d-%H%M%S)"
  out="${HOME}/micode66162-log-${stamp}.tar.gz"
  [ -d "${WORKDIR}/ci-evidence" ] || return 0
  tar -czf "${out}" -C "${WORKDIR}" ci-evidence 2>/dev/null || return 0
  if mkdir -p "${DOCROOT}" 2>/dev/null && cp "${out}" "${DOCROOT}/" 2>/dev/null; then
    echo "==> LOG MIRROR: ${BASE_URL}/$(basename "${out}")"
    sha256sum "${out}" || true
  fi
  if [ -f "${WORKDIR}/ci-evidence/compile-command.log" ]; then
    if cp "${WORKDIR}/ci-evidence/compile-command.log" "${DOCROOT}/micode66162-compile.log.txt" 2>/dev/null; then
      echo "==> COMPILE LOG: ${BASE_URL}/micode66162-compile.log.txt"
    fi
  fi
  if [ -f "${WORKDIR}/ci-evidence/package.log" ]; then
    if cp "${WORKDIR}/ci-evidence/package.log" "${DOCROOT}/micode66162-package.log.txt" 2>/dev/null; then
      echo "==> PACKAGE LOG: ${BASE_URL}/micode66162-package.log.txt"
    fi
  fi
}
stop_live_publish
upload_logs || echo "WARN: automatic log upload skipped (docroot not writable?)" >&2

echo "==> Evidence: ${WORKDIR}/ci-evidence/ (milestones.json, *-command.log)"
if [ -f "${WORKDIR}/ci-evidence/milestones.json" ]; then
  cat "${WORKDIR}/ci-evidence/milestones.json"
fi

if [ "${step_rc}" -eq 0 ] && [ -f "${WORKDIR}/boot-artifacts/boot.img" ]; then
  echo "==> boot.img ready: ${WORKDIR}/boot-artifacts/boot.img"
  ls -l "${WORKDIR}/boot-artifacts/boot.img"
  sha256sum "${WORKDIR}/boot-artifacts/boot.img"
  echo "    NOTE: kernel-only boot.img (no modules packed). Recovery-capable"
  echo "    with stock vendor_boot; Android boot needs the separate module"
  echo "    packaging milestone. Testkey AVB: bootloader trust depends on"
  echo "    the device verification state."
  if [ "${UPLOAD_BOOT:-0}" = "1" ] && mkdir -p "${DOCROOT}" 2>/dev/null \
     && cp "${WORKDIR}/boot-artifacts/boot.img" "${DOCROOT}/micode66162-boot.img" 2>/dev/null; then
    echo "==> BOOT MIRROR: ${BASE_URL}/micode66162-boot.img"
  fi
  exit 0
fi

echo "==> Resume automatically: fix the cause, pull, then re-run this script"
echo "    (no CLEAN_WORKSPACE): it detects the synced workspace, skips"
echo "    bootstrap+sync, reuses the Bazel cache, and moves old"
echo "    artifacts/boot-artifacts aside before export/package."
echo "    cd ${WORKDIR} && git pull --ff-only && INSTALL_DEPS=0 bash tools/build-micode66162-on-vps.sh"
exit "${step_rc:-${diag_rc}}"
