"""Private macOS candidate signing and verification. Never publishes a release or edits the site."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import plistlib
import re
import stat
import subprocess
import sys
import tempfile
import tomllib
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from email.parser import BytesHeaderParser
from pathlib import Path

from verify_standalone import check_engine

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
ENTITLEMENTS = HERE.parent / "RawMemoryApp.entitlements"
REQUIRED_ENTITLEMENTS = (
    "com.apple.security.personal-information.calendars",
    "com.apple.security.automation.apple-events",
)
APP = "Raw Memory Standalone.app"
BUNDLE_ID = "app.rawmemory.desktop.standalone"
CHECKS = ["developer-id", "notarized", "stapled", "gatekeeper", "relocated", "published-bytes"]
_CREDENTIAL_PREFIXES = ("RM_ORG_", "RM_NOTARY_", "RM_ASC_")


class _ReleaseError(RuntimeError):
    """Only fixed, operator-facing diagnostics may be displayed on the CLI."""


def check(condition, message):
    if not condition:
        raise _ReleaseError(message)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # Never echo unexpected arguments (which might themselves contain credentials).
        self.exit(2, "Invalid release arguments. Use --help for supported options.\n")


def run(*cmd, env=None, timeout=180, ok=(0,)):
    # Never echo certificate names, profile details, response bodies or private paths.
    child = os.environ if env is None else env
    clean = {k: v for k, v in child.items() if not k.startswith(_CREDENTIAL_PREFIXES)}
    try:
        result = subprocess.run(cmd, env=clean, cwd=ROOT, capture_output=True, timeout=timeout)
    except (subprocess.TimeoutExpired, TimeoutError):
        raise TimeoutError("Release tool timed out") from None
    except (subprocess.SubprocessError, OSError, ValueError):
        raise _ReleaseError("Unable to run release tool") from None
    check(result.returncode in ok, f"Release tool failed (exit {result.returncode})")
    return result


def version():
    value = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    check(re.fullmatch(r"\d+\.\d+\.\d+(?:b[1-9]\d*)?", value), "Unsupported project version")
    return "v" + value.replace("b", "-beta.")


def check_release(tag):
    match = re.fullmatch(r"v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-beta\.([1-9]\d*))?", tag)
    check(match, "Invalid release tag")
    numbers = tuple(map(int, match.groups()[:3]))
    check(
        numbers > (0, 5, 0) or (numbers == (0, 5, 0) and (not match[4] or int(match[4]) > 8)),
        "Choose a new release after beta.8",
    )
    check(tag == version(), "Project version mismatch")
    build = (HERE / "build_app.sh").read_text()
    installer = (ROOT / "scripts/install-beta.sh").read_text()
    deliverables = (ROOT / "scripts/build_deliverables.py").read_text()
    installer_aligned = (
        f'DEFAULT_RELEASE_TAG="{tag}"' in installer
        or f"RAWMEMORY_RELEASE_TAG:-{tag}}}" in installer
    )
    check(
        "RAW_MEMORY_DMG_VERSION:-" + tag[1:] + "}" in build
        and installer_aligned
        and f'RELEASE_VERSION = "{tag[1:]}"' in deliverables,
        "Align installer and app versions",
    )
    run("uv", "lock", "--check", "--offline")


def pins():
    cert = os.getenv("RM_ORG_CERT_SHA1", "").upper()
    team = os.getenv("RM_ORG_TEAM_ID", "")
    check(
        re.fullmatch(r"[0-9A-F]{40}", cert) and re.fullmatch(r"[0-9A-Z]{10}", team),
        "Configure the approved organization certificate fingerprint and team",
    )
    return cert, team


def identities():
    data = run("/usr/bin/security", "find-identity", "-v", "-p", "codesigning").stdout.decode()
    return set(
        re.findall(r'([A-F0-9]{40}) "Developer ID Application: [^"\n]+ \(([A-Z0-9]{10})\)"', data)
    )


@dataclass(frozen=True, repr=False)
class _NotaryAuth:
    options: tuple[str, ...]
    metadata: tuple[int, ...] = ()


def notary_auth() -> _NotaryAuth:
    """Resolve one credential reference. Only Apple's tool may open the key file."""
    profile = os.environ.get("RM_NOTARY_PROFILE")
    key_id = os.environ.get("RM_ASC_KEY_ID")
    issuer = os.environ.get("RM_ASC_ISSUER")
    if profile is not None:
        check(key_id is None and issuer is None, "Choose only one notarization credential source")
        check(
            profile and profile == profile.strip() and profile.isprintable() and not profile.startswith("-"),
            "Invalid notary Keychain profile",
        )
        return _NotaryAuth(("--keychain-profile", profile))

    check(
        re.fullmatch(r"[A-Z0-9]{10}", key_id or "")
        and re.fullmatch(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", issuer or ""),
        "Configure a Keychain profile or a complete App Store Connect team key reference",
    )
    try:
        home = Path.home()
        if not home.is_absolute() or ".." in home.parts:
            raise ValueError
        path = home / ".appstoreconnect" / "private_keys" / f"AuthKey_{key_id}.p8"
        # Walk from the filesystem root so a symlinked ancestor is rejected
        # before looking up any descendant. No glob, open, copy or key parsing.
        for parent in reversed(path.parents):
            folder = parent.lstat()
            if not stat.S_ISDIR(folder.st_mode):
                raise ValueError
            if parent.is_relative_to(home) and (folder.st_uid != os.getuid() or folder.st_mode & 0o022):
                raise ValueError
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) not in (0o400, 0o600) or not info.st_size
                or getattr(info, "st_flags", 0) & getattr(stat, "SF_DATALESS", 0x40000000)):
            raise ValueError
    except (OSError, ValueError, RuntimeError):
        raise _ReleaseError("Team key must be a local, owner-only regular file in the standard directory") from None
    return _NotaryAuth(
        ("--key", str(path), "--key-id", key_id, "--issuer", issuer),
        (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns),
    )


def doctor(tag):
    try:
        found = identities()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        found = set()
    try:
        configured = pins() in found
    except RuntimeError:
        configured = False
    try:
        check_release(tag)
        aligned = True
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        aligned = False
    try:
        auth = notary_auth()
    except RuntimeError:
        auth = None
    capabilities = {
        "release": tag if re.fullmatch(r"v\d+\.\d+\.\d+(?:-beta\.\d+)?", tag) else None,
        "new_version_aligned": aligned,
        "developer_id_application_count": len(found),
        "approved_identity_present": configured,
        "notary_profile_configured": bool(auth and not auth.metadata),
        "notary_team_key_configured": bool(auth and auth.metadata),
        "notary_credentials_configured": auth is not None,
    }
    for command in ("notarytool", "stapler"):
        try:
            run("/usr/bin/xcrun", "--find", command)
            capabilities[command] = True
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            capabilities[command] = False
    print(json.dumps(capabilities, indent=2))
    ready = aligned and configured and auth and capabilities["notarytool"] and capabilities["stapler"]
    return 0 if ready else 2


def nested_code(app):
    main = app / "Contents/MacOS/RawMemoryApp"
    runtime = app / "Contents/Resources/runtime"
    check(
        main.is_file() and (runtime / ".raw-memory-bundled").is_file(), "Incomplete standalone app"
    )
    targets = []
    for path in app.rglob("*"):
        if path.is_symlink():
            check(
                not path.readlink().is_absolute()
                and path.resolve(strict=True).is_relative_to(app.resolve()),
                "A bundle symlink points outside the app",
            )
        elif path.is_file() and path != main:
            with path.open("rb") as file:
                magic = file.read(4).hex()
            if magic in {"cffaedfe", "feedfacf", "cafebabe", "cafebabf", "bebafeca", "bfbafeca"}:
                targets.append(path)
    check(
        runtime / "bin/python3.12" in targets and runtime / "lib/libpython3.12.dylib" in targets,
        "Missing Python native code",
    )
    return sorted(targets)


def check_entitlements_plist(path=ENTITLEMENTS):
    entitlements_path = Path(path)
    check(entitlements_path.is_file(), "Missing entitlements plist")
    try:
        plist = plistlib.loads(entitlements_path.read_bytes())
    except Exception as exc:
        raise RuntimeError("Invalid entitlements plist") from exc
    missing = [key for key in REQUIRED_ENTITLEMENTS if plist.get(key) is not True]
    check(not missing, f"Entitlements plist missing required keys: {', '.join(missing)}")
    return entitlements_path


def sign(target, *, image=False, entitlements=None):
    cert, _ = pins()
    options = [] if image else ["--options", "runtime"]
    if entitlements is not None:
        check(
            not image and Path(target).suffix == ".app",
            "Entitlements apply only to the top-level .app bundle",
        )
        entitlements_path = check_entitlements_plist(entitlements)
        options.extend(["--entitlements", entitlements_path])
    run("/usr/bin/codesign", "--force", "--timestamp", *options, "--sign", cert, target)


def verify_signature(target, *, image=False):
    cert, team = pins()
    requirement = f'anchor apple generic and certificate leaf = H"{cert}"'
    run("/usr/bin/codesign", "--verify", "--strict", "-R=" + requirement, target)
    details = run("/usr/bin/codesign", "-dvvv", target).stderr.decode()
    check(
        f"TeamIdentifier={team}" in details.splitlines()
        and "\nAuthority=Developer ID Application:" in details
        and re.search(r"(?m)^Timestamp=.+$", details),
        "Untrusted or untimestamped signature",
    )
    check(
        image or re.search(r"flags=0x[0-9a-f]+\([^)]*runtime", details), "Hardened runtime missing"
    )


def verify_entitlements(app):
    result = run("/usr/bin/codesign", "-d", "--entitlements", "-", "--xml", app)
    raw = result.stdout or b""
    check(raw.strip(), "Signed app has no embedded entitlements")
    try:
        plist = plistlib.loads(raw)
    except Exception as exc:
        raise RuntimeError("Invalid embedded entitlements plist") from exc
    missing = [key for key in REQUIRED_ENTITLEMENTS if plist.get(key) is not True]
    check(not missing, f"Signed app missing required entitlements: {', '.join(missing)}")


def check_bundle(app, tag):
    info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
    check(
        info.get("CFBundleIdentifier") == BUNDLE_ID
        and info.get("RawMemoryEmbeddedEngine") is True
        and info.get("RawMemoryRelease") == tag,
        "Wrong bundle, preview or stale version",
    )
    build = str(info.get("CFBundleVersion", ""))
    beta = re.fullmatch(r"v0\.5\.0-beta\.([1-9]\d*)", tag)
    check(
        info.get("CFBundleShortVersionString") == tag[1:].split("-")[0]
        and build.isdecimal()
        and int(build) > 5008
        and (not beta or build == str(5000 + int(beta[1]))),
        "Update the native app version and build",
    )
    site = app / "Contents/Resources/runtime/lib/python3.12/site-packages"
    metadata = list(site.glob("context_instrumentality-*.dist-info/METADATA"))
    check(len(metadata) == 1, "Missing or ambiguous engine version")
    headers = BytesHeaderParser().parsebytes(metadata[0].read_bytes())
    check(
        headers.get_all("Name") == ["context-instrumentality"]
        and headers.get_all("Version") == [tag[1:].replace("-beta.", "b")],
        "Stale bundled engine",
    )


def verify_app(app, tag):
    run("/usr/bin/codesign", "--verify", "--deep", "--strict", app)
    verify_signature(app)
    verify_entitlements(app)
    check_bundle(app, tag)
    for path in nested_code(app):
        verify_signature(path)
    run("/usr/bin/lipo", "-verify_arch", "arm64", app / "Contents/MacOS/RawMemoryApp")


def prepare(dmg, tag):
    check(pins() in identities(), "Approved Developer ID Application identity unavailable")
    check_entitlements_plist(ENTITLEMENTS)
    check(not run("git", "status", "--porcelain").stdout, "Build from a clean worktree")
    with tempfile.TemporaryDirectory(dir=dmg.parent) as tmp:
        root = Path(tmp)
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("RAW_MEMORY_", *_CREDENTIAL_PREFIXES))
        }
        env.update(SIGN_IDENTITY="-", UV_OFFLINE="1")
        run(
            "/bin/bash",
            HERE / "build_app.sh",
            "--standalone",
            f"--out-dir={root}",
            env=env,
            timeout=1200,
        )
        stage = root / "image"
        stage.mkdir()
        app = stage / APP
        (root / "standalone/Raw Memory Preview.app").rename(app)
        plist = app / "Contents/Info.plist"
        info = plistlib.loads(plist.read_bytes())
        info.update(
            CFBundleIdentifier=BUNDLE_ID,
            CFBundleName=app.stem,
            CFBundleDisplayName=app.stem,
            RawMemoryRelease=tag,
        )
        plist.write_bytes(plistlib.dumps(info))
        check_bundle(app, tag)
        for path in nested_code(app):
            sign(path)
        sign(app, entitlements=ENTITLEMENTS)
        verify_app(app, tag)
        package_image(app, dmg)


def package_image(app, dmg):
    # Keep scratch space on the destination volume. Linking never replaces an existing DMG.
    with tempfile.TemporaryDirectory(dir=dmg.parent) as tmp:
        candidate = Path(tmp) / dmg.name
        (app.parent / "Applications").symlink_to("/Applications")
        run(
            "/usr/bin/hdiutil",
            "create",
            "-volname",
            app.stem,
            "-srcfolder",
            app.parent,
            "-format",
            "UDZO",
            candidate,
        )
        sign(candidate, image=True)
        verify_signature(candidate, image=True)
        os.link(candidate, dmg)


def _notary_request(action, target, auth):
    check(notary_auth() == auth, "Notary credentials changed during verification")
    options = (*auth.options, "--no-progress", "--output-format", "json")
    try:
        if action == "submit":
            result = run(
                "/usr/bin/xcrun", "notarytool", "submit", target, "--no-wait", *options, timeout=1800
            )
        else:
            result = run(
                "/usr/bin/xcrun", "notarytool", "wait", target, *options, "--timeout", "45m", timeout=2800
            )
        response = json.loads(result.stdout)
        if not isinstance(response, dict):
            raise ValueError
        if action == "submit":
            return str(uuid.UUID(response["id"]))
        if "id" in response and str(uuid.UUID(response["id"])) != target:
            raise ValueError
    except (TimeoutError, subprocess.TimeoutExpired):
        raise TimeoutError("Apple notarization request timed out") from None
    except Exception:
        # Tool exceptions and malformed JSON can contain echoed credentials.
        raise _ReleaseError("Apple notarization request failed or returned an invalid response") from None
    check(response.get("status") == "Accepted", "Apple did not accept this submission")


def notarize(dmg):
    try:
        _notarize(dmg)
    except _ReleaseError:
        raise
    except TimeoutError:
        raise TimeoutError("Apple notarization request timed out") from None
    except Exception:
        raise _ReleaseError("Unable to verify or notarize the private candidate") from None


def _notarize(dmg):
    auth = notary_auth()
    verify_signature(dmg, image=True)
    submission = dmg.with_suffix(".submission.json")
    digest = sha256(dmg)
    check(not submission.is_symlink(), "Invalid submission record")
    if submission.exists():
        try:
            state = json.loads(submission.read_text())
            if not isinstance(state, dict):
                raise ValueError
            check(state.get("sha256") == digest, "Changed candidate. Refusing to reuse a submission.")
            job = str(uuid.UUID(state["id"]))
        except (AttributeError, KeyError, OSError, ValueError, TypeError):
            raise _ReleaseError("Invalid submission record") from None
    else:
        job = _notary_request("submit", dmg, auth)
        try:
            fd = os.open(submission, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump({"id": job, "sha256": digest}, file)
        except OSError:
            raise _ReleaseError("Could not save the private submission record") from None
    _notary_request("wait", job, auth)
    check(sha256(dmg) == digest, "Candidate changed during notarization")
    run("/usr/bin/xcrun", "stapler", "staple", dmg)


@contextmanager
def relocated_app(dmg, tag, *, notarized):
    verify_signature(dmg, image=True)
    run("/usr/bin/hdiutil", "verify", dmg)
    if notarized:
        run("/usr/bin/xcrun", "stapler", "validate", dmg)
        run(
            "/usr/sbin/spctl",
            "--assess",
            "--type",
            "open",
            "--context",
            "context:primary-signature",
            dmg,
        )
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp).resolve()
        mount = base / "mount"
        mount.mkdir()
        app = base / "本地 Mac's Applications" / APP
        run(
            "/usr/bin/hdiutil",
            "attach",
            "-readonly",
            "-noautoopen",
            "-nobrowse",
            "-mountpoint",
            mount,
            dmg,
        )
        try:
            check(
                {entry.name for entry in mount.iterdir() if not entry.name.startswith(".")}
                == {APP, "Applications"},
                "Unexpected files on the disk image",
            )
            check(
                (mount / "Applications").readlink() == Path("/Applications"),
                "Applications link missing",
            )
            check(
                (mount / APP).is_dir() and not (mount / APP).is_symlink(), "Standalone app missing"
            )
            run("/usr/bin/ditto", mount / APP, app)
        finally:
            run("/usr/bin/hdiutil", "detach", mount)
        verify_app(app, tag)
        yield app


def has_ticket(path):
    # stapler uses EX_NOINPUT / EX_DATAERR for absent tickets. Never ignore service errors.
    result = run(
        "/usr/bin/xcrun", "stapler", "validate", path, ok=(0, os.EX_NOINPUT, os.EX_DATAERR)
    )
    return result.returncode == 0


def check_app_ticket(app):
    run("/usr/bin/xcrun", "stapler", "validate", app)
    run("/usr/bin/syspolicy_check", "distribution", app)


def prepare_final(source, final, tag):
    """Preserve the first notarized image and staple only its detached, verified app copy."""
    check(final.resolve() == final and (not final.exists() or final.is_file()),
          "Unsafe final image or symlink")
    submission = final.with_suffix(".submission.json")
    check(
        not submission.is_symlink() and (not submission.exists() or final.is_file()),
        "Invalid or orphaned final submission record",
    )
    digest = sha256(source)
    with relocated_app(source, tag, notarized=True) as app:
        check(sha256(source) == digest, "Source changed during extraction")
        if has_ticket(app):
            check(not final.parent.exists(), "Conflicting final image. Use verify to check it.")
            return None
        # The signed executable seals the original bundle resources. Stapling must preserve it.
        binary = sha256(app / "Contents/MacOS/RawMemoryApp")
        if not final.exists():
            ticket = app / "Contents/CodeResources"
            check(not ticket.exists() and not ticket.is_symlink(), "Invalid existing app ticket")
            check(pins() in identities(), "Approved Developer ID Application identity unavailable")
            run("/usr/bin/xcrun", "stapler", "staple", app)
            verify_app(app, tag)
            check_app_ticket(app)
            final.parent.mkdir(mode=0o700, exist_ok=True)
            package_image(app, final)
        return binary


def verify_image(dmg, tag, *, notarized, initial=False, expected_binary=None):
    with relocated_app(dmg, tag, notarized=notarized) as app:
        if expected_binary:
            check(
                sha256(app / "Contents/MacOS/RawMemoryApp") == expected_binary,
                "Final image does not contain the original signed application",
            )
        if not initial:
            check_app_ticket(app)
        if notarized:
            run("/usr/sbin/spctl", "--assess", "--type", "execute", app)
        home = app.parent.parent / "home"
        home.mkdir()
        check_engine(app, home)
        verify_app(app, tag)


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def receipt(dmg, tag):
    # Only a release operator can opt into this step, after publication and fresh-Mac testing.
    check(dmg.name == f"RawMemory-Standalone-{tag}-darwin-arm64.dmg", "Wrong asset name")
    url = f"https://github.com/rawmemory/raw-memory/releases/download/{tag}/{dmg.name}"
    size = dmg.stat().st_size
    digest = sha256(dmg)
    with tempfile.TemporaryDirectory() as tmp:
        fetched = Path(tmp) / "published.dmg"
        run(
            "/usr/bin/curl",
            "-q",
            "--fail",
            "--location",
            "--silent",
            "--proto",
            "=https",
            "--proto-redir",
            "=https",
            "--max-filesize",
            str(size),
            "--max-time",
            "150",
            "--output",
            fetched,
            url,
        )
        check(
            fetched.stat().st_size == size and sha256(fetched) == digest, "Published bytes mismatch"
        )
    return {
        "schema": 1,
        "release": tag,
        "asset": dmg.name,
        "bytes": size,
        "sha256": digest,
        "checks": CHECKS,
        "approved": True,
    }


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "action", choices=("doctor", "sign", "notarize", "finalize", "verify", "site-receipt")
    )
    parser.add_argument("--submit-to-apple", action="store_true")
    parser.add_argument("--approve-download", action="store_true")
    args = parser.parse_args(argv)
    check(sys.platform == "darwin" and platform.machine() == "arm64", "Apple silicon Mac required")
    tag = version()
    if args.action == "doctor":
        return doctor(tag)
    check_release(tag)
    folder = ROOT / "dist/private-standalone" / tag
    check(folder.resolve() == folder, "Candidate directory cannot contain symlinks")
    dmg = folder / f"RawMemory-Standalone-{tag}-darwin-arm64.dmg"
    final = folder / "final" / dmg.name
    check(final.resolve() == final, "Final image path cannot contain symlinks")
    if args.action == "sign":
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        check(
            not dmg.exists() and not dmg.is_symlink() and not final.parent.exists(),
            "Existing candidate preserved",
        )
        prepare(dmg, tag)
        print("Private signed candidate only. No submission or website approval.")
        return 0
    source = dmg
    if args.action in ("verify", "site-receipt") and final.parent.exists():
        dmg = final
    check(dmg.is_file() and not dmg.is_symlink() and dmg.stat().st_nlink == 1,
          "Missing private candidate or unsafe link")
    if args.action == "site-receipt":
        check(args.approve_download, "Explicit --approve-download required after release approval")
    initial = args.action == "notarize"
    binary = None
    if dmg == final:
        # A later verification is a new process. Recover the original binary
        # identity from the first notarized image before executing the final app.
        check(source.is_file() and source.resolve() == source and source.stat().st_nlink == 1,
              "Missing signed source or unsafe link")
        original = sha256(source)
        with relocated_app(source, tag, notarized=True) as app:
            binary = sha256(app / "Contents/MacOS/RawMemoryApp")
        check(sha256(source) == original, "Source changed during verification")
    if initial or args.action == "finalize":
        check(args.submit_to_apple, "Explicit --submit-to-apple required for external upload")
        pins()
        notary_auth()
        if not initial:
            binary = prepare_final(dmg, final, tag)
            if binary:
                dmg = final
        if initial or binary:
            check(dmg.resolve() == dmg and dmg.is_file() and dmg.stat().st_nlink == 1,
                  "Unsafe candidate for notarization")
            digest = sha256(dmg)
            verify_image(dmg, tag, notarized=False, initial=initial, expected_binary=binary)
            check(digest == sha256(dmg), "Candidate changed before notarization")
            if not has_ticket(dmg):
                notarize(dmg)
    digest = sha256(dmg)
    verify_image(dmg, tag, notarized=True, initial=initial, expected_binary=binary)
    check(digest == sha256(dmg), "Candidate changed during verification")
    if initial:
        print(
            "Initial DMG notarized. Run finalize --submit-to-apple if authorized to send the final DMG."
        )
        return 0
    if args.action == "site-receipt":
        record = receipt(dmg, tag)
        check(digest == record["sha256"], "Candidate changed before publication check")
        with (dmg.parent / "standalone-release.json").open("x", encoding="utf-8") as file:
            json.dump(record, file, indent=2)
            file.write("\n")
    print(f"Verified {dmg.name}  SHA-256 {sha256(dmg)}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except _ReleaseError as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
    except Exception:
        print("Candidate check failed", file=sys.stderr)
        sys.exit(1)
