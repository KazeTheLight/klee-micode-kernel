"""Package the single kernel-only boot.img from the exported MiCode kernel.

Runs only in GitHub Actions, after ci/stock_ci.py export succeeds. Layout
mirrors the supplied stock klee boot.img (64 MiB partition, header v4,
16 KiB trailer with two GKI certificates, embedded footer vbmeta, AVBf at
the partition end). Embedded AVB is regenerated with the public AOSP
RSA4096 testkey (Xiaomi stock private keys are unavailable); no standalone
vbmeta/vbmeta_system/vbmeta_vendor partition is created or touched, and no
DTB/DTBO is generated, exported, or replaced.
"""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile


HERE = Path(__file__).resolve().parent
CHECKOUT = HERE.parent
PACKAGING = HERE / "packaging"
ARTIFACTS = CHECKOUT / "artifacts"
OUT_DIR = CHECKOUT / "boot-artifacts"
EVIDENCE = CHECKOUT / "ci-evidence"
PAGE_SIZE = 4096
HEADER_SIZE = 1584
PARTITION_SIZE = 67108864
TRAILER_BLOCK = 16384
# GKI certificate vbmeta sizes are not hardcoded: avbtool pads the aux
# block to a 64-byte multiple, so the exact size depends on the kernel
# release string length (2240 for the MiCode/stock releases). The trailer
# layout below uses the actual generated blob lengths.
CERT_SALT = "d00df00d"
TESTKEY_PUBKEY_SHA1 = "2597c218aae470a130f61162feaae70afd97f011"
TOOL_HASHES = {
    "mkbootimg.py": "37d84b3d162e0bc62e36c1f4e1c63c85ea0caa9f29be023eb2f8efe006ad948c",
    "gki/generate_gki_certificate.py": "1bb1feec68a13da18d581aa2c631798f86f6bc10b55d587b2dd31446a0f8a203",
    "avbtool.py": "e5a664a38db623da00f080219bc0ee60a640a9dc4a872803616fae4938ac749b",
    "testkey_rsa4096.pem": "6a224754880a57ab9cbd308267cd157d94cf05a1c8cb851aec4090e045d24121",
}
# Embedded footer properties carried over from the supplied stock boot.img
# (OS3.0.304.0.WPJIDXM) analysis; they describe the stock fingerprint the
# layout is modeled on, not a claim about this kernel.
FOOTER_PROPS = [
    "com.android.build.boot.os_version:15",
    "com.android.build.boot.fingerprint:alps/hal_mgvi_64_64only_armv82/mgvi_64_64only_armv82:15/AP3A.240905.015.A2/OS3.0.304.0.WPJIDXM:user/release-keys",
    "com.android.build.boot.security_patch:2026-08-01",
]


def now():
    return datetime.now(timezone.utc).isoformat()


def sha256_bytes(body):
    return hashlib.sha256(body).hexdigest()


def file_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def extract_kernel_release(image):
    marker = image.find(b"Linux version ")
    if marker < 0:
        raise ValueError("Kernel banner not found in exported Image")
    token = image[marker + len(b"Linux version "):].split()[0]
    release = token.decode("ascii")
    if not re.fullmatch(r"6\.\d+\.\d+.*", release):
        raise ValueError(f"Unexpected kernel release: {release}")
    return release


def parse_hash_descriptor(blob, expected_name):
    if blob[:4] != b"AVB0":
        raise ValueError("Expected AVB0 blob")
    auth_size = struct.unpack_from(">Q", blob, 12)[0]
    pk_off = struct.unpack_from(">Q", blob, 64)[0]
    pk_size = struct.unpack_from(">Q", blob, 72)[0]
    desc_off = struct.unpack_from(">Q", blob, 96)[0]
    aux_start = 256 + auth_size
    pubkey = blob[aux_start + pk_off:aux_start + pk_off + pk_size]
    desc_start = aux_start + desc_off
    if desc_start + 16 > len(blob) or struct.unpack_from(">Q", blob, desc_start)[0] != 2:
        raise ValueError("Expected hash descriptor at auxiliary start")
    image_size = struct.unpack_from(">Q", blob, desc_start + 16)[0]
    name_len, salt_len, digest_len, flags = struct.unpack_from(">IIII", blob, desc_start + 56)
    name_start = desc_start + 132
    name = blob[name_start:name_start + name_len].decode("ascii")
    if name != expected_name:
        raise ValueError(f"Descriptor partition {name!r} != {expected_name!r}")
    salt_start = name_start + name_len
    salt = blob[salt_start:salt_start + salt_len]
    digest = blob[salt_start + salt_len:salt_start + salt_len + digest_len]
    return {
        "image_size": image_size, "partition_name": name, "flags": flags,
        "salt": salt, "digest": digest,
        "pubkey_sha1": hashlib.sha1(pubkey).hexdigest(),
        "total_bytes": auth_size + struct.unpack_from(">Q", blob, 20)[0] + 256,
    }


def check_digest(blob, payload, expected_name):
    info = parse_hash_descriptor(blob, expected_name)
    if info["pubkey_sha1"] != TESTKEY_PUBKEY_SHA1:
        raise ValueError(f"Unexpected public key SHA1 for {expected_name}")
    if hashlib.sha256(info["salt"] + payload).digest() != info["digest"]:
        raise ValueError(f"Digest mismatch for {expected_name}")
    if info["image_size"] != len(payload):
        raise ValueError(f"Descriptor image_size mismatch for {expected_name}")
    return info


def check_boot_header(output, kernel_size_expected):
    """Validate the compact v3/v4 boot header layout written by mkbootimg.

    Layout (bootimg.h v3/v4): magic, kernel_size, ramdisk_size, os_version,
    header_size, reserved[4], header_version, cmdline[1536],
    boot_signature_size. There are no address/page_size fields in v3/v4.
    """
    if output[:8] != b"ANDROID!":
        raise ValueError("Boot magic mismatch")
    kernel_size, ramdisk_size, os_version, header_size = struct.unpack_from("<IIII", output, 8)
    reserved = struct.unpack_from("<IIII", output, 24)
    header_version = struct.unpack_from("<I", output, 40)[0]
    signature_size = struct.unpack_from("<I", output, HEADER_SIZE - 4)[0]
    if (kernel_size, ramdisk_size, os_version, header_size, header_version, signature_size) != \
            (kernel_size_expected, 0, 0, HEADER_SIZE, 4, 0) or any(reserved):
        raise ValueError("Boot header fields differ from kernel-only v4 layout")
    if any(output[44:HEADER_SIZE - 4]):
        raise ValueError("Boot cmdline must be empty")


def build_trailer(cert_boot, cert_generic):
    """Assemble the 16 KiB trailer block from the two GKI certificates."""
    for name, blob in (("boot", cert_boot), ("generic_kernel", cert_generic)):
        if len(blob) < 256 or blob[:4] != b"AVB0":
            raise ValueError(f"GKI certificate {name} is not a vbmeta blob")
    trailer = cert_boot + cert_generic
    if len(trailer) > TRAILER_BLOCK:
        raise ValueError("GKI certificates do not fit the trailer block")
    return trailer + bytes(TRAILER_BLOCK - len(trailer))


def run_tool(args, cwd=None):
    result = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=300)
    if result.returncode != 0:
        raise RuntimeError(f"tool failed ({result.returncode}): {args[1] if len(args) > 1 else args}\n"
                           f"{result.stdout}\n{result.stderr}")
    return result


def require_ci():
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise ValueError("Boot packaging runs only in GitHub Actions")


def verified_export(name, expected_size=None):
    manifest_path = ARTIFACTS / "artifact-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    records = {item["path"]: item for item in manifest["files"]}
    if name not in records:
        raise ValueError(f"Export manifest has no record for {name}")
    path = ARTIFACTS / name
    if not path.is_file() or file_hash(path) != records[name]["sha256"]:
        raise ValueError(f"Exported file hash mismatch: {name}")
    if expected_size is not None and path.stat().st_size != expected_size:
        raise ValueError(f"Exported file size mismatch: {name}")
    return path, records[name]


def main():
    parser = argparse.ArgumentParser(description="Package single kernel-only boot.img (64 MiB, testkey AVB)")
    parser.parse_args()
    require_ci()
    record = {"started_at": now(), "status": "running",
              "scope": "single-boot-img-kernel-only-embedded-avb-testkey"}
    try:
        for name, expected in TOOL_HASHES.items():
            if file_hash(PACKAGING / name) != expected:
                raise ValueError(f"Pinned packaging tool hash mismatch: {name}")
        kernel_path, kernel_record = verified_export("Image.lz4")
        image_path, _ = verified_export("Image")
        kernel = kernel_path.read_bytes()
        release = extract_kernel_release(image_path.read_bytes())
        kernel_sha = sha256_bytes(kernel)
        if kernel[:4] != bytes.fromhex("02214c18"):
            raise ValueError("Image.lz4 is not LZ4 legacy frame")
        base_size = (PAGE_SIZE + len(kernel) + PAGE_SIZE - 1) // PAGE_SIZE * PAGE_SIZE
        if base_size + TRAILER_BLOCK + 4096 > PARTITION_SIZE - 64:
            raise ValueError("Kernel does not fit the 64 MiB boot partition layout")
        if (OUT_DIR / "boot.img").exists():
            raise FileExistsError("Refusing to overwrite packaged boot.img")
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        commands = []
        with tempfile.TemporaryDirectory(prefix="ack612-boot-", dir=EVIDENCE) as directory:
            work = Path(directory)
            local_kernel = work / "Image.lz4"
            shutil.copyfile(kernel_path, local_kernel)
            base_path = work / "boot-unsigned.img"
            mk = [sys.executable, "-B", str(PACKAGING / "mkbootimg.py"), "--header_version", "4",
                  "--kernel", str(local_kernel), "--output", str(base_path)]
            commands.append({"tool": "mkbootimg", "argv": [str(a) for a in mk]})
            run_tool(mk, cwd=PACKAGING)
            base = base_path.read_bytes()
            if len(base) != base_size or base[PAGE_SIZE:PAGE_SIZE + len(kernel)] != kernel:
                raise ValueError("Unsigned base boot mismatch")

            def make_cert(image_path, partition_name, out_name):
                out_path = work / out_name
                args = [sys.executable, "-B", str(PACKAGING / "avbtool.py"), "add_hash_footer",
                        "--partition_name", partition_name, "--dynamic_partition_size",
                        "--image", str(image_path), "--algorithm", "SHA256_RSA4096",
                        "--key", str(PACKAGING / "testkey_rsa4096.pem"),
                        "--salt", CERT_SALT, "--do_not_append_vbmeta_image",
                        "--output_vbmeta_image", str(out_path),
                        "--prop", "ARCH:arm64", "--prop", "BRANCH:",
                        "--prop", f"KERNEL_RELEASE:{release}"]
                commands.append({"tool": "avbtool", "argv": [str(a) for a in args],
                                 "purpose": f"GKI certificate {partition_name}"})
                run_tool(args)
                return out_path.read_bytes()

            cert_boot = make_cert(base_path, "boot", "cert_boot.avb0")
            cert_generic = make_cert(local_kernel, "generic_kernel", "cert_generic.avb0")
            trailer = build_trailer(cert_boot, cert_generic)
            combined_path = work / "boot.img"
            combined_path.write_bytes(base + trailer)
            footer_args = [sys.executable, "-B", str(PACKAGING / "avbtool.py"), "add_hash_footer",
                           "--image", str(combined_path),
                           "--partition_size", str(PARTITION_SIZE), "--partition_name", "boot",
                           "--algorithm", "SHA256_RSA4096",
                           "--key", str(PACKAGING / "testkey_rsa4096.pem"),
                           "--rollback_index", "0", "--rollback_index_location", "0",
                           "--salt", kernel_sha]
            for prop in FOOTER_PROPS:
                footer_args += ["--prop", prop]
            commands.append({"tool": "avbtool", "argv": [str(a) for a in footer_args],
                             "purpose": "embedded footer vbmeta"})
            run_tool(footer_args)
            output = combined_path.read_bytes()

            if len(output) != PARTITION_SIZE:
                raise ValueError(f"Packaged size {len(output)} != {PARTITION_SIZE}")
            check_boot_header(output, len(kernel))
            if any(output[HEADER_SIZE:PAGE_SIZE]):
                raise ValueError("Header padding nonzero")
            kernel_end = PAGE_SIZE + len(kernel)
            if output[PAGE_SIZE:kernel_end] != kernel or any(output[kernel_end:base_size]):
                raise ValueError("Kernel/padding mismatch")
            cert_boot_size = len(cert_boot)
            cert_generic_size = len(cert_generic)
            cert1 = check_digest(output[base_size:base_size + cert_boot_size], output[:base_size], "boot")
            cert2 = check_digest(output[base_size + cert_boot_size:base_size + cert_boot_size + cert_generic_size],
                                 kernel, "generic_kernel")
            if cert1["total_bytes"] != cert_boot_size or cert2["total_bytes"] != cert_generic_size:
                raise ValueError("GKI certificate vbmeta size mismatch")
            if cert1["salt"].hex() != CERT_SALT or cert2["salt"].hex() != CERT_SALT:
                raise ValueError("GKI certificate salt mismatch")
            if any(output[base_size + cert_boot_size + cert_generic_size:base_size + TRAILER_BLOCK]):
                raise ValueError("Trailer block padding nonzero")
            combined_size = base_size + TRAILER_BLOCK
            footer = output[-64:]
            if footer[:4] != b"AVBf":
                raise ValueError("Missing AVB footer at partition end")
            footer_orig, footer_off, footer_size = struct.unpack_from(">QQQ", footer, 12)
            if (footer_orig, footer_off) != (combined_size, combined_size) or \
                    not (0 < footer_size <= PARTITION_SIZE - 64 - combined_size):
                raise ValueError("Footer offsets/sizes mismatch")
            vbmeta = check_digest(output[combined_size:combined_size + footer_size],
                                  output[:combined_size], "boot")
            if vbmeta["total_bytes"] != footer_size:
                raise ValueError("Footer vbmeta size mismatch")
            if vbmeta["salt"].hex() != kernel_sha:
                raise ValueError("Footer vbmeta salt is not the compressed-kernel SHA-256")
            if any(output[combined_size + footer_size:PARTITION_SIZE - 64]):
                raise ValueError("Partition padding after vbmeta nonzero")
            verify_args = [sys.executable, "-B", str(PACKAGING / "avbtool.py"), "verify_image",
                           "--image", str(combined_path)]
            commands.append({"tool": "avbtool", "argv": [str(a) for a in verify_args],
                             "purpose": "verify_image"})
            run_tool(verify_args)
            OUT_DIR.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(combined_path, OUT_DIR / "boot.img")
            record.update(
                status="success",
                kernel_release=release,
                kernel_lz4_bytes=len(kernel),
                kernel_lz4_sha256=kernel_sha,
                kernel_record_sha256=kernel_record["sha256"],
                boot_img_bytes=len(output),
                boot_img_sha256=sha256_bytes(output),
                layout={"base_unsigned_bytes": base_size,
                        "cert_boot_offset": base_size, "cert_boot_bytes": cert_boot_size,
                        "cert_generic_offset": base_size + cert_boot_size,
                        "cert_generic_bytes": cert_generic_size,
                        "trailer_block_bytes": TRAILER_BLOCK,
                        "combined_before_footer_bytes": combined_size,
                        "footer_vbmeta_offset": combined_size,
                        "footer_vbmeta_bytes": footer_size,
                        "footer_offset": PARTITION_SIZE - 64,
                        "partition_bytes": PARTITION_SIZE},
                signing_key="AOSP testkey_rsa4096 (public)",
                signing_key_pubkey_sha1=TESTKEY_PUBKEY_SHA1,
                commands=commands,
                limitations=[
                    "Embedded AVB is signed with the public AOSP testkey, not Xiaomi stock private keys; bootloader trust depends on device verification state.",
                    "Kernel-only boot.img for the stock 64 MiB boot partition layout; no modules are packed (BSP phase is separate).",
                    "No standalone vbmeta/vbmeta_system/vbmeta_vendor partition was created or touched; no DTB/DTBO was generated or replaced; no device operations.",
                    "Packaging verification is not proof of bootloader acceptance, module compatibility, or Android boot.",
                ],
            )
    except Exception as error:
        record.update(status="failed", error=str(error))
        raise
    finally:
        record["finished_at"] = now()
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        write_json(EVIDENCE / "package-boot.json", record)
        write_json(EVIDENCE / "packaging.json", record)
    print(json.dumps({"status": record["status"], "boot_img_sha256": record.get("boot_img_sha256"),
                      "boot_img_bytes": record.get("boot_img_bytes"),
                      "kernel_release": record.get("kernel_release")}, indent=2))


if __name__ == "__main__":
    main()
