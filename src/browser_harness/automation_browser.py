"""Attach to this machine's automation browser by identity (ironerumi fork).

The machine's automation browser is declared in ~/.config/automation-browser/config
(dotfiles scripts/setup-automation-browser.sh): one Chrome per identity, each on a
fixed loopback port. The identity comes from BU_NAME: a name equal to a declared
identity (any `<identity>.port` key) or starting with `<identity>-` attaches to
that identity, the longest match winning, so `personal-daily-ops` selects
`personal`. Otherwise a name starting with `ai-search` selects `ai-search`, and any
other name (or none) `work`. When the config has no `<identity>.port` key for that
identity but declares exactly one port (an all-digit `<other>.port`), that sole
identity is used instead, so a machine with a single automation browser works
under any name. A present but malformed selected port never falls back. If the
selected port is malformed, or its key is absent without a sole valid fallback,
execution stops naming the selected identity and, when any exist, listing the
identities with all-digit ports as `(declared: ...)`.
An explicit BU_CDP_URL / BU_CDP_WS / BU_BROWSER_ID wins, and a machine without the
config file keeps upstream's local Chrome discovery.

On-demand hosts may also declare `ensure=<path>`, run as `[path, identity]` on
non-telemetry CLI calls before setting BU_CDP_URL (skipped under
BH_REQUIRE_EXISTING_DAEMON=1). Its stdout is discarded; a nonzero exit stops the
CLI with stderr, or the exit code if stderr is empty.

An optional `<identity>.lease=<file>` selects a shared flock held by the CLI
before ensure runs and released when the CLI exits, including on failure. The
lock waits for an idle reaper's exclusive lock; spawned daemons do not inherit
it. The lease follows the resolved identity, including the sole-port fallback.
Explicit endpoints bypass both ensure and the lease. Without these keys the
existing attachment behavior is unchanged.
"""
from __future__ import annotations

import os
import subprocess
from collections.abc import MutableMapping
from pathlib import Path

CONFIG = Path.home() / ".config" / "automation-browser" / "config"
EXPLICIT = ("BU_CDP_URL", "BU_CDP_WS", "BU_BROWSER_ID")
SELECTED_ENDPOINT = "_BH_AUTOMATION_BROWSER_ENDPOINT"


def identity_for(name: str) -> str:
    return "ai-search" if name.startswith("ai-search") else "work"


def read_config(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text().splitlines():
        key, sep, value = line.partition("=")
        if sep:
            values[key.strip()] = value.strip()
    return values


def _select(env: MutableMapping[str, str], config: Path | None) -> tuple[dict[str, str], str, str] | None:
    """(config values, identity, port) for BU_NAME; None when an explicit endpoint wins or no config exists."""
    config = config or CONFIG
    if any(env.get(name) for name in EXPLICIT) or not config.is_file():
        return None
    values = read_config(config)
    kind = values.get("kind", "")
    if kind != "chrome":
        raise SystemExit(
            f"no automation browser on this machine (kind={kind or 'missing'} in {config}); "
            "run dotfiles scripts/setup-automation-browser.sh on a chrome host, or set BU_CDP_URL"
        )
    name = env.get("BU_NAME") or "default"
    declared = sorted((k.removesuffix(".port") for k in values if k.endswith(".port")), key=len, reverse=True)
    identity = next((i for i in declared if name == i or name.startswith(f"{i}-")), None) or identity_for(name)
    valid = [i for i in declared if values[f"{i}.port"].isdigit()]
    if f"{identity}.port" not in values and len(valid) == 1:
        identity = valid[0]
    port = values.get(f"{identity}.port", "")
    if not port.isdigit():
        known = f" (declared: {', '.join(sorted(valid))})" if valid else ""
        raise SystemExit(f"no {identity}.port in {config}{known}; re-run dotfiles scripts/setup-automation-browser.sh")
    return values, identity, port


def lease_path(env: MutableMapping[str, str] = os.environ, config: Path | None = None) -> Path | None:
    """The selected identity's lease file; None when the config declares none."""
    selected = _select(env, config)
    lease = selected and selected[0].get(f"{selected[1]}.lease")
    return Path(lease).expanduser() if lease else None


def apply(env: MutableMapping[str, str] = os.environ, config: Path | None = None) -> None:
    """Set BU_CDP_URL for BU_NAME's identity; exit naming the fix when that is impossible."""
    selected = _select(env, config)
    if selected is None:
        return
    values, identity, port = selected
    ensure = values.get("ensure")
    if ensure and env.get("BH_REQUIRE_EXISTING_DAEMON") != "1":
        try:
            result = subprocess.run([ensure, identity], capture_output=True, text=True)
        except OSError as exc:
            raise SystemExit(f"cannot run {ensure} {identity}: {exc}") from exc
        if result.returncode:
            detail = result.stderr.strip() or f"exit {result.returncode}"
            raise SystemExit(f"{ensure} {identity} failed: {detail}")
    env["BU_CDP_URL"] = f"http://127.0.0.1:{port}"
    env[SELECTED_ENDPOINT] = env["BU_CDP_URL"]
