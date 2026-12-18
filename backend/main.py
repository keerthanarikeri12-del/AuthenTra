import hashlib
import io
import json
import os
import re
import secrets
import sqlite3
import time
import threading
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Literal
import jwt
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from .core import CATEGORY_ACTIONS, CATEGORY_MAP, compute_file_hash, decide, normalize_reference, normalize_sha256_hex, reference_hash
from .documents import MAX_BYTES, analyze, model_ready
from .registry import Registry, UncertainTransactionError
from .fields import FIELD_SCHEMA_VERSION, compute_metadata_commitment, canonical_metadata_dict, compare_fields, normalize_date
from .search import search_matching_certificate, has_usable_identity_info
from .visual_tampering import analyze_visual_tampering
from .transformations import analyze_transformations
from .routing import determine_review_routing, record_review_decision, get_review_history
from .report import build_report_pdf, build_batch_report_pdf
from . import uploads, domains, email_verification, auth_oauth
from .storage import ROOT, audit, connect, initialize, password_hash, password_matches, seed_demo, ROLE_USER, ROLE_INSTITUTION_ADMIN, ROLE_SYSTEM_ADMIN, canonical_role

DEMO = os.getenv("AUTHENTRA_DEMO", "0") == "1"
JWT_SECRET = os.getenv("JWT_SECRET") or (secrets.token_hex(32) if DEMO else "")
LOGIN_ATTEMPTS = {}
COOKIE = "authentra_session"
LABELS = {
    "verified": "Verified",
    "VERIFIED": "Verified",
    "possible_tampering": "File Integrity Mismatch (Content Unchanged)",
    "tampering_detected": "Tampering Detected",
    "TAMPERING_DETECTED": "Tampering Detected",
    "POSSIBLE_TAMPERING_OR_FILE_MISMATCH": "File Integrity Mismatch (Content Unchanged)",
    "not_registered": "Unregistered / Not Verified",
    "NOT_REGISTERED": "Unregistered / Not Verified",
    "manual_review_required": "Manual Review Required",
    "MANUAL_REVIEW_REQUIRED": "Manual Review Required",
    "inconclusive": "Inconclusive",
    "INCONCLUSIVE": "Inconclusive",
    "NOT_REGISTERED_OR_INCONCLUSIVE": "Not Registered or Inconclusive",
    "revoked": "Revoked",
    "REVOKED": "Revoked",
    "expired": "Expired",
    "EXPIRED": "Expired",
    "not_verified": "Issuer Not Authorized",
    "ISSUER_NOT_AUTHORIZED": "Issuer Not Authorized",
    "unable_to_authenticate": "Verification Unavailable",
    "VERIFICATION_UNAVAILABLE": "Verification Unavailable",
    "invalid_file": "Invalid File",
    "INVALID_FILE": "Invalid File",
}

@asynccontextmanager
async def lifespan(app):
    if len(JWT_SECRET) < 32:
        raise RuntimeError("Set a JWT_SECRET of at least 32 characters, or explicitly enable AUTHENTRA_DEMO=1 for local development.")
    initialize()
    if DEMO:
        seed_demo(Registry())
    with uploads.worker_guard():
        uploads.initialize_jobs()
        stop, worker = uploads.start_worker(
            lambda *args, **kwargs: process_verification(*args, **kwargs),
            lambda *args, **kwargs: register_document(*args, **kwargs)
        )
        try:
            yield
        finally:
            stop.set()
            await run_in_threadpool(worker.join)

app = FastAPI(title="AuthenTra API", version="0.1.0", lifespan=lifespan)

@app.middleware("http")
async def security_headers(request, call_next):
    # Reject oversized uploads before multipart parsing when Content-Length is available.
    try:
        if int(request.headers.get("content-length", "0")) > max(uploads.BULK_BYTES, 5 * MAX_BYTES) + 1024 * 1024:
            from fastapi.responses import JSONResponse
            return JSONResponse({"detail": "Request exceeds the configured batch size limit."}, status_code=413)
    except ValueError:
        from fastapi.responses import JSONResponse
        return JSONResponse({"detail": "Invalid content length"}, status_code=400)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["X-Frame-Options"] = "DENY"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response

def public_user(user):
    user_dict = dict(user)
    keys = ["id", "name", "email", "role", "wallet", "approval_status", "institution_reference", "verification_info", "institution_domain", "email_verified", "oauth_provider", "review_notes", "created_at"]
    result = {k: user_dict.get(k) for k in keys if k in user_dict}
    result["role"] = canonical_role(result.get("role"))
    return result

def current_user(request: Request):
    try:
        payload = jwt.decode(request.cookies.get(COOKIE, ""), JWT_SECRET, algorithms=["HS256"], issuer="authentra", options={"require": ["exp", "sub", "iss"]})
        with connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id=?", (int(payload["sub"]),)).fetchone()
        if row is None:
            raise ValueError()
        user = dict(row)
    except jwt.ExpiredSignatureError:
        raise HTTPException(401, "Your session expired. Please sign in again.")
    except Exception:
        raise HTTPException(401, "Please sign in to continue.")
    ensure_active(user)
    return user

def ensure_active(user):
    user_dict = dict(user)
    if canonical_role(user_dict.get("role")) == ROLE_INSTITUTION_ADMIN and user_dict.get("approval_status") != "APPROVED":
        messages = {
            "PENDING_APPROVAL": "Your institution is pending approval. Contact the platform administrator.",
            "REJECTED": "Your institution application was rejected.",
            "SUSPENDED": "Your institution account is suspended.",
            "REVOKED": "Your institution authorization has been revoked."
        }
        raise HTTPException(403, messages.get(user_dict.get("approval_status"), "Your institution account is not active."))

User = Annotated[dict, Depends(current_user)]

def role(user, *allowed):
    user_role = canonical_role(user["role"])
    allowed_canonical = {canonical_role(r) for r in allowed}
    if user_role not in allowed_canonical:
        raise HTTPException(403, "Your account is not authorized for this action.")

def registry():
    try:
        value = Registry()
        if not value.health():
            raise HTTPException(503, "The blockchain network is unreachable or the registry contract has no deployed bytecode. Check RPC connection and contract address.")
        return value
    except HTTPException:
        raise
    except RuntimeError as exc:
        raise HTTPException(503, str(exc))
    except Exception as exc:
        raise HTTPException(503, f"The blockchain is unavailable: {exc}")

def safe_chain_action(action):
    try:
        return action()
    except HTTPException:
        raise
    except UncertainTransactionError as exc:
        raise HTTPException(504, detail=str(exc))
    except TimeoutError as exc:
        raise HTTPException(504, detail=f"Transaction confirmation timed out: {exc}")
    except Exception as exc:
        msg = str(exc)
        if "timed out" in msg.lower() or "timeout" in msg.lower() or "uncertain" in msg.lower():
            raise HTTPException(504, detail=f"Transaction confirmation timed out: {exc}")
        if "revert" in msg.lower():
            raise HTTPException(409, "Blockchain transaction reverted.")
        raise HTTPException(409, "The blockchain did not confirm this action. Check authorization, duplicate IDs and network status before retrying.")

class Credentials(BaseModel):
    email: str = Field(max_length=200)
    password: str = Field(min_length=1, max_length=128)
    account_type: Literal["user", "institution", "admin"] | None = None

class AdminCredentials(BaseModel):
    email: str = Field(max_length=200)
    password: str = Field(min_length=1, max_length=128)

class Signup(Credentials):
    name: str = Field(min_length=2, max_length=100)

@app.post("/api/auth/login")
def login(body: Credentials, request: Request, response: Response):
    key = request.client.host if request.client else "local"
    now = time.monotonic()
    attempts = [t for t in LOGIN_ATTEMPTS.get(key, []) if now - t < 300]
    if len(attempts) >= 20:
        raise HTTPException(429, "Too many attempts. Try again in five minutes.")
    with connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE lower(email)=?", (body.email.lower().strip(),)).fetchone()
    if not row or not password_matches(body.password, row["password"]):
        LOGIN_ATTEMPTS[key] = attempts + [now]
        raise HTTPException(401, "The email or password is incorrect.")
    user = dict(row)
    user_role = canonical_role(user["role"])
    expected = {"user": ROLE_USER, "institution": ROLE_INSTITUTION_ADMIN, "admin": ROLE_SYSTEM_ADMIN}
    if body.account_type and user_role != expected.get(body.account_type):
        raise HTTPException(403, "Use the login option for your account type.")
    if user_role == ROLE_INSTITUTION_ADMIN and not user.get("email_verified", 0):
        raise HTTPException(403, "Please verify your institutional email address before signing in.")
    ensure_active(user)
    LOGIN_ATTEMPTS.pop(key, None)
    token = jwt.encode({"sub": str(user["id"]), "iss": "authentra", "exp": datetime.now(timezone.utc) + timedelta(hours=4)}, JWT_SECRET, algorithm="HS256")
    response.set_cookie(COOKIE, token, httponly=True, secure=not DEMO, samesite="strict", max_age=14400, path="/")
    return public_user(user)

@app.post("/api/auth/admin-login")
def admin_login(body: AdminCredentials, request: Request, response: Response):
    key = request.client.host if request.client else "local"
    now = time.monotonic()
    attempts = [t for t in LOGIN_ATTEMPTS.get(key, []) if now - t < 300]
    if len(attempts) >= 20:
        raise HTTPException(429, "Too many attempts. Try again in five minutes.")
    with connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE lower(email)=?", (body.email.lower().strip(),)).fetchone()
    if not row or not password_matches(body.password, row["password"]):
        LOGIN_ATTEMPTS[key] = attempts + [now]
        raise HTTPException(401, "The email or password is incorrect.")
    user = dict(row)
    user_role = canonical_role(user["role"])
    if user_role != ROLE_SYSTEM_ADMIN:
        LOGIN_ATTEMPTS[key] = attempts + [now]
        with connect() as conn:
            audit(conn, user["id"], "admin_login_rejected_not_admin", reference=user["email"], details="Unauthorized attempt to access Admin Login portal", ip_address=key)
        raise HTTPException(403, "Access denied. Only explicitly authorized administrator accounts may access this role.")
    LOGIN_ATTEMPTS.pop(key, None)
    token = jwt.encode({"sub": str(user["id"]), "iss": "authentra", "exp": datetime.now(timezone.utc) + timedelta(hours=4)}, JWT_SECRET, algorithm="HS256")
    response.set_cookie(COOKIE, token, httponly=True, secure=not DEMO, samesite="strict", max_age=14400, path="/")
    with connect() as conn:
        audit(conn, user["id"], "admin_login_success", reference=user["email"], details="System administrator signed in via Admin Login portal", ip_address=key)
    return public_user(user)

@app.post("/api/auth/signup", status_code=201)
def signup(body: Signup):
    if len(body.name.strip()) < 2 or len(body.password) < 12 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", body.email):
        raise HTTPException(422, "Enter a valid email and a password of at least 12 characters.")
    try:
        with connect() as conn:
            conn.execute("INSERT INTO users(email,name,password,role,approval_status,email_verified) VALUES(?,?,?,?,'APPROVED',1)", (body.email.lower().strip(), body.name.strip(), password_hash(body.password), ROLE_USER))
    except sqlite3.IntegrityError:
        raise HTTPException(409, "This email is already registered.")
    return {"message": "Account created. You can now sign in."}

@app.post("/api/auth/logout")
def logout(response: Response):
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}

@app.get("/api/auth/me")
def me(user: User):
    return public_user(user)

# ==================== Google & Apple OAuth ====================

@app.get("/api/auth/oauth/providers")
def oauth_providers():
    return auth_oauth.get_providers_info()

@app.get("/api/auth/oauth/{provider}/url")
def oauth_url(provider: str):
    return auth_oauth.get_authorization_url(provider)

@app.get("/api/auth/oauth/{provider}/callback")
async def oauth_callback_get(provider: str, code: str = "", state: str = "", response: Response = None):
    if not code or not state:
        raise HTTPException(400, "Missing authorization code or state parameter.")
    user_info = await auth_oauth.exchange_oauth_code(provider, code, state)
    user = auth_oauth.provision_oauth_user(user_info)
    token = jwt.encode(
        {"sub": str(user["id"]), "iss": "authentra", "exp": datetime.now(timezone.utc) + timedelta(hours=4)},
        JWT_SECRET, algorithm="HS256"
    )
    redirect = RedirectResponse(url="/", status_code=303)
    redirect.set_cookie(COOKIE, token, httponly=True, secure=not DEMO, samesite="strict", max_age=14400, path="/")
    return redirect

@app.post("/api/auth/oauth/{provider}/callback")
async def oauth_callback_post(
    provider: str,
    code: str = Form(""),
    state: str = Form(""),
    id_token: str = Form(""),
    response: Response = None
):
    if not state or (not code and not id_token):
        raise HTTPException(400, "Missing authorization code, token, or state parameter.")
    user_info = await auth_oauth.exchange_oauth_code(provider, code, state, id_token)
    user = auth_oauth.provision_oauth_user(user_info)
    token = jwt.encode(
        {"sub": str(user["id"]), "iss": "authentra", "exp": datetime.now(timezone.utc) + timedelta(hours=4)},
        JWT_SECRET, algorithm="HS256"
    )
    redirect = RedirectResponse(url="/", status_code=303)
    redirect.set_cookie(COOKIE, token, httponly=True, secure=not DEMO, samesite="strict", max_age=14400, path="/")
    return redirect

class OAuthExchange(BaseModel):
    code: str
    state: str
    id_token: str | None = None

@app.post("/api/auth/oauth/{provider}/exchange")
async def oauth_exchange(provider: str, body: OAuthExchange, response: Response):
    user_info = await auth_oauth.exchange_oauth_code(provider, body.code, body.state, body.id_token)
    user = auth_oauth.provision_oauth_user(user_info)
    token = jwt.encode(
        {"sub": str(user["id"]), "iss": "authentra", "exp": datetime.now(timezone.utc) + timedelta(hours=4)},
        JWT_SECRET, algorithm="HS256"
    )
    response.set_cookie(COOKIE, token, httponly=True, secure=not DEMO, samesite="strict", max_age=14400, path="/")
    return public_user(user)

@app.get("/api/auth/oauth/demo", response_class=HTMLResponse)
def oauth_demo_consent(provider: str = "google", state: str = ""):
    if not DEMO:
        raise HTTPException(404, "Demo OAuth consent is only available when AUTHENTRA_DEMO=1.")
    provider_name = "Google" if provider.lower() == "google" else "Apple"
    sample_email = f"verifier.{provider.lower()}@authentra.demo"
    sample_name = f"Alex Morgan ({provider_name} Account)"
    auth_code = f"demo:{provider.lower()}:{sample_email}:{sample_name}:sub_demo_{provider.lower()}_123"
    callback_url = f"/api/auth/oauth/{provider.lower()}/callback?code={auth_code}&state={state}"

    html = f"""<!DOCTYPE html>
    <html>
    <head>
      <title>{provider_name} Sign In (AuthenTra Demo)</title>
      <meta name="viewport" content="width=device-width, initial-scale=1">
      <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif; background: #f4f6f8; display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; padding: 20px; box-sizing: border-box; }}
        .card {{ background: white; border-radius: 12px; box-shadow: 0 4px 18px rgba(0,0,0,0.08); padding: 32px; max-width: 420px; width: 100%; border: 1px solid #e1e8ed; }}
        h2 {{ font-size: 20px; margin: 0 0 8px; color: #1a202c; }}
        p {{ font-size: 14px; color: #4a5568; line-height: 1.5; margin: 0 0 20px; }}
        .identity {{ background: #f7fafc; border: 1px solid #edf2f7; border-radius: 8px; padding: 14px; margin-bottom: 24px; }}
        .identity strong {{ display: block; font-size: 14px; color: #2d3748; }}
        .identity small {{ color: #718096; font-size: 12px; }}
        .btn {{ display: block; width: 100%; text-align: center; background: #087d6a; color: white; text-decoration: none; padding: 12px; border-radius: 6px; font-weight: 600; font-size: 14px; box-sizing: border-box; }}
        .btn:hover {{ background: #066858; }}
        .badge {{ display: inline-block; background: #e6fffa; color: #234e52; font-size: 11px; padding: 2px 8px; border-radius: 4px; font-weight: 600; margin-bottom: 12px; }}
      </style>
    </head>
    <body>
      <div class="card">
        <span class="badge">DEVELOPMENT DEMO OIDC</span>
        <h2>Sign in with {provider_name}</h2>
        <p>Authorize AuthenTra Certificate Intelligence to access your verified email and profile.</p>
        <div class="identity">
          <strong>{sample_name}</strong>
          <small>{sample_email}</small>
        </div>
        <a class="btn" href="{callback_url}">Continue to AuthenTra</a>
      </div>
    </body>
    </html>"""
    return HTMLResponse(content=html)

# ==================== Email Verification & Institution Status ====================

class VerifyEmailRequest(BaseModel):
    email: str
    token: str | None = None
    code: str | None = None

class ResendEmailRequest(BaseModel):
    email: str

@app.post("/api/auth/verify-email")
def verify_institution_email(body: VerifyEmailRequest):
    token_or_code = body.token or body.code
    if not token_or_code:
        raise HTTPException(422, "Supply verification code or token.")
    success = email_verification.verify_email_token(body.email, token_or_code)
    if not success:
        raise HTTPException(400, "Invalid or expired verification code or token.")
    return {"ok": True, "message": "Email ownership verified successfully."}

@app.post("/api/auth/resend-verification")
def resend_institution_verification(body: ResendEmailRequest):
    data = email_verification.create_email_verification(body.email)
    res = {"ok": True, "message": "A new verification code has been generated."}
    if DEMO:
        res["demo_code"] = data["code"]
        res["demo_token"] = data["token"]
    return res

@app.get("/api/auth/institution-status")
def institution_status(email: str):
    clean_email = email.strip().lower()
    with connect() as conn:
        inst = conn.execute("SELECT * FROM users WHERE lower(email)=? AND role IN ('INSTITUTION_ADMIN', 'institution')", (clean_email,)).fetchone()
    if not inst:
        return {"exists": False}
    return {
        "exists": True,
        "name": inst["name"],
        "email": inst["email"],
        "domain": inst["institution_domain"],
        "approval_status": inst["approval_status"],
        "email_verified": bool(inst["email_verified"]),
        "wallet": inst["wallet"],
        "created_at": inst["created_at"],
    }

class AddDomainRequest(BaseModel):
    domain: str = Field(min_length=3, max_length=100)
    name: str = Field(min_length=2, max_length=150)

@app.get("/api/institutions/domains")
def list_institution_domains(user: User):
    role(user, ROLE_SYSTEM_ADMIN)
    with connect() as conn:
        rows = [dict(r) for r in conn.execute("SELECT domain, name, verified, created_at FROM institution_domains ORDER BY domain")]
    return rows

@app.post("/api/institutions/domains", status_code=201)
def add_institution_domain(body: AddDomainRequest, user: User, request: Request):
    role(user, ROLE_SYSTEM_ADMIN)
    clean_domain = body.domain.strip().lower().removeprefix("http://").removeprefix("https://").split("/")[0]
    with connect() as conn:
        conn.execute(
            "INSERT INTO institution_domains(domain, name, verified) VALUES(?, ?, 1) ON CONFLICT(domain) DO UPDATE SET name=excluded.name, verified=1",
            (clean_domain, body.name.strip())
        )
        ip = request.client.host if request.client else "local"
        audit(conn, user["id"], "add_institution_domain", reference=clean_domain, details=f"Added domain {clean_domain} ({body.name.strip()})", ip_address=ip)
    return {"ok": True, "domain": clean_domain, "name": body.name.strip()}

@app.get("/api/health")
def health():
    try:
        chain = Registry()
        connected = chain.health()
        address = chain.contract.address
        net_info = chain.get_network_info()
    except Exception:
        connected, address, net_info = False, None, {"network_name": "Local development · chain 1337" if DEMO else "Configured Ethereum network", "chain_id": 1337 if DEMO else None}
    advisory_ready = model_ready()
    try:
        with connect() as conn:
            conn.execute("SELECT id FROM users LIMIT 1").fetchone()
        database_ready = True
    except Exception:
        database_ready = False
    return {
        "status": "ready" if connected and advisory_ready and database_ready else "degraded",
        "database": database_ready,
        "blockchain": connected,
        "network": net_info["network_name"],
        "chain_id": net_info.get("chain_id"),
        "contract": address,
        "demo": DEMO,
        "model": advisory_ready
    }

@app.get("/api/dashboard")
def dashboard(user: User):
    canonical = canonical_role(user["role"])
    with connect() as conn:
        if canonical == ROLE_SYSTEM_ADMIN:
            total_inst = conn.execute("SELECT COUNT(*) FROM users WHERE role IN ('INSTITUTION_ADMIN','institution')").fetchone()[0]
            pending_inst = conn.execute("SELECT COUNT(*) FROM users WHERE role IN ('INSTITUTION_ADMIN','institution') AND approval_status='PENDING_APPROVAL'").fetchone()[0]
            approved_inst = conn.execute("SELECT COUNT(*) FROM users WHERE role IN ('INSTITUTION_ADMIN','institution') AND approval_status='APPROVED'").fetchone()[0]
            suspended_inst = conn.execute("SELECT COUNT(*) FROM users WHERE role IN ('INSTITUTION_ADMIN','institution') AND approval_status IN ('SUSPENDED','REVOKED')").fetchone()[0]
            total_regs = conn.execute("SELECT COUNT(*) FROM registrations").fetchone()[0]
            total_verifs = conn.execute("SELECT COUNT(*) FROM verifications").fetchone()[0]
            recent_audits = [dict(r) for r in conn.execute(
                "SELECT a.*, u.name AS actor, u.email AS actor_email FROM audit a LEFT JOIN users u ON a.user_id=u.id ORDER BY a.id DESC LIMIT 5"
            )]
            recent_regs = [dict(r) for r in conn.execute(
                "SELECT r.*, u.name AS issuer_name FROM registrations r JOIN users u ON u.id=r.issuer_id ORDER BY r.created_at DESC LIMIT 5"
            )]
            return {
                "role": ROLE_SYSTEM_ADMIN,
                "total": total_verifs,
                "registered": total_regs,
                "total_institutions": total_inst,
                "pending_institutions": pending_inst,
                "approved_institutions": approved_inst,
                "suspended_institutions": suspended_inst,
                "recent_audits": recent_audits,
                "recent_registrations": recent_regs,
                "recent": [],
                "verified": 0,
                "review": 0,
                "issuer_approved": None
            }
        elif canonical == ROLE_INSTITUTION_ADMIN:
            checks = [dict(r) for r in conn.execute("SELECT * FROM verifications WHERE user_id=? ORDER BY id DESC", (user["id"],))]
            count = conn.execute("SELECT COUNT(*) FROM registrations WHERE issuer_id=?", (user["id"],)).fetchone()[0]
            approved = None
            try:
                approved = registry().approved(user["wallet"])
            except Exception:
                pass
            recent_regs = [dict(r) for r in conn.execute(
                "SELECT * FROM registrations WHERE issuer_id=? ORDER BY created_at DESC LIMIT 5", (user["id"],)
            )]
            durations = sorted(r["duration_ms"] for r in checks if r["duration_ms"] is not None)
            return {
                "role": ROLE_INSTITUTION_ADMIN,
                "total": len(checks),
                "registered": count,
                "recent_registrations": recent_regs,
                "issuer_approved": approved,
                "approval_status": user.get("approval_status"),
                "wallet": user.get("wallet"),
                "institution_name": user.get("name"),
                "recent": checks[:5],
                "verified": sum(r["status"] == "verified" for r in checks),
                "review": sum(r["status"] != "verified" for r in checks),
                "mean_ms": round(sum(durations) / len(durations)) if durations else None,
                "p95_ms": round(durations[max(0, int(len(durations) * .95 + .999) - 1)]) if durations else None,
            }
        else: # USER
            checks = [dict(r) for r in conn.execute("SELECT * FROM verifications WHERE user_id=? ORDER BY id DESC", (user["id"],))]
            durations = sorted(r["duration_ms"] for r in checks if r["duration_ms"] is not None)
            return {
                "role": ROLE_USER,
                "total": len(checks),
                "verified": sum(r["status"] == "verified" for r in checks),
                "review": sum(r["status"] != "verified" for r in checks),
                "registered": 0,
                "mean_ms": round(sum(durations) / len(durations)) if durations else None,
                "p95_ms": round(durations[max(0, int(len(durations) * .95 + .999) - 1)]) if durations else None,
                "recent": checks[:5],
                "issuer_approved": None
            }

@app.get("/api/history")
@app.get("/api/verifications")
def history(user: User):
    with connect() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM verifications WHERE user_id=? ORDER BY id DESC LIMIT 500", (user["id"],))]
        for r in rows:
            r["report_url"] = f"/api/verifications/{r['id']}/report.pdf"
        return rows

async def read_upload(file):
    try:
        data = await file.read(MAX_BYTES + 1)
        file._read_bytes = len(data)
        kind = await run_in_threadpool(uploads.validate_file, data, file.filename, file.content_type)
        return data, kind
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    finally:
        await file.close()

MATCHING_STATUS_LABELS = {
    "EXACT_HASH_MATCH": "Matched by Exact File Hash",
    "AUTOMATIC_METADATA_MATCH": "Automatically Matched by Certificate Information",
    "SUPPLIED_REFERENCE": "Matched by Supplied Certificate ID",
    "MULTIPLE_MATCHES": "Multiple Possible Matches (Ambiguous)",
    "NO_MATCH": "No Matching Registered Certificate Found",
    "NO_USABLE_INFO": "Insufficient Identity Information",
    "UNREADABLE": "Document Unreadable or Corrupted",
    "NOT_MATCHED": "Not Matched",
}

def process_verification(data, kind, supplied_reference, user, file_name=None, file_size=None):
    start = time.perf_counter()
    digest = compute_file_hash(data)
    analysis = analyze(data, kind)
    extracted = analysis["fields"]["reference"]
    ext_fields = analysis.get("fields", {})
    raw_text = analysis.get("raw_text", "")
    extraction_method = analysis.get("extraction_method", "unavailable")
    ocr_confidence = analysis.get("ocr_confidence")

    checks = {"reference_found": False, "hash_matches": None, "issuer_approved": None, "active": None}
    record = None
    record_source = None
    authorized = False
    reference = None
    original_reference = None
    reg_row = None
    blockchain_desync = False
    is_expired = False
    status = "inconclusive"
    verification_status = "INCONCLUSIVE"
    category = "INCONCLUSIVE"
    message = "A readable certificate reference could not be detected. Confirm the reference from the issuing institution and try again."
    hash_matches = None
    hash_comparison = "No registered hash available for comparison"
    hash_comparison_result = "NOT_COMPARED"
    matching_status = "NOT_MATCHED"
    modified_fields = []

    # Check document readability
    has_any_field = any(bool(v) for v in ext_fields.values()) if ext_fields else False
    is_unreadable = (
        len(data) < 20
        or (extraction_method == "unavailable" and not raw_text.strip() and not has_any_field)
        or (ocr_confidence is not None and ocr_confidence < 15 and not raw_text.strip() and not has_any_field)
    )
    has_identity = has_usable_identity_info(ext_fields, raw_text)

    chain = None
    try:
        chain = registry()

        # 1. Primary lookup: query by exact normalized SHA-256 file hash on-chain
        if hasattr(chain, "lookup_by_hash"):
            record = chain.lookup_by_hash(digest)
            if record:
                record_source = "hash"

        # 2. If not found by hash, and document is unreadable/corrupted and no supplied reference
        if record is None and is_unreadable and not supplied_reference:
            # Condition 3: Corrupted or unreadable document
            status = "inconclusive"
            verification_status = "INCONCLUSIVE"
            category = "INCONCLUSIVE"
            message = "The uploaded document is corrupted or unreadable. Text and certificate fields could not be extracted."
            matching_status = "UNREADABLE"
            checks = {"reference_found": False, "hash_matches": None, "issuer_approved": None, "active": None}
            hash_matches = None
            hash_comparison = "No registered hash available for comparison"
            hash_comparison_result = "NOT_COMPARED"

        # 3. If found directly by file hash on-chain
        elif record is not None:
            bound_reference = None
            with connect() as conn:
                reg_row = conn.execute("SELECT * FROM registrations WHERE lower(file_hash)=lower(?)", (digest,)).fetchone()
                if not reg_row and record.get("reference_hash"):
                    for r in conn.execute("SELECT * FROM registrations").fetchall():
                        try:
                            if reference_hash(r["reference"]).hex().lower() == record["reference_hash"]:
                                reg_row = r
                                break
                        except Exception:
                            continue
            reg_dict = dict(reg_row) if reg_row else {}
            if reg_dict.get("reference"):
                bound_reference = reg_dict["reference"]
            elif record.get("reference"):
                bound_reference = record["reference"]

            norm_supplied = None
            if supplied_reference:
                try:
                    norm_supplied = normalize_reference(supplied_reference)
                except ValueError:
                    norm_supplied = supplied_reference.strip().upper() if supplied_reference.strip() else None

            norm_extracted = None
            if extracted:
                try:
                    norm_extracted = normalize_reference(extracted)
                except ValueError:
                    norm_extracted = extracted.strip().upper() if extracted.strip() else None

            if bound_reference:
                reference = bound_reference
                original_reference = bound_reference
                matching_status = "EXACT_HASH_MATCH"
                if norm_supplied and norm_supplied != bound_reference:
                    analysis["warnings"].append(
                        f"Supplied certificate ID '{norm_supplied}' conflicts with registered certificate ID '{bound_reference}' bound to this file hash. The bound ID was used."
                    )
                if norm_extracted and norm_extracted != bound_reference:
                    analysis["warnings"].append(
                        f"Extracted certificate ID '{norm_extracted}' differs from registered certificate ID '{bound_reference}' bound to this file hash."
                    )
            else:
                reference = norm_supplied or norm_extracted
                original_reference = reference
                matching_status = "EXACT_HASH_MATCH"

            if not reg_dict and reference:
                with connect() as conn:
                    reg_row = conn.execute("SELECT * FROM registrations WHERE reference=?", (reference,)).fetchone()
                    reg_dict = dict(reg_row) if reg_row else {}
            if not reg_dict:
                analysis["warnings"].append(
                    "On-chain registration confirmed, but local metadata record is missing. Run database reconciliation to sync metadata."
                )

            try:
                authorized = chain.approved(record["issuer"])
            except Exception:
                authorized = False

            is_expired = False
            if reg_dict.get("confirmed_metadata"):
                try:
                    conf_meta = json.loads(reg_dict["confirmed_metadata"])
                    exp_str = conf_meta.get("expiry_date") or conf_meta.get("expiration_date") or conf_meta.get("valid_until")
                    if exp_str:
                        exp_d = date.fromisoformat(str(exp_str).strip()[:10])
                        if exp_d < date.today():
                            is_expired = True
                except Exception:
                    pass

            if record["revoked"]:
                status = "revoked"
                verification_status = "REVOKED"
                category = "REVOKED"
                message = "The issuer or platform owner has revoked this certificate."
            elif is_expired:
                status = "expired"
                verification_status = "EXPIRED"
                category = "EXPIRED"
                message = "This credential has passed its validity period. Contact the issuing institution to request renewal or re-certification."
            elif not authorized:
                status = "not_verified"
                verification_status = "ISSUER_NOT_AUTHORIZED"
                category = "ISSUER_NOT_AUTHORIZED"
                message = "The issuing institution is not currently approved."
            else:
                status = "verified"
                verification_status = "VERIFIED"
                category = "VERIFIED"
                message = "Registered and unchanged. The file matches the registered hash, the issuer is approved, and the record is active."

            checks = {
                "reference_found": True,
                "hash_matches": True,
                "issuer_approved": authorized,
                "active": not record["revoked"]
            }
            hash_matches = True
            hash_comparison = "Exact match between uploaded file hash and registered on-chain hash"
            hash_comparison_result = "MATCH"

        else:
                # 3. Not found by exact hash.
                norm_supplied = None
                if supplied_reference:
                    try:
                        norm_supplied = normalize_reference(supplied_reference)
                    except ValueError:
                        norm_supplied = supplied_reference.strip().upper() if supplied_reference.strip() else None

                norm_extracted = None
                if extracted:
                    try:
                        norm_extracted = normalize_reference(extracted)
                    except ValueError:
                        norm_extracted = extracted.strip().upper() if extracted.strip() else None

                # Check for conflicting supplied and extracted identifiers
                if norm_supplied and norm_extracted and norm_supplied != norm_extracted:
                    reference = None
                    status = "inconclusive"
                    verification_status = "INCONCLUSIVE"
                    category = "NOT_REGISTERED_OR_INCONCLUSIVE"
                    message = "Conflicting certificate identifiers were detected between the supplied ID and the document content. Verification is inconclusive."
                    analysis["warnings"].append(
                        f"Conflicting certificate identifiers: supplied ID '{norm_supplied}' conflicts with document ID '{norm_extracted}'."
                    )
                    checks = {"reference_found": False, "hash_matches": None, "issuer_approved": None, "active": None}
                    hash_matches = None
                    hash_comparison = "No registered hash available for comparison"
                    hash_comparison_result = "NOT_COMPARED"

                elif norm_supplied:
                    # User manually entered Certificate ID (no conflict):
                    ref_record = chain.lookup(norm_supplied) if chain else None
                    with connect() as conn:
                        r_found = conn.execute("SELECT * FROM registrations WHERE reference=?", (norm_supplied,)).fetchone()
                    if ref_record:
                        reference = norm_supplied
                        original_reference = norm_supplied
                        record = ref_record
                        reg_row = r_found
                        record_source = "supplied_reference"
                        matching_status = "SUPPLIED_REFERENCE"
                    elif r_found:
                        reference = norm_supplied
                        original_reference = norm_supplied
                        reg_row = r_found
                        blockchain_desync = True
                        status = "inconclusive"
                        verification_status = "INCONCLUSIVE"
                        category = "INCONCLUSIVE"
                        matching_status = "NOT_MATCHED"
                        message = f"Database has a registration record for '{norm_supplied}', but it was not found on the active blockchain contract. The blockchain may have been restarted or redeployed."
                        analysis["warnings"].append(message)
                        checks = {"reference_found": False, "hash_matches": None, "issuer_approved": None, "active": None}
                        hash_matches = None
                        hash_comparison = "Blockchain record missing for database registration"
                        hash_comparison_result = "NOT_COMPARED"
                    else:
                        reference = norm_supplied
                        if has_identity:
                            status = "not_registered"
                            verification_status = "NOT_REGISTERED"
                            category = "NOT_REGISTERED_OR_INCONCLUSIVE"
                            message = "No matching registered certificate was found in the AuthenTra database. Authenticity could not be established. No registration exists for this certificate; this does not prove that the document is forged."
                            matching_status = "NO_MATCH"
                        else:
                            status = "inconclusive"
                            verification_status = "INCONCLUSIVE"
                            category = "INCONCLUSIVE"
                            message = "The uploaded document does not contain sufficient usable certificate identity information to perform matching."
                            matching_status = "NO_USABLE_INFO"
                        checks = {"reference_found": False, "hash_matches": None, "issuer_approved": None, "active": None}
                        hash_matches = None
                        hash_comparison = "No registered hash available for comparison"
                        hash_comparison_result = "NOT_COMPARED"

                else:
                    # User did NOT supply Certificate ID:
                    # Check first if document has a registered certificate reference
                    ref_rec_ext = chain.lookup(norm_extracted) if chain and norm_extracted else None
                    reg_rec_ext = None
                    if norm_extracted:
                        with connect() as conn:
                            reg_rec_ext = conn.execute("SELECT * FROM registrations WHERE reference=?", (norm_extracted,)).fetchone()

                    if ref_rec_ext:
                        reference = norm_extracted
                        original_reference = norm_extracted
                        record = ref_rec_ext
                        reg_row = reg_rec_ext
                        record_source = "extracted_reference"
                        matching_status = "AUTOMATIC_METADATA_MATCH"
                    elif reg_rec_ext:
                        reference = norm_extracted
                        original_reference = norm_extracted
                        reg_row = reg_rec_ext
                        blockchain_desync = True
                        status = "inconclusive"
                        verification_status = "INCONCLUSIVE"
                        category = "INCONCLUSIVE"
                        matching_status = "NOT_MATCHED"
                        message = f"Database has a registration record for '{norm_extracted}', but it was not found on the active blockchain contract. The blockchain may have been restarted or redeployed."
                        analysis["warnings"].append(message)
                        checks = {"reference_found": False, "hash_matches": None, "issuer_approved": None, "active": None}
                        hash_matches = None
                        hash_comparison = "Blockchain record missing for database registration"
                        hash_comparison_result = "NOT_COMPARED"
                    elif not has_identity:
                        reference = None
                        status = "inconclusive"
                        verification_status = "INCONCLUSIVE"
                        category = "INCONCLUSIVE"
                        message = "The uploaded document does not contain sufficient usable certificate identity information to perform matching."
                        matching_status = "NO_USABLE_INFO"
                        checks = {"reference_found": False, "hash_matches": None, "issuer_approved": None, "active": None}
                        hash_matches = None
                        hash_comparison = "No registered hash available for comparison"
                        hash_comparison_result = "NOT_COMPARED"
                    else:
                        # Search by certificate details across database
                        with connect() as conn:
                            m_status, matched_row, best_score, candidates = search_matching_certificate(
                                conn, ext_fields, raw_text=raw_text
                            )
                        if m_status == "UNIQUE_MATCH":
                            reference = matched_row["reference"]
                            original_reference = reference
                            reg_row = matched_row
                            record_source = "automatic_search"
                            matching_status = "AUTOMATIC_METADATA_MATCH"
                            record = chain.lookup(reference) if chain else None
                            if not record:
                                blockchain_desync = True
                                status = "inconclusive"
                                verification_status = "INCONCLUSIVE"
                                category = "INCONCLUSIVE"
                                matching_status = "NOT_MATCHED"
                                message = f"Matched local registration '{reference}', but it was not found on the active blockchain contract. The blockchain may have been restarted or redeployed."
                                analysis["warnings"].append(message)
                                checks = {"reference_found": False, "hash_matches": None, "issuer_approved": None, "active": None}
                                hash_matches = None
                                hash_comparison = "Blockchain record missing for database registration"
                                hash_comparison_result = "NOT_COMPARED"
                            else:
                                analysis["warnings"].append(
                                    f"Original registered certificate '{reference}' automatically identified using extracted certificate details."
                                )
                        elif m_status == "MULTIPLE_MATCHES":
                            reference = norm_extracted
                            status = "manual_review_required"
                            verification_status = "MANUAL_REVIEW_REQUIRED"
                            category = "MANUAL_REVIEW_REQUIRED"
                            message = "Multiple registered certificates were identified as possible matches. The system cannot uniquely identify the original certificate without human review."
                            matching_status = "MULTIPLE_MATCHES"
                            checks = {"reference_found": False, "hash_matches": None, "issuer_approved": None, "active": None}
                            hash_matches = None
                            hash_comparison = "No single registered hash available for comparison"
                            hash_comparison_result = "NOT_COMPARED"
                        else:
                            # NO_MATCH or NO_RECORDS
                            reference = norm_extracted
                            status = "not_registered"
                            verification_status = "NOT_REGISTERED"
                            category = "NOT_REGISTERED_OR_INCONCLUSIVE"
                            message = "No matching registered certificate was found in the AuthenTra database. Authenticity could not be established. No registration exists for this certificate; this does not prove that the document is forged."
                            matching_status = "NO_MATCH"
                            checks = {"reference_found": False, "hash_matches": None, "issuer_approved": None, "active": None}
                            hash_matches = None
                            hash_comparison = "No registered hash available for comparison"
                            hash_comparison_result = "NOT_COMPARED"

                # If a reference record was identified (either from supplied ID or automatic match)
                if record is not None and reference is not None:
                    reg_dict = dict(reg_row) if reg_row else {}
                    if not reg_dict:
                        with connect() as conn:
                            r_row_fetch = conn.execute("SELECT * FROM registrations WHERE reference=?", (reference,)).fetchone()
                            reg_dict = dict(r_row_fetch) if r_row_fetch else {}

                    try:
                        authorized = chain.approved(record["issuer"]) if chain else True
                    except Exception:
                        authorized = False

                    is_expired = False
                    if reg_dict.get("confirmed_metadata"):
                        try:
                            conf_meta = json.loads(reg_dict["confirmed_metadata"])
                            exp_str = conf_meta.get("expiry_date") or conf_meta.get("expiration_date") or conf_meta.get("valid_until")
                            if exp_str:
                                exp_d = date.fromisoformat(str(exp_str).strip()[:10])
                                if exp_d < date.today():
                                    is_expired = True
                        except Exception:
                            pass

                    reg_hash = record.get("file_hash") or reg_dict.get("file_hash")
                    if reg_hash and reg_hash.lower() == digest.lower():
                        hash_matches = True
                        hash_comparison = "Exact match between uploaded file hash and registered on-chain hash"
                        hash_comparison_result = "MATCH"
                    else:
                        hash_matches = False
                        hash_comparison = "Uploaded file hash differs from registered on-chain hash (file bytes differ)"
                        hash_comparison_result = "MISMATCH"

                    if record.get("revoked"):
                        status = "revoked"
                        verification_status = "REVOKED"
                        category = "REVOKED"
                        message = "The issuer or platform owner has revoked this certificate."
                        checks = {"reference_found": True, "hash_matches": hash_matches, "issuer_approved": authorized, "active": False}
                    elif is_expired:
                        status = "expired"
                        verification_status = "EXPIRED"
                        category = "EXPIRED"
                        message = "This credential has passed its validity period. Contact the issuing institution to request renewal or re-certification."
                        checks = {"reference_found": True, "hash_matches": hash_matches, "issuer_approved": authorized, "active": not record.get("revoked", False)}
                    elif not authorized:
                        status = "not_verified"
                        verification_status = "ISSUER_NOT_AUTHORIZED"
                        category = "ISSUER_NOT_AUTHORIZED"
                        message = "The issuing institution is not currently approved."
                        checks = {"reference_found": True, "hash_matches": hash_matches, "issuer_approved": False, "active": not record.get("revoked", False)}
                    elif hash_matches is True:
                        status = "verified"
                        verification_status = "VERIFIED"
                        category = "VERIFIED"
                        message = "Registered and unchanged. The file matches the registered hash, the issuer is approved, and the record is active."
                        checks = {"reference_found": True, "hash_matches": True, "issuer_approved": authorized, "active": not record.get("revoked", False)}
                    else:
                        status = "possible_tampering"
                        verification_status = "POSSIBLE_TAMPERING_OR_FILE_MISMATCH"
                        category = "POSSIBLE_TAMPERING_OR_FILE_MISMATCH"
                        message = "This file differs from the registered original. Re-saving, re-exporting, compression, and rescanning also change file bytes. Verify the original issued file."
                        checks = {"reference_found": True, "hash_matches": False, "issuer_approved": authorized, "active": not record.get("revoked", False)}

    except Exception:
        status = "unable_to_authenticate"
        verification_status = "VERIFICATION_UNAVAILABLE"
        category = "VERIFICATION_UNAVAILABLE"
        message = "The blockchain registry could not be reached. Please retry when the service is available."
        checks = {"reference_found": None, "hash_matches": None, "issuer_approved": None, "active": None}
        hash_matches = None
        hash_comparison = "Blockchain registry unavailable for hash verification"
        hash_comparison_result = "NOT_COMPARED"

    elapsed = round((time.perf_counter() - start) * 1000, 1)
    verified_at = datetime.now(timezone.utc).isoformat()

    # Determine blockchain record status
    if category == "VERIFICATION_UNAVAILABLE":
        blockchain_record_status = "UNAVAILABLE"
    elif blockchain_desync:
        blockchain_record_status = "DESYNCHRONIZED_MISSING_ON_CHAIN"
    elif record is None:
        blockchain_record_status = "NOT_FOUND"
    elif record["revoked"]:
        blockchain_record_status = "REVOKED"
    elif not authorized:
        blockchain_record_status = "ISSUER_UNAUTHORIZED"
    else:
        blockchain_record_status = "ACTIVE"

    # Network information
    fallback_addr = getattr(getattr(chain, "contract", None), "address", "0x0") if chain else "0x0"
    try:
        net_info = chain.get_network_info() if chain else {"chain_id": 1337, "network_name": "Local development · chain 1337", "contract_address": fallback_addr}
    except Exception:
        net_info = {"chain_id": 1337, "network_name": "Local development · chain 1337", "contract_address": fallback_addr}

    chain_id = net_info.get("chain_id", 1337)
    network_name = net_info.get("network_name", "Local development · chain 1337")
    contract_address = net_info.get("contract_address") or fallback_addr

    # Registered metadata from database
    issuer_name = None
    reg_tx = None
    block_number = None
    reg_date = None
    explorer_url = None

    reg_dict = dict(reg_row) if reg_row else {}
    if reg_dict:
        reg_tx = reg_dict.get("transaction_hash")
        block_number = reg_dict.get("block_number")
        reg_date = reg_dict.get("registered_at")
        # Never fill missing observations from the expected record: doing so
        # manufactures agreement when extraction fails or text was removed.

    if record:
        if not reg_date and record.get("registered_at"):
            reg_date = str(record["registered_at"])
        with connect() as conn:
            issuer_row = conn.execute("SELECT name FROM users WHERE lower(wallet)=lower(?)", (record["issuer"],)).fetchone()
            if issuer_row:
                issuer_name = issuer_row["name"]
            else:
                issuer_name = f"Wallet {record['issuer'][:8]}...{record['issuer'][-6:]}"
            if not reg_tx and reference:
                r_row = conn.execute("SELECT transaction_hash, block_number FROM registrations WHERE reference=?", (reference,)).fetchone()
                if r_row:
                    reg_tx = r_row["transaction_hash"]
                    block_number = r_row["block_number"]
        if reg_tx and chain and hasattr(chain, "get_explorer_url"):
            try:
                explorer_url = chain.get_explorer_url(reg_tx)
            except Exception:
                explorer_url = None

    # Detect discrepancies between DB record and on-chain record
    if record and reg_dict and reg_dict.get("file_hash"):
        if reg_dict["file_hash"].lower() != record["file_hash"].lower():
            analysis["warnings"].append("Database file hash differs from trusted on-chain record. Immutable blockchain record takes precedence.")

    # 1. Field-level change detection against authenticated reference
    field_comparison = compare_fields(
        reg_dict if reg_dict and record else None,
        analysis.get("fields", {}),
        extraction_method=analysis.get("extraction_method"),
        ocr_confidence=analysis.get("ocr_confidence"),
        trusted_issuer=record.get("issuer") if record else None,
        trusted_hash=record.get("file_hash") if record else None,
    )

    # 2. Visual tampering localization
    ref_image_data = None
    if reference and not hash_matches:
        try:
            from .visual_tampering import get_reference_asset
            ref_image_data = get_reference_asset(reference)
        except Exception:
            ref_image_data = None

    visual_analysis = analyze_visual_tampering(data, kind, reference_image_data=ref_image_data)
    if hash_matches:
        visual_analysis = {
            "status": "not_required", "regions": [], "suspicious_regions": [],
            "anomaly_score": None,
            "accessible_description": "The file bytes exactly match the blockchain record. No visual alteration claim is made; authenticity still depends on issuer authorization and revocation checks.",
        }

    # 3. Confirm tampering or file integrity mismatch
    if hash_matches is False and record is not None and not record.get("revoked") and authorized:
        changed_fields_list = []
        if field_comparison and "fields" in field_comparison:
            for f_key, f_val in field_comparison["fields"].items():
                if f_val.get("status") == "changed":
                    changed_fields_list.append((f_key, f_val))

        has_visual_tampering = (
            visual_analysis.get("status") == "suspicious_regions_detected"
            or len(visual_analysis.get("suspicious_regions", [])) > 0
        )

        if changed_fields_list or has_visual_tampering:
            status = "tampering_detected"
            verification_status = "TAMPERING_DETECTED"
            category = "TAMPERING_DETECTED"
            message = "Protected certificate data differs from the verified issuer reference. Content modifications confirm unauthorized tampering."
            hash_comparison = "Uploaded file hash differs from registered on-chain hash (file bytes differ; content changes confirmed by reference evidence)"
            for f_key, f_val in changed_fields_list:
                modified_fields.append({
                    "field": f_key,
                    "label": f_key.replace("_", " ").title(),
                    "original_value": f_val.get("registered_value"),
                    "uploaded_value": f_val.get("observed_value"),
                    "hash_comparison": hash_comparison_result,
                    "reason": f_val.get("explanation") or f"Value '{f_val.get('observed_value')}' differs from registered '{f_val.get('registered_value')}'.",
                })
            if has_visual_tampering:
                for r_item in visual_analysis.get("regions", []):
                    if r_item.get("type") in ("model_anomaly", "reference_difference") or r_item.get("score", 0) > 0.5:
                        modified_fields.append({
                            "field": "visual_element",
                            "label": "Protected Visual Element / Signature",
                            "original_value": "Authentic Institutional Element",
                            "uploaded_value": "Visual Anomaly / Pixel Difference Detected",
                            "hash_comparison": hash_comparison_result,
                            "reason": r_item.get("explanation") or "Visual tampering detected in protected certificate area.",
                        })
        elif not is_expired:
            # Certificate with only PDF metadata/compression changes and unchanged certificate content
            status = "possible_tampering"
            verification_status = "POSSIBLE_TAMPERING_OR_FILE_MISMATCH"
            category = "POSSIBLE_TAMPERING_OR_FILE_MISMATCH"
            message = "This file differs from the registered original. Re-saving, re-exporting, compression, and rescanning also change file bytes. Verify the original issued file."
            hash_comparison = "Uploaded file hash differs from registered on-chain hash (file bytes differ)"

    # 3. Rescan & compression transformation advisory
    transformation_advisory = analyze_transformations(
        data,
        kind,
        field_comparison=field_comparison,
        visual_analysis=visual_analysis,
        ocr_confidence=analysis.get("ocr_confidence"),
        is_hash_match=bool(hash_matches)
    )

    # 4. Confidence-based review routing
    review_routing = determine_review_routing(
        verification_status,
        field_comparison,
        visual_analysis,
        transformation_advisory,
        analysis.get("ocr_confidence"),
        " ".join(str(v) for v in analysis.get("fields", {}).values() if v),
        analysis.get("fields", {})
    )

    next_action = CATEGORY_ACTIONS.get(verification_status, CATEGORY_ACTIONS.get(category, "Review the result details and consult the issuing institution."))

    calculated_size = file_size if file_size is not None else (len(data) if data is not None else None)

    with connect() as conn:
        cursor = conn.execute(
            "INSERT INTO verifications("
            "user_id,reference,status,category,file_hash,registered_hash,issuer,checks,message,duration_ms,ai_status,"
            "field_analysis,visual_tampering,transformation_analysis,review_routing,"
            "report_json,file_name,file_size,verified_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (user["id"], reference, status, category, digest, record["file_hash"] if record else None,
             record["issuer"] if record else None, json.dumps(checks), message, elapsed, analysis["ai"]["status"],
             json.dumps(field_comparison), json.dumps(visual_analysis), json.dumps(transformation_advisory),
             json.dumps(review_routing),
             None, file_name, calculated_size, verified_at)
        )
        check_id = cursor.lastrowid

    reason = message if verification_status in ("NOT_REGISTERED", "INCONCLUSIVE", "VERIFICATION_UNAVAILABLE", "TAMPERING_DETECTED", "POSSIBLE_TAMPERING_OR_FILE_MISMATCH", "ISSUER_NOT_AUTHORIZED", "EXPIRED", "REVOKED", "MANUAL_REVIEW_REQUIRED") else None

    report_url = f"/api/verifications/{check_id}/report.pdf"

    result = {
        "id": check_id,
        "report_url": report_url,
        "file_name": file_name,
        "file_size": calculated_size,
        "reference": reference,
        "original_reference": original_reference or reference,
        "matching_status": matching_status,
        "matching_status_label": MATCHING_STATUS_LABELS.get(matching_status, matching_status),
        "status": status,
        "verification_status": verification_status,
        "category": category,
        "label": LABELS.get(verification_status, LABELS.get(category, LABELS.get(status, status))),
        "message": message,
        "next_action": next_action,
        "reason": reason,
        "modified_fields": modified_fields,
        "recipient_name": analysis["fields"].get("name"),
        "course": analysis["fields"].get("course"),
        "institution": analysis["fields"].get("institution") or issuer_name,
        "issue_date": analysis["fields"].get("issue_date"),
        "venue": analysis["fields"].get("venue"),
        "grade": analysis["fields"].get("grade"),
        "registered_at": reg_date,
        "file_hash": digest,
        "registered_hash": record["file_hash"] if record else None,
        "hash_matches": hash_matches,
        "hash_comparison": hash_comparison,
        "hash_comparison_result": hash_comparison_result,
        "issuer": record["issuer"] if record else None,
        "issuer_name": issuer_name,
        "issuer_authorized": authorized if record else None,
        "blockchain_record_status": blockchain_record_status,
        "chain_id": chain_id,
        "network": str(chain_id),
        "network_name": network_name,
        "contract_address": contract_address,
        "transaction_hash": reg_tx,
        "block_number": block_number,
        "explorer_url": explorer_url,
        "ocr_confidence": analysis.get("ocr_confidence"),
        "extraction_method": analysis.get("extraction_method"),
        "verified_at": verified_at,
        "checks": checks,
        "duration_ms": elapsed,
        "field_analysis": field_comparison,
        "visual_tampering": visual_analysis,
        "transformation_analysis": transformation_advisory,
        "review_routing": review_routing,
        **analysis,
    }

    snapshot = dict(result)
    for forbidden in [
        "jwt", "token", "access_token", "refresh_token", "cookie", "cookies",
        "private_key", "secret", "password", "file_bytes", "data", "data_bytes",
        "issuer_signature", "raw_bytes", "raw_text"
    ]:
        snapshot.pop(forbidden, None)

    with connect() as conn:
        conn.execute("UPDATE verifications SET report_json=? WHERE id=?", (json.dumps(snapshot), check_id))

    return result

@app.post("/api/verify")
async def verify(user: User, file: UploadFile = File(...), reference: str = Form("")):
    if canonical_role(user["role"]) == ROLE_SYSTEM_ADMIN:
        raise HTTPException(403, "System administrators do not have certificate upload or verification permissions.")
    try:
        data, kind = await read_upload(file)
    except HTTPException as exc:
        if exc.status_code != 422:
            raise
        now_iso = datetime.now(timezone.utc).isoformat()
        file_name = getattr(file, "filename", None)
        file_size = getattr(file, "_read_bytes", None) or getattr(file, "size", None)
        with connect() as conn:
            cursor = conn.execute(
                "INSERT INTO verifications(user_id,reference,status,category,file_hash,registered_hash,issuer,checks,message,duration_ms,ai_status,"
                "file_name,file_size,verified_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (user["id"], None, "unable_to_authenticate", "INVALID_FILE", None, None, None,
                 json.dumps({"reference_found": False, "hash_matches": None, "issuer_approved": None, "active": None}),
                 exc.detail, 0.0, "unavailable", file_name, file_size, now_iso)
            )
            check_id = cursor.lastrowid
        report_url = f"/api/verifications/{check_id}/report.pdf"
        result = {
            "id": check_id,
            "report_url": report_url,
            "file_name": file_name,
            "file_size": file_size,
            "reference": None,
            "status": "unable_to_authenticate",
            "verification_status": "INVALID_FILE",
            "category": "INVALID_FILE",
            "label": "Invalid File",
            "message": exc.detail,
            "next_action": "Ensure the file is an unencrypted, valid PDF, PNG, or JPEG under the maximum size limit and try again.",
            "reason": exc.detail,
            "recipient_name": None,
            "course": None,
            "institution": None,
            "issue_date": None,
            "registered_at": None,
            "checks": {"reference_found": False, "hash_matches": None, "issuer_approved": None, "active": None},
            "ai": {"status": "unavailable", "label": "AI analysis unavailable", "score": None},
            "warnings": [],
            "fields": {"reference": None, "name": None, "course": None, "institution": None, "issue_date": None, "date_valid": False},
            "file_hash": None,
            "registered_hash": None,
            "hash_matches": None,
            "hash_comparison": "Cannot hash invalid file",
            "hash_comparison_result": "NOT_COMPARED",
            "issuer": None,
            "issuer_name": None,
            "issuer_authorized": None,
            "blockchain_record_status": "NOT_CHECKED",
            "chain_id": 1337,
            "network": "1337",
            "network_name": "Local development · chain 1337",
            "contract_address": None,
            "transaction_hash": None,
            "block_number": None,
            "explorer_url": None,
            "ocr_confidence": None,
            "extraction_method": None,
            "field_analysis": {"status": "unavailable", "explanation": "File is invalid or corrupted. Field comparison unavailable."},
            "visual_tampering": {"status": "unavailable", "accessible_description": "Visual tampering analysis unavailable on invalid file."},
            "transformation_analysis": {"status": "INSUFFICIENT_EVIDENCE", "advisory_outcome": "INSUFFICIENT_EVIDENCE", "headline": "Invalid File", "explanation": exc.detail},
            "review_routing": {"routing_outcome": "ANALYSIS_UNAVAILABLE", "headline": "Analysis Unavailable", "requires_human_review": False},
            "verified_at": now_iso,
            "duration_ms": 0.0,
        }
        with connect() as conn:
            conn.execute("UPDATE verifications SET report_json=? WHERE id=?", (json.dumps(result), check_id))
        return result
    return await run_in_threadpool(process_verification, data, kind, reference, user, file_name=file.filename, file_size=len(data))


def row_to_snapshot(row: dict) -> dict:
    if row.get("report_json"):
        try:
            snapshot = json.loads(row["report_json"])
            if isinstance(snapshot, dict):
                snapshot["id"] = row["id"]
                if row.get("verified_at"):
                    snapshot["verified_at"] = row["verified_at"]
                if row.get("file_name") and not snapshot.get("file_name"):
                    snapshot["file_name"] = row["file_name"]
                if row.get("file_size") is not None and snapshot.get("file_size") is None:
                    snapshot["file_size"] = row["file_size"]
                return snapshot
        except Exception:
            pass

    checks = {}
    if row.get("checks"):
        try:
            checks = json.loads(row["checks"])
        except Exception:
            checks = {}

    def parse_dict(val):
        if val and isinstance(val, str):
            try:
                return json.loads(val)
            except Exception:
                return {}
        return val if isinstance(val, dict) else {}

    cat = row.get("category") or "INCONCLUSIVE"
    return {
        "id": row["id"],
        "is_legacy": True,
        "legacy_note": "recorded before report snapshots were enabled",
        "reference": row.get("reference") or "N/A",
        "status": row.get("status") or "inconclusive",
        "verification_status": cat,
        "category": cat,
        "label": LABELS.get(cat, cat),
        "message": row.get("message") or "N/A",
        "next_action": CATEGORY_ACTIONS.get(cat, "Review the result details and consult the issuing institution."),
        "file_hash": row.get("file_hash") or "N/A",
        "registered_hash": row.get("registered_hash") or "N/A",
        "issuer": row.get("issuer") or "N/A",
        "issuer_name": "N/A",
        "issuer_authorized": checks.get("issuer_approved"),
        "hash_matches": checks.get("hash_matches"),
        "checks": checks,
        "contract_address": "N/A",
        "chain_id": "N/A",
        "network_name": "N/A",
        "transaction_hash": "N/A",
        "block_number": "N/A",
        "ocr_confidence": "N/A",
        "extraction_method": "N/A",
        "fields": {},
        "ai": {"status": row.get("ai_status") or "unavailable", "label": "N/A", "score": None},
        "field_analysis": parse_dict(row.get("field_analysis")),
        "visual_tampering": parse_dict(row.get("visual_tampering")),
        "transformation_analysis": parse_dict(row.get("transformation_analysis")),
        "review_routing": parse_dict(row.get("review_routing")),
        "file_name": row.get("file_name") or "N/A",
        "file_size": row.get("file_size"),
        "verified_at": row.get("verified_at") or row.get("created_at") or "N/A",
        "duration_ms": row.get("duration_ms"),
    }


@app.get("/api/verifications/report.pdf")
def batch_verification_report(user: User, ids: str = Query(...)):
    role = canonical_role(user["role"])
    if role in (ROLE_SYSTEM_ADMIN, ROLE_INSTITUTION_ADMIN):
        raise HTTPException(403, "Administrators do not have verification report permissions.")

    raw_ids = [s.strip() for s in (ids or "").split(",") if s.strip()]
    if not raw_ids:
        raise HTTPException(400, "Query parameter 'ids' is required.")
    if len(raw_ids) > 5:
        raise HTTPException(400, "Maximum of 5 verification reports per batch.")

    parsed_ids = []
    for s in raw_ids:
        try:
            parsed_ids.append(int(s))
        except ValueError:
            raise HTTPException(400, f"Invalid verification ID: {s}")

    snapshots = []
    with connect() as conn:
        for vid in parsed_ids:
            row = conn.execute("SELECT * FROM verifications WHERE id=?", (vid,)).fetchone()
            if not row or row["user_id"] != user["id"]:
                raise HTTPException(404, "Verification report not found.")
            snapshots.append(row_to_snapshot(dict(row)))

    pdf_bytes = build_batch_report_pdf(snapshots, verifier_email=user["email"])
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": 'attachment; filename="AuthenTra-Report-Batch.pdf"',
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/verifications/{id}/report.pdf")
def single_verification_report(id: int, user: User):
    role = canonical_role(user["role"])
    if role in (ROLE_SYSTEM_ADMIN, ROLE_INSTITUTION_ADMIN):
        raise HTTPException(403, "Administrators do not have verification report permissions.")

    with connect() as conn:
        row = conn.execute("SELECT * FROM verifications WHERE id=?", (id,)).fetchone()

    if not row or row["user_id"] != user["id"]:
        raise HTTPException(404, "Verification report not found.")

    snapshot = row_to_snapshot(dict(row))
    pdf_bytes = build_report_pdf(snapshot, verifier_email=user["email"])
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="AuthenTra-Report-{id}.pdf"',
            "Cache-Control": "no-store",
        },
    )


REGISTRATION_LOCK = threading.Lock()


def register_document(data, kind, reference, user, metadata_override=None, confirm_reference=False, file_hash_override=None):
    # Serialize duplicate checks and submission across legacy single uploads and queued jobs.
    with REGISTRATION_LOCK:
        with connect() as conn:
            latest = conn.execute("SELECT * FROM users WHERE id=?", (user["id"],)).fetchone()
        if latest is None:
            raise HTTPException(403, "The account is no longer available.")
        ensure_active(latest)
        return _register_document(
            data, kind, reference, dict(latest),
            metadata_override=metadata_override,
            confirm_reference=confirm_reference,
            file_hash_override=file_hash_override,
        )


def _persist_reference_preview(data, kind, reference, user_id):
    """Disabled under strict zero-file-retention policy: certificate previews are never stored on disk."""
    return False


def _register_document(data, kind, reference, user, metadata_override=None, confirm_reference=False, file_hash_override=None):
    role(user, "institution")
    ensure_active(user)
    if data:
        digest = compute_file_hash(data)
    elif file_hash_override:
        digest = normalize_sha256_hex(file_hash_override, allow_zero=False)
    else:
        raise HTTPException(422, "Certificate file data or validated SHA-256 hash is required.")

    if metadata_override and isinstance(metadata_override, dict):
        fields = dict(metadata_override)
        ocr_confidence = metadata_override.get("ocr_confidence")
        extraction_method = metadata_override.get("extraction_method") or "Confirmed by Institution Admin"
    else:
        analysis = analyze(data, kind)
        fields = analysis.get("fields", {})
        ocr_confidence = analysis.get("ocr_confidence")
        extraction_method = analysis.get("extraction_method")

    supplied_raw = (reference or "").strip()
    supplied_norm = None
    if supplied_raw:
        try:
            supplied_norm = normalize_reference(supplied_raw)
        except ValueError as exc:
            raise HTTPException(422, str(exc))

    extracted_raw = (fields.get("reference") or "").strip()
    extracted_norm = None
    if extracted_raw:
        try:
            extracted_norm = normalize_reference(extracted_raw)
        except ValueError:
            extracted_norm = None

    ref_candidate = supplied_norm or extracted_norm
    if not ref_candidate:
        raise HTTPException(422, "A certificate reference is required.")
    reference = ref_candidate

    # Check duplicate file hash across registrations before conflict/registration
    with connect() as conn:
        dup_global = conn.execute(
            "SELECT reference, issuer_id FROM registrations WHERE lower(file_hash)=lower(?) AND reference != ?",
            (digest, reference)
        ).fetchone()
        if dup_global:
            if dup_global["issuer_id"] == user["id"]:
                raise HTTPException(409, f"This file is already registered by your institution under ID {dup_global['reference']}.")
            raise HTTPException(409, f"This file is already registered under certificate ID {dup_global['reference']}.")

    # Detect conflict between manually entered ID and OCR-extracted ID unless confirmed via review
    if (
        supplied_norm
        and extracted_norm
        and supplied_norm != extracted_norm
        and not metadata_override
        and not confirm_reference
    ):
        raise HTTPException(
            409,
            f"Certificate ID conflict: manually entered ID '{supplied_norm}' differs from extracted document ID '{extracted_norm}'. Confirm the authoritative ID before registration."
        )

    chain = registry()
    try:
        if not chain.approved(user["wallet"]):
            raise HTTPException(403, "Your institution must be approved before registering certificates.")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503, f"The blockchain is unavailable: {exc}") from exc

    network_info = chain.get_network_info()
    canonical_meta = canonical_metadata_dict(fields)
    canonical_meta["certificate_reference"] = reference
    if canonical_meta.get("issue_date"):
        canonical_meta["issue_date"] = normalize_date(canonical_meta["issue_date"]) or canonical_meta["issue_date"]
    if not canonical_meta.get("institution_name"):
        canonical_meta["institution_name"] = fields.get("institution") or fields.get("institution_name") or user["name"]
    canonical_meta["extraction_method"] = extraction_method
    canonical_meta["ocr_confidence"] = ocr_confidence

    fields = {
        **fields,
        "reference": reference,
        "institution": canonical_meta["institution_name"],
        "issue_date": canonical_meta.get("issue_date") or fields.get("issue_date"),
    }

    metadata_commitment = compute_metadata_commitment(canonical_meta, reference, digest)
    committed_at = datetime.now(timezone.utc).isoformat()

    issuer_sig = None
    key_map = {k.lower(): v for k, v in (getattr(chain, "keys", {}) or {}).items()}
    wallet_key = key_map.get((user.get("wallet") or "").lower())
    if wallet_key:
        try:
            from eth_account.messages import encode_defunct
            from eth_account import Account
            acct = Account.from_key(wallet_key)
            if acct.address.lower() == (user.get("wallet") or "").lower():
                msg = encode_defunct(hexstr=metadata_commitment)
                issuer_sig = Account.sign_message(msg, wallet_key).signature.hex()
        except Exception:
            issuer_sig = None

    metadata_json = json.dumps(canonical_meta)

    # Idempotent checks in local database
    with connect() as conn:
        existing_ref = conn.execute("SELECT * FROM registrations WHERE reference=?", (reference,)).fetchone()
        if existing_ref:
            if existing_ref["file_hash"].lower() == digest and existing_ref["issuer_id"] == user["id"]:
                on_chain = chain.lookup(reference)
                if on_chain and on_chain["file_hash"].lower() == digest and on_chain["issuer"].lower() == user["wallet"].lower() and not on_chain["revoked"]:
                    audit(conn, user["id"], "register_idempotent", reference, existing_ref["transaction_hash"])
                    return {
                        "reference": reference,
                        "file_hash": digest,
                        "institution_name": user["name"],
                        "status": "registered",
                        "registration_status": "REGISTERED_ON_BLOCKCHAIN",
                        "transaction_hash": existing_ref["transaction_hash"],
                        "block_number": existing_ref["block_number"],
                        "gas_used": existing_ref["gas_used"],
                        "fee_wei": existing_ref["fee_wei"],
                        "network": existing_ref["network"] or str(network_info["chain_id"]),
                        "network_name": network_info["network_name"],
                        "contract_address": existing_ref["contract_address"] or chain.contract.address,
                        "registered_at": existing_ref["registered_at"],
                        "explorer_url": chain.get_explorer_url(existing_ref["transaction_hash"]),
                        "fields": fields,
                        "ocr_confidence": ocr_confidence,
                        "extraction_method": extraction_method,
                        "metadata_schema_version": FIELD_SCHEMA_VERSION,
                        "metadata_commitment": existing_ref["metadata_commitment"] or metadata_commitment,
                        "confirmed_metadata": canonical_meta,
                        "on_chain_verified": True,
                        "idempotent": True,
                    }
                elif on_chain is None:
                    # Database record exists from prior session, but not yet present on active blockchain.
                    # Proceed to register on-chain and sync the database record.
                    pass
                else:
                    raise HTTPException(409, "This certificate ID already exists on the blockchain with different parameters.")
            else:
                dup_file = conn.execute("SELECT reference FROM registrations WHERE issuer_id=? AND lower(file_hash)=lower(?) AND reference != ?", (user["id"], digest, reference)).fetchone()
                if dup_file:
                    raise HTTPException(409, f"This file is already registered by your institution under ID {dup_file['reference']}.")
                raise HTTPException(409, "This certificate ID already exists. IDs cannot be overwritten or reused.")

        dup_file = conn.execute("SELECT reference FROM registrations WHERE issuer_id=? AND lower(file_hash)=lower(?) AND reference != ?", (user["id"], digest, reference)).fetchone()
        if dup_file:
            raise HTTPException(409, f"This file is already registered by your institution under ID {dup_file['reference']}.")

    # Check on-chain lookup by hash and by reference
    if hasattr(chain, "lookup_by_hash"):
        on_chain_hash = chain.lookup_by_hash(digest)
        if on_chain_hash:
            if on_chain_hash.get("reference_hash") and on_chain_hash["reference_hash"] != reference_hash(reference).hex().lower():
                raise HTTPException(409, "This file hash is already registered on the blockchain under another certificate ID.")

    on_chain = chain.lookup(reference)
    if on_chain:
        if on_chain["file_hash"].lower() == digest and on_chain["issuer"].lower() == user["wallet"].lower() and not on_chain["revoked"]:
            # On-chain already exists with exact parameters; record locally
            with connect() as conn:
                conn.execute("""
                    INSERT INTO registrations(
                        reference, issuer_id, file_hash, transaction_hash, gas_used, fee_wei,
                        network, contract_address, block_number, registered_at, status, metadata,
                        metadata_schema_version, confirmed_metadata, metadata_commitment, issuer_signature, committed_at
                    ) VALUES(?, ?, ?, '0xidempotent', 0, '0', ?, ?, NULL, ?, 'REGISTERED_ON_BLOCKCHAIN', ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(reference) DO UPDATE SET
                        status='REGISTERED_ON_BLOCKCHAIN',
                        metadata_schema_version=excluded.metadata_schema_version,
                        confirmed_metadata=excluded.confirmed_metadata,
                        metadata_commitment=excluded.metadata_commitment,
                        issuer_signature=excluded.issuer_signature,
                        committed_at=excluded.committed_at
                """, (reference, user["id"], digest, str(network_info["chain_id"]), chain.contract.address, str(on_chain["registered_at"]), metadata_json,
                      FIELD_SCHEMA_VERSION, metadata_json, metadata_commitment, issuer_sig, committed_at))
                audit(conn, user["id"], "register_idempotent", reference, None)
            return {
                "reference": reference,
                "file_hash": digest,
                "institution_name": user["name"],
                "status": "registered",
                "registration_status": "REGISTERED_ON_BLOCKCHAIN",
                "transaction_hash": None,
                "network": str(network_info["chain_id"]),
                "network_name": network_info["network_name"],
                "contract_address": chain.contract.address,
                "registered_at": on_chain["registered_at"],
                "fields": fields,
                "ocr_confidence": ocr_confidence,
                "extraction_method": extraction_method,
                "metadata_schema_version": FIELD_SCHEMA_VERSION,
                "metadata_commitment": metadata_commitment,
                "issuer_signature": issuer_sig,
                "confirmed_metadata": canonical_meta,
                "on_chain_verified": True,
                "idempotent": True,
            }
        else:
            raise HTTPException(409, "This certificate ID already exists on the blockchain with different parameters.")

    # Real blockchain transaction + read-back verification
    transaction = safe_chain_action(lambda: chain.register_and_verify(reference, digest, user["wallet"]))
    if not transaction.get("on_chain_verified"):
        raise HTTPException(500, "On-chain verification could not confirm the certificate registration.")

    tx_hash = transaction.get("transaction_hash")
    with connect() as conn:
        conn.execute("""
            INSERT INTO registrations(
                reference, issuer_id, file_hash, transaction_hash, gas_used, fee_wei,
                network, contract_address, block_number, registered_at, status, metadata,
                metadata_schema_version, confirmed_metadata, metadata_commitment, issuer_signature, committed_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'REGISTERED_ON_BLOCKCHAIN', ?, ?, ?, ?, ?, ?)
            ON CONFLICT(reference) DO UPDATE SET
                file_hash=excluded.file_hash,
                transaction_hash=excluded.transaction_hash,
                gas_used=excluded.gas_used,
                fee_wei=excluded.fee_wei,
                network=excluded.network,
                contract_address=excluded.contract_address,
                block_number=excluded.block_number,
                registered_at=excluded.registered_at,
                status='REGISTERED_ON_BLOCKCHAIN',
                metadata=excluded.metadata,
                metadata_schema_version=excluded.metadata_schema_version,
                confirmed_metadata=excluded.confirmed_metadata,
                metadata_commitment=excluded.metadata_commitment,
                issuer_signature=excluded.issuer_signature,
                committed_at=excluded.committed_at
        """, (
            reference, user["id"], digest, tx_hash or "0xconfirmed", transaction.get("gas_used"),
            transaction.get("fee_wei"), str(network_info["chain_id"]), transaction.get("contract_address") or chain.contract.address,
            transaction.get("block_number"), str(transaction.get("registered_at")), metadata_json,
            FIELD_SCHEMA_VERSION, metadata_json, metadata_commitment, issuer_sig, committed_at
        ))
        audit(conn, user["id"], "register_confirmed", reference, tx_hash)

    explorer_url = chain.get_explorer_url(tx_hash)
    return {
        "reference": reference,
        "file_hash": digest,
        "institution_name": user["name"],
        "status": "registered",
        "registration_status": "REGISTERED_ON_BLOCKCHAIN",
        "transaction_hash": tx_hash,
        "block_number": transaction.get("block_number"),
        "gas_used": transaction.get("gas_used"),
        "fee_wei": transaction.get("fee_wei"),
        "network": str(network_info["chain_id"]),
        "network_name": network_info["network_name"],
        "contract_address": transaction.get("contract_address") or chain.contract.address,
        "registered_at": transaction.get("registered_at"),
        "explorer_url": explorer_url,
        "fields": fields,
        "ocr_confidence": ocr_confidence,
        "extraction_method": extraction_method,
        "metadata_schema_version": FIELD_SCHEMA_VERSION,
        "metadata_commitment": metadata_commitment,
        "issuer_signature": issuer_sig,
        "confirmed_metadata": canonical_meta,
        "on_chain_verified": True,
    }

@app.post("/api/certificates", status_code=201)
async def register(user: User, file: UploadFile = File(...), reference: str = Form(""), confirm_reference: bool = Form(False)):
    role(user, ROLE_INSTITUTION_ADMIN)
    data, kind = await read_upload(file)
    return await run_in_threadpool(register_document, data, kind, reference, user, confirm_reference=confirm_reference)

def require_issuer(user):
    role(user, ROLE_INSTITUTION_ADMIN)
    if not registry().approved(user["wallet"]):
        raise HTTPException(403, "Your institution must be approved on the blockchain before uploading certificates.")


@app.get("/api/uploads/limits")
def upload_limits(user: User, mode: Literal["verify", "register"] = "verify"):
    canon = canonical_role(user["role"])
    if canon == ROLE_SYSTEM_ADMIN:
        raise HTTPException(403, "System administrators do not have certificate upload permissions.")
    if mode == "register":
        role(user, ROLE_INSTITUTION_ADMIN)
        require_issuer(user)
    elif canon == ROLE_USER and mode != "verify":
        raise HTTPException(403, "Users cannot register certificates on the blockchain.")

    # Role-specific limits: five-file limit applies ONLY to ordinary USER accounts per batch.
    # It must NOT apply to INSTITUTION_ADMIN accounts.
    if canon == ROLE_USER:
        max_files = uploads.USER_FILES  # 5
        max_batch_bytes = uploads.USER_FILES * MAX_BYTES
    else:
        max_files = uploads.BULK_FILES  # Configurable institutional bulk limit (default 100)
        max_batch_bytes = uploads.BULK_BYTES

    return {
        "max_files": max_files,
        "max_file_bytes": MAX_BYTES,
        "max_batch_bytes": max_batch_bytes,
        "role": canon
    }


@app.get("/api/uploads")
def recent_uploads(user: User, mode: Literal["verify", "register"] = "verify"):
    with connect() as conn:
        jobs = conn.execute("SELECT id FROM upload_jobs WHERE user_id=? AND mode=? ORDER BY created_at DESC,rowid DESC LIMIT 10", (user["id"], mode)).fetchall()
    return [uploads.snapshot(job["id"], user) for job in jobs]

@app.post("/api/uploads", status_code=202)
async def upload_batch(user: User, files: list[UploadFile] = File(...), references: str = Form("[]"), mode: str = Form("verify")):
    canon = canonical_role(user["role"])
    if canon == ROLE_SYSTEM_ADMIN:
        raise HTTPException(403, "System administrators do not have certificate upload or registration permissions.")
    if mode not in ("verify", "register"):
        raise HTTPException(422, "Choose verification or registration.")
    if mode == "register":
        role(user, ROLE_INSTITUTION_ADMIN)
        await run_in_threadpool(require_issuer, user)
    elif canon == ROLE_USER and mode != "verify":
        raise HTTPException(403, "Users cannot register certificates on the blockchain.")

    # Role-specific limits: five-file limit applies ONLY to ordinary USER accounts per batch.
    # It must NOT apply to INSTITUTION_ADMIN accounts.
    if canon == ROLE_USER:
        limit = uploads.USER_FILES  # 5
        batch_bytes_limit = uploads.USER_FILES * MAX_BYTES
    else:
        limit = uploads.BULK_FILES  # Configurable institutional bulk limit (default 100)
        batch_bytes_limit = uploads.BULK_BYTES

    try:
        if not 1 <= len(files) <= limit:
            if canon == ROLE_USER:
                raise HTTPException(422, f"Users can upload a maximum of {uploads.USER_FILES} certificate files per batch. Remove extra files to continue.")
            else:
                raise HTTPException(422, f"Institutions can upload between 1 and {limit} files per batch.")
        try:
            ids = json.loads(references)
            if ids == [] and mode == "verify":
                ids = [""] * len(files)
            if not isinstance(ids, list) or len(ids) != len(files) or not all(isinstance(v, str) and len(v) <= 64 for v in ids):
                raise ValueError()
        except (ValueError, TypeError):
            raise HTTPException(422, "Supply one certificate reference per file.")
        items, total = [], 0
        for file, reference in zip(files, ids):
            data = await file.read(MAX_BYTES + 1)
            total += len(data)
            if total > batch_bytes_limit:
                raise HTTPException(413, "The batch exceeds its total size limit. No files were queued.")
            kind, error = None, None
            try:
                kind = await run_in_threadpool(uploads.validate_file, data, file.filename, file.content_type)
                if reference.strip():
                    reference = normalize_reference(reference)
                else:
                    reference = ""
            except ValueError as exc:
                error = str(exc)
            items.append(((file.filename or "Unnamed file")[:255], reference, data, kind, error))
        job = await run_in_threadpool(uploads.create_job, user, mode, items)
        return await run_in_threadpool(uploads.snapshot, job, user)
    finally:
        for file in files:
            await file.close()

@app.post("/api/certificates/bulk", status_code=202)
async def bulk(user: User, files: list[UploadFile] = File(...), references: str = Form(...)):
    role(user, ROLE_INSTITUTION_ADMIN)
    return await upload_batch(user, files, references, "register")

@app.get("/api/uploads/{job}")
def upload_status(job: str, user: User):
    return uploads.snapshot(job, user)

@app.get("/api/uploads/{job}/report")
def upload_report(job: str, user: User):
    batch = uploads.snapshot(job, user)
    return Response(uploads.csv_report(batch), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="authentra-batch-{batch["id"]}.csv"'})

class ReviewAction(BaseModel):
    action: Literal["approve", "reject"]
    reference: str = ""
    name: str | None = None
    course: str | None = None
    institution: str | None = None
    issue_date: str | None = None
    grade: str | None = None

@app.post("/api/uploads/{job}/items/{item_id}/review")
def review_upload_item(job: str, item_id: int, body: ReviewAction, user: User):
    role(user, ROLE_INSTITUTION_ADMIN)
    return uploads.review_item(job, item_id, user, body.action, body.model_dump())

@app.post("/api/uploads/{job}/items/{item_id}/retry")
def retry_upload_item(job: str, item_id: int, user: User):
    role(user, ROLE_INSTITUTION_ADMIN)
    return uploads.retry_item(job, item_id, user)

@app.get("/api/certificates")
def certificates(user: User):
    canonical = canonical_role(user["role"])
    if canonical == ROLE_USER:
        raise HTTPException(403, "Your account is not authorized to view the certificate registry.")
    role(user, ROLE_INSTITUTION_ADMIN, ROLE_SYSTEM_ADMIN)
    with connect() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT r.*, u.name AS issuer_name FROM registrations r JOIN users u ON u.id=r.issuer_id" +
            (" WHERE issuer_id=?" if canonical == ROLE_INSTITUTION_ADMIN else "") +
            " ORDER BY created_at DESC",
            (user["id"],) if canonical == ROLE_INSTITUTION_ADMIN else ()
        )]
    chain = registry()
    net_info = chain.get_network_info()
    active_contract = net_info.get("contract_address") or getattr(getattr(chain, "contract", None), "address", None)
    for row in rows:
        record = chain.lookup(row["reference"])
        row["revoked"] = record["revoked"] if record else None
        row["issuer_approved"] = chain.approved(record["issuer"]) if record else None
        row["on_chain_verified"] = record is not None and record["file_hash"].lower() == row["file_hash"].lower()
        if record is None:
            row["sync_status"] = "MISSING_ON_CHAIN"
        elif record["file_hash"].lower() != row["file_hash"].lower():
            row["sync_status"] = "HASH_MISMATCH_ON_CHAIN"
        elif row.get("contract_address") and active_contract and row["contract_address"].lower() != active_contract.lower():
            row["sync_status"] = "CONTRACT_MISMATCH"
        else:
            row["sync_status"] = "SYNCHRONIZED"
        row["explorer_url"] = chain.get_explorer_url(row.get("transaction_hash"))
        if row.get("metadata"):
            try:
                row["metadata"] = json.loads(row["metadata"])
            except Exception:
                pass
    return rows


def reconcile_chain_and_db(chain=None) -> dict:
    """Inspect SQLite registrations against the active blockchain contract and report/reconcile drift."""
    chain = chain or registry()
    net_info = chain.get_network_info()
    active_contract = net_info.get("contract_address") or getattr(getattr(chain, "contract", None), "address", None)
    chain_id = str(net_info.get("chain_id") or "")
    summary = {
        "contract_address": active_contract,
        "network": chain_id,
        "total_db_records": 0,
        "synchronized": 0,
        "missing_on_chain": [],
        "hash_mismatches": [],
        "updated_records": 0,
        "discovered_on_chain": 0,
    }
    with connect() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM registrations").fetchall()]
        summary["total_db_records"] = len(rows)
        for row in rows:
            ref = row["reference"]
            rec = chain.lookup(ref)
            if rec is None:
                summary["missing_on_chain"].append({
                    "reference": ref,
                    "db_file_hash": row["file_hash"],
                    "db_contract_address": row.get("contract_address"),
                })
                if row.get("status") == "REGISTERED_ON_BLOCKCHAIN":
                    conn.execute(
                        "UPDATE registrations SET status='MISSING_ON_CHAIN' WHERE reference=?",
                        (ref,)
                    )
                    summary["updated_records"] += 1
            elif rec["file_hash"].lower() != row["file_hash"].lower():
                summary["hash_mismatches"].append({
                    "reference": ref,
                    "db_file_hash": row["file_hash"],
                    "on_chain_file_hash": rec["file_hash"],
                })
            else:
                summary["synchronized"] += 1
                if row.get("status") != "REGISTERED_ON_BLOCKCHAIN" or (active_contract and row.get("contract_address") != active_contract):
                    conn.execute(
                        "UPDATE registrations SET status='REGISTERED_ON_BLOCKCHAIN', contract_address=COALESCE(?, contract_address), network=COALESCE(?, network) WHERE reference=?",
                        (active_contract, chain_id or None, ref)
                    )
                    summary["updated_records"] += 1
    return summary


@app.post("/api/admin/reconcile")
def admin_reconcile(user: User, request: Request):
    role(user, ROLE_SYSTEM_ADMIN)
    chain = registry()
    result = reconcile_chain_and_db(chain)
    ip = request.client.host if request.client else "local"
    with connect() as conn:
        audit(
            conn,
            user["id"],
            "reconcile_chain_db",
            reference=result.get("contract_address"),
            details=f"Synchronized: {result['synchronized']}, missing_on_chain: {len(result['missing_on_chain'])}, mismatches: {len(result['hash_mismatches'])}",
            ip_address=ip,
        )
    return result

@app.post("/api/certificates/{reference}/revoke")
def revoke(reference: str, user: User, request: Request):
    role(user, ROLE_INSTITUTION_ADMIN)
    try:
        reference = normalize_reference(reference)
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    chain = registry()
    record = chain.lookup(reference)
    if not record:
        raise HTTPException(404, "Certificate not found.")
    if record["issuer"].lower() != user.get("wallet", "").lower():
        raise HTTPException(403, "Only the issuing institution can revoke this certificate.")
    transaction = safe_chain_action(lambda: chain.revoke(reference, user["wallet"]))
    ip = request.client.host if request.client else "local"
    with connect() as conn:
        audit(conn, user["id"], "revoke", reference, transaction["transaction_hash"], details=f"Certificate {reference} revoked by issuer {user.get('name')}", ip_address=ip)
    return {"status": "revoked", **transaction}

class ConfirmMetadataRequest(BaseModel):
    reference: str
    recipient_name: str | None = None
    course: str | None = None
    institution_name: str | None = None
    issue_date: str | None = None
    grade: str | None = None

@app.post("/api/certificates/confirm-metadata")
def confirm_metadata(body: ConfirmMetadataRequest, user: User):
    role(user, ROLE_INSTITUTION_ADMIN)
    raw_dict = body.model_dump()
    canonical = canonical_metadata_dict(raw_dict)
    if not canonical.get("institution_name"):
        canonical["institution_name"] = user["name"]
    ref = body.reference.strip().upper()
    try:
        ref = normalize_reference(ref)
    except ValueError as exc:
        raise HTTPException(422, str(exc))

    dummy_hash = "00" * 32
    commitment = compute_metadata_commitment(canonical, ref, dummy_hash)
    return {
        "reference": ref,
        "schema_version": FIELD_SCHEMA_VERSION,
        "canonical_fields": canonical,
        "commitment_preview": commitment,
        "confirmed_by": user["email"],
        "status": "READY_FOR_REGISTRATION",
    }

class ReviewDecisionRequest(BaseModel):
    reference: str
    decision: Literal["CONFIRM_VERIFIED", "FLAG_ALTERED", "REQUEST_REUPLOAD", "DISMISS"]
    reason: str
    item_id: int | None = None
    evidence_snapshot: dict | None = None

@app.post("/api/reviews/decision")
def post_review_decision(body: ReviewDecisionRequest, user: User):
    canon = canonical_role(user["role"])
    if canon not in (ROLE_INSTITUTION_ADMIN, ROLE_SYSTEM_ADMIN):
        raise HTTPException(403, "Only approved institution administrators and system administrators can submit review decisions.")
    return record_review_decision(
        reference=body.reference,
        user=user,
        decision=body.decision,
        reason=body.reason,
        item_id=body.item_id,
        evidence_snapshot=body.evidence_snapshot,
    )

@app.get("/api/reviews/history/{reference}")
def get_reviews_for_reference(reference: str, user: User):
    canon = canonical_role(user["role"])
    if canon not in (ROLE_INSTITUTION_ADMIN, ROLE_SYSTEM_ADMIN):
        raise HTTPException(403, "Only authorized administrators can inspect reviewer decision logs.")
    return get_review_history(reference, user)

@app.delete("/api/storage/previews/{reference}")
def delete_reference_preview(reference: str, user: User):
    canon = canonical_role(user["role"])
    if canon not in (ROLE_INSTITUTION_ADMIN, ROLE_SYSTEM_ADMIN):
        raise HTTPException(403, "Not authorized to delete reference assets.")
    with connect() as conn:
        row = conn.execute("SELECT * FROM reference_assets WHERE reference=?", (reference,)).fetchone()
        if not row:
            raise HTTPException(404, "Reference preview asset not found.")
        if canon == ROLE_INSTITUTION_ADMIN and row["issuer_id"] != user["id"]:
            raise HTTPException(403, "Institutions can only delete their own reference preview assets.")
        preview_path = Path(row["preview_path"])
        if not preview_path.is_absolute():
            preview_path = ROOT / preview_path
        if preview_path.exists():
            preview_path.unlink(missing_ok=True)
        conn.execute("DELETE FROM reference_assets WHERE reference=?", (reference,))
    return {"status": "deleted", "reference": reference}

class Approval(BaseModel):
    approved: bool | None = None
    status: Literal["APPROVED", "REJECTED", "SUSPENDED", "REVOKED", "RESTORED"] | None = None
    reason: str | None = Field(default=None, max_length=1000)

class Institution(Signup):
    wallet: str = Field(pattern=r"^0x[0-9a-fA-F]{40}$")
    institution_reference: str = Field(min_length=3, max_length=200)
    verification_info: str = Field(min_length=10, max_length=2000)

@app.get("/api/institutions")
def institutions(user: User):
    role(user, ROLE_SYSTEM_ADMIN)
    with connect() as conn:
        rows = [public_user(r) for r in conn.execute("SELECT * FROM users WHERE role IN ('INSTITUTION_ADMIN','institution') ORDER BY id DESC")]
        chain = registry()
        for r in rows:
            r["approved"] = r["approval_status"] == "APPROVED" and chain.approved(r["wallet"])
            latest = conn.execute(
                "SELECT action, created_at FROM audit WHERE user_id=? OR reference=? ORDER BY id DESC LIMIT 1",
                (r["id"], r.get("wallet"))
            ).fetchone()
            if latest:
                act = latest["action"].replace("_", " ").capitalize()
                r["latest_activity"] = f"{act} ({latest['created_at']})"
                r["latest_activity_at"] = latest["created_at"]
            else:
                r["latest_activity"] = f"Application submitted ({r.get('created_at', '—')})"
                r["latest_activity_at"] = r.get("created_at")
    return rows

def create_institution(body):
    from web3 import Web3
    if not Web3.is_address(body.wallet) or int(body.wallet, 16) == 0 or len(body.password) < 12 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", body.email.strip()) or len(body.name.strip()) < 2 or len(body.institution_reference.strip()) < 3 or len(body.verification_info.strip()) < 10:
        raise HTTPException(422, "Provide institution name, official email, registration reference, verification details, a nonzero wallet and a password of at least 12 characters.")
    wallet = Web3.to_checksum_address(body.wallet)
    valid_dom, clean_email, domain, domain_err = domains.validate_institution_domain(body.email)
    if not valid_dom:
        raise HTTPException(422, domain_err)

    ver_data = email_verification.create_email_verification(clean_email)
    with connect() as conn:
        try:
            conn.execute(
                """
                INSERT INTO users(email,name,password,role,wallet,institution_reference,verification_info,approval_status,institution_domain,email_verified)
                VALUES(?,?,?,?,?,?,?,'PENDING_APPROVAL',?,0)
                """,
                (clean_email, body.name.strip(), password_hash(body.password), ROLE_INSTITUTION_ADMIN, wallet, body.institution_reference.strip(), body.verification_info.strip(), domain)
            )
            audit(conn, None, "institution_application", wallet, details=f"New institution application for {clean_email}")
        except sqlite3.IntegrityError:
            raise HTTPException(409, "This email or wallet is already registered.")
    res = {
        "message": "Application submitted. Your institution is PENDING_APPROVAL. An administrator must verify your details and configure your signer before approval.",
        "approval_status": "PENDING_APPROVAL",
        "institution_domain": domain,
        "email_verified": False,
        "verification_sent": True
    }
    if DEMO:
        res["demo_verification_code"] = ver_data["code"]
        res["demo_verification_token"] = ver_data["token"]
    return res

@app.post("/api/auth/institution-signup", status_code=201)
def institution_signup(body: Institution):
    return create_institution(body)

@app.post("/api/institutions", status_code=201)
def add_institution(body: Institution, user: User, request: Request):
    role(user, ROLE_SYSTEM_ADMIN)
    result = create_institution(body)
    ip = request.client.host if request.client else "local"
    with connect() as conn:
        audit(conn, user["id"], "add_institution", reference=body.wallet, details=f"Admin added institution {body.name.strip()}", ip_address=ip)
    return result

@app.post("/api/institutions/{institution_id}/approval")
def approve(institution_id: int, body: Approval, user: User, request: Request):
    role(user, ROLE_SYSTEM_ADMIN)
    with connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE id=? AND role IN ('INSTITUTION_ADMIN','institution')", (institution_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Institution not found.")
    institution = dict(row)

    if user["id"] == institution_id or (user.get("wallet") and institution.get("wallet") and user.get("wallet", "").lower() == institution.get("wallet", "").lower()):
        raise HTTPException(403, "Institutions cannot approve or alter their own authorization.")

    status = body.status
    if status == "RESTORED":
        status = "APPROVED"
    elif not status and body.approved is not None:
        status = "APPROVED" if body.approved else "SUSPENDED"

    if status not in ("APPROVED", "REJECTED", "SUSPENDED", "REVOKED"):
        raise HTTPException(422, "Supply a valid approval status (APPROVED, REJECTED, SUSPENDED, REVOKED, or RESTORED).")

    reason = (body.reason or "").strip()
    if not reason:
        reason = f"Administrative decision by {user.get('email', 'admin')}: set status to {status}."

    from web3 import Web3
    wallet_addr = institution.get("wallet")
    if not wallet_addr or not Web3.is_address(wallet_addr):
        raise HTTPException(422, "Institution does not have a valid Ethereum wallet address.")

    chain = registry()
    approved = (status == "APPROVED")
    transaction = safe_chain_action(lambda: chain.set_issuer(wallet_addr, approved))

    ip = request.client.host if request.client else "local"
    with connect() as conn:
        conn.execute("UPDATE users SET approval_status=?, review_notes=? WHERE id=?", (status, reason, institution_id))
        audit(
            conn,
            user["id"],
            "issuer_" + status.lower(),
            reference=institution["wallet"],
            transaction_hash=transaction.get("transaction_hash"),
            details=f"Admin {user['email']} set institution '{institution['name']}' (ID: {institution_id}) to {status}. Reason: {reason}",
            ip_address=ip
        )
    return {
        "approved": approved,
        "approval_status": status,
        "review_notes": reason,
        "institution_id": institution_id,
        "institution_name": institution["name"],
        **transaction
    }

@app.get("/api/admin/institutions/{institution_id}/history")
def admin_institution_history(institution_id: int, user: User):
    role(user, ROLE_SYSTEM_ADMIN)
    with connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE id=? AND role IN ('INSTITUTION_ADMIN','institution')", (institution_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Institution not found.")
        inst = dict(row)
        inst_data = public_user(inst)
        chain = registry()
        wallet = inst.get("wallet")
        try:
            onchain_ok = chain.approved(wallet) if wallet else False
        except Exception:
            onchain_ok = False
        inst_data["onchain_approved"] = onchain_ok
        inst_data["approved"] = inst["approval_status"] == "APPROVED" and onchain_ok

        # Certificate registrations submitted by that institution
        registrations = [dict(r) for r in conn.execute(
            """
            SELECT r.*
            FROM registrations r
            WHERE r.issuer_id=?
            ORDER BY r.created_at DESC
            """,
            (institution_id,)
        )]
        for reg in registrations:
            rec = chain.lookup(reg["reference"])
            reg["revoked"] = rec["revoked"] if rec else False
            reg["on_chain_verified"] = rec is not None and rec["file_hash"].lower() == reg["file_hash"].lower()
            reg["explorer_url"] = chain.get_explorer_url(reg.get("transaction_hash"))
            reg["status_label"] = "REVOKED" if reg["revoked"] else ("ACTIVE" if reg["on_chain_verified"] else "UNVERIFIED")
            if reg.get("metadata"):
                try:
                    reg["metadata"] = json.loads(reg["metadata"])
                except Exception:
                    pass

        # Revocations, status changes, and relevant audit events
        audit_events = [dict(a) for a in conn.execute(
            """
            SELECT a.*, u.name AS actor_name, u.email AS actor_email
            FROM audit a
            LEFT JOIN users u ON u.id = a.user_id
            WHERE a.user_id=? OR (a.reference IS NOT NULL AND a.reference=?) OR a.reference IN (SELECT reference FROM registrations WHERE issuer_id=?)
            ORDER BY a.id DESC LIMIT 200
            """,
            (institution_id, inst.get("wallet") or "", institution_id)
        )]
        for event in audit_events:
            tx = event.get("transaction_hash")
            event["explorer_url"] = chain.get_explorer_url(tx) if tx else None
            event["is_onchain"] = bool(tx)

        return {
            "institution": inst_data,
            "registrations": registrations,
            "audit_events": audit_events
        }

@app.get("/api/audit")
def audit_log(user: User):
    canonical = canonical_role(user["role"])
    if canonical == ROLE_USER:
        raise HTTPException(403, "Your account is not authorized for this action.")
    with connect() as conn:
        if canonical == ROLE_SYSTEM_ADMIN:
            return [dict(r) for r in conn.execute(
                """
                SELECT a.*, u.name AS actor, u.email AS actor_email, u.role AS actor_role
                FROM audit a
                LEFT JOIN users u ON a.user_id=u.id
                ORDER BY a.id DESC LIMIT 300
                """
            )]
        else:
            return [dict(r) for r in conn.execute(
                """
                SELECT a.*, u.name AS actor
                FROM audit a
                JOIN users u ON a.user_id=u.id
                WHERE a.user_id=?
                ORDER BY a.id DESC LIMIT 200
                """,
                (user["id"],)
            )]

@app.get("/api/admin/verifications")
def admin_verifications(
    user: User,
    date_from: str | None = None,
    date_to: str | None = None,
    result: str | None = None,
    user_id: str | None = None,
    reference: str | None = None
):
    role(user, ROLE_SYSTEM_ADMIN)
    chain = registry()
    query = """
        SELECT v.id, v.user_id, u.name AS user_name, u.email AS user_email,
               v.reference, v.status, v.category, v.file_hash, v.registered_hash,
               COALESCE(v.issuer, r_iss.wallet) AS issuer,
               COALESCE(iss.name, r_iss.name) AS issuer_name,
               r.transaction_hash,
               v.duration_ms, v.ai_status, v.message, v.created_at
        FROM verifications v
        LEFT JOIN users u ON u.id = v.user_id
        LEFT JOIN registrations r ON r.reference = v.reference
        LEFT JOIN users r_iss ON r_iss.id = r.issuer_id
        LEFT JOIN users iss ON lower(iss.wallet) = lower(v.issuer)
        WHERE 1=1
    """
    params = []
    if date_from:
        query += " AND v.created_at >= ?"
        params.append(date_from)
    if date_to:
        query += " AND v.created_at <= ?"
        params.append(date_to + " 23:59:59" if len(date_to) == 10 else date_to)
    if result and result != "all":
        query += " AND (v.status = ? OR v.category = ?)"
        params.extend([result, result])
    if user_id:
        query += " AND (CAST(v.user_id AS TEXT) LIKE ? OR lower(u.email) LIKE ? OR lower(u.name) LIKE ?)"
        term = f"%{user_id.lower().strip()}%"
        params.extend([term, term, term])
    if reference:
        query += " AND lower(v.reference) LIKE ?"
        params.append(f"%{reference.lower().strip()}%")

    query += " ORDER BY v.id DESC LIMIT 500"

    with connect() as conn:
        rows = [dict(r) for r in conn.execute(query, params)]

    for row in rows:
        email_part = f" ({row['user_email']})" if row.get("user_email") else ""
        row["user_identifier"] = f"User #{row['user_id']}{email_part}" if row.get("user_id") else "Anonymous / Unauthenticated"
        row["explorer_url"] = chain.get_explorer_url(row.get("transaction_hash"))
        row["verification_timestamp"] = row.get("created_at")
        row["processing_outcome"] = row.get("category") or row.get("status")
        row["transaction_reference"] = row.get("transaction_hash")
        if not row.get("issuer_name") and row.get("issuer"):
            row["issuer_name"] = f"Wallet {row['issuer'][:8]}...{row['issuer'][-6:]}"
        if not row.get("message"):
            if row.get("category") == "VERIFIED":
                row["message"] = "Certificate verified and active on blockchain"
            elif row.get("category") == "POSSIBLE_TAMPERING_OR_FILE_MISMATCH":
                row["message"] = "File hash does not match registered on-chain digest"
            elif row.get("category") == "REVOKED":
                row["message"] = "Certificate was revoked by the issuing authority"
            elif row.get("category") == "NOT_REGISTERED_OR_INCONCLUSIVE":
                row["message"] = "Certificate reference not found on the blockchain registry"
            elif row.get("category") == "INVALID_FILE":
                row["message"] = "Unsupported file format, corrupted payload, or unreadable document"
            elif row.get("category") == "ISSUER_NOT_AUTHORIZED":
                row["message"] = "Issuing institution is not authorized on the smart contract"
            else:
                row["message"] = "Verification could not be conclusively determined"
        row["failure_reason"] = row["message"] if row.get("category") != "VERIFIED" else None

    return rows

@app.get("/api/admin/certificates")
def admin_certificates(user: User):
    role(user, ROLE_SYSTEM_ADMIN)
    return certificates(user)

@app.get("/api/admin/audit")
def admin_audit(user: User):
    role(user, ROLE_SYSTEM_ADMIN)
    return audit_log(user)

@app.get("/api/evaluation")
def evaluation(user: User):
    result = {}
    for key, filename in [("model", "model-metrics.json"), ("system", "system-metrics.json")]:
        path = ROOT / ".local" / filename
        result[key] = json.loads(path.read_text()) if path.exists() else None
    return result

@app.get("/api/samples/{filename}")
def sample(filename: str):
    if not DEMO or filename not in {"original.pdf", "modified.pdf", "unregistered.pdf", "revoked.pdf", "scan.png"}:
        raise HTTPException(404, "Sample not found.")
    path = ROOT / "samples" / filename
    if not path.exists():
        raise HTTPException(404, "Run the sample setup script first.")
    return FileResponse(path, filename=filename)

from .upload_transport import UploadTransport
app.add_middleware(UploadTransport, authenticate=current_user)

if (ROOT / "dist").exists():
    app.mount("/", StaticFiles(directory=ROOT / "dist", html=True), name="frontend")
