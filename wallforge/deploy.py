"""Stage, validate and atomically activate a source installation on Linux.

The activation boundary is the installation directory, not running processes or
external desktop files. No Git operation or renderer build mutates the live tree.
Old installations are retained, including their Git history and untracked files.
"""
from __future__ import annotations

import argparse
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

MANIFEST = ".wallforge-install.json"
RENDERER = "render/target/release/wallforge-render"
REPO = "https://github.com/pablogonz12/WallForge"
DIRS = {"wallforge", "render", "data", "assets", "gnome-extension", "docs", "packaging", "tests", "tools", ".github"}
FILES = {"pyproject.toml", "README.md", "CHANGELOG.md", "LICENSE", "SECURITY.md", "CODE_OF_CONDUCT.md",
         "CONTRIBUTING.md", "install.sh", "update.sh", "wallforge.sh", "Makefile", ".gitignore", ".coderabbit.yaml"}
EXCLUDED = {".git", "target", "__pycache__", ".ruff_cache", ".venv", "golden-output"}


def _included(name: str) -> bool:
    parts = Path(name).parts
    return (bool(parts) and (parts[0] in DIRS or name in FILES)
            and not EXCLUDED.intersection(parts) and name != "wallforge/_build.py" and not name.endswith(".pyc"))


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def payload(root: Path) -> dict:
    """Hash the distributable source, not build caches or machine-specific metadata."""
    result = {}
    def fail_on_walk_error(error: OSError) -> None:
        raise error

    for folder, dirs, files in os.walk(root, followlinks=False, onerror=fail_on_walk_error):
        base = Path(folder)
        dirs[:] = sorted(d for d in dirs if _included((base / d).relative_to(root).as_posix()))
        for name in [*dirs, *sorted(files)]:
            path = base / name
            rel = path.relative_to(root).as_posix()
            if not _included(rel):
                continue
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise RuntimeError(f"Source symlinks are not supported: {path}")
            if stat.S_ISDIR(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode):
                raise RuntimeError(f"Source is not a regular file: {path}")
            result[rel] = [digest(path), bool(info.st_mode & 0o111)]
    return result


def tree_digest(files: dict, prefix="") -> str:
    selected = {name: value for name, value in files.items() if name.startswith(prefix)}
    return hashlib.sha256(json.dumps(selected, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def has_manifest(root: Path) -> bool:
    return os.path.lexists(root / MANIFEST)


def metadata(root: Path) -> dict | None:
    try:
        # A FIFO or device in place of a manifest must never block app startup.
        # O_NOFOLLOW protects the final component; fstat validates the opened fd.
        fd = os.open(root / MANIFEST, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > 4 * 1024 * 1024:
                return None
            data = stream.read(4 * 1024 * 1024 + 1)
            if len(data) > 4 * 1024 * 1024:
                return None
        value = json.loads(data)
        if (isinstance(value, dict) and value.get("schema") == 1 and isinstance(value.get("source"), dict)
                and isinstance(value.get("renderer"), dict) and isinstance(value.get("files"), dict)):
            return value
    except (OSError, ValueError):
        pass
    return None


def _run(args, *, cwd=None, env=None, timeout=60) -> str:
    """Bound subprocess lifetime, including build children; keep diagnostics out of RAM."""
    with tempfile.TemporaryFile() as output:
        process = subprocess.Popen([str(a) for a in args], cwd=cwd, env=env, stdout=output,
                                   stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code = process.wait(timeout=timeout)
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            raise
        size = output.tell()
        output.seek(max(0, size - 4 * 1024 * 1024))
        text = output.read().decode(errors="replace")
        if code:
            raise RuntimeError(f"{Path(args[0]).name} failed ({code}): {text[-6000:].strip()}")
        return text


def _source_identity(source: Path, stage: Path, files: dict) -> dict:
    identity = {"commit": None, "base_commit": None, "dirty": None, "sha256": tree_digest(files)}
    try:
        # Do not mistake an ancestor repository for this source's repository.
        top = _run(["git", "-C", source, "rev-parse", "--show-toplevel"]).strip()
        if Path(top).resolve() != source:
            # The managed installed copy may be nested in an unrelated parent
            # repository. Preserve its attested revision rather than guessing.
            old = metadata(source)
            if old and old.get("files") == files:
                identity.update(old["source"])
            return identity
        head = _run(["git", "-C", source, "rev-parse", "HEAD"]).strip()
        listing = _run(["git", "-C", source, "ls-tree", "-rz", "--full-tree", head])
        expected = {}
        for entry in listing.split("\0"):
            if not entry:
                continue
            spec, name = entry.split("\t", 1)
            mode, kind, oid = spec.split()
            if _included(name):
                expected[name] = [oid, mode == "100755"]
        actual = {}
        for name, (_, executable) in files.items():
            data = (stage / name).read_bytes()
            algorithm = "sha256" if len(head) == 64 else "sha1"
            actual[name] = [hashlib.new(algorithm, b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest(), executable]
        clean = expected == actual
        identity.update(base_commit=head, commit=head if clean else None, dirty=not clean)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        old = metadata(source)
        if old and old["files"] == files:
            identity.update(old["source"])
    return identity


def _isolated_env(root: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in {
        "DISPLAY", "WAYLAND_DISPLAY", "SWAYSOCK", "NIRI_SOCKET", "HYPRLAND_INSTANCE_SIGNATURE",
        "DBUS_SESSION_BUS_ADDRESS", "PULSE_SERVER", "PIPEWIRE_REMOTE", "PYTHONPATH", "PYTHONHOME"}}
    env.update(HOME=str(root), XDG_CONFIG_HOME=str(root / "config"), XDG_DATA_HOME=str(root / "data"),
               XDG_CACHE_HOME=str(root / "cache"), XDG_STATE_HOME=str(root / "state"), XDG_RUNTIME_DIR=str(root / "runtime"))
    (root / "runtime").mkdir(mode=0o700)
    return env


def validate(root: Path) -> None:
    """Check source/binary identity, Python syntax/imports and an asset-free renderer probe."""
    record = metadata(root)
    if has_manifest(root) and record is None:
        raise RuntimeError("Installation manifest is unreadable or invalid")
    if record:
        files = payload(root)
        if files != record["files"] or tree_digest(files) != record["source"].get("sha256"):
            raise RuntimeError("Installation source differs from its manifest")
        renderer = record["renderer"]
        if renderer.get("mode") != "web-only":
            if renderer.get("source_sha256") != tree_digest(files, "render/"):
                raise RuntimeError("Renderer source identity differs from its manifest")
            if digest(root / RENDERER) != renderer.get("binary_sha256"):
                raise RuntimeError("Renderer binary differs from its manifest")
        elif (root / RENDERER).exists():
            raise RuntimeError("Web-only installation unexpectedly contains a native renderer")
    for name in ("wallforge/__init__.py", "wallforge.sh", "data/dev.wallforge.Wallforge.desktop.in",
                 "assets/wallforge.svg", "assets/wallforge-symbolic.svg"):
        if not (root / name).is_file():
            raise RuntimeError(f"Incomplete installation: missing {name}")
    with tempfile.TemporaryDirectory(prefix="wallforge-validate-") as tmp:
        temp = Path(tmp)
        env = _isolated_env(temp)
        code = ("import pathlib,sys; root=pathlib.Path(sys.argv[1]); "
                "[compile(p.read_bytes(), str(p), 'exec') for p in (root/'wallforge').rglob('*.py')]; "
                "sys.path.insert(0,str(root)); "
                "import wallforge.config,wallforge.paths,wallforge.updater,wallforge.engine,wallforge.daemon")
        _run([sys.executable, "-I", "-B", "-c", code, root], cwd=temp, env=env)
        binary = root / RENDERER
        if binary.is_file():
            if not os.access(binary, os.X_OK):
                raise RuntimeError("Candidate renderer is not executable")
            scene = temp / "scene"
            _run([binary, "--make-test-scene", scene], cwd=temp, env=env, timeout=30)
            result = _run([binary, "--check", scene, "--assets-dir", temp / "no-assets", "--silent"],
                          cwd=temp, env=env, timeout=30)
            if json.loads(result).get("ok") is not True:
                raise RuntimeError("Candidate renderer failed the generated-scene check")
        elif not record or record["renderer"].get("mode") != "web-only":
            raise RuntimeError("Candidate renderer is missing")


def _build(stage: Path, prefix: Path, files: dict, mode: str, source: dict) -> dict:
    renderer = {"mode": mode, "source_sha256": tree_digest(files, "render/"),
                "source_commit": source["commit"], "binary_sha256": None}
    if mode == "web-only":
        renderer["source_commit"] = None
        return renderer
    destination = stage / RENDERER
    destination.parent.mkdir(parents=True)
    if mode == "reuse":
        previous = metadata(prefix)
        old = (previous or {}).get("renderer", {})
        if (old.get("mode") == "web-only" or old.get("source_sha256") != renderer["source_sha256"]
                or old.get("source_sha256") != tree_digest(payload(prefix), "render/")
                or not (prefix / RENDERER).is_file() or digest(prefix / RENDERER) != old.get("binary_sha256")):
            raise RuntimeError("--no-build requires an installed renderer with matching source and verified binary metadata; rebuild")
        shutil.copy2(prefix / RENDERER, destination)
        renderer.update(source_commit=old.get("source_commit"), binary_sha256=old["binary_sha256"])
        return renderer
    if not shutil.which("cargo"):
        raise RuntimeError("cargo is required to build the candidate; install Rust or explicitly choose --web-only")
    print("Building the candidate renderer, without changing the active installation.", flush=True)
    with tempfile.TemporaryDirectory(prefix=".wallforge-build-", dir=prefix.parent) as tmp:
        target = Path(tmp) / "target"
        _run(["cargo", "build", "--release", "--locked", "--manifest-path", stage / "render/Cargo.toml",
              "--target-dir", target], cwd=stage, timeout=1200)
        shutil.copy2(target / "release/wallforge-render", destination)
    renderer["binary_sha256"] = digest(destination)
    return renderer


def _sync_dir(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sync_tree(root: Path):
    for folder, _, files in os.walk(root, topdown=False):
        for name in files:
            path = Path(folder) / name
            if path.is_symlink():
                continue
            with path.open("rb") as stream:
                os.fsync(stream.fileno())
        _sync_dir(Path(folder))


def _write(path: Path, data: bytes, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        _sync_dir(path.parent)
    finally:
        tmp.unlink(missing_ok=True)


def _json(path: Path, value: dict):
    _write(path, (json.dumps(value, indent=2, sort_keys=True) + "\n").encode())


def _rename(source: Path, destination: Path, exchange=False):
    """Fail closed if the filesystem cannot provide the required atomic operation."""
    libc = ctypes.CDLL(None, use_errno=True)
    function = getattr(libc, "renameat2", None)
    if function is None:
        raise RuntimeError("Atomic installation needs Linux renameat2; no non-atomic fallback is used")
    function.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    function.restype = ctypes.c_int
    if function(-100, os.fsencode(source), -100, os.fsencode(destination), 2 if exchange else 1) != 0:
        number = ctypes.get_errno()
        raise OSError(number, f"Atomic installation failed: {os.strerror(number)}", str(destination))


def _identity(path: Path):
    try:
        info = path.lstat()
        return [info.st_dev, info.st_ino]
    except FileNotFoundError:
        return None


def _journal(prefix: Path) -> Path:
    return prefix.with_name(f".{prefix.name}.install-transaction.json")


def _restore(prefix: Path, record: dict):
    """Use directory identities, not a possibly stale journal phase, to restore the old tree."""
    journal = _journal(prefix)
    other = Path(record["other"])
    if other.parent != prefix.parent or not other.name.startswith(prefix.name + ".backup-"):
        raise RuntimeError(f"Invalid recovery path in {journal}; no files changed")
    before, candidate = record["before"], record["candidate"]
    current, standby = _identity(prefix), _identity(other)
    if current == candidate and standby == before:
        _rename(other, prefix, exchange=True) if before else _rename(prefix, other)
        _sync_dir(prefix.parent)
    elif current != before or standby != candidate:
        raise RuntimeError(f"Installation changed outside this transaction; inspect {journal} before recovery")
    record["state"] = "recovered"
    _json(journal, record)


def _recover(prefix: Path) -> bool:
    """Under the install lock, undo an interrupted, uncommitted directory swap."""
    journal = _journal(prefix)
    if not journal.exists():
        return False
    try:
        record = json.loads(journal.read_text())
        if not isinstance(record, dict) or record.get("state") not in {"prepared", "committed", "recovered"}:
            raise ValueError("unknown transaction state")
        if not {"other", "before", "candidate"}.issubset(record):
            raise ValueError("missing directory identities")
    except (OSError, ValueError) as error:
        raise RuntimeError(f"Unreadable transaction journal {journal}; no files changed") from error
    if record.get("state") != "prepared":
        return False
    _restore(prefix, record)
    return True


def _activate(prefix: Path, candidate: Path) -> Path | None:
    record = {"state": "prepared", "other": str(candidate), "before": _identity(prefix),
              "candidate": _identity(candidate),
              "manifest_sha256": digest(candidate / MANIFEST) if has_manifest(candidate) else None}
    _json(_journal(prefix), record)
    try:
        _rename(candidate, prefix, exchange=record["before"] is not None)
        _sync_dir(prefix.parent)
        if record["manifest_sha256"] is not None and digest(prefix / MANIFEST) != record["manifest_sha256"]:
            raise RuntimeError("Installation manifest changed during activation")
        validate(prefix)
        record["state"] = "committed"
        _json(_journal(prefix), record)
    except BaseException as error:
        try:
            _restore(prefix, record)
        except BaseException as recovery_error:
            raise RuntimeError(f"Activation interrupted; recovery needs attention at {_journal(prefix)}: {recovery_error}") from error
        raise RuntimeError(f"Activation failed; previous installation restored. Candidate retained at {candidate}: {error}") from error
    return candidate if record["before"] else None


def _prefix(path: Path) -> Path:
    path = path.expanduser().resolve()
    if path in {Path("/"), Path.home().resolve(), Path("/usr"), Path("/usr/local"), Path("/opt")}:
        raise RuntimeError(f"Refusing unsafe installation prefix: {path}")
    return path


@contextmanager
def installation_lock(prefix: Path):
    prefix.parent.mkdir(parents=True, exist_ok=True)
    path = prefix.with_name(f".{prefix.name}.install.lock")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno in (errno.EAGAIN, errno.EACCES):
                raise RuntimeError("Another installation or rollback is already in progress") from error
            raise
        yield


def installation_state(prefix: Path) -> dict:
    """Guard both source bytes and Git branch/HEAD across a long candidate build."""
    manifest = prefix / MANIFEST
    binary = prefix / RENDERER
    git_revision = git_branch = None
    if (prefix / ".git").exists():
        try:
            git_revision = _run(["git", "-C", prefix, "rev-parse", "HEAD"]).strip()
            git_branch = _run(["git", "-C", prefix, "branch", "--show-current"]).strip()
        except (OSError, RuntimeError):
            # A broken/unreadable checkout must never look interchangeable with
            # a successfully snapshotted checkout.
            git_revision = git_branch = "<git-unavailable>"
    return {"identity": _identity(prefix), "files": payload(prefix),
            "manifest": digest(manifest) if manifest.is_file() else None,
            "binary": digest(binary) if binary.is_file() else None,
            "git_revision": git_revision, "git_branch": git_branch}


def install(source: Path, prefix: Path, *, mode="build", expected: dict | None = None) -> dict:
    source, prefix = source.expanduser().resolve(), _prefix(prefix)
    if mode not in {"build", "reuse", "web-only"}:
        raise ValueError("Unknown renderer installation mode")
    if source != prefix and (source.is_relative_to(prefix) or prefix.is_relative_to(source)):
        raise RuntimeError("Source and installation may be identical, but must not contain each other")
    with installation_lock(prefix):
        _recover(prefix)
        if expected is not None and installation_state(prefix) != expected:
            raise RuntimeError("Installation changed while the update was being prepared")
        if prefix.exists() and not ((prefix / "wallforge/__init__.py").is_file() and (prefix / "wallforge.sh").is_file()):
            raise RuntimeError(f"Not a WallForge installation: {prefix}; no files changed")
        files = payload(source)
        if "wallforge/deploy.py" not in files:
            raise RuntimeError("This source revision does not support staged installation")
        stage = Path(tempfile.mkdtemp(prefix=prefix.name + ".backup-", dir=prefix.parent))
        prepared = False
        try:
            for name in files:
                dest = stage / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source / name, dest)
                dest.chmod(dest.stat().st_mode & 0o777)
            if files != payload(stage) or files != payload(source):
                raise RuntimeError("Source changed during staging; retry from a stable checkout")
            identity = _source_identity(source, stage, files)
            renderer = _build(stage, prefix, files, mode, identity)
            record = {"schema": 1, "install_id": uuid.uuid4().hex, "prefix": str(prefix),
                      "created_at": datetime.now(timezone.utc).isoformat(), "source": identity,
                      "renderer": renderer, "files": files}
            _json(stage / MANIFEST, record)
            _write(stage / "wallforge/_build.py", (f"COMMIT = {identity['commit']!r}\n"
                   f"RENDERER_COMMIT = {renderer['source_commit']!r}\n"
                   f"RENDERER_SHA256 = {renderer['binary_sha256']!r}\n").encode(), 0o644)
            validate(stage)
            _sync_tree(stage)
            # Once a journal may exist, never delete this path automatically: after
            # an exchange it contains the user's entire previous installation.
            if expected is not None and installation_state(prefix) != expected:
                raise RuntimeError("Installation changed while the update was being prepared")
            prepared = True
            backup = _activate(prefix, stage)
            return {"prefix": str(prefix), "backup": str(backup) if backup else None, "manifest": record}
        finally:
            if not prepared:
                shutil.rmtree(stage)


def rollback(prefix: Path, backup: Path) -> dict:
    prefix, backup = _prefix(prefix), backup.expanduser().resolve()
    if backup.parent != prefix.parent or not backup.name.startswith(prefix.name + ".backup-"):
        raise RuntimeError("Choose a retained sibling backup of this installation")
    with installation_lock(prefix):
        _recover(prefix)
        validate(backup)
        _activate(prefix, backup)
    return {"prefix": str(prefix), "backup": str(backup), "manifest": metadata(prefix)}


def recover(prefix: Path) -> bool:
    prefix = _prefix(prefix)
    with installation_lock(prefix):
        return _recover(prefix)


def desktop_files(prefix: Path):
    """Optional, post-commit desktop integration; failures never delete the backup."""
    data = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
    binary = Path(os.environ.get("XDG_BIN_HOME", Path.home() / ".local/bin")) / "wallforge"
    binary.parent.mkdir(parents=True, exist_ok=True)
    temp = binary.with_name(f".wallforge.{uuid.uuid4().hex}.tmp")
    try:
        temp.symlink_to(prefix / "wallforge.sh")
        os.replace(temp, binary)
    finally:
        temp.unlink(missing_ok=True)
    command = str(prefix / "wallforge.sh")
    for char, replacement in (("\\", "\\\\\\\\"), ('"', '\\\\"'), ("`", "\\\\`"), ("$", "\\\\$"), ("%", "%%")):
        command = command.replace(char, replacement)
    text = (prefix / "data/dev.wallforge.Wallforge.desktop.in").read_text().replace("@EXEC@", f'"{command}"')
    _write(data / "applications/dev.wallforge.Wallforge.desktop", text.encode(), 0o644)
    for source, destination in (("wallforge.svg", "scalable"), ("wallforge-symbolic.svg", "symbolic")):
        _write(data / f"icons/hicolor/{destination}/apps/dev.wallforge.Wallforge.svg",
               (prefix / "assets" / source).read_bytes(), 0o644)
    extension = "wallforge@pgm1207.github.io"
    if (prefix / "gnome-extension" / extension).is_dir():
        destination = data / "gnome-shell/extensions" / extension
        destination.parent.mkdir(parents=True, exist_ok=True)
        standby = destination.with_name(destination.name + ".backup-" + uuid.uuid4().hex)
        standby.symlink_to(prefix / "gnome-extension" / extension)
        _rename(standby, destination, exchange=os.path.lexists(destination))


def fetch_source(repository: str, ref: str, destination: Path):
    if not ref or ref.startswith("-") or any(c in ref for c in "\n\r\x00"):
        raise RuntimeError("Invalid source reference")
    # Clone elsewhere, including when the active installation has a Git directory.
    _run(["git", "clone", "--quiet", "--depth", "1", "--branch", ref, "--", repository, destination], timeout=180)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--prefix", type=Path, default=Path(os.environ.get("WALLFORGE_PREFIX", Path.home() / ".local/opt/wallforge")))
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--no-build", action="store_true", help="reuse only a renderer with verified matching source metadata")
    group.add_argument("--web-only", action="store_true", help="explicitly omit the native renderer")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--from-git", action="store_true", help="fetch the requested ref into a temporary source, never pull in place")
    parser.add_argument("--no-desktop", action="store_true", help="do not install launcher, menu entry, icons or extension")
    actions.add_argument("--rollback", type=Path, metavar="BACKUP", help="swap a validated retained backup back into place")
    actions.add_argument("--recover", action="store_true", help="recover an interrupted activation without installing")
    args = parser.parse_args(argv)
    try:
        if args.recover:
            print("Recovered interrupted activation." if recover(args.prefix) else "No interrupted activation.")
            return 0
        if args.rollback:
            result = rollback(args.prefix, args.rollback)
        else:
            mode = "web-only" if args.web_only else "reuse" if args.no_build else "build"
            with tempfile.TemporaryDirectory(prefix="wallforge-source-") as tmp:
                source = args.source
                if args.from_git:
                    source = Path(tmp) / "src"
                    fetch_source(os.environ.get("WALLFORGE_REPO", REPO), os.environ.get("WALLFORGE_REF", "main"), source)
                result = install(source, args.prefix, mode=mode)
        print(f"Activated complete installation: {result['prefix']}")
        if result["backup"]:
            print(f"Previous installation and local files retained: {result['backup']}")
        if not args.no_desktop:
            try:
                desktop_files(Path(result["prefix"]))
            except (OSError, RuntimeError) as error:
                print(f"Installation activated, but desktop integration needs attention: {error}", file=sys.stderr)
                return 3
        print("Running processes were not restarted. Restart the app and session daemon before reloading wallpapers.")
        return 0
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f"WallForge install: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
