# Vendored PicoRV32

| | |
| --- | --- |
| Source | https://github.com/YosysHQ/picorv32 |
| Commit | `ef203c2b0a3fb793280f5114941416c425c5b461` (2026-09-07) |
| File | `picorv32.v`, copied unchanged to `rtl/picorv32.v` |
| SHA-256 | `0836050971b3c6cdd28ac3b1e5719a67fb645161912bef1e472e63995ceb0622` |
| Licence | ISC; the notice is kept in the file header. |

Bugs are never edited into `rtl/picorv32.v`: they live in `patches/` and are
applied to a copy at run time. `tests/track_c/test_picorv32.py` checks the hash.
