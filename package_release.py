#!/usr/bin/env python3
"""Whitelist-based zero-dependency release packager & offline smoke verifier for clhub."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile

import upgrade

REPO_DIR = Path(__file__).resolve().parent
DEFAULT_OUTPUT_ROOT = REPO_DIR / "dist"

RELEASE_FILES: tuple[str, ...] = (
    "CHANGELOG.md",
    "LICENSE",
    "README.md",
    "VERSION",
    "agy-account-statusline.sh",
    "bridge.py",
    "clhub",
    "clhub-statusline.sh",
    "clhub_bridge/__init__.py",
    "clhub_bridge/agy_accounts.py",
    "clhub_bridge/agy_rotation.py",
    "clhub_bridge/agy_usage.py",
    "clhub_bridge/alerts.py",
    "clhub_bridge/breaker.py",
    "clhub_bridge/budget.py",
    "clhub_bridge/clhub-icon.png",
    "clhub_bridge/dashboard.py",
    "clhub_bridge/endpoints.py",
    "clhub_bridge/ingress.py",
    "clhub_bridge/ledger.py",
    "clhub_bridge/ops.py",
    "clhub_bridge/orchestrator.py",
    "clhub_bridge/ping.py",
    "clhub_bridge/pricing.py",
    "clhub_bridge/router.py",
    "clhub_bridge/telemetry.py",
    "clhub_bridge/tool_args.py",
    "clhub_bridge/transformers.py",
    "clhub_bridge/upstream.py",
    "compatibility.json",
    "config_snapshot.py",
    "doctor.py",
    "install.sh",
    "model_sync.py",
    "profile_sync.py",
    "providers.json",
    "sidecar_server.py",
    "test_governance_boundaries.py",
    "uninstall.sh",
    "upgrade.py",
)

# Minimal read-only sidecar bundle for desktop HUD consumers (e.g. rex-quota).
# Strictly excludes bridge.py, install.sh, upgrade.py, CLI wrappers, and any
# mutation/credential modules.
SIDECAR_FILES: tuple[str, ...] = (
    "LICENSE",
    "VERSION",
    "clhub_bridge/__init__.py",
    "clhub_bridge/agy_accounts.py",
    "clhub_bridge/agy_rotation.py",
    "clhub_bridge/agy_usage.py",
    "clhub_bridge/ledger.py",
    "providers.json",
    "sidecar_server.py",
)

EXECUTABLE_FILES: frozenset[str] = frozenset(
    {
        "agy-account-statusline.sh",
        "bridge.py",
        "clhub",
        "clhub-statusline.sh",
        "config_snapshot.py",
        "doctor.py",
        "install.sh",
        "model_sync.py",
        "profile_sync.py",
        "sidecar_server.py",
        "uninstall.sh",
        "upgrade.py",
    }
)

FORBIDDEN_PATH_PARTS: frozenset[str] = frozenset(
    {
        ".git",
        "__pycache__",
        "artifacts",
        "dist",
        "keys",
        "temp_images",
    }
)

FORBIDDEN_SUFFIXES: tuple[str, ...] = (".log", ".pyc", ".pyo", ".key", ".token", ".pid")

EXPECTED_BIN_ALIASES: tuple[str, ...] = (
    "clhub",
    "clagy",
    "clds",
    "clza",
    "clki",
    "clqw",
    "clgr",
    "clmi",
    "clmm",
    "clol",
    "clge",
)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def validate_release_inputs(repo_dir: Path = REPO_DIR) -> tuple[str, dict, list[str]]:
    """Validate VERSION, compatibility.json, providers.json, and whitelisted files."""
    version_file = repo_dir / "VERSION"
    if not version_file.is_file():
        raise ValueError(f"Missing VERSION file in {repo_dir}")
    version = upgrade.normalize_semver(version_file.read_text(encoding="utf-8").strip())
    if not version:
        raise ValueError("VERSION does not contain a valid semver string")

    manifest = upgrade.load_local_manifest(repo_dir)
    manifest_latest = manifest["clhub"]["latest"]
    if manifest_latest != version:
        raise ValueError(
            f"Version mismatch: VERSION is {version} but compatibility.json clhub.latest is {manifest_latest}"
        )

    providers_path = repo_dir / "providers.json"
    providers_data = json.loads(providers_path.read_text(encoding="utf-8"))
    providers = providers_data.get("providers")
    if not isinstance(providers, list) or not providers:
        raise ValueError("providers.json must contain a non-empty 'providers' list")
    for p in providers:
        if not isinstance(p, dict) or not p.get("id") or not p.get("protocol"):
            raise ValueError(f"Invalid provider entry in providers.json: {p!r}")

    missing = [rel for rel in RELEASE_FILES if not (repo_dir / rel).is_file()]
    if missing:
        raise ValueError(f"Missing whitelisted release files: {', '.join(missing)}")

    missing_sidecar = [rel for rel in SIDECAR_FILES if not (repo_dir / rel).is_file()]
    if missing_sidecar:
        raise ValueError(f"Missing whitelisted sidecar files: {', '.join(missing_sidecar)}")

    return version, manifest, sorted(RELEASE_FILES)


def _check_archive_members(members: list[str], top_dir: str, expected_files: list[str]) -> None:
    expected_set = {f"{top_dir}/{rel}" for rel in expected_files}
    file_members: set[str] = set()
    for name in members:
        clean = name.rstrip("/")
        if not clean:
            continue
        parts = Path(clean).parts
        if any(part in FORBIDDEN_PATH_PARTS for part in parts):
            raise RuntimeError(f"Forbidden directory/path found in archive: {name}")
        if any(clean.endswith(sfx) for sfx in FORBIDDEN_SUFFIXES) or Path(clean).name.startswith(".env"):
            raise RuntimeError(f"Forbidden file found in archive: {name}")
        if not name.endswith("/"):
            file_members.add(clean)

    missing = sorted(expected_set - file_members)
    extra = sorted(file_members - expected_set)
    if missing:
        raise RuntimeError(f"Archive missing expected files: {', '.join(missing)}")
    if extra:
        raise RuntimeError(f"Archive contains unexpected files: {', '.join(extra)}")


def _build_tar_gz(repo_dir: Path, archive_path: Path, top_dir: str, files: list[str]) -> None:
    fixed_mtime = int(datetime.now(timezone.utc).timestamp())
    with tarfile.open(archive_path, "w:gz") as tf:
        for rel in files:
            src = repo_dir / rel
            arcname = f"{top_dir}/{rel}"
            info = tf.gettarinfo(str(src), arcname=arcname)
            info.uid = 0
            info.gid = 0
            info.uname = "root"
            info.gname = "root"
            info.mtime = fixed_mtime
            info.mode = 0o755 if rel in EXECUTABLE_FILES else 0o644
            with src.open("rb") as f:
                tf.addfile(info, f)


def _build_zip(repo_dir: Path, archive_path: Path, top_dir: str, files: list[str]) -> None:
    now = datetime.now(timezone.utc)
    zip_time = (now.year, now.month, now.day, now.hour, now.minute, now.second - (now.second % 2))
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel in files:
            src = repo_dir / rel
            arcname = f"{top_dir}/{rel}"
            zi = zipfile.ZipInfo(filename=arcname, date_time=zip_time)
            zi.compress_type = zipfile.ZIP_DEFLATED
            mode = 0o755 if rel in EXECUTABLE_FILES else 0o644
            zi.create_system = 3  # Unix
            zi.external_attr = (stat.S_IFREG | mode) << 16
            zf.writestr(zi, src.read_bytes())


def build_release(
    *,
    repo_dir: Path = REPO_DIR,
    output_dir: Path | None = None,
) -> dict:
    """Build whitelisted full archives, read-only sidecar tarball, compatibility.json, SHA256SUMS, and release-manifest.json."""
    version, manifest, files = validate_release_inputs(repo_dir)
    top_dir = f"clhub-v{version}"
    sidecar_top_dir = f"clhub-sidecar-v{version}"
    sidecar_files = sorted(SIDECAR_FILES)
    out_dir = output_dir or (DEFAULT_OUTPUT_ROOT / f"v{version}")
    out_dir.mkdir(parents=True, exist_ok=True)

    tar_path = out_dir / f"{top_dir}.tar.gz"
    zip_path = out_dir / f"{top_dir}.zip"
    sidecar_tar_path = out_dir / f"{sidecar_top_dir}.tar.gz"
    compat_out = out_dir / "compatibility.json"
    sums_path = out_dir / "SHA256SUMS"
    meta_path = out_dir / "release-manifest.json"

    _build_tar_gz(repo_dir, tar_path, top_dir, files)
    _build_zip(repo_dir, zip_path, top_dir, files)
    _build_tar_gz(repo_dir, sidecar_tar_path, sidecar_top_dir, sidecar_files)
    shutil.copyfile(repo_dir / "compatibility.json", compat_out)

    artifacts = [tar_path, zip_path, sidecar_tar_path, compat_out]
    hashes: dict[str, str] = {}
    sum_lines: list[str] = []
    for art in artifacts:
        digest = sha256_file(art)
        hashes[art.name] = digest
        sum_lines.append(f"{digest}  {art.name}")
    sums_path.write_text("\n".join(sum_lines) + "\n", encoding="utf-8")

    summary = {
        "version": version,
        "top_dir": top_dir,
        "sidecar_top_dir": sidecar_top_dir,
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "claude_cli_recommended": manifest["claude_cli"]["recommended"],
        "output_dir": str(out_dir),
        "file_count": len(files),
        "files": files,
        "sidecar_file_count": len(sidecar_files),
        "sidecar_files": sidecar_files,
        "artifacts": {
            art.name: {
                "size_bytes": art.stat().st_size,
                "sha256": hashes[art.name],
            }
            for art in artifacts
        },
    }
    meta_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return summary


def verify_release(
    *,
    output_dir: Path,
    version: str,
) -> list[str]:
    """Extract built archives in isolated temp dirs and run offline install + governance smoke checks."""
    checks: list[str] = []
    top_dir = f"clhub-v{version}"
    sidecar_top_dir = f"clhub-sidecar-v{version}"
    tar_path = output_dir / f"{top_dir}.tar.gz"
    zip_path = output_dir / f"{top_dir}.zip"
    sidecar_tar_path = output_dir / f"{sidecar_top_dir}.tar.gz"
    compat_path = output_dir / "compatibility.json"
    sums_path = output_dir / "SHA256SUMS"

    expected_files = sorted(RELEASE_FILES)
    expected_sidecar_files = sorted(SIDECAR_FILES)

    # 1. Verify SHA256SUMS integrity
    sum_lines = [ln.strip() for ln in sums_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    parsed_sums: dict[str, str] = {}
    for line in sum_lines:
        digest, name = line.split(None, 1)
        parsed_sums[name.strip()] = digest.strip()
    for art in (tar_path, zip_path, sidecar_tar_path, compat_path):
        actual = sha256_file(art)
        if parsed_sums.get(art.name) != actual:
            raise RuntimeError(f"SHA256 mismatch for {art.name}: expected {parsed_sums.get(art.name)}, got {actual}")
    checks.append(f"[OK] SHA256SUMS verified ({len(parsed_sums)} artifacts)")

    # 2. Verify archive member lists strictly match whitelists
    with tarfile.open(tar_path, "r:gz") as tf:
        _check_archive_members(tf.getnames(), top_dir, expected_files)
    with zipfile.ZipFile(zip_path, "r") as zf:
        _check_archive_members(zf.namelist(), top_dir, expected_files)
    with tarfile.open(sidecar_tar_path, "r:gz") as tf:
        _check_archive_members(tf.getnames(), sidecar_top_dir, expected_sidecar_files)
    checks.append(
        f"[OK] archive whitelists verified ({len(expected_files)} full, {len(expected_sidecar_files)} sidecar)"
    )

    # 3. Isolated extract + install.sh + offline CLI + governance test
    with tempfile.TemporaryDirectory(prefix="clhub-release-smoke-") as tmp:
        tmp_path = Path(tmp)
        extract_dir = tmp_path / "extract"
        fake_home = tmp_path / "home"
        extract_dir.mkdir()
        fake_home.mkdir()

        with tarfile.open(tar_path, "r:gz") as tf:
            tf.extractall(extract_dir)

        pkg_root = extract_dir / top_dir
        env = dict(os.environ)
        env["HOME"] = str(fake_home)
        env["CLHUB_OFFLINE"] = "1"
        env["CLHUB_DISABLE_UPDATE_CHECK"] = "1"

        res_install = subprocess.run(
            ["bash", str(pkg_root / "install.sh")],
            cwd=str(pkg_root),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if res_install.returncode != 0:
            raise RuntimeError(f"install.sh failed: {(res_install.stderr or res_install.stdout).strip()}")

        bin_dir = fake_home / ".local" / "bin"
        missing_bins = [alias for alias in EXPECTED_BIN_ALIASES if not (bin_dir / alias).exists()]
        if missing_bins:
            raise RuntimeError(f"install.sh did not create expected symlinks: {', '.join(missing_bins)}")
        checks.append(f"[OK] isolated install.sh created {len(EXPECTED_BIN_ALIASES)} CLI aliases")

        clhub_installed = str(bin_dir / "clhub")
        res_ver = subprocess.run(
            [clhub_installed, "version", "--json"],
            cwd=str(pkg_root),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if res_ver.returncode != 0:
            raise RuntimeError(f"clhub version --json failed: {res_ver.stderr.strip()}")
        ver_data = json.loads(res_ver.stdout)
        if ver_data["clhub"]["current"] != version:
            raise RuntimeError(f"Expected installed version {version}, got {ver_data['clhub']['current']}")
        checks.append(f"[OK] clhub version --json -> {version}")

        res_list = subprocess.run(
            [clhub_installed, "list", "--json"],
            cwd=str(pkg_root),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if res_list.returncode != 0:
            raise RuntimeError(f"clhub list --json failed: {res_list.stderr.strip()}")
        list_data = json.loads(res_list.stdout)
        if not isinstance(list_data.get("providers"), list) or not list_data["providers"]:
            raise RuntimeError("clhub list --json returned empty providers")
        checks.append(f"[OK] clhub list --json ({len(list_data['providers'])} providers)")

        res_gov = subprocess.run(
            [sys.executable, "-m", "unittest", "test_governance_boundaries.py"],
            cwd=str(pkg_root),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if res_gov.returncode != 0:
            raise RuntimeError(
                f"test_governance_boundaries.py failed in extracted package:\n{res_gov.stderr or res_gov.stdout}"
            )
        checks.append("[OK] extracted package passed test_governance_boundaries.py")

        # 4. Isolated extract + self-check of read-only sidecar bundle
        sidecar_extract = tmp_path / "sidecar_extract"
        sidecar_extract.mkdir()
        with tarfile.open(sidecar_tar_path, "r:gz") as tf:
            tf.extractall(sidecar_extract)
        sidecar_root = sidecar_extract / sidecar_top_dir
        res_sidecar = subprocess.run(
            [sys.executable, str(sidecar_root / "sidecar_server.py"), "--self-check"],
            cwd=str(sidecar_root),
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if res_sidecar.returncode != 0:
            raise RuntimeError(
                f"sidecar_server.py --self-check failed in isolated bundle:\n{res_sidecar.stderr or res_sidecar.stdout}"
            )
        sidecar_check = json.loads(res_sidecar.stdout)
        if (
            sidecar_check.get("status") != "ok"
            or sidecar_check.get("mode") != "readonly_sidecar"
            or sidecar_check.get("version") != version
            or int(sidecar_check.get("schema_version", 0)) < 2
        ):
            raise RuntimeError(f"Unexpected sidecar --self-check payload: {sidecar_check!r}")
        checks.append(
            f"[OK] isolated sidecar bundle passed sidecar_server.py --self-check (schema v{sidecar_check['schema_version']})"
        )

    return checks


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="package_release.py",
        description="Build and verify whitelisted clhub release packages.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Destination directory for release artifacts (default: dist/v<VERSION>)",
    )
    parser.add_argument(
        "--skip-verify",
        action="store_true",
        help="Skip isolated extraction and offline smoke tests",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print release summary as JSON",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    summary = build_release(repo_dir=REPO_DIR, output_dir=args.output_dir)
    out_dir = Path(summary["output_dir"])
    checks: list[str] = []
    if not args.skip_verify:
        checks = verify_release(output_dir=out_dir, version=summary["version"])

    if args.json:
        payload = dict(summary)
        payload["verification_checks"] = checks
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    print(f"=== clhub v{summary['version']} Release Built ===")
    print(f"Output dir : {out_dir}")
    print(f"Files      : {summary['file_count']} whitelisted files")
    for name, info in summary["artifacts"].items():
        print(f"  - {name} ({info['size_bytes']} bytes, sha256={info['sha256'][:16]}...)")
    for line in checks:
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
