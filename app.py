from fastapi import FastAPI, Request, UploadFile, File, Form, Query
from fastapi.concurrency import run_in_threadpool
import logging
from fastapi.responses import JSONResponse, HTMLResponse, FileResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
import requests
import re
import os
import jwt
import tempfile
import socket
import ipaddress
from urllib.parse import urlparse, unquote
from datetime import datetime, timezone, timedelta
from dotenv import load_dotenv
from scoring import calculate_sanction
from domain_rules import check_domain
from payslip_check import check_payslip, PayslipError
from bsa import analyze_statement as bsa_analyze, BsaError
from database import (search_customer, list_products, process_uploaded_files,
                       calculate_behavior_score, init_db, verify_user, get_user, log_activity,
                       insert_credit_analysis, update_credit_analysis_pd)

load_dotenv()

logger = logging.getLogger(__name__)

app = FastAPI(docs_url=None, redoc_url=None)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://credit-desk-sino.onrender.com"],
    allow_methods=["*"],
    allow_headers=["*"],
)


app.mount("/static", StaticFiles(directory="static"), name="static")

@app.get("/health")
def health():
    return {"status": "ok"}

JWT_SECRET = os.getenv("JWT_SECRET", "")
JWT_EXPIRY_HOURS = 12


def get_current_user(request: Request) -> str:
    """Extract username from JWT in Authorization header. Returns 'anonymous' if missing/invalid."""
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        try:
            payload = jwt.decode(auth_header[7:], JWT_SECRET, algorithms=["HS256"])
            return payload.get("sub", "anonymous")
        except Exception:
            pass
    return "anonymous"


def track(request: Request, action: str, details: str = None):
    """Log user activity with IP address."""
    username = get_current_user(request)
    ip = request.client.host if request.client else None
    try:
        log_activity(username, action, details, ip)
    except Exception as e:
        # Activity logging must never break the user's request
        logger.warning(f"Activity log failed for {action}: {e}")


# Paths reachable without a valid JWT — everything else under /api (and /calculate) requires login
PUBLIC_API_PATHS = {"/api/auth/login", "/api/auth/verify"}


@app.middleware("http")
async def enforce_login(request: Request, call_next):
    path = request.url.path
    if (path.startswith("/api/") or path == "/calculate") and path not in PUBLIC_API_PATHS:
        if get_current_user(request) == "anonymous":
            return JSONResponse(content={"error": "Session expired. Please log in again."}, status_code=401)
    return await call_next(request)


# ─── Auth Routes ─────────────────────────────────────────────

@app.post("/api/auth/login")
async def auth_login(request: Request):
    body = await request.json()
    username = body.get("username", "").strip()
    password = body.get("password", "")
    if not username or not password:
        return JSONResponse(content={"error": "Username and password required"}, status_code=400)
    user = verify_user(username, password)
    if not user:
        return JSONResponse(content={"error": "Invalid username or password"}, status_code=401)
    payload = {
        "sub": user["username"],
        "role": user["role"],
        "exp": datetime.now(timezone.utc) + timedelta(hours=JWT_EXPIRY_HOURS),
        "iat": datetime.now(timezone.utc),
    }
    token = jwt.encode(payload, JWT_SECRET, algorithm="HS256")
    log_activity(username, "LOGIN", "JWT login", request.client.host if request.client else None)
    return {"token": token, "username": user["username"], "role": user["role"]}


@app.post("/api/auth/refresh")
async def auth_refresh(request: Request):
    """Sliding session: swap a still-valid token for a fresh JWT_EXPIRY_HOURS one.

    The frontend calls this while the CM is active (token older than 30 min), so
    an active user is never logged out; only JWT_EXPIRY_HOURS of inactivity is.
    enforce_login has already rejected missing/expired tokens. A member removed
    from the users table gets 401 here and the frontend logs them out.
    """
    username = get_current_user(request)
    user = get_user(username)
    if not user:
        return JSONResponse(content={"error": "Session expired. Please log in again."}, status_code=401)
    now = datetime.now(timezone.utc)
    token = jwt.encode({
        "sub": user["username"],
        "role": user["role"],
        "exp": now + timedelta(hours=JWT_EXPIRY_HOURS),
        "iat": now,
    }, JWT_SECRET, algorithm="HS256")
    return {"token": token}


@app.post("/api/auth/verify")
async def auth_verify(request: Request):
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return JSONResponse(content={"valid": False}, status_code=401)
    try:
        payload = jwt.decode(auth_header[7:], JWT_SECRET, algorithms=["HS256"])
        return {"valid": True, "username": payload["sub"], "role": payload["role"]}
    except jwt.ExpiredSignatureError:
        return JSONResponse(content={"valid": False, "error": "Token expired"}, status_code=401)
    except jwt.InvalidTokenError:
        return JSONResponse(content={"valid": False, "error": "Invalid token"}, status_code=401)


# ─── Page Routes ─────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def index():
    with open(os.path.join("static", "index.html"), encoding="utf-8") as f:
        return HTMLResponse(content=f.read())


# ─── Loan Calculator ─────────────────────────────────────────

@app.post("/calculate")
async def calculate(request: Request):
    data = await request.json()
    track(request, "LOAN_CALCULATE", f"Amount: {data.get('loan_amount')}")
    loan_amount = data["loan_amount"]
    start_date = datetime.strptime(data["start_date"], "%Y-%m-%d")
    end_date = datetime.strptime(data["end_date"], "%Y-%m-%d")
    interest_rate = data["interest_rate"]
    processing_fee = data["processing_fee"]

    days = (end_date - start_date).days
    if days <= 0:
        return JSONResponse(content={"detail": "End date must be after start date"}, status_code=400)

    interest_amount = loan_amount * (interest_rate / 100) * days
    gst_on_processing_fee = processing_fee * 0.18
    total_fees = processing_fee + gst_on_processing_fee
    disbursed_amount = loan_amount - total_fees
    total_repayment = loan_amount + interest_amount

    return {
        "loan_amount": round(loan_amount, 2),
        "disbursed_amount": round(disbursed_amount, 2),
        "days": days,
        "interest_rate": interest_rate,
        "interest_amount": round(interest_amount, 2),
        "processing_fee": round(processing_fee, 2),
        "gst_on_processing_fee": round(gst_on_processing_fee, 2),
        "total_fees": round(total_fees, 2),
        "total_repayment": round(total_repayment, 2)
    }


# ─── Credit Analyser Routes ───────────────────────────────

@app.post("/api/analyze-credit")
async def analyze_credit(request: Request):
    try:
        data = await request.json()
        track(request, "CREDIT_ANALYSIS", f"Income: {data.get('monthly_income')}, CIBIL: {data.get('cibil')}")
        required = ['monthly_income', 'fixed_obligations', 'cibil', 'cibil_overdue', 'emi_loan', 'payday_running', 'residence_type', 'enach_bounce']
        for f in required:
            if f not in data:
                return JSONResponse(content={"error": f"Missing field: {f}"}, status_code=400)
        processed = {
            'monthly_income': int(data['monthly_income']),
            'fixed_obligations': int(data['fixed_obligations']),
            'cibil': int(data['cibil']),
            'cibil_overdue': int(data['cibil_overdue']),
            'emi_loan': int(data['emi_loan']),
            'payday_running': int(data['payday_running']),
            'residence_type': str(data['residence_type']).lower(),
            'enach_bounce': int(data['enach_bounce']),
            'docs_collected': int(data.get('docs_collected', 0)),
        }

        # Validate input ranges — reject if out of bounds
        rejection_reasons = []
        if not (300 <= processed['cibil'] <= 900):
            rejection_reasons.append('CIBIL Score out of range')
        if processed['cibil_overdue'] > 10:
            rejection_reasons.append('Too many CIBIL Overdues')
        if processed['emi_loan'] > 10:
            rejection_reasons.append('Too many Active EMI/Loans')
        if processed['payday_running'] > 10:
            rejection_reasons.append('Too many Running Payday Loans')
        if processed['enach_bounce'] > 10:
            rejection_reasons.append('Too many eNACH Bounces')

        username = get_current_user(request)
        lead_id = str(data.get('lead_id') or '').strip()[:50] or None

        if rejection_reasons:
            # Log rejected analysis to DB
            try:
                row_id = insert_credit_analysis({
                    'created_by': username,
                    'lead_id': lead_id,
                    'monthly_salary': processed['monthly_income'],
                    'cibil_score': processed['cibil'],
                    'cibil_overdue': processed['cibil_overdue'],
                    'active_emi': processed['emi_loan'],
                    'payday_loans': processed['payday_running'],
                    'residence_type': processed['residence_type'],
                    'enach_bounces': processed['enach_bounce'],
                    'status': 'Cannot be Approved',
                    'worthiness_score': 0,
                    'obligation_pct': 0,
                    'sanction_pct_min': 0, 'sanction_pct_max': 0,
                    'sanction_min': 0, 'sanction_max': 0,
                })
            except Exception as e:
                logger.warning(f"Failed to log credit analysis: {e}")
                row_id = None

            return {
                'analysis_id': row_id,
                'approval_status': 'Cannot be Approved',
                'customer_worthiness': 0,
                'max_score': 10.0,
                'obligation_ratio': 0,
                'sanction_amount_range': '₹0',
                'sanction_percentage': {'min': 0, 'max': 0},
                'rejection_reasons': rejection_reasons
            }

        result = calculate_sanction(processed)

        # Parse sanction range for DB storage
        sanction_min = result.get('sanction_percentage', [0, 0])[0]
        sanction_max = result.get('sanction_percentage', [0, 0])[1]
        # Parse sanction amount range (e.g. "₹12,000 - ₹15,000")
        amounts = re.findall(r'[\d,]+', result.get('sanction_amount_range', ''))
        s_min = int(amounts[0].replace(',', '')) if len(amounts) >= 1 else 0
        s_max = int(amounts[1].replace(',', '')) if len(amounts) >= 2 else s_min

        try:
            row_id = insert_credit_analysis({
                'created_by': username,
                'lead_id': lead_id,
                'monthly_salary': processed['monthly_income'],
                'cibil_score': processed['cibil'],
                'cibil_overdue': processed['cibil_overdue'],
                'active_emi': processed['emi_loan'],
                'payday_loans': processed['payday_running'],
                'residence_type': processed['residence_type'],
                'enach_bounces': processed['enach_bounce'],
                'status': result['decision'],
                'worthiness_score': round(result['final_score'], 1),
                'obligation_pct': round(result['obligation_ratio'], 1),
                'sanction_pct_min': round(sanction_min, 2),
                'sanction_pct_max': round(sanction_max, 2),
                'sanction_min': s_min,
                'sanction_max': s_max,
            })
        except Exception as e:
            logger.warning(f"Failed to log credit analysis: {e}")
            row_id = None

        return {
            'analysis_id': row_id,
            'approval_status': result['decision'],
            'customer_worthiness': round(result['final_score'], 1),
            'max_score': 10.0,
            'obligation_ratio': round(result['obligation_ratio'], 1),
            'sanction_amount_range': result['sanction_amount_range'],
            'sanction_percentage': {
                'min': round(result['sanction_percentage'][0], 2),
                'max': round(result['sanction_percentage'][1], 2)
            }
        }
    except ValueError as e:
        return JSONResponse(content={"error": f"Invalid input values: {str(e)}"}, status_code=400)
    except Exception as e:
        return JSONResponse(content={"error": f"Server error: {str(e)}"}, status_code=500)


@app.post("/api/update-pd-details")
async def update_pd_details(request: Request):
    """Update PD details on an existing credit analysis row."""
    try:
        data = await request.json()
        analysis_id = data.get('analysis_id')
        if not analysis_id:
            return JSONResponse(content={"error": "Missing analysis_id"}, status_code=400)

        track(request, "PD_UPDATE", f"Analysis ID: {analysis_id}, Customer: {data.get('customer_name')}")

        def parse_num(val):
            """Strip commas, dashes, currency symbols — return float or None."""
            if val is None: return None
            cleaned = str(val).replace(',', '').replace('₹', '').replace('-', '').strip()
            try: return float(cleaned) if cleaned else None
            except ValueError: return None

        sanction_amount = parse_num(data.get('sanction_amount'))
        admin_fee = parse_num(data.get('admin_fee'))
        roi = parse_num(data.get('roi'))
        repay = data.get('repayment_date') or None

        days_raw = str(data.get('num_days', '') or '').replace('Days', '').replace('days', '').replace('-', '').strip()
        try: num_days = int(days_raw) if days_raw else None
        except ValueError: num_days = None

        pd_data = {
            'customer_name': data.get('customer_name') or None,
            'location': data.get('location') or None,
            'case_type': data.get('case_type') or None,
            'contact_number': data.get('contact_number') or None,
            'home_address': data.get('home_address') or None,
            'office_address': data.get('office_address') or None,
            'salary_bank': data.get('salary_bank') or None,
            'sanction_amount': sanction_amount,
            'roi': roi,
            'admin_fee': admin_fee,
            'repayment_date': repay,
            'num_days': num_days,
            'pd_location_time': data.get('pd_location_time') or None,
            'verification_type': data.get('verification_type') or None,
            'remarks': data.get('remarks') or None,
        }

        updated = update_credit_analysis_pd(analysis_id, pd_data)
        if updated:
            return {"success": True, "message": "PD details saved"}
        else:
            return JSONResponse(content={"error": "Analysis record not found"}, status_code=404)

    except Exception as e:
        return JSONResponse(content={"error": f"Server error: {str(e)}"}, status_code=500)


# ─── Customer Insights Routes ────────────────────────────────

@app.get("/api/ci-databases")
async def ci_databases():
    """List all customer insight product databases."""
    try:
        products = list_products()
        return {"databases": products}
    except Exception as e:
        return JSONResponse(content={"error": str(e)}, status_code=500)


@app.post("/api/ci-search")
async def ci_search(request: Request):
    """Search records by PAN, Name, or Mobile across all products."""
    data = await request.json()
    track(request, "CI_SEARCH", f"PAN: {data.get('pan')}, Name: {data.get('name')}, Mobile: {data.get('mobile')}")
    if not any([data.get("pan"), data.get("name"), data.get("mobile")]):
        return JSONResponse(content={"error": "At least one search parameter required"}, status_code=400)
    try:
        result = search_customer(pan=data.get("pan"), name=data.get("name"), mobile=data.get("mobile"))
        return result
    except Exception as e:
        return JSONResponse(content={"error": str(e)}, status_code=500)


@app.post("/api/behavior-score")
async def behavior_score(request: Request):
    """Calculate customer behavior score from loan history."""
    data = await request.json()
    track(request, "BEHAVIOR_SCORE", f"PAN: {data.get('pan')}, Name: {data.get('name')}, Mobile: {data.get('mobile')}")
    if not any([data.get("pan"), data.get("name"), data.get("mobile")]):
        return JSONResponse(content={"error": "Provide PAN, name, or mobile to search"}, status_code=400)
    try:
        result = calculate_behavior_score(pan=data.get("pan"), name=data.get("name"), mobile=data.get("mobile"))
        return result
    except Exception as e:
        return JSONResponse(content={"error": str(e)}, status_code=500)


@app.post("/api/ci-upload")
async def ci_upload(request: Request, disbursed: UploadFile = File(...), collection: UploadFile = File(...)):
    """Upload disbursed and collection CSV files."""
    track(request, "CI_UPLOAD", f"Files: {disbursed.filename}, {collection.filename}")
    import pandas as pd
    from io import StringIO, BytesIO

    def read_file(f_content, filename):
        ext = filename.lower().rsplit(".", 1)[-1] if "." in filename else ""
        if ext in ("xlsx", "xls"):
            return pd.read_excel(BytesIO(f_content), dtype=str)
        for enc in ("utf-8", "utf-8-sig", "latin-1", "cp1252"):
            try:
                return pd.read_csv(StringIO(f_content.decode(enc)), dtype=str)
            except UnicodeDecodeError:
                continue
        raise ValueError(f"Cannot decode {filename}")

    try:
        disbursed_content = await disbursed.read()
        collection_content = await collection.read()
        disbursed_df = read_file(disbursed_content, disbursed.filename)
        collection_df = read_file(collection_content, collection.filename)
        loan_col = disbursed_df.iloc[0].get("Loan No") or disbursed_df.iloc[0].get("Loan_No") or ""
        product = str(loan_col).strip()[:3].upper() or "UNK"
        result = process_uploaded_files(disbursed_df, collection_df, product)
        return {
            "success": True,
            "product": result["product"],
            "message": f"{result['product']}: {result['disbursed_inserted']} disbursed, {result['collection_inserted']} collection records processed"
        }
    except Exception as e:
        return JSONResponse(content={"error": str(e)}, status_code=500)


@app.post("/api/ci-export")
async def ci_export(request: Request):
    """Export records to CSV."""
    import pandas as pd
    data = await request.json()
    records = data.get("records", [])
    if not records:
        return JSONResponse(content={"error": "No records to export"}, status_code=400)
    try:
        df = pd.DataFrame(records)
        path = os.path.join(tempfile.gettempdir(), "ci_export.csv")
        df.to_csv(path, index=False)
        return FileResponse(path, media_type="text/csv", filename="customer_export.csv")
    except Exception as e:
        return JSONResponse(content={"error": str(e)}, status_code=500)


# ─── Domain / Work-Email Verification (MCC API) ─────────────

DOMAIN_API_KEY = os.getenv("DOMAIN_API_KEY", "").strip()
DOMAIN_API_URL = os.getenv("DOMAIN_API_URL", "").strip()
DOMAIN_RESULT_FIELDS = ("verdict", "domain", "checks")  # without these the result card would be wrong


def _domain_age_days(registered) -> int | None:
    """Days since the registration date (YYYY-MM-DD), None if it isn't known."""
    try:
        return (datetime.now(timezone.utc).date() - datetime.strptime(str(registered)[:10], "%Y-%m-%d").date()).days
    except ValueError:
        return None


# Shown to the credit team instead of provider / key details; the real cause goes to the server log
DOMAIN_NOT_LISTED = "API not listed."
DOMAIN_UNAVAILABLE = "Domain verification is not available right now. Please try again later."


@app.post("/api/verify-domain")
async def verify_domain(request: Request):
    """Verify a work email's domain against a company name via the MCC API.

    Confirms whether an applicant's work email genuinely belongs to their
    claimed employer (domain match + MX + domain age) — an employer-authenticity
    signal for the credit manager.
    """
    data = await request.json()
    email = (data.get("email") or "").strip()
    company = (data.get("company") or "").strip()
    if not email or "@" not in email:
        track(request, "VERIFY_DOMAIN", f"email={email or '-'} company={company or '-'}")
        return JSONResponse(content={"error": "Enter a valid work email address."}, status_code=400)

    # Local rules first (generic / disposable provider, staffing company).
    # A reject skips the paid API, so it costs nothing.
    local = check_domain(email, company)
    rule = f" rule={local['level']}:{local['rule']}" if local else ""
    track(request, "VERIFY_DOMAIN", f"email={email} company={company or '-'}{rule}")
    if local and local["level"] == "reject":
        return JSONResponse(content={
            "verdict": "REJECT",
            "email": email,
            "company": company,
            "domain": email.rsplit("@", 1)[1].strip().lower(),
            "local_check": local,
            "api_called": False,
        })

    if not DOMAIN_API_KEY or not DOMAIN_API_URL:
        logger.error("Domain verification: DOMAIN_API_URL or DOMAIN_API_KEY is not set")
        return JSONResponse(content={"error": DOMAIN_NOT_LISTED}, status_code=503)
    body = {"email": email}
    if company:
        body["company"] = company
    try:
        resp = requests.post(
            DOMAIN_API_URL,
            json=body,
            headers={
                "Authorization": f"Bearer {DOMAIN_API_KEY}",
                "Content-Type": "application/json",
            },
            timeout=90,
        )
        result = resp.json()
        if not resp.ok or not isinstance(result, dict) or result.get("error") or result.get("success") is False:
            # Never pass the provider's status on: a 401 for our key would log the user out in the UI
            logger.error("Domain verification: provider returned HTTP %s: %s", resp.status_code, resp.text[:300])
            return JSONResponse(content={"error": DOMAIN_UNAVAILABLE}, status_code=502)
        missing = [f for f in DOMAIN_RESULT_FIELDS if not result.get(f)]
        if missing:
            logger.error("Domain verification: reply is missing %s, got fields %s", missing, sorted(result))
            return JSONResponse(content={"error": DOMAIN_UNAVAILABLE}, status_code=502)
        result["age_days"] = _domain_age_days(result.get("domain_registered"))  # drives the under-1-year rule
        if local:
            result["local_check"] = local  # "review" warning, shown on top of the API verdict
        return JSONResponse(content=result)
    except Exception:
        logger.exception("Domain verification failed")
        return JSONResponse(content={"error": DOMAIN_UNAVAILABLE}, status_code=503)


# ─── Payslip Check (MCC API) ─────────────────────────────────

@app.post("/api/payslip-check")
async def payslip_check(request: Request, file: UploadFile = File(...), password: str = Form("")):
    """Check an uploaded payslip PDF for tampering via the MCC payslip API."""
    track(request, "PAYSLIP_CHECK", f"file={file.filename}")
    pdf_bytes = await file.read()
    if b"%PDF" not in pdf_bytes[:1024]:
        return JSONResponse(content={"error": "Upload the payslip as a PDF."}, status_code=400)
    if len(pdf_bytes) > 20 * 1024 * 1024:
        return JSONResponse(content={"error": "PDF is larger than 20 MB."}, status_code=400)
    try:
        # keep the slow API call off the event loop so other users aren't blocked
        return await run_in_threadpool(check_payslip, pdf_bytes, password, file.filename or "payslip.pdf")
    except PayslipError as e:
        return JSONResponse(content={"error": e.message, "needs_password": e.code == "password_required",
                                     "not_payslip": e.code == "not_payslip"}, status_code=e.status)


# ─── BSA (Bank Statement Analyser) ───────────────────────────

@app.post("/api/bsa")
async def bsa_analyse(request: Request, file: UploadFile = File(...), password: str = Form("")):
    """Analyse a bank statement PDF and return the Excel report.

    Success replies with the .xlsx bytes (Content-Disposition attachment) so the
    frontend can offer a download; failures reply with JSON {"error": ...}.
    """
    track(request, "BSA", f"file={file.filename}")
    pdf_bytes = await file.read()
    if b"%PDF" not in pdf_bytes[:1024]:
        return JSONResponse(content={"error": "Upload the bank statement as a PDF."}, status_code=400)
    if len(pdf_bytes) > 10 * 1024 * 1024:  # BSA API limit
        return JSONResponse(content={"error": "PDF is larger than 10 MB."}, status_code=400)
    try:
        # the BSA API can take a while on long statements — keep it off the event loop
        xlsx = await run_in_threadpool(bsa_analyze, pdf_bytes, password, file.filename or "statement.pdf")
    except BsaError as e:
        body = {"error": e.message}
        if e.needs_password:
            body["needs_password"] = True
        return JSONResponse(content=body, status_code=e.status)
    except Exception as e:
        logger.exception("BSA analysis failed")
        return JSONResponse(content={"error": f"BSA analysis failed: {e}"}, status_code=500)
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.splitext(file.filename or "statement")[0]).strip("_") or "statement"
    return Response(content=xlsx,
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{stem}_BSA.xlsx"'})


def _is_public_host(hostname: str) -> bool:
    """SSRF guard: True only if every resolved IP for hostname is a public address."""
    try:
        infos = socket.getaddrinfo(hostname, None)
    except Exception:
        return False
    if not infos:
        return False
    for info in infos:
        try:
            ip_obj = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        if (ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local
                or ip_obj.is_reserved or ip_obj.is_multicast or ip_obj.is_unspecified):
            return False
    return True


def _proxy_msg(text: str, status: int = 200):
    return HTMLResponse(
        content='<div style="font:14px system-ui,sans-serif;padding:24px;color:#64748b;text-align:center;">' + text + '</div>',
        status_code=status,
    )


@app.get("/api/site-proxy")
async def site_proxy(request: Request, url: str = Query(default="")):
    """Fetch a company website server-side and re-serve it WITHOUT X-Frame-Options,
    injecting <base href> so its relative assets load from the real domain. Lets the
    Domain Verification preview show sites that block iframe embedding.

    SSRF-guarded: only public http(s) hosts on standard ports. Note: redirects are
    followed by requests; the initial host is validated (residual redirect/DNS-rebind
    risk is acceptable for this internal CM tool). JS-heavy SPA sites may render partially.
    """
    target = unquote(url or "").strip()
    parsed = urlparse(target)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return _proxy_msg("Invalid URL.", 400)
    if parsed.port and parsed.port not in (80, 443):
        return _proxy_msg("Only standard web ports are allowed.", 400)
    if not _is_public_host(parsed.hostname):
        return _proxy_msg("This host is not allowed.", 400)
    try:
        resp = requests.get(
            target,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                "Accept-Encoding": "gzip, deflate",
                "Upgrade-Insecure-Requests": "1",
                "Sec-Fetch-Dest": "document",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "none",
                "Sec-Fetch-User": "?1",
            },
            timeout=15,
            stream=True,
        )
    except requests.exceptions.RequestException:
        return _proxy_msg("Could not reach the site. Use the <b>Open</b> button to view it live.")

    status = resp.status_code
    ctype = resp.headers.get("Content-Type", "")
    if "text/html" not in ctype.lower():
        resp.close()
        return _proxy_msg("This site didn't return a viewable page. Use the <b>Open</b> button.")

    raw = b""
    for chunk in resp.iter_content(65536):
        raw += chunk
        if len(raw) > 4_000_000:  # cap ~4MB
            break
    resp.close()
    html = raw.decode(resp.encoding or "utf-8", errors="replace")

    # Enterprise bot-shields (Akamai/Cloudflare/Imperva) reject server-side fetches.
    # Show a clean fallback instead of their raw "Access Denied" page.
    sniff = html[:4000].lower()
    block_sigs = ("edgesuite.net", "you don't have permission to access", "access denied",
                  "attention required", "request unsuccessful", "incapsula",
                  "just a moment", "/cdn-cgi/")
    if status >= 400 or any(s in sniff for s in block_sigs):
        return _proxy_msg("This site blocks automated preview (bot protection). "
                          "Click <b>Open</b> to view it live in a new tab.")

    # Drop page-level CSP / X-Frame meta that could block rendering when re-served
    html = re.sub(
        r'<meta[^>]+http-equiv=["\']?(content-security-policy|x-frame-options)["\']?[^>]*>',
        "", html, flags=re.IGNORECASE)
    # Inject <base> so relative CSS/images/fonts resolve to the real domain
    base_tag = '<base href="' + parsed.scheme + '://' + parsed.netloc + '/">'
    if re.search(r"<head[^>]*>", html, flags=re.IGNORECASE):
        html = re.sub(r"(<head[^>]*>)", lambda m: m.group(1) + base_tag, html, count=1, flags=re.IGNORECASE)
    else:
        html = base_tag + html

    return HTMLResponse(content=html, status_code=200)


@app.on_event("startup")
async def startup():
    """Initialize database tables and connection pool on app startup."""
    init_db()


if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="127.0.0.1", port=5000, reload=True)
