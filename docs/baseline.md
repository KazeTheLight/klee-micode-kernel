# Provenance dan blocker baseline

## Observasi source

- Publikasi kernel MiCode `3acf9f2b0ad065630791260b417281e9e8757ef3`
  mendeklarasikan 6.6.89, `CLANG_VERSION=r510928`,
  `BRANCH=android15-6.6`, dan `KMI_GENERATION=8`.
- Kleaf MiCode `8cf0a41edf0ce0ebd4ed448b9da79950af80ded1`
  menyediakan plain WORKSPACE dengan package default `common`. Karena kernel
  berisi referensi absolut `//common:`, layout common-only tidak dicampur
  dengan layout MGK `kernel-6.6`.
- Manifest AOSP `a86196a973aa5a0df468b009b23c5101b146e195`
  terikat `.supermanifest` pada superproject
  `2577d01bcbd9415a58c67557c528d54b9b513cfb`. Seluruh 36 project
  dipetakan ke gitlink immutable; 29 dipilih untuk kandidat CI ini.
- Ini scaffold historis yang cocok pada antarmuka yang diperiksa, bukan
  bukti bahwa Xiaomi memakai revisi infrastruktur tersebut di pabrik.

## Pengecualian DTB internal yang disetujui

User melarang menyentuh DTBO, DTB, dan vbmeta. Pada awal persiapan aturan ini
menahan build karena rantai source berikut:

1. [`arch/arm64/Kconfig:247-248`](https://github.com/MiCode/Xiaomi_Kernel_OpenSource/blob/3acf9f2b0ad065630791260b417281e9e8757ef3/arch/arm64/Kconfig#L247-L248)
   memilih `OF` dan `OF_EARLY_FLATTREE`.
2. [`drivers/of/Kconfig:55-58`](https://github.com/MiCode/Xiaomi_Kernel_OpenSource/blob/3acf9f2b0ad065630791260b417281e9e8757ef3/drivers/of/Kconfig#L55-L58)
   memilih `OF_FLATTREE`.
3. [`drivers/of/Makefile:5`](https://github.com/MiCode/Xiaomi_Kernel_OpenSource/blob/3acf9f2b0ad065630791260b417281e9e8757ef3/drivers/of/Makefile#L5)
   membangun `empty_root.dtb.o`.
4. [`scripts/Makefile.lib:397-398`](https://github.com/MiCode/Xiaomi_Kernel_OpenSource/blob/3acf9f2b0ad065630791260b417281e9e8757ef3/scripts/Makefile.lib#L397-L398)
   dan [:434-435](https://github.com/MiCode/Xiaomi_Kernel_OpenSource/blob/3acf9f2b0ad065630791260b417281e9e8757ef3/scripts/Makefile.lib#L434-L435)
   membentuk `.dtb.S` dari `.dtb`, lalu `.dtb` dari `.dts`.

`empty_root.dtb` adalah tree kosong internal, bukan image/partisi DTB klee.
Menghindari goal `dtbs`, target dist, dan export DTB tidak menghilangkan
dependency ini. Pemeriksaan output Bazel tidak mencakup seluruh intermediate
Make. Tidak ada patch untuk menghapus dependency.

Setelah penjelasan, pada 12 Desember 2026 user mengizinkan pembuatan dan
linking **hanya `drivers/of/empty_root.dtb` internal beserta intermediate-nya**
di kompilasi GitHub Actions. Isi source-nya hanya node akar kosong. Di
[`drivers/of/fdt.c:1383-1401`](https://github.com/MiCode/Xiaomi_Kernel_OpenSource/blob/3acf9f2b0ad065630791260b417281e9e8757ef3/drivers/of/fdt.c#L1383-L1401),
tree ini menjadi fallback saat tidak ada `initial_boot_params`, bukan
pengganti DTB perangkat yang diberikan bootloader.

Izin ini tidak mencakup export DTB terpisah, penggantian DTB klee, DTBO,
vbmeta semua varian, packaging, atau operasi/penulisan partisi perangkat.
Policy gate tidak dihapus: `ci/build-policy.json` harus cocok dengan scope
yang disetujui, termasuk target/goals, export allowlist, dan input source
ter-pin. Tidak ada flag/environment untuk memperluasnya. Pengecualian tidak
berlaku pada deklarasi output Bazel atau export: `.dtb`, `.dtb.S`, dan
`.dtb.o` tetap ditolak sebagai file terpisah.

Output kandidat CI hanya delapan file kernel allowlisted beserta config,
hash, dan provenance. **Bukan `boot.img` atau image siap flash.** Kernel dan
Kleaf tetap pada pin semula, tanpa patch. Build belum dijalankan.

## Review sebelum publish

Dua reviewer paralel dan satu synthesizer memeriksa kandidat awal tanpa edit
atau build. Selain konflik DTB, mereka menemukan:

- Linkfile comparison peka terhadap urutan project yang diserialisasi Repo.
  Sekarang comparison dikanonisasi dan duplicate/conflicting destination
  ditolak; hash byte manifest input tetap diperiksa.
- `make_goals` dibaca dari rule yang salah. Sekarang graph gate memeriksa
  kernel -> config -> environment dan goal pada `kernel_aarch64_env`.
- Diagnostics bergantung pada input valid dan workspace yang sudah disiapkan.
  Sekarang dispatch diagnostics terpisah dari validasi input dan root default
  tetap di bawah `RUNNER_TEMP`.
- Summary tidak menampilkan kegagalan gate semantic. Sekarang operasi
  `preflight` dan `query` dilaporkan terpisah dari subprocess package loading.

Regresi diperiksa menggunakan fixture/mock lokal. Tidak ada klaim bahwa
query Bazel atau serializer Repo sudah dieksekusi.

Review kedua setelah izin internal-only tidak menemukan perluasan scope,
tetapi meminta perbaikan fixture environment, guard direct helper,
comparison tipe policy, dan pencatatan input failure awal. Perbaikan sesi
utama menambahkan shared execution-context/path guard pada operational
entrypoints, policy comparison yang membedakan bool/integer/float,
isolasi environment fixture, dan failure record sebelum validasi input
operasional. Diagnostics tetap dapat berjalan saat lock tidak valid.

Revisi perbaikan lulus **36 helper test di Windows dan 36 di WSL Linux**
dengan fixture/mock, termasuk environment runner yang disimulasikan dan
inherited KERNEL_ROOT yang sengaja konflik. Follow-up source review oleh
synthesizer yang sama mengonfirmasi keempat temuan terselesaikan dalam
scope yang dibaca. Ini bukan kernel build lokal atau GitHub Actions.
Repo belum memiliki commit/push/dispatch pada saat review tersebut.

## Tahap BSP yang belum tersedia

Publikasi resmi yang dicatat tetapi **tidak di-sync/build** di CI common:

| Komponen | Revisi |
| --- | --- |
| `MiCode/MTK_kernel_device_modules` | `b9d51e845272ec001a1312a89881bf88c660ea95` |
| `MiCode/MTK_kernel_modules` | `b47da254f182b851fdac31b81fc039fa37303d2a` |

Kandidat MGK 6.6 asli:
`MotorolaMobilityLLC/kernel-build-bazel_mgk_rules@8e0e71d7b08993d0590f90265fc2d2473e369b98`.
Antarmuka `define_mgk` cocok dengan pemanggilan device yang diperiksa, tetapi
ini bukan bukti revisi factory Xiaomi dan tidak termasuk manifest common.

Blocker BSP/checker:

- Sepuluh label `//vendor/xiaomi/proprietary/...` belum dipetakan ke publikasi
  resmi exact-revision yang dibutuhkan.
- Urutan release `DEFCONFIG_OVERLAYS` belum otoritatif. Keberadaan
  `klee.config` / `klee_stability.config` bukan bukti config produksi.
- Referensi checker
  `../vendor/aosp_gki/kernel-6.6/aarch64/vmlinux-userdebug` belum memiliki
  provenance dan hash immutable. Jangan menggantinya dengan kernel baru
  atau mengklaim checker lolos.
- `external/bazelbuild-rules_rust` dideklarasikan MiCode tetapi tidak ada
  di superproject pilihan. Kebutuhan target/transitive compatibility belum
  teruji. Kandidat historis `1520b49835be9122c2424231357d4db80069cc38`
  tidak ditambahkan secara spekulatif.

## Batas verifikasi

Belum ada Repo init/sync, package loading, konfigurasi, compile, dist,
customer modules, checker, packaging, atau operasi perangkat dari CI ini.
Tidak ada tag/release. Tidak ada perubahan pada eksperimen 6.18.
Laporan user tentang recovery/touchscreen referensi 6.18 tidak dialihkan
menjadi klaim keberhasilan baseline MiCode 6.6.89.

## Publikasi dan run pertama

Pada 12 Desember 2026 user mengizinkan initial commit, push `main` di repo
khusus ini, lalu satu workflow manual pada standard Ubuntu runner. Identitas
commit dan Signed-off-by noreply disetujui eksplisit. Izin ini tidak
mengubah source pins, export allowlist, atau batas packaging/perangkat.
Hasil eksekusi dicatat per-run di Actions; daftar keterbatasan di atas
merekam kondisi sebelum run pertama, bukan klaim hasil build setelahnya.
