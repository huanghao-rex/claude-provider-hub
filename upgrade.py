#!/usr/bin/env python3
"""Compatibility manifest, update notices, and safe upgrade manager for clhub."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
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

SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?$")
VERSION_IN_OUTPUT_RE = re.compile(r"\b(\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)\b")
BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")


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
                f"Download the latest clhub package from {release_url} and run ./install.sh."
            )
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


def cmd_upgrade(args: argparse.Namespace) -> int:
    if args.clhub_only and args.claude_only:
        print("clhub upgrade error: --clhub-only and --claude-only are mutually exclusive.", file=sys.stderr)
        return 1

    manifest, source, fetch_error = load_manifest(
        refresh=not args.offline,
        offline=args.offline,
        allow_network=not args.offline,
    )
    print(f"Manifest loaded from {source} (updated {manifest.get('updated_at', 'unknown')}).")
    if fetch_error:
        print(f"Warning: remote manifest fetch failed ({fetch_error}); using {source} manifest.", file=sys.stderr)

    if not args.claude_only:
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
            if not shutil.which("npm"):
                print(
                    "clhub upgrade error: npm not found in PATH. Install Node.js/npm first, "
                    f"then run: npm install -g {cc['package']}@{target_version}",
                    file=sys.stderr,
                )
                return 1
            cmd = build_npm_install_cmd(cc["package"], target_version, claude_info)
            if args.dry_run:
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
            if previous_version:
                print(
                    f"Verification failed. Roll back with: clhub rollback {previous_version} "
                    f"(or: npm install -g {manifest['claude_cli']['package']}@{previous_version})",
                    file=sys.stderr,
                )
            return 1

    return 0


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
        version=args.version,
        force=args.force,
        no_verify=args.no_verify,
    )
    return cmd_upgrade(upgrade_args)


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
    p_upgrade.add_argument("--version", help="Explicit Claude Code CLI version to install")
    p_upgrade.add_argument("--force", action="store_true", help="Reinstall even if already at target or blocked")
    p_upgrade.add_argument("--no-verify", action="store_true", help="Skip post-upgrade self-check")
    p_upgrade.set_defaults(func=cmd_upgrade)

    p_rollback = sub.add_parser("rollback", help="Roll back Claude Code CLI to a specific version")
    p_rollback.add_argument("version", help="Exact Claude Code CLI version to restore (e.g. 2.1.287)")
    p_rollback.add_argument("--dry-run", action="store_true")
    p_rollback.add_argument("--force", action="store_true")
    p_rollback.add_argument("--no-verify", action="store_true")
    p_rollback.set_defaults(func=cmd_rollback)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
