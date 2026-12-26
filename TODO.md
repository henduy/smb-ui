# Security Hardening TODO

Action items from the security code review of `smb-ui`. All items completed.

## P0 — High severity (local privilege escalation)

- [x] **SEC-01: Remove or harden the `libgthread` compatibility re-exec** (`smb-ui.py`)
  - Uses a fresh `mkdtemp` 0700 directory owned by the current UID inside a verified private runtime base (`XDG_RUNTIME_DIR` / `/run/user/<uid>` / `/run`); never `/tmp`, never a reused or predictable path.
  - Opens the directory with `O_NOFOLLOW | O_DIRECTORY` and creates the alias with `dir_fd`-relative `os.symlink`, avoiding path-based races; no `chmod` on unverified paths.
  - Verified: pre-creating `/tmp/smb-ui-gthread-0` cannot influence root's library search path; `_safe_runtime_base()` rejects `/tmp`.
- [x] **SEC-02: Use absolute paths for `sudo` and `env`** (`smb-ui.py`)
  - `_trusted_bin()` resolves only root-owned, non-group/world-writable regular files in `/usr/bin` or `/bin`; a trojan `sudo`/`env` in `PATH` is ignored.
  - `sudo` errors during resolution are caught and reported cleanly.

## P1 — Medium severity (config integrity / trust boundary)

- [x] **SEC-03: Validate all config keys and values** (`smb-ui.py`)
  - `_validate_option_pair()` rejects `\r`, `\n`, `\0`, `=`, `:`, `[`, `]` and surrounding whitespace in keys, and `\r`, `\n`, `\0` in values (also applied in `rename_section`).
  - `ShareDialog._validate_fields()` enforces share name characters, absolute paths, control-char-free text fields, and 3–4 digit octal masks.
  - Verified by unit tests: `\n`, `\r`, `\0` injection payloads rejected.
- [x] **SEC-04: Show an effective-change diff before saving** (`smb-ui.py`)
  - `_config_diff()` compares the on-disk config with the in-memory config, lists added/removed/changed options, and highlights changes to security-relevant options; saving requires explicit confirmation (and is a no-op if unchanged).
- [x] **SEC-05: Reduce trust in the root GUI's desktop environment** (`smb-ui.py`)
  - `_is_valid_session_env()` validates `DISPLAY`, `XAUTHORITY` (owner + 0600), `XDG_RUNTIME_DIR` (owner + 0700), `DBUS_SESSION_BUS_ADDRESS` (`unix:` only), `WAYLAND_DISPLAY`, `QT_QPA_PLATFORM` (whitelist), `XDG_SESSION_TYPE`, and locale keys before forwarding them to root.
  - `HOME`, `USER`, `LOGNAME` are no longer copied from ancestor processes.

## P2 — Low severity / defense in depth

- [x] **SEC-06: Harden backup creation** (`smb-ui.py`)
  - Backups use `mkstemp` (random name, `0600`, `O_EXCL`) in `/var/backups/smb-ui` (`0700`, root-owned) with `O_NOFOLLOW` on the source; `save()` rejects a symlinked `smb.conf`.
- [x] **SEC-07: Pin and verify installation dependencies** (`install.sh`, `uninstall.sh`, `requirements.txt`, `.github/workflows/ci.yml`)
  - `requirements.txt` pins PySide6 6.8.2.1 and all transitive packages with wheel SHA-256 hashes; installer uses `--require-hashes --only-binary=:all: --no-cache-dir` and no longer upgrades pip as root.
  - Installer/uninstaller resolve absolute physical script paths, reject symlinks, verify checkout and system directories are not writable by others, and replace the launcher atomically via `mv -f -T`.
  - GitHub Actions pinned to commit SHAs.
- [x] **SEC-08: Document Samba syntax limitations** (`README.md`)
  - Documents `configparser` limitations (`include`, `%` macros, inline comments), private backup location/permissions, plaintext values, and X11 GUI-as-root risk.
- [x] **SEC-09: Add `fsync` before atomic replace** (`smb-ui.py`)
  - `fsync` on the temp config file, the backup, and the parent directory after `os.replace`.

## Verification

- [x] Added `tests/test_security.py` (14 stdlib `unittest` cases) covering option/dialog validation, diff generation, session-env validation, runtime base safety, backup permissions, and symlink rejection.
- [x] Added `tests/test_functional.py` (6 cases) verifying startup helpers (`_ensure_libgthread_alias` compat dir/symlink/`LD_LIBRARY_PATH`/cleanup), section/option loading, add/edit/remove option, share wizard add/rename/delete, validated save + backup, and cancelled save.
- [x] CI runs `python -m py_compile smb-ui.py`, `bash -n install.sh uninstall.sh`, pinned dependency install, and `python -m unittest discover -s tests -v`.
- [x] Ran all tests, syntax checks, and an end-to-end save (with a stubbed `testparm`) locally.
- [ ] Re-run the security review against the patched tree (recommended follow-up).
