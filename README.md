# MiCode klee kernel baseline

Manifest dan CI untuk mencoba kompilasi source resmi MiCode POCO X8 Pro /
REDMI Turbo 5 (`klee`), Linux **6.6.89**, publikasi `bsp-klee-w-oss`.
Kernel serta Kleaf tidak diberi patch. Build kernel hanya boleh di
**GitHub Actions**, bukan di host lokal.

**Scope: baseline kompilasi common kernel, tanpa packaging.** User mengizinkan
`drivers/of/empty_root.dtb` internal beserta intermediate-nya dibuat dan
ditanam ke kernel saat kompilasi. Ini bukan izin mengganti DTB perangkat
klee, membuat image flashable, atau menulis partisi HP. Policy gate tetap
memeriksa pengecualian sempit tersebut sebelum install/sync/build.
Tidak ada sakelar input/environment untuk memperluas izin.

## Batas keselamatan

- Jangan mengubah, membuat, repack, sign, atau flash DTBO, DTB, vbmeta,
  vbmeta_system, atau vbmeta_vendor. Satu-satunya pengecualian adalah
  intermediate internal `drivers/of/empty_root.dtb` dari source ter-pin
  yang tidak diubah. Tidak diekspor sebagai file terpisah. Salinan yang ada
  dan DTB perangkat embedded dipertahankan.
- Tidak ada operasi perangkat, distribution target, packaging image,
  release, tag, atau perubahan proyek 6.18.
- Kandidat alur tetap common GKI saja. Ini bukan resep customer BSP atau
  image flashable. **Tidak menghasilkan `boot.img`** atau image partisi lain.
- Lulus compile tidak membuktikan ABI/checker, recovery, Android boot, atau
  fungsi periferal. Publikasi 6.6.89 ini bukan kernel custom 6.6.162 yang
  pernah diuji di proyek lama.

## Input yang dipin

| Input | Revisi |
| --- | --- |
| MiCode kernel di `common/` | `3acf9f2b0ad065630791260b417281e9e8757ef3` |
| MiCode Kleaf di `build/kernel/` | `8cf0a41edf0ce0ebd4ed448b9da79950af80ded1` |
| Manifest AOSP historis | `a86196a973aa5a0df468b009b23c5101b146e195` |
| Superproject AOSP pengikat | `2577d01bcbd9415a58c67557c528d54b9b513cfb` |
| Clang r510928 / 18.0.0 | `7061673283909f372f4938e45149d23bd10cbd40` |
| Kernel build tools / Bazel 7.1.1 | `b46264b70e3cdf70d08c9ae2df6ea3002b242ebc` |

[`ci/inputs.lock.json`](ci/inputs.lock.json) memuat 36 project AOSP lengkap
dari gitlink superproject. Manifest CI memilih 29 project: dua diganti dengan
publikasi MiCode di atas dan tujuh di luar scope dikecualikan dengan alasan
eksplisit. Revisi branch bergerak tidak dipakai saat sync. Kelengkapan
dependensi dan kapasitas runner belum dibuktikan oleh eksekusi CI.

Referensi arsitektur build:
[`ramabondanp/x6871-kernel-manifest@6e25c11`](https://github.com/ramabondanp/x6871-kernel-manifest/tree/6e25c11cf6f47e8a3209b3394e1fdfecabfcda62).
Patch X6871, daftar modul, single-boot loader, dan resep flash-nya tidak disalin.

## Kandidat tahapan CI

1. Tes helper dan validasi manifest/lock.
2. Policy gate memverifikasi `ci/build-policy.json`, target/goals, export
   allowlist, dan input immutable. Policy hilang/berubah berarti berhenti.
3. Repo ter-pin dan ber-hash, sync source immutable, resolved-manifest gate,
   pemeriksaan HEAD/clean state, symlink, toolchain, disk/RAM.
4. Package loading serta pemeriksaan hubungan kernel/config/environment dan
   make goals.
5. Konfigurasi `//common:kernel_aarch64_config`.
6. Kompilasi `//common:kernel_aarch64`, `--jobs=2 --make_jobs=2`, tanpa
   mengubah defconfig atau menonaktifkan pemeriksaan KMI target.
7. Export delapan file kernel yang diizinkan, config, hash, dan provenance.
   Tidak menyalin seluruh output tree atau archive yang mungkin berisi key.

Trigger hanya `workflow_dispatch`, runner standard `ubuntu-24.04`, permission
`contents: read`, action SHA dipin, hasil hanya artifact. Build dingin tanpa
cache; tidak ada host cleanup otomatis atau fallback runner berbayar.
Resource snapshots bukan pengukuran peak RAM.

## Varian 6.6.162 (`micode-66162.yml`)

Workflow terpisah `micode-66162.yml` mengompilasi kernel common
**6.6.162** dari `xiaomi-klee-devs/android_kernel` pin
`f5845d072d5a768fe2ce9a9c68d07add8ced5507` (identitas stock klee
OS3.0.304) memakai manifest `micode-66162.xml`, lock
`ci/inputs-66162.lock.json`, dan policy
`ci/build-policy-66162.json` (`MICODE_VARIANT=66162` pada
`ci/stock_ci.py`). Kleaf yang dipakai adalah pin MiCode yang sama
dengan baseline 6.6.89 pada percobaan pertama; bila loading gagal,
pin Kleaf adalah hal pertama yang direvisi. Setelah export berhasil,
workflow memaketkan satu `boot.img` kernel-only (header v4, AVB
tertanam testkey di dalam image) memakai `ci/package_boot.py` dan
aset terpin di `ci/packaging/`. Tidak ada partisi vbmeta standalone
dan tidak ada DTB/DTBO yang dibuat atau diubah. Image ini belum
membuktikan Android boot; modul BSP adalah milestone terpisah.

## Pemeriksaan lokal yang aman

Perintah ini hanya menguji helper dengan fixture/mock; tidak menjalankan
toolchain, Repo, atau kompilasi kernel:

```text
python -m unittest discover -s ci -p 'test_*.py' -v
python ci/stock_ci.py validate
```

Lihat [catatan provenance dan blocker](docs/baseline.md) serta
[run GitHub Actions](https://github.com/KazeTheLight/klee-micode-kernel/actions/workflows/micode-common.yml).
Status tiap run harus dibaca terpisah; tidak ada klaim boot dari repository ini.
