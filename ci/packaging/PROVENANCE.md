# Pinned packaging tools

Vendored public AOSP sources used only for the single-boot.img packaging
step. Hashes are enforced by `ci/package_boot.py` and its tests.

| File | Source revision | SHA-256 |
| --- | --- | --- |
| `mkbootimg.py` | `system/tools/mkbootimg@d2bb0af5ba6d3198a3e99529c97eda1be0b5a093` | `37d84b3d162e0bc62e36c1f4e1c63c85ea0caa9f29be023eb2f8efe006ad948c` |
| `gki/generate_gki_certificate.py` | same tree (import dependency of mkbootimg) | `1bb1feec68a13da18d581aa2c631798f86f6bc10b55d587b2dd31446a0f8a203` |
| `avbtool.py` | `external/avb@761178607206f4cb2af79ed9eec52d8cbd814adb` | `e5a664a38db623da00f080219bc0ee60a640a9dc4a872803616fae4938ac749b` |
| `testkey_rsa4096.pem` | AOSP public testkey (same AVB tree) | `6a224754880a57ab9cbd308267cd157d94cf05a1c8cb851aec4090e045d24121` |

License: Apache-2.0 (see file headers). The testkey is the well-known
public AOSP test key; embedded boot AVB signed with it is not Xiaomi
stock signing. No standalone vbmeta partition is produced by these tools
in this workflow; only AVB metadata embedded inside `boot.img`.
