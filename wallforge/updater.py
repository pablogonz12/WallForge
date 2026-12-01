"""Check revisions and deploy validated app/renderer pairs without mutating a live checkout."""
from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import deploy

REPO = "https://github.com/pablogonz12/WallForge"
ROOT = Path(__file__).resolve().parent.parent


def _git(*args, cwd=None, timeout=25) -> str:
    return deploy._run(["git", *args], cwd=ROOT if cwd is None else cwd, timeout=timeout).strip()


def kind() -> str:
    """Managed source installation, legacy Git checkout, system package, or unknown."""
    record = deploy.metadata(ROOT)
    if record:
        return "managed" if record.get("prefix") == str(ROOT) else "other"
    if deploy.has_manifest(ROOT):
        return "other"  # damaged managed metadata must not fall back to an in-place Git update
    if (ROOT / ".git").exists():
        return "git"
    return "package" if any(ROOT.is_relative_to(p) for p in (Path("/usr"), Path("/opt"))) else "other"


def current_commit() -> str | None:
    record = deploy.metadata(ROOT)
    if deploy.has_manifest(ROOT) and record is None:
        return None
    if record:
        try:
            if deploy.payload(ROOT) == record["files"]:
                return record["source"].get("commit")
        except (OSError, RuntimeError):
            pass
        return None
    if kind() == "git":
        try:
            return deploy._source_identity(ROOT, ROOT, deploy.payload(ROOT))["commit"]
        except (OSError, RuntimeError):
            return None
    try:
        # Package metadata is data, not arbitrary code to execute during an update check.
        module = ast.parse((ROOT / "wallforge/_build.py").read_text())
        for node in module.body:
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "COMMIT" for t in node.targets):
                value = ast.literal_eval(node.value)
                return value if isinstance(value, str) else None
    except (OSError, ValueError, SyntaxError):
        pass
    return None


def latest_commit() -> str:
    out = _git("ls-remote", REPO, "refs/heads/main", cwd="/")
    commit = out.split()[0] if out.split() else ""
    if not re.fullmatch(r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}", commit):
        raise RuntimeError("The remote did not return a valid main revision")
    return commit


def check() -> dict:
    """Unknown revisions remain unknown, never falsely reported as up to date."""
    latest, current = latest_commit(), current_commit()
    return {"available": current != latest if current else None, "kind": kind(), "current": current,
            "latest": latest, "reason": "" if current else "Installed revision is unknown or locally modified"}


def update() -> str:
    """Build outside the installation, verify ancestry, and activate a complete candidate."""
    install_kind = kind()
    if install_kind not in {"git", "managed"}:
        raise RuntimeError("Not an updatable source installation: use the installer or your package manager")
    # Authorize ancestry against exactly the installation snapshot that the
    # atomic installer later checks. The branch/HEAD is part of that snapshot.
    expected = deploy.installation_state(ROOT)
    current = current_commit()
    if not current:
        raise RuntimeError("Local changes or unknown revision; use the explicit installer, which retains a complete backup")
    if install_kind == "git" and expected.get("git_branch") != "main":
        raise RuntimeError("Development branch: automatic replacement is disabled; use the explicit installer")
    if deploy.installation_state(ROOT) != expected:
        raise RuntimeError("Installation changed during update eligibility checks")
    record = deploy.metadata(ROOT)
    mode = "web-only" if record and record["renderer"].get("mode") == "web-only" else "build"
    with tempfile.TemporaryDirectory(prefix="wallforge-update-") as tmp:
        source = Path(tmp) / "src"
        # Full history is intentional: a shallow clone cannot prove that a local
        # development commit is an ancestor of the requested upstream revision.
        _git("clone", "--quiet", "--single-branch", "--branch", "main", "--", REPO, str(source), cwd="/", timeout=180)
        latest = _git("rev-parse", "HEAD", cwd=source)
        if latest == current:
            return "already up to date"
        try:
            _git("merge-base", "--is-ancestor", current, latest, cwd=source)
        except RuntimeError as error:
            raise RuntimeError("Installed history is not an ancestor of upstream main; local work was not replaced") from error
        # install() rechecks the entire snapshot under its exclusive install lock.
        result = deploy.install(source, ROOT, mode=mode, expected=expected)
    return f"{latest[:12]}; restart required; backup: {result['backup']}"


def restart() -> None:
    """Replace this process with a fresh WallForge (same arguments)."""
    os.chdir(ROOT)  # the old working directory moved into the retained backup
    os.execv(sys.executable, [sys.executable, *sys.orig_argv[1:]])


BUILD_ERROR = ""  # last line of the renderer build's error output, for the UI


def ensure_render() -> bool:
    """Build in development checkouts only; managed releases are never repaired in place."""
    global BUILD_ERROR
    record = deploy.metadata(ROOT)
    if deploy.has_manifest(ROOT) and record is None:
        BUILD_ERROR = "Invalid installation manifest; recover or reinstall the managed release"
        return False
    if record:
        if record["renderer"].get("mode") == "web-only":
            BUILD_ERROR = "Web-only installation; rerun install.sh to add the native renderer"
            return False
        binary = ROOT / deploy.RENDERER
        try:
            if binary.is_file() and deploy.digest(binary) == record["renderer"].get("binary_sha256"):
                return True
        except OSError:
            pass
        BUILD_ERROR = "Managed renderer is missing or modified; reinstall a validated candidate"
        return False
    crate = ROOT / "render"
    if (crate / "target/release/wallforge-render").is_file():
        return True
    if kind() != "git" or not (crate / "Cargo.toml").is_file() or not shutil.which("cargo"):
        return False
    try:
        deploy._run(["cargo", "build", "--release", "--locked", "-q"], cwd=crate, timeout=1200)
        BUILD_ERROR = ""
        return True
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        BUILD_ERROR = str(error)[-160:]
        return False
