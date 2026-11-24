#!/usr/bin/env python3
"""
profile_sync.py — Idempotent, atomic sync of baseline skills, selected plugins,
and statusLine from host ~/.claude into isolated clhub profile directories.

Preserves each profile's own model, modelPicker, modelSettings, hooks, and
already-enabled plugins (e.g. cc-suite, swift-lsp). Never touches ~/.claude.json.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

MANAGED_PLUGINS = {
    "caveman@caveman": "caveman",
    "avoid-ai-writing@conorbronsdon-skills": "conorbronsdon-skills",
}


def atomic_write_json(path: str, data: dict) -> None:
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    if os.path.exists(path):
        shutil.copy2(path, path + ".bak")
    fd, tmp = tempfile.mkstemp(prefix=f".{os.path.basename(path)}-", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def load_json(path: str, default: dict) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else default
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default


def ensure_symlink(target: str, link_path: str) -> None:
    if not os.path.exists(target):
        return
    if os.path.islink(link_path):
        if os.path.realpath(link_path) == os.path.realpath(target):
            return
        os.unlink(link_path)
    elif os.path.exists(link_path):
        return
    os.symlink(target, link_path)


def sync_plugins_tree(host_claude: str, profile_dir: str) -> None:
    host_plugins = os.path.join(host_claude, "plugins")
    prof_plugins = os.path.join(profile_dir, "plugins")
    if not os.path.isdir(host_plugins):
        return
    os.makedirs(prof_plugins, exist_ok=True)

    for sub in ("cache", "marketplaces"):
        host_sub = os.path.join(host_plugins, sub)
        prof_sub = os.path.join(prof_plugins, sub)
        if not os.path.isdir(host_sub):
            continue
        os.makedirs(prof_sub, exist_ok=True)
        for mkt in set(MANAGED_PLUGINS.values()):
            src = os.path.join(host_sub, mkt)
            dst = os.path.join(prof_sub, mkt)
            if os.path.exists(src):
                ensure_symlink(src, dst)

    # Merge installed_plugins.json
    host_installed = load_json(os.path.join(host_plugins, "installed_plugins.json"), {"version": 2, "plugins": {}})
    prof_installed_path = os.path.join(prof_plugins, "installed_plugins.json")
    prof_installed = load_json(prof_installed_path, {"version": 2, "plugins": {}})
    prof_installed.setdefault("version", 2)
    prof_map = prof_installed.setdefault("plugins", {})
    host_map = host_installed.get("plugins", {})

    changed = False
    for plugin_id in MANAGED_PLUGINS:
        if plugin_id in host_map and prof_map.get(plugin_id) != host_map[plugin_id]:
            prof_map[plugin_id] = host_map[plugin_id]
            changed = True
    if changed or not os.path.exists(prof_installed_path):
        atomic_write_json(prof_installed_path, prof_installed)

    # Merge known_marketplaces.json
    host_km = load_json(os.path.join(host_plugins, "known_marketplaces.json"), {})
    prof_km_path = os.path.join(prof_plugins, "known_marketplaces.json")
    prof_km = load_json(prof_km_path, {})
    km_changed = False
    for mkt in set(MANAGED_PLUGINS.values()):
        if mkt in host_km and prof_km.get(mkt) != host_km[mkt]:
            prof_km[mkt] = host_km[mkt]
            km_changed = True
    if km_changed or not os.path.exists(prof_km_path):
        atomic_write_json(prof_km_path, prof_km)


def sync_settings(host_claude: str, profile_dir: str, statusline_script: str) -> None:
    host_settings = load_json(os.path.join(host_claude, "settings.json"), {})
    prof_settings_path = os.path.join(profile_dir, "settings.json")
    prof_settings = load_json(prof_settings_path, {})
    before = json.dumps(prof_settings, sort_keys=True)

    # StatusLine (caveman + project name)
    if os.path.exists(statusline_script):
        prof_settings["statusLine"] = {
            "type": "command",
            "command": f'bash "{statusline_script}"',
        }

    # Enable selected plugins while preserving existing profile plugins
    enabled = prof_settings.setdefault("enabledPlugins", {})
    host_enabled = host_settings.get("enabledPlugins", {})
    for plugin_id in MANAGED_PLUGINS:
        if host_enabled.get(plugin_id, True):
            enabled[plugin_id] = True

    # Ensure marketplaces for selected plugins exist
    extra_mkts = prof_settings.setdefault("extraKnownMarketplaces", {})
    host_mkts = host_settings.get("extraKnownMarketplaces", {})
    for mkt in set(MANAGED_PLUGINS.values()):
        if mkt in host_mkts and mkt not in extra_mkts:
            extra_mkts[mkt] = host_mkts[mkt]

    if json.dumps(prof_settings, sort_keys=True) != before or not os.path.exists(prof_settings_path):
        atomic_write_json(prof_settings_path, prof_settings)


def sync_profile(profile_dir: str, statusline_script: str, host_claude: str = "") -> None:
    if not host_claude:
        host_claude = os.path.expanduser("~/.claude")
    profile_dir = os.path.expanduser(profile_dir)
    if os.path.realpath(profile_dir) == os.path.realpath(host_claude):
        return
    os.makedirs(profile_dir, exist_ok=True)
    ensure_symlink(os.path.join(host_claude, "CLAUDE.md"), os.path.join(profile_dir, "CLAUDE.md"))
    ensure_symlink(os.path.join(host_claude, "skills"), os.path.join(profile_dir, "skills"))
    sync_plugins_tree(host_claude, profile_dir)
    sync_settings(host_claude, profile_dir, statusline_script)


def sync_all_profiles(registry_path: str, statusline_script: str, host_claude: str = "") -> list:
    if not host_claude:
        host_claude = os.path.expanduser("~/.claude")
    home = os.path.dirname(host_claude)
    reg = load_json(registry_path, {})
    synced = []
    for p in reg.get("providers", []):
        prof_name = p.get("profile") or (".claude-" + p.get("id", ""))
        if not prof_name:
            continue
        prof_path = os.path.join(home, prof_name)
        if os.path.isdir(prof_path):
            sync_profile(prof_path, statusline_script, host_claude)
            synced.append(prof_path)
    return synced


def update_plugins(registry_path: str, statusline_script: str, host_claude: str = "") -> int:
    if not host_claude:
        host_claude = os.path.expanduser("~/.claude")
    env = dict(os.environ)
    env["CLAUDE_CONFIG_DIR"] = host_claude
    rc = 0
    for plugin_id in MANAGED_PLUGINS:
        print(f"Updating {plugin_id} in {host_claude}...")
        res = subprocess.run(["claude", "plugin", "update", plugin_id], env=env, check=False)
        if res.returncode != 0:
            rc = res.returncode
    synced = sync_all_profiles(registry_path, statusline_script, host_claude)
    print(f"Synced {len(synced)} profile(s).")
    return rc


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: profile_sync.py <sync|sync-all|update-plugins> ...", file=sys.stderr)
        return 1
    cmd = sys.argv[1]
    script_dir = os.path.dirname(os.path.abspath(__file__))
    default_sl = os.path.join(script_dir, "clhub-statusline.sh")
    default_reg = os.path.join(script_dir, "providers.json")

    if cmd == "sync":
        if len(sys.argv) < 3:
            return 1
        profile = sys.argv[2]
        sl = sys.argv[3] if len(sys.argv) > 3 else default_sl
        sync_profile(profile, sl)
        return 0
    if cmd == "sync-all":
        reg = sys.argv[2] if len(sys.argv) > 2 else default_reg
        sl = sys.argv[3] if len(sys.argv) > 3 else default_sl
        synced = sync_all_profiles(reg, sl)
        for p in synced:
            print(f"  [SYNC] {p}")
        return 0
    if cmd == "update-plugins":
        reg = sys.argv[2] if len(sys.argv) > 2 else default_reg
        sl = sys.argv[3] if len(sys.argv) > 3 else default_sl
        return update_plugins(reg, sl)

    print(f"Unknown command: {cmd}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
