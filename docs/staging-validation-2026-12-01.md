# Staged installation validation: 1 December 2026

## Scope and commits

Follow-up to the original reliability repair batch, on local branch `fix/reliability-20261201`.

- `acd33dc33129977a1be25334e4009cdabb94d56f`: staged builds, installation metadata, atomic activation, recovery,
  rollback, managed updater integration, tests and installation documentation.
- `7d71b8ff41054c553b973638b3d05ef720e7f709`: fail-closed handling of damaged metadata and unsafe source revisions,
  plus failure regressions. This is the exact implementation commit used for final real-build acceptance.

The live installation was not replaced. No host daemon, renderer or wallpaper was restarted by this work, and no
branch or pull request was published. This implements the on-disk staging and app/renderer pairing portion of the
original audit's update blocker. It does not complete a coordinated live-session rollout.

## Implemented behavior

All source installation entry points use the shared deployment module. Source is staged away from the active
installation, the renderer is built with the lockfile, and both are validated before activation. Existing
installations are exchanged atomically with the candidate and retained completely as backups. Directory identities
and a synchronized journal allow interrupted activation to be recovered without guessing which tree is active.

Managed metadata records actual source fingerprints and executable checksums. Source revision identification checks
staged bytes against Git objects, including edits hidden by index flags. Unknown identities are reported honestly.
`--no-build` requires an attested binary and matching renderer source; `--web-only` is explicit and does not trigger
an automatic native build later. Invalid managed metadata never silently becomes an unchecked legacy installation.

The application updater downloads source separately, verifies ancestry, refuses modified or divergent code and
development branches, and uses the same candidate installation path. It no longer performs a live Git pull followed
by a best-effort renderer build. It also rejects source edits made while a candidate is being prepared.

Running sessions are deliberately not restarted by the installer. Desktop integration is a separate post-commit
phase, with an explicit exit status when the complete installation was activated but desktop integration failed.
See [installation transactions](installation-transactions.md) for options, guarantees and limitations.

## Validation results

| Check | Observed result |
| --- | --- |
| Complete host Python suite | 266 passed, up from 219 before this follow-up; no skips reported |
| Ruff 0.17.6 | Passed |
| Python compilation, shell syntax and whitespace checks | Passed |
| Real native build through the deployment module | Passed in the disposable container |
| Source and executable identity | Exact implementation Git revision and renderer SHA-256 matched recorded metadata |
| Real rollback and roll-forward | Passed, preserving both complete installations and binary local-file contents |
| Reuse of the real native renderer | Passed with matching source and executable fingerprints |
| Real Cargo failure | Invalid Cargo input rejected; active installation identity, source, metadata and executable unchanged |
| Changed renderer source with `--no-build` | Rejected; active installation unchanged |
| Generated-scene visual comparison | 0 differing pixels out of 57,600, maximum channel delta 0 |
| Bloom, orientation and screenshot alpha checks | Passed |

The Python tests additionally cover pre-activation syntax/import/probe failures; failure after activation;
unsupported atomic-exchange operations; failure while committing the journal; SIGKILL immediately after the swap
followed by recovery; recovery path conflicts; serialization against a competing installer; retained Git history,
stashes and untracked/ignored files; source revision checks; manifest corruption; explicit web-only mode; and
complete old/new pairs observed through directory-pinned concurrent reads.

The acceptance container had no host display, audio, GPU device or wallpaper-library mounts, and networking was
disabled. The source checkout and existing Cargo registry were mounted read-only. The image initially lacked Git,
which correctly produced an unknown source identity in the first run. Git and its required compression library
were then copied into the disposable container only, and final acceptance verified the exact committed identity.
The container has been removed. No host package installation was needed.

This follow-up did not change Rust source. The real build and visual checks validate the new deployment path with
the existing renderer. This report does not claim that the Rust unit suite was rerun during this follow-up.

## Evidence retained locally

Directory:

`/home/pgm1207/.local/state/wallforge/staging-20261201/`

Includes the complete Python log, lint/static-check logs, acceptance script and log, acceptance JSON, installed
manifest, tested native executable, golden capture, validation summary, source patch and Git bundle.

Final tested renderer SHA-256:

`97cc98b315e3aaa4edea47849dbfb66691cca2b04e341bdec2dedfab17e2b91f`

Renderer source fingerprint:

`b0b29661a99d69ac04ea9f1e010f618525cb3ba61be0a96f3cf91e812ce7bc9f`

The host's installed checkout remains at `b78e89080c740ac7ff43d7615e6d46fffda25030`. Its two original modified
files retain their original blob hashes. GitHub `main` was rechecked at
`7a058efe7aa9fc280e7bf3ae86b8ce91887def3b` after validation.

## Outstanding work

Unified capability reporting, independent review, and controlled live-session migration/acceptance remain. No
interactive GTK acceptance, physical GPU test, power-loss simulation or live monitor toggle was performed. The
on-disk exchange is not an atomic transaction across running applications, services, wallpapers and desktop files.
Scene-sound enablement remains with the separate draft PR and was not changed here.
