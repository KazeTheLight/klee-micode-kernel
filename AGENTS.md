# MiCode klee baseline

- Build kernels only on GitHub Actions, never on the local host.
- Keep MiCode kernel and build sources at their locked revisions, unpatched.
- Never modify, generate, repack, sign, or flash DTBO, DTB, or vbmeta
  artifacts/partitions, including vbmeta_system and vbmeta_vendor. Preserve
  existing copies and embedded device DTB data. The user explicitly permits
  only the unmodified internal `drivers/of/empty_root.dtb` and its build
  intermediates to be generated and linked into the kernel on GitHub Actions.
  Do not export it separately, replace the device DTB, or write any partition.
- Build only the common configuration and kernel targets. No distribution,
  image-packaging, device operations, releases, or tags. Export files through
  an explicit allowlist, not an output-directory wildcard.
- Keep GKI compilation, customer BSP/modules, ABI/checker verification,
  packaging, recovery, Android boot, and peripherals as separate milestones.
- Keep provenance and limitations in docs and CI diagnostics. Do not store
  credentials, private headers, or credential-expanded Git configuration.
