"""Local rules for Domain Verification, run BEFORE the paid Harbor call.

check_domain(email, company) returns None (no rule hit: go to Harbor) or a dict:
    level   "reject" -> show a red result and skip Harbor (no ₹2 charge)
            "review" -> still call Harbor, show an amber warning, never Authentic
    rule    "disposable" | "generic" (reject)
            | "staffing" | "watch_employer" | "free_list" | "staffing_keyword" (review)
    title   short label for the verdict header
    reason  one or two sentences for the credit manager
    matched the list entry or firm that matched

Lists live in domain_lists/ (generic providers are hand-checked; the free and
disposable lists are public lists, see each file's header).

Policy (2026-12-11): only free / disposable email providers are rejected.
Manpower / HR / recruitment firms (STAFFING_FIRMS) and the employers the credit
team listed (WATCH_EMPLOYERS) are a watch list: the CM gets a warning.
"""
import re
from pathlib import Path

LIST_DIR = Path(__file__).resolve().parent / "domain_lists"


def _load(name: str) -> frozenset:
    path = LIST_DIR / name
    if not path.exists():
        print(f"[domain_rules] list missing: {path}")
        return frozenset()
    with open(path, encoding="utf-8") as f:
        return frozenset(
            line.strip().lower() for line in f
            if line.strip() and not line.lstrip().startswith("#")
        )


GENERIC = _load("generic_email_providers.txt")
DISPOSABLE = _load("disposable_email_domains.txt")
FREE_LIST = _load("free_email_domains.txt")

# (display name, email/website domains, name phrases matched in the Company field)
# Domains checked 2026-12-10: each one exists and receives mail. "Likely" ones
# (hays.co.in, geniusconsultant.com, weavings.in, v5global.com, multirecruit.com,
# hireglocal.com, alliancerecruitmentagency.com) were confirmed only from
# third-party listings. Ontrack HR's domain could not be confirmed, so it is
# matched by name only.
STAFFING_FIRMS = [
    ("TeamLease Services", ["teamlease.com"], ["teamlease", "team lease"]),
    ("Quess Corp", ["quesscorp.com"], ["quess"]),
    ("Randstad India", ["randstad.in"], ["randstad"]),
    ("Adecco India", ["adecco.com", "adecco.co.in"], ["adecco"]),
    ("ManpowerGroup India", ["manpowergroup.co.in"], ["manpowergroup", "manpower group"]),
    ("ABC Consultants", ["abcconsultants.in"], ["abc consultants"]),
    ("Kelly Services", ["kellyservices.com", "kellyocg.com"], ["kelly services", "kellyocg", "persolkelly"]),
    ("Michael Page", ["michaelpage.co.in"], ["michael page"]),
    ("Hays India", ["hays.co.in"], ["hays specialist recruitment", "hays india"]),
    ("Allegis Group", ["allegisgroup.com", "teksystems.com", "aerotek.com"], ["allegis", "teksystems", "aerotek"]),
    ("Genius Consultants (Genius HRTech)", ["geniusconsultant.com", "geniushrtech.com"], ["genius consultants", "genius hrtech"]),
    ("ALP Consulting", ["alp.consulting", "alpconsulting.in"], ["alp consulting"]),
    ("Spectrum Talent Management", ["stmpl.co.in"], ["spectrum talent"]),
    ("Alliance Recruitment Agency", ["alliancerecruitmentagency.com"], ["alliance recruitment"]),
    ("Weavings Manpower Solutions", ["weavings.in"], ["weavings manpower"]),
    ("Team Management Services", ["tmservices.co.in"], ["team management services"]),
    ("V5 Global", ["v5global.com"], ["v5 global"]),
    ("Ontrack HR Services", [], ["ontrack hr"]),
    ("Multi Recruit", ["multirecruit.com"], ["multi recruit", "multirecruit"]),
    ("Hire Glocal", ["hireglocal.com"], ["hire glocal", "hireglocal"]),
    # Other large Indian staffing firms (not on the CM's list)
    ("CIEL HR", ["cielhr.com"], ["ciel hr"]),
    ("Innovsource", ["innovsource.com", "innov.in"], ["innovsource"]),
    ("Careernet", ["careernet.in"], ["careernet"]),
    ("Xpheno", ["xpheno.com"], ["xpheno"]),
]

# Employers from the credit team's list (CM list, 2026-12-10). These are not
# staffing firms, so the warning text stays neutral. Adecco and TeamLease from the
# same list are in STAFFING_FIRMS. Only Exela and Zen3 could be found online
# (domains checked: both receive mail); the rest are matched by company name only.
# (display name, email/website domains, regex patterns run on the normalised name:
# lower case, punctuation and pvt / ltd / private / limited / M/s removed)
WATCH_EMPLOYERS = [
    ("Richemed Biolabs", [], [r"\brichemed\b", r"\briche med biolabs?\b"]),
    ("Tech 4 Enterprises", [], [r"\btech ?4 enterprises?\b"]),
    ("Exotic Aspire", [], [r"\bexotic aspire\b"]),
    ("Zen3 Information / Zen3 Infosolutions", ["zen3tech.com"], [r"\bzen3\b", r"\bzen 3 info"]),
    # Name is too generic for a partial match: only the exact name is flagged
    ("Infotech Technology", [], [r"^infotech technolog(y|ies)$"]),
    ("GDH Digital", [], [r"\bgdh digital\b"]),
    ("Dark Horse Enterprises", [], [r"\bdark ?horse enterprises?\b"]),
    ("Exela Technologies", ["exelatech.com"], [r"\bexela\b"]),
    ("Axle Information Technology Services", [], [r"\baxle information\b"]),
]


def _index(rows, plain_phrases: bool):
    """-> ({domain: firm}, frozenset of domains, [(compiled name pattern, firm)])."""
    by_domain = {d: name for name, domains, _ in rows for d in domains}
    patterns = [
        (re.compile(r"\b" + re.escape(p) + r"\b" if plain_phrases else p), name)
        for name, _, pats in rows for p in pats
    ]
    return by_domain, frozenset(by_domain), patterns


_STAFFING = _index(STAFFING_FIRMS, plain_phrases=True)
_WATCH = _index(WATCH_EMPLOYERS, plain_phrases=False)
_NAME_NOISE = {"pvt", "pvtltd", "private", "ltd", "limited", "llp", "opc", "the"}
_CHECK_EMPLOYMENT = "Verify employment with UAN and payslip before approving."

# Words that suggest a staffing firm we don't know by name: a warning, not a reject
_STAFFING_WORDS_IN_DOMAIN = ("manpower", "staffing", "recruit", "placement")
_STAFFING_WORDS_IN_NAME = re.compile(r"\b(manpower|staffing|recruitment|recruiters|placements?)\b")


def _parents(domain: str):
    """mail.in.proton.me -> mail.in.proton.me, in.proton.me, proton.me (stops at 2 labels)."""
    parts = domain.split(".")
    for i in range(len(parts) - 1):
        yield ".".join(parts[i:])


def _first_hit(domain: str, listed: frozenset):
    return next((p for p in _parents(domain) if p in listed), None)


def _clean_domain(text: str) -> str:
    """'https://www.TeamLease.com/about' -> 'teamlease.com'; 'a@b.com' -> 'b.com'."""
    t = (text or "").strip().lower()
    t = t.rsplit("@", 1)[-1]
    t = re.sub(r"^[a-z]+://", "", t).split("/")[0].split("?")[0].split(":")[0]
    if t.startswith("www."):
        t = t[4:]
    return t.strip(".")


def _norm_company(name: str) -> str:
    """'M/s. Team-Lease Pvt. Ltd.' -> 'team lease'."""
    words = re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).split()
    if words[:2] == ["m", "s"]:
        words = words[2:]
    return " ".join(w for w in words if w not in _NAME_NOISE)


def _match(domain: str, company: str, index):
    """First firm in an _index() hit by the email domain, a domain typed in the
    Company field, or the company name: (firm, how it matched) or None."""
    by_domain, domains, patterns = index
    hit = _first_hit(domain, domains)
    if hit:
        return by_domain[hit], f"{hit} belongs to {by_domain[hit]}"
    if not company:
        return None
    dom = _clean_domain(company)
    hit = _first_hit(dom, domains) if "." in dom else None
    if hit:
        return by_domain[hit], f"The company entered ({hit}) is {by_domain[hit]}"
    text = _norm_company(company)
    for rx, name in patterns:
        if rx.search(text):
            return name, f"The company entered ({company.strip()}) matches {name}"
    return None


def check_domain(email: str, company: str = ""):
    domain = _clean_domain(email)
    company = (company or "").strip()

    hit = _first_hit(domain, DISPOSABLE)
    if hit:
        return {"level": "reject", "rule": "disposable", "matched": hit,
                "title": "Disposable email",
                "reason": f"{hit} is a temporary / throwaway email service. "
                          "This is not a company email. Ask for the official work email."}

    hit = _first_hit(domain, GENERIC)
    if hit:
        return {"level": "reject", "rule": "generic", "matched": hit,
                "title": "Generic email provider",
                "reason": f"Anyone can open an account on {hit}, so this is not a company email "
                          "and does not prove employment. Ask for the official work email."}

    # Warnings only from here on (amber, Harbor still called)
    found = _match(domain, company, _STAFFING)
    if found:
        firm, how = found
        return {"level": "review", "rule": "staffing", "matched": firm,
                "title": "Manpower / staffing company",
                "reason": f"{how}, a manpower / HR / recruitment company on the credit team's "
                          f"watch list. {_CHECK_EMPLOYMENT}"}

    found = _match(domain, company, _WATCH)
    if found:
        firm, how = found
        return {"level": "review", "rule": "watch_employer", "matched": firm,
                "title": "Employer on watch list",
                "reason": f"{how}, which is on the credit team's watch list. {_CHECK_EMPLOYMENT}"}

    hit = _first_hit(domain, FREE_LIST)
    if hit:
        return {"level": "review", "rule": "free_list", "matched": hit,
                "title": "Listed as a free email domain",
                "reason": f"{hit} appears in a public list of free email providers. "
                          "Some company domains are wrongly listed there, so check the company website "
                          "and ask for an official work email if in doubt."}

    word = next((w for w in _STAFFING_WORDS_IN_DOMAIN if w in domain), None)
    if not word and company:
        m = _STAFFING_WORDS_IN_NAME.search(company.lower())
        word = m.group(1) if m else None
    if word:
        return {"level": "review", "rule": "staffing_keyword", "matched": word,
                "title": "May be a staffing company",
                "reason": f"The domain or company name contains \"{word}\", so the employer may be a "
                          f"manpower / HR / recruitment company (watch list). {_CHECK_EMPLOYMENT}"}

    return None
