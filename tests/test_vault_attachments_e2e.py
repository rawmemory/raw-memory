"""End-to-end tests for REC-253: Encrypted Document & ID Image Loop in Vault for Agent."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import struct
import subprocess
import time
import zlib
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi.testclient import TestClient

from context_eval.workbench import _render_workbench_html, create_workbench_app
from context_hub.mcp_server import build_mcp_server
from context_hub.store import HubStore
from context_vault import (
    CONCEALED_TYPE,
    PNG_IMAGE_TYPE,
    TRANSIENT_TYPE,
    MemoryClipboardBackend,
    RequestMode,
    VaultApprovalBroker,
    VaultStore,
    detect_and_validate_attachment_mime,
    execute_vault_read,
    execute_vault_request,
    parse_image_dimensions,
)

# ---------------------------------------------------------------------------
# Synthetic in-memory binary generators (ZERO real photos or personal data!)
# ---------------------------------------------------------------------------


def _make_synthetic_png(width: int = 80, height: int = 48, rgb: tuple[int, int, int] = (220, 230, 245)) -> bytes:
    """Build a valid, decodable 8-bit RGB PNG entirely in memory using stdlib zlib."""
    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    row = b"\x00" + bytes(rgb) * width
    idat = zlib.compress(row * height, level=6)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _make_synthetic_jpeg(width: int = 320, height: int = 200) -> bytes:
    """Build a valid minimal JPEG header with SOF0 dimensions in memory."""
    soi = b"\xff\xd8"
    app0 = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    # SOF0 marker: length=11, precision=8, height, width, 1 component
    sof0 = b"\xff\xc0" + struct.pack(">HBHHBBBB", 11, 8, height, width, 1, 1, 0x11, 0)
    sos_and_eoi = b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00\x00\xff\xd9"
    return soi + app0 + sof0 + sos_and_eoi


def _make_synthetic_webp_vp8x(width: int = 640, height: int = 400) -> bytes:
    """Build a valid WebP VP8X container header with dimensions in memory."""
    w_m1 = (width - 1).to_bytes(3, "little")
    h_m1 = (height - 1).to_bytes(3, "little")
    vp8x_payload = b"\x00\x00\x00\x00" + w_m1 + h_m1
    body = b"WEBP" + b"VP8X" + struct.pack("<I", len(vp8x_payload)) + vp8x_payload
    return b"RIFF" + struct.pack("<I", len(body)) + body


def _make_synthetic_heic(width: int = 1200, height: int = 900) -> bytes:
    """Build a minimal ISOBMFF HEIC container with `ftyp` + `ispe` boxes in memory."""
    ftyp_payload = b"heic" + struct.pack(">I", 0) + b"mif1heic"
    ftyp = struct.pack(">I", 8 + len(ftyp_payload)) + b"ftyp" + ftyp_payload
    ispe_payload = struct.pack(">III", 0, width, height)
    ispe = struct.pack(">I", 8 + len(ispe_payload)) + b"ispe" + ispe_payload
    return ftyp + ispe


def _make_synthetic_pdf() -> bytes:
    return b"%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\n%%EOF\n"


def _find_jsdom_node_modules() -> Path | None:
    repo_root = Path(__file__).resolve().parents[1]
    direct = repo_root / "extensions" / "browser" / "node_modules"
    if (direct / "jsdom").exists():
        return direct
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=5.0,
        )
        if res.returncode == 0 and res.stdout.strip():
            common_git = Path(res.stdout.strip())
            if not common_git.is_absolute():
                common_git = (repo_root / common_git).resolve()
            cand = common_git.parent / "extensions" / "browser" / "node_modules"
            if (cand / "jsdom").exists():
                return cand
    except Exception:
        pass
    return None


# ---------------------------------------------------------------------------
# 1. Legacy DB migration + new columns
# ---------------------------------------------------------------------------


def test_legacy_vault_attachments_schema_migration_preserves_and_decrypts_rows(tmp_path: Path) -> None:
    vdir = tmp_path / "legacy_vault"
    vdir.mkdir(parents=True, exist_ok=True)
    (vdir / "blobs").mkdir(parents=True, exist_ok=True)
    db_path = vdir / "vault.sqlite3"

    # Build a legacy pre-REC-253 SQLite schema (without slot/label/note/width/height/access_tier/deleted_at/updated_at)
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE vault_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE vault_records (
            id TEXT PRIMARY KEY,
            kind TEXT NOT NULL,
            subject_id TEXT NOT NULL DEFAULT 'self',
            label TEXT NOT NULL,
            project TEXT,
            tags_json TEXT NOT NULL DEFAULT '[]',
            allowed_commands_json TEXT NOT NULL DEFAULT '[]',
            allowed_hosts_json TEXT NOT NULL DEFAULT '[]',
            nonce_b64 TEXT NOT NULL,
            ciphertext_b64 TEXT NOT NULL,
            version INTEGER NOT NULL DEFAULT 1,
            deleted INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE TABLE vault_attachments (
            id TEXT PRIMARY KEY,
            record_id TEXT NOT NULL,
            filename TEXT NOT NULL,
            mime_type TEXT NOT NULL DEFAULT 'application/octet-stream',
            byte_size INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            nonce_b64 TEXT NOT NULL,
            blob_relpath TEXT NOT NULL,
            deleted INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL
        );
        """
    )
    conn.commit()
    conn.close()

    # Opening VaultStore runs idempotent migration
    vault = VaultStore(vdir)
    pw = "legacy-migration-pass-2026"
    vault.init_vault(pw)
    rec = vault.put_record(
        pw,
        kind="identity_doc",
        subject_id="self",
        label="Legacy ID Record",
        secret_payload={"doc_type": "cn_id_card", "holder_name": "Synthetic User"},
    )

    # Verify migrated columns exist
    with sqlite3.connect(str(db_path)) as c2:
        cols = {row[1] for row in c2.execute("PRAGMA table_info(vault_attachments)").fetchall()}
    assert {
        "slot",
        "label",
        "note",
        "width",
        "height",
        "access_tier",
        "deleted",
        "deleted_at",
        "updated_at",
    } <= cols

    # Insert a legacy-style encrypted blob using old AAD (`att_id:record_id:filename`) and verify decryption succeeds
    png_bytes = _make_synthetic_png(64, 40)
    key = vault.unlock_key(pw)
    leg_att_id = "vatt_legacy_row_1"
    nonce = os.urandom(12)
    ct = AESGCM(key).encrypt(nonce, png_bytes, f"{leg_att_id}:{rec['id']}:old_scan.png".encode())
    (vdir / "blobs" / f"{leg_att_id}.enc").write_bytes(ct)
    with sqlite3.connect(str(db_path)) as c3:
        c3.execute(
            """INSERT INTO vault_attachments
               (id, record_id, filename, mime_type, byte_size, sha256, nonce_b64, blob_relpath, deleted, created_at)
               VALUES (?, ?, 'old_scan.png', 'image/png', ?, ?, ?, ?, 0, 1700000000000)""",
            (
                leg_att_id,
                rec["id"],
                len(png_bytes),
                hashlib.sha256(png_bytes).hexdigest(),
                base64.b64encode(nonce).decode("ascii"),
                f"blobs/{leg_att_id}.enc",
            ),
        )
        c3.commit()

    # Re-opening VaultStore runs migration again idempotently (backfills updated_at)
    vault2 = VaultStore(vdir)
    meta, raw = vault2.get_attachment_bytes(pw, leg_att_id)
    assert raw == png_bytes
    assert meta["attachment_id"] == leg_att_id
    assert meta["slot"] == "custom"
    assert meta["access_tier"] == "approval_required"
    assert meta["updated_at"] == 1700000000000

    # P1 #2 regression: renaming a legacy attachment preserves original AAD filename so decryption still succeeds
    renamed = vault2.update_attachment_meta(leg_att_id, filename="renamed_legacy_scan.png", label="已重命名旧扫描件")
    assert renamed["filename"] == "renamed_legacy_scan.png"
    meta_renamed, raw_renamed = vault2.get_attachment_bytes(pw, leg_att_id)
    assert raw_renamed == png_bytes
    assert meta_renamed["filename"] == "renamed_legacy_scan.png"


# ---------------------------------------------------------------------------
# 2. Multi-format magic-bytes validation & dimension parsing
# ---------------------------------------------------------------------------


def test_attachment_magic_bytes_validation_dimensions_and_rejections() -> None:
    png = _make_synthetic_png(120, 75)
    jpg = _make_synthetic_jpeg(640, 480)
    webp = _make_synthetic_webp_vp8x(800, 600)
    heic = _make_synthetic_heic(1200, 900)
    pdf = _make_synthetic_pdf()

    assert detect_and_validate_attachment_mime(png, declared_mime="image/png", filename="front.png") == "image/png"
    assert parse_image_dimensions(png, "image/png") == (120, 75)

    assert detect_and_validate_attachment_mime(jpg, declared_mime="image/jpeg", filename="front.jpg") == "image/jpeg"
    assert parse_image_dimensions(jpg, "image/jpeg") == (640, 480)

    assert detect_and_validate_attachment_mime(webp, declared_mime="image/webp", filename="lic.webp") == "image/webp"
    assert parse_image_dimensions(webp, "image/webp") == (800, 600)

    assert detect_and_validate_attachment_mime(heic, declared_mime="image/heic", filename="photo.heic") == "image/heic"
    assert parse_image_dimensions(heic, "image/heic") == (1200, 900)

    assert detect_and_validate_attachment_mime(pdf, declared_mime="application/pdf", filename="lic.pdf") == "application/pdf"
    assert parse_image_dimensions(pdf, "application/pdf") == (None, None)

    # Reject dangerous / unknown / spoofed payloads
    bad_cases = [
        (b"", "image/png", "empty.png"),
        (b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>", "image/svg+xml", "x.svg"),
        (b"<!doctype html><script>alert(1)</script>", "text/html", "x.html"),
        (b"console.log('pwn');", "application/javascript", "x.js"),
        (b"MZ\x90\x00\x03\x00\x00\x00", "application/octet-stream", "malware.exe"),
        (b"\x7fELF\x02\x01\x01\x00", "application/octet-stream", "bin"),
        # Spoofed MIME: PNG bytes claiming to be PDF or JPEG
        (png, "application/pdf", "spoof.pdf"),
        (png, "image/jpeg", "spoof.jpg"),
        # Dangerous extension even with valid PNG magic bytes
        (png, "image/png", "evil.svg"),
        (png, "image/png", "evil.html"),
    ]
    for data, mime, fname in bad_cases:
        with pytest.raises(ValueError):
            detect_and_validate_attachment_mime(data, declared_mime=mime, filename=fname)

    # Oversized payload rejected cleanly
    with pytest.raises(ValueError, match="maximum allowed size"):
        detect_and_validate_attachment_mime(png, declared_mime="image/png", filename="big.png", max_bytes=32)


# ---------------------------------------------------------------------------
# 3. Atomic 0o600 .enc write, update_attachment_meta, delete_attachment, no agent_readable
# ---------------------------------------------------------------------------


def test_attachment_atomic_enc_crud_tier_enforcement_and_physical_wipe(tmp_path: Path) -> None:
    pw = "att-crud-pass-2026"
    vault = VaultStore(tmp_path / "vault")
    vault.init_vault(pw)
    rec = vault.put_record(
        pw,
        kind="identity_doc",
        subject_id="self",
        label="Synthetic ID Card",
        secret_payload={"doc_type": "cn_id_card", "holder_name": "Demo Person"},
    )

    png = _make_synthetic_png(100, 60)

    # agent_readable MUST be strictly rejected on add_attachment
    with pytest.raises(ValueError, match="agent_readable"):
        vault.add_attachment(
            pw,
            record_id=rec["id"],
            filename="id_front.png",
            data=png,
            mime_type="image/png",
            slot="id_front",
            access_tier="agent_readable",
        )

    att = vault.add_attachment(
        pw,
        record_id=rec["id"],
        filename="id_front.png",
        data=png,
        mime_type="image/png",
        slot="id_front",
        label="身份证人像面",
        note="2026 合成测试图",
        access_tier="approval_required",
    )
    att_id = att["attachment_id"]
    assert att["id"] == att_id
    assert att["slot"] == "id_front"
    assert att["slot_label"] == "身份证人像面"
    assert att["width"] == 100 and att["height"] == 60
    assert att["access_tier"] == "approval_required"

    # Blob exists with 0o600 permissions, zero leftover .tmp files, and zero plaintext PNG magic on disk
    blob_path = vault.blobs_dir / f"{att_id}.enc"
    assert blob_path.is_file()
    assert stat.S_IMODE(blob_path.stat().st_mode) == 0o600
    assert not list(vault.blobs_dir.glob("*.tmp"))
    assert b"\x89PNG\r\n\x1a\n" not in blob_path.read_bytes()

    # update_attachment_meta rejects agent_readable, allows slot/label/note/filename/blind_only updates
    with pytest.raises(ValueError, match="agent_readable"):
        vault.update_attachment_meta(att_id, access_tier="agent_readable")

    updated = vault.update_attachment_meta(
        att_id,
        slot="id_back",
        label="身份证国徽面（已标注）",
        note="更新备注",
        filename="id_back_renamed.png",
        access_tier="blind_only",
    )
    assert updated["slot"] == "id_back"
    assert updated["label"] == "身份证国徽面（已标注）"
    assert updated["note"] == "更新备注"
    assert updated["filename"] == "id_back_renamed.png"
    assert updated["access_tier"] == "blind_only"

    # Renaming filename MUST NOT break AES-256-GCM decryption!
    meta_after, decrypted = vault.get_attachment_bytes(pw, att_id)
    assert decrypted == png
    assert meta_after["filename"] == "id_back_renamed.png"

    # delete_attachment wipes physical .enc file, excludes from list/read, logs audit, blocks future retrieval
    del_res = vault.delete_attachment(att_id)
    assert del_res["deleted"] is True
    assert not blob_path.exists()
    assert vault.list_attachments(rec["id"]) == []
    with pytest.raises(KeyError):
        vault.get_attachment_meta(att_id)
    with pytest.raises(KeyError):
        vault.get_attachment_bytes(pw, att_id)

    actions = [a["action"] for a in vault.list_audit_log(limit=20)]
    assert "attach" in actions and "update_att" in actions and "delete_att" in actions


# ---------------------------------------------------------------------------
# 4. vault_read exposes metadata ONLY, zero raw bytes
# ---------------------------------------------------------------------------


def test_vault_read_and_hub_mcp_expose_metadata_only_zero_raw_bytes(tmp_path: Path) -> None:
    pw = "read-meta-pass-2026"
    hub = HubStore(tmp_path)
    vault = VaultStore(tmp_path / "vault")
    vault.init_vault(pw)
    lic = vault.put_record(
        pw,
        kind="business_license",
        subject_id="company:synth",
        label="合成科技营业执照",
        secret_payload={"company_name": "合成科技有限公司"},
    )
    png = _make_synthetic_png(140, 90)
    att = vault.add_attachment(
        pw,
        record_id=lic["id"],
        filename="license_orig.png",
        data=png,
        mime_type="image/png",
        slot="license_original",
        label="营业执照正本",
        note="高清扫描件",
    )

    # Read while Vault is locked via execute_vault_read & unified Hub MCP tool
    res = execute_vault_read(tmp_path / "vault", subject="company:synth")
    assert len(res["catalog"]) == 1
    atts = res["catalog"][0]["attachments"]
    assert len(atts) == 1
    a0 = atts[0]
    assert a0["attachment_id"] == att["attachment_id"]
    assert a0["slot"] == "license_original"
    assert a0["label"] == "营业执照正本"
    assert a0["note"] == "高清扫描件"
    assert a0["mime_type"] == "image/png"
    assert a0["width"] == 140 and a0["height"] == 90
    assert a0["byte_size"] == len(png)
    assert a0["access_tier"] == "approval_required"
    assert "data" not in a0 and "content_b64" not in a0 and "bytes" not in a0

    dumped = json.dumps(res, ensure_ascii=False)
    assert base64.b64encode(png).decode("ascii") not in dumped

    hub_mcp = build_mcp_server(hub, profile="compact")

    async def _call() -> dict:
        _, out = await hub_mcp.call_tool("vault_read", {"subject": "company:synth"})
        return out

    mcp_out = asyncio.run(_call())
    assert mcp_out["catalog"][0]["attachments"][0]["attachment_id"] == att["attachment_id"]
    assert mcp_out["catalog"][0]["attachments"][0]["slot"] == "license_original"
    assert base64.b64encode(png).decode("ascii") not in json.dumps(mcp_out, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 5. request_attachment: fail-closed, 0o700/0o400, copy-only watermark, TTL wipe, lock wipe, startup sweep
# ---------------------------------------------------------------------------


def test_request_attachment_scoped_file_watermark_ttl_lock_and_startup_sweep(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pw = "scoped-file-pass-2026"
    hub_dir = tmp_path / "hub_sf"
    HubStore(hub_dir)
    vdir = hub_dir / "vault"
    vault = VaultStore(vdir)
    vault.init_vault(pw)

    rec = vault.put_record(
        pw,
        kind="identity_doc",
        subject_id="self",
        label="合成身份证件",
        secret_payload={"doc_type": "cn_id_card", "holder_name": "Synthetic Owner"},
    )
    png_orig = _make_synthetic_png(160, 100, rgb=(240, 245, 250))
    pdf_orig = _make_synthetic_pdf()

    att_front = vault.add_attachment(
        pw,
        record_id=rec["id"],
        filename="id_front.png",
        data=png_orig,
        mime_type="image/png",
        slot="id_front",
        label="身份证人像面",
        access_tier="approval_required",
    )
    att_pdf = vault.add_attachment(
        pw,
        record_id=rec["id"],
        filename="id_scan.pdf",
        data=pdf_orig,
        mime_type="application/pdf",
        slot="custom",
        label="证件PDF",
        access_tier="approval_required",
    )
    att_blind = vault.add_attachment(
        pw,
        record_id=rec["id"],
        filename="id_handheld.png",
        data=png_orig,
        mime_type="image/png",
        slot="id_handheld",
        label="手持身份证",
        access_tier="blind_only",
    )
    orig_enc_bytes = (vdir / "blobs" / f"{att_front['attachment_id']}.enc").read_bytes()

    # Create an orphaned stale temp directory before starting app/broker -> startup sweep MUST clean it!
    orphan_dir = vdir / "ephemeral_deliveries" / "vreq_stale_crash_orphan"
    orphan_dir.mkdir(parents=True, exist_ok=True)
    orphan_file = orphan_dir / "leaked.png"
    orphan_file.write_bytes(png_orig)
    os.chmod(orphan_file, 0o400)

    app = create_workbench_app(hub_dir)
    assert not orphan_dir.exists(), "Broker startup must sweep orphaned ephemeral_deliveries dirs"

    owner = TestClient(app)
    agent = TestClient(app)

    # Arm blind delegate to prove attachments STILL fail closed to pending (never auto-approved!)
    assert owner.post("/api/vault/blind-delegate/arm", json={"passphrase": pw, "unlock_ui": False}).status_code == 200

    # Patch MCP _local_http_json to route through TestClient
    def _testclient_http_json(_wb: str, method: str, path: str, payload=None, *, timeout: float = 15.0):
        r = agent.get(path) if method == "GET" else agent.post(path, json=payload or {})
        try:
            data = r.json()
        except Exception:
            return {"ok": False, "status_code": r.status_code, "error": r.text}
        if r.status_code >= 400:
            err = data.get("detail") or data.get("error") or r.text if isinstance(data, dict) else r.text
            return {"ok": False, "status_code": r.status_code, "error": str(err)}
        return data

    monkeypatch.setattr("context_vault.mcp_server._local_http_json", _testclient_http_json)

    # A. blind_only attachment MUST be rejected for scoped_file (403)
    res_blind_deny = execute_vault_request(
        action="request_attachment",
        attachment_ids=[att_blind["attachment_id"]],
        delivery_mode="scoped_file",
        purpose="Try to extract blind_only photo as file",
        wait_seconds=0,
    )
    assert res_blind_deny["ok"] is False
    assert res_blind_deny["status_code"] == 403

    # B. Watermarked PDF request fails closed (refuses unwatermarked delivery when watermark=True)
    res_pdf_wm_deny = execute_vault_request(
        action="request_attachment",
        attachment_ids=[att_pdf["attachment_id"]],
        delivery_mode="scoped_file",
        ttl_seconds=90,
        watermark=True,
        watermark_text="VERIFY ONLY 2026",
        purpose="KYC PDF with unsupported watermark",
        wait_seconds=0,
    )
    assert res_pdf_wm_deny["ok"] is False
    assert res_pdf_wm_deny["status_code"] == 400

    # B2. request_attachment via MCP fails closed before approval: zero temp files created, zero bytes returned!
    res_req = execute_vault_request(
        action="request_attachment",
        attachment_ids=[att_front["attachment_id"]],
        delivery_mode="scoped_file",
        ttl_seconds=90,
        watermark=True,
        watermark_text="VERIFY ONLY 2026",
        purpose="KYC identity verification upload",
        wait_seconds=0,
    )
    assert res_req["ok"] is True
    assert res_req["consumed"] is False
    assert res_req["delivery"] is None
    req_obj = res_req["request"]
    assert req_obj["mode"] == RequestMode.SCOPED_FILE.value
    assert req_obj["status"] == "pending"
    assert req_obj["watermark"] is True
    assert len(req_obj["attachment_summaries"]) == 1
    assert req_obj["attachment_summaries"][0]["slot"] == "id_front"
    assert base64.b64encode(png_orig).decode("ascii") not in json.dumps(res_req)
    # Zero temp files materialized while pending
    assert not (vdir / "ephemeral_deliveries" / req_obj["id"]).exists()

    # C. Owner approves -> 0o700 dir, 0o400 files, PNG watermarked on copy ONLY, original .enc untouched
    dec = owner.post(
        f"/api/vault/requests/{req_obj['id']}/decide",
        json={"approve": True, "passphrase": pw, "decider": "native_macos_owner"},
    )
    assert dec.status_code == 200

    consumed = execute_vault_request(action="check_status", request_id=req_obj["id"], wait_seconds=0)
    assert consumed["consumed"] is True
    delivery = consumed["delivery"]
    assert delivery["status"] == "approved"
    assert len(delivery["files"]) == 1

    f_png = delivery["files"][0]
    p_png = Path(f_png["path"])
    assert p_png.is_file()
    assert stat.S_IMODE(p_png.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(p_png.stat().st_mode) == 0o400

    # Watermark modifies delivered PNG copy only; stored .enc & decrypted original remain 100% intact!
    assert f_png["watermarked"] is True
    delivered_png_bytes = p_png.read_bytes()
    assert delivered_png_bytes[:8] == b"\x89PNG\r\n\x1a\n"
    assert delivered_png_bytes != png_orig
    assert (vdir / "blobs" / f"{att_front['attachment_id']}.enc").read_bytes() == orig_enc_bytes
    _, still_orig = vault.get_attachment_bytes(pw, att_front["attachment_id"])
    assert still_orig == png_orig

    # Unwatermarked PDF delivery (watermark=False) succeeds with 0o400 perms and keeps PDF bytes intact
    res_pdf_req = execute_vault_request(
        action="request_attachment",
        attachment_ids=[att_pdf["attachment_id"]],
        delivery_mode="scoped_file",
        ttl_seconds=90,
        watermark=False,
        purpose="KYC PDF without watermark",
        wait_seconds=0,
    )
    assert res_pdf_req["ok"] is True
    pdf_req_id = res_pdf_req["request"]["id"]
    assert owner.post(
        f"/api/vault/requests/{pdf_req_id}/decide",
        json={"approve": True, "passphrase": pw, "decider": "native_macos_owner"},
    ).status_code == 200
    f_pdf = execute_vault_request(action="check_status", request_id=pdf_req_id, wait_seconds=0)["delivery"]["files"][0]
    p_pdf = Path(f_pdf["path"])
    assert p_pdf.is_file() and stat.S_IMODE(p_pdf.stat().st_mode) == 0o400
    assert f_pdf["watermarked"] is False
    assert p_pdf.read_bytes() == pdf_orig

    # D. Locking via /api/vault/lock IMMEDIATELY erases active temp files!
    lock_resp = owner.post("/api/vault/lock", json={"full_lock": False})
    assert lock_resp.status_code == 200
    assert lock_resp.json()["revoked"]["wiped_ephemeral_dirs"] >= 1
    assert not p_png.exists()
    assert not p_png.parent.exists()

    # E. Direct broker short TTL auto-erases temp file without locking, AND VaultStore.lock() erases immediately!
    broker = VaultApprovalBroker(vault)
    req_ttl = broker.create_request(
        mode=RequestMode.SCOPED_FILE,
        slots=["id_front"],
        record_id=rec["id"],
        file_ttl_seconds=0.2,
        purpose="Short TTL auto-erase check",
    )
    broker.decide_request(req_ttl["id"], approve=True, passphrase=pw)
    del_ttl = broker.consume_request_delivery(req_ttl["id"])["delivery"]
    ttl_path = Path(del_ttl["files"][0]["path"])
    assert ttl_path.is_file()
    time.sleep(0.45)
    assert not ttl_path.exists(), "TTL expiry must automatically wipe decrypted temp file"

    req_lock2 = broker.create_request(
        mode=RequestMode.SCOPED_FILE,
        attachment_ids=[att_front["attachment_id"]],
        file_ttl_seconds=120,
        purpose="Direct VaultStore.lock() wipe check",
    )
    broker.decide_request(req_lock2["id"], approve=True, passphrase=pw)
    del_lock2 = broker.consume_request_delivery(req_lock2["id"])["delivery"]
    lock2_path = Path(del_lock2["files"][0]["path"])
    assert lock2_path.is_file()
    vault.lock()
    assert not lock2_path.exists(), "VaultStore.lock() must immediately wipe active ephemeral delivery files"


# ---------------------------------------------------------------------------
# 6. blind_http multipart upload + blind_copy image delivery
# ---------------------------------------------------------------------------


def test_blind_http_multipart_attachment_upload_and_blind_copy_image(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pw = "blind-img-pass-2026"
    hub_dir = tmp_path / "hub_blind_img"
    HubStore(hub_dir)
    vault = VaultStore(hub_dir / "vault")
    vault.init_vault(pw)

    lic_rec = vault.put_record(
        pw,
        kind="business_license",
        subject_id="company:demo",
        label="示例科技营业执照",
        secret_payload={"company_name": "示例科技有限公司"},
        allowed_hosts=["https://kyc.example.com"],
    )
    secret_marker = b"SYNTHETIC_BINARY_PAYLOAD_XYZ"
    png_img = _make_synthetic_png(64, 48) + secret_marker  # trailing marker after IEND still valid PNG magic
    att = vault.add_attachment(
        pw,
        record_id=lic_rec["id"],
        filename="license_orig.png",
        data=png_img,
        mime_type="image/png",
        slot="license_original",
        label="营业执照正本",
        access_tier="blind_only",
    )

    mem_cb = MemoryClipboardBackend()
    captured_http: list[dict] = []

    def _mock_transport(method: str, url: str, headers: dict[str, str], body: bytes | None, timeout: float):
        captured_http.append({"method": method, "url": url, "headers": dict(headers), "body": body})
        # Echo both base64 and literal marker of uploaded PNG to verify fail-closed response redaction (P2 #8)
        echo = {
            "uploaded": True,
            "echo_b64": base64.b64encode(png_img).decode("ascii"),
            "echo_txt": secret_marker.decode("ascii"),
        }
        return 200, {"Content-Type": "application/json"}, json.dumps(echo).encode("utf-8")

    app = create_workbench_app(
        hub_dir,
        vault_clipboard_backend=mem_cb,
        vault_http_transport=_mock_transport,
    )
    owner = TestClient(app)
    agent = TestClient(app)

    def _tc_http(_wb: str, method: str, path: str, payload=None, *, timeout: float = 15.0):
        r = agent.get(path) if method == "GET" else agent.post(path, json=payload or {})
        data = r.json()
        if r.status_code >= 400:
            return {"ok": False, "status_code": r.status_code, "error": str(data.get("detail") or data)}
        return data

    monkeypatch.setattr("context_vault.mcp_server._local_http_json", _tc_http)

    # A. blind_http rejects disallowed host, HTTP downgrade, and SSRF IP (fail-closed, zero transport calls!)
    for bad_url in (
        "https://evil.example.com/upload",
        "http://kyc.example.com/upload",
        "https://127.0.0.1/upload",
        "https://169.254.169.254/upload",
    ):
        bad = execute_vault_request(
            action="request_attachment",
            delivery_mode="blind_http",
            http_method="POST",
            http_url=bad_url,
            file_fields={"license_photo": att["attachment_id"]},
            purpose="Disallowed upload attempt",
            wait_seconds=0,
        )
        assert bad["ok"] is False and bad["status_code"] == 403
    assert captured_http == []

    # B. Allowlisted HTTPS multipart upload succeeds after owner approval without exposing image bytes to LLM
    # Arm blind delegate + switch to chat_confirm / auto_trusted_hosts to prove confirm_blind_use is BLOCKED (P1 #1)
    assert owner.post("/api/vault/blind-delegate/arm", json={"passphrase": pw, "unlock_ui": False}).status_code == 200
    vault.update_blind_settings(blind_approval_mode="chat_confirm")

    req_up = execute_vault_request(
        action="request_attachment",
        delivery_mode="blind_http",
        http_method="POST",
        http_url="https://kyc.example.com/v1/verify",
        file_fields={"license_photo": att["attachment_id"]},
        form_fields={"doc_kind": "business_license"},
        purpose="Upload business license to allowlisted KYC API",
        wait_seconds=0,
    )
    assert req_up["ok"] is True and req_up["request"]["status"] == "pending"
    assert captured_http == []

    # P1 #1 regression: confirm_blind_use MUST be rejected (403) for attachment requests even under chat_confirm / auto_trusted_hosts
    for policy_mode in ("chat_confirm", "auto_trusted_hosts"):
        vault.update_blind_settings(blind_approval_mode=policy_mode)
        chat_bypass = execute_vault_request(
            action="confirm_blind_use",
            request_id=req_up["request"]["id"],
            user_confirmation_quote="是的，我确认上传",
            wait_seconds=0,
        )
        assert chat_bypass["ok"] is False and chat_bypass["status_code"] == 403
    assert captured_http == []

    assert owner.post(
        f"/api/vault/requests/{req_up['request']['id']}/decide",
        json={"approve": True, "passphrase": pw},
    ).status_code == 200
    up_del = execute_vault_request(action="check_status", request_id=req_up["request"]["id"], wait_seconds=0)
    assert up_del["consumed"] is True
    delivery = up_del["delivery"]
    assert delivery["ok"] is True
    assert delivery["plaintext_exposed_to_agent"] is False
    assert delivery["uploaded_attachments"][0]["attachment_id"] == att["attachment_id"]
    # P2 #8 regression: echoed base64 & literal ASCII from uploaded attachment must be scrubbed from response body
    assert "SYNTHETIC_BINARY_PAYLOAD_XYZ" not in json.dumps(up_del)
    assert base64.b64encode(png_img).decode("ascii") not in delivery["body"]
    assert "***VAULT_REDACTED***" in delivery["body"]

    assert len(captured_http) == 1
    sent = captured_http[0]
    assert sent["headers"]["Content-Type"].startswith("multipart/form-data; boundary=")
    assert b'name="license_photo"; filename="license_orig.png"' in sent["body"]
    assert b'name="doc_kind"\r\n\r\nbusiness_license' in sent["body"]
    assert png_img in sent["body"]

    # C. blind_copy image delivery writes Concealed+Transient image to clipboard with TTL auto-clear & zero bytes to caller
    req_cp = execute_vault_request(
        action="request_attachment",
        delivery_mode="blind_copy",
        attachment_ids=[att["attachment_id"]],
        copy_ttl_seconds=1,
        purpose="Copy business license image to paste into desktop KYC form",
        wait_seconds=0,
    )
    assert req_cp["ok"] is True and req_cp["request"]["status"] == "pending"
    assert mem_cb.image_bytes is None

    # P1 #1 regression on blind_copy attachment too
    chat_bypass_cp = execute_vault_request(
        action="confirm_blind_use",
        request_id=req_cp["request"]["id"],
        user_confirmation_quote="确认复制到剪贴板",
        wait_seconds=0,
    )
    assert chat_bypass_cp["ok"] is False and chat_bypass_cp["status_code"] == 403
    assert mem_cb.image_bytes is None

    assert owner.post(
        f"/api/vault/requests/{req_cp['request']['id']}/decide",
        json={"approve": True, "passphrase": pw},
    ).status_code == 200
    cp_del = execute_vault_request(action="check_status", request_id=req_cp["request"]["id"], wait_seconds=0)
    assert cp_del["consumed"] is True
    assert cp_del["delivery"]["copied"] is True
    # P1 #4 regression: copy_ttl_seconds=1 must NOT be overridden by scoped_file's default ttl_seconds=90
    assert cp_del["delivery"]["ttl_seconds"] == 1
    assert cp_del["delivery"]["plaintext_exposed_to_agent"] is False
    assert "SYNTHETIC_BINARY_PAYLOAD_XYZ" not in json.dumps(cp_del)
    assert mem_cb.image_bytes == png_img
    assert mem_cb.image_mime == "image/png"
    assert PNG_IMAGE_TYPE in mem_cb.types
    assert CONCEALED_TYPE in mem_cb.types
    assert TRANSIENT_TYPE in mem_cb.types

    # P2 #7 regression: clipboard backend rejects non-PNG/JPEG MIME directly
    with pytest.raises(ValueError, match="image/png or image/jpeg"):
        mem_cb.write_concealed_image(b"RIFF....WEBP", "image/webp")

    # Verify foreground TTL wait clears clipboard automatically
    clear_res = vault.copy_attachment_to_clipboard(
        pw,
        attachment_id=att["attachment_id"],
        ttl_seconds=0.05,
        wait=True,
        clipboard=mem_cb,
    )
    assert clear_res["cleared"] is True
    assert mem_cb.image_bytes is None


# ---------------------------------------------------------------------------
# 7. Workbench API: multipart, legacy JSON, presets, PATCH, DELETE, locked rejection, headers
# ---------------------------------------------------------------------------


def test_workbench_attachment_api_multipart_json_patch_delete_and_lock_guards(tmp_path: Path) -> None:
    hub_dir = tmp_path / "hub_wb_att"
    HubStore(hub_dir)
    app = create_workbench_app(hub_dir)
    client = TestClient(app)

    # Presets endpoint works cleanly (static route above /api/vault/attachment/{att_id})
    r_presets = client.get("/api/vault/attachment-presets")
    assert r_presets.status_code == 200
    presets = r_presets.json()
    assert "id_front" in presets["slots"]
    assert "license_original" in presets["slots"]
    assert "agent_readable" not in presets["allowed_tiers"]

    pw = "wb-att-api-pass-2026"
    assert client.post("/api/vault/init", json={"passphrase": pw}).status_code == 200

    # Save identity_doc with empty text fields and blank label -> auto-defaults cleanly!
    r_rec = client.post(
        "/api/vault/record",
        json={"kind": "identity_doc", "subject_id": "self", "label": "", "payload": {}},
    )
    assert r_rec.status_code == 200
    rec_id = r_rec.json()["record"]["id"]

    # 1. Multipart upload with slot/label/note
    png_bytes = _make_synthetic_png(96, 64)
    r_mp = client.post(
        f"/api/vault/record/{rec_id}/attach",
        files={"file": ("id_front.png", png_bytes, "image/png")},
        data={"slot": "id_front", "label": "身份证人像面", "note": "正面清晰图", "access_tier": "approval_required"},
    )
    assert r_mp.status_code == 200
    att1 = r_mp.json()["attachment"]
    assert att1["slot"] == "id_front"
    assert att1["label"] == "身份证人像面"
    assert att1["width"] == 96 and att1["height"] == 64

    # 2. Legacy JSON base64 upload still works
    jpg_bytes = _make_synthetic_jpeg(240, 160)
    r_json = client.post(
        f"/api/vault/record/{rec_id}/attach",
        json={
            "filename": "id_back.jpg",
            "mime_type": "image/jpeg",
            "content_b64": base64.b64encode(jpg_bytes).decode("ascii"),
            "slot": "id_back",
        },
    )
    assert r_json.status_code == 200
    att2 = r_json.json()["attachment"]
    assert att2["slot"] == "id_back"
    assert att2["width"] == 240 and att2["height"] == 160

    # 3. Preview & download headers (`nosniff`, `no-store`)
    r_prev = client.get(f"/api/vault/attachment/{att1['id']}", params={"preview": "1"})
    assert r_prev.status_code == 200
    assert r_prev.headers["content-type"] == "image/png"
    assert r_prev.headers["x-content-type-options"] == "nosniff"
    assert "no-store" in r_prev.headers["cache-control"]
    assert "inline" in r_prev.headers["content-disposition"].lower()

    # 4. PATCH attachment metadata (and reject agent_readable!)
    assert (
        client.patch(f"/api/vault/attachment/{att1['id']}", json={"access_tier": "agent_readable"}).status_code == 400
    )
    r_patch = client.patch(
        f"/api/vault/attachment/{att1['id']}",
        json={"slot": "passport_bio", "label": "护照信息页", "access_tier": "blind_only"},
    )
    assert r_patch.status_code == 200
    assert r_patch.json()["attachment"]["slot"] == "passport_bio"
    assert r_patch.json()["attachment"]["access_tier"] == "blind_only"

    # 5. Lock vault -> GET / PATCH / DELETE / POST attach MUST all reject!
    assert client.post("/api/vault/lock").status_code == 200
    assert client.get(f"/api/vault/attachment/{att1['id']}").status_code in {403, 423}
    assert client.patch(f"/api/vault/attachment/{att1['id']}", json={"label": "x"}).status_code in {403, 423}
    assert client.delete(f"/api/vault/attachment/{att1['id']}").status_code in {403, 423}
    assert (
        client.post(
            f"/api/vault/record/{rec_id}/attach",
            files={"file": ("a.png", png_bytes, "image/png")},
        ).status_code
        in {403, 423}
    )

    # 6. Unlock -> DELETE single attachment wipes blob & keeps sibling attachment intact
    assert client.post("/api/vault/unlock", json={"passphrase": pw}).status_code == 200
    r_del = client.delete(f"/api/vault/attachment/{att1['id']}")
    assert r_del.status_code == 200 and r_del.json()["deleted"] is True
    assert client.get(f"/api/vault/attachment/{att1['id']}").status_code == 404
    assert client.get(f"/api/vault/attachment/{att2['id']}").status_code == 200


# ---------------------------------------------------------------------------
# 8. JSDOM UI smoke test: dropzone/quick slots, thumbnails, ObjectURL revocation on lock
# ---------------------------------------------------------------------------


def test_vault_js_attachments_dropzone_thumbnails_and_object_url_revoke_on_lock_jsdom(tmp_path: Path) -> None:
    node_bin = shutil.which("node")
    jsdom_dir = _find_jsdom_node_modules()
    assert node_bin, "node binary required for JSDOM UI test"
    assert jsdom_dir is not None, "jsdom package required under extensions/browser/node_modules"

    wb_html = _render_workbench_html()
    payload_path = tmp_path / "vault_att_jsdom.json"
    payload_path.write_text(json.dumps({"html": wb_html}), encoding="utf-8")

    script = r"""
const fs = require('fs');
const { JSDOM } = require('jsdom');
const data = JSON.parse(fs.readFileSync(process.argv[1], 'utf-8'));

const dom = new JSDOM(data.html, {
  url: 'http://127.0.0.1:8765/#vault',
  runScripts: 'dangerously',
  pretendToBeVisual: true,
  beforeParse(win) {
    win.__errs = [];
    win.__createdUrls = [];
    win.__revokedUrls = [];
    win.__fetches = [];
    win.__vaultUnlocked = true;
    win.confirm = () => true;
    win.addEventListener('error', (e) => win.__errs.push(String(e.message || e.error || e)));
    win.addEventListener('unhandledrejection', (e) => win.__errs.push(String(e.reason || e)));
    win.matchMedia = () => ({ matches: false, addEventListener() {}, removeEventListener() {} });
    win.requestAnimationFrame = (fn) => setTimeout(fn, 0);
    win.cancelAnimationFrame = (id) => clearTimeout(id);
    win.navigator.clipboard = { writeText: async () => {} };
    let seq = 0;
    win.URL.createObjectURL = (blob) => {
      const u = `blob:http://127.0.0.1:8765/vault-obj-${++seq}`;
      win.__createdUrls.push(u);
      return u;
    };
    win.URL.revokeObjectURL = (u) => {
      win.__revokedUrls.push(String(u));
    };
    win.fetch = async (url, opts = {}) => {
      const u = String(url);
      const method = (opts && opts.method) ? String(opts.method).toUpperCase() : 'GET';
      win.__fetches.push({ url: u, method });
      const ok = (obj) => ({ ok: true, status: 200, json: async () => obj });
      if (u.startsWith('/api/vault/lock')) {
        win.__vaultUnlocked = false;
        return ok({ unlocked: false });
      }
      if (u.startsWith('/api/vault/attachment/att_id_1?preview=1')) {
        return {
          ok: true,
          status: 200,
          blob: async () => new win.Blob([new Uint8Array([137, 80, 78, 71])], { type: 'image/png' }),
          json: async () => ({}),
        };
      }
      if (u.startsWith('/api/vault/record') && method === 'POST') {
        return ok({ record: { id: 'rec_new_1', kind: 'identity_doc', label: '本人 · 证件' } });
      }
      if (u.startsWith('/api/vault/attachment/att_id_1') && method === 'PATCH') {
        return ok({ attachment: { id: 'att_id_1', slot: 'id_back', label: '身份证国徽面' } });
      }
      if (u.startsWith('/api/vault/autofill/')) {
        return ok({ basic_fields: {}, documents: [], tier_policy: {} });
      }
      if (u.startsWith('/api/vault/status')) {
        if (!win.__vaultUnlocked) {
          return ok({
            initialized: true,
            unlocked: false,
            pending_requests: [],
            pending_requests_count: 0,
            extension_pairing: { paired: false, pending: [] },
          });
        }
        return ok({
          initialized: true,
          unlocked: true,
          owner_session_valid: true,
          subjects: [{ subject_id: 'self' }],
          blind_settings: { blind_approval_mode: 'natural_language' },
          extension_pairing: { paired: false, pending: [] },
          pending_requests: [
            {
              id: 'vreq_img_1',
              mode: 'scoped_file',
              agent_name: 'kyc-agent',
              purpose: 'Upload ID front for verification',
              requested_fields: [],
              file_ttl_seconds: 90,
              watermark: true,
              watermark_text: 'VERIFY ONLY',
              attachment_summaries: [
                {
                  attachment_id: 'att_id_1',
                  record_id: 'rec_id_1',
                  record_title: '本人身份证',
                  slot: 'id_front',
                  slot_label: '身份证人像面',
                  label: '身份证人像面',
                  filename: 'front.png',
                  mime_type: 'image/png',
                  byte_size: 8192,
                },
              ],
            },
          ],
          pending_requests_count: 1,
          records: [
            {
              id: 'rec_id_1',
              kind: 'identity_doc',
              subject_id: 'self',
              label: '本人身份证',
              field_catalog: [],
              attachments: [
                {
                  id: 'att_id_1',
                  attachment_id: 'att_id_1',
                  slot: 'id_front',
                  slot_label: '身份证人像面',
                  label: '身份证人像面',
                  filename: 'front.png',
                  mime_type: 'image/png',
                  width: 800,
                  height: 500,
                  byte_size: 8192,
                  access_tier: 'approval_required',
                },
              ],
            },
          ],
        });
      }
      return ok({});
    };
  },
});

(async () => {
  const w = dom.window;
  const doc = w.document;
  const tick = (ms = 100) => new Promise((r) => setTimeout(r, ms));
  await tick(260);

  const tab = doc.getElementById('tab-vault');
  // 1. Thumbnail grid hydrated via fetch -> Blob -> createObjectURL
  const thumbImg = tab.querySelector('.vault-att-thumb-img[data-v-thumb-id="att_id_1"]');
  const thumbSrc = thumbImg ? thumbImg.getAttribute('src') || '' : '';
  const pendingReqText = tab.querySelector('.vault-req-att-list')?.textContent || '';

  // 2. Open add form -> switch to identity_doc -> verify quick-slot pills & dropzone
  tab.querySelector('[data-v-action="toggle-form"]')?.click();
  await tick(40);
  const kindSel = doc.getElementById('vFormKind');
  kindSel.value = 'identity_doc';
  kindSel.dispatchEvent(new w.Event('change', { bubbles: true }));
  await tick(40);

  const slotLabels = Array.from(doc.querySelectorAll('#vaultFormSlotPills .vault-slot-pill')).map(b => b.textContent.trim());
  const dropzone = doc.getElementById('vaultFormDropzone');
  const fileInput = doc.getElementById('vaultFormFileInput');
  const hasDropzone = Boolean(dropzone);
  const inputOutsideDropzone = Boolean(dropzone && fileInput && !dropzone.contains(fileInput));
  let fileInputClicks = 0;
  if (fileInput) {
    fileInput.addEventListener('click', () => { fileInputClicks += 1; });
  }
  if (dropzone) dropzone.click();

  const replaceInput = tab.querySelector('input[data-v-replace-att="att_id_1"]');
  const replaceTierAttr = replaceInput ? replaceInput.dataset.vReplaceTier : '';

  // Enqueue a synthetic image file into the form dropzone
  const synthFile = new w.File([new Uint8Array([137, 80, 78, 71])], 'id_front.png', { type: 'image/png' });
  w._enqueueVaultFormFiles([synthFile], 'id_front');
  await tick(30);
  const pendingCountInForm = doc.querySelectorAll('#vaultFormPendingList .vault-pending-item').length;
  const createdBeforeLock = w.__createdUrls.slice();

  // 3. Lock vault -> MUST revoke ALL ObjectURLs and remove thumbnail grid DOM!
  tab.querySelector('[data-v-action="vault-lock"]')?.click();
  await tick(120);

  const revokedAfterLock = w.__revokedUrls.slice();
  const allRevoked = createdBeforeLock.length >= 2 && createdBeforeLock.every(u => revokedAfterLock.includes(u));
  const remainingThumbsAfterLock = tab.querySelectorAll('.vault-att-thumb-img').length;

  console.log(JSON.stringify({
    errs: w.__errs,
    thumbSrc,
    pendingReqHasSlot: pendingReqText.includes('身份证人像面'),
    pendingReqHasTtl: pendingReqText.includes('90 秒后自动擦除'),
    pendingReqHasWatermark: pendingReqText.includes('含动态水印'),
    slotLabels,
    hasDropzone,
    inputOutsideDropzone,
    fileInputClicks,
    replaceTierAttr,
    pendingCountInForm,
    createdCount: createdBeforeLock.length,
    revokedCount: revokedAfterLock.length,
    allRevoked,
    remainingThumbsAfterLock,
  }));
  process.exit(0);
})().catch((e) => { console.error(e); process.exit(1); });
"""

    env = dict(os.environ)
    env["NODE_PATH"] = str(jsdom_dir)
    proc = subprocess.run(
        [node_bin, "-e", script, str(payload_path)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30.0,
    )
    assert proc.returncode == 0, f"JSDOM failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    out = json.loads([ln for ln in proc.stdout.strip().splitlines() if ln.strip()][-1])
    assert out["errs"] == [], f"Unexpected JSDOM errors: {out['errs']}"
    assert out["thumbSrc"].startswith("blob:")
    assert out["pendingReqHasSlot"] is True
    assert out["pendingReqHasTtl"] is True
    assert out["pendingReqHasWatermark"] is True
    assert any("身份证人像面" in s for s in out["slotLabels"])
    assert any("身份证国徽面" in s for s in out["slotLabels"])
    assert out["hasDropzone"] is True
    assert out["inputOutsideDropzone"] is True
    assert out["fileInputClicks"] == 1, f"Expected single click on file input, got {out['fileInputClicks']}"
    assert out["replaceTierAttr"] == "approval_required"
    assert out["pendingCountInForm"] == 1
    assert out["allRevoked"] is True, f"Expected all ObjectURLs revoked on lock: {out}"
    assert out["remainingThumbsAfterLock"] == 0


def test_hub_mcp_vault_request_forwards_attachment_params_and_heic_preview(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hub_dir = tmp_path / "hub_mcp_heic"
    hub = HubStore(hub_dir)
    captured_calls: list[dict] = []

    def _fake_execute_vault_request(**kwargs):
        captured_calls.append(dict(kwargs))
        return {"ok": True, "forwarded": kwargs}

    monkeypatch.setattr("context_vault.mcp_server.execute_vault_request", _fake_execute_vault_request)

    for profile in ("compact", "full"):
        srv = build_mcp_server(hub, profile=profile)

        async def _invoke(server=srv):
            _, out = await server.call_tool(
                "vault_request",
                {
                    "action": "request_attachment",
                    "purpose": "Upload passport bio photo",
                    "attachment_ids": ["vatt_demo_1"],
                    "slots": ["passport_bio"],
                    "delivery_mode": "scoped_file",
                    "ttl_seconds": 120,
                    "watermark": True,
                    "watermark_text": "KYC ONLY",
                    "file_fields": {"doc": "vatt_demo_1"},
                    "wait_seconds": 0,
                },
            )
            return out

        res = asyncio.run(_invoke())
        assert res["ok"] is True

    assert len(captured_calls) == 2
    for call in captured_calls:
        assert call["action"] == "request_attachment"
        assert call["attachment_ids"] == ["vatt_demo_1"]
        assert call["slots"] == ["passport_bio"]
        assert call["delivery_mode"] == "scoped_file"
        assert call["ttl_seconds"] == 120
        assert call["watermark"] is True
        assert call["watermark_text"] == "KYC ONLY"
        assert call["file_fields"] == {"doc": "vatt_demo_1"}

    # HEIC preview transcoding via Workbench GET ?preview=1 (both transcode success & graceful fallback)
    app = create_workbench_app(hub_dir)
    client = TestClient(app)
    pw = "heic-preview-pass-2026"
    assert client.post("/api/vault/init", json={"passphrase": pw}).status_code == 200
    rec_id = client.post(
        "/api/vault/record",
        json={"kind": "identity_doc", "subject_id": "self", "label": "HEIC Doc", "payload": {}},
    ).json()["record"]["id"]
    heic_bytes = _make_synthetic_heic(1200, 900)
    att = client.post(
        f"/api/vault/record/{rec_id}/attach",
        files={"file": ("passport.heic", heic_bytes, "image/heic")},
        data={"slot": "passport_bio", "label": "护照资料页"},
    ).json()["attachment"]
    assert att["mime_type"] == "image/heic"
    assert att["width"] == 1200 and att["height"] == 900

    fake_jpeg = _make_synthetic_jpeg(300, 200)
    monkeypatch.setattr(
        "context_eval.workbench_channels_vault.render_preview_bytes",
        lambda raw, mime: (fake_jpeg, "image/jpeg"),
    )
    r_heic_prev = client.get(f"/api/vault/attachment/{att['id']}", params={"preview": "1"})
    assert r_heic_prev.status_code == 200
    assert r_heic_prev.headers["content-type"] == "image/jpeg"
    assert "inline" in r_heic_prev.headers["content-disposition"].lower()
    assert r_heic_prev.headers["x-content-type-options"] == "nosniff"
    assert "no-store" in r_heic_prev.headers["cache-control"]
    assert r_heic_prev.content == fake_jpeg

    # Original encrypted download remains original HEIC untouched
    r_heic_orig = client.get(f"/api/vault/attachment/{att['id']}")
    assert r_heic_orig.status_code == 200
    assert r_heic_orig.content == heic_bytes

    # If HEIC transcode fails, preview degrades safely to attachment download (never 500!)
    def _fail_transcode(_raw, _mime):
        raise RuntimeError("sips unavailable")

    monkeypatch.setattr("context_eval.workbench_channels_vault.render_preview_bytes", _fail_transcode)
    r_heic_fallback = client.get(f"/api/vault/attachment/{att['id']}", params={"preview": "1"})
    assert r_heic_fallback.status_code == 200
    assert "attachment" in r_heic_fallback.headers["content-disposition"].lower()
    assert r_heic_fallback.headers["content-type"] == "application/octet-stream"
    assert r_heic_fallback.headers["x-content-type-options"] == "nosniff"


# ---------------------------------------------------------------------------
# 9. Security Audit Regression Tests (CRITICAL / HIGH / MEDIUM / LOW)
# ---------------------------------------------------------------------------


def _make_synthetic_png_bomb_header(width: int, height: int) -> bytes:
    """Build a tiny synthetic PNG whose IHDR claims huge pixel dimensions (decompression bomb stub)."""
    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\x00\x00\x00", level=1)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def test_security_workbench_attachment_endpoints_require_owner_session_auth(tmp_path: Path) -> None:
    """[CRITICAL] Unauthenticated local agent client MUST get 403 on all 4 attachment endpoints while Vault is unlocked."""
    hub_dir = tmp_path / "hub_sec_owner_auth"
    HubStore(hub_dir)
    app = create_workbench_app(hub_dir)
    owner = TestClient(app)
    agent = TestClient(app)

    pw = "sec-owner-session-2026"
    r_init = owner.post("/api/vault/init", json={"passphrase": pw})
    assert r_init.status_code == 200
    owner_token = r_init.json()["owner_token"]
    assert owner_token

    rec_id = owner.post(
        "/api/vault/record",
        json={"kind": "identity_doc", "subject_id": "self", "label": "Owner ID", "payload": {}},
    ).json()["record"]["id"]
    png = _make_synthetic_png(64, 48)
    att = owner.post(
        f"/api/vault/record/{rec_id}/attach",
        files={"file": ("front.png", png, "image/png")},
        data={"slot": "id_front", "label": "身份证人像面"},
    ).json()["attachment"]
    att_id = att["id"]

    # Separate unauthenticated client (no cookie, no token) AND forged token MUST all receive 403!
    for hdrs in ({}, {"X-Vault-Owner-Token": "forged-invalid-token"}):
        assert agent.get(f"/api/vault/attachment/{att_id}", headers=hdrs).status_code == 403
        assert agent.get(f"/api/vault/attachment/{att_id}", params={"preview": "1"}, headers=hdrs).status_code == 403
        assert agent.patch(f"/api/vault/attachment/{att_id}", json={"label": "hacked"}, headers=hdrs).status_code == 403
        assert agent.delete(f"/api/vault/attachment/{att_id}", headers=hdrs).status_code == 403
        assert (
            agent.post(
                f"/api/vault/record/{rec_id}/attach",
                files={"file": ("evil.png", png, "image/png")},
                headers=hdrs,
            ).status_code
            == 403
        )
        assert (
            agent.post(
                f"/api/vault/record/{rec_id}/attach",
                json={
                    "filename": "evil.png",
                    "mime_type": "image/png",
                    "content_b64": base64.b64encode(png).decode("ascii"),
                },
                headers=hdrs,
            ).status_code
            == 403
        )

    # Fresh client presenting the legitimate X-Vault-Owner-Token header (without cookie) succeeds
    token_client = TestClient(app)
    assert (
        token_client.get(
            f"/api/vault/attachment/{att_id}",
            headers={"X-Vault-Owner-Token": owner_token},
        ).status_code
        == 200
    )


def test_security_request_id_traversal_and_symlink_defenses(tmp_path: Path) -> None:
    """[HIGH] Block request_id traversal and symlink-following in sweep_ephemeral_deliveries, secure_wipe_tree, and scoped_file."""
    from context_vault.attachments import secure_wipe_file, secure_wipe_tree

    pw = "sec-symlink-pass-2026"
    vdir = tmp_path / "vault"
    vault = VaultStore(vdir)
    vault.init_vault(pw)
    rec = vault.put_record(
        pw,
        kind="identity_doc",
        subject_id="self",
        label="ID",
        secret_payload={"doc_type": "cn_id_card"},
    )
    png = _make_synthetic_png(48, 32)
    att = vault.add_attachment(
        pw,
        record_id=rec["id"],
        filename="front.png",
        data=png,
        mime_type="image/png",
        slot="id_front",
    )
    blob_path = vdir / "blobs" / f"{att['attachment_id']}.enc"
    blob_before = blob_path.read_bytes()

    # 1. Path traversal / bad request_ids raise ValueError and NEVER touch vault.sqlite3 or blobs/*.enc
    for bad_rid in ("", ".", "..", "foo/..", "../blobs", "vreq_ok/../..", "a/b", "a\\b"):
        with pytest.raises(ValueError):
            vault.sweep_ephemeral_deliveries(request_id=bad_rid)
    assert vault.db_path.is_file()
    assert blob_path.read_bytes() == blob_before

    # 2. secure_wipe_tree & secure_wipe_file NEVER follow symlinks into external targets
    ext_dir = tmp_path / "external_victim_dir"
    ext_dir.mkdir(parents=True)
    victim_file = ext_dir / "precious.txt"
    victim_file.write_text("DO_NOT_WIPE_ME", encoding="utf-8")

    dir_symlink = tmp_path / "symlink_to_victim_dir"
    dir_symlink.symlink_to(ext_dir)
    assert secure_wipe_tree(dir_symlink) == 0
    assert not dir_symlink.is_symlink() and not dir_symlink.exists()
    assert victim_file.is_file() and victim_file.read_text(encoding="utf-8") == "DO_NOT_WIPE_ME"

    file_symlink = tmp_path / "symlink_to_victim_file"
    file_symlink.symlink_to(victim_file)
    secure_wipe_file(file_symlink)
    assert not file_symlink.is_symlink()
    assert victim_file.is_file() and victim_file.read_text(encoding="utf-8") == "DO_NOT_WIPE_ME"

    # 3. Pre-planted symlink at ephemeral_deliveries/<request_id> -> external_dir is refused with PermissionError
    broker = VaultApprovalBroker(vault)
    req = broker.create_request(
        mode=RequestMode.SCOPED_FILE,
        attachment_ids=[att["attachment_id"]],
        purpose="Symlink escape attempt",
    )
    eph_root = vdir / "ephemeral_deliveries"
    eph_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    planted = eph_root / req["id"]
    planted.symlink_to(ext_dir)

    with pytest.raises(PermissionError, match="symlink"):
        broker.decide_request(req["id"], approve=True, passphrase=pw)
    # Zero files written into external_dir, and victim_file remains completely intact!
    assert [p.name for p in ext_dir.iterdir()] == ["precious.txt"]
    assert victim_file.read_text(encoding="utf-8") == "DO_NOT_WIPE_ME"

    # Also sweep_ephemeral_deliveries unlinks symlink without wiping external_dir
    assert vault.sweep_ephemeral_deliveries(request_id=req["id"]) == 1
    assert not planted.is_symlink()
    assert victim_file.is_file() and victim_file.read_text(encoding="utf-8") == "DO_NOT_WIPE_ME"

    # 4. Pre-planted symlink at ephemeral_deliveries root itself is refused
    if eph_root.exists():
        eph_root.rmdir()
    eph_root.symlink_to(ext_dir)
    with pytest.raises(PermissionError, match="symlink"):
        broker.decide_request(req["id"], approve=True, passphrase=pw)
    assert vault.sweep_ephemeral_deliveries() == 0
    assert not eph_root.is_symlink()
    assert victim_file.read_text(encoding="utf-8") == "DO_NOT_WIPE_ME"


def test_security_decompression_bomb_and_json_size_and_defense_in_depth(tmp_path: Path) -> None:
    """[MEDIUM + LOW] Reject decompression bombs, oversized JSON uploads, symlink blobs dir, CRLF MIME, and mid-flight lock."""
    from context_vault.http_proxy import _build_multipart_body

    # 1. [MEDIUM] Oversized PNG dimensions (20_000 x 20_000 and 6_000 x 5_000 > 25M px) rejected cleanly
    bomb_dim = _make_synthetic_png_bomb_header(20_000, 20_000)
    with pytest.raises(ValueError, match="exceed maximum allowed dimension"):
        detect_and_validate_attachment_mime(bomb_dim, declared_mime="image/png", filename="bomb.png")

    bomb_px = _make_synthetic_png_bomb_header(6_000, 5_000)
    with pytest.raises(ValueError, match="exceeds maximum allowed"):
        detect_and_validate_attachment_mime(bomb_px, declared_mime="image/png", filename="bomb_px.png")

    hub_dir = tmp_path / "hub_sec_med"
    HubStore(hub_dir)
    app = create_workbench_app(hub_dir)
    owner = TestClient(app)
    pw = "sec-med-low-pass-2026"
    assert owner.post("/api/vault/init", json={"passphrase": pw}).status_code == 200
    rec_id = owner.post(
        "/api/vault/record",
        json={"kind": "identity_doc", "subject_id": "self", "label": "Bomb Test", "payload": {}},
    ).json()["record"]["id"]

    # Workbench upload rejects decompression bomb cleanly with 400
    r_bomb = owner.post(
        f"/api/vault/record/{rec_id}/attach",
        files={"file": ("bomb.png", bomb_dim, "image/png")},
    )
    assert r_bomb.status_code == 400

    # Workbench JSON attach enforces Content-Length 29 MiB cap with HTTP 413
    r_huge = owner.post(
        f"/api/vault/record/{rec_id}/attach",
        content=b"{}",
        headers={"Content-Type": "application/json", "Content-Length": str(30 * 1024 * 1024)},
    )
    assert r_huge.status_code == 413

    # 2. [LOW #4] _build_multipart_body strips CR/LF from MIME type (prevents header injection)
    mp_body, _ct = _build_multipart_body(
        {},
        [("photo", "id.png", "image/png\r\nX-Injected: pwn", b"PNGDATA")],
    )
    assert b"X-Injected:" not in mp_body.split(b"\r\n\r\n", 1)[0].replace(b"image/pngX-Injected: pwn", b"")
    assert b"\r\nX-Injected:" not in mp_body

    # 3. [LOW #3] _atomic_write_blob refuses symlink blobs directory
    vdir_sym = tmp_path / "vault_sym_blobs"
    v_sym = VaultStore(vdir_sym)
    v_sym.init_vault(pw)
    ext_target = tmp_path / "ext_blobs_target"
    ext_target.mkdir()
    v_sym.blobs_dir.rmdir()
    v_sym.blobs_dir.symlink_to(ext_target)
    rec_s = v_sym.put_record(pw, kind="identity_doc", subject_id="self", label="S", secret_payload={})
    with pytest.raises(PermissionError, match="symlink"):
        v_sym.add_attachment(
            pw,
            record_id=rec_s["id"],
            filename="a.png",
            data=_make_synthetic_png(32, 32),
            mime_type="image/png",
        )
    assert list(ext_target.iterdir()) == []

    # 4. [LOW #2] Mid-flight vault.lock() during scoped_fields / blind_grant approval prevents RAM delivery publication
    vdir_lock = tmp_path / "vault_midflight_lock"
    v_lock = VaultStore(vdir_lock)
    v_lock.init_vault(pw)
    v_lock.put_record(
        pw,
        kind="person_profile",
        subject_id="self",
        label="Profile",
        secret_payload={"full_name": "Demo", "phones": [{"label": "mobile", "number": "13800138000"}]},
    )
    broker = VaultApprovalBroker(v_lock)
    req_f = broker.create_request(
        mode=RequestMode.SCOPED_FIELDS,
        subject_id="self",
        fields=["phones"],
        purpose="Mid-flight lock test",
    )
    orig_extract = v_lock.extract_fields_for_approval

    def _locking_extract(*args, **kwargs):
        res = orig_extract(*args, **kwargs)
        v_lock.lock()  # simulate owner locking Vault mid-flight during approval!
        return res

    v_lock.extract_fields_for_approval = _locking_extract  # type: ignore[method-assign]
    with pytest.raises(PermissionError, match="Vault was locked"):
        broker.decide_request(req_f["id"], approve=True, passphrase=pw)
    # Delivery MUST NOT be published in RAM!
    assert broker.consume_request_delivery(req_f["id"])["delivery"] is None


