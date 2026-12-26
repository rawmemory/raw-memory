"""CLI for Vault for Agent (`raw-vault` / `context-vault`)."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, build_opener
from urllib.request import Request as UrlRequest

from context_hub.diagnostics_log import package_version
from context_hub.mcp_server import default_data_dir
from context_hub.store import HubStore

from .crypto import VaultAuthError
from .doc_discovery import (
    _record_kind_for_slot,
    discover_document_candidates,
    import_discovered_candidates,
)
from .entities import VALID_ACCESS_TIERS, attachment_slot_label, normalize_attachment_slot
from .mcp_server import (
    _local_http_json,
    _NoRedirect,
    _validate_loopback_url,
    default_workbench_url,
    run_vault_stdio_mcp,
)
from .store import DEFAULT_BLIND_APPROVAL_MODE, VaultStore, default_vault_dir


def _local_http_json_with_headers(
    base_url: str,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    extra_headers: dict[str, str] | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    origin = _validate_loopback_url(base_url)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if extra_headers:
        headers.update(extra_headers)
    req = UrlRequest(f"{origin}{path}", data=body, headers=headers, method=method)
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(2 * 1024 * 1024)
            return json.loads(raw.decode("utf-8"))
    except HTTPError as exc:
        err_body = ""
        try:
            raw = exc.read(65536).decode("utf-8", errors="replace")
            parsed = json.loads(raw)
            err_body = str(parsed.get("detail") or parsed.get("error") or raw)
        except Exception:
            err_body = f"HTTP {exc.code}"
        finally:
            exc.close()
        return {"ok": False, "status_code": exc.code, "error": err_body}
    except (URLError, OSError, TimeoutError) as exc:
        return {
            "ok": False,
            "offline": True,
            "error": (
                f"Local Raw Memory Workbench ({origin}) is not reachable ({exc}). "
                "Open Raw Memory.app or run `raw-memory-eval workbench --port 8765`."
            ),
        }


def _format_bytes_short(num_bytes: int) -> str:
    n = int(num_bytes or 0)
    if n < 1024:
        return f"{n}B"
    if n < 1024 * 1024:
        return f"{max(1, round(n / 1024))}KB"
    return f"{n / (1024 * 1024):.1f}MB"


def _print_discovery_table(result: dict) -> None:
    cands = result.get("candidates") or []
    print(
        f"Discovered {len(cands)} of {result.get('total_candidates', len(cands))} document candidate(s) "
        f"(shareable_only={result.get('shareable_only')}, history={result.get('scanned_history')}, "
        f"dirs={len(result.get('scanned_dirs') or [])}, skipped={result.get('skipped_count', 0)})"
    )
    if not cands:
        print("No matching document/ID images found. Try `--include-common-dirs` or `--scan-dir <dir>`.")
        return
    print("-" * 100)
    print(f"{'SLOT':<18} {'CONF':<7} {'STATUS':<11} {'SIZE/DIMS':<19} {'FILENAME':<28} PATH")
    print("-" * 100)
    for c in cands:
        slot = str(c.get("suggested_slot") or "custom")
        conf = f"{c.get('confidence', '')}({c.get('score', 0)})"
        status = "IN_VAULT" if c.get("already_in_vault") else "NEW"
        dims = f"{c['width']}x{c['height']} " if (c.get("width") and c.get("height")) else ""
        sz = f"{dims}{_format_bytes_short(c.get('byte_size', 0))}"
        fname = str(c.get("filename") or "")
        if len(fname) > 26:
            fname = fname[:25] + "…"
        print(f"{slot:<18} {conf:<7} {status:<11} {sz:<19} {fname:<28} {c.get('path', '')}")
    print("-" * 100)
    new_cnt = sum(1 for c in cands if not c.get("already_in_vault"))
    if new_cnt > 0:
        print("Next step (preview without modifying Vault):")
        print("  raw-vault discover-docs --create-record --dry-run")
        print("  raw-vault discover-docs --import-to <record_id> --dry-run")
        print("Then re-run with `--yes` (omitting `--dry-run`) to encrypt into Vault.")


def _resolve_passphrase(args: argparse.Namespace) -> str:
    if getattr(args, "passphrase_env", None):
        val = os.environ.get(args.passphrase_env, "")
        if val:
            return val
    if env := os.environ.get("RAW_VAULT_PASSPHRASE"):
        return env
    return getpass.getpass("Vault passphrase: ")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="raw-vault",
        description="Vault for Agent — Per-record AES-256-GCM personal secret store, 3-tier Agent consumption & blind injector",
    )
    parser.add_argument(
        "--version",
        "-V",
        action="version",
        version=f"%(prog)s {package_version()}",
    )
    parser.add_argument("--vault-dir", type=Path, default=None)
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument(
        "--passphrase-env",
        type=str,
        default=None,
        help="Read vault passphrase from this environment variable (or RAW_VAULT_PASSPHRASE)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="Initialize a new AES-256-GCM encrypted vault")
    sub.add_parser("status", help="Show Vault initialization, record count & access tier status (no plaintext)")

    set_p = sub.add_parser("set", help="Store or update an encrypted secret/entity/document/card/credential record")
    set_p.add_argument(
        "--kind",
        default="api_key",
        choices=(
            "person_profile",
            "company_entity",
            "identity_doc",
            "business_license",
            "api_key",
            "credential",
            "address",
            "payment_card",
            "note",
        ),
    )
    set_p.add_argument("--subject", default="self", help="Entity subject ID (e.g. self, partner:zheng, company:rawmemory)")
    set_p.add_argument("--label", required=True)
    set_p.add_argument("--id", dest="record_id", default=None)
    set_p.add_argument("--project", default=None)
    set_p.add_argument("--value-env", default=None, help="Read simple secret value from an env var")
    set_p.add_argument("--json-file", type=Path, default=None, help="Read structured JSON payload")
    set_p.add_argument("--allow-cmd", action="append", default=[], help="Allowlist executable name for `run`")
    set_p.add_argument(
        "--allow-host",
        action="append",
        default=[],
        help="Allowlist target origin (e.g. https://api.openai.com) for controlled HTTP proxy",
    )
    set_p.add_argument("--tag", action="append", default=[])
    set_p.add_argument("--default-tier", choices=tuple(sorted(VALID_ACCESS_TIERS)), default=None)

    hosts_p = sub.add_parser("allow-host", help="Set or clear strict allowed_hosts origin allowlist on a record")
    hosts_p.add_argument("record_id")
    hosts_p.add_argument("--host", action="append", default=[], help="Origin/host to allow (e.g. https://api.openai.com)")
    hosts_p.add_argument("--clear", action="store_true", help="Clear all allowlisted origins (fail-closed)")

    att_p = sub.add_parser("attach", help="Encrypt and attach a scan/PDF/photo to a vault record")
    att_p.add_argument("record_id")
    att_p.add_argument("file", type=Path)
    att_p.add_argument("--mime", default="application/octet-stream")
    att_p.add_argument("--slot", default="custom", help="Semantic slot (id_front, id_back, license_original, passport_bio, custom, ...)")
    att_p.add_argument("--label", default="", help="Display label for this document photo")
    att_p.add_argument("--note", default="", help="Optional non-sensitive note")
    att_p.add_argument("--access-tier", choices=("approval_required", "blind_only"), default="approval_required")

    disc_p = sub.add_parser(
        "discover-docs",
        help="Discover candidate ID/license document photos from local history & optional directories, with controlled encrypted import",
    )
    disc_p.add_argument("--query", default=None, help="Filter candidates by bilingual keyword or filename query")
    disc_p.add_argument("--slot", default=None, help="Filter discovered candidates by semantic slot (id_front, id_back, license_original, ...)")
    disc_p.add_argument("--import-slot", default=None, help="Override semantic slot when importing candidates into Vault")
    disc_p.add_argument("--no-history", action="store_true", help="Skip scanning local hub.sqlite3 history")
    disc_p.add_argument("--scan-dir", action="append", type=Path, default=[], help="Explicit local directory to scan (repeatable)")
    disc_p.add_argument("--include-common-dirs", action="store_true", help="Also scan ~/Downloads, ~/Desktop, and ~/Documents")
    disc_p.add_argument("--shareable-only", action="store_true", help="Only scan privacy_tier='shareable' history rows")
    disc_p.add_argument("--limit", type=int, default=20, help="Maximum candidates to return (default 20)")
    disc_p.add_argument("--json", dest="as_json", action="store_true", help="Print structured JSON output")
    disc_p.add_argument("--import-to", dest="import_to", default=None, metavar="RECORD_ID", help="Encrypt and attach discovered candidates to an existing Vault record")
    disc_p.add_argument("--create-record", action="store_true", help="Auto-find or create matching identity_doc / business_license / passport records on import")
    disc_p.add_argument("--subject", default="self", help="Target subject ID for --create-record (default: self)")
    disc_p.add_argument("--access-tier", choices=("approval_required", "blind_only"), default="approval_required")
    disc_p.add_argument("--dry-run", action="store_true", help="Preview exact import plan without modifying Vault or requiring passphrase")
    disc_p.add_argument("--yes", "-y", action="store_true", help="Skip interactive confirmation before encrypting into Vault")

    sub.add_parser("subjects", help="List subjects (self / partner:* / company:*) with document counts (no plaintext)")

    read_p = sub.add_parser("read", help="Read T1 agent_readable fields & T1/T2/T3 catalog (no passphrase required)")
    read_p.add_argument("--subject", default=None)
    read_p.add_argument("--record-id", default=None)
    read_p.add_argument("--kind", default=None)

    sub.add_parser("policy", help="Show global per-field consumption tier policy")

    tier_p = sub.add_parser("set-tier", help="Set access tier (agent_readable / approval_required / blind_only) for a field")
    tier_p.add_argument("field_key")
    tier_p.add_argument("tier", choices=("agent_readable", "approval_required", "blind_only"))
    tier_p.add_argument("--record-id", default=None, help="Apply only to a specific record ID")

    sub.add_parser("sync-tiers", help="Unlock once and rebuild T1 agent_readable projections & field catalog for all records")

    af_p = sub.add_parser("autofill", help="Build unified Form-Fill bundle or dispatch origin-bound browser autofill")
    af_p.add_argument("--subject", default="self")
    af_p.add_argument("--masked", action="store_true", help="Mask PII values for safe preview")
    af_p.add_argument(
        "--origin",
        default=None,
        help="Dispatch origin-bound single-use autofill grant to Read for Agent extension (zero plaintext stdout)",
    )
    af_p.add_argument("--record-id", default=None, help="Optional specific record_id when dispatching autofill")
    af_p.add_argument("--fields", default=None, help="Comma-separated field keys to include when dispatching")
    af_p.add_argument("--workbench-url", default=None)

    copy_p = sub.add_parser(
        "copy",
        help="Decrypt one field to macOS Concealed/Transient clipboard with TTL auto-clear (zero plaintext stdout)",
    )
    copy_p.add_argument("target", help="Target in the form `<record_id>` or `<record_id>:<field>`")
    copy_p.add_argument("--ttl", type=float, default=30.0, help="Seconds before auto-clearing unchanged clipboard (default 30)")
    copy_p.add_argument("--wait", action="store_true", help="Wait in foreground and clear clipboard when TTL expires")

    http_p = sub.add_parser(
        "http",
        help="Execute a domain-allowlisted HTTP request with zero-exposure Vault secret injection",
    )
    http_p.add_argument("url", help="Target HTTPS URL (must match record allowed_hosts)")
    http_p.add_argument(
        "--secret",
        action="append",
        required=True,
        help="Binding in the form VAR=vault_record_id (or VAR=vault_record_id:field)",
    )
    http_p.add_argument("--method", default="GET", help="HTTP method (GET/POST/PUT/PATCH/DELETE/HEAD)")
    http_p.add_argument("--header", action="append", default=[], help="Header in `Key=Value` or `Key: Value` form (supports {{VAR}})")
    http_p.add_argument("--body", default=None, help="Optional request body string (supports {{VAR}})")
    http_p.add_argument("--timeout", type=float, default=20.0, help="HTTP timeout seconds")

    list_p = sub.add_parser("list", help="List non-secret metadata of vault records")
    list_p.add_argument("--subject", default=None)
    list_p.add_argument("--project", default=None)
    list_p.add_argument("--kind", default=None)

    get_p = sub.add_parser("get", help="Decrypt and print a secret record")
    get_p.add_argument("record_id")

    del_p = sub.add_parser("delete", help="Delete a secret record and wipe its ciphertext")
    del_p.add_argument("record_id")

    run_p = sub.add_parser(
        "run",
        help="Run a command with decrypted vault secrets injected into env and redacted from stdout/stderr",
    )
    run_p.add_argument(
        "--secret",
        action="append",
        required=True,
        help="Binding in the form ENV_VAR=vault_record_id (or ENV_VAR=vault_record_id:field)",
    )
    run_p.add_argument("cmd", nargs=argparse.REMAINDER, help="Command after `--`")

    redeem_p = sub.add_parser(
        "redeem-grant",
        help="Redeem an origin-bound single-use blind grant token via local Workbench (for trusted local executors)",
    )
    redeem_p.add_argument("grant_token")
    redeem_p.add_argument("--origin", required=True, help="Exact origin being filled (e.g. https://vercel.com)")
    redeem_p.add_argument("--workbench-url", default=None)

    mcp_p = sub.add_parser("mcp", help="Run the unified stdio MCP server for Local Tiered Vault")
    mcp_p.add_argument("--workbench-url", default=None)

    sub.add_parser("sync-receipts", help="Sync non-secret masked pointer receipts into Raw Memory Hub")
    sub.add_parser("audit", help="Show recent vault access audit log")

    args = parser.parse_args(argv)
    eff_data_dir = (args.data_dir or default_data_dir()).expanduser()
    vdir = (args.vault_dir or default_vault_dir(eff_data_dir)).expanduser()

    if args.command == "mcp":
        run_vault_stdio_mcp(vdir, workbench_url=args.workbench_url or default_workbench_url())
        return 0

    if args.command == "discover-docs":
        try:
            disc = discover_document_candidates(
                vault_dir=vdir,
                data_dir=eff_data_dir,
                query=args.query,
                slot=args.slot,
                from_history=not args.no_history,
                scan_dirs=args.scan_dir or None,
                include_common_dirs=bool(args.include_common_dirs),
                shareable_only=bool(args.shareable_only),
                limit=int(args.limit),
            )
            import_to_id = (args.import_to or "").strip() or None
            import_slot = (args.import_slot or "").strip() or None
            wants_import = bool(import_to_id or args.create_record)
            if not wants_import:
                if args.as_json:
                    print(json.dumps(disc, ensure_ascii=False, indent=2))
                else:
                    _print_discovery_table(disc)
                return 0

            cands = list(disc.get("candidates") or [])
            if args.dry_run:
                if (vdir / "vault.sqlite3").is_file():
                    plan = import_discovered_candidates(
                        VaultStore(vdir),
                        None,
                        cands,
                        record_id=import_to_id,
                        create_record=bool(args.create_record),
                        subject_id=args.subject,
                        slot_override=import_slot,
                        access_tier=args.access_tier,
                        dry_run=True,
                    )
                else:
                    # Pure read-only dry-run even before Vault is initialized (zero filesystem writes)
                    planned: list[dict] = []
                    skipped_dups: list[dict] = []
                    for c in cands:
                        if c.get("already_in_vault"):
                            skipped_dups.append(
                                {
                                    "candidate_id": c.get("candidate_id"),
                                    "path": c.get("path"),
                                    "filename": c.get("filename"),
                                    "status": "skipped_duplicate",
                                    "existing_attachment_id": c.get("existing_attachment_id"),
                                }
                            )
                            continue
                        orig_slot = normalize_attachment_slot(c.get("suggested_slot") or "custom")
                        eff_slot = normalize_attachment_slot(import_slot) if import_slot else orig_slot
                        target_kind = (
                            _record_kind_for_slot(eff_slot)
                            if (import_slot and eff_slot != orig_slot)
                            else (c.get("suggested_record_kind") or _record_kind_for_slot(eff_slot))
                        )
                        planned.append(
                            {
                                "candidate_id": c.get("candidate_id"),
                                "path": c.get("path"),
                                "filename": c.get("filename"),
                                "status": "planned",
                                "record_id": import_to_id,
                                "would_create_record": import_to_id is None,
                                "target_record_kind": target_kind,
                                "subject_id": args.subject,
                                "slot": eff_slot,
                                "label": attachment_slot_label(eff_slot),
                                "access_tier": args.access_tier,
                            }
                        )
                    plan = {
                        "ok": True,
                        "dry_run": True,
                        "imported": planned,
                        "skipped": skipped_dups,
                        "errors": [],
                    }
                out_plan = {
                    **plan,
                    "discovery": {
                        "total_candidates": disc["total_candidates"],
                        "skipped_count": disc["skipped_count"],
                    },
                }
                if args.as_json:
                    print(json.dumps(out_plan, ensure_ascii=False, indent=2))
                else:
                    print(
                        f"[dry-run] Would import {len(plan['imported'])} file(s), "
                        f"skip {len(plan['skipped'])} duplicate(s)."
                    )
                    for item in plan["imported"]:
                        tgt = item.get("record_id") or f"new {item.get('target_record_kind') or 'record'}"
                        print(f"  + {item.get('filename')} -> {tgt} [{item.get('slot')}] ({item.get('access_tier')})")
                    for item in plan["skipped"]:
                        print(f"  = {item.get('filename')} (already in Vault: {item.get('existing_attachment_id')})")
                return 0

            to_import = [c for c in cands if not c.get("already_in_vault")]
            if not to_import:
                skipped_dups = [
                    {
                        "candidate_id": c.get("candidate_id"),
                        "path": c.get("path"),
                        "filename": c.get("filename"),
                        "status": "skipped_duplicate",
                        "existing_attachment_id": c.get("existing_attachment_id"),
                    }
                    for c in cands
                    if c.get("already_in_vault")
                ]
                print(
                    json.dumps(
                        {
                            "ok": True,
                            "dry_run": False,
                            "imported": [],
                            "skipped": skipped_dups,
                            "errors": [],
                            "discovery": {
                                "total_candidates": disc["total_candidates"],
                                "skipped_count": disc["skipped_count"],
                            },
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
                return 0

            if not args.yes:
                if not sys.stdin.isatty():
                    print(
                        "error: Refusing non-interactive Vault import without `--yes`. "
                        "Preview with `--dry-run` first, then re-run with `--yes`.",
                        file=sys.stderr,
                    )
                    return 1
                ans = input(f"Encrypt and import {len(to_import)} document file(s) into Vault? [y/N]: ").strip().lower()
                if ans not in {"y", "yes"}:
                    print("Aborted.")
                    return 1

            pw = _resolve_passphrase(args)
            vault_for_import = VaultStore(vdir)
            imp = import_discovered_candidates(
                vault_for_import,
                pw,
                cands,
                record_id=import_to_id,
                create_record=bool(args.create_record),
                subject_id=args.subject,
                slot_override=import_slot,
                access_tier=args.access_tier,
                dry_run=False,
            )
            print(
                json.dumps(
                    {
                        **imp,
                        "discovery": {
                            "total_candidates": disc["total_candidates"],
                            "skipped_count": disc["skipped_count"],
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0 if imp.get("ok") else 1
        except (VaultAuthError, KeyError, PermissionError, ValueError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1

    if args.command == "redeem-grant":
        pw = _resolve_passphrase(args)
        res = _local_http_json_with_headers(
            args.workbench_url or default_workbench_url(),
            "POST",
            "/api/vault/grants/redeem",
            {"grant_token": args.grant_token, "current_origin": args.origin},
            extra_headers={"X-Vault-Passphrase": pw},
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    vault = VaultStore(vdir)

    try:
        if args.command == "init":
            pw = _resolve_passphrase(args)
            print(json.dumps(vault.init_vault(pw), ensure_ascii=False, indent=2))
            return 0

        if args.command == "status":
            initialized = vault.is_initialized()
            records = vault.list_records() if initialized else []
            subjects = vault.list_subjects() if initialized else []
            blind = vault.get_blind_settings() if initialized else {}
            t1_preview = vault.read_agent_readable(actor="cli_status") if initialized else {}
            t1_count = sum(
                len(rec.get("fields") or {})
                for rec in (t1_preview.get("by_record") or [])
                if isinstance(rec, dict)
            )
            print(
                json.dumps(
                    {
                        "initialized": initialized,
                        "vault_dir": str(vdir),
                        "record_count": len(records),
                        "subject_count": len(subjects),
                        "t1_field_count": t1_count,
                        "blind_approval_mode": blind.get("blind_approval_mode", DEFAULT_BLIND_APPROVAL_MODE),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        if args.command == "list":
            print(
                json.dumps(
                    {
                        "records": vault.list_records(
                            subject_id=args.subject, project=args.project, kind=args.kind
                        )
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        if args.command == "subjects":
            print(json.dumps({"subjects": vault.list_subjects()}, ensure_ascii=False, indent=2))
            return 0

        if args.command == "read":
            print(
                json.dumps(
                    vault.read_agent_readable(
                        subject_id=args.subject,
                        record_id=args.record_id,
                        kind=args.kind,
                        actor="cli_read",
                    ),
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        if args.command == "policy":
            print(json.dumps(vault.get_tier_policy(), ensure_ascii=False, indent=2))
            return 0

        if args.command == "set-tier":
            pw = _resolve_passphrase(args) if args.tier == "agent_readable" else None
            if args.record_id:
                res = vault.set_record_field_tier(args.record_id, args.field_key, args.tier, passphrase=pw)
            else:
                res = vault.set_global_field_tier(args.field_key, args.tier, passphrase=pw)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == "sync-tiers":
            pw = _resolve_passphrase(args)
            print(json.dumps(vault.sync_tier_projections(pw), ensure_ascii=False, indent=2))
            return 0

        if args.command == "autofill":
            pw = _resolve_passphrase(args)
            if args.origin:
                vault.unlock_key(pw)
                field_list = (
                    [x.strip() for x in str(args.fields).split(",") if x.strip()]
                    if args.fields
                    else []
                )
                res = _local_http_json(
                    args.workbench_url or default_workbench_url(),
                    "POST",
                    "/api/vault/grants/enqueue",
                    {
                        "passphrase": pw,
                        "subject_id": args.subject,
                        "record_id": args.record_id,
                        "fields": field_list,
                        "target_origin": args.origin,
                        "actor": "cli_autofill",
                    },
                )
                if not res.get("ok"):
                    print(f"error: {res.get('error') or res}", file=sys.stderr)
                    return 1
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
            bundle = vault.build_autofill_bundle(pw, args.subject, masked=args.masked)
            print(json.dumps(bundle, ensure_ascii=False, indent=2))
            return 0

        if args.command == "copy":
            pw = _resolve_passphrase(args)
            target = str(args.target).strip()
            rid, field_spec = (target.split(":", 1) if ":" in target else (target, None))
            tick_cb = (
                (lambda rem: print(f"[raw-vault copy] auto-clear countdown: {rem}s", file=sys.stderr))
                if args.wait
                else None
            )
            res = vault.copy_field_to_clipboard(
                pw,
                record_id=rid.strip(),
                field=(field_spec.strip() if field_spec else None),
                ttl_seconds=float(args.ttl),
                wait=bool(args.wait),
                actor="cli_copy",
                on_tick=tick_cb,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == "allow-host":
            if args.clear:
                res = vault.set_record_allowed_hosts(args.record_id, [], passphrase=None, actor="cli_allow_host")
            else:
                if not args.host:
                    raise ValueError("Provide at least one --host or pass --clear")
                pw = _resolve_passphrase(args)
                res = vault.set_record_allowed_hosts(args.record_id, args.host, passphrase=pw, actor="cli_allow_host")
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == "http":
            pw = _resolve_passphrase(args)
            bindings: dict[str, str] = {}
            for item in args.secret:
                if "=" not in item:
                    raise ValueError(f"Invalid --secret binding '{item}', expected VAR=record_id[:field]")
                k, v = item.split("=", 1)
                bindings[k.strip()] = v.strip()
            headers: dict[str, str] = {}
            for h_raw in args.header:
                if ":" in h_raw and ("=" not in h_raw or h_raw.index(":") < h_raw.index("=")):
                    hk, hv = h_raw.split(":", 1)
                elif "=" in h_raw:
                    hk, hv = h_raw.split("=", 1)
                else:
                    raise ValueError(f"Invalid --header '{h_raw}', expected Key=Value or Key: Value")
                headers[hk.strip()] = hv.strip()
            res = vault.proxy_http_request(
                pw,
                method=args.method,
                url=args.url,
                headers=headers,
                body=args.body,
                secret_bindings=bindings,
                timeout_seconds=float(args.timeout),
                actor="cli_http_proxy",
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1

        if args.command == "attach":
            pw = _resolve_passphrase(args)
            raw_bytes = args.file.expanduser().read_bytes()
            att = vault.add_attachment(
                pw,
                record_id=args.record_id,
                filename=args.file.name,
                data=raw_bytes,
                mime_type=args.mime,
                slot=args.slot,
                label=args.label,
                note=args.note,
                access_tier=args.access_tier,
            )
            print(json.dumps(att, ensure_ascii=False, indent=2))
            return 0

        if args.command == "audit":
            print(json.dumps({"audit": vault.list_audit_log()}, ensure_ascii=False, indent=2))
            return 0

        if args.command == "delete":
            root = (args.data_dir or default_data_dir()).expanduser()
            paired = args.data_dir is not None or vdir.expanduser().resolve() == default_vault_dir(root).resolve()
            hub = HubStore(root) if paired and (root / "hub.sqlite3").is_file() else None
            try:
                result = vault.delete_record(args.record_id, hub_store=hub)
            finally:
                if hub is not None:
                    hub.close()
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

        if args.command == "sync-receipts":
            hub = HubStore(args.data_dir or default_data_dir())
            try:
                res = vault.sync_masked_receipts_to_hub(hub)
            finally:
                hub.close()
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0

        if args.command == "set":
            pw = _resolve_passphrase(args)
            if args.json_file:
                payload = json.loads(args.json_file.expanduser().read_text(encoding="utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("--json-file must contain a JSON object")
            elif args.value_env:
                payload = {"value": os.environ.get(args.value_env, "")}
            else:
                payload = {"value": getpass.getpass("Secret value: ")}
            meta = vault.put_record(
                pw,
                kind=args.kind,
                subject_id=args.subject,
                label=args.label,
                secret_payload=payload,
                record_id=args.record_id,
                project=args.project,
                tags=args.tag,
                allowed_commands=args.allow_cmd,
                allowed_hosts=args.allow_host if args.allow_host else None,
                default_tier=args.default_tier,
            )
            print(json.dumps(meta, ensure_ascii=False, indent=2))
            return 0

        if args.command == "get":
            pw = _resolve_passphrase(args)
            rec = vault.get_record(pw, args.record_id)
            print(json.dumps(rec, ensure_ascii=False, indent=2))
            return 0

        if args.command == "run":
            pw = _resolve_passphrase(args)
            cmd = list(args.cmd)
            if cmd and cmd[0] == "--":
                cmd = cmd[1:]
            bindings: dict[str, str] = {}
            for item in args.secret:
                if "=" not in item:
                    raise ValueError(f"Invalid --secret binding '{item}', expected ENV=record_id")
                k, v = item.split("=", 1)
                bindings[k.strip()] = v.strip()
            res = vault.run_with_injected_secrets(
                pw,
                env_bindings=bindings,
                command=cmd,
                actor="owner",
                require_allowlist=False,
            )
            if res["stdout"]:
                sys.stdout.write(res["stdout"])
            if res["stderr"]:
                sys.stderr.write(res["stderr"])
            return int(res["returncode"])
    except (VaultAuthError, KeyError, PermissionError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
