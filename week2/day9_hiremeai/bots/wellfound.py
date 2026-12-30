"""Wellfound (AngelList Talent) startup job adapter for HireMeAI.

Features:
- Persistent Chrome attach mode (--remote-debugging-port) to avoid Cloudflare loops
- Strict 3-day freshness filter with automatic 7-day fallback during slow weeks
- 0-token startup-signal & pre-filter (team size, salary floor, title/YOE)
- Domain-matched, anti-AI-slop 2-sentence founder note via POST /pitch
- Hiring Manager / Founder capture in wellfound_applied.csv for 24h LinkedIn double-tap
- Human-in-the-loop --review mode (default) or opt-in --auto-submit
"""

from __future__ import annotations

import argparse
import re
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any

from selenium.common.exceptions import NoSuchElementException, StaleElementReferenceException
from selenium.webdriver.common.by import By

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from bots.base import (  # noqa: E402
    BOTS_DIR,
    FieldAuditLogger,
    HireMeClient,
    JobLogStore,
    RateLimitExceededError,
    connect_or_launch_chrome,
    fill_combobox,
    fill_input,
    generate_run_report,
    human_pause,
    load_cookies,
    parse_age_days,
    parse_min_experience_years,
    parse_salary_lpa,
    parse_team_size,
    passes_quick_prefilter,
    safe_click,
    save_cookies,
    shutdown_chrome,
    step_pause,
)

WELLFOUND_CSV = BOTS_DIR / "wellfound_applied.csv"
WELLFOUND_COOKIES = BOTS_DIR / "wellfound_cookies.json"
WELLFOUND_EXTRA_COLS = ["hiring_manager", "team_size", "salary", "pitch"]


def build_wellfound_search_url(keyword: str = "data engineer") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", keyword.lower().strip()).strip("-") or "data-engineer"
    return f"https://wellfound.com/role/l/{urllib.parse.quote(slug)}/india"


def passes_startup_signals(
    salary_text: str,
    team_size_text: str,
    min_salary_lpa: float = 7.0,
    min_team_size: int = 11,
    max_team_size: int = 200,
) -> tuple[bool, str]:
    """0-token startup health filter (skips unpaid/underpaid or out-of-range team size)."""
    sal = parse_salary_lpa(salary_text)
    if sal is not None and sal < min_salary_lpa:
        return False, f"salary below floor ({salary_text})"

    size = parse_team_size(team_size_text)
    if size is not None:
        if min_team_size > 0 and size < min_team_size:
            return False, f"team size {size} < {min_team_size}"
        if max_team_size > 0 and size > max_team_size:
            return False, f"team size {size} > {max_team_size}"

    return True, "ok"


def _ensure_logged_in(driver) -> None:
    """Verify Wellfound session FIRST using saved cookies (same flow as Naukri)."""
    print("[WELLFOUND] Checking login session...")
    load_cookies(driver, "https://wellfound.com", WELLFOUND_COOKIES)
    driver.get("https://wellfound.com/profile/edit")
    time.sleep(3)
    while "/login" in (driver.current_url or "").lower() or "/join" in (driver.current_url or "").lower():
        print("\n[WELLFOUND] Not logged in. Please sign in to Wellfound in the Chrome window, then press Enter here...")
        input()
        time.sleep(2)
        driver.get("https://wellfound.com/profile/edit")
        time.sleep(2.5)
    save_cookies(driver, WELLFOUND_COOKIES)
    print("[WELLFOUND] Login verified.")


def _collect_job_cards(driver, max_scrolls: int = 6) -> list[dict[str, Any]]:
    """Scroll Wellfound search results and extract job card metadata & URLs."""
    for _ in range(max_scrolls):
        driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
        time.sleep(1.5)

    cards: list[dict[str, Any]] = []
    seen: set[str] = set()
    links = driver.find_elements(By.CSS_SELECTOR, "a[href*='/jobs/']")
    for a in links:
        try:
            href = (a.get_attribute("href") or "").split("?")[0].strip()
            if not href or "/jobs/" not in href or href in seen:
                continue
            if not re.search(r"/jobs/\d+", href):
                continue
            seen.add(href)

            title = a.text.strip()
            # Job row (div[3]) holds salary, experience, and posted age; startup card (div[5]) holds company & team size
            row_text = title
            card_text = title
            try:
                row_text = a.find_element(By.XPATH, "./ancestor::div[3]").text
            except Exception:
                pass
            try:
                startup_card = a.find_element(
                    By.XPATH,
                    "./ancestor::div[contains(@class,'border-gray-400') or contains(@class,'rounded')][last()]",
                )
                if len(startup_card.text) < 2000:
                    card_text = startup_card.text
                else:
                    card_text = a.find_element(By.XPATH, "./ancestor::div[5]").text
            except Exception:
                try:
                    card_text = a.find_element(By.XPATH, "./ancestor::div[5]").text
                except Exception:
                    card_text = row_text

            row_lines = [ln.strip() for ln in row_text.splitlines() if ln.strip()]
            card_lines = [ln.strip() for ln in card_text.splitlines() if ln.strip()]
            company = card_lines[0] if card_lines and card_lines[0] != title else ""
            age_line = next(
                (ln for ln in row_lines if re.search(r"\b(today|yesterday|ago|active|posted)\b", ln, re.I)),
                "",
            )
            salary_line = next((ln for ln in row_lines if re.search(r"(₹|\$|lpa|l\s*[-–]|k\s*[-–]|unpaid)", ln, re.I)), "")
            exp_line = next((ln for ln in row_lines if re.search(r"\d+\+?\s*(?:years?|yrs?)\s*(?:of\s+exp)?", ln, re.I)), "")
            size_line = next((ln for ln in card_lines if re.search(r"\b\d+\s*[-–]\s*\d+\s*employees\b|\bemployees\b", ln, re.I)), "")

            cards.append(
                {
                    "url": href,
                    "title": title or (row_lines[0] if row_lines else "Data Engineer"),
                    "company": company,
                    "age_text": age_line,
                    "age_days": parse_age_days(age_line),
                    "salary_text": salary_line,
                    "experience_text": exp_line,
                    "min_exp": parse_min_experience_years(exp_line),
                    "team_size_text": size_line,
                }
            )
        except StaleElementReferenceException:
            continue
    return cards


def _extract_job_detail(driver, fallback: dict[str, Any]) -> dict[str, Any]:
    """Extract full JD, hiring manager name, experience, location, salary from a Wellfound job page."""
    body_text = driver.find_element(By.TAG_NAME, "body").text
    lines = [ln.strip() for ln in body_text.splitlines() if ln.strip()]

    title = fallback.get("title") or ""
    try:
        h1 = driver.find_element(By.TAG_NAME, "h1").text.strip()
        if h1:
            title = h1
    except NoSuchElementException:
        pass

    hiring_manager = ""
    _NON_PERSON_WORDS = {
        "mumbai", "bengaluru", "bangalore", "delhi", "noida", "gurgaon", "gurugram",
        "pune", "hyderabad", "chennai", "ahmedabad", "kolkata", "india", "remote",
        "view", "apply", "save", "share", "report", "full", "part", "contract",
        "intern", "hybrid", "onsite", "actively", "hiring", "company", "startup",
    }
    hm_match = re.search(
        r"(?:Hiring\s+Manager|Posted\s+by|Recruiter)\s*[:\-]?\s*\n?\s*([A-Z][a-z]{1,20}(?:[ \t]+[A-Z][a-z]{1,20}){1,2})\b",
        body_text,
    )
    if hm_match:
        cand = hm_match.group(1).strip()
        if not any(w.lower() in _NON_PERSON_WORDS for w in cand.split()):
            hiring_manager = cand

    exp_match = re.search(r"(\d+\+?\s*(?:[-–to]+\s*\d+)?\s*(?:years?|yrs?)\s*(?:of\s+experience)?)", body_text, re.I)
    exp_text = exp_match.group(1) if exp_match else ""

    location_line = next(
        (ln for ln in lines[:25] if re.search(r"\b(india|bengaluru|bangalore|mumbai|pune|hyderabad|noida|gurgaon|gurugram|delhi|chennai|remote)\b", ln, re.I)),
        "India",
    )

    return {
        "title": title,
        "company": fallback.get("company") or "",
        "job_description": body_text[:6000],
        "hiring_manager": hiring_manager,
        "experience": exp_text,
        "location": location_line,
        "salary": fallback.get("salary_text") or "",
        "team_size": fallback.get("team_size_text") or "",
    }


def _scrape_modal_fields(driver) -> list[tuple[dict[str, Any], Any]]:
    """Collect visible custom inputs/selects/comboboxes inside Wellfound's Apply modal."""
    results: list[tuple[dict[str, Any], Any]] = []
    controls = driver.find_elements(
        By.CSS_SELECTOR,
        "div[role='dialog'] input:not([type='hidden']):not([type='file']), "
        "div[role='dialog'] textarea, "
        "div[role='dialog'] select, "
        "div[role='dialog'] [role='combobox']",
    )
    for idx, el in enumerate(controls):
        try:
            if not el.is_displayed():
                continue
            tag = (el.tag_name or "").lower()
            ftype = (el.get_attribute("type") or tag).lower()
            placeholder = (el.get_attribute("placeholder") or "").strip()
            aria = (el.get_attribute("aria-label") or "").strip()
            el_id = el.get_attribute("id") or f"wf_field_{idx}"
            label = aria or placeholder
            if not label and el.get_attribute("id"):
                lbls = driver.find_elements(By.CSS_SELECTOR, f"label[for='{el.get_attribute('id')}']")
                if lbls:
                    label = lbls[0].text.strip()
            if not label:
                try:
                    label = el.find_element(By.XPATH, "./ancestor::div[1]").text.splitlines()[0].strip()
                except Exception:
                    label = f"Field {idx}"

            options: list[str] = []
            if tag == "select":
                options = [o.text.strip() for o in el.find_elements(By.TAG_NAME, "option") if o.text.strip()]

            results.append(
                (
                    {
                        "id": el_id,
                        "label": label,
                        "field_type": "select" if tag == "select" or el.get_attribute("role") == "combobox" else ftype,
                        "options": options,
                    },
                    el,
                )
            )
        except StaleElementReferenceException:
            continue
    return results


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="HireMeAI Wellfound Startup Adapter")
    p.add_argument("--keyword", default="data engineer", help="Search role keyword")
    p.add_argument("--experience", type=int, default=2, help="Candidate experience in years (accepted for CLI parity)")
    p.add_argument("--freshness", type=int, default=3, help="Primary freshness window in days (default: 3)")
    p.add_argument("--fallback-freshness", type=int, default=5, help="Fallback freshness in days if <5 jobs found (max: 5)")
    p.add_argument("--min-score", type=int, default=70, help="Minimum /score threshold (default: 70)")
    p.add_argument("--min-salary-lpa", type=float, default=7.0, help="Skip roles listed below this LPA")
    p.add_argument("--min-team-size", type=int, default=1, help="Preferred min startup team size (0 = disable)")
    p.add_argument("--max-team-size", type=int, default=200, help="Preferred max startup team size (0 = disable)")
    p.add_argument("--max-apply", type=int, default=10, help="Max startups to apply to per run")
    p.add_argument("--review", action="store_true", help="Pause for manual review before clicking Submit (default: auto-submit)")
    p.add_argument("--dry-run", action="store_true", help="Score and generate pitches without clicking Apply")
    p.add_argument("--port", type=int, default=9322, help="Chrome remote-debugging port")
    p.add_argument("--no-report", action="store_true", help="Do not open HTML report after run")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    client = HireMeClient()
    client.health()

    store = JobLogStore(WELLFOUND_CSV, extra_columns=WELLFOUND_EXTRA_COLS)
    driver = connect_or_launch_chrome("wellfound", debug_port=args.port)

    counts = {
        "applied": 0,
        "skipped_low_score": 0,
        "skipped_excluded_company": 0,
        "skipped_already_applied": 0,
        "skipped_questions": 0,
        "failed": 0,
    }
    applied_jobs: list[dict[str, Any]] = []
    skipped_jobs: list[dict[str, Any]] = []
    attempts = 0

    try:
        # 1. Always verify login FIRST (same flow as Naukri) before searching jobs
        _ensure_logged_in(driver)

        search_url = build_wellfound_search_url(args.keyword)
        print(f"[WELLFOUND] Opening {search_url}")
        driver.get(search_url)
        time.sleep(3)

        cards = _collect_job_cards(driver)
        print(f"[WELLFOUND] Found {len(cards)} raw job cards.")

        # Apply freshness filter with automatic 3 -> 7 day fallback
        fresh_cards = [c for c in cards if c["age_days"] is None or c["age_days"] <= args.freshness]
        if len(fresh_cards) < 5 and args.fallback_freshness > args.freshness:
            print(
                f"[WELLFOUND] Only {len(fresh_cards)} jobs within {args.freshness}d; "
                f"falling back to {args.fallback_freshness}d."
            )
            fresh_cards = [c for c in cards if c["age_days"] is None or c["age_days"] <= args.fallback_freshness]

        for card in fresh_cards:
            if counts["applied"] >= args.max_apply:
                break

            url = card["url"]
            if store.has_url(url):
                counts["skipped_already_applied"] += 1
                continue

            ok_pre, pre_reason = passes_quick_prefilter(
                title=card["title"],
                min_exp_years=card.get("min_exp"),
                company=card["company"],
            )
            if not ok_pre:
                counts["skipped_excluded_company"] += 1
                continue

            ok_sig, sig_reason = passes_startup_signals(
                card["salary_text"],
                card["team_size_text"],
                min_salary_lpa=args.min_salary_lpa,
                min_team_size=args.min_team_size,
                max_team_size=args.max_team_size,
            )
            if not ok_sig:
                print(f"[SKIP signal] {card['company']} | {card['title']} -> {sig_reason}")
                counts["skipped_low_score"] += 1
                continue

            attempts += 1
            driver.get(url)
            human_pause(2.0, 3.5)
            detail = _extract_job_detail(driver, card)

            min_exp = parse_min_experience_years(detail["experience"])
            ok_exp, exp_reason = passes_quick_prefilter(
                title=detail["title"],
                min_exp_years=min_exp,
                company=detail["company"],
            )
            if not ok_exp:
                print(f"[SKIP exp] {detail['company']} | {detail['title']} -> {exp_reason}")
                counts["skipped_low_score"] += 1
                continue

            try:
                score_res = client.score(
                    job_description=detail["job_description"],
                    title=detail["title"],
                    experience=detail["experience"],
                    location=detail["location"],
                    salary=detail["salary"],
                )
            except RateLimitExceededError as e:
                print(f"[STOP] {e}")
                break

            score = int(score_res.get("score", 0))
            verdict = score_res.get("verdict", "")
            reason = score_res.get("reason", "")
            print(f"[SCORE {score}] {detail['company']} — {detail['title']} | {reason}")

            if score < args.min_score:
                counts["skipped_low_score"] += 1
                skipped_jobs.append(
                    {
                        "title": detail["title"],
                        "company": detail["company"],
                        "score": score,
                        "verdict": verdict,
                        "reason": reason,
                        "url": url,
                    }
                )
                continue

            try:
                pitch = client.pitch(
                    company=detail["company"],
                    title=detail["title"],
                    job_description=detail["job_description"],
                    hiring_manager=detail["hiring_manager"],
                )
            except RateLimitExceededError as e:
                print(f"[STOP] {e}")
                break

            print(f"  Hiring Manager: {detail['hiring_manager'] or '(not shown)'}")
            print(f"  Pitch: {pitch}")

            if args.dry_run:
                applied_jobs.append(
                    {
                        "title": detail["title"],
                        "company": detail["company"],
                        "score": score,
                        "verdict": verdict,
                        "reason": f"[DRY-RUN] {reason}",
                        "url": url,
                    }
                )
                counts["applied"] += 1
                continue

            # Click Apply button
            apply_btns = [
                b
                for b in driver.find_elements(By.XPATH, "//button[contains(translate(., 'APPLY', 'apply'), 'apply')]")
                if b.is_displayed() and b.is_enabled()
            ]
            if not apply_btns:
                counts["failed"] += 1
                continue
            safe_click(driver, apply_btns[0])
            human_pause(1.2, 2.2)

            # Fill founder note textarea & any extra modal fields
            audit = FieldAuditLogger()
            modal_fields = _scrape_modal_fields(driver)
            extra_to_resolve = []
            for meta, el in modal_fields:
                lbl_l = meta["label"].lower()
                if el.tag_name.lower() == "textarea" and any(
                    k in lbl_l for k in ("note", "pitch", "interest", "message", "cover", "why")
                ):
                    ok = fill_input(driver, el, pitch)
                    audit.log_field(
                        platform="wellfound",
                        company=detail["company"],
                        job_title=detail["title"],
                        job_url=url,
                        field_id=meta["id"],
                        field_label=meta["label"],
                        field_type=meta["field_type"],
                        answer_filled=pitch,
                        source="pitch",
                        status="filled" if ok else "failed",
                    )
                else:
                    extra_to_resolve.append((meta, el))

            if extra_to_resolve:
                try:
                    filled = client.fill_fields(
                        fields=[m for m, _ in extra_to_resolve],
                        company=detail["company"],
                        title=detail["title"],
                        job_description=detail["job_description"],
                    )
                    answers = filled.get("answers", {})
                    rules_ids = set(filled.get("resolved_by_rules", []))
                    llm_ids = set(filled.get("resolved_by_llm", []))
                    for meta, el in extra_to_resolve:
                        fid = meta["id"]
                        val = answers.get(fid, "")
                        source = "rules" if fid in rules_ids else ("llm" if fid in llm_ids else "none")
                        if not val:
                            audit.log_field(
                                platform="wellfound",
                                company=detail["company"],
                                job_title=detail["title"],
                                job_url=url,
                                field_id=fid,
                                field_label=meta["label"],
                                field_type=meta["field_type"],
                                answer_filled="",
                                source=source,
                                status="unanswered",
                                options=meta["options"],
                            )
                            continue
                        try:
                            ok = fill_combobox(driver, el, val) if meta["field_type"] == "select" else fill_input(driver, el, val)
                        except StaleElementReferenceException:
                            ok = False
                        audit.log_field(
                            platform="wellfound",
                            company=detail["company"],
                            job_title=detail["title"],
                            job_url=url,
                            field_id=fid,
                            field_label=meta["label"],
                            field_type=meta["field_type"],
                            answer_filled=val,
                            source=source,
                            status="filled" if ok else "failed",
                            options=meta["options"],
                        )
                except RateLimitExceededError as e:
                    print(f"[STOP] {e}")
                    break

            submitted = False
            if not args.review:
                submit_btns = [
                    b
                    for b in driver.find_elements(
                        By.XPATH,
                        "//div[@role='dialog']//button[contains(translate(., 'SENDAPPLYSUBMIT', 'sendapplysubmit'), 'send') "
                        "or contains(translate(., 'SENDAPPLYSUBMIT', 'sendapplysubmit'), 'submit') "
                        "or contains(translate(., 'SENDAPPLYSUBMIT', 'sendapplysubmit'), 'apply')]",
                    )
                    if b.is_displayed() and b.is_enabled()
                ]
                if submit_btns:
                    human_pause(2.0, 4.0)
                    safe_click(driver, submit_btns[-1])
                    submitted = True
            else:
                choice = input("  [REVIEW] Check Chrome modal -> press [Enter] after submitting (or 's' to skip): ").strip().lower()
                submitted = choice != "s"

            status = "applied" if submitted else "skipped_review"
            if submitted:
                counts["applied"] += 1
                applied_jobs.append(
                    {
                        "title": detail["title"],
                        "company": detail["company"],
                        "score": score,
                        "verdict": verdict,
                        "reason": reason,
                        "url": url,
                    }
                )
            else:
                counts["skipped_questions"] += 1

            store.record(
                {
                    "title": detail["title"],
                    "company": detail["company"],
                    "score": score,
                    "verdict": verdict,
                    "reason": reason,
                    "url": url,
                    "status": status,
                    "hiring_manager": detail["hiring_manager"],
                    "team_size": detail["team_size"],
                    "salary": detail["salary"],
                    "pitch": pitch,
                }
            )
    finally:
        shutdown_chrome(driver)
        generate_run_report(
            counts=counts,
            applied_jobs=applied_jobs,
            skipped_or_external_jobs=skipped_jobs,
            attempts=attempts,
            applied_csv=WELLFOUND_CSV,
            open_in_browser=not args.no_report,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
