"""Verify a selected client binding without asking a model or querying the user's library."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import subprocess
import tempfile
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from context_hub.atomic_io import read_json_dict_safe

from . import agent_connect as ac

_DEFAULT_URL = "http://127.0.0.1:8765"
_PROJECT = "sample-check"


def _channel(spec: ac.AgentClientSpec, root: Path, home: Path, url: str) -> tuple[str, str]:
    snapshot = ac.read_pause_snapshot(root)
    if snapshot is None or (snapshot["paused"] and not ac._restorable_snapshot(snapshot)):
        return "configuration_error", ""
    if snapshot["paused"]:
        return "paused", ""
    path = home / spec.rel_config_path
    if ac._has_symlink_component(home, path) or (path.exists() and not path.is_file()):
        return "configuration_error", ""
    info = ac._inspect_client_config(
        spec, home_dir=home, data_dir=root, workbench_url=url,
        expected_entry=ac.build_mcp_server_entry(root, url), pause_state=snapshot,
        include_token_bill=False, allow_host_probe=False, strict_binding=True,
    )
    mcp = info["layers"]["mcp"]
    skills = info["layers"]["skills"]
    if info["parse_error"]:
        return "configuration_error", ""
    if mcp.get("disabled"):
        return "disabled", ""
    if mcp["connected"]:
        profile = mcp["profile"]
        if not mcp["up_to_date"] or profile not in ac.VALID_MCP_PROFILES:
            return "configuration_changed", ""
        return "configured", profile
    if skills.get("cli_skill_installed"):
        receipt = ac._skill_binding(root, spec)
        if not receipt.is_file() or receipt.is_symlink() or not skills["up_to_date"]:
            return "configuration_changed", ""
        binding, corrupt = read_json_dict_safe(receipt, backup_invalid=False)
        if corrupt or binding != {"client": spec.id, "version": 1}:
            return "configuration_changed", ""
        return "configured", "cli"
    return ("unsupported" if info["connected"] else "disconnected"), ""


def _fixture(root: Path, brief: bool) -> tuple[str, str, str]:
    from context_hub.store import HubStore

    now = int(time.time() * 1000)
    visible = "Sample" + secrets.token_hex(6)
    private = "Private" + secrets.token_hex(6)
    with closing(HubStore(root)) as store:
        for tier, token in (("shareable", visible), ("local_only", visible + " " + private)):
            result = store.ingest_event({
                "source": "calendar.local" if brief else "ai_chat",
                "kind": "calendar_event" if brief else "turn",
                "actor": "owner", "project": _PROJECT,
                "t_start": now + (3_600_000 if brief else -1000),
                "valid_until": now + 7_200_000,
                "privacy": {"tier": tier},
                "content": {"title": token, "text": "Sample check " + token},
                "provenance": {"connector": "sample", "source_id": token},
            })
            if tier == "shareable":
                record = result["event"]["id"]
    return record, visible, private


async def _probe_mcp(
    command: str, args: list[str], env: dict[str, str], mode: str, record: str, query: str,
) -> tuple[str, str]:
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    server = StdioServerParameters(command=command, args=args, env=env, cwd=env["HOME"])
    with open(os.devnull, "w") as err:
        async with asyncio.timeout(15):
            async with stdio_client(server, errlog=err) as (read, write), ClientSession(read, write) as session:
                await session.initialize()
                tools = {tool.name for tool in (await session.list_tools()).tools}
                if mode == "brief":
                    if tools != {"get_brief", "expand_evidence"} or (await session.list_resources()).resources:
                        raise ValueError("Unexpected brief scope")
                    reply = await session.call_tool("get_brief", {"project": _PROJECT})
                    row, = reply.structuredContent["items"]
                    detail = await session.call_tool("expand_evidence", {"id": row["id"], "stamp": row["stamp"]})
                elif mode == "curator":
                    reply = await session.call_tool("get_evidence_context", {"raw_id": record})
                    detail = await session.call_tool("expand", {"id": record})
                else:
                    if mode == "lite" and tools != {"recall", "expand", "remember"}:
                        raise ValueError("Unexpected lite scope")
                    lookup, expand = {
                        "lite": ("recall", "expand"),
                        "compact": ("recall_memory", "expand_evidence"),
                        "full": ("get_context_pack", "expand"),
                    }[mode]
                    reply = await session.call_tool(lookup, {"query": query})
                    if record not in reply.model_dump_json():
                        raise ValueError("Missing sample evidence")
                    detail = await session.call_tool(expand, {"id": record})
                if reply.isError or detail.isError:
                    raise ValueError("Sample read failed")
                return reply.model_dump_json(), detail.model_dump_json()


def _probe(root: Path, mode: str) -> bool:
    # Derive a trusted launcher from the installation. Never execute a command, hook,
    # environment, or script read from the external client's configuration.
    if mode == "cli":
        from .desktop_setup import _app_runtime_bin, _skill_command

        command, *args = _skill_command("raw-memory", root, _app_runtime_bin())
        ready = True
    else:
        command, args, ready = ac.resolve_mcp_command(root, profile=mode)
    if not ready or not Path(command).is_absolute() or not os.access(command, os.X_OK):
        raise FileNotFoundError
    with tempfile.TemporaryDirectory(prefix="raw-memory-verify-") as directory:
        sandbox = Path(directory) / "sample"
        record, visible, private = _fixture(sandbox, mode == "brief")
        env = {
            "HOME": directory, "USERPROFILE": directory, "CFFIXED_USER_HOME": directory,
            "XDG_CONFIG_HOME": directory, "TMPDIR": directory,
            "CONTEXT_HUB_DATA_DIR": str(sandbox),
            "RAWMEMORY_TELEMETRY_DISABLED": "1", "RAWMEMORY_UPDATE_CHECK_DISABLED": "1",
            "HF_HUB_OFFLINE": "1", "RAW_MEMORY_DISABLE_WARMUP": "1",
            "PATH": os.environ.get("PATH", os.defpath), "LANG": "en_US.UTF-8",
        }
        if mode == "cli":
            def invoke(*params: str) -> str:
                result = subprocess.run(
                    [command, *args, "--data-dir", str(sandbox), *params, "--json"],
                    cwd=directory, env=env, timeout=12, check=True, text=True,
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                )
                if not json.loads(result.stdout).get("ok"):
                    raise ValueError("CLI sample unavailable")
                return result.stdout

            first = invoke("recall", visible)
            if record not in first:
                return False
            second = invoke("expand", record)
        else:
            first, second = asyncio.run(_probe_mcp(command, args, env, mode, record, visible))
        return visible in first and visible in second and private not in first + second


def verify_agent_client(
    client_id: str, *, data_dir: Path, home_dir: Path | None = None, workbench_url: str = _DEFAULT_URL,
) -> dict[str, Any]:
    """Inspect actual bindings; report local readiness, never claim a host made a request."""
    home = home_dir or Path.home()
    mode = ""
    try:
        spec = ac._find_client_spec(client_id, home_dir=home_dir)
        status, mode = _channel(spec, data_dir, home, workbench_url)
        if status == "configured":
            try:
                ok = _probe(data_dir, mode)
            except FileNotFoundError:
                status = "runtime_unavailable"
            except Exception:
                # Do not include output, paths, or environment values from a failed child.
                status = "probe_failed"
            else:
                status = "ready" if ok else "probe_failed"
            state = _channel(spec, data_dir, home, workbench_url)
            if state != ("configured", mode):
                status = state[0] if state[0] != "configured" else "configuration_changed"
    except (ValueError, OSError, TypeError):
        status = "configuration_error"
    return {
        "ok": status == "ready", "client_id": client_id, "mode": mode,
        "status": status, "host_verified": False,
    }


def change_agent_connection(
    client_id: str, *, connect: bool, data_dir: Path, home_dir: Path | None = None,
    mode: str = "auto", dry_run: bool = False, workbench_url: str = _DEFAULT_URL,
) -> dict[str, Any]:
    """Manage one client only. Do not replace a different profile or another library."""
    spec = ac._find_client_spec(client_id, home_dir=home_dir)
    home = home_dir or Path.home()
    requested = ac.default_channel_mode_for_spec(spec) if mode == "auto" else mode
    status, active = _channel(spec, data_dir, home, workbench_url)
    target = active or requested
    preview = {
        "client_id": spec.id, "mode": target, "changed": False, "dry_run": dry_run,
        "action": "connect" if connect else "disconnect",
        "target": (
            f"~/{spec.rel_skills_dir}/{ac.SINGLE_CLI_SKILL_NAME}/SKILL.md"
            if target == "cli" else f"~/{spec.rel_config_path}"
        ),
    }

    def result(state: str, *, ok: bool = False, changed: bool = False) -> dict[str, Any]:
        return {**preview, "status": state, "ok": ok, "changed": changed}

    if status == "paused" and not connect:
        saved = ac.get_agent_pause_state(data_dir).get("clients", {}).get(client_id)
        if not saved:
            return result("disconnected", ok=True)
        if not ac._same_profile(spec, saved):
            return result("configuration_changed")
        preview["mode"] = saved.get("mcp_profile") or "cli"
        preview["target"] = ac.PAUSE_SNAPSHOT_FILENAME
    elif status not in ("disconnected", "configured"):
        return result(status)
    elif connect and active:
        if mode != "auto" and mode != active:
            return result("profile_conflict")
        return result("configured", ok=True)
    elif not connect and not active:
        return result("disconnected", ok=True)

    if connect:
        if requested not in ("cli", "brief", "lite"):
            return result("unsupported")
        if (requested == "cli" and not spec.rel_skills_dir) or (requested != "cli" and spec.format == "skill"):
            return result("unsupported")
        if requested == "cli":
            ac._check_skill_targets(spec, home, data_dir, installing=True)
    if dry_run:
        return result("would_connect" if connect else "would_disconnect", ok=True)

    if connect:
        ac.install_agent_mcp(
            client_id, data_dir=data_dir, home_dir=home, workbench_url=workbench_url, mode=requested,
        )
        if _channel(spec, data_dir, home, workbench_url) != ("configured", requested):
            return result("configuration_changed", changed=True)
        return result("configured", ok=True, changed=True)
    removed = ac.uninstall_agent_mcp(
        client_id, data_dir=data_dir, home_dir=home, workbench_url=workbench_url,
    )
    return result("disconnected", ok=not removed["client"]["connected"], changed=bool(removed["removed_layers"]))
