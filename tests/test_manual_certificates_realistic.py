"""Comprehensive realistic manual certificate registration & verification test suite.

Covers:
- Full-file SHA-256 hashing invariants & validation
- Zero-retention certificate storage (no PDFs, images, or preview PNGs saved)
- All 16 realistic manual certificate scenarios (with varied non-demo layouts,
  ReportLab multi-layout PDFs, and real PNG/JPEG scanned image OCR).
"""
import hashlib
import io
import json
import os
import time
import uuid
from pathlib import Path

import pytest
from eth_account import Account
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.pagesizes import A4, letter
from reportlab.pdfgen import canvas

os.environ["AUTHENTRA_DEMO"] = "1"

from backend import main, uploads
from backend.core import compute_file_hash, normalize_sha256_hex
from backend.documents import analyze, extract_fields
from backend.registry import Registry
from backend.storage import connect, initialize, password_hash


_OWNER_KEY = "0x" + "11" * 32
_ISSUER_KEY = "0x" + "22" * 32
_UNAPPROVED_KEY = "0x" + "33" * 32
_OWNER_ADDR = Account.from_key(_OWNER_KEY).address
_ISSUER_ADDR = Account.from_key(_ISSUER_KEY).address
_UNAPPROVED_ADDR = Account.from_key(_UNAPPROVED_KEY).address


class StatefulMockChain:
    """In-memory EVM-compatible mock supporting chain restart & sync scenarios."""
    owner = _OWNER_ADDR
    keys = {
        _OWNER_ADDR: _OWNER_KEY,
        _ISSUER_ADDR: _ISSUER_KEY,
        _UNAPPROVED_ADDR: _UNAPPROVED_KEY,
    }
    contract = type("MockContract", (), {"address": "0xAaAaAaAaAaAaAaAaAaAaAaAaAaAaAaAaAaAaAaAa"})()

    def __init__(self):
        self.records = {}
        self.by_hash = {}
        self.approved_map = {
            _ISSUER_ADDR.lower(): True,
            _UNAPPROVED_ADDR.lower(): False,
        }
        self.offline = False

    def health(self):
        return not self.offline

    def approved(self, address):
        if self.offline:
            raise RuntimeError("RPC node unreachable")
        return self.approved_map.get((address or "").lower(), False)

    def lookup(self, reference):
        if self.offline:
            raise RuntimeError("RPC node unreachable")
        return self.records.get(reference.strip().upper())

    def lookup_by_hash(self, file_hash):
        if self.offline:
            raise RuntimeError("RPC node unreachable")
        canonical = normalize_sha256_hex(file_hash, allow_zero=False)
        return self.by_hash.get(canonical)

    def get_network_info(self):
        return {
            "chain_id": 1337,
            "network_name": "Local development · chain 1337",
            "contract_address": self.contract.address,
            "explorer_template": None,
        }

    def get_explorer_url(self, tx_hash):
        return None

    def register_and_verify(self, reference, file_hash, issuer):
        if self.offline:
            raise RuntimeError("RPC node unreachable")
        if not self.approved(issuer):
            raise ValueError("Blockchain transaction reverted: Approved issuer only")
        ref_key = reference.strip().upper()
        canonical = normalize_sha256_hex(file_hash, allow_zero=False)
        if ref_key in self.records:
            existing = self.records[ref_key]
            if existing["file_hash"] == canonical and existing["issuer"].lower() == issuer.lower() and not existing["revoked"]:
                return {
                    "transaction_hash": None,
                    "gas_used": 0,
                    "fee_wei": "0",
                    "block_number": None,
                    "registered_at": existing["registered_at"],
                    "contract_address": self.contract.address,
                    "network": "1337",
                    "on_chain_verified": True,
                    "idempotent": True,
                }
            raise ValueError("This certificate ID already exists on the blockchain with different parameters.")
        if canonical in self.by_hash:
            raise ValueError("This file hash is already registered on the blockchain under another certificate ID.")
        tx_hash = "0x" + hashlib.sha256(f"{ref_key}:{canonical}".encode()).hexdigest()
        rec = {
            "file_hash": canonical,
            "issuer": issuer,
            "registered_at": 1750000000,
            "revoked": False,
            "reference": ref_key,
        }
        self.records[ref_key] = rec
        self.by_hash[canonical] = rec
        return {
            "transaction_hash": tx_hash,
            "gas_used": 45000,
            "fee_wei": "90000000000",
            "block_number": 12,
            "registered_at": 1750000000,
            "contract_address": self.contract.address,
            "network": "1337",
            "on_chain_verified": True,
            "idempotent": False,
        }

    def revoke(self, reference, actor):
        if self.offline:
            raise RuntimeError("RPC node unreachable")
        ref_key = reference.strip().upper()
        rec = self.records.get(ref_key)
        if not rec:
            raise ValueError("Record missing")
        rec["revoked"] = True
        return {"transaction_hash": "0x" + "ab" * 32, "gas_used": 25000, "fee_wei": "50000", "block_number": 13}

    def restart_fresh_chain(self, new_contract_address="0xBbBbBbBbBbBbBbBbBbBbBbBbBbBbBbBbBbBbBbBb"):
        self.records.clear()
        self.by_hash.clear()
        self.contract = type("MockContract", (), {"address": new_contract_address})()


def make_custom_pdf(
    *,
    institution="Pacific Coast Institute of Engineering",
    recipient="Priya Nair",
    course="Applied Machine Learning",
    reference="PCIE-2026-4410",
    issue_date="2026-04-18",
    grade="Pass",
    layout="standard",
    footer_note="",
    pages=1,
):
    buf = io.BytesIO()
    size = A4 if layout == "resaved" else letter
    c = canvas.Canvas(buf, pagesize=size)
    c.setTitle(f"Credential-{uuid.uuid4().hex[:8]}")
    if layout == "standard":
        c.drawString(60, 740, institution)
        c.drawString(60, 705, "CERTIFICATE OF COMPLETION")
        c.drawString(60, 665, f"This is to certify that {recipient}")
        c.drawString(60, 635, f"for successfully completing the course in {course}")
        c.drawString(60, 605, f"Grade: {grade}")
        c.drawString(60, 575, f"Date of Issue: {issue_date}")
        if reference:
            c.drawString(60, 545, f"Certificate ID: {reference}")
    elif layout == "resaved":
        # Different page size, formatting, and written date format representing re-saved / re-exported PDF
        c.drawString(72, 770, f"Institution: {institution}")
        c.drawString(72, 725, f"Recipient Name: {recipient}")
        c.drawString(72, 690, f"Qualification: {course}")
        c.drawString(72, 655, f"Classification: {grade}")
        c.drawString(72, 620, f"Issued on: {issue_date}")
        if reference:
            c.drawString(72, 585, f"Credential Number: {reference}")
    elif layout == "no_id":
        c.drawString(60, 740, f"Institution: {institution}")
        c.drawString(60, 700, f"Recipient: {recipient}")
        c.drawString(60, 665, f"Course: {course}")
        c.drawString(60, 630, f"Issue Date: {issue_date}")
        if grade:
            c.drawString(60, 595, f"Grade: {grade}")
    if footer_note:
        c.drawString(60, 120, footer_note)
    c.showPage()
    for p in range(1, pages):
        c.drawString(60, 700, f"Transcript Addendum Page {p + 1}")
        c.showPage()
    c.save()
    return buf.getvalue()


def make_scanned_png(
    *,
    institution="Pacific Coast Institute of Engineering",
    recipient="Kiran Deshmukh",
    course="Embedded Systems Design",
    reference="PCIE-SCAN-8821",
    issue_date="2026-05-10",
    grade="Distinction",
):
    img = Image.new("RGB", (1400, 900), color=(252, 252, 248))
    draw = ImageDraw.Draw(img)
    try:
        font_lg = ImageFont.truetype("arial.ttf", 36)
        font_md = ImageFont.truetype("arial.ttf", 28)
    except Exception:
        font_lg = ImageFont.load_default()
        font_md = ImageFont.load_default()
    draw.rectangle([30, 30, 1370, 870], outline=(30, 60, 90), width=4)
    draw.text((80, 90), f"Institution: {institution}", fill=(20, 40, 80), font=font_lg)
    draw.text((80, 180), "Certificate of Achievement", fill=(20, 20, 20), font=font_lg)
    draw.text((80, 290), f"Recipient: {recipient}", fill=(10, 10, 10), font=font_md)
    draw.text((80, 360), f"Course: {course}", fill=(10, 10, 10), font=font_md)
    draw.text((80, 430), f"Grade: {grade}", fill=(10, 10, 10), font=font_md)
    draw.text((80, 500), f"Issue Date: {issue_date}", fill=(10, 10, 10), font=font_md)
    if reference:
        draw.text((80, 570), f"Certificate ID: {reference}", fill=(10, 10, 10), font=font_md)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def env(tmp_path, monkeypatch):
    db_path = str(tmp_path / "manual_realistic.db")
    monkeypatch.setenv("AUTHENTRA_DB", db_path)
    chain = StatefulMockChain()
    monkeypatch.setattr(main, "Registry", lambda: chain)
    monkeypatch.setattr(main, "registry", lambda: chain)
    monkeypatch.setattr(uploads, "Registry", lambda: chain)
    main.LOGIN_ATTEMPTS.clear()
    initialize()

    with connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users(id, email, name, password, role, wallet, approval_status, email_verified) VALUES(1, 'verifier@authentra.demo', 'Verifier User', ?, 'USER', NULL, 'APPROVED', 1)",
            (password_hash("AuthenTra-demo-2026!"),),
        )
        conn.execute(
            "INSERT OR IGNORE INTO users(id, email, name, password, role, wallet, approval_status, email_verified) VALUES(2, 'issuer@authentra.demo', 'Pacific Coast Institute of Engineering', ?, 'INSTITUTION_ADMIN', ?, 'APPROVED', 1)",
            (password_hash("AuthenTra-demo-2026!"), _ISSUER_ADDR),
        )
        conn.execute(
            "INSERT OR IGNORE INTO users(id, email, name, password, role, wallet, approval_status, email_verified) VALUES(3, 'unapproved@authentra.demo', 'Unapproved Academy', ?, 'INSTITUTION_ADMIN', ?, 'APPROVED', 1)",
            (password_hash("AuthenTra-demo-2026!"), _UNAPPROVED_ADDR),
        )
        conn.execute(
            "INSERT OR IGNORE INTO users(id, email, name, password, role, wallet, approval_status, email_verified) VALUES(4, 'owner@authentra.demo', 'Platform Admin', ?, 'SYSTEM_ADMIN', ?, 'APPROVED', 1)",
            (password_hash("AuthenTra-demo-2026!"), _OWNER_ADDR),
        )

    with TestClient(main.app) as client:
        yield client, chain, db_path


def login(client, email, account_type):
    r = client.post("/api/auth/login", json={"email": email, "password": "AuthenTra-demo-2026!", "account_type": account_type})
    assert r.status_code == 200, r.text


def wait_batch(client, job_id, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        res = client.get(f"/api/uploads/{job_id}")
        assert res.status_code == 200, res.text
        data = res.json()
        if data["state"] == "completed" or any(i["status"] == "AWAITING_REVIEW" for i in data["items"]):
            if data["summary"]["pending"] == 0 or any(i["status"] == "AWAITING_REVIEW" for i in data["items"]):
                return data
        time.sleep(0.05)
    raise TimeoutError(f"Batch {job_id} timed out")


# ==============================================================================
# HASHING & ZERO-RETENTION INVARIANTS
# ==============================================================================

def test_hashing_determinism_single_byte_sensitivity_and_validation():
    payload = make_custom_pdf(reference="HASH-INV-01", recipient="Ada Lovelace")
    h1 = compute_file_hash(payload)
    h2 = compute_file_hash(payload)
    assert h1 == h2 == hashlib.sha256(payload).hexdigest().lower()
    assert len(h1) == 64

    # Single-byte modification changes digest completely
    mutated = bytearray(payload)
    mutated[-5] ^= 0x01
    h_mut = compute_file_hash(bytes(mutated))
    assert h_mut != h1

    # Hash format validation rejects malformed hashes before blockchain interaction
    assert normalize_sha256_hex("0x" + h1.upper()) == h1
    for bad in ("", "abc", "z" * 64, "0" * 64, "1234"):
        with pytest.raises(ValueError):
            normalize_sha256_hex(bad, allow_zero=False)


def test_zero_retention_no_pdf_or_preview_png_persisted(env):
    client, chain, _ = env
    login(client, "issuer@authentra.demo", "institution")

    ref = f"PCIE-NORET-{uuid.uuid4().hex[:6].upper()}"
    pdf_bytes = make_custom_pdf(reference=ref, recipient="Zero Retention Student")
    res = client.post("/api/certificates", files={"file": ("cert.pdf", pdf_bytes, "application/pdf")}, data={"reference": ref})
    assert res.status_code == 201, res.text

    # Confirm no preview PNG was written to assets/ or reference_assets table
    assert not (Path(main.ROOT) / "assets" / f"{ref}.png").exists()
    with connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM reference_assets WHERE reference=?", (ref,)).fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM upload_items WHERE data IS NOT NULL").fetchone()[0] == 0


# ==============================================================================
# 16 REALISTIC MANUAL CERTIFICATE SCENARIOS
# ==============================================================================

def test_01_and_02_manual_registration_and_exact_verification(env):
    client, chain, _ = env
    login(client, "issuer@authentra.demo", "institution")

    ref = "PCIE-2026-4410"
    pdf_bytes = make_custom_pdf(reference=ref, recipient="Priya Nair", course="Applied Machine Learning", grade="Distinction")
    expected_hash = compute_file_hash(pdf_bytes)

    # TEST 1: Institution manually registers PDF with manually entered ID via batch workflow
    up = client.post(
        "/api/uploads",
        files=[("files", ("manual_cert.pdf", pdf_bytes, "application/pdf"))],
        data={"mode": "register", "references": json.dumps([ref])},
    )
    assert up.status_code == 202
    batch = wait_batch(client, up.json()["id"])
    item = batch["items"][0]
    assert item["status"] == "REGISTERED_ON_BLOCKCHAIN"
    res = item["result"]
    assert res["reference"] == ref
    assert res["file_hash"] == expected_hash
    assert res["institution_name"] == "Pacific Coast Institute of Engineering"
    assert res["registration_status"] == "REGISTERED_ON_BLOCKCHAIN"
    assert res["transaction_hash"].startswith("0x")
    assert res["network"] == "1337"
    assert res["contract_address"] == chain.contract.address
    assert res["registered_at"] is not None

    # TEST 2: User uploads the exact same PDF -> VERIFIED
    login(client, "verifier@authentra.demo", "user")
    v = client.post("/api/verify", files={"file": ("verify.pdf", pdf_bytes, "application/pdf")}, data={"reference": ""})
    assert v.status_code == 200
    vd = v.json()
    assert vd["verification_status"] == "VERIFIED"
    assert vd["hash_matches"] is True
    assert vd["reference"] == ref


def test_03_resaved_pdf_same_content_produces_mismatch_not_tampered(env):
    client, chain, _ = env
    login(client, "issuer@authentra.demo", "institution")

    ref = "PCIE-RESAVE-101"
    orig_pdf = make_custom_pdf(
        reference=ref,
        recipient="Arjun Mehta",
        course="Cloud Security",
        issue_date="2026-02-14",
        grade="Merit",
        layout="standard",
    )
    assert client.post("/api/certificates", files={"file": ("orig.pdf", orig_pdf)}, data={"reference": ref}).status_code == 201

    # Re-saved PDF: different page size, written date format, footer re-export note, same content
    resaved_pdf = make_custom_pdf(
        reference=ref,
        recipient="Arjun Mehta",
        course="Cloud Security",
        issue_date="14 February 2026",
        grade="Merit",
        layout="resaved",
        footer_note="Exported via Print to PDF",
    )
    assert compute_file_hash(orig_pdf) != compute_file_hash(resaved_pdf)

    login(client, "verifier@authentra.demo", "user")
    v = client.post("/api/verify", files={"file": ("resaved.pdf", resaved_pdf)}, data={"reference": ""})
    assert v.status_code == 200
    vd = v.json()
    assert vd["verification_status"] == "POSSIBLE_TAMPERING_OR_FILE_MISMATCH"
    assert vd["hash_matches"] is False
    assert vd["field_analysis"]["status"] == "ALL_MATCHED"
    assert len(vd["modified_fields"]) == 0


def test_04_05_06_tampered_name_date_and_grade(env):
    client, chain, _ = env
    login(client, "issuer@authentra.demo", "institution")

    ref = "PCIE-TAMP-202"
    orig_pdf = make_custom_pdf(
        reference=ref,
        recipient="Sonia Verma",
        course="Data Engineering",
        issue_date="2026-01-20",
        grade="Pass",
    )
    assert client.post("/api/certificates", files={"file": ("orig.pdf", orig_pdf)}, data={"reference": ref}).status_code == 201

    login(client, "verifier@authentra.demo", "user")

    # TEST 4: Modified recipient name
    t_name = make_custom_pdf(reference=ref, recipient="Vikram Rao", course="Data Engineering", issue_date="2026-01-20", grade="Pass")
    r4 = client.post("/api/verify", files={"file": ("t_name.pdf", t_name)}, data={"reference": ""}).json()
    assert r4["verification_status"] == "TAMPERING_DETECTED"
    assert any(m["field"] == "recipient_name" for m in r4["modified_fields"])

    # TEST 5: Modified issue date
    t_date = make_custom_pdf(reference=ref, recipient="Sonia Verma", course="Data Engineering", issue_date="2026-09-15", grade="Pass")
    r5 = client.post("/api/verify", files={"file": ("t_date.pdf", t_date)}, data={"reference": ""}).json()
    assert r5["verification_status"] == "TAMPERING_DETECTED"
    assert any(m["field"] == "issue_date" for m in r5["modified_fields"])

    # TEST 6: Modified grade (Pass -> First Class Honours)
    t_grade = make_custom_pdf(reference=ref, recipient="Sonia Verma", course="Data Engineering", issue_date="2026-01-20", grade="First Class Honours")
    r6 = client.post("/api/verify", files={"file": ("t_grade.pdf", t_grade)}, data={"reference": ""}).json()
    assert r6["verification_status"] == "TAMPERING_DETECTED"
    assert any(m["field"] == "grade" for m in r6["modified_fields"])


def test_07_unrelated_certificate_even_same_course_and_institution_is_not_registered(env):
    client, chain, _ = env
    login(client, "issuer@authentra.demo", "institution")

    reg_pdf = make_custom_pdf(
        reference="PCIE-REG-301",
        recipient="Neha Kulkarni",
        course="Blockchain Systems",
        issue_date="2026-03-01",
        grade="Merit",
    )
    assert client.post("/api/certificates", files={"file": ("reg.pdf", reg_pdf)}, data={"reference": "PCIE-REG-301"}).status_code == 201

    # Completely unrelated student from the same institution, course, and date with a different ID
    unreg_pdf = make_custom_pdf(
        reference="PCIE-UNREG-999",
        recipient="Rahul Sharma",
        course="Blockchain Systems",
        issue_date="2026-03-01",
        grade="Merit",
    )
    login(client, "verifier@authentra.demo", "user")
    res = client.post("/api/verify", files={"file": ("unreg.pdf", unreg_pdf)}, data={"reference": ""}).json()
    assert res["verification_status"] == "NOT_REGISTERED"


def test_08_scanned_image_based_certificate_ocr_registration_and_verification(env):
    client, chain, _ = env
    login(client, "issuer@authentra.demo", "institution")

    png_bytes = make_scanned_png(
        reference="PCIE-SCAN-8821",
        recipient="Kiran Deshmukh",
        course="Embedded Systems Design",
        issue_date="2026-05-10",
        grade="Distinction",
    )
    reg_res = client.post("/api/certificates", files={"file": ("scan.png", png_bytes, "image/png")}, data={"reference": "PCIE-SCAN-8821"})
    assert reg_res.status_code == 201, reg_res.text
    reg_data = reg_res.json()
    assert reg_data["file_hash"] == compute_file_hash(png_bytes)
    assert reg_data["extraction_method"] == "Tesseract OCR"

    login(client, "verifier@authentra.demo", "user")
    v_exact = client.post("/api/verify", files={"file": ("scan.png", png_bytes, "image/png")}, data={"reference": ""}).json()
    assert v_exact["verification_status"] == "VERIFIED"

    # Tampered scan image with modified name
    tampered_png = make_scanned_png(
        reference="PCIE-SCAN-8821",
        recipient="Fraudulent Person",
        course="Embedded Systems Design",
        issue_date="2026-05-10",
        grade="Distinction",
    )
    v_tamp = client.post("/api/verify", files={"file": ("scan_tampered.png", tampered_png, "image/png")}, data={"reference": ""}).json()
    assert v_tamp["verification_status"] == "TAMPERING_DETECTED"


def test_09_manual_id_differs_from_extracted_id_requests_confirmation(env):
    client, chain, _ = env
    login(client, "issuer@authentra.demo", "institution")

    pdf_bytes = make_custom_pdf(reference="PCIE-DOC-500", recipient="Maya Lin", course="Robotics")

    # 1. Batch registration workflow puts conflicting IDs into AWAITING_REVIEW
    up = client.post(
        "/api/uploads",
        files=[("files", ("conflict.pdf", pdf_bytes, "application/pdf"))],
        data={"mode": "register", "references": json.dumps(["PCIE-MANUAL-999"])},
    )
    assert up.status_code == 202
    batch = wait_batch(client, up.json()["id"])
    item = batch["items"][0]
    assert item["status"] == "AWAITING_REVIEW"
    assert item["result"]["conflict"] is True
    assert item["result"]["supplied_reference"] == "PCIE-MANUAL-999"
    assert item["result"]["extracted_reference"] == "PCIE-DOC-500"
    assert chain.lookup("PCIE-MANUAL-999") is None
    assert chain.lookup("PCIE-DOC-500") is None

    # Confirming via review endpoint completes registration with chosen reference
    rev = client.post(
        f"/api/uploads/{batch['id']}/items/{item['id']}/review",
        json={"action": "approve", "reference": "PCIE-DOC-500", "name": "Maya Lin", "course": "Robotics"},
    )
    assert rev.status_code == 200
    done = wait_batch(client, batch["id"])
    assert done["items"][0]["status"] == "REGISTERED_ON_BLOCKCHAIN"
    assert done["items"][0]["reference"] == "PCIE-DOC-500"

    # 2. Direct /api/certificates rejects unconfirmed conflict with 409
    pdf2 = make_custom_pdf(reference="PCIE-DOC-501", recipient="Leo Vance", course="AI")
    r_conf = client.post("/api/certificates", files={"file": ("c2.pdf", pdf2)}, data={"reference": "PCIE-DIFF-501"})
    assert r_conf.status_code == 409
    assert "conflict" in r_conf.json()["detail"].lower()


def test_10_duplicate_certificate_and_file_handling(env):
    client, chain, _ = env
    login(client, "issuer@authentra.demo", "institution")

    pdf_bytes = make_custom_pdf(reference="PCIE-DUP-600", recipient="Omar Farooq")
    r1 = client.post("/api/certificates", files={"file": ("d.pdf", pdf_bytes)}, data={"reference": "PCIE-DUP-600"})
    assert r1.status_code == 201

    # Same ID + same bytes -> idempotent
    r2 = client.post("/api/certificates", files={"file": ("d.pdf", pdf_bytes)}, data={"reference": "PCIE-DUP-600"})
    assert r2.status_code == 201
    assert r2.json()["idempotent"] is True

    # Same bytes under different ID -> 409 rejected
    r3 = client.post("/api/certificates", files={"file": ("d.pdf", pdf_bytes)}, data={"reference": "PCIE-DUP-601", "confirm_reference": "true"})
    assert r3.status_code == 409

    # Different bytes under same ID -> 409 rejected
    diff_pdf = make_custom_pdf(reference="PCIE-DUP-600", recipient="Someone Else")
    r4 = client.post("/api/certificates", files={"file": ("d2.pdf", diff_pdf)}, data={"reference": "PCIE-DUP-600"})
    assert r4.status_code == 409


def test_11_unapproved_institution_on_chain_rejected(env):
    client, chain, _ = env
    login(client, "unapproved@authentra.demo", "institution")

    pdf_bytes = make_custom_pdf(reference="PCIE-UNAPP-700")
    r = client.post("/api/certificates", files={"file": ("u.pdf", pdf_bytes)}, data={"reference": "PCIE-UNAPP-700"})
    assert r.status_code == 403
    assert "approved" in r.json()["detail"].lower()
    assert chain.lookup("PCIE-UNAPP-700") is None


def test_12_blockchain_unavailable_during_registration_safe_failure(env):
    client, chain, _ = env
    login(client, "issuer@authentra.demo", "institution")

    chain.offline = True
    pdf_bytes = make_custom_pdf(reference="PCIE-OFFLINE-800")
    r = client.post("/api/certificates", files={"file": ("o.pdf", pdf_bytes)}, data={"reference": "PCIE-OFFLINE-800"})
    assert r.status_code == 503
    with connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM registrations WHERE reference='PCIE-OFFLINE-800'").fetchone()[0] == 0


def test_13_revoked_certificate_returns_revoked(env):
    client, chain, _ = env
    login(client, "issuer@authentra.demo", "institution")

    ref = "PCIE-REV-900"
    pdf_bytes = make_custom_pdf(reference=ref, recipient="Tara Singh")
    assert client.post("/api/certificates", files={"file": ("r.pdf", pdf_bytes)}, data={"reference": ref}).status_code == 201
    assert client.post(f"/api/certificates/{ref}/revoke").status_code == 200

    login(client, "verifier@authentra.demo", "user")
    v = client.post("/api/verify", files={"file": ("r.pdf", pdf_bytes)}, data={"reference": ""}).json()
    assert v["verification_status"] == "REVOKED"


def test_14_similar_recipient_names_unique_vs_manual_review_required(env):
    client, chain, _ = env
    login(client, "issuer@authentra.demo", "institution")

    # Register two certificates with identical recipient names in same course/date
    p1 = make_custom_pdf(reference="PCIE-SIM-001", recipient="Elena Rostova", course="Quantum Mechanics", issue_date="2026-04-01")
    p2 = make_custom_pdf(reference="PCIE-SIM-002", recipient="Elena Rostova", course="Quantum Mechanics", issue_date="2026-04-01")
    assert client.post("/api/certificates", files={"file": ("p1.pdf", p1)}, data={"reference": "PCIE-SIM-001"}).status_code == 201
    assert client.post("/api/certificates", files={"file": ("p2.pdf", p2)}, data={"reference": "PCIE-SIM-002"}).status_code == 201

    # Distinctly identifiable when ID is present -> uniquely matched
    login(client, "verifier@authentra.demo", "user")
    p1_reexport = make_custom_pdf(reference="PCIE-SIM-001", recipient="Elena Rostova", course="Quantum Mechanics", issue_date="2026-04-01", layout="resaved")
    v_unique = client.post("/api/verify", files={"file": ("u.pdf", p1_reexport)}, data={"reference": ""}).json()
    assert v_unique["verification_status"] == "POSSIBLE_TAMPERING_OR_FILE_MISMATCH"
    assert v_unique["reference"] == "PCIE-SIM-001"

    # Without ID -> multiple candidates -> MANUAL_REVIEW_REQUIRED
    p_noid = make_custom_pdf(reference="", recipient="Elena Rostova", course="Quantum Mechanics", issue_date="2026-04-01", layout="no_id")
    v_ambig = client.post("/api/verify", files={"file": ("a.pdf", p_noid)}, data={"reference": ""}).json()
    assert v_ambig["verification_status"] == "MANUAL_REVIEW_REQUIRED"


def test_15_unreadable_or_insufficient_ocr_returns_inconclusive_not_tampering(env):
    client, chain, _ = env
    login(client, "verifier@authentra.demo", "user")

    # Blank white image with insufficient OCR text
    img = Image.new("RGB", (600, 400), color=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    v = client.post("/api/verify", files={"file": ("blank.png", buf.getvalue(), "image/png")}, data={"reference": ""}).json()
    assert v["verification_status"] == "INCONCLUSIVE"
    assert v["verification_status"] != "TAMPERING_DETECTED"


def test_16_blockchain_restart_detected_and_reconciled(env):
    client, chain, _ = env
    login(client, "issuer@authentra.demo", "institution")

    ref = "PCIE-SYNC-1000"
    pdf_bytes = make_custom_pdf(reference=ref, recipient="Devon Brooks", course="Distributed Ledgers")
    assert client.post("/api/certificates", files={"file": ("s.pdf", pdf_bytes)}, data={"reference": ref}).status_code == 201

    # Simulate Ganache restarting with a fresh empty chain
    chain.restart_fresh_chain()

    # Verification of a re-saved copy MUST NOT falsely verify or fabricate chain record from SQLite
    resaved = make_custom_pdf(reference=ref, recipient="Devon Brooks", course="Distributed Ledgers", layout="resaved")
    login(client, "verifier@authentra.demo", "user")
    v = client.post("/api/verify", files={"file": ("s_resaved.pdf", resaved)}, data={"reference": ""}).json()
    assert v["verification_status"] == "INCONCLUSIVE"
    assert v["blockchain_record_status"] == "DESYNCHRONIZED_MISSING_ON_CHAIN"

    # Admin runs /api/admin/reconcile -> detects missing_on_chain and updates DB status
    login(client, "owner@authentra.demo", "admin")
    rec = client.post("/api/admin/reconcile")
    assert rec.status_code == 200
    rec_data = rec.json()
    assert len(rec_data["missing_on_chain"]) == 1
    assert rec_data["missing_on_chain"][0]["reference"] == ref
    with connect() as conn:
        assert conn.execute("SELECT status FROM registrations WHERE reference=?", (ref,)).fetchone()["status"] == "MISSING_ON_CHAIN"

    # Re-registering the original file on the restarted chain recovers synchronization
    login(client, "issuer@authentra.demo", "institution")
    re_reg = client.post("/api/certificates", files={"file": ("s.pdf", pdf_bytes)}, data={"reference": ref})
    assert re_reg.status_code == 201
    assert chain.lookup(ref) is not None

    rec_after = main.reconcile_chain_and_db(chain)
    assert rec_after["synchronized"] == 1
    assert len(rec_after["missing_on_chain"]) == 0
