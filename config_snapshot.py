#!/usr/bin/env python3
"""Safe, zero-dependency configuration snapshot & rollback manager for clhub.

Strictly scoped to non-credential clhub config files and isolated provider
profile settings (~/.claude-<provider>/settings.json, etc.). Never accesses
host ~/.claude.json, API keys, OAuth tokens, or bridge tokens.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile

REPO_DIR = Path(__file__).resolve().parent
PROVIDERS_FILE = REPO_DIR / "providers.json"
VERSION_FILE = REPO_DIR / "VERSION"

DEFAULT_SNAPSHOT_MAX = 20
LABEL_RE = re.compile(r"[^A-Za-z0-9._-]+")
SNAPSHOT_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
PROFILE_NAME_RE = re.compile(r"^\.claude-[A-Za-z0-9_-]+$")

# Strict non-credential allowlists. Keys, tokens, logs, locks, and host config are never included.
CONFIG_ALLOWLIST: tuple[str, ...] = (
    "compatibility_cache.json",
    "auto_update_state.json",
    "models_cache.json",
)

PROFILE_ALLOWLIST: tuple[str, ...] = (
    "settings.json",
    "preferred_account",
    "rotation-rules.json",
)

FORBIDDEN_FILENAMES: frozenset[str] = frozenset(
    {
        "bridge_token",
        ".claude.json",
    }
)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sanitize_label(label: str | None) -> str:
    raw = (label or "manual").strip()
    cleaned = LABEL_RE.sub("-", raw).strip("-.")[:40]
    return cleaned or "manual"


def get_home_dir(home_dir: Path | None = None) -> Path:
    return (home_dir or Path.home()).resolve()


def get_config_dir(home_dir: Path | None = None) -> Path:
    return get_home_dir(home_dir) / ".config" / "clhub"


def get_snapshot_dir(home_dir: Path | None = None, snapshot_dir: Path | None = None) -> Path:
    if snapshot_dir is not None:
        return snapshot_dir.expanduser().resolve()
    override = os.environ.get("CLHUB_SNAPSHOT_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return get_config_dir(home_dir) / "snapshots"


def get_snapshot_max() -> int:
    raw = os.environ.get("CLHUB_SNAPSHOT_MAX", "").strip()
    if raw:
        try:
            val = int(raw)
            if val >= 1:
                return val
        except ValueError:
            pass
    return DEFAULT_SNAPSHOT_MAX


def _read_clhub_version(repo_dir: Path = REPO_DIR) -> str:
    vf = repo_dir / "VERSION"
    if vf.is_file():
        return vf.read_text(encoding="utf-8").strip() or "0.0.0"
    return "0.0.0"


def _load_profile_names(repo_dir: Path = REPO_DIR) -> list[str]:
    reg = repo_dir / "providers.json"
    names: list[str] = []
    if reg.is_file():
        try:
            data = json.loads(reg.read_text(encoding="utf-8"))
            for p in data.get("providers", []):
                if not isinstance(p, dict):
                    continue
                pid = str(p.get("id", "")).strip()
                prof = str(p.get("profile") or (f".claude-{pid}" if pid else "")).strip()
                if PROFILE_NAME_RE.match(prof) and prof not in names:
                    names.append(prof)
        except Exception:
            pass
    return sorted(names)


def _is_safe_regular_file(path: Path) -> bool:
    return path.exists() and not path.is_symlink() and path.is_file()


def _atomic_write_bytes(dest: Path, data: bytes, mode: int = 0o600) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(dest.parent, 0o700)
    except OSError:
        pass
    fd, tmp_name = tempfile.mkstemp(prefix=".clhub-snap-", dir=str(dest.parent))
    try:
        os.chmod(tmp_name, mode)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, dest)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def discover_snapshot_targets(
    *,
    home_dir: Path | None = None,
    repo_dir: Path = REPO_DIR,
) -> list[tuple[str, str, Path]]:
    """Return sorted list of (scope, relpath, abs_path) for existing allowlisted config files."""
    home = get_home_dir(home_dir)
    cfg_dir = get_config_dir(home)
    targets: list[tuple[str, str, Path]] = []

    for fname in CONFIG_ALLOWLIST:
        if fname in FORBIDDEN_FILENAMES:
            continue
        candidate = cfg_dir / fname
        if _is_safe_regular_file(candidate):
            targets.append(("config", fname, candidate))

    for prof in _load_profile_names(repo_dir):
        if not PROFILE_NAME_RE.match(prof):
            continue
        prof_dir = home / prof
        if not prof_dir.is_dir() or prof_dir.is_symlink():
            continue
        for fname in PROFILE_ALLOWLIST:
            if fname in FORBIDDEN_FILENAMES:
                continue
            candidate = prof_dir / fname
            if _is_safe_regular_file(candidate):
                targets.append((f"profile:{prof}", fname, candidate))

    return targets


def _resolve_target_path(scope: str, relpath: str, home_dir: Path) -> Path:
    if "/" in relpath or "\\" in relpath or relpath in ("", ".", "..") or relpath in FORBIDDEN_FILENAMES:
        raise ValueError(f"Disallowed snapshot relpath: {relpath!r}")
    if scope == "config":
        if relpath not in CONFIG_ALLOWLIST:
            raise ValueError(f"File {relpath!r} is not in config allowlist")
        return get_config_dir(home_dir) / relpath
    if scope.startswith("profile:"):
        prof = scope.split(":", 1)[1]
        if not PROFILE_NAME_RE.match(prof):
            raise ValueError(f"Disallowed profile scope: {scope!r}")
        if relpath not in PROFILE_ALLOWLIST:
            raise ValueError(f"File {relpath!r} is not in profile allowlist")
        return home_dir / prof / relpath
    raise ValueError(f"Unknown snapshot scope: {scope!r}")


def _prune_old_snapshots(snap_root: Path, max_keep: int) -> list[str]:
    if max_keep < 1 or not snap_root.is_dir():
        return []
    entries = list_snapshots(snapshot_dir=snap_root)
    if len(entries) <= max_keep:
        return []
    removed: list[str] = []
    # list_snapshots returns newest first; prune from the tail.
    for old in entries[max_keep:]:
        sid = old.get("id", "")
        if sid and SNAPSHOT_ID_RE.match(sid):
            target = snap_root / sid
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
                removed.append(sid)
    return removed


def create_snapshot(
    *,
    label: str = "manual",
    home_dir: Path | None = None,
    repo_dir: Path = REPO_DIR,
    snapshot_dir: Path | None = None,
    claude_cli_version: str | None = None,
    max_keep: int | None = None,
) -> dict:
    """Capture an atomic, SHA-256 verified snapshot of allowlisted clhub config files."""
    home = get_home_dir(home_dir)
    snap_root = get_snapshot_dir(home, snapshot_dir)
    snap_root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(snap_root, 0o700)
    except OSError:
        pass

    clean_label = _sanitize_label(label)
    ts_prefix = datetime.now().strftime("%Y%m%d-%H%M%S")
    snap_id = f"{ts_prefix}-{clean_label}"
    suffix = 1
    while (snap_root / snap_id).exists():
        suffix += 1
        snap_id = f"{ts_prefix}-{clean_label}-{suffix}"

    targets = discover_snapshot_targets(home_dir=home, repo_dir=repo_dir)
    tmp_dir = Path(tempfile.mkdtemp(prefix=".snap-build-", dir=str(snap_root)))
    try:
        os.chmod(tmp_dir, 0o700)
        files_meta: list[dict] = []
        for scope, relpath, src_path in targets:
            raw = src_path.read_bytes()
            if scope == "config":
                arc_rel = f"files/config/{relpath}"
            else:
                prof = scope.split(":", 1)[1]
                arc_rel = f"files/profiles/{prof}/{relpath}"
            dst_path = tmp_dir / arc_rel
            _atomic_write_bytes(dst_path, raw, mode=0o600)
            files_meta.append(
                {
                    "scope": scope,
                    "relpath": relpath,
                    "archive_path": arc_rel,
                    "sha256": _sha256_bytes(raw),
                    "size_bytes": len(raw),
                }
            )

        manifest = {
            "schema_version": 1,
            "id": snap_id,
            "label": clean_label,
            "created_at": _now_iso(),
            "clhub_version": _read_clhub_version(repo_dir),
            "claude_cli_version": claude_cli_version,
            "file_count": len(files_meta),
            "files": files_meta,
        }
        _atomic_write_bytes(
            tmp_dir / "manifest.json",
            (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
            mode=0o600,
        )
        final_dir = snap_root / snap_id
        os.replace(tmp_dir, final_dir)
    except Exception:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

    cap = max_keep if max_keep is not None else get_snapshot_max()
    pruned = _prune_old_snapshots(snap_root, cap)
    manifest["snapshot_dir"] = str(snap_root / snap_id)
    manifest["pruned"] = pruned
    return manifest


def load_snapshot_manifest(
    snapshot_id: str,
    *,
    home_dir: Path | None = None,
    snapshot_dir: Path | None = None,
) -> tuple[dict, Path]:
    snap_root = get_snapshot_dir(home_dir, snapshot_dir)
    if snapshot_id == "latest":
        entries = list_snapshots(home_dir=home_dir, snapshot_dir=snap_root)
        if not entries:
            raise FileNotFoundError(f"No snapshots found in {snap_root}")
        snapshot_id = entries[0]["id"]

    if not SNAPSHOT_ID_RE.match(snapshot_id):
        raise ValueError(f"Invalid snapshot ID: {snapshot_id!r}")

    snap_path = snap_root / snapshot_id
    manifest_file = snap_path / "manifest.json"
    if not manifest_file.is_file() or manifest_file.is_symlink():
        raise FileNotFoundError(f"Snapshot not found: {snapshot_id}")

    data = json.loads(manifest_file.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise ValueError(f"Unsupported or corrupt snapshot manifest: {snapshot_id}")
    return data, snap_path


def list_snapshots(
    *,
    home_dir: Path | None = None,
    snapshot_dir: Path | None = None,
) -> list[dict]:
    snap_root = get_snapshot_dir(home_dir, snapshot_dir)
    if not snap_root.is_dir():
        return []
    out: list[dict] = []
    for child in snap_root.iterdir():
        if child.name.startswith(".") or not child.is_dir() or child.is_symlink():
            continue
        mf = child / "manifest.json"
        if not mf.is_file() or mf.is_symlink():
            continue
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("schema_version") == 1:
                out.append(
                    {
                        "id": data.get("id", child.name),
                        "label": data.get("label", ""),
                        "created_at": data.get("created_at", ""),
                        "clhub_version": data.get("clhub_version", ""),
                        "claude_cli_version": data.get("claude_cli_version"),
                        "file_count": int(data.get("file_count", len(data.get("files", [])))),
                        "path": str(child),
                    }
                )
        except Exception:
            continue
    out.sort(key=lambda item: (item["created_at"], item["id"]), reverse=True)
    return out


def restore_snapshot(
    snapshot_id: str,
    *,
    dry_run: bool = False,
    backup_before_restore: bool = True,
    home_dir: Path | None = None,
    repo_dir: Path = REPO_DIR,
    snapshot_dir: Path | None = None,
) -> dict:
    """Verify SHA-256 checksums and atomically restore allowlisted config files."""
    home = get_home_dir(home_dir)
    snap_root = get_snapshot_dir(home, snapshot_dir)
    manifest, snap_path = load_snapshot_manifest(snapshot_id, home_dir=home, snapshot_dir=snap_root)
    files = manifest.get("files", [])
    if not isinstance(files, list):
        raise ValueError("Snapshot manifest has invalid 'files' list")

    # Pass 1: validate every entry & SHA-256 before writing anything (fail-closed).
    plan: list[tuple[Path, bytes, dict]] = []
    for entry in files:
        scope = str(entry.get("scope", ""))
        relpath = str(entry.get("relpath", ""))
        arc_rel = str(entry.get("archive_path", ""))
        expected_sha = str(entry.get("sha256", ""))
        dest_path = _resolve_target_path(scope, relpath, home)

        src_path = (snap_path / arc_rel).resolve()
        try:
            src_path.relative_to(snap_path.resolve())
        except ValueError as err:
            raise ValueError(f"Snapshot archive path escapes snapshot directory: {arc_rel!r}") from err

        if not _is_safe_regular_file(src_path):
            raise FileNotFoundError(f"Missing file inside snapshot: {arc_rel}")
        raw = src_path.read_bytes()
        actual_sha = _sha256_bytes(raw)
        if actual_sha != expected_sha:
            raise ValueError(
                f"SHA-256 mismatch for {scope}/{relpath}: expected {expected_sha}, got {actual_sha}"
            )
        plan.append((dest_path, raw, entry))

    if dry_run:
        return {
            "id": manifest["id"],
            "dry_run": True,
            "backup_snapshot_id": None,
            "restored_count": len(plan),
            "files": [
                {"scope": e["scope"], "relpath": e["relpath"], "dest": str(dest)}
                for dest, _, e in plan
            ],
        }

    backup_id: str | None = None
    if backup_before_restore:
        backup = create_snapshot(
            label="pre-restore",
            home_dir=home,
            repo_dir=repo_dir,
            snapshot_dir=snap_root,
        )
        backup_id = backup["id"]

    # Pass 2: atomic restore.
    restored: list[dict] = []
    for dest_path, raw, entry in plan:
        if dest_path.is_symlink():
            raise ValueError(f"Refusing to overwrite symlink destination: {dest_path}")
        _atomic_write_bytes(dest_path, raw, mode=0o600)
        restored.append({"scope": entry["scope"], "relpath": entry["relpath"], "dest": str(dest_path)})

    return {
        "id": manifest["id"],
        "dry_run": False,
        "backup_snapshot_id": backup_id,
        "restored_count": len(restored),
        "files": restored,
    }


def delete_snapshot(
    snapshot_id: str,
    *,
    home_dir: Path | None = None,
    snapshot_dir: Path | None = None,
) -> dict:
    snap_root = get_snapshot_dir(home_dir, snapshot_dir)
    manifest, snap_path = load_snapshot_manifest(snapshot_id, home_dir=home_dir, snapshot_dir=snap_root)
    shutil.rmtree(snap_path)
    return {"deleted": True, "id": manifest["id"], "path": str(snap_path)}


def cmd_create(args: argparse.Namespace) -> int:
    claude_ver = None
    try:
        import upgrade

        claude_ver = upgrade.detect_claude_cli(fast=True).get("version")
    except Exception:
        pass
    snap = create_snapshot(label=args.label, claude_cli_version=claude_ver)
    if args.json:
        print(json.dumps(snap, indent=2, ensure_ascii=False))
        return 0
    print(f"Created snapshot: {snap['id']} ({snap['file_count']} file(s))")
    print(f"Location        : {snap['snapshot_dir']}")
    if snap.get("pruned"):
        print(f"Pruned oldest   : {', '.join(snap['pruned'])}")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    items = list_snapshots()
    if args.json:
        print(json.dumps({"snapshots": items}, indent=2, ensure_ascii=False))
        return 0
    if not items:
        print("No configuration snapshots found. Run 'clhub snapshot create' to create one.")
        return 0
    print("=== CLHUB CONFIGURATION SNAPSHOTS ===")
    print(f"{'ID':<34} {'FILES':<6} {'CLHUB':<8} {'CLAUDE':<10} {'CREATED AT'}")
    print("-" * 86)
    for item in items:
        print(
            f"{item['id']:<34} {item['file_count']:<6} "
            f"{item['clhub_version'] or '-':<8} {item['claude_cli_version'] or '-':<10} {item['created_at']}"
        )
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    try:
        manifest, snap_path = load_snapshot_manifest(args.snapshot_id)
    except Exception as err:
        print(f"clhub snapshot error: {err}", file=sys.stderr)
        return 1
    if args.json:
        payload = dict(manifest)
        payload["path"] = str(snap_path)
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0
    print(f"Snapshot ID : {manifest['id']}")
    print(f"Label       : {manifest.get('label', '')}")
    print(f"Created at  : {manifest.get('created_at', '')}")
    print(f"Versions    : clhub {manifest.get('clhub_version') or '-'} | claude {manifest.get('claude_cli_version') or '-'}")
    print(f"Files ({manifest.get('file_count', 0)}):")
    for f in manifest.get("files", []):
        print(f"  - [{f['scope']}] {f['relpath']} ({f['size_bytes']} B, sha256={f['sha256'][:12]}...)")
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    try:
        res = restore_snapshot(
            args.snapshot_id,
            dry_run=args.dry_run,
            backup_before_restore=not args.no_backup,
        )
    except Exception as err:
        print(f"clhub snapshot restore error: {err}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    prefix = "[dry-run] " if res["dry_run"] else ""
    print(f"{prefix}Restored snapshot {res['id']} ({res['restored_count']} file(s)):")
    for item in res["files"]:
        print(f"  - [{item['scope']}] {item['relpath']} -> {item['dest']}")
    if res.get("backup_snapshot_id"):
        print(f"Safety backup   : {res['backup_snapshot_id']} (undo with: clhub snapshot restore {res['backup_snapshot_id']})")
    return 0


def cmd_delete(args: argparse.Namespace) -> int:
    try:
        res = delete_snapshot(args.snapshot_id)
    except Exception as err:
        print(f"clhub snapshot delete error: {err}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    print(f"Deleted snapshot: {res['id']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clhub snapshot",
        description="Manage non-credential clhub configuration snapshots and rollbacks",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_create = sub.add_parser("create", help="Create a new configuration snapshot")
    p_create.add_argument("--label", default="manual", help="Short label (e.g. pre-upgrade, manual)")
    p_create.add_argument("--json", action="store_true", help="Output JSON")
    p_create.set_defaults(func=cmd_create)

    p_list = sub.add_parser("list", help="List available configuration snapshots")
    p_list.add_argument("--json", action="store_true", help="Output JSON")
    p_list.set_defaults(func=cmd_list)

    p_show = sub.add_parser("show", help="Show files and metadata inside a snapshot")
    p_show.add_argument("snapshot_id", help="Snapshot ID or 'latest'")
    p_show.add_argument("--json", action="store_true", help="Output JSON")
    p_show.set_defaults(func=cmd_show)

    p_restore = sub.add_parser("restore", help="Restore configuration files from a snapshot")
    p_restore.add_argument("snapshot_id", help="Snapshot ID or 'latest'")
    p_restore.add_argument("--dry-run", action="store_true", help="Verify and preview restore without writing")
    p_restore.add_argument("--no-backup", action="store_true", help="Skip creating a pre-restore safety snapshot")
    p_restore.add_argument("--json", action="store_true", help="Output JSON")
    p_restore.set_defaults(func=cmd_restore)

    p_del = sub.add_parser("delete", help="Delete a configuration snapshot")
    p_del.add_argument("snapshot_id", help="Snapshot ID")
    p_del.add_argument("--json", action="store_true", help="Output JSON")
    p_del.set_defaults(func=cmd_delete)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
