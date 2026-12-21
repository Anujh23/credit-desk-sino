"""BSA (Bank Statement Analyser) — sends a statement PDF to the MCC BSA API
and returns the Excel report the API generates (format=xlsx)."""
import os

import requests


class BsaError(Exception):
    def __init__(self, status: int, message: str, needs_password: bool = False):
        super().__init__(message)
        self.status = status
        self.message = message
        self.needs_password = needs_password


def analyze_statement(pdf_bytes: bytes, password: str, filename: str) -> bytes:
    """Return the Excel report from the BSA API, or raise BsaError."""
    # read at call time — app.py runs load_dotenv() after its imports
    url = os.getenv("BSA_API_URL", "").strip()
    key = os.getenv("BSA_API_KEY", "").strip()
    if not key or not url:
        raise BsaError(500, "BSA API not configured on server.")
    form = {"format": "xlsx"}
    if password:
        form["password"] = password
    try:
        resp = requests.post(
            url,
            headers={"Authorization": f"Bearer {key}"},
            files={"file": (filename, pdf_bytes, "application/pdf")},
            data=form,
            timeout=180,
        )
    except requests.exceptions.Timeout:
        raise BsaError(504, "BSA service took too long to respond — try again.")
    except requests.exceptions.ConnectionError:
        raise BsaError(503, "Cannot connect to the BSA service.")

    if resp.status_code < 300 and resp.content[:2] == b"PK":  # xlsx is a zip
        return resp.content

    try:
        data = resp.json()
    except ValueError:
        raise BsaError(502, f"BSA service returned an unreadable response (HTTP {resp.status_code}).")
    if resp.status_code < 300:
        raise BsaError(502, "BSA API sent data instead of an Excel file — Excel export (format=xlsx) isn't live on the API yet.")

    err = data.get("error") if isinstance(data, dict) else None
    code = (err.get("code") if isinstance(err, dict) else "") or ""
    msg = (err.get("message") if isinstance(err, dict) else err) or f"BSA analysis failed (HTTP {resp.status_code})."
    if resp.status_code == 401:
        # never pass a 401 through — the frontend treats it as our own session expiring
        raise BsaError(502, "BSA API key was rejected — check BSA_API_KEY on the server.")
    if resp.status_code == 402:
        raise BsaError(402, "BSA account balance is exhausted — recharge the BSA account to continue.")
    status = resp.status_code if 400 <= resp.status_code < 500 else 502
    raise BsaError(status, str(msg), needs_password="password" in f"{code} {msg}".lower())
