#!/usr/bin/env python3
"""Compatibility manifest, update notices, and safe upgrade manager for clhub."""

from __future__ import annotations

import argparse
from datetime import datetime
import fcntl
import hashlib
import json
import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent
VERSION_FILE = REPO_DIR / "VERSION"
LOCAL_MANIFEST_FILE = REPO_DIR / "compatibility.json"
DEFAULT_MANIFEST_URL = "https://www.huanghao.ink/downloads/clhub/compatibility.json"
GITHUB_FALLBACK_MANIFEST_URL = (
    "https://raw.githubusercontent.com/huangzigen666/claude-provider-hub/main/compatibility.json"
)
DEFAULT_CACHE_FILE = Path.home() / ".config" / "clhub" / "compatibility_cache.json"
DEFAULT_TTL_SECONDS = 24 * 3600
ALLOWED_CLAUDE_PACKAGES = {"@anthropic-ai/claude-code"}

AUTO_UPDATE_LABEL = "com.clhub.auto-update"
DEFAULT_AUTO_UPDATE_STATE_FILE = Path.home() / ".config" / "clhub" / "auto_update_state.json"
DEFAULT_AUTO_UPDATE_LOCK_FILE = Path.home() / ".config" / "clhub" / "auto_update.lock"
DEFAULT_AUTO_UPDATE_LOG_FILE = Path.home() / "Library" / "Logs" / "clhub-auto-update.log"
DEFAULT_LAUNCH_AGENT_PLIST = Path.home() / "Library" / "LaunchAgents" / f"{AUTO_UPDATE_LABEL}.plist"
DEFAULT_AUTO_UPDATE_HOUR = 4
DEFAULT_AUTO_UPDATE_MINUTE = 15
DEFAULT_BRIDGE_PORT = 58488
CORE_REGRESSION_TESTS = (
    "test_governance_boundaries",
    "test_cli_transport",
    "test_thinking_fallback",
    "test_auto_mode",
    "test_v03_p0",
)

SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?$")
VERSION_IN_OUTPUT_RE = re.compile(r"\b(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)\b")
BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")

ARCHIVE_REQUIRED_FILES = (
    "VERSION",
    "clhub",
    "compatibility.json",
    "providers.json",
    "install.sh",
    "upgrade.py",
)
ARCHIVE_FORBIDDEN_DIRS = {
    ".git",
    "__pycache__",
    "artifacts",
    "dist",
    "keys",
    "temp_images",
    ".pytest_cache",
    ".mypy_cache",
}
ARCHIVE_FORBIDDEN_NAMES = {
    ".env",
    ".env.local",
    ".env.production",
    "bridge_token",
    "bridge_debug.log",
    ".DS_Store",
    ".claude.json",
}
ARCHIVE_FORBIDDEN_SUFFIXES = (".key", ".token", ".log", ".pid", ".pyc", ".pyo")
ARCHIVE_EXECUTABLE_FILES = {
    "clhub",
    "install.sh",
    "upgrade.py",
    "bridge.py",
    "profile_sync.py",
    "model_sync.py",
    "config_snapshot.py",
    "doctor.py",
    "package_release.py",
}
ARCHIVE_MAX_FILES = 500
ARCHIVE_MAX_TOTAL_BYTES = 50 * 1024 * 1024
ARCHIVE_MAX_DOWNLOAD_BYTES = 25 * 1024 * 1024
SHA256SUMS_MAX_BYTES = 256 * 1024
ARCHIVE_SUPPORTED_SUFFIXES = (".tar.gz", ".tgz", ".tar", ".zip")
DEFAULT_ALLOWED_DOWNLOAD_HOSTS = frozenset(
    {
        "www.huanghao.ink",
        "huanghao.ink",
        "feed.huanghao.ink",
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "raw.githubusercontent.com",
        "127.0.0.1",
        "localhost",
    }
)


def parse_semver(raw: str) -> tuple[int, int, int, tuple[tuple[int, object], ...]] | None:
    if not isinstance(raw, str):
        return None
    m = SEMVER_RE.match(raw.strip())
    if not m:
        return None
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    pre_raw = m.group(4)
    if not pre_raw:
        return (major, minor, patch, ())
    parts: list[tuple[int, object]] = []
    for token in pre_raw.split("."):
        if token.isdigit():
            parts.append((0, int(token)))
        else:
            parts.append((1, token))
    return (major, minor, patch, tuple(parts))


def normalize_semver(raw: str) -> str | None:
    if not isinstance(raw, str):
        return None
    m = SEMVER_RE.match(raw.strip())
    if not m:
        return None
    base = f"{int(m.group(1))}.{int(m.group(2))}.{int(m.group(3))}"
    return f"{base}-{m.group(4)}" if m.group(4) else base


def compare_semver(a: str, b: str) -> int:
    pa = parse_semver(a)
    pb = parse_semver(b)
    if pa is None or pb is None:
        raise ValueError(f"Invalid semver comparison: {a!r} vs {b!r}")
    if pa[:3] != pb[:3]:
        return -1 if pa[:3] < pb[:3] else 1
    pre_a, pre_b = pa[3], pb[3]
    if not pre_a and not pre_b:
        return 0
    if not pre_a:
        return 1
    if not pre_b:
        return -1
    return -1 if pre_a < pre_b else (1 if pre_a > pre_b else 0)


def read_local_clhub_version(repo_dir: Path = REPO_DIR) -> str:
    vf = repo_dir / "VERSION"
    if vf.is_file():
        ver = normalize_semver(vf.read_text(encoding="utf-8").strip())
        if ver:
            return ver
    return "0.0.0"


def validate_manifest(data: object) -> dict:
    if not isinstance(data, dict):
        raise ValueError("Manifest must be a JSON object")
    if data.get("schema_version") != 1:
        raise ValueError(f"Unsupported manifest schema_version: {data.get('schema_version')!r}")

    clhub = data.get("clhub")
    claude_cli = data.get("claude_cli")
    if not isinstance(clhub, dict) or not isinstance(claude_cli, dict):
        raise ValueError("Manifest missing required 'clhub' or 'claude_cli' sections")

    clhub_latest = normalize_semver(str(clhub.get("latest", "")))
    clhub_min = normalize_semver(str(clhub.get("min_supported", clhub_latest or "")))
    if not clhub_latest or not clhub_min:
        raise ValueError("Manifest has invalid clhub semver")

    pkg = claude_cli.get("package")
    if pkg not in ALLOWED_CLAUDE_PACKAGES:
        raise ValueError(f"Disallowed claude_cli package: {pkg!r}")

    rec = normalize_semver(str(claude_cli.get("recommended", "")))
    min_sup = normalize_semver(str(claude_cli.get("min_supported", "")))
    if not rec or not min_sup:
        raise ValueError("Manifest has invalid claude_cli semver")

    raw_blocked = claude_cli.get("blocked", [])
    if not isinstance(raw_blocked, list):
        raise ValueError("Manifest claude_cli.blocked must be a list")
    blocked: list[str] = []
    for item in raw_blocked:
        norm = normalize_semver(str(item))
        if not norm:
            raise ValueError(f"Manifest contains invalid blocked version: {item!r}")
        blocked.append(norm)

    reasons = claude_cli.get("blocked_reasons", {})
    if not isinstance(reasons, dict):
        reasons = {}

    branch = str(clhub.get("branch", "main")) or "main"
    if not BRANCH_RE.match(branch) or ".." in branch:
        raise ValueError(f"Invalid branch name in manifest: {branch!r}")

    return {
        "schema_version": 1,
        "updated_at": str(data.get("updated_at", "")),
        "clhub": {
            "latest": clhub_latest,
            "min_supported": clhub_min,
            "repo_url": str(clhub.get("repo_url", "")),
            "branch": branch,
            "release_url": str(clhub.get("release_url", "")),
            "release_notes": str(clhub.get("release_notes", "")),
        },
        "claude_cli": {
            "package": pkg,
            "recommended": rec,
            "min_supported": min_sup,
            "blocked": blocked,
            "blocked_reasons": {str(k): str(v) for k, v in reasons.items()},
        },
    }


def get_manifest_url() -> str:
    if "CLHUB_COMPAT_URL" in os.environ:
        return os.environ["CLHUB_COMPAT_URL"].strip()
    return DEFAULT_MANIFEST_URL


def get_manifest_urls() -> list[str]:
    if "CLHUB_COMPAT_URL" in os.environ:
        override = os.environ["CLHUB_COMPAT_URL"].strip()
        return [override] if override else []
    urls = [DEFAULT_MANIFEST_URL]
    if GITHUB_FALLBACK_MANIFEST_URL and GITHUB_FALLBACK_MANIFEST_URL not in urls:
        urls.append(GITHUB_FALLBACK_MANIFEST_URL)
    return urls


def validate_manifest_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme == "https":
        return url
    if parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost"):
        return url
    raise ValueError(f"Refusing insecure manifest URL scheme: {url!r}")


def get_cache_file() -> Path:
    override = os.environ.get("CLHUB_COMPAT_CACHE_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    return DEFAULT_CACHE_FILE


def get_ttl_seconds() -> int:
    raw = os.environ.get("CLHUB_UPDATE_CHECK_TTL", "").strip()
    if raw:
        try:
            val = int(raw)
            if val >= 0:
                return val
        except ValueError:
            pass
    return DEFAULT_TTL_SECONDS


def load_local_manifest(repo_dir: Path = REPO_DIR) -> dict:
    path = repo_dir / "compatibility.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    return validate_manifest(data)


def read_cache(cache_file: Path | None = None) -> tuple[dict | None, float | None]:
    path = cache_file or get_cache_file()
    if not path.is_file():
        return None, None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        fetched_at = float(payload.get("fetched_at", 0))
        manifest = validate_manifest(payload.get("manifest"))
        return manifest, fetched_at
    except Exception:
        return None, None


def write_cache(manifest: dict, source_url: str, cache_file: Path | None = None) -> None:
    path = cache_file or get_cache_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    payload = {
        "fetched_at": time.time(),
        "source_url": source_url,
        "manifest": manifest,
    }
    fd, tmp_name = tempfile.mkstemp(prefix=".compat-cache-", dir=str(path.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _parse_raw_github_url(url: str) -> tuple[str, str, str, str] | None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != "raw.githubusercontent.com":
        return None
    parts = [seg for seg in parsed.path.split("/") if seg]
    if len(parts) < 4 or any(seg in (".", "..") for seg in parts):
        return None
    owner, repo, ref = parts[0], parts[1], parts[2]
    file_path = "/".join(parts[3:])
    if not BRANCH_RE.match(ref):
        return None
    return owner, repo, ref, file_path


def _fetch_github_manifest_via_gh(
    owner: str, repo: str, ref: str, file_path: str, timeout: float
) -> bytes | None:
    gh_bin = shutil.which("gh")
    if not gh_bin:
        return None
    endpoint = f"repos/{owner}/{repo}/contents/{file_path}?ref={urllib.parse.quote(ref, safe='')}"
    try:
        res = subprocess.run(
            [gh_bin, "api", endpoint, "-H", "Accept: application/vnd.github.raw"],
            capture_output=True,
            timeout=max(timeout, 5.0),
            check=False,
        )
        if res.returncode == 0 and res.stdout:
            return res.stdout[: 256 * 1024]
    except Exception:
        pass
    return None


def _fetch_github_manifest_via_git(
    repo_dir: Path, ref: str, file_path: str, timeout: float
) -> bytes | None:
    git_bin = shutil.which("git")
    if not git_bin or not (repo_dir / ".git").exists() or not BRANCH_RE.match(ref):
        return None
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        fetch = subprocess.run(
            [git_bin, "-C", str(repo_dir), "fetch", "--quiet", "origin", ref],
            capture_output=True,
            timeout=max(timeout, 10.0),
            env=env,
            check=False,
        )
        if fetch.returncode != 0:
            return None
        show = subprocess.run(
            [git_bin, "-C", str(repo_dir), "show", f"origin/{ref}:{file_path}"],
            capture_output=True,
            timeout=5.0,
            env=env,
            check=False,
        )
        if show.returncode == 0 and show.stdout:
            return show.stdout[: 256 * 1024]
    except Exception:
        pass
    return None


def fetch_remote_manifest(url: str, timeout: float = 5.0, repo_dir: Path | None = REPO_DIR) -> dict:
    safe_url = validate_manifest_url(url)
    gh_parts = _parse_raw_github_url(safe_url)
    headers = {"User-Agent": f"clhub/{read_local_clhub_version()}"}
    if gh_parts is not None:
        token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(safe_url, headers=headers)
    raw: bytes | None = None
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(256 * 1024)
    except urllib.error.HTTPError as err:
        if gh_parts is not None and err.code in (401, 403, 404):
            raw = _fetch_github_manifest_via_gh(*gh_parts, timeout=timeout)
            if (
                raw is None
                and repo_dir is not None
                and safe_url in (DEFAULT_MANIFEST_URL, GITHUB_FALLBACK_MANIFEST_URL)
            ):
                raw = _fetch_github_manifest_via_git(repo_dir, gh_parts[2], gh_parts[3], timeout=timeout)
        if raw is None:
            raise
    data = json.loads(raw.decode("utf-8"))
    return validate_manifest(data)


def load_manifest(
    *,
    refresh: bool = False,
    offline: bool = False,
    allow_network: bool = True,
    repo_dir: Path = REPO_DIR,
    cache_file: Path | None = None,
    timeout: float = 5.0,
) -> tuple[dict, str, str | None]:
    """Return (manifest, source, fetch_error). source in {'remote', 'cache', 'local'}."""
    urls = get_manifest_urls()
    cached_manifest, fetched_at = read_cache(cache_file)
    ttl = get_ttl_seconds()
    cache_fresh = (
        cached_manifest is not None
        and fetched_at is not None
        and (time.time() - fetched_at) <= ttl
    )

    if not refresh and cache_fresh:
        return cached_manifest, "cache", None

    fetch_error: str | None = None
    if allow_network and not offline and urls:
        errors: list[str] = []
        for url in urls:
            try:
                remote = fetch_remote_manifest(url, timeout=timeout, repo_dir=repo_dir)
                try:
                    write_cache(remote, url, cache_file)
                except OSError:
                    pass
                return remote, "remote", None
            except Exception as err:
                errors.append(f"{url}: {err}")
        fetch_error = "; ".join(errors)

    if cached_manifest is not None:
        return cached_manifest, "cache", fetch_error

    return load_local_manifest(repo_dir), "local", fetch_error


def _detect_npm_prefix_from_path(real_path: str) -> str | None:
    marker = f"{os.sep}lib{os.sep}node_modules{os.sep}@anthropic-ai{os.sep}claude-code"
    if marker in real_path:
        prefix = real_path.split(marker, 1)[0]
        return prefix or os.sep
    win_marker = f"{os.sep}node_modules{os.sep}@anthropic-ai{os.sep}claude-code"
    if win_marker in real_path:
        prefix = real_path.split(win_marker, 1)[0]
        return prefix or os.sep
    return None


def _get_default_npm_prefix() -> str | None:
    npm_bin = shutil.which("npm")
    if not npm_bin:
        return None
    try:
        res = subprocess.run(
            [npm_bin, "prefix", "-g"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if res.returncode == 0:
            out = res.stdout.strip()
            if out:
                return os.path.realpath(out)
    except Exception:
        pass
    return None


def _read_npm_package_version(real_path: str) -> str | None:
    for marker in (
        f"{os.sep}lib{os.sep}node_modules{os.sep}@anthropic-ai{os.sep}claude-code",
        f"{os.sep}node_modules{os.sep}@anthropic-ai{os.sep}claude-code",
    ):
        if marker in real_path:
            pkg_root = real_path.split(marker, 1)[0] + marker
            pkg_json = Path(pkg_root) / "package.json"
            if pkg_json.is_file():
                try:
                    meta = json.loads(pkg_json.read_text(encoding="utf-8"))
                    if meta.get("name") == "@anthropic-ai/claude-code":
                        return normalize_semver(str(meta.get("version", "")))
                except Exception:
                    return None
    return None


def detect_claude_cli(claude_bin: str | None = None, *, fast: bool = False) -> dict:
    bin_path = claude_bin or os.environ.get("CLHUB_CLAUDE_BIN", "").strip() or shutil.which("claude")
    if not bin_path or not os.path.exists(bin_path):
        return {
            "installed": False,
            "bin_path": None,
            "real_path": None,
            "version": None,
            "install_method": "missing",
            "npm_prefix": None,
        }

    real_path = os.path.realpath(bin_path)
    version = _read_npm_package_version(real_path) if fast else None
    if version is None:
        try:
            res = subprocess.run(
                [bin_path, "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            combined = (res.stdout or "") + "\n" + (res.stderr or "")
            m = VERSION_IN_OUTPUT_RE.search(combined)
            if m:
                version = normalize_semver(m.group(1))
        except Exception:
            pass

    npm_prefix = _detect_npm_prefix_from_path(real_path)
    if npm_prefix is not None:
        method = "npm"
    elif "/Cellar/" in real_path or "/opt/homebrew/" in real_path or "/homebrew/" in real_path:
        method = "homebrew"
    elif (
        "/claude/versions/" in real_path
        or "/.local/share/claude" in real_path
        or "/.claude/local" in real_path
    ):
        method = "native"
    else:
        method = "unknown"

    return {
        "installed": True,
        "bin_path": bin_path,
        "real_path": real_path,
        "version": version,
        "install_method": method,
        "npm_prefix": npm_prefix,
    }


def build_npm_install_cmd(package: str, target_version: str, claude_info: dict) -> list[str]:
    if package not in ALLOWED_CLAUDE_PACKAGES:
        raise ValueError(f"Disallowed package: {package!r}")
    norm = normalize_semver(target_version)
    if not norm:
        raise ValueError(f"Invalid target version: {target_version!r}")
    npm_bin = shutil.which("npm") or "npm"
    cmd = [npm_bin, "install", "-g"]
    detected_prefix = claude_info.get("npm_prefix")
    if detected_prefix:
        default_prefix = _get_default_npm_prefix()
        if not default_prefix or os.path.realpath(detected_prefix) != default_prefix:
            cmd.extend(["--prefix", detected_prefix])
    registry = os.environ.get("CLHUB_NPM_REGISTRY", "").strip()
    if registry:
        cmd.extend(["--registry", validate_manifest_url(registry)])
    cmd.append(f"{package}@{norm}")
    return cmd


def evaluate_compatibility(
    manifest: dict,
    claude_info: dict,
    clhub_current: str,
    manifest_source: str,
    fetch_error: str | None = None,
) -> dict:
    clhub_latest = manifest["clhub"]["latest"]
    clhub_min = manifest["clhub"]["min_supported"]
    clhub_update = compare_semver(clhub_current, clhub_latest) < 0
    clhub_below_min = compare_semver(clhub_current, clhub_min) < 0

    cc = manifest["claude_cli"]
    recommended = cc["recommended"]
    min_supported = cc["min_supported"]
    blocked = set(cc["blocked"])
    blocked_reasons = cc.get("blocked_reasons", {})
    current = claude_info.get("version")

    if not claude_info.get("installed"):
        claude_state = "missing"
    elif not current:
        claude_state = "unknown_version"
    elif current in blocked:
        claude_state = "blocked"
    elif compare_semver(current, min_supported) < 0:
        claude_state = "below_min"
    elif compare_semver(current, recommended) < 0:
        claude_state = "update_available"
    elif compare_semver(current, recommended) > 0:
        claude_state = "ahead_of_recommended"
    else:
        claude_state = "ok"

    warnings: list[str] = []
    if claude_state == "missing":
        warnings.append(
            f"Claude Code CLI not found. Run 'clhub upgrade' to install verified version {recommended}."
        )
    elif claude_state == "blocked":
        reason = blocked_reasons.get(current, "known incompatibility with clhub")
        warnings.append(
            f"Claude Code CLI {current} is blocked ({reason}). Run 'clhub upgrade --claude-only' to switch to {recommended}."
        )
    elif claude_state == "below_min":
        warnings.append(
            f"Claude Code CLI {current} is below minimum supported {min_supported}. Run 'clhub upgrade'."
        )
    elif claude_state == "ahead_of_recommended":
        warnings.append(
            f"Claude Code CLI {current} is newer than verified {recommended}; if bridge issues occur, run 'clhub rollback {recommended}'."
        )

    if clhub_below_min:
        warnings.append(
            f"clhub {clhub_current} is below minimum supported {clhub_min}. Run 'clhub upgrade'."
        )

    return {
        "manifest_source": manifest_source,
        "manifest_updated_at": manifest.get("updated_at", ""),
        "fetch_error": fetch_error,
        "clhub": {
            "current": clhub_current,
            "latest": clhub_latest,
            "min_supported": clhub_min,
            "update_available": clhub_update,
            "below_min": clhub_below_min,
            "repo_url": manifest["clhub"].get("repo_url", ""),
            "release_url": manifest["clhub"].get("release_url", ""),
        },
        "claude_cli": {
            "package": cc["package"],
            "current": current,
            "recommended": recommended,
            "min_supported": min_supported,
            "blocked": cc["blocked"],
            "state": claude_state,
            "install_method": claude_info.get("install_method"),
            "bin_path": claude_info.get("bin_path"),
            "real_path": claude_info.get("real_path"),
            "npm_prefix": claude_info.get("npm_prefix"),
        },
        "warnings": warnings,
        "compatible": claude_state in ("ok", "update_available", "ahead_of_recommended") and not clhub_below_min,
    }


def _spawn_background_refresh() -> None:
    try:
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "refresh-cache"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except Exception:
        pass


def cmd_refresh_cache(args: argparse.Namespace) -> int:
    if os.environ.get("CLHUB_OFFLINE") == "1":
        return 0
    urls = get_manifest_urls()
    if not urls:
        return 0
    for url in urls:
        try:
            manifest = fetch_remote_manifest(url, timeout=args.timeout)
            write_cache(manifest, url)
            return 0
        except Exception:
            continue
    return 1


def cmd_check_notice(_args: argparse.Namespace) -> int:
    if os.environ.get("CLHUB_DISABLE_UPDATE_CHECK") == "1":
        return 0

    cached_manifest, fetched_at = read_cache()
    ttl = get_ttl_seconds()
    needs_refresh = (
        cached_manifest is None
        or fetched_at is None
        or (time.time() - fetched_at) > ttl
    )
    if needs_refresh and os.environ.get("CLHUB_OFFLINE") != "1" and get_manifest_urls():
        _spawn_background_refresh()

    if cached_manifest is not None:
        manifest, source = cached_manifest, "cache"
    else:
        try:
            manifest, source = load_local_manifest(), "local"
        except Exception:
            return 0

    status = evaluate_compatibility(
        manifest,
        detect_claude_cli(fast=True),
        read_local_clhub_version(),
        source,
    )
    cc = status["claude_cli"]
    state = cc["state"]

    if state in ("blocked", "below_min"):
        for w in status["warnings"]:
            print(f"clhub warning: {w}", file=sys.stderr)
        return 0

    interactive = sys.stderr.isatty() or os.environ.get("CLHUB_FORCE_UPDATE_NOTICE") == "1"
    if not interactive:
        return 0

    notices: list[str] = []
    if status["clhub"]["update_available"]:
        notices.append(f"clhub {status['clhub']['current']} -> {status['clhub']['latest']}")
    if state == "update_available" and cc["current"]:
        notices.append(f"claude {cc['current']} -> {cc['recommended']}")
    if notices:
        print(
            f"clhub notice: verified update available ({', '.join(notices)}). Run 'clhub upgrade'.",
            file=sys.stderr,
        )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    manifest, source, fetch_error = load_manifest(
        refresh=args.refresh,
        offline=args.offline,
        allow_network=not args.offline,
    )
    status = evaluate_compatibility(
        manifest,
        detect_claude_cli(),
        read_local_clhub_version(),
        source,
        fetch_error,
    )
    if args.json:
        print(json.dumps(status, indent=2, ensure_ascii=False))
        return 0 if status["compatible"] else 1

    ch = status["clhub"]
    cc = status["claude_cli"]
    if args.brief:
        print(
            f"clhub {ch['current']} (latest {ch['latest']}) | "
            f"claude {cc['current'] or 'missing'} (verified {cc['recommended']}, state={cc['state']})"
        )
        return 0 if status["compatible"] else 1

    print("=== CLHUB COMPATIBILITY STATUS ===")
    print(f"Manifest source : {status['manifest_source']} (updated {status['manifest_updated_at']})")
    if fetch_error:
        print(f"Remote notice   : fallback used ({fetch_error})")
    print(f"clhub version   : {ch['current']} (latest: {ch['latest']}, min: {ch['min_supported']})")
    print(
        f"claude CLI      : {cc['current'] or 'not installed'} "
        f"(verified: {cc['recommended']}, min: {cc['min_supported']}, state: {cc['state']})"
    )
    print(f"Install method  : {cc['install_method']} ({cc['real_path'] or 'none'})")
    if cc["blocked"]:
        print(f"Blocked claude  : {', '.join(cc['blocked'])}")
    for w in status["warnings"]:
        print(f"[WARN] {w}")
    if ch["update_available"] or cc["state"] == "update_available":
        print("Next step       : run 'clhub upgrade'")
    return 0 if status["compatible"] else 1


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _parse_archive_rel_parts(raw_name: str) -> tuple[str, ...] | None:
    if not raw_name:
        return None
    if "\\" in raw_name:
        raise ValueError(f"Archive entry contains backslash path: {raw_name!r}")
    if raw_name.startswith("/"):
        raise ValueError(f"Archive entry uses absolute path: {raw_name!r}")
    stripped = raw_name.rstrip("/")
    if not stripped or stripped == ".":
        return None
    parts = tuple(p for p in stripped.split("/") if p)
    for seg in parts:
        if seg in (".", "..") or ":" in seg:
            raise ValueError(f"Archive entry contains unsafe path segment: {raw_name!r}")
    return parts


def _check_archive_rel_parts_allowed(rel_parts: tuple[str, ...]) -> None:
    for seg in rel_parts:
        if seg in ARCHIVE_FORBIDDEN_DIRS:
            raise ValueError(f"Archive contains forbidden directory/path '{'/'.join(rel_parts)}'")
        if seg in ARCHIVE_FORBIDDEN_NAMES or seg.startswith(".env"):
            raise ValueError(f"Archive contains forbidden file '{'/'.join(rel_parts)}'")
    leaf = rel_parts[-1]
    if leaf.endswith(ARCHIVE_FORBIDDEN_SUFFIXES):
        raise ValueError(f"Archive contains forbidden file suffix '{'/'.join(rel_parts)}'")


def _extract_archive_safely(archive_path: Path, dest_dir: Path) -> tuple[Path, list[tuple[str, int]]]:
    extracted: list[tuple[tuple[str, ...], int]] = []
    total_bytes = 0
    dest_real = dest_dir.resolve()

    def _write_stream(parts: tuple[str, ...], src_stream, mode: int) -> None:
        nonlocal total_bytes
        if len(extracted) >= ARCHIVE_MAX_FILES:
            raise ValueError(f"Archive exceeds maximum file count ({ARCHIVE_MAX_FILES})")
        _check_archive_rel_parts_allowed(parts)
        target = (dest_dir / Path(*parts)).resolve()
        if dest_real not in target.parents:
            raise ValueError(f"Archive entry escapes extraction root: {'/'.join(parts)!r}")
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("wb") as out:
            while True:
                chunk = src_stream.read(65536)
                if not chunk:
                    break
                total_bytes += len(chunk)
                if total_bytes > ARCHIVE_MAX_TOTAL_BYTES:
                    raise ValueError(f"Archive exceeds maximum uncompressed size ({ARCHIVE_MAX_TOTAL_BYTES} bytes)")
                out.write(chunk)
        extracted.append((parts, mode))

    lower_name = archive_path.name.lower()
    if lower_name.endswith(".zip") or zipfile.is_zipfile(archive_path):
        with zipfile.ZipFile(archive_path, "r") as zf:
            for info in zf.infolist():
                parts = _parse_archive_rel_parts(info.filename)
                if parts is None:
                    continue
                unix_mode = (info.external_attr >> 16) & 0o177777
                file_type = stat.S_IFMT(unix_mode)
                if file_type not in (0, stat.S_IFREG, stat.S_IFDIR):
                    raise ValueError(f"Archive entry has disallowed file type (symlink/special): {info.filename!r}")
                if info.is_dir():
                    _check_archive_rel_parts_allowed(parts)
                    continue
                with zf.open(info, "r") as src:
                    _write_stream(parts, src, unix_mode & 0o777)
    elif lower_name.endswith((".tar.gz", ".tgz", ".tar")):
        with tarfile.open(archive_path, "r:*") as tf:
            for member in tf.getmembers():
                parts = _parse_archive_rel_parts(member.name)
                if parts is None:
                    continue
                if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                    raise ValueError(f"Archive entry has disallowed file type (symlink/special): {member.name!r}")
                if member.isdir():
                    _check_archive_rel_parts_allowed(parts)
                    continue
                if not member.isfile():
                    raise ValueError(f"Archive entry is not a regular file: {member.name!r}")
                src = tf.extractfile(member)
                if src is None:
                    raise ValueError(f"Unable to read archive member: {member.name!r}")
                with src:
                    _write_stream(parts, src, member.mode & 0o777)
    else:
        raise ValueError(f"Unsupported archive format: {archive_path.name} (expected .tar.gz, .tgz, .tar, or .zip)")

    if not extracted:
        raise ValueError("Archive is empty")

    top_dirs = {parts[0] for parts, _ in extracted}
    if len(top_dirs) == 1:
        only_top = next(iter(top_dirs))
        candidate_root = dest_dir / only_top
        if candidate_root.is_dir() and (candidate_root / "VERSION").is_file():
            rel_files = sorted(
                ("/".join(parts[1:]), mode) for parts, mode in extracted if len(parts) > 1
            )
            return candidate_root, rel_files

    if (dest_dir / "VERSION").is_file():
        rel_files = sorted(("/".join(parts), mode) for parts, mode in extracted)
        return dest_dir, rel_files

    raise ValueError("Archive does not contain a valid clhub package root (missing VERSION)")


def _validate_extracted_package(pkg_root: Path) -> tuple[str, dict]:
    missing = [rel for rel in ARCHIVE_REQUIRED_FILES if not (pkg_root / rel).is_file()]
    if missing:
        raise ValueError(f"Archive missing required clhub files: {', '.join(missing)}")

    raw_ver = (pkg_root / "VERSION").read_text(encoding="utf-8").strip()
    archive_ver = normalize_semver(raw_ver)
    if not archive_ver:
        raise ValueError(f"Archive VERSION file is invalid: {raw_ver!r}")

    archive_manifest = load_local_manifest(pkg_root)
    manifest_ver = archive_manifest["clhub"]["latest"]
    if archive_ver != manifest_ver:
        raise ValueError(
            f"Archive VERSION ({archive_ver}) does not match compatibility.json clhub.latest ({manifest_ver})"
        )

    providers_data = json.loads((pkg_root / "providers.json").read_text(encoding="utf-8"))
    providers = providers_data.get("providers") if isinstance(providers_data, dict) else None
    if not isinstance(providers, list) or not providers:
        raise ValueError("Archive providers.json must contain a non-empty 'providers' list")
    for item in providers:
        if not isinstance(item, dict) or "id" not in item or "protocol" not in item:
            raise ValueError("Archive providers.json contains an invalid provider entry")

    return archive_ver, archive_manifest


class _ArchiveApplyTransaction:
    def __init__(self, repo_dir: Path) -> None:
        self.repo_dir = repo_dir.resolve()
        self.backup_dir = Path(tempfile.mkdtemp(prefix=".clhub-archive-backup-"))
        self.replaced_files: list[str] = []
        self.added_files: list[str] = []
        self.created_dirs: list[Path] = []
        self._cleaned = False

    def apply(self, pkg_root: Path, files_with_modes: list[tuple[str, int]]) -> None:
        for rel_posix, raw_mode in files_with_modes:
            src = pkg_root / rel_posix
            dst = (self.repo_dir / rel_posix).resolve()
            if self.repo_dir not in dst.parents:
                raise ValueError(f"Target path escapes installation directory: {rel_posix!r}")
            if dst.exists() or dst.is_symlink():
                bkp = self.backup_dir / rel_posix
                bkp.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dst, bkp)
                self.replaced_files.append(rel_posix)
            else:
                self.added_files.append(rel_posix)
                parent = dst.parent
                missing_parents: list[Path] = []
                while parent != self.repo_dir and not parent.exists():
                    missing_parents.append(parent)
                    parent = parent.parent
                for d in reversed(missing_parents):
                    d.mkdir(exist_ok=True)
                    self.created_dirs.append(d)

            is_exec = rel_posix in ARCHIVE_EXECUTABLE_FILES or bool(raw_mode & 0o111)
            target_mode = 0o755 if is_exec else 0o644
            fd, tmp_name = tempfile.mkstemp(prefix=".clhub-apply-", dir=str(dst.parent))
            try:
                with os.fdopen(fd, "wb") as out_fh, src.open("rb") as in_fh:
                    shutil.copyfileobj(in_fh, out_fh)
                    out_fh.flush()
                    os.fsync(out_fh.fileno())
                os.chmod(tmp_name, target_mode)
                os.replace(tmp_name, dst)
            finally:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)

    def rollback(self) -> None:
        for rel_posix in self.added_files:
            dst = self.repo_dir / rel_posix
            if dst.exists() or dst.is_symlink():
                try:
                    dst.unlink()
                except OSError:
                    pass
        for d in sorted(self.created_dirs, key=lambda p: len(p.parts), reverse=True):
            try:
                d.rmdir()
            except OSError:
                pass
        for rel_posix in self.replaced_files:
            bkp = self.backup_dir / rel_posix
            dst = self.repo_dir / rel_posix
            if bkp.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp_name = tempfile.mkstemp(prefix=".clhub-restore-", dir=str(dst.parent))
                try:
                    with os.fdopen(fd, "wb") as out_fh, bkp.open("rb") as in_fh:
                        shutil.copyfileobj(in_fh, out_fh)
                        out_fh.flush()
                        os.fsync(out_fh.fileno())
                    os.chmod(tmp_name, stat.S_IMODE(bkp.stat().st_mode))
                    os.replace(tmp_name, dst)
                finally:
                    if os.path.exists(tmp_name):
                        os.unlink(tmp_name)

    def cleanup(self) -> None:
        if not self._cleaned:
            self._cleaned = True
            shutil.rmtree(self.backup_dir, ignore_errors=True)

    def __del__(self) -> None:
        self.cleanup()


def upgrade_clhub_from_archive(
    archive_path: str | Path,
    *,
    expected_sha256: str | None = None,
    dry_run: bool = False,
    force: bool = False,
    repo_dir: Path = REPO_DIR,
    run_install: bool = True,
) -> tuple[bool, list[str], _ArchiveApplyTransaction | None]:
    messages: list[str] = []
    src_path = Path(archive_path).expanduser()
    if not src_path.is_file():
        messages.append(f"Archive not found: {src_path}")
        return False, messages, None

    actual_sha256 = _sha256_file(src_path)
    if expected_sha256 is not None:
        expected_clean = expected_sha256.strip()
        if not SHA256_RE.match(expected_clean):
            messages.append(f"Invalid --sha256 value (expected 64 hex chars): {expected_sha256!r}")
            return False, messages, None
        if actual_sha256.lower() != expected_clean.lower():
            messages.append(
                f"Archive SHA-256 mismatch for {src_path.name}: expected {expected_clean.lower()}, got {actual_sha256}"
            )
            return False, messages, None
        messages.append(f"Verified archive SHA-256: {actual_sha256}")

    if (repo_dir / ".git").exists() and not force:
        messages.append(
            f"Target directory {repo_dir} is a git checkout. Use 'clhub upgrade' (git pull) instead, "
            "or pass --force to overwrite from archive."
        )
        return False, messages, None

    with tempfile.TemporaryDirectory(prefix="clhub-archive-stage-") as stage_dir:
        try:
            pkg_root, files_with_modes = _extract_archive_safely(src_path, Path(stage_dir))
            archive_ver, _archive_manifest = _validate_extracted_package(pkg_root)
        except Exception as err:
            messages.append(f"Archive validation failed: {err}")
            return False, messages, None

        current_ver = read_local_clhub_version(repo_dir)
        if compare_semver(archive_ver, current_ver) < 0 and not force:
            messages.append(
                f"Archive version {archive_ver} is older than installed clhub {current_ver}. "
                "Pass --force to downgrade."
            )
            return False, messages, None

        if dry_run:
            messages.append(
                f"[dry-run] archive verified: {src_path.name} "
                f"(version {current_ver} -> {archive_ver}, {len(files_with_modes)} files, sha256={actual_sha256[:12]}...)"
            )
            messages.append(f"[dry-run] apply {len(files_with_modes)} files to {repo_dir}")
            if run_install and (pkg_root / "install.sh").is_file():
                messages.append(f"[dry-run] bash {repo_dir / 'install.sh'}")
            return True, messages, None

        tx = _ArchiveApplyTransaction(repo_dir)
        try:
            tx.apply(pkg_root, files_with_modes)
        except Exception as err:
            tx.rollback()
            tx.cleanup()
            messages.append(f"Failed to apply archive files (rolled back): {err}")
            return False, messages, None

    install_sh = repo_dir / "install.sh"
    if run_install and install_sh.is_file():
        res = subprocess.run(["bash", str(install_sh)], capture_output=True, text=True, check=False)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip()
            tx.rollback()
            tx.cleanup()
            messages.append(f"install.sh failed after archive extract (rolled back): {detail}")
            return False, messages, None

    messages.append(
        f"Upgraded clhub in place from {src_path.name}: {current_ver} -> {archive_ver} "
        f"({len(files_with_modes)} files applied)."
    )
    return True, messages, tx


def get_allowed_download_hosts() -> set[str]:
    hosts = set(DEFAULT_ALLOWED_DOWNLOAD_HOSTS)
    extra = os.environ.get("CLHUB_ALLOWED_DOWNLOAD_HOSTS", "").strip()
    if extra:
        for item in extra.split(","):
            cleaned = item.strip().lower()
            if cleaned:
                hosts.add(cleaned)
    return hosts


def validate_download_url(url: str) -> tuple[str, str]:
    safe_url = validate_manifest_url(url.strip())
    parsed = urllib.parse.urlparse(safe_url)
    host = (parsed.hostname or "").lower()
    allowed = get_allowed_download_hosts()
    if host not in allowed:
        raise ValueError(
            f"Refusing untrusted download host {host!r}. "
            "Add to CLHUB_ALLOWED_DOWNLOAD_HOSTS only if you trust this mirror."
        )
    return safe_url, host


def _archive_filename_from_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    name = Path(urllib.parse.unquote(parsed.path)).name
    if not name or name in (".", "..") or "/" in name or "\\" in name:
        raise ValueError(f"Unable to determine archive filename from URL: {url!r}")
    if not name.lower().endswith(ARCHIVE_SUPPORTED_SUFFIXES):
        raise ValueError(
            f"Unsupported archive filename {name!r} in URL (expected .tar.gz, .tgz, .tar, or .zip)"
        )
    return name


def _derive_sibling_sha256sums_url(archive_url: str) -> str:
    parsed = urllib.parse.urlparse(archive_url)
    parent_path = parsed.path.rsplit("/", 1)[0] if "/" in parsed.path else ""
    sums_path = f"{parent_path}/SHA256SUMS"
    return urllib.parse.urlunparse((parsed.scheme, parsed.netloc, sums_path, "", "", ""))


def parse_sha256sums(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, raw_name = parts[0].strip(), parts[1].strip()
        if not SHA256_RE.match(digest):
            continue
        clean_name = raw_name.lstrip("*")
        if clean_name.startswith("./"):
            clean_name = clean_name[2:]
        fname = Path(clean_name).name
        if fname:
            out[fname] = digest.lower()
    return out


_GITHUB_RELEASE_ASSET_RE = re.compile(
    r"^/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/releases/download/([A-Za-z0-9._+-]+)/([^/]+)$"
)


def _parse_github_release_asset_url(url: str) -> tuple[str, str, str, str] | None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or (parsed.hostname or "").lower() != "github.com":
        return None
    m = _GITHUB_RELEASE_ASSET_RE.match(parsed.path)
    if not m:
        return None
    owner, repo, tag, raw_asset = m.groups()
    asset = urllib.parse.unquote(raw_asset)
    if not asset or asset in (".", "..") or "/" in asset or "\\" in asset:
        return None
    return owner, repo, tag, asset


def _download_github_release_via_gh(
    owner: str,
    repo: str,
    tag: str,
    asset: str,
    *,
    max_bytes: int,
    timeout: float,
) -> bytes | None:
    gh_bin = shutil.which("gh")
    if not gh_bin:
        return None
    with tempfile.TemporaryDirectory(prefix="clhub-gh-rel-") as tmp_dir:
        out_path = Path(tmp_dir) / asset
        try:
            res = subprocess.run(
                [
                    gh_bin,
                    "release",
                    "download",
                    tag,
                    "--repo",
                    f"{owner}/{repo}",
                    "--pattern",
                    asset,
                    "--output",
                    str(out_path),
                ],
                capture_output=True,
                timeout=max(timeout, 15.0),
                check=False,
            )
            if res.returncode == 0 and out_path.is_file():
                size = out_path.stat().st_size
                if size > max_bytes:
                    raise ValueError(f"GitHub release asset {asset} exceeded limit ({max_bytes} bytes)")
                return out_path.read_bytes()
        except ValueError:
            raise
        except Exception:
            pass
    return None


class _SafeDownloadRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        validate_download_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download_bytes(url: str, *, max_bytes: int, timeout: float = 30.0) -> bytes:
    safe_url, _ = validate_download_url(url)
    gh_rel = _parse_github_release_asset_url(safe_url)
    headers = {"User-Agent": f"clhub/{read_local_clhub_version()}"}
    req = urllib.request.Request(safe_url, headers=headers)
    opener = urllib.request.build_opener(_SafeDownloadRedirectHandler())
    chunks: list[bytes] = []
    total = 0
    try:
        with opener.open(req, timeout=timeout) as resp:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"Download from {safe_url} exceeded limit ({max_bytes} bytes)")
                chunks.append(chunk)
        return b"".join(chunks)
    except urllib.error.HTTPError as err:
        if gh_rel is not None and err.code in (401, 403, 404):
            gh_bytes = _download_github_release_via_gh(
                *gh_rel,
                max_bytes=max_bytes,
                timeout=timeout,
            )
            if gh_bytes is not None:
                return gh_bytes
        raise


def upgrade_clhub_from_url(
    archive_url: str,
    *,
    expected_sha256: str | None = None,
    sha256sums_url: str | None = None,
    dry_run: bool = False,
    force: bool = False,
    repo_dir: Path = REPO_DIR,
    run_install: bool = True,
    timeout: float = 30.0,
) -> tuple[bool, list[str], _ArchiveApplyTransaction | None]:
    messages: list[str] = []
    try:
        safe_archive_url, _ = validate_download_url(archive_url)
        archive_name = _archive_filename_from_url(safe_archive_url)
    except Exception as err:
        messages.append(f"Invalid --from-url: {err}")
        return False, messages, None

    resolved_sha256: str | None = None
    if expected_sha256 is not None:
        clean_exp = expected_sha256.strip()
        if not SHA256_RE.match(clean_exp):
            messages.append(f"Invalid --sha256 value (expected 64 hex chars): {expected_sha256!r}")
            return False, messages, None
        resolved_sha256 = clean_exp.lower()

    if sha256sums_url is not None:
        try:
            safe_sums_url, _ = validate_download_url(sha256sums_url)
            sums_raw = _download_bytes(safe_sums_url, max_bytes=SHA256SUMS_MAX_BYTES, timeout=timeout)
            sums_map = parse_sha256sums(sums_raw.decode("utf-8", errors="replace"))
        except Exception as err:
            messages.append(f"Failed to fetch SHA256SUMS from {sha256sums_url}: {err}")
            return False, messages, None
        sums_digest = sums_map.get(archive_name)
        if not sums_digest:
            messages.append(f"SHA256SUMS at {safe_sums_url} does not contain an entry for {archive_name}")
            return False, messages, None
        if resolved_sha256 is not None and resolved_sha256 != sums_digest:
            messages.append(
                f"--sha256 ({resolved_sha256}) disagrees with SHA256SUMS entry ({sums_digest}) for {archive_name}"
            )
            return False, messages, None
        resolved_sha256 = sums_digest
        messages.append(f"Resolved expected SHA-256 for {archive_name} from {safe_sums_url}")
    elif resolved_sha256 is None:
        sibling_sums_url = _derive_sibling_sha256sums_url(safe_archive_url)
        sibling_error: str | None = None
        try:
            sums_raw = _download_bytes(sibling_sums_url, max_bytes=SHA256SUMS_MAX_BYTES, timeout=min(timeout, 15.0))
            sums_map = parse_sha256sums(sums_raw.decode("utf-8", errors="replace"))
            sums_digest = sums_map.get(archive_name)
        except Exception as err:
            sums_digest = None
            sibling_error = str(err)
        if sums_digest:
            resolved_sha256 = sums_digest
            messages.append(f"Auto-resolved expected SHA-256 for {archive_name} from {sibling_sums_url}")
        elif not force:
            detail_suffix = f" ({sibling_error})" if sibling_error else ""
            messages.append(
                f"Unable to verify checksum for {archive_name}: no SHA256SUMS entry found at {sibling_sums_url}{detail_suffix} "
                "and no --sha256 provided. Pass --sha256 <hex>, --sha256sums-url <url>, or --force to skip checksum."
            )
            return False, messages, None
        else:
            messages.append(
                f"Warning: proceeding without checksum verification (--force; no SHA256SUMS found at {sibling_sums_url})."
            )

    try:
        archive_bytes = _download_bytes(safe_archive_url, max_bytes=ARCHIVE_MAX_DOWNLOAD_BYTES, timeout=timeout)
    except Exception as err:
        messages.append(f"Failed to download archive from {safe_archive_url}: {err}")
        return False, messages, None
    messages.append(f"Downloaded {archive_name} ({len(archive_bytes)} bytes) from {safe_archive_url}")

    with tempfile.TemporaryDirectory(prefix="clhub-url-dl-") as dl_dir:
        local_archive = Path(dl_dir) / archive_name
        local_archive.write_bytes(archive_bytes)
        ok, arc_msgs, tx = upgrade_clhub_from_archive(
            local_archive,
            expected_sha256=resolved_sha256,
            dry_run=dry_run,
            force=force,
            repo_dir=repo_dir,
            run_install=run_install,
        )
        messages.extend(arc_msgs)
        return ok, messages, tx


def _upgrade_clhub_repo(manifest: dict, dry_run: bool, repo_dir: Path = REPO_DIR) -> tuple[bool, list[str]]:
    messages: list[str] = []
    git_dir = repo_dir / ".git"
    if not git_dir.exists():
        current = read_local_clhub_version(repo_dir)
        latest = manifest["clhub"]["latest"]
        if compare_semver(current, latest) < 0:
            release_url = manifest["clhub"].get("release_url") or manifest["clhub"].get("repo_url", "")
            messages.append(
                f"Non-git installation detected (current clhub {current}, latest {latest}). "
                f"Download clhub v{latest} from {release_url} and run "
                "'clhub upgrade --from-archive <archive> --clhub-only' (or extract it and run ./install.sh)."
            )
            notes = manifest["clhub"].get("release_notes", "").strip()
            if notes:
                messages.append(f"Release notes (v{latest}): {notes}")
        else:
            messages.append(f"clhub {current} is already up to date (non-git installation).")
        return True, messages

    branch = manifest["clhub"].get("branch", "main")
    dirty = subprocess.run(
        ["git", "-C", str(repo_dir), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=False,
    )
    if dirty.returncode != 0:
        messages.append(f"Unable to inspect git status in {repo_dir}: {dirty.stderr.strip()}")
        return False, messages
    if dirty.stdout.strip():
        messages.append(
            f"Skipped clhub git pull: working tree in {repo_dir} has uncommitted changes. "
            "Commit or stash local edits first, or pass --claude-only."
        )
        return False, messages

    cmds = [
        ["git", "-C", str(repo_dir), "fetch", "--tags", "origin", branch],
        ["git", "-C", str(repo_dir), "pull", "--ff-only", "origin", branch],
    ]
    install_sh = repo_dir / "install.sh"
    if install_sh.is_file():
        cmds.append(["bash", str(install_sh)])

    if dry_run:
        for c in cmds:
            messages.append(f"[dry-run] {' '.join(c)}")
        return True, messages

    for c in cmds:
        res = subprocess.run(c, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout).strip()
            messages.append(f"Command failed ({' '.join(c)}): {detail}")
            return False, messages
    messages.append(f"Updated clhub repository ({branch}) and refreshed aliases.")
    return True, messages


def _verify_after_upgrade(expected_claude: str | None, repo_dir: Path = REPO_DIR) -> tuple[bool, list[str]]:
    checks: list[str] = []
    ok = True

    if expected_claude:
        detected = detect_claude_cli()
        actual = detected.get("version")
        if actual == expected_claude:
            checks.append(f"[OK] claude CLI version verified: {actual}")
        else:
            ok = False
            checks.append(f"[FAIL] expected claude {expected_claude}, got {actual or 'missing'}")

    clhub_bin = repo_dir / "clhub"
    if clhub_bin.is_file():
        res = subprocess.run(
            [str(clhub_bin), "list", "--json"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if res.returncode == 0:
            try:
                data = json.loads(res.stdout)
                if isinstance(data.get("providers"), list) and data["providers"]:
                    checks.append(f"[OK] clhub list --json ({len(data['providers'])} providers)")
                else:
                    ok = False
                    checks.append("[FAIL] clhub list --json returned empty providers")
            except Exception as err:
                ok = False
                checks.append(f"[FAIL] clhub list --json invalid output: {err}")
        else:
            ok = False
            checks.append(f"[FAIL] clhub list --json exited {res.returncode}")

    gov_test = repo_dir / "test_governance_boundaries.py"
    if gov_test.is_file():
        res = subprocess.run(
            [sys.executable, "-m", "unittest", str(gov_test)],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if res.returncode == 0:
            checks.append("[OK] governance boundary checks passed")
        else:
            ok = False
            checks.append(f"[FAIL] governance boundary checks failed: {(res.stderr or res.stdout).strip()}")

    return ok, checks


def _create_pre_upgrade_snapshot(
    label: str,
    claude_version: str | None = None,
    repo_dir: Path = REPO_DIR,
) -> str | None:
    try:
        import config_snapshot

        snap = config_snapshot.create_snapshot(
            label=label,
            repo_dir=repo_dir,
            claude_cli_version=claude_version,
        )
        return str(snap.get("id") or "") or None
    except Exception as err:
        print(f"Warning: failed to create {label} config snapshot ({err}).", file=sys.stderr)
        return None


def cmd_upgrade(args: argparse.Namespace) -> int:
    from_archive = getattr(args, "from_archive", None)
    from_url = getattr(args, "from_url", None)
    expected_sha256 = getattr(args, "sha256", None)
    sha256sums_url = getattr(args, "sha256sums_url", None)
    if args.clhub_only and args.claude_only:
        print("clhub upgrade error: --clhub-only and --claude-only are mutually exclusive.", file=sys.stderr)
        return 1
    if from_archive and from_url:
        print("clhub upgrade error: --from-archive and --from-url are mutually exclusive.", file=sys.stderr)
        return 1
    if (from_archive or from_url) and args.claude_only:
        print("clhub upgrade error: --from-archive/--from-url cannot be combined with --claude-only.", file=sys.stderr)
        return 1
    if from_url and args.offline:
        print("clhub upgrade error: --from-url cannot be combined with --offline.", file=sys.stderr)
        return 1
    if expected_sha256 and not (from_archive or from_url):
        print("clhub upgrade error: --sha256 requires --from-archive or --from-url.", file=sys.stderr)
        return 1
    if sha256sums_url and not from_url:
        print("clhub upgrade error: --sha256sums-url requires --from-url.", file=sys.stderr)
        return 1

    manifest, source, fetch_error = load_manifest(
        refresh=not args.offline,
        offline=args.offline,
        allow_network=not args.offline,
    )
    print(f"Manifest loaded from {source} (updated {manifest.get('updated_at', 'unknown')}).")
    if fetch_error:
        print(f"Warning: remote manifest fetch failed ({fetch_error}); using {source} manifest.", file=sys.stderr)

    snapshot_id: str | None = None
    if not getattr(args, "no_snapshot", False):
        if args.dry_run:
            print("[dry-run] create config snapshot (label=pre-upgrade)")
        else:
            cur_claude = detect_claude_cli(fast=True).get("version")
            snapshot_id = _create_pre_upgrade_snapshot("pre-upgrade", cur_claude)
            if snapshot_id:
                print(f"Saved pre-upgrade config snapshot: {snapshot_id} (restore: clhub snapshot restore {snapshot_id})")

    archive_tx: _ArchiveApplyTransaction | None = None
    try:
        if not args.claude_only:
            if from_archive:
                ok_repo, repo_msgs, archive_tx = upgrade_clhub_from_archive(
                    from_archive,
                    expected_sha256=expected_sha256,
                    dry_run=args.dry_run,
                    force=args.force,
                    repo_dir=REPO_DIR,
                )
            elif from_url:
                ok_repo, repo_msgs, archive_tx = upgrade_clhub_from_url(
                    from_url,
                    expected_sha256=expected_sha256,
                    sha256sums_url=sha256sums_url,
                    dry_run=args.dry_run,
                    force=args.force,
                    repo_dir=REPO_DIR,
                )
            else:
                ok_repo, repo_msgs = _upgrade_clhub_repo(manifest, dry_run=args.dry_run)
            for m in repo_msgs:
                print(m)
            if not ok_repo:
                return 1
            if not args.dry_run:
                try:
                    local_after = load_local_manifest()
                    if source != "remote" or compare_semver(
                        local_after["claude_cli"]["recommended"],
                        manifest["claude_cli"]["recommended"],
                    ) > 0:
                        manifest = local_after
                except Exception:
                    pass

        target_version: str | None = None
        previous_version: str | None = None
        if not args.clhub_only:
            cc = manifest["claude_cli"]
            raw_target = args.version or cc["recommended"]
            target_version = normalize_semver(raw_target)
            if not target_version:
                print(f"clhub upgrade error: invalid target version {raw_target!r}", file=sys.stderr)
                return 1

            if target_version in set(cc["blocked"]) and not args.force:
                reason = cc.get("blocked_reasons", {}).get(target_version, "known incompatibility")
                print(
                    f"clhub upgrade error: version {target_version} is blocked ({reason}). "
                    "Pass --force only if you intentionally want to override.",
                    file=sys.stderr,
                )
                return 1

            claude_info = detect_claude_cli()
            previous_version = claude_info.get("version")
            method = claude_info.get("install_method")

            if previous_version == target_version and not args.force:
                print(f"Claude Code CLI is already at verified version {target_version}.")
            elif method in ("npm", "missing"):
                npm_available = bool(shutil.which("npm"))
                if not npm_available and not args.dry_run:
                    print(
                        "clhub upgrade error: npm not found in PATH. Install Node.js/npm first, "
                        f"then run: npm install -g {cc['package']}@{target_version}",
                        file=sys.stderr,
                    )
                    return 1
                cmd = build_npm_install_cmd(cc["package"], target_version, claude_info)
                if args.dry_run:
                    if not npm_available:
                        print(
                            "Warning: npm not found in PATH; install Node.js/npm before running without --dry-run.",
                            file=sys.stderr,
                        )
                    print(f"[dry-run] {' '.join(cmd)}")
                    if previous_version:
                        print(f"[dry-run] rollback command if needed: clhub rollback {previous_version}")
                else:
                    print(f"Installing official {cc['package']}@{target_version} (previous: {previous_version or 'none'})...")
                    res = subprocess.run(cmd, check=False)
                    if res.returncode != 0:
                        print(f"clhub upgrade error: npm install exited with code {res.returncode}.", file=sys.stderr)
                        if previous_version:
                            print(f"Rollback: clhub rollback {previous_version}", file=sys.stderr)
                        return res.returncode
            else:
                print(
                    f"Detected Claude Code CLI installed via '{method}' at {claude_info.get('real_path')}.",
                    file=sys.stderr,
                )
                print(
                    f"To pin verified version {target_version} from Anthropic's official source, run one of:",
                    file=sys.stderr,
                )
                print(f"  npm install -g {cc['package']}@{target_version}", file=sys.stderr)
                if method == "native":
                    print(f"  curl -fsSL https://claude.ai/install.sh | bash -s {target_version}", file=sys.stderr)
                if not args.dry_run:
                    return 2

        if not args.dry_run and not args.no_verify:
            ok_verify, checks = _verify_after_upgrade(target_version if not args.clhub_only else None)
            for line in checks:
                print(line)
            if not ok_verify:
                if archive_tx is not None:
                    archive_tx.rollback()
                    install_sh = REPO_DIR / "install.sh"
                    if install_sh.is_file():
                        subprocess.run(["bash", str(install_sh)], capture_output=True, text=True, check=False)
                    print("Rolled back clhub files to previous version after verification failure.", file=sys.stderr)
                if previous_version:
                    print(
                        f"Verification failed. Roll back with: clhub rollback {previous_version} "
                        f"(or: npm install -g {manifest['claude_cli']['package']}@{previous_version})",
                        file=sys.stderr,
                    )
                if snapshot_id:
                    print(f"Restore config snapshot with: clhub snapshot restore {snapshot_id}", file=sys.stderr)
                return 1

        return 0
    finally:
        if archive_tx is not None:
            archive_tx.cleanup()


def cmd_version(args: argparse.Namespace) -> int:
    manifest, source, _ = load_manifest(refresh=False, offline=True, allow_network=False)
    status = evaluate_compatibility(
        manifest,
        detect_claude_cli(fast=True),
        read_local_clhub_version(),
        source,
    )
    if args.json:
        print(json.dumps(status, indent=2, ensure_ascii=False))
        return 0
    ch = status["clhub"]
    cc = status["claude_cli"]
    print(
        f"clhub {ch['current']} | "
        f"claude {cc['current'] or 'missing'} (verified {cc['recommended']}, state={cc['state']})"
    )
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    upgrade_args = argparse.Namespace(
        dry_run=args.dry_run,
        offline=True,
        clhub_only=False,
        claude_only=True,
        from_archive=None,
        from_url=None,
        sha256=None,
        sha256sums_url=None,
        version=args.version,
        force=args.force,
        no_verify=args.no_verify,
        no_snapshot=getattr(args, "no_snapshot", False),
    )
    return cmd_upgrade(upgrade_args)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def get_auto_update_state_file() -> Path:
    override = os.environ.get("CLHUB_AUTO_UPDATE_STATE_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    return DEFAULT_AUTO_UPDATE_STATE_FILE


def get_auto_update_lock_file() -> Path:
    override = os.environ.get("CLHUB_AUTO_UPDATE_LOCK_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    return DEFAULT_AUTO_UPDATE_LOCK_FILE


def get_auto_update_log_file() -> Path:
    override = os.environ.get("CLHUB_AUTO_UPDATE_LOG_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    return DEFAULT_AUTO_UPDATE_LOG_FILE


def get_launch_agent_plist_path() -> Path:
    override = os.environ.get("CLHUB_LAUNCH_AGENT_PLIST", "").strip()
    if override:
        return Path(override).expanduser()
    return DEFAULT_LAUNCH_AGENT_PLIST


def read_auto_update_state(state_file: Path | None = None) -> dict:
    path = state_file or get_auto_update_state_file()
    default = {
        "schema_version": 1,
        "last_checked_at": None,
        "last_outcome": None,
        "installed_version": None,
        "latest_npm_version": None,
        "failed_versions": {},
        "history": [],
    }
    if not path.is_file():
        return default
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return default
        merged = dict(default)
        merged.update(data)
        if not isinstance(merged.get("failed_versions"), dict):
            merged["failed_versions"] = {}
        if not isinstance(merged.get("history"), list):
            merged["history"] = []
        return merged
    except Exception:
        return default


def write_auto_update_state(state: dict, state_file: Path | None = None) -> None:
    path = state_file or get_auto_update_state_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    fd, tmp_name = tempfile.mkstemp(prefix=".auto-update-state-", dir=str(path.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def query_npm_latest_version(package: str = "@anthropic-ai/claude-code", timeout: float = 20.0) -> str:
    if package not in ALLOWED_CLAUDE_PACKAGES:
        raise ValueError(f"Disallowed package: {package!r}")
    npm_bin = shutil.which("npm")
    if not npm_bin:
        raise RuntimeError("npm not found in PATH")
    cmd = [npm_bin, "view", package, "version"]
    registry = os.environ.get("CLHUB_NPM_REGISTRY", "").strip()
    if registry:
        cmd.extend(["--registry", validate_manifest_url(registry)])
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip()
        raise RuntimeError(f"npm view failed (exit {res.returncode}): {detail}")
    lines = [line.strip() for line in (res.stdout or "").splitlines() if line.strip()]
    for line in reversed(lines):
        norm = normalize_semver(line)
        if norm:
            return norm
        m = VERSION_IN_OUTPUT_RE.search(line)
        if m:
            norm = normalize_semver(m.group(1))
            if norm:
                return norm
    raise RuntimeError(f"Unable to parse version from npm view output: {res.stdout!r}")


def _bridge_has_active_requests(port: int = DEFAULT_BRIDGE_PORT) -> int:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"http://127.0.0.1:{port}/health", timeout=2.0) as resp:
            data = json.loads(resp.read(64 * 1024).decode("utf-8"))
        active = data.get("active_requests", 0)
        if isinstance(active, int) and not isinstance(active, bool) and active > 0:
            return active
    except Exception:
        pass
    return 0


def _send_macos_notification(title: str, message: str) -> None:
    if sys.platform != "darwin" or os.environ.get("CLHUB_DISABLE_NOTIFICATIONS") == "1":
        return
    osascript = shutil.which("osascript")
    if not osascript:
        return
    try:
        subprocess.run(
            [
                osascript,
                "-e",
                "on run argv",
                "-e",
                "display notification (item 2 of argv) with title (item 1 of argv)",
                "-e",
                "end run",
                "--",
                title,
                message,
            ],
            capture_output=True,
            timeout=5,
            check=False,
        )
    except Exception:
        pass


def run_core_regression_tests(
    expected_claude: str | None,
    repo_dir: Path = REPO_DIR,
    tests: tuple[str, ...] = CORE_REGRESSION_TESTS,
    timeout: float = 180.0,
) -> tuple[bool, list[str]]:
    ok, checks = _verify_after_upgrade(expected_claude, repo_dir=repo_dir)
    if not ok:
        return False, checks

    suite_modules = [
        mod
        for mod in tests
        if mod != "test_governance_boundaries" and (repo_dir / f"{mod}.py").is_file()
    ]
    if not suite_modules:
        return True, checks

    try:
        res = subprocess.run(
            [sys.executable, "-m", "unittest", *suite_modules],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        checks.append(f"[FAIL] core regression tests timed out after {int(timeout)}s")
        return False, checks

    combined = ((res.stderr or "") + "\n" + (res.stdout or "")).strip()
    ran_line = next((ln.strip() for ln in combined.splitlines() if ln.strip().startswith("Ran ")), "")
    if res.returncode == 0:
        summary = f" ({ran_line})" if ran_line else ""
        checks.append(f"[OK] core regression suite passed: {', '.join(suite_modules)}{summary}")
        return True, checks

    tail = "\n".join(combined.splitlines()[-20:])
    checks.append(f"[FAIL] core regression suite failed (exit {res.returncode}):\n{tail}")
    return False, checks


_UNSET = object()
CLI_COMPAT_TEXT_RE = re.compile(r"(Claude Code CLI )(\d+\.\d+\.\d+)")


def _resolve_website_dir(repo_dir: Path = REPO_DIR, website_dir: Path | None | object = _UNSET) -> Path | None:
    if website_dir is not _UNSET:
        return website_dir  # type: ignore[return-value]
    env_dir = os.environ.get("CLHUB_WEBSITE_DIR", "").strip()
    if env_dir:
        candidate = Path(env_dir).expanduser()
        return candidate if candidate.is_dir() else None
    sibling = repo_dir.parent / "codex-workspace" / "website"
    return sibling if sibling.is_dir() else None


def _atomic_write_text(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.chmod(tmp_name, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            if text and not text.endswith("\n"):
                f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def detect_release_sync_drift(
    verified_version: str | None,
    *,
    repo_dir: Path = REPO_DIR,
    website_dir: Path | None | object = _UNSET,
) -> dict | None:
    """Return release-sync drift info if verified_version is ahead of manifests or huanghao.ink page."""
    norm = normalize_semver(verified_version or "")
    if not norm:
        return None

    stale_targets: list[str] = []
    manifest_rec: str | None = None
    web_rec: str | None = None

    local_manifest = repo_dir / "compatibility.json"
    if local_manifest.is_file():
        try:
            data = json.loads(local_manifest.read_text(encoding="utf-8"))
            manifest_rec = normalize_semver(str((data.get("claude_cli") or {}).get("recommended", "")))
            if manifest_rec and compare_semver(norm, manifest_rec) > 0:
                stale_targets.append("compatibility.json")
        except Exception:
            pass

    wdir = _resolve_website_dir(repo_dir, website_dir)
    if wdir is not None:
        web_manifest = wdir / "public" / "downloads" / "clhub" / "compatibility.json"
        if web_manifest.is_file():
            try:
                wdata = json.loads(web_manifest.read_text(encoding="utf-8"))
                web_rec = normalize_semver(str((wdata.get("claude_cli") or {}).get("recommended", "")))
                if web_rec and compare_semver(norm, web_rec) > 0:
                    stale_targets.append("website/compatibility.json")
            except Exception:
                pass
        detail_view = wdir / "components" / "ClhubDetailView.tsx"
        if detail_view.is_file():
            try:
                txt = detail_view.read_text(encoding="utf-8")
                versions = [m.group(2) for m in CLI_COMPAT_TEXT_RE.finditer(txt)]
                if any(compare_semver(norm, v) > 0 for v in versions):
                    stale_targets.append("huanghao.ink/tools/clhub/")
            except Exception:
                pass

    if not stale_targets:
        return None
    return {
        "verified_version": norm,
        "manifest_recommended": manifest_rec,
        "website_recommended": web_rec,
        "stale_targets": stale_targets,
    }


def sync_release_metadata(
    target_version: str,
    *,
    repo_dir: Path = REPO_DIR,
    website_dir: Path | None | object = _UNSET,
    updated_at: str | None = None,
    dry_run: bool = False,
) -> dict:
    """Update compatibility.json and local website release-page files to target_version (no git push/deploy)."""
    norm = normalize_semver(target_version)
    if not norm:
        raise ValueError(f"Invalid Claude CLI version: {target_version!r}")
    today_str = updated_at or datetime.now().astimezone().strftime("%Y-%m-%d")
    updated_files: list[str] = []

    manifest_paths = [repo_dir / "compatibility.json"]
    wdir = _resolve_website_dir(repo_dir, website_dir)
    if wdir is not None:
        manifest_paths.append(wdir / "public" / "downloads" / "clhub" / "compatibility.json")

    for mpath in manifest_paths:
        if not mpath.is_file():
            continue
        data = json.loads(mpath.read_text(encoding="utf-8"))
        cc = data.setdefault("claude_cli", {})
        if cc.get("recommended") != norm or data.get("updated_at") != today_str:
            data["updated_at"] = today_str
            cc["recommended"] = norm
            if not dry_run:
                _atomic_write_text(mpath, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            updated_files.append(str(mpath))

    if wdir is not None:
        detail_view = wdir / "components" / "ClhubDetailView.tsx"
        if detail_view.is_file():
            txt = detail_view.read_text(encoding="utf-8")
            new_txt, count = CLI_COMPAT_TEXT_RE.subn(lambda m: f"{m.group(1)}{norm}", txt)
            if count > 0 and new_txt != txt:
                if not dry_run:
                    _atomic_write_text(detail_view, new_txt)
                updated_files.append(str(detail_view))

    return {
        "target_version": norm,
        "updated_at": today_str,
        "updated_files": updated_files,
        "dry_run": dry_run,
    }


def _record_auto_update_event(state: dict, event: dict) -> None:
    history = list(state.get("history", []))
    history.append(event)
    state["history"] = history[-20:]
    state["last_checked_at"] = event["at"]
    state["last_outcome"] = event["outcome"]
    if "installed_version" in event:
        state["installed_version"] = event["installed_version"]
    if "latest_npm_version" in event:
        state["latest_npm_version"] = event["latest_npm_version"]


def run_auto_update(
    *,
    dry_run: bool = False,
    force: bool = False,
    notify: bool = True,
    skip_tests: bool = False,
    repo_dir: Path = REPO_DIR,
    website_dir: Path | None | object = _UNSET,
    state_file: Path | None = None,
    lock_file: Path | None = None,
) -> tuple[int, dict]:
    lpath = lock_file or get_auto_update_lock_file()
    lpath.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(lpath.parent, 0o700)
    except OSError:
        pass
    lock_fh = open(lpath, "a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            ts = _now_iso()
            print(f"[{ts}] clhub auto-update: skipped (another auto-update is already running).")
            return 0, {"at": ts, "outcome": "skipped_locked"}

        ts = _now_iso()
        state = read_auto_update_state(state_file)
        offline = os.environ.get("CLHUB_OFFLINE") == "1"
        manifest, _, _ = load_manifest(
            refresh=False,
            offline=offline,
            allow_network=not offline,
            repo_dir=repo_dir,
            timeout=5.0,
        )
        cc = manifest["claude_cli"]
        package = cc["package"]
        blocked = set(cc.get("blocked", []))
        blocked_reasons = cc.get("blocked_reasons", {})

        claude_info = detect_claude_cli()
        previous_version = claude_info.get("version")
        method = claude_info.get("install_method")

        if method not in ("npm", "missing"):
            event = {
                "at": ts,
                "outcome": "unsupported_install_method",
                "installed_version": previous_version,
                "detail": f"install_method={method}",
            }
            print(f"[{ts}] clhub auto-update: unsupported install method '{method}' ({claude_info.get('real_path')}).", file=sys.stderr)
            if not dry_run:
                _record_auto_update_event(state, event)
                write_auto_update_state(state, state_file)
            return 2, event

        try:
            latest_version = query_npm_latest_version(package)
        except Exception as err:
            event = {
                "at": ts,
                "outcome": "check_failed",
                "installed_version": previous_version,
                "detail": str(err),
            }
            print(f"[{ts}] clhub auto-update: failed to query npm latest: {err}", file=sys.stderr)
            if not dry_run:
                _record_auto_update_event(state, event)
                write_auto_update_state(state, state_file)
            return 1, event

        if latest_version in blocked and not force:
            reason = blocked_reasons.get(latest_version, "blocked in compatibility.json")
            event = {
                "at": ts,
                "outcome": "skipped_blocked",
                "installed_version": previous_version,
                "latest_npm_version": latest_version,
                "detail": reason,
            }
            print(f"[{ts}] clhub auto-update: skipping blocked {latest_version} ({reason}).")
            if not dry_run:
                _record_auto_update_event(state, event)
                write_auto_update_state(state, state_file)
            return 0, event

        if previous_version and compare_semver(previous_version, latest_version) >= 0 and not force:
            drift = detect_release_sync_drift(previous_version, repo_dir=repo_dir, website_dir=website_dir)
            event = {
                "at": ts,
                "outcome": "up_to_date",
                "installed_version": previous_version,
                "latest_npm_version": latest_version,
            }
            if drift:
                event["release_sync_drift"] = drift["stale_targets"]
            print(f"[{ts}] clhub auto-update: up to date (installed {previous_version}, npm latest {latest_version}).")
            if drift:
                print(
                    f"[{ts}] clhub auto-update: release sync drift — verified {previous_version} is ahead of "
                    f"{', '.join(drift['stale_targets'])}. Run 'clhub auto-update sync-release' when ready."
                )
            if not dry_run:
                _record_auto_update_event(state, event)
                write_auto_update_state(state, state_file)
            return 0, event

        failed_versions = state.get("failed_versions", {})
        if latest_version in failed_versions and not force:
            prev_fail = failed_versions[latest_version]
            event = {
                "at": ts,
                "outcome": "skipped_failed_version",
                "installed_version": previous_version,
                "latest_npm_version": latest_version,
                "detail": f"previously failed at {prev_fail.get('failed_at', 'unknown')}",
            }
            print(
                f"[{ts}] clhub auto-update: skipping {latest_version} (previously failed self-check at "
                f"{prev_fail.get('failed_at', 'unknown')}; pass --force to retry)."
            )
            if not dry_run:
                _record_auto_update_event(state, event)
                write_auto_update_state(state, state_file)
            return 0, event

        if not dry_run and not force:
            active_reqs = _bridge_has_active_requests()
            if active_reqs > 0:
                event = {
                    "at": ts,
                    "outcome": "skipped_busy",
                    "installed_version": previous_version,
                    "latest_npm_version": latest_version,
                    "detail": f"{active_reqs} active bridge request(s)",
                }
                print(f"[{ts}] clhub auto-update: deferred ({active_reqs} active bridge request(s) in flight).")
                _record_auto_update_event(state, event)
                write_auto_update_state(state, state_file)
                return 0, event

        install_cmd = build_npm_install_cmd(package, latest_version, claude_info)
        if dry_run:
            print(f"[{ts}] [dry-run] create config snapshot (label=pre-auto-update)")
            print(f"[{ts}] [dry-run] install: {' '.join(install_cmd)}")
            if not skip_tests:
                print(f"[{ts}] [dry-run] self-check: {', '.join(CORE_REGRESSION_TESTS)}")
            if previous_version:
                print(f"[{ts}] [dry-run] rollback on failure: {package}@{previous_version}")
            return 0, {
                "at": ts,
                "outcome": "dry_run",
                "installed_version": previous_version,
                "latest_npm_version": latest_version,
            }

        snap_id = _create_pre_upgrade_snapshot("pre-auto-update", previous_version, repo_dir=repo_dir)
        if snap_id:
            print(f"[{ts}] clhub auto-update: saved pre-auto-update config snapshot {snap_id}.")

        print(f"[{ts}] clhub auto-update: upgrading {package} {previous_version or 'none'} -> {latest_version}...")
        install_res = subprocess.run(install_cmd, capture_output=True, text=True, check=False)
        if install_res.returncode != 0:
            detail = (install_res.stderr or install_res.stdout).strip()[-500:]
            print(f"[{ts}] clhub auto-update: npm install failed (exit {install_res.returncode}): {detail}", file=sys.stderr)
            after_fail = detect_claude_cli().get("version")
            if previous_version and after_fail != previous_version:
                rb_cmd = build_npm_install_cmd(package, previous_version, claude_info)
                subprocess.run(rb_cmd, capture_output=True, text=True, check=False)
            event = {
                "at": ts,
                "outcome": "install_failed",
                "installed_version": detect_claude_cli().get("version"),
                "latest_npm_version": latest_version,
                "detail": detail,
            }
            _record_auto_update_event(state, event)
            write_auto_update_state(state, state_file)
            if notify:
                _send_macos_notification("clhub 自动更新失败", f"安装 Claude CLI {latest_version} 失败，已保留 {previous_version or '原状态'}")
            return install_res.returncode, event

        if skip_tests:
            ok_verify, checks = _verify_after_upgrade(latest_version, repo_dir=repo_dir)
        else:
            ok_verify, checks = run_core_regression_tests(latest_version, repo_dir=repo_dir)
        for line in checks:
            print(line)

        if ok_verify:
            state.get("failed_versions", {}).pop(latest_version, None)
            drift = detect_release_sync_drift(latest_version, repo_dir=repo_dir, website_dir=website_dir)
            event = {
                "at": ts,
                "outcome": "upgraded",
                "from_version": previous_version,
                "installed_version": latest_version,
                "latest_npm_version": latest_version,
            }
            if drift:
                event["release_sync_drift"] = drift["stale_targets"]
            _record_auto_update_event(state, event)
            write_auto_update_state(state, state_file)
            print(f"[{ts}] clhub auto-update: upgraded {previous_version or 'none'} -> {latest_version} (all checks passed).")
            if drift:
                stale_list = ", ".join(drift["stale_targets"])
                print(
                    f"[{ts}] clhub auto-update: release sync drift — verified {latest_version} is ahead of "
                    f"{stale_list}. Run 'clhub auto-update sync-release' when ready."
                )
            if notify:
                msg = f"Claude CLI 已更新 {previous_version or '无'} -> {latest_version}（核心回归自检通过）"
                if drift:
                    msg += f"；待同步发布页：{', '.join(drift['stale_targets'])}"
                _send_macos_notification("clhub 自动更新完成", msg)
            return 0, event

        fail_detail = "\n".join(checks)[-1200:]
        print(f"[{ts}] clhub auto-update: self-check failed for {latest_version}; initiating automatic rollback...", file=sys.stderr)
        if not previous_version:
            state.setdefault("failed_versions", {})[latest_version] = {
                "failed_at": ts,
                "reason": fail_detail,
                "rolled_back_to": None,
            }
            event = {
                "at": ts,
                "outcome": "rollback_failed",
                "installed_version": detect_claude_cli().get("version"),
                "latest_npm_version": latest_version,
                "detail": "no previous version to roll back to",
            }
            _record_auto_update_event(state, event)
            write_auto_update_state(state, state_file)
            if notify:
                _send_macos_notification("clhub 自动更新告警", f"Claude CLI {latest_version} 自检失败且无可回滚旧版，请查看日志")
            return 2, event

        rb_cmd = build_npm_install_cmd(package, previous_version, claude_info)
        rb_res = subprocess.run(rb_cmd, capture_output=True, text=True, check=False)
        restored = detect_claude_cli().get("version")
        if rb_res.returncode == 0 and restored == previous_version:
            state.setdefault("failed_versions", {})[latest_version] = {
                "failed_at": ts,
                "reason": fail_detail,
                "rolled_back_to": previous_version,
            }
            event = {
                "at": ts,
                "outcome": "rolled_back",
                "installed_version": previous_version,
                "latest_npm_version": latest_version,
                "rolled_back_from": latest_version,
                "rolled_back_to": previous_version,
            }
            _record_auto_update_event(state, event)
            write_auto_update_state(state, state_file)
            print(f"[{ts}] clhub auto-update: rolled back {latest_version} -> {previous_version}.", file=sys.stderr)
            if notify:
                _send_macos_notification(
                    "clhub 自动回滚",
                    f"Claude CLI {latest_version} 自检未通过，已自动回滚到 {previous_version}（详见日志）",
                )
            return 1, event

        rb_err = (rb_res.stderr or rb_res.stdout).strip()[-500:]
        state.setdefault("failed_versions", {})[latest_version] = {
            "failed_at": ts,
            "reason": fail_detail,
            "rolled_back_to": None,
            "rollback_error": rb_err,
        }
        event = {
            "at": ts,
            "outcome": "rollback_failed",
            "installed_version": restored,
            "latest_npm_version": latest_version,
            "detail": rb_err,
        }
        _record_auto_update_event(state, event)
        write_auto_update_state(state, state_file)
        print(f"[{ts}] clhub auto-update: CRITICAL rollback to {previous_version} failed: {rb_err}", file=sys.stderr)
        if notify:
            _send_macos_notification(
                "clhub 自动回滚失败",
                f"Claude CLI {latest_version} 自检失败且回滚 {previous_version} 失败，请手动执行 clhub rollback {previous_version}",
            )
        return 2, event
    finally:
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock_fh.close()


def _build_launchd_path() -> str:
    candidates: list[str] = [str(Path.home() / ".local" / "bin")]
    for tool in ("claude", "npm", "node", "git"):
        found = shutil.which(tool)
        if found:
            candidates.append(str(Path(found).parent))
            real_parent = str(Path(os.path.realpath(found)).parent)
            if os.path.basename(real_parent) == "bin":
                candidates.append(real_parent)
    node_lts = Path.home() / ".local" / "opt" / "node-lts" / "bin"
    if node_lts.is_dir():
        candidates.append(str(node_lts))
    candidates.extend(["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
    seen: set[str] = set()
    ordered: list[str] = []
    for entry in candidates:
        if entry and entry not in seen and os.path.isdir(entry):
            seen.add(entry)
            ordered.append(entry)
    return ":".join(ordered)


def build_launchd_plist(
    hour: int = DEFAULT_AUTO_UPDATE_HOUR,
    minute: int = DEFAULT_AUTO_UPDATE_MINUTE,
    *,
    repo_dir: Path = REPO_DIR,
    log_file: Path | None = None,
    registry: str | None = None,
    python_bin: str | None = None,
    path_env: str | None = None,
) -> dict:
    if not (0 <= hour <= 23):
        raise ValueError(f"hour must be 0..23, got {hour}")
    if not (0 <= minute <= 59):
        raise ValueError(f"minute must be 0..59, got {minute}")
    log_path = str(log_file or get_auto_update_log_file())
    env_vars = {
        "PATH": path_env or _build_launchd_path(),
        "HOME": str(Path.home()),
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
    }
    if registry:
        env_vars["CLHUB_NPM_REGISTRY"] = validate_manifest_url(registry)
    return {
        "Label": AUTO_UPDATE_LABEL,
        "ProgramArguments": [
            python_bin or sys.executable,
            str((repo_dir / "upgrade.py").resolve()),
            "auto-update",
            "run",
        ],
        "StartCalendarInterval": {"Hour": hour, "Minute": minute},
        "RunAtLoad": False,
        "ProcessType": "Background",
        "EnvironmentVariables": env_vars,
        "StandardOutPath": log_path,
        "StandardErrorPath": log_path,
    }


def _launchd_domain_target() -> str:
    return f"gui/{os.getuid()}"


def _is_launchd_loaded() -> bool:
    if sys.platform != "darwin":
        return False
    res = subprocess.run(
        ["launchctl", "print", f"{_launchd_domain_target()}/{AUTO_UPDATE_LABEL}"],
        capture_output=True,
        text=True,
        check=False,
    )
    return res.returncode == 0


def cmd_auto_update_run(args: argparse.Namespace) -> int:
    rc, _ = run_auto_update(
        dry_run=args.dry_run,
        force=args.force,
        notify=not args.no_notify,
        skip_tests=args.skip_tests,
    )
    return rc


def cmd_auto_update_install(args: argparse.Namespace) -> int:
    if sys.platform != "darwin":
        print("clhub auto-update install: launchd is only supported on macOS.", file=sys.stderr)
        return 1
    try:
        plist_data = build_launchd_plist(
            hour=args.hour,
            minute=args.minute,
            registry=args.registry,
        )
    except ValueError as err:
        print(f"clhub auto-update install: {err}", file=sys.stderr)
        return 2
    plist_path = get_launch_agent_plist_path()
    log_path = Path(plist_data["StandardOutPath"])
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(prefix=".clhub-plist-", dir=str(plist_path.parent))
    try:
        os.chmod(tmp_name, 0o644)
        with os.fdopen(fd, "wb") as f:
            f.write(plistlib.dumps(plist_data, fmt=plistlib.FMT_XML, sort_keys=False))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, plist_path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)

    domain = _launchd_domain_target()
    subprocess.run(["launchctl", "bootout", f"{domain}/{AUTO_UPDATE_LABEL}"], capture_output=True, check=False)
    boot = subprocess.run(["launchctl", "bootstrap", domain, str(plist_path)], capture_output=True, text=True, check=False)
    if boot.returncode != 0:
        detail = (boot.stderr or boot.stdout).strip()
        print(f"clhub auto-update install: launchctl bootstrap failed: {detail}", file=sys.stderr)
        return boot.returncode

    print(f"Installed and loaded LaunchAgent: {plist_path}")
    print(f"Schedule : daily at {args.hour:02d}:{args.minute:02d} (local time)")
    print(f"Log file : {log_path}")
    return 0


def cmd_auto_update_uninstall(_args: argparse.Namespace) -> int:
    if sys.platform != "darwin":
        print("clhub auto-update uninstall: launchd is only supported on macOS.", file=sys.stderr)
        return 1
    domain = _launchd_domain_target()
    subprocess.run(["launchctl", "bootout", f"{domain}/{AUTO_UPDATE_LABEL}"], capture_output=True, check=False)
    plist_path = get_launch_agent_plist_path()
    if plist_path.exists():
        plist_path.unlink()
        print(f"Unloaded and removed LaunchAgent: {plist_path}")
    else:
        print(f"LaunchAgent already absent: {plist_path}")
    return 0


def cmd_auto_update_status(args: argparse.Namespace) -> int:
    plist_path = get_launch_agent_plist_path()
    schedule = None
    if plist_path.is_file():
        try:
            pdata = plistlib.loads(plist_path.read_bytes())
            cal = pdata.get("StartCalendarInterval")
            if isinstance(cal, dict) and "Hour" in cal and "Minute" in cal:
                schedule = f"{int(cal['Hour']):02d}:{int(cal['Minute']):02d}"
        except Exception:
            pass
    loaded = _is_launchd_loaded()
    state = read_auto_update_state()
    claude_info = detect_claude_cli(fast=True)
    verified_ver = (
        state.get("installed_version")
        if state.get("last_outcome") in ("upgraded", "up_to_date") and state.get("installed_version")
        else None
    )
    drift = detect_release_sync_drift(verified_ver) if verified_ver else None
    payload = {
        "label": AUTO_UPDATE_LABEL,
        "plist_path": str(plist_path),
        "plist_installed": plist_path.is_file(),
        "launchd_loaded": loaded,
        "schedule": schedule,
        "log_file": str(get_auto_update_log_file()),
        "state_file": str(get_auto_update_state_file()),
        "installed_claude_version": claude_info.get("version"),
        "last_checked_at": state.get("last_checked_at"),
        "last_outcome": state.get("last_outcome"),
        "latest_npm_version": state.get("latest_npm_version"),
        "failed_versions": sorted(state.get("failed_versions", {}).keys()),
        "release_sync_drift": drift,
    }
    if args.json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    print("=== CLHUB AUTO-UPDATE STATUS ===")
    print(f"LaunchAgent     : {AUTO_UPDATE_LABEL} ({'loaded' if loaded else 'not loaded'})")
    print(f"Schedule        : {'daily ' + schedule if schedule else 'not installed'}")
    print(f"Installed CLI   : {payload['installed_claude_version'] or 'missing'}")
    print(f"Last checked    : {payload['last_checked_at'] or 'never'}")
    print(f"Last outcome    : {payload['last_outcome'] or 'none'} (npm latest: {payload['latest_npm_version'] or 'unknown'})")
    if payload["failed_versions"]:
        print(f"Skipped failed  : {', '.join(payload['failed_versions'])}")
    if drift:
        print(
            f"Release sync    : DRIFT (verified {drift['verified_version']} ahead of "
            f"{', '.join(drift['stale_targets'])}; run 'clhub auto-update sync-release')"
        )
    elif verified_ver:
        print(f"Release sync    : in sync ({verified_ver})")
    print(f"Log file        : {payload['log_file']}")
    return 0


def cmd_auto_update_sync_release(args: argparse.Namespace) -> int:
    target_ver = args.version
    if not target_ver:
        state = read_auto_update_state()
        if state.get("last_outcome") in ("upgraded", "up_to_date") and state.get("installed_version"):
            target_ver = state["installed_version"]
        else:
            target_ver = detect_claude_cli(fast=True).get("version")
    if not target_ver:
        print("clhub auto-update sync-release: unable to determine verified Claude CLI version; pass --version.", file=sys.stderr)
        return 2
    try:
        result = sync_release_metadata(target_ver, dry_run=args.dry_run)
    except ValueError as err:
        print(f"clhub auto-update sync-release: {err}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0
    if not result["updated_files"]:
        print(f"Already in sync for Claude CLI {result['target_version']}.")
        return 0
    prefix = "[dry-run] Would update" if args.dry_run else "Updated"
    for fpath in result["updated_files"]:
        print(f"{prefix}: {fpath}")
    if not args.dry_run:
        print("Local files updated only (review diffs, run website check, and commit/push when ready).")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="clhub upgrade", description="clhub compatibility and upgrade manager")
    sub = parser.add_subparsers(dest="command", required=True)

    p_version = sub.add_parser("version", help="Show clhub and Claude CLI versions")
    p_version.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_version.set_defaults(func=cmd_version)

    p_status = sub.add_parser("status", help="Show clhub and Claude CLI compatibility status")
    p_status.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_status.add_argument("--brief", action="store_true", help="Single-line summary")
    p_status.add_argument("--refresh", action="store_true", help="Force remote manifest refresh")
    p_status.add_argument("--offline", action="store_true", help="Use local/cached manifest only")
    p_status.set_defaults(func=cmd_status)

    p_notice = sub.add_parser("check-notice", help="Fast non-blocking startup compatibility check")
    p_notice.set_defaults(func=cmd_check_notice)

    p_refresh = sub.add_parser("refresh-cache", help="Refresh cached remote compatibility manifest")
    p_refresh.add_argument("--timeout", type=float, default=3.0)
    p_refresh.set_defaults(func=cmd_refresh_cache)

    p_upgrade = sub.add_parser("upgrade", help="Upgrade clhub and verified Claude Code CLI")
    p_upgrade.add_argument("--dry-run", action="store_true", help="Print planned actions without executing")
    p_upgrade.add_argument("--offline", action="store_true", help="Use cached/local manifest without fetching")
    p_upgrade.add_argument("--clhub-only", action="store_true", help="Only update clhub")
    p_upgrade.add_argument("--claude-only", action="store_true", help="Only update/pin Claude Code CLI")
    p_upgrade.add_argument(
        "--from-archive",
        help="Upgrade clhub in place from a local release archive (.tar.gz/.tgz/.zip)",
    )
    p_upgrade.add_argument(
        "--from-url",
        help="Download a release archive from a trusted HTTPS URL and upgrade clhub in place",
    )
    p_upgrade.add_argument(
        "--sha256",
        help="Expected SHA-256 hex digest for --from-archive or --from-url verification",
    )
    p_upgrade.add_argument(
        "--sha256sums-url",
        help="Explicit SHA256SUMS URL for --from-url verification (defaults to sibling SHA256SUMS)",
    )
    p_upgrade.add_argument("--version", help="Explicit Claude Code CLI version to install")
    p_upgrade.add_argument("--force", action="store_true", help="Reinstall even if already at target or blocked")
    p_upgrade.add_argument("--no-verify", action="store_true", help="Skip post-upgrade self-check")
    p_upgrade.add_argument("--no-snapshot", action="store_true", help="Skip automatic pre-upgrade config snapshot")
    p_upgrade.set_defaults(func=cmd_upgrade)

    p_rollback = sub.add_parser("rollback", help="Roll back Claude Code CLI to a specific version")
    p_rollback.add_argument("version", help="Exact Claude Code CLI version to restore (e.g. 2.1.287)")
    p_rollback.add_argument("--dry-run", action="store_true")
    p_rollback.add_argument("--force", action="store_true")
    p_rollback.add_argument("--no-verify", action="store_true")
    p_rollback.add_argument("--no-snapshot", action="store_true")
    p_rollback.set_defaults(func=cmd_rollback)

    p_auto = sub.add_parser("auto-update", help="Manage daily Claude CLI auto-update with self-check and rollback")
    auto_sub = p_auto.add_subparsers(dest="auto_command", required=True)

    p_auto_run = auto_sub.add_parser("run", help="Check npm latest, upgrade if newer, test, and auto-rollback on failure")
    p_auto_run.add_argument("--dry-run", action="store_true", help="Show planned upgrade and checks without changing anything")
    p_auto_run.add_argument("--force", action="store_true", help="Retry even if already up to date, blocked, or previously failed")
    p_auto_run.add_argument("--no-notify", action="store_true", help="Disable macOS desktop notifications")
    p_auto_run.add_argument("--skip-tests", action="store_true", help="Run only basic version/governance check instead of full regression suite")
    p_auto_run.set_defaults(func=cmd_auto_update_run)

    p_auto_install = auto_sub.add_parser("install", help="Install and load daily macOS launchd auto-update job")
    p_auto_install.add_argument("--hour", type=int, default=DEFAULT_AUTO_UPDATE_HOUR, help="Local hour (0-23, default 4)")
    p_auto_install.add_argument("--minute", type=int, default=DEFAULT_AUTO_UPDATE_MINUTE, help="Local minute (0-59, default 15)")
    p_auto_install.add_argument("--registry", help="Optional npm registry URL override (HTTPS or localhost)")
    p_auto_install.set_defaults(func=cmd_auto_update_install)

    p_auto_uninstall = auto_sub.add_parser("uninstall", help="Unload and remove daily macOS launchd auto-update job")
    p_auto_uninstall.set_defaults(func=cmd_auto_update_uninstall)

    p_auto_status = auto_sub.add_parser("status", help="Show LaunchAgent schedule and last auto-update result")
    p_auto_status.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_auto_status.set_defaults(func=cmd_auto_update_status)

    p_auto_sync = auto_sub.add_parser("sync-release", help="Sync compatibility.json and local website release page to verified Claude CLI")
    p_auto_sync.add_argument("--version", help="Verified Claude CLI version (defaults to last auto-updated version)")
    p_auto_sync.add_argument("--dry-run", action="store_true", help="Show planned file updates without writing")
    p_auto_sync.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_auto_sync.set_defaults(func=cmd_auto_update_sync_release)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
