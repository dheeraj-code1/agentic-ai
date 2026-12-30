"""Stateless, type- and unit-aware deterministic field resolver for HireMeAI.

Handles common job-application form fields (contact details, CTC, notice period,
experience, education, relocation, work authorization) in 0 LLM tokens, returning
None for ambiguous or company-specific questions so they fall through cleanly to Groq.
"""

from __future__ import annotations

import re
from typing import Any

CANDIDATE_PROFILE: dict[str, Any] = {
    "name": "Dheeraj Baghel",
    "first_name": "Dheeraj",
    "last_name": "Baghel",
    "email": "dheeraj25062003@gmail.com",
    "phone": "7037117999",
    "phone_with_code": "+917037117999",
    "dob": "25-06-2003",
    "gender": "Male",
    "nationality": "Indian",
    "location": "Noida, India",
    "city": "Noida",
    "state": "Uttar Pradesh",
    "country": "India",
    "linkedin": "https://linkedin.com/in/dheeraj-baghel-51b568209",
    "github": "https://github.com/dheeraj-code1",
    "current_company": "MfilterIt",
    "current_title": "Software Development Engineer",
    "degree": "B.Tech in Electrical Engineering (Specialization: Computer Science)",
    "college": "DayalBagh Educational Institute, Agra",
    "graduation_year": "2025",
    "cgpa": "8.8",
    "class_10_pct": "95.5",
    "class_12_pct": "96.5",
    "current_ctc_lpa": 5.2,
    "current_ctc_inr": 520000,
    "expected_ctc_lpa": 10.0,
    "expected_ctc_inr": 1000000,
    "notice_period_days": 45,
    "notice_period_text": "45 days (currently serving notice, negotiable)",
    "serving_notice": True,
    "experience_years": 2,
    "experience_text": "Near about 2 years",
    "preferred_locations": "Noida, Gurgaon, Delhi NCR, Greater Noida, Faridabad, Ghaziabad, Chandigarh, Jaipur (North India preferred, open to Remote)",
    "willing_to_relocate": True,
    "authorized_india": True,
    "requires_us_sponsorship": True,
    "backlogs": False,
}

# Company-specific or subjective questions must ALWAYS fall through to Groq.
_BYPASS_PATTERNS = (
    r"\bwhy\b.*\b(join|company|us|this role|interested|want to work)\b",
    r"\babout\s+(yourself|this role|our company)\b",
    r"\bcover\s*letter\b",
    r"\banything\s+else\b",
    r"\bproject\b.*\b(proud|describe|explain|challenge)\b",
    r"\bdescribe\b",
    r"\bexplain\b",
)

# Skills the candidate genuinely has ~2 years of experience in (from resume).
_CORE_SKILLS_2YR = (
    "python",
    "sql",
    "pyspark",
    "spark",
    "etl",
    "elt",
    "data engineering",
    "data engineer",
    "aws",
    "gcp",
    "bigquery",
    "mysql",
    "fastapi",
    "flask",
    "docker",
    "git",
    "linux",
    "rest api",
    "data pipeline",
    "scraping",
)

_ZERO_EXP_SKILLS = (
    "snowflake",
    "java",
    "scala",
    "golang",
    "ruby",
    "php",
    "c#",
    ".net",
    "sap",
    "salesforce",
    "ios",
    "swift",
    "kotlin",
)


def normalize_label(label: str) -> str:
    """Normalize a form label / screening prompt for deterministic matching."""
    text = (label or "").strip()
    text = re.sub(r"^(typing\s+question|select\s+question)\s*[:\-]?\s*", "", text, flags=re.IGNORECASE)
    text = text.lower()
    text = re.sub(r"[*?:()\[\]{}]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _match_option(options: list[str] | None, preferred_patterns: list[str]) -> str | None:
    """Pick the first option matching any regex in preferred_patterns (in priority order)."""
    if not options:
        return None
    cleaned = [o.strip() for o in options if o and o.strip()]
    for pattern in preferred_patterns:
        rx = re.compile(pattern, re.IGNORECASE)
        for opt in cleaned:
            if rx.search(opt):
                return opt
    return None


def _wants_inr(norm: str, is_numeric: bool) -> bool:
    if any(k in norm for k in ("lakh", "lac", "lpa")):
        return False
    if any(k in norm for k in ("inr", "rupee", "rs", "per annum", "annual", "yearly")):
        return True
    return False


def _format_ctc(lpa: float, inr: int, norm: str, field_type: str, options: list[str] | None) -> str:
    is_numeric = field_type in ("number", "numeric", "integer", "float")
    if options:
        lpa_int = int(lpa) if float(lpa).is_integer() else lpa
        opt = _match_option(options, [rf"\b{re.escape(str(lpa_int))}\b", rf"\b{inr}\b"])
        if opt:
            return opt
    if _wants_inr(norm, is_numeric):
        return str(inr)
    if is_numeric:
        return str(int(lpa) if float(lpa).is_integer() else lpa)
    lpa_str = str(int(lpa) if float(lpa).is_integer() else lpa)
    return f"{lpa_str} LPA"


def _format_yes_no(val: bool, options: list[str] | None) -> str:
    target = "Yes" if val else "No"
    if options:
        if val:
            opt = _match_option(options, [r"^yes\b", r"\byes\b", r"\btrue\b", r"\bopen\b"])
        else:
            opt = _match_option(options, [r"^no\b", r"\bno\b", r"\bfalse\b", r"\bnone\b"])
        if opt:
            return opt
    return target


def resolve_field(
    label: str,
    field_type: str = "text",
    options: list[str] | None = None,
    profile: dict[str, Any] | None = None,
) -> str | None:
    """Resolve a single form field deterministically, or return None to defer to Groq."""
    prof = profile or CANDIDATE_PROFILE
    norm = normalize_label(label)
    if not norm:
        return None

    for pat in _BYPASS_PATTERNS:
        if re.search(pat, norm):
            return None

    ft = (field_type or "text").lower().strip()
    is_numeric = ft in ("number", "numeric", "integer", "float")

    # --- Identity & contact ---
    if re.search(r"\bfirst\s*name\b", norm):
        return prof["first_name"]
    if re.search(r"\b(last|sur)\s*name\b", norm):
        return prof["last_name"]
    if re.search(r"^(full\s*)?name$|\byour\s+name\b|\bcandidate\s+name\b", norm):
        return prof["name"]
    if re.search(r"\be-?mail\b", norm):
        return prof["email"]
    if re.search(r"\b(phone|mobile|contact\s*number|whatsapp)\b", norm):
        if "country code" in norm or "+91" in norm:
            return prof["phone_with_code"]
        return prof["phone"]
    if "linkedin" in norm:
        return prof["linkedin"]
    if "github" in norm or "git hub" in norm:
        return prof["github"]
    if re.search(r"\b(portfolio|personal\s+website|website)\b", norm):
        return prof["github"]
    if re.search(r"\b(current\s+company|current\s+employer|current\s+organization)\b", norm):
        return prof["current_company"]
    if re.search(r"\b(current\s+(job\s+)?title|current\s+role|current\s+designation)\b", norm):
        return prof["current_title"]

    # --- Notice period (lead with 45 days serving notice) ---
    if re.search(r"\b(notice\s*period|how\s+soon\s+can\s+you\s+join|joining\s+time|availability\s+to\s+join)\b", norm):
        if options:
            opt = _match_option(
                options,
                [
                    r"\bserving\s+notice\b",
                    r"\b45\s*day",
                    r"\b30\s*[-–to]+\s*45\b",
                    r"\b31\s*[-–to]+\s*60\b",
                    r"\b2\s*month",
                    r"\b60\s*day",
                    r"\b1\s*[-–to]+\s*2\s*month",
                ],
            )
            if opt:
                return opt
            return None
        if is_numeric or "in days" in norm or "number of days" in norm:
            return str(prof["notice_period_days"])
        if "in months" in norm or "number of months" in norm:
            return "1.5"
        return prof["notice_period_text"]

    if re.search(r"\bserving\s+notice\b", norm):
        return _format_yes_no(bool(prof["serving_notice"]), options)

    # --- Compensation (Current vs Expected CTC) ---
    if re.search(r"\b(expected|desired|target)\b.*\b(ctc|salary|compensation|package|pay)\b|\bectc\b", norm):
        return _format_ctc(prof["expected_ctc_lpa"], prof["expected_ctc_inr"], norm, ft, options)

    if re.search(r"\b(current|present|last|existing)\b.*\b(ctc|salary|compensation|package|pay)\b|\bcctc\b", norm):
        return _format_ctc(prof["current_ctc_lpa"], prof["current_ctc_inr"], norm, ft, options)

    # --- Relocation & work authorization ---
    if re.search(r"\b(relocate|relocation|willing\s+to\s+move|comfortable\s+commuting|work\s+from\s+office|hybrid|onsite)\b", norm):
        return _format_yes_no(bool(prof["willing_to_relocate"]), options)

    if re.search(r"\b(sponsorship|visa)\b", norm):
        if "india" in norm:
            return _format_yes_no(False, options)
        if re.search(r"\b(us|u\.s\.|united states|uk|europe|abroad)\b", norm):
            return _format_yes_no(bool(prof["requires_us_sponsorship"]), options)
        return None

    if re.search(r"\b(authorized|legally\s+permitted|eligible)\s+to\s+work\b", norm):
        if re.search(r"\b(us|u\.s\.|united states)\b", norm):
            return _format_yes_no(False, options)
        if "india" in norm or not re.search(r"\b(uk|canada|eu|europe|australia)\b", norm):
            return _format_yes_no(bool(prof["authorized_india"]), options)

    # --- Location & Country ---
    if re.search(r"^\s*country\s*$|\bcountry\s*(code|of\s+residence)?\b", norm):
        if options:
            return _match_option(options, [r"^india\b", r"\bindia\s*\+91\b"])
        return prof["country"]

    if re.search(r"\b(preferred|desired)\s+(work\s+)?locations?\b", norm):
        if options:
            return _match_option(options, [r"\bnoida\b", r"\bgurgaon\b|\bgurugram\b", r"\bdelhi\s*/?\s*ncr\b", r"\bremote\b"])
        return prof["preferred_locations"]

    if re.search(
        r"^(set\s+)?(your\s+)?location$|\b(current\s+location|current\s+city|location\s+city|set\s+your\s+location|city\s+you\s+live|where\s+are\s+you\s+based|where\s+are\s+you\s+located)\b",
        norm,
    ):
        if options:
            opt = _match_option(options, [r"\bnoida\b", r"\bdelhi\s*/?\s*ncr\b", r"\bncr\b"])
            return opt
        return prof["city"] if ("city" in norm or "set your location" in norm) else prof["location"]

    # --- Education ---
    if re.search(r"\b(graduation\s+year|year\s+of\s+graduation|passout\s+year|passing\s+year)\b", norm):
        if options:
            return _match_option(options, [r"\b2025\b"])
        return prof["graduation_year"]

    if re.search(r"\b(cgpa|gpa)\b", norm):
        return prof["cgpa"]

    if re.search(r"\b(backlog|active\s+backlog|education\s+gap|career\s+gap)\b", norm):
        return _format_yes_no(bool(prof["backlogs"]), options)

    if re.search(r"\b(college|university|institute|school\s+name)\b", norm):
        return prof["college"]

    if re.search(r"\b(highest\s+)?(degree|qualification|education)\b", norm) and "year" not in norm:
        if options:
            return _match_option(options, [r"\bb\.?\s*tech\b", r"\bbachelor", r"\bb\.?\s*e\.?\b", r"\bundergrad"])
        return prof["degree"]

    # --- Experience (total vs skill-specific; never hijack Yes/No questions!) ---
    is_yes_no_q = bool(re.match(r"^(do\s+you|have\s+you|are\s+you|can\s+you|did\s+you)\b", norm))

    if not is_yes_no_q:
        # Total / overall experience ONLY when not asking about a specific skill ("in X" / "with X")
        has_skill_qualifier = bool(re.search(r"\b(in|with|on|using)\s+[a-z0-9+#./-]+", norm))
        if (
            re.search(r"\b(total|overall|relevant)\b.*\b(years?\s+of\s+)?experience\b", norm)
            or (re.search(r"\bhow\s+many\s+years\s+of\s+experience\b", norm) and not has_skill_qualifier)
        ):
            if options:
                return _match_option(options, [r"\b1\s*[-–to]+\s*3\b", r"\b1\s*[-–to]+\s*2\b", r"\b2\s*[-–to]+\s*3\b", r"\b2\s*year", r"^2$"])
            return str(prof["experience_years"]) if is_numeric or "in years" in norm else prof["experience_text"]

        # Skill-specific experience ("how many years of experience do you have in <skill>")
        if re.search(r"\b(years?\s+of\s+experience|experience\s+in|experience\s+with)\b", norm):
            if any(re.search(rf"\b{re.escape(sk)}\b", norm) for sk in _ZERO_EXP_SKILLS):
                if options:
                    return _match_option(options, [r"less\s+than\s+1", r"\b0\b", r"\bnone\b", r"\bno\b"])
                return "0" if is_numeric else "Less than 1 year"
            if any(re.search(rf"\b{re.escape(sk)}\b", norm) for sk in _CORE_SKILLS_2YR):
                if options:
                    return _match_option(options, [r"\b1\s*[-–to]+\s*3\b", r"\b1\s*[-–to]+\s*2\b", r"\b2\s*[-–to]+\s*3\b", r"\b2\s*year", r"^2$"])
                return str(prof["experience_years"]) if is_numeric or "in years" in norm else prof["experience_text"]
            # Unknown skill not in resume -> defer to Groq (which follows "Less than 1 year" rule)
            return None

    # --- Gender ---
    if re.search(r"^\s*gender\s*$|\byour\s+gender\b", norm):
        if options:
            return _match_option(options, [r"^male\b", r"\bmale\b", r"\bman\b"])
        return prof["gender"]

    return None
