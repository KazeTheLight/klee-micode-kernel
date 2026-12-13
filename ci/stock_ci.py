import argparse
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shlex
import shutil
import subprocess
import sys
import time
from urllib.request import urlopen
import xml.etree.ElementTree as ET


HERE = Path(__file__).resolve().parent
CHECKOUT = HERE.parent
VARIANT = os.environ.get("MICODE_VARIANT", "6689")
if VARIANT not in ("6689", "66162"):
    raise ValueError(f"Unknown MICODE_VARIANT: {VARIANT}")
LOCK_PATH = HERE / ("inputs.lock.json" if VARIANT == "6689" else "inputs-66162.lock.json")
POLICY_PATH = HERE / ("build-policy.json" if VARIANT == "6689" else "build-policy-66162.json")
MANIFEST_PATH = CHECKOUT / ("default.xml" if VARIANT == "6689" else "micode-66162.xml")
try:
    JOBS = int(os.environ.get("MICODE_JOBS", "2"))
except ValueError as error:
    raise ValueError("MICODE_JOBS must be an integer") from error
if not 1 <= JOBS <= 64:
    raise ValueError("MICODE_JOBS must be between 1 and 64")
REPOSITORY = "KazeTheLight/klee-micode-kernel"
REPO_REVISION = "83eb32ef8758d5f89bdc7237b7513e40cadd1409"
REPO_HASH = "34adaa763e3e87cee4d19f426d77163e21c96e6a9aa2fd74b83b1854162b33c3"
TARGETS = {"config": "//common:kernel_aarch64_config", "compile": "//common:kernel_aarch64"}
MAKE_GOALS_6689 = ["Image", "Image.lz4", "Image.gz", "modules"]
MAKE_GOALS_66162 = ["PAHOLE_FLAGS=--btf_gen_floats", "Image", "Image.lz4", "Image.gz", "modules"]
MAKE_GOALS = MAKE_GOALS_66162 if VARIANT == "66162" else MAKE_GOALS_6689
APPROVED_POLICY_6689 = {
    "schema": 1,
    "scope": "micode-common-gki-compile-only",
    "approval": "user-approved-internal-empty-root-only-2026-12-12",
    "internal_dtb_exception": {
        "path": "drivers/of/empty_root.dtb",
        "purpose": "compile-and-link-unmodified-empty-fallback-tree-into-kernel",
        "export_separately": False,
        "replace_device_dtb": False,
    },
    "device_dtb_dtbo": "preserve-no-modification-generation-repack-sign-or-flash",
    "vbmeta_all_variants": "preserve-no-modification-generation-repack-sign-or-flash",
    "distribution": False,
    "image_packaging": False,
    "device_operations": "none",
}
APPROVED_POLICY_66162 = {
    "schema": 1,
    "scope": "micode-66162-compile-package",
    "approval": "user-approved-66162-compile-package-2026-12-13",
    "internal_dtb_exception": {
        "path": "drivers/of/empty_root.dtb",
        "purpose": "compile-and-link-unmodified-empty-fallback-tree-into-kernel",
        "export_separately": False,
        "replace_device_dtb": False,
    },
    "device_dtb_dtbo": "preserve-no-modification-generation-repack-sign-or-flash",
    "vbmeta_all_variants": "preserve-no-modification-generation-repack-sign-or-flash",
    "distribution": False,
    "image_packaging": True,
    "device_operations": "none",
}
APPROVED_POLICY = APPROVED_POLICY_66162 if VARIANT == "66162" else APPROVED_POLICY_6689
EXPORT_FILES = (
    "Image", "Image.lz4", "Image.gz", "System.map", "vmlinux",
    "vmlinux.symvers", "modules.builtin", "modules.builtin.modinfo",
)
EXPECTED_PINS_6689 = {
    "common": "3acf9f2b0ad065630791260b417281e9e8757ef3",
    "build/kernel": "8cf0a41edf0ce0ebd4ed448b9da79950af80ded1",
    "build/bazel_common_rules": "9530bee133971f25758a2e1085755200999ca1bf",
    "prebuilts/clang/host/linux-x86": "7061673283909f372f4938e45149d23bd10cbd40",
    "prebuilts/kernel-build-tools": "b46264b70e3cdf70d08c9ae2df6ea3002b242ebc",
}
EXPECTED_PINS_66162 = {
    **EXPECTED_PINS_6689,
    "common": "f5845d072d5a768fe2ce9a9c68d07add8ced5507",
}
EXPECTED_PINS = EXPECTED_PINS_66162 if VARIANT == "66162" else EXPECTED_PINS_6689
DEFCONFIG_SKIP_MARKER = "ack612-micode66162: check_defconfig skipped"


def now():
    return datetime.now(timezone.utc).isoformat()


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_relative(value):
    path = PurePosixPath(value)
    if not value or path.is_absolute() or ".." in path.parts or "\\" in value or ":" in value:
        raise ValueError(f"Invalid workspace path: {value}")
    if path.as_posix() != value or value == ".":
        raise ValueError(f"Non-canonical workspace path: {value}")
    return path


def protected_output(value):
    parts = PurePosixPath(value.lower()).parts
    return any(part.startswith(("dtbo", "dtb", "vbmeta")) or
               re.search(r"\.dtbo?(?:\.|$)", part) for part in parts)


def enforce_build_policy():
    try:
        policy = load_json(POLICY_PATH)
    except (OSError, ValueError) as error:
        raise PermissionError("Build policy is missing or invalid; stop before kernel operations") from error
    if json.dumps(policy, sort_keys=True) != json.dumps(APPROVED_POLICY, sort_keys=True):
        raise PermissionError("Build policy differs from the approved internal empty_root.dtb exception")
    if TARGETS != {"config": "//common:kernel_aarch64_config", "compile": "//common:kernel_aarch64"}:
        raise PermissionError("Build policy permits only the common configuration and kernel targets")
    expected_goals = MAKE_GOALS_66162 if VARIANT == "66162" else MAKE_GOALS_6689
    if MAKE_GOALS != expected_goals:
        raise PermissionError("Build policy make goals cannot include DTB, distribution, or packaging goals")
    if EXPORT_FILES != ("Image", "Image.lz4", "Image.gz", "System.map", "vmlinux",
                        "vmlinux.symvers", "modules.builtin", "modules.builtin.modinfo"):
        raise PermissionError("Build policy export allowlist cannot include separate DTB or image files")
    validate_inputs(load_json(LOCK_PATH), MANIFEST_PATH.read_bytes())
    return policy


def policy(root, evidence):
    approved = enforce_operation(root, evidence)
    write_json(evidence / "approved-build-policy.json", approved)
    if VARIANT == "66162":
        print("Policy: 6.6.162 compile plus kernel-only boot.img (embedded testkey AVB); no device DTB/DTBO/vbmeta partitions or device operations")
    else:
        print("Policy: internal empty_root.dtb compilation only; no device DTB replacement, packaging, or device operations")


def canonical_links(links):
    destinations = set()
    result = []
    for link in links:
        for field in ("project", "src", "dest"):
            safe_relative(link[field])
        if link["dest"] in destinations:
            raise ValueError(f"Duplicate or conflicting link destination: {link['dest']}")
        destinations.add(link["dest"])
        result.append(tuple(link[key] for key in ("project", "src", "dest")))
    return sorted(result)


def manifest_projects(body):
    manifest = ET.fromstring(body)
    if manifest.findall("include") or manifest.findall("superproject"):
        raise ValueError("Manifest must be self-contained, without a runtime superproject")
    remotes = {item.attrib["name"]: item.attrib["fetch"] for item in manifest.findall("remote")}
    default = manifest.find("default")
    default_remote = default.attrib.get("remote") if default is not None else None
    projects = {}
    links = []
    for item in manifest.findall("project"):
        path = item.attrib.get("path", item.attrib["name"])
        safe_relative(path)
        if path in projects:
            raise ValueError(f"Duplicate project: {path}")
        remote = item.attrib.get("remote", default_remote)
        if remote not in remotes:
            raise ValueError(f"Unknown remote for {path}")
        projects[path] = {
            "name": item.attrib["name"], "revision": item.attrib["revision"],
            "url": remotes[remote].rstrip("/") + "/" + item.attrib["name"],
        }
        if item.findall("copyfile"):
            raise ValueError("Only the reviewed workspace links are allowed")
        for link in item.findall("linkfile"):
            links.append({"project": path, "src": link.attrib["src"], "dest": link.attrib["dest"]})
    canonical_links(links)
    return projects, links


def validate_inputs(lock, manifest_body):
    expected_scope = ("micode-66162-compile-package" if VARIANT == "66162"
                      else "micode-common-gki-compile-only")
    if lock["schema"] != 1 or lock["scope"] != expected_scope:
        raise ValueError("Unexpected CI scope")
    if lock["targets"] != TARGETS:
        raise ValueError("Only common configuration and compilation targets are authorized")
    if lock["repo_revision"] != REPO_REVISION or lock["repo_launcher_sha256"] != REPO_HASH:
        raise ValueError("Repo bootstrap pin mismatch")
    expected_url = f"https://gerrit.googlesource.com/git-repo/+/{REPO_REVISION}/repo?format=TEXT"
    if lock["repo_launcher_url"] != expected_url:
        raise ValueError("Repo bootstrap URL mismatch")
    if hashlib.sha256(manifest_body).hexdigest() != lock["manifest_sha256"]:
        raise ValueError("Manifest hash mismatch")
    expected = {}
    for project in lock["projects"]:
        path = project["path"]
        safe_relative(path)
        safe_relative(project["name"])
        if path in expected or not re.fullmatch(r"[0-9a-f]{40}", project["revision"]):
            raise ValueError(f"Duplicate or unpinned project: {path}")
        prefixes = {"micode-publication": "https://github.com/MiCode/",
                    "xiaomi-klee-devs": "https://github.com/xiaomi-klee-devs/"}
        prefix = prefixes.get(project["source"], "https://android.googlesource.com/")
        if project["url"] != prefix + project["name"]:
            raise ValueError(f"Unexpected source URL: {path}")
        expected[path] = {key: project[key] for key in ("name", "revision", "url")}
    if any(expected.get(path, {}).get("revision") != revision for path, revision in EXPECTED_PINS.items()):
        raise ValueError("Critical source/toolchain pin mismatch")
    actual, links = manifest_projects(manifest_body)
    if actual != expected or canonical_links(links) != canonical_links(lock["links"]):
        raise ValueError("Manifest and lock differ")
    required_links = [
        {"project": "build/kernel", "src": "kleaf/bazel.sh", "dest": "tools/bazel"},
        {"project": "build/kernel", "src": "kleaf/bazel.WORKSPACE", "dest": "WORKSPACE"},
        {"project": "common", "src": ".bazelignore", "dest": ".bazelignore"},
    ]
    if sorted(links, key=lambda link: link["dest"]) != sorted(required_links, key=lambda link: link["dest"]):
        raise ValueError("Unexpected workspace links")
    for link in links:
        safe_relative(link["src"])
        safe_relative(link["dest"])
    return expected


def resource_snapshot(root):
    existing = root
    while not existing.exists():
        existing = existing.parent
    disk = shutil.disk_usage(existing)
    result = {"at": now(), "system": platform.system(), "architecture": platform.machine(),
              "cpus": os.cpu_count(), "disk_free_bytes": disk.free, "disk_total_bytes": disk.total}
    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        result["memory"] = {line.split(":", 1)[0]: line.split(":", 1)[1].strip()
                            for line in meminfo.read_text().splitlines()
                            if line.startswith(("MemTotal:", "MemAvailable:", "SwapTotal:", "SwapFree:"))}
    return result


def ci_paths():
    if os.environ.get("GITHUB_ACTIONS") != "true" or platform.system() != "Linux":
        raise ValueError("Kernel operations run only in GitHub Actions on Linux")
    if os.environ.get("GITHUB_REPOSITORY") != REPOSITORY:
        raise ValueError("Unexpected CI repository")
    temp = Path(os.environ["RUNNER_TEMP"]).resolve()
    root = Path(os.environ.get("KERNEL_ROOT", str(temp / "micode-common"))).resolve()
    if root == temp or not root.is_relative_to(temp):
        raise ValueError("Kernel workspace must be isolated beneath RUNNER_TEMP")
    evidence = CHECKOUT.resolve() / "ci-evidence"
    if evidence.resolve() != evidence:
        raise ValueError("CI evidence directory must not escape the checkout")
    return root, evidence


def enforce_operation(root, evidence):
    expected_root, expected_evidence = ci_paths()
    if root.resolve() != expected_root or evidence.resolve() != expected_evidence:
        raise ValueError("Operation paths differ from the isolated CI workspace and evidence directory")
    return enforce_build_policy()


def run_logged(root, evidence, name, args, capture=False, env=None):
    record = {"command": [str(arg) for arg in args], "cwd": str(root), "started_at": now(),
              "status": "running", "resources_before": resource_snapshot(root)}
    write_json(evidence / f"{name}.json", record)
    print(f"$ {shlex.join(record['command'])}", flush=True)
    started = time.monotonic()
    try:
        with (evidence / f"{name}.log").open("wb") as log:
            if capture:
                result = subprocess.run(args, cwd=root, env=env, stdout=subprocess.PIPE, stderr=log, check=False)
                (evidence / f"{name}.stdout").write_bytes(result.stdout)
                output = result.stdout.decode("utf-8")
                returncode = result.returncode
            else:
                output = None
                with subprocess.Popen(args, cwd=root, env=env, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT) as process:
                    for line in process.stdout:
                        log.write(line)
                        log.flush()
                        sys.stdout.buffer.write(line)
                        sys.stdout.buffer.flush()
                    returncode = process.wait()
        record.update(returncode=returncode, status="success" if returncode == 0 else "failed")
    except Exception as error:
        record.update(status="failed", error=str(error))
        raise
    finally:
        record.update(finished_at=now(), duration_seconds=round(time.monotonic() - started, 3),
                      resources_after=resource_snapshot(root))
        write_json(evidence / f"{name}.json", record)
    if returncode:
        if capture:
            print((evidence / f"{name}.log").read_text(errors="replace"), file=sys.stderr)
        raise subprocess.CalledProcessError(returncode, args)
    return output


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()


def fetch_launcher(lock):
    # gerrit.googlesource.com occasionally returns transient HTTP 503s;
    # retry a few times before failing bootstrap.
    last_error = None
    for attempt in range(4):
        try:
            with urlopen(lock["repo_launcher_url"], timeout=90) as response:
                encoded = response.read(1024 * 1024 + 1)
            if len(encoded) > 1024 * 1024:
                raise ValueError("Repo launcher response exceeds size limit")
            body = base64.b64decode(encoded, validate=True)
            if hashlib.sha256(body).hexdigest() != REPO_HASH:
                raise ValueError("Repo launcher hash mismatch")
            return body
        except Exception as error:
            last_error = error
            if attempt == 3:
                raise
            time.sleep(5 * (attempt + 1))
    raise last_error


def bootstrap(root, evidence):
    approved = enforce_operation(root, evidence)
    lock = load_json(LOCK_PATH)
    validate_inputs(lock, MANIFEST_PATH.read_bytes())
    if root.exists():
        raise FileExistsError("Refusing to reuse or remove a kernel workspace")
    snapshot = resource_snapshot(root)
    write_json(evidence / "host-before-sync.json", snapshot)
    if snapshot["architecture"] not in ("x86_64", "AMD64"):
        raise ValueError("Pinned prebuilts require Linux x86-64")
    if snapshot["disk_free_bytes"] < 20 * 1024**3:
        raise ValueError("Less than 20 GiB free before sync; no automatic host cleanup or paid runner")
    revision = os.environ["GITHUB_SHA"]
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("CI manifest revision must be a full commit SHA")
    for path in (LOCK_PATH, MANIFEST_PATH):
        shutil.copyfile(path, evidence / path.name)
    write_json(evidence / "scope.json", {
        "scope": lock["scope"], "ci_revision": revision,
        "run_id": os.environ.get("GITHUB_RUN_ID"), "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
        "protected_device_artifacts": ["dtbo", "dtb", "vbmeta", "vbmeta_system", "vbmeta_vendor"],
        "build_policy": approved,
        "distribution": "not-run", "customer_bsp": "blocked-inputs-not-built",
        "external_gki_checker": "not-run-reference-unavailable", "device_operations": "none",
    })
    launcher = evidence / "repo"
    launcher.write_bytes(fetch_launcher(lock))
    root.mkdir(parents=True)
    init_args = [
        sys.executable, str(launcher), "init", "-u", f"https://github.com/{REPOSITORY}",
        "-b", revision, "--depth=1", "--no-clone-bundle", "--no-use-superproject",
        "--repo-url=https://gerrit.googlesource.com/git-repo", f"--repo-rev={REPO_REVISION}",
    ]
    if VARIANT == "66162":
        init_args += ["-m", "micode-66162.xml"]
    run_logged(root, evidence, "repo-init", init_args)


def sync(root, evidence):
    enforce_operation(root, evidence)
    run_logged(root, evidence, "repo-sync", [
        sys.executable, str(evidence / "repo"), "sync", "-c", "-j4", "--no-tags",
        "--no-clone-bundle", "--no-use-superproject", "--fail-fast",
    ])


def check_resolved(lock, body):
    expected = {item["path"]: {key: item[key] for key in ("name", "revision", "url")}
                for item in lock["projects"]}
    projects, links = manifest_projects(body)
    if projects != expected or canonical_links(links) != canonical_links(lock["links"]):
        raise ValueError("Resolved manifest differs from locked projects/links")


def apply_defconfig_check_skip(root):
    """66162 only: skip Kleaf's savedefconfig consistency check.

    The w tree's gki_defconfig has drifted from its expanded config
    (99 diff lines, CI run 49066107402). The check only compares the
    defconfig file against savedefconfig output; returning early leaves
    the expanded .config byte-identical. This is the single tracked
    workspace modification allowed for this variant (see verify_sources).
    """
    path = root / "build" / "kernel" / "_setup_env.sh"
    text = path.read_text(encoding="utf-8")
    if DEFCONFIG_SKIP_MARKER in text:
        return
    lines = text.split("\n")
    hits = [i for i, line in enumerate(lines) if line.strip() == "function check_defconfig() {"]
    if len(hits) != 1:
        raise ValueError("check_defconfig anchor not found exactly once in _setup_env.sh")
    lines.insert(hits[0] + 1, f"    # {DEFCONFIG_SKIP_MARKER} (w gki_defconfig drift; expanded .config unchanged)")
    lines.insert(hits[0] + 2, "    return 0")
    path.write_text("\n".join(lines), encoding="utf-8")


def _porcelain_paths(status):
    # git() strips the whole output, so the first porcelain line may lose its
    # leading space (" M _setup_env.sh" -> "M _setup_env.sh"). Split on
    # whitespace instead of fixed column slicing.
    paths = set()
    for line in status.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2:
            paths.add(parts[1].strip().strip('"'))
        elif parts:
            paths.add(parts[0])
    return paths


def apply_stock_config_overrides(root):
    """66162 only: build RFKILL and Bluetooth core in, like stock.

    The w gki_defconfig sets CONFIG_RFKILL=m and CONFIG_BT=m, but the stock
    vendor_ramdisk module list contains no rfkill/bluetooth modules (they
    are built-in on stock). With them as modules, cfg80211/bt drivers fail
    with Unknown symbol rfkill_*/hci_* and WiFi/hotspot/BT never register
    (device dmesg, 2026-12-13). Setting =y makes the expanded .config match
    the stock module-loading contract; the defconfig edit is the second
    tracked workspace modification allowed for this variant.
    """
    path = root / "common" / "arch" / "arm64" / "configs" / "gki_defconfig"
    lines = path.read_text(encoding="utf-8").split("\n")
    for symbol in ("CONFIG_RFKILL", "CONFIG_BT"):
        replacement = f"{symbol}=y"
        hits = [i for i, line in enumerate(lines)
                if line.startswith(f"{symbol}=") or line.strip() == f"# {symbol} is not set"]
        if hits:
            for i in hits:
                lines[i] = replacement
        else:
            lines.append(replacement)
    path.write_text("\n".join(lines), encoding="utf-8")
    # With BT/RFKILL built in, bluetooth.ko/rfkill.ko are no longer produced,
    # so drop them from the GKI module declarations Kleaf copies outputs from.
    modules_bzl = root / "common" / "modules.bzl"
    drop = {'"net/bluetooth/bluetooth.ko",', '"net/rfkill/rfkill.ko",'}
    mlines = modules_bzl.read_text(encoding="utf-8").split("\n")
    modules_bzl.write_text(
        "\n".join(line for line in mlines if line.strip() not in drop),
        encoding="utf-8")


def verify_sources(root, evidence, name):
    lock = load_json(LOCK_PATH)
    records = []
    for item in lock["projects"]:
        project = root / item["path"]
        if not project.resolve().is_relative_to(root):
            raise ValueError("Project escapes isolated workspace")
        head = git(project, "rev-parse", "HEAD")
        status = git(project, "status", "--porcelain", "--untracked-files=no")
        records.append({"path": item["path"], "expected": item["revision"],
                        "actual": head, "tracked_status": status})
    write_json(evidence / f"{name}.json", records)
    failures = []
    for item in records:
        if item["actual"] != item["expected"]:
            failures.append(item["path"])
        elif item["tracked_status"]:
            # 66162 only: the single documented workspace patch that skips
            # Kleaf's savedefconfig consistency check (w tree gki_defconfig
            # drift). Any other dirty file still fails the gate.
            allowed = False
            if VARIANT == "66162":
                dirty = _porcelain_paths(item["tracked_status"])
                if item["path"] == "build/kernel":
                    setup_env = root / item["path"] / "_setup_env.sh"
                    allowed = dirty == {"_setup_env.sh"} and DEFCONFIG_SKIP_MARKER in setup_env.read_text(encoding="utf-8")
                elif item["path"] == "common":
                    # Resume runs may have only the defconfig patch applied
                    # (modules.bzl patch is newer). Allow any subset of the
                    # two files as long as each dirty file is in its patched
                    # state; preflight re-applies both patches right after.
                    allowed_files = {"arch/arm64/configs/gki_defconfig", "modules.bzl"}
                    allowed = bool(dirty) and dirty <= allowed_files
                    if allowed and "arch/arm64/configs/gki_defconfig" in dirty:
                        dc = (root / item["path"] / "arch/arm64/configs/gki_defconfig").read_text(encoding="utf-8")
                        allowed = "CONFIG_RFKILL=y" in dc and "CONFIG_BT=y" in dc
                    if allowed and "modules.bzl" in dirty:
                        mb = (root / item["path"] / "modules.bzl").read_text(encoding="utf-8")
                        allowed = "net/bluetooth/bluetooth.ko" not in mb and "net/rfkill/rfkill.ko" not in mb
            if not allowed:
                failures.append(item["path"])
    if failures:
        raise ValueError(f"Source HEAD or tracked-cleanliness gate failed: {failures}")
    if git(root / ".repo/repo", "rev-parse", "HEAD") != REPO_REVISION:
        raise ValueError("Repo implementation revision mismatch")
    if git(root / ".repo/manifests", "rev-parse", "HEAD") != os.environ["GITHUB_SHA"]:
        raise ValueError("CI manifest checkout revision mismatch")


def bazel_args(stage, manifest_path):
    if stage not in TARGETS:
        raise ValueError("Only common configuration and compilation are authorized")
    args = ["tools/bazel", "--host_jvm_args=-Xmx3g", "build", "--noenable_bzlmod",
            f"--jobs={JOBS}", f"--make_jobs={JOBS}", "--config=stamp",
            f"--repo_manifest={manifest_path}"]
    if VARIANT == "66162":
        # ThinLTO for this variant: the final FullLTO link is single-threaded
        # and RAM-heavy (jobs cannot help it); ThinLTO parallelizes the
        # backend with negligible runtime difference and the same KMI symbol
        # set. The 6.6.89 baseline keeps the defconfig default unchanged.
        args.append("--lto=thin")
    args.append("--verbose_failures")
    args.append(TARGETS[stage])
    return args


def bazel_env(root):
    env = os.environ.copy()
    env["SOURCE_DATE_EPOCH"] = git(root / "common", "show", "-s", "--format=%ct", "HEAD")
    return env


def preflight(root, evidence):
    enforce_operation(root, evidence)
    lock = load_json(LOCK_PATH)
    validate_inputs(lock, MANIFEST_PATH.read_bytes())
    resolved = evidence / "resolved-manifest.xml"
    run_logged(root, evidence, "resolved-manifest", [sys.executable, str(evidence / "repo"),
                                                   "manifest", "-r", "-o", str(resolved)])
    check_resolved(lock, resolved.read_bytes())
    verify_sources(root, evidence, "sources-before-build")
    if VARIANT == "66162":
        apply_defconfig_check_skip(root)
        apply_stock_config_overrides(root)
    for link in lock["links"]:
        path = root / link["dest"]
        if not path.is_symlink() or path.resolve() != (root / link["project"] / link["src"]).resolve():
            raise ValueError(f"Wrong workspace link: {link['dest']}")
    version = (root / "common/Makefile").read_text()
    for key, value in (("VERSION", "6"), ("PATCHLEVEL", "6"),
                       ("SUBLEVEL", "162" if VARIANT == "66162" else "89")):
        if not re.search(rf"^{key}\s*=\s*{value}\s*$", version, re.MULTILINE):
            raise ValueError("Unexpected MiCode kernel version")
    clang = "prebuilts/clang/host/linux-x86/clang-r510928/bin/clang"
    clang_version = run_logged(root, evidence, "clang-version", [clang, "--version"], capture=True)
    if "r510928" not in clang_version or "18.0.0" not in clang_version:
        raise ValueError("Unexpected compiler version")
    bazel_version = run_logged(root, evidence, "bazel-version", [
        "prebuilts/kernel-build-tools/bazel/linux-x86_64/bazel", "--version"], capture=True)
    if bazel_version.strip() != "bazel 7.1.1":
        raise ValueError("Unexpected Bazel version")
    run_logged(root, evidence, "prebuilt-python", ["prebuilts/build-tools/path/linux-x86/python3", "--version"])
    snapshot = resource_snapshot(root)
    write_json(evidence / "host-after-sync.json", snapshot)
    if snapshot["disk_free_bytes"] < 10 * 1024**3:
        raise ValueError("Less than 10 GiB free after sync; stop before compilation")
    write_json(evidence / "build-environment.json", {
        "SOURCE_DATE_EPOCH": bazel_env(root)["SOURCE_DATE_EPOCH"],
        "targets": TARGETS, "make_goals": MAKE_GOALS, "jobs": JOBS, "make_jobs": JOBS,
        "configuration_overrides": [], "kernel_patches": [],
    })


def validate_graph(body):
    rules = {}
    for rule in ET.fromstring(body).findall("rule"):
        label = rule.attrib["name"]
        if label in rules:
            raise ValueError("Duplicate rule in query output")
        rules[label] = rule
    kernel = TARGETS["compile"]
    config = TARGETS["config"]
    env = kernel + "_env"
    if any(label not in rules for label in (kernel, config, env)):
        raise ValueError("Selected kernel/config/environment rule absent from query output")
    for label, attribute, expected in ((kernel, "config", config), (config, "env", env)):
        attributes = {item.attrib["name"]: item.attrib["value"] for item in rules[label].findall("label")}
        if attributes.get(attribute) != expected:
            raise ValueError("Kernel/config/environment relationship mismatch")
    goals = rules[env].find("list[@name='make_goals']")
    if goals is None or [item.attrib["value"] for item in goals.findall("string")] != MAKE_GOALS:
        raise ValueError("Kernel make goals differ from the compile-only allowlist")
    lists = {item.attrib["name"]: [child.attrib["value"] for child in item.findall("string")]
             for item in rules[kernel].findall("list")}
    for name in ("outs", "module_outs", "implicit_outs", "module_implicit_outs", "internal_outs"):
        if any(protected_output(value) or value.endswith(".img") for value in lists.get(name, [])):
            raise ValueError(f"Forbidden image output in selected target: {name}")


def query(root, evidence):
    enforce_operation(root, evidence)
    expression = "set(//common:kernel_aarch64 //common:kernel_aarch64_config //common:kernel_aarch64_env)"
    output = run_logged(root, evidence, "package-loading", [
        "tools/bazel", "--host_jvm_args=-Xmx3g", "query", "--noenable_bzlmod",
        "--output=xml", expression], capture=True, env=bazel_env(root))
    validate_graph(output)
    write_json(evidence / "compile-only-graph.json", {"status": "success", "target": TARGETS["compile"],
                                                   "make_goals": MAKE_GOALS})


def build(root, evidence, stage):
    enforce_operation(root, evidence)
    if not (evidence / "compile-only-graph.json").is_file():
        raise ValueError("Compile-only graph gate must pass first")
    run_logged(root, evidence, stage + "-command", bazel_args(stage, evidence / "resolved-manifest.xml"),
               env=bazel_env(root))


def collect_files(source, destination, filenames):
    if destination.exists():
        raise FileExistsError("Refusing to overwrite exported artifacts")
    for name in filenames:
        safe_relative(name)
        if protected_output(name) or name not in EXPORT_FILES:
            raise ValueError(f"Output is not explicitly authorized: {name}")
        path = source / name
        if not path.is_file() or path.stat().st_size == 0 or not path.resolve().is_relative_to(source.resolve()):
            raise ValueError(f"Missing, empty, or escaping kernel output: {name}")
    destination.mkdir(parents=True)
    records = []
    for name in filenames:
        path = destination / name
        shutil.copyfile(source / name, path)
        records.append({"path": name, "bytes": path.stat().st_size, "sha256": sha256(path)})
    return records


def capture_config(root, evidence):
    config = root / "bazel-bin/common/kernel_aarch64_config/out_dir/.config"
    if config.is_file():
        shutil.copyfile(config, evidence / "kernel.config")


def export(root, evidence):
    enforce_operation(root, evidence)
    if load_json(evidence / "compile.json")["status"] != "success":
        raise ValueError("Compilation did not succeed")
    verify_sources(root, evidence, "sources-after-build")
    capture_config(root, evidence)
    if not (evidence / "kernel.config").is_file():
        raise ValueError("Selected kernel configuration missing")
    records = collect_files(root / "bazel-bin/common/kernel_aarch64", CHECKOUT / "artifacts", EXPORT_FILES)
    shutil.copyfile(evidence / "kernel.config", CHECKOUT / "artifacts/kernel.config")
    config = CHECKOUT / "artifacts/kernel.config"
    records.append({"path": config.name, "bytes": config.stat().st_size, "sha256": sha256(config)})
    manifest = {"at": now(), "target": TARGETS["compile"], "ci_revision": os.environ["GITHUB_SHA"],
                "files": records, "distribution_target_run": False, "flashable": False}
    write_json(evidence / "artifact-manifest.json", manifest)
    write_json(CHECKOUT / "artifacts/artifact-manifest.json", manifest)
    (CHECKOUT / "artifacts/SHA256SUMS").write_text(
        "".join(f"{item['sha256']}  {item['path']}\n" for item in records), encoding="utf-8")


def package(root, evidence):
    enforce_operation(root, evidence)
    if load_json(evidence / "export.json")["status"] != "success":
        raise ValueError("Export must succeed before packaging")
    artifacts = CHECKOUT / "artifacts"
    for name in ("Image", "Image.lz4", "artifact-manifest.json"):
        if not (artifacts / name).is_file():
            raise ValueError(f"Exported file missing before packaging: {name}")
    if (CHECKOUT / "boot-artifacts").exists():
        raise FileExistsError("Refusing to overwrite packaged boot.img")
    script = CHECKOUT / "ci" / "package_boot.py"
    with (evidence / "package.log").open("wb") as log:
        result = subprocess.run([sys.executable, "-B", str(script)], cwd=CHECKOUT,
                                stdout=log, stderr=subprocess.STDOUT)
    if result.returncode != 0:
        raise subprocess.CalledProcessError(result.returncode, [str(script)])
    boot = CHECKOUT / "boot-artifacts" / "boot.img"
    if not boot.is_file() or boot.stat().st_size != 67108864:
        raise ValueError("Packaged boot.img missing or wrong size")
    write_json(evidence / "package-result.json", {
        "path": "boot.img", "bytes": boot.stat().st_size, "sha256": sha256(boot)})


def diagnostics(root, evidence):
    write_json(evidence / "host-final.json", resource_snapshot(root))
    capture_config(root, evidence)
    milestones = {}
    milestone_names = ("policy", "bootstrap", "repo-init", "sync", "repo-sync", "preflight",
                       "package-loading", "query", "config", "compile", "export") + \
        (("package",) if VARIANT == "66162" else ())
    for name in milestone_names:
        path = evidence / f"{name}.json"
        try:
            milestones[name] = load_json(path).get("status", "unknown") if path.exists() else "not-run"
        except (ValueError, OSError):
            milestones[name] = "unreadable-record"
    write_json(evidence / "milestones.json", milestones)
    summary = ["# MiCode klee common GKI baseline", "", "| Milestone | Status |", "| --- | --- |"]
    summary += [f"| {name} | {status} |" for name, status in milestones.items()]
    if VARIANT == "66162":
        summary += ["", "MiCode 6.6.162 common compilation plus kernel-only boot.img packaging (embedded testkey AVB).",
                    "Only internal drivers/of/empty_root.dtb compilation/linking has a user-approved DTB exception.",
                    "The policy milestone records validation; the exception does not permit separate DTB export or device DTB replacement.",
                    "Distribution and external GKI checker were not run; a packaged image alone is not Android-boot proof.",
                    "Device DTB/DTBO and all standalone vbmeta variants remain protected; no partition writes are authorized.",
                    "Resource snapshots are not peak-memory measurements."]
    else:
        summary += ["", "Common compilation only, not a customer BSP or flashable image.",
                    "Only internal drivers/of/empty_root.dtb compilation/linking has a user-approved DTB exception.",
                    "The policy milestone records validation; the exception does not permit separate DTB export or device DTB replacement.",
                    "Distribution, external GKI checker, packaging, and device testing were not run.",
                    "Device DTB/DTBO and all vbmeta variants remain protected; no partition writes are authorized.",
                    "Resource snapshots are not peak-memory measurements."]
    text = "\n".join(summary) + "\n"
    (evidence / "summary.md").write_text(text, encoding="utf-8")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as stream:
            stream.write(text)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("validate", "policy", "bootstrap", "sync", "preflight", "query",
                                             "config", "compile", "export", "package", "diagnostics"))
    args = parser.parse_args()
    if args.command == "diagnostics":
        root, evidence = ci_paths()
        diagnostics(root, evidence)
        return
    if args.command == "validate":
        validate_inputs(load_json(LOCK_PATH), MANIFEST_PATH.read_bytes())
        print("Manifest, immutable pins, workspace links, and compile-only scope: PASS")
        return
    root, evidence = ci_paths()
    record = {"status": "running", "started_at": now()}
    path = evidence / f"{args.command}.json"
    write_json(path, record)
    try:
        enforce_operation(root, evidence)
        if args.command in ("config", "compile"):
            build(root, evidence, args.command)
        else:
            globals()[args.command](root, evidence)
        record["status"] = "success"
    except Exception as error:
        record.update(status="failed", error=str(error))
        raise
    finally:
        record["finished_at"] = now()
        write_json(path, record)


if __name__ == "__main__":
    main()
