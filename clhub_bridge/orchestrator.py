"""Zero-modification orchestrator integration exporter (`clhub export`).

Generates ready-to-use environment variables, CLI launch commands, and
machine-readable contracts for running `clhub`-managed providers inside
external agent orchestrators such as Multica (L3 team workspace) and
Orca (L2 local/remote ADE) without modifying those tools.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import sys
from typing import Any, Dict, List, Optional, Tuple
import urllib.parse

from clhub_bridge.endpoints import apply_endpoint_overrides

REPO_DIR = Path(__file__).resolve().parent.parent
DEFAULT_REGISTRY = REPO_DIR / "providers.json"
DEFAULT_BRIDGE_PORT = 58488

UNSET_ENV_VARS: Tuple[str, ...] = (
    "ANTHROPIC_API_KEY",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
    "CLAUDE_CODE_OAUTH_SCOPES",
    "ANTHROPIC_MODEL",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS",
)


def _load_providers(registry_path: Path = DEFAULT_REGISTRY) -> List[Dict[str, Any]]:
    with registry_path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    providers = data.get("providers", [])
    return apply_endpoint_overrides(providers) if isinstance(providers, list) else []


def _find_provider(target: str, registry_path: Path = DEFAULT_REGISTRY) -> Optional[Dict[str, Any]]:
    needle = (target or "").strip().lower()
    if not needle:
        return None
    for p in _load_providers(registry_path):
        pid = str(p.get("id") or "").lower()
        alias = str(p.get("alias") or "").lower()
        if needle in (pid, alias):
            return p
    return None


def _read_saved_profile_model(profile_dir: Path) -> str:
    settings_path = profile_dir / "settings.json"
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("model"), str):
            return data["model"].strip()
    except Exception:
        pass
    return ""


def _resolve_secret(
    provider: Dict[str, Any],
    *,
    home_dir: Path,
    environ: Dict[str, str],
) -> Tuple[Optional[str], str]:
    pid = str(provider.get("id") or "")
    proto = str(provider.get("protocol") or "")
    auth = str(provider.get("auth") or "")

    if proto == "local-process":
        token_path = home_dir / ".claude-agy" / "bridge_token"
        if token_path.is_file():
            tok = token_path.read_text(encoding="utf-8").strip()
            if tok:
                return tok, f"file:{token_path}"
        return "clhub-local-auth", "default:clhub-local-auth"

    if auth == "local":
        return "ollama-local-key", "local"

    if auth == "subscription":
        return None, "subscription"

    key_env = str(provider.get("key_env") or "")
    alt_env = str(provider.get("alt_env") or "")
    if key_env and environ.get(key_env):
        return environ[key_env].strip(), f"env:{key_env}"
    if alt_env and environ.get(alt_env):
        return environ[alt_env].strip(), f"env:{alt_env}"

    for rel in (f".config/clhub/keys/{pid}", f".config/clagy/keys/{pid}"):
        key_file = home_dir / rel
        if key_file.is_file() and key_file.stat().st_size > 0:
            val = key_file.read_text(encoding="utf-8").strip()
            if val:
                return val, f"file:{key_file}"

    return None, "missing"


def _mask_secret(value: Optional[str], source: str) -> str:
    if not value:
        return f"<MISSING:{source}>"
    if value in ("clhub-local-auth", "ollama-local-key"):
        return value
    if len(value) <= 8:
        return f"<REDACTED:{source}>"
    return f"<REDACTED:{source}:{value[:4]}...{value[-4:]}>"


def _resolve_bridge_token(home_dir: Path) -> Tuple[str, str]:
    token_path = home_dir / ".claude-agy" / "bridge_token"
    if token_path.is_file():
        tok = token_path.read_text(encoding="utf-8").strip()
        if tok:
            return tok, f"file:{token_path}"
    return "clhub-local-auth", "default:clhub-local-auth"


def _build_openai_base_url(
    port: int,
    pid: str,
    proto: str,
    base_url: str,
    task_id: Optional[str] = None,
    worktree: Optional[str] = None,
) -> str:
    if proto not in ("local-process", "openai-chat", "anthropic"):
        return base_url
    prefix = f"http://127.0.0.1:{port}" if proto == "local-process" else f"http://127.0.0.1:{port}/providers/{pid}"
    if task_id and task_id.strip():
        prefix += f"/tasks/{urllib.parse.quote(task_id.strip(), safe='@._-')}"
    if worktree and worktree.strip():
        prefix += f"/wt/{urllib.parse.quote(worktree.strip(), safe='@._-')}"
    return f"{prefix}/v1"


def build_export_spec(
    provider_query: str,
    *,
    model_override: Optional[str] = None,
    task_id: Optional[str] = None,
    worktree: Optional[str] = None,
    reveal_secrets: bool = False,
    direct_anthropic: bool = False,
    port: int = DEFAULT_BRIDGE_PORT,
    registry_path: Path = DEFAULT_REGISTRY,
    home_dir: Optional[Path] = None,
    environ: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    provider = _find_provider(provider_query, registry_path=registry_path)
    if provider is None:
        raise ValueError(f"Unknown provider '{provider_query}'. Run 'clhub list' for supported options.")

    home = home_dir or Path.home()
    env_src = environ if environ is not None else dict(os.environ)

    pid = str(provider["id"])
    name = str(provider.get("name") or pid)
    alias = str(provider.get("alias") or f"clhub {pid}")
    proto = str(provider.get("protocol") or "")
    auth = str(provider.get("auth") or "")
    base_url = str(provider.get("base_url") or "").rstrip("/")
    default_model = str(provider.get("default_model") or "")
    context_tokens = int(provider.get("context") or 1000000)
    profile_name = str(provider.get("profile") or f".claude-{pid}")
    profile_dir = home / profile_name

    saved_model = _read_saved_profile_model(profile_dir)
    explicit_model = (model_override or "").strip() or env_src.get("CLHUB_MODEL", "").strip()
    effective_model = explicit_model or saved_model or default_model

    secret_val, secret_source = _resolve_secret(provider, home_dir=home, environ=env_src)
    bridge_token_val, bridge_token_source = _resolve_bridge_token(home)
    use_direct = bool(direct_anthropic or env_src.get("CLHUB_DIRECT_ANTHROPIC") == "1")
    bridge_supported = proto in ("local-process", "openai-chat", "anthropic")
    requires_bridge = proto in ("local-process", "openai-chat") or (proto == "anthropic" and not use_direct)

    if proto == "local-process":
        anthropic_base_url = f"http://127.0.0.1:{port}"
        sonnet_model = env_src.get("CLHUB_AGY_SONNET_MODEL") or "gemini-4-carbon-medium"
        opus_model = env_src.get("CLHUB_AGY_OPUS_MODEL") or "gemini-4-hydrogen-high"
        fast_model = env_src.get("CLHUB_AGY_FAST_MODEL") or "gemini-3.8-flash-high"
        haiku_model = env_src.get("CLHUB_AGY_HAIKU_MODEL") or "gemini-3.8-flash-medium"
        subagent_model = env_src.get("CLHUB_SUBAGENT_MODEL") or fast_model
    elif proto == "openai-chat":
        anthropic_base_url = f"http://127.0.0.1:{port}/providers/{pid}"
        opus_model = sonnet_model = haiku_model = subagent_model = effective_model
    elif proto == "anthropic":
        anthropic_base_url = base_url if use_direct else f"http://127.0.0.1:{port}/providers/{pid}"
        opus_model = sonnet_model = haiku_model = subagent_model = effective_model
    elif pid == "codex" and auth == "subscription":
        anthropic_base_url = base_url
        opus_model = sonnet_model = haiku_model = subagent_model = effective_model
    else:
        raise ValueError(f"Unsupported protocol '{proto}' for provider '{pid}'")

    openai_base_url = _build_openai_base_url(
        port, pid, proto, base_url, task_id=task_id, worktree=worktree
    )

    ready = (auth in ("subscription", "local")) or (secret_val is not None)
    token_value = secret_val if (reveal_secrets and secret_val is not None) else _mask_secret(secret_val, secret_source)
    bridge_token_display = bridge_token_val if reveal_secrets else _mask_secret(bridge_token_val, bridge_token_source)

    env_map: Dict[str, str] = {
        "CLAUDE_CONFIG_DIR": str(profile_dir),
        "CLAUDE_CODE_MAX_CONTEXT_TOKENS": str(context_tokens),
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    }
    compact_window = (context_tokens * 3) // 4
    if compact_window >= 100000:
        env_map["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(compact_window)

    if pid != "codex":
        env_map["ANTHROPIC_BASE_URL"] = anthropic_base_url
        env_map["ANTHROPIC_AUTH_TOKEN"] = token_value
        env_map["ANTHROPIC_DEFAULT_OPUS_MODEL"] = opus_model
        env_map["ANTHROPIC_DEFAULT_SONNET_MODEL"] = sonnet_model
        env_map["ANTHROPIC_DEFAULT_HAIKU_MODEL"] = haiku_model
        env_map["CLAUDE_CODE_SUBAGENT_MODEL"] = subagent_model
        if explicit_model:
            env_map["ANTHROPIC_MODEL"] = explicit_model
    else:
        env_map["CLCD_MODEL"] = effective_model

    custom_headers: List[str] = []
    if task_id and task_id.strip():
        env_map["CLHUB_TASK_ID"] = task_id.strip()
        custom_headers.append(f"X-Clhub-Task-Id: {task_id.strip()}")
    if worktree and worktree.strip():
        env_map["CLHUB_WORKTREE"] = worktree.strip()
        custom_headers.append(f"X-Clhub-Worktree: {worktree.strip()}")
    if custom_headers and pid != "codex":
        env_map["ANTHROPIC_CUSTOM_HEADERS"] = "\n".join(custom_headers)

    prerequisites: List[str] = []
    if requires_bridge:
        prerequisites.append(f"clhub bridge start --port {port}")
    if not ready:
        prerequisites.append(f"clhub key set {pid}")

    bridge_prerequisites: List[str] = []
    if bridge_supported:
        bridge_prerequisites.append(f"clhub bridge start --port {port}")
    if not ready:
        bridge_prerequisites.append(f"clhub key set {pid}")

    multica_block = {
        "runtime_cli": "claude" if pid != "codex" else "codex",
        "agent_name_suggestion": f"{pid.capitalize()} Agent (via clhub)",
        "prerequisites": prerequisites,
        "execution_settings": {
            "environment_variables": env_map,
            "fixed_args": [],
        },
        "notes": (
            "Paste environment_variables into Multica -> Team -> Agent -> Execution settings. "
            "Requires zero changes to Multica or Claude Code CLI; host ~/.claude.json stays untouched."
        ),
    }

    orca_direct_cmd = alias if alias else f"clhub {pid}"
    orca_block = {
        "mode_1_custom_cli_agent": {
            "command": orca_direct_cmd,
            "description": f"Run '{orca_direct_cmd}' directly as an Orca CLI agent inside any worktree.",
            "example_worktree_cmd": f'orca worktree create --name {pid}-task --agent "{orca_direct_cmd}"',
        },
        "mode_2_claude_env_injection": {
            "runtime_cli": "claude" if pid != "codex" else "codex",
            "environment_variables": env_map,
            "description": "Use Orca's native Claude Code Chat/Terminal UI while routing requests through clhub.",
        },
        "prerequisites": prerequisites,
    }

    codex_provider_key = f"clhub_{pid.replace('-', '_')}"
    codex_env: Dict[str, str] = {
        "CLHUB_BRIDGE_TOKEN": bridge_token_display,
        "OPENAI_BASE_URL": openai_base_url,
        "OPENAI_API_KEY": bridge_token_display,
    }
    if task_id and task_id.strip():
        codex_env["CLHUB_TASK_ID"] = task_id.strip()
    if worktree and worktree.strip():
        codex_env["CLHUB_WORKTREE"] = worktree.strip()

    codex_toml = "\n".join([
        f"[model_providers.{codex_provider_key}]",
        f'name = "clhub ({name})"',
        f'base_url = "{openai_base_url}"',
        'env_key = "CLHUB_BRIDGE_TOKEN"',
        'wire_api = "responses"',
        "",
        f"[profiles.{codex_provider_key}]",
        f'model_provider = "{codex_provider_key}"',
        f'model = "{effective_model}"',
    ])
    codex_token_prefix = (
        f"CLHUB_BRIDGE_TOKEN={shlex.quote(bridge_token_val)}"
        if reveal_secrets
        else 'CLHUB_BRIDGE_TOKEN="$(cat ~/.claude-agy/bridge_token)"'
    )
    codex_oneshot_parts = [
        codex_token_prefix,
        "codex",
        "-c", shlex.quote(f'model_provider="{codex_provider_key}"'),
        "-c", shlex.quote(f'model="{effective_model}"'),
        "-c", shlex.quote(f"model_providers.{codex_provider_key}.base_url={json.dumps(openai_base_url)}"),
        "-c", shlex.quote(f'model_providers.{codex_provider_key}.env_key="CLHUB_BRIDGE_TOKEN"'),
        "-c", shlex.quote(f'model_providers.{codex_provider_key}.wire_api="responses"'),
    ]
    codex_oneshot_cmd = " ".join(codex_oneshot_parts)
    codex_profile_cmd = f"{codex_token_prefix} codex --profile {codex_provider_key}"
    codex_block = {
        "supported": bridge_supported,
        "provider_key": codex_provider_key,
        "profile_name": codex_provider_key,
        "wire_api": "responses",
        "base_url": openai_base_url,
        "model": effective_model,
        "env": codex_env,
        "config_toml": codex_toml if bridge_supported else "",
        "profile_launch_cmd": codex_profile_cmd if bridge_supported else "codex",
        "oneshot_cmd": codex_oneshot_cmd if bridge_supported else "codex",
        "prerequisites": bridge_prerequisites,
        "notes": (
            "Routes Codex CLI /v1/responses traffic through local clhub bridge (with ledger & budget guardrails). "
            "Authenticates with local bridge_token so upstream provider API keys remain inside clhub."
            if bridge_supported
            else "Provider 'codex' uses an external subscription bridge; run native 'codex' directly instead of routing through clhub bridge."
        ),
    }

    opencode_provider_id = f"clhub-{pid}"
    opencode_models: Dict[str, Dict[str, str]] = {}
    if effective_model:
        opencode_models[effective_model] = {"name": effective_model}
    if default_model and default_model not in opencode_models:
        opencode_models[default_model] = {"name": default_model}
    opencode_api_key = bridge_token_val if reveal_secrets else "{env:CLHUB_BRIDGE_TOKEN}"
    opencode_config = {
        "$schema": "https://opencode.ai/config.json",
        "provider": {
            opencode_provider_id: {
                "npm": "@ai-sdk/openai-compatible",
                "name": f"clhub ({name})",
                "options": {
                    "baseURL": openai_base_url,
                    "apiKey": opencode_api_key,
                },
                "models": opencode_models,
            }
        },
        "model": f"{opencode_provider_id}/{effective_model}",
    }
    opencode_block = {
        "supported": bridge_supported,
        "provider_id": opencode_provider_id,
        "model": f"{opencode_provider_id}/{effective_model}",
        "base_url": openai_base_url,
        "env": {
            "CLHUB_BRIDGE_TOKEN": bridge_token_display,
        },
        "config": opencode_config if bridge_supported else {},
        "launch_cmd": (
            f"{codex_token_prefix} opencode"
            if bridge_supported
            else "opencode"
        ),
        "prerequisites": bridge_prerequisites,
        "notes": (
            "Save as opencode.json in your project root or merge into ~/.config/opencode/opencode.json. "
            "Defaults to {env:CLHUB_BRIDGE_TOKEN} so local secrets are not committed to git."
            if bridge_supported
            else "Provider 'codex' uses an external subscription bridge; use OpenCode's native OpenAI/Codex login instead."
        ),
    }

    aider_model = f"openai/{effective_model}" if effective_model else "openai/default"
    aider_key_expr = (
        shlex.quote(bridge_token_val)
        if reveal_secrets
        else '"$(cat ~/.claude-agy/bridge_token)"'
    )
    aider_oneshot_cmd = (
        f"OPENAI_API_BASE={shlex.quote(openai_base_url)} "
        f"OPENAI_API_KEY={aider_key_expr} "
        f"aider --model {shlex.quote(aider_model)}"
    )
    aider_conf_yml = "\n".join([
        f"openai-api-base: {openai_base_url}",
        f"model: {aider_model}",
        "# Export OPENAI_API_KEY from ~/.claude-agy/bridge_token before running aider",
    ])
    aider_block = {
        "supported": bridge_supported,
        "base_url": openai_base_url,
        "model": aider_model,
        "env": {
            "OPENAI_API_BASE": openai_base_url,
            "OPENAI_API_KEY": bridge_token_display,
        },
        "conf_yml": aider_conf_yml if bridge_supported else "",
        "oneshot_cmd": aider_oneshot_cmd if bridge_supported else "aider",
        "prerequisites": bridge_prerequisites,
        "notes": (
            "Routes Aider /v1/chat/completions traffic through local clhub bridge with ledger & budget guardrails."
            if bridge_supported
            else "Provider 'codex' uses an external subscription bridge; configure Aider with native OpenAI auth instead."
        ),
    }

    openai_env: Dict[str, str] = {
        "OPENAI_BASE_URL": openai_base_url,
        "OPENAI_API_KEY": bridge_token_display,
        "OPENAI_MODEL": effective_model,
    }
    if task_id and task_id.strip():
        openai_env["CLHUB_TASK_ID"] = task_id.strip()
    if worktree and worktree.strip():
        openai_env["CLHUB_WORKTREE"] = worktree.strip()
    openai_api_key_expr = (
        json.dumps(bridge_token_val)
        if reveal_secrets
        else 'os.environ["CLHUB_BRIDGE_TOKEN"]'
    )
    openai_py_snippet = "\n".join([
        "from openai import OpenAI",
        "import os",
        "",
        "client = OpenAI(",
        f'    base_url="{openai_base_url}",',
        f"    api_key={openai_api_key_expr},",
        ")",
        f'resp = client.chat.completions.create(model="{effective_model}", messages=[{{"role": "user", "content": "ping"}}])',
    ])
    openai_block = {
        "supported": bridge_supported,
        "base_url": openai_base_url,
        "model": effective_model,
        "env": openai_env,
        "python_snippet": openai_py_snippet if bridge_supported else "",
        "prerequisites": bridge_prerequisites,
        "notes": (
            "Drop-in OpenAI-compatible endpoint for Cursor, Cline, Continue, or any OpenAI SDK client."
            if bridge_supported
            else "Provider 'codex' uses an external subscription bridge; not exposed on local OpenAI bridge."
        ),
    }

    return {
        "schema_version": 1,
        "provider": pid,
        "name": name,
        "alias": alias,
        "protocol": proto,
        "auth": auth,
        "requires_bridge": requires_bridge,
        "bridge_port": port if requires_bridge else None,
        "openai_base_url": openai_base_url,
        "ready": ready,
        "secrets_revealed": bool(reveal_secrets),
        "secret_source": secret_source,
        "effective_model": effective_model,
        "profile_dir": str(profile_dir),
        "unset_env": list(UNSET_ENV_VARS),
        "env": env_map,
        "multica": multica_block,
        "orca": orca_block,
        "codex": codex_block,
        "opencode": opencode_block,
        "aider": aider_block,
        "openai": openai_block,
    }


def format_env_shell(spec: Dict[str, Any]) -> str:
    # Emit pure unset/export statements without `#` comments so `eval "$(clhub export ...)"`
    # works cleanly in interactive macOS zsh (where INTERACTIVE_COMMENTS is off by default).
    lines = ["unset " + " ".join(spec["unset_env"])]
    for k, v in spec["env"].items():
        lines.append(f"export {k}={shlex.quote(v)}")
    return "\n".join(lines)


def format_multica(spec: Dict[str, Any]) -> str:
    m = spec["multica"]
    lines = [
        f"=== CLHUB -> MULTICA ZERO-MODIFICATION CONFIG ({spec['provider']}) ===",
        f"Provider        : {spec['name']} ({spec['provider']}, protocol={spec['protocol']})",
        f"Ready           : {'YES' if spec['ready'] else 'NO (missing key)'}",
        f"Multica Runtime : {m['runtime_cli']}",
        f"Suggested Agent : {m['agent_name_suggestion']}",
        f"Isolated Profile: {spec['profile_dir']} (host ~/.claude.json untouched)",
    ]
    if m["prerequisites"]:
        lines.append("Prerequisites   :")
        for pre in m["prerequisites"]:
            lines.append(f"  $ {pre}")
    lines.append("")
    lines.append("Paste into Multica -> Team -> Agent -> Execution settings -> Environment variables:")
    if not spec["secrets_revealed"]:
        lines.append("  (Secrets redacted by default; re-run with --reveal-secrets to copy live token)")
    for k, v in spec["env"].items():
        lines.append(f"  {k}={v}")
    return "\n".join(lines)


def format_orca(spec: Dict[str, Any]) -> str:
    o = spec["orca"]
    m1 = o["mode_1_custom_cli_agent"]
    lines = [
        f"=== CLHUB -> ORCA ZERO-MODIFICATION CONFIG ({spec['provider']}) ===",
        f"Provider        : {spec['name']} ({spec['provider']}, protocol={spec['protocol']})",
        f"Ready           : {'YES' if spec['ready'] else 'NO (missing key)'}",
        f"Isolated Profile: {spec['profile_dir']} (host ~/.claude.json untouched)",
    ]
    if o["prerequisites"]:
        lines.append("Prerequisites   :")
        for pre in o["prerequisites"]:
            lines.append(f"  $ {pre}")
    lines.append("")
    lines.append("[Mode 1 - Recommended] Register as Custom CLI Agent in Orca:")
    lines.append(f"  Command : {m1['command']}")
    lines.append(f"  Example : {m1['example_worktree_cmd']}")
    lines.append("")
    lines.append("[Mode 2] Inject env into Orca's native Claude Code terminal/worktree:")
    if not spec["secrets_revealed"]:
        lines.append("  (Secrets redacted by default; re-run with --reveal-secrets for live eval)")
    lines.append(f"  $ eval \"$(clhub export {spec['provider']} --target env --reveal-secrets)\" && claude")
    return "\n".join(lines)


def format_codex(spec: Dict[str, Any]) -> str:
    c = spec["codex"]
    lines = [
        f"=== CLHUB -> CODEX CLI ZERO-MODIFICATION CONFIG ({spec['provider']}) ===",
        f"Provider        : {spec['name']} ({spec['provider']}, protocol={spec['protocol']})",
        f"Ready           : {'YES' if spec['ready'] else 'NO (missing key)'}",
        f"Wire API        : {c['wire_api']} ({c['base_url']})",
        f"Effective Model : {c['model']}",
    ]
    if not c["supported"]:
        lines.append("")
        lines.append(f"Note: {c['notes']}")
        return "\n".join(lines)
    if c["prerequisites"]:
        lines.append("Prerequisites   :")
        for pre in c["prerequisites"]:
            lines.append(f"  $ {pre}")
    lines.append("")
    lines.append("[Option 1 - Zero-File One-Liner] Launch Codex CLI directly via clhub bridge:")
    lines.append(f"  {c['oneshot_cmd']}")
    lines.append("")
    lines.append("[Option 2 - Persistent Profile] Append to ~/.codex/config.toml:")
    for toml_line in c["config_toml"].splitlines():
        lines.append(f"  {toml_line}" if toml_line else "")
    lines.append("")
    lines.append("Then run:")
    lines.append(f"  {c['profile_launch_cmd']}")
    return "\n".join(lines)


def format_opencode(spec: Dict[str, Any]) -> str:
    oc = spec["opencode"]
    lines = [
        f"=== CLHUB -> OPENCODE ZERO-MODIFICATION CONFIG ({spec['provider']}) ===",
        f"Provider        : {spec['name']} ({spec['provider']}, protocol={spec['protocol']})",
        f"Ready           : {'YES' if spec['ready'] else 'NO (missing key)'}",
        f"OpenAI Base URL : {oc['base_url']}",
        f"OpenCode Model  : {oc['model']}",
    ]
    if not oc["supported"]:
        lines.append("")
        lines.append(f"Note: {oc['notes']}")
        return "\n".join(lines)
    if oc["prerequisites"]:
        lines.append("Prerequisites   :")
        for pre in oc["prerequisites"]:
            lines.append(f"  $ {pre}")
    lines.append("")
    lines.append("Save as opencode.json (project root) or merge into ~/.config/opencode/opencode.json:")
    if not spec["secrets_revealed"]:
        lines.append("  (Uses {env:CLHUB_BRIDGE_TOKEN} so secrets stay out of git; pass --reveal-secrets to inline token)")
    lines.append(json.dumps(oc["config"], indent=2, ensure_ascii=False))
    lines.append("")
    lines.append("Launch OpenCode with local bridge auth:")
    lines.append(f"  {oc['launch_cmd']}")
    return "\n".join(lines)


def format_aider(spec: Dict[str, Any]) -> str:
    a = spec["aider"]
    lines = [
        f"=== CLHUB -> AIDER ZERO-MODIFICATION CONFIG ({spec['provider']}) ===",
        f"Provider        : {spec['name']} ({spec['provider']}, protocol={spec['protocol']})",
        f"Ready           : {'YES' if spec['ready'] else 'NO (missing key)'}",
        f"OpenAI Base URL : {a['base_url']}",
        f"Aider Model     : {a['model']}",
    ]
    if not a["supported"]:
        lines.append("")
        lines.append(f"Note: {a['notes']}")
        return "\n".join(lines)
    if a["prerequisites"]:
        lines.append("Prerequisites   :")
        for pre in a["prerequisites"]:
            lines.append(f"  $ {pre}")
    lines.append("")
    lines.append("[Option 1 - One-Liner] Launch Aider via local clhub bridge:")
    lines.append(f"  {a['oneshot_cmd']}")
    lines.append("")
    lines.append("[Option 2 - .aider.conf.yml]:")
    for yml_line in a["conf_yml"].splitlines():
        lines.append(f"  {yml_line}")
    return "\n".join(lines)


def format_openai(spec: Dict[str, Any]) -> str:
    oa = spec["openai"]
    lines = [
        f"=== CLHUB -> OPENAI-COMPATIBLE SDK / IDE CONFIG ({spec['provider']}) ===",
        f"Provider        : {spec['name']} ({spec['provider']}, protocol={spec['protocol']})",
        f"Ready           : {'YES' if spec['ready'] else 'NO (missing key)'}",
        f"Base URL        : {oa['base_url']}",
        f"Model           : {oa['model']}",
    ]
    if not oa["supported"]:
        lines.append("")
        lines.append(f"Note: {oa['notes']}")
        return "\n".join(lines)
    if oa["prerequisites"]:
        lines.append("Prerequisites   :")
        for pre in oa["prerequisites"]:
            lines.append(f"  $ {pre}")
    lines.append("")
    lines.append("Environment / IDE Custom OpenAI Settings (Cursor, Cline, Continue, SDK):")
    if not spec["secrets_revealed"]:
        lines.append("  (Bridge token redacted by default; pass --reveal-secrets to copy live token)")
    for k, v in oa["env"].items():
        lines.append(f"  {k}={v}")
    lines.append("")
    lines.append("Python OpenAI SDK snippet:")
    for py_line in oa["python_snippet"].splitlines():
        lines.append(f"  {py_line}" if py_line else "")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clhub export",
        description="Export zero-modification environment and integration config for Multica, Orca, Codex CLI, OpenCode, Aider, OpenAI SDK/IDE, or shell.",
    )
    parser.add_argument("provider", help="Provider ID or alias (e.g. agy, deepseek, clds, qwen, gemini)")
    parser.add_argument(
        "--target",
        "-t",
        choices=("multica", "orca", "codex", "opencode", "aider", "openai", "env", "json"),
        default="multica",
        help="Output target format (default: multica)",
    )
    parser.add_argument("--model", help="Override default/profile model")
    parser.add_argument("--task-id", help="Optional task/issue tag (exported as CLHUB_TASK_ID + X-Clhub-Task-Id / URL prefix)")
    parser.add_argument("--worktree", help="Optional worktree/branch tag (exported as CLHUB_WORKTREE + X-Clhub-Worktree / URL prefix)")
    parser.add_argument("--port", type=int, default=DEFAULT_BRIDGE_PORT, help="Local bridge port (default: 58488)")
    parser.add_argument(
        "--reveal-secrets",
        action="store_true",
        help="Include real API key / local bridge token instead of redacted placeholder",
    )
    parser.add_argument(
        "--direct",
        action="store_true",
        help="Bypass local bridge for native Anthropic providers (same as CLHUB_DIRECT_ANTHROPIC=1)",
    )
    parser.add_argument("--json", action="store_true", dest="force_json", help="Emit machine-readable JSON")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        spec = build_export_spec(
            args.provider,
            model_override=args.model,
            task_id=args.task_id,
            worktree=args.worktree,
            reveal_secrets=args.reveal_secrets,
            direct_anthropic=args.direct,
            port=args.port,
        )
    except ValueError as err:
        if args.force_json or args.target == "json":
            print(json.dumps({"ok": False, "error": str(err)}, indent=2, ensure_ascii=False))
        else:
            print(f"clhub export error: {err}", file=sys.stderr)
        return 1

    if args.force_json or args.target == "json":
        print(json.dumps(spec, indent=2, ensure_ascii=False))
    elif args.target == "multica":
        print(format_multica(spec))
    elif args.target == "orca":
        print(format_orca(spec))
    elif args.target == "codex":
        print(format_codex(spec))
    elif args.target == "opencode":
        print(format_opencode(spec))
    elif args.target == "aider":
        print(format_aider(spec))
    elif args.target == "openai":
        print(format_openai(spec))
    elif args.target == "env":
        print(format_env_shell(spec))
    return 0


if __name__ == "__main__":
    sys.exit(main())
