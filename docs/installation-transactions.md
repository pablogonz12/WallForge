# Source installation transactions

The source installer and in-app updater share `wallforge/deploy.py`, a standard-library-only implementation.
This is an **on-disk installation transaction**, not an atomic restart of the desktop session.

## What activation guarantees

The installer copies distributable source into a private sibling directory. It does not copy `.git`, build caches,
bytecode, or the previous renderer into that candidate. It fingerprints the source, builds with `cargo build
--release --locked` in a separate build directory, and copies only the successful executable into the candidate.
A missing compiler, failed build, failed Python import, invalid renderer probe or incomplete installation prevents
activation. A source build never silently keeps an unrelated old binary.

Before activation it verifies source and executable checksums, compiles Python source in memory, imports the light
non-GUI modules in a subprocess with isolated configuration directories, and generates and checks an asset-free
scene. This detects missing dynamic libraries as well as basic renderer failures. It is not a full graphics, GTK
or real-wallpaper acceptance test.

The complete candidate is synchronized to disk. A per-prefix advisory file lock serializes cooperating installers
and rollback commands. The installer writes and synchronizes a recovery journal, then uses Linux `renameat2` with
`RENAME_EXCHANGE` to exchange two existing directories in a single filesystem operation. A fresh install uses
`RENAME_NOREPLACE`, so it cannot overwrite a newly appeared destination. Unsupported filesystems fail closed; there
is no two-rename fallback with a missing-prefix interval.

After the exchange, the active directory is validated again and the journal is committed. On a caught failure the
old directory is exchanged back. The previous installation remains in a sibling `wallforge.backup-*` directory,
with its original directory identity, Git history, tracked modifications, untracked files and ignored files. No
backup pruning is automatic. The private sibling contains a candidate before activation and the old installation
afterward; the journal, not its name alone, identifies which state applies.

The filesystem rename boundary does not provide a snapshot across independent file lookups by already-running
processes. Existing applications and renderers must be restarted or reloaded to adopt the new pair. They are not
silently killed by the installer.

## Metadata and update checks

`.wallforge-install.json` records the canonical prefix, installation ID, source file fingerprints, source revision
when known, renderer source fingerprint, executable SHA-256, and whether the renderer was built, reused or
explicitly omitted. Generated `_build.py` retains revision information for readers using the existing package
metadata convention. These local records are provenance and consistency checks, not cryptographic signatures or
protection against an attacker who can rewrite the installation and its manifest.

Git identity is compared against actual staged file content, not just `git status`. Edits hidden by Git index flags
therefore cannot acquire a false clean-commit identity. Dirty or non-Git snapshots retain their content hashes and
are explicitly reported without an exact revision. `wallforge --doctor` reports the managed installation identity
and warns about missing metadata, source edits and missing or modified renderer binaries.

The in-app updater clones upstream separately, checks ancestry and rejects development branches, local edits,
unknown revisions and divergent history. A snapshot guard detects cooperating updates or source edits made while
the candidate builds. Explicit CLI installation can replace local work, but retains the complete original tree.
An unknown installed revision is never reported as up to date. Managed installations do not rebuild themselves
in place or automatically fall back to a separate system renderer.

## Options

```sh
./install.sh                         # build and activate from the current source
./install.sh --from-git              # fetch main elsewhere, leaving this checkout alone
./install.sh --no-build              # verified reuse only, not a generic build bypass
./install.sh --web-only              # deliberately omit the native renderer
./install.sh --no-desktop            # skip post-commit desktop integration
./install.sh --prefix /path/to/install
./install.sh --rollback /path/to/wallforge.backup-...
./install.sh --recover
```

`WALLFORGE_PREFIX` selects the install directory. `WALLFORGE_REPO` and `WALLFORGE_REF` select the source for
`--from-git` and `update.sh`; defaults are the canonical WallForge repository and `main`. Downloaded source must
contain the staged deployment helper. The update wrapper refuses older, in-place installers rather than silently
losing the safety contract. Source payload symlinks are currently rejected explicitly.

`--no-build` requires an existing manifest, an unchanged executable checksum and identical old/candidate renderer
source fingerprints. It permits Python-only updates without rebuilding, but rejects changed Rust sources and
unattested legacy binaries. `--web-only` is explicit and is preserved by subsequent in-app updates.

## Recovery and rollback

The journal is a sibling named `.wallforge.install-transaction.json` for a prefix named `wallforge`. It records both
directory identities. After an interrupted activation, `--recover`, or the next install under the same lock,
restores the previous state when the journal is still prepared. It distinguishes a crash before the exchange from
a crash afterward by directory identities. Unrecognized paths, identities or journal data fail closed for inspection.
Recovery and rollback do not delete either tree. A rollback exchanges the validated retained installation back and
keeps the replaced installation at the backup path, allowing a subsequent reverse operation.

Files and directories are synchronized before committing. Tests exercise process termination and injected write,
rename and validation failures; they do **not** simulate a physical power loss or establish behavior for every
filesystem, storage device, network mount or system crash. A SIGKILL during a compiler build may leave a private
candidate/build directory and compiler children; it cannot have activated an unvalidated installation. Inspect such
leftovers before deleting them.

## Desktop integration and running sessions

Launcher, menu entry, icons and GNOME extension integration are a separate, post-commit phase. Individual files are
replaced atomically. Existing GNOME extension entries are retained when replaced. A desktop integration failure
returns exit status **3**, explicitly reporting that the complete installation is already activated. It is not
reported as a build failure or silently rolled back after external files may have changed. Ordinary pre-activation
or rollback failures return **1**.

Neither installation nor rollback changes wallpaper settings or automatically restarts services, applications or
renderers. Restart the app and session daemon before using `wallforge --reload` to replace existing renderer
processes. Migration from an externally launched daemon to systemd ownership is a separate rollout step, not a
side effect of a source build. The installer does not claim one atomic transaction across session processes,
wallpapers, desktop files and the installation directory.
