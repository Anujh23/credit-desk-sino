# Quick Rupee Loan CreditDesk (Sino)

Credit desk for Sino's credit managers: loan calculator, customer history, and employment, payslip and bank statement checks.

## Project structure
```
credit-desk-sino/
├── app.py               ← FastAPI backend (all routes)
├── database.py          ← PostgreSQL operations
├── scoring.py           ← Credit scoring rules
├── domain_rules.py      ← Free-email rejects and staffing / employer watch list
├── domain_lists/        ← Free and disposable email provider lists
├── payslip_check.py     ← Payslip Check (MCC API)
├── bsa.py               ← Bank Statement Analyser (MCC API)
├── requirements.txt
├── .env                 ← Settings (not in git)
└── static/              ← Page, logo, favicon, map areas
```

## Setup

1. Install: `pip install -r requirements.txt`
2. Create `.env`:
   ```
   DATABASE_URL=<postgresql url>
   JWT_SECRET=<long random text>

   BSA_API_URL=<MCC address ending /v1/bsa/analyze>
   BSA_API_KEY=<MCC key>
   DOMAIN_API_URL=<MCC address ending /v1/domain/check>
   DOMAIN_API_KEY=<MCC key>
   PAYSLIP_API_URL=<MCC address ending /v1/payslip/check>
   PAYSLIP_API_KEY=<MCC key>
   ```
   The addresses have no default in the code, so set all of them on Render too.
3. Start: `python -m uvicorn app:app --host 127.0.0.1 --port 8005`
4. Open http://127.0.0.1:8005

Restart the server after changing `.env`.

## Tabs

| Tab | What it does |
|---|---|
| Loan Calculator | Interest, processing fee and repayment |
| Customer Behavior | Behaviour score from past loans |
| Domain Verification | Checks a work email's domain against the company. Free and disposable emails are rejected before the paid call. Staffing firms and watch-list employers show a warning. A domain under 1 year old is always High Risk. |
| BSA | Bank statement PDF to Excel report |
| Payslip Check | Genuine / Needs Review / Probably Fake / Fake, with the checks, UAN / PF number and salary figures. Never shown as Genuine if the salary figures could not be read. |
| Liveness Check | Link to send to the customer (https://sinolocationverify.netlify.app/). They take a selfie with the map, address and time printed on it and send it back on WhatsApp. Nothing is saved in this desk. |
| Serviceable Map | Areas in `static/data/serviceable_areas.json` |
| Not Eligible Professions | Restricted professions |
| Credit Analyser | Customer search, score and sanction amount, PD form |

## When an API fails

Domain Verification and Payslip Check show the credit manager a general message. The real cause is in the server log.

| Message | Meaning |
|---|---|
| API not listed. | The API address or key is missing in `.env` |
| ... is not available right now. Please try again later. | Wrong key, low balance, timeout, or an unexpected reply |
