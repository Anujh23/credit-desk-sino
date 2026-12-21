"""Payslip Check — sends the payslip PDF to the MCC payslip API and returns its result.

Reply fields used by the page: verdict (GENUINE / NEEDS_REVIEW / PROBABLY_FAKE / FAKE), confidence,
summary, red_flags, looks_fine, unlocked, checks, ids, payslips, metadata.
"""
import logging
import os

import requests

logger = logging.getLogger(__name__)

VERDICTS = {"GENUINE", "NEEDS_REVIEW", "PROBABLY_FAKE", "FAKE"}
# Shown to the credit team; the real cause goes to the server log
NOT_LISTED = "API not listed."
UNAVAILABLE = "Payslip check is not available right now. Please try again later."


class PayslipError(Exception):
    def __init__(self, status: int, message: str, code: str = ""):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


def check_payslip(pdf_bytes: bytes, password: str, filename: str) -> dict:
    """Return the payslip API's result, or raise PayslipError."""
    # read at call time — app.py runs load_dotenv() after its imports
    url = os.getenv("PAYSLIP_API_URL", "").strip()
    key = os.getenv("PAYSLIP_API_KEY", "").strip()
    if not url or not key:
        logger.error("Payslip check: PAYSLIP_API_URL or PAYSLIP_API_KEY is not set")
        raise PayslipError(503, NOT_LISTED)
    try:
        resp = requests.post(
            url,
            headers={"Authorization": f"Bearer {key}"},
            files={"file": (filename, pdf_bytes, "application/pdf")},
            data={"password": password} if password else {},
            timeout=120,
        )
        data = resp.json()
    except (requests.exceptions.RequestException, ValueError):
        logger.exception("Payslip check failed")
        raise PayslipError(503, UNAVAILABLE)

    err = data.get("error") if isinstance(data, dict) else None
    if not resp.ok or err or not isinstance(data, dict):
        code = err.get("code", "") if isinstance(err, dict) else ""
        message = err.get("message", "") if isinstance(err, dict) else ""
        # Problems with the uploaded file are for the credit manager to fix, so they see the message.
        # Never pass a 401 / 402 / 5xx on: those are ours, and a 401 would log the user out in the UI.
        if resp.status_code in (400, 413, 415, 422) and message:
            raise PayslipError(resp.status_code, message, code)
        logger.error("Payslip check: provider returned HTTP %s: %s", resp.status_code, resp.text[:300])
        raise PayslipError(502, UNAVAILABLE)

    if data.get("verdict") not in VERDICTS or not isinstance(data.get("checks"), list):
        logger.error("Payslip check: unexpected reply, verdict=%r, fields %s", data.get("verdict"), sorted(data))
        raise PayslipError(502, UNAVAILABLE)

    # Never call a payslip genuine when its salary figures could not be read (scan, photo)
    data["figures_checked"] = any(s.get("gross") and s.get("net_pay") for s in data.get("payslips") or [])
    if data["verdict"] == "GENUINE" and not data["figures_checked"]:
        data["verdict"] = "NEEDS_REVIEW"
    return data
