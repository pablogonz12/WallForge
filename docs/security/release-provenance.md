# Release artifact provenance and pacman signing

The GitHub Actions Arch repo release job builds packages from the exact
release tag and now creates a **keyless Sigstore provenance attestation**
for each .pkg.tar.zst. Attestations are tied to the GitHub Actions workflow
identity and the SHA-256 digest of the actual package bytes. The attestation
action is pinned to a fixed Git commit; the job gets only the extra OIDC
and attestation permissions it needs.

The published Arch directory also has wallforge-packages.sha256, containing
hashes of packages remaining after pruning old versions. This file detects
transfer errors but is **not authenticated** on its own.

## Verify a downloaded package

Download a package from the published Arch repository and verify its signed
provenance using a recent GitHub CLI:

    gh attestation verify wallforge-<VERSION>-x86_64.pkg.tar.zst --repo pablogonz12/WallForge

This binds the downloaded file's digest to the producing GitHub workflow.
Changing publisher workflows or compromise of its maintainer account remain
trust risks. An ordinary checksum is not independent authentication.

## Pacman signing still requires a maintained key

**Sigstore GitHub provenance is not a pacman package signature.** The current
pacman configuration uses SigLevel = Optional. Never change it to Required
until the maintainer has set up a long-lived dedicated PGP signing key,
published and verified the key fingerprint out-of-band, configured detached
package and repo database signatures, and tested pacman trust import and
upgrade. The workflow does not fabricate an ephemeral release key.

This remaining work is tracked in #31. These workflow changes apply to
future releases, and no signed provenance has yet been produced by a real
WallForge release. Verify the exact published package when the next release
is prepared.
