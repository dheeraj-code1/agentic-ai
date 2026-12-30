"""Instahyre curated opportunities adapter for HireMeAI.

Features:
- Persistent Chrome attach mode (--remote-debugging-port)
- 0-token title/experience/company pre-filter before calling /score
- Handles Instahyre's inline AJAX opportunity cards & slide-over modal
- Uses stateless field_rules + batched /fill_fields for any screening prompts
"""

from __future__ import annotations

import argparse
import re
import sys
import time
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
    passes_quick_prefilter,
    safe_click,
    save_cookies,
    shutdown_chrome,
    step_pause,
)

INSTAHYRE_OPPS_URL = "https://www.instahyre.com/candidate/opportunities/"
INSTAHYRE_CSV = BOTS_DIR / "instahyre_applied.csv"
INSTAHYRE_COOKIES = BOTS_DIR / "instahyre_cookies.json"


def _ensure_logged_in(driver) -> None:
    """Verify Instahyre session FIRST using saved cookies (same flow as Naukri)."""
    print("[INSTAHYRE] Checking login session...")
    load_cookies(driver, "https://www.instahyre.com", INSTAHYRE_COOKIES)
    driver.get(INSTAHYRE_OPPS_URL)
    time.sleep(3)
    while "/login" in (driver.current_url or "").lower():
        print("\n[INSTAHYRE] Not logged in. Please sign in to Instahyre in the Chrome window, then press Enter here...")
        input()
        driver.get(INSTAHYRE_OPPS_URL)
        time.sleep(3)
    save_cookies(driver, INSTAHYRE_COOKIES)
    print("[INSTAHYRE] Login verified.")


def _extract_card_summary(card_el, index: int) -> dict[str, Any]:
    text = card_el.text or ""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    title = lines[0] if lines else ""
    company = lines[1] if len(lines) > 1 else ""
    # Instahyre cards format line 0 as "Company - Job Title" and line 1 as Location
    if " - " in title:
        parts = title.split(" - ", 1)
        company, title = parts[0].strip(), parts[1].strip()

    opp_url = ""
    try:
        link = card_el.find_element(By.CSS_SELECTOR, "a[href*='opportunity'], a[href*='/job-']")
        opp_url = (link.get_attribute("href") or "").split("?")[0].strip()
    except NoSuchElementException:
        opp_id = card_el.get_attribute("data-opportunity-id") or card_el.get_attribute("id") or f"card-{index}"
        opp_url = f"{INSTAHYRE_OPPS_URL}#{opp_id}"

    age_line = next((ln for ln in lines if re.search(r"\b(today|yesterday|ago|days?|weeks?)\b", ln, re.I)), "")
    exp_line = next((ln for ln in lines if re.search(r"\d+\s*(?:[-–to]+\s*\d+|\+)?\s*(?:yrs?|years?)", ln, re.I)), "")

    return {
        "url": opp_url,
        "title": title,
        "company": company,
        "age_days": parse_age_days(age_line),
        "experience_text": exp_line,
        "min_exp": parse_min_experience_years(exp_line),
    }


def _handle_screening_modal(driver, client: HireMeClient, company: str, title: str, jd: str, job_url: str = "") -> None:
    """Fill any post-Apply screening prompts if Instahyre opens a modal and log every Q&A."""
    audit = FieldAuditLogger()
    inputs = driver.find_elements(
        By.CSS_SELECTOR,
        ".modal input:not([type='hidden']), .modal textarea, .modal select, "
        "[role='dialog'] input:not([type='hidden']), [role='dialog'] textarea, [role='dialog'] select",
    )
    visible = []
    for idx, el in enumerate(inputs):
        try:
            if not el.is_displayed():
                continue
            tag = (el.tag_name or "").lower()
            ftype = (el.get_attribute("type") or tag).lower()
            el_id = el.get_attribute("id") or f"ih_field_{idx}"
            label = (el.get_attribute("placeholder") or el.get_attribute("aria-label") or "").strip()
            if not label:
                try:
                    label = el.find_element(By.XPATH, "./ancestor::div[1]").text.splitlines()[0].strip()
                except Exception:
                    label = f"Question {idx}"
            options = [o.text.strip() for o in el.find_elements(By.TAG_NAME, "option") if o.text.strip()] if tag == "select" else []
            visible.append(({"id": el_id, "label": label, "field_type": "select" if tag == "select" else ftype, "options": options}, el))
        except StaleElementReferenceException:
            continue

    if not visible:
        return

    res = client.fill_fields(
        fields=[m for m, _ in visible],
        company=company,
        title=title,
        job_description=jd,
    )
    answers = res.get("answers", {})
    rules_ids = set(res.get("resolved_by_rules", []))
    llm_ids = set(res.get("resolved_by_llm", []))
    for meta, el in visible:
        fid = meta["id"]
        val = answers.get(fid, "")
        source = "rules" if fid in rules_ids else ("llm" if fid in llm_ids else "none")
        if not val:
            audit.log_field(
                platform="instahyre",
                company=company,
                job_title=title,
                job_url=job_url,
                field_id=fid,
                field_label=meta["label"],
                field_type=meta["field_type"],
                answer_filled="",
                source=source,
                status="unanswered",
                options=meta["options"],
            )
            continue
        ok = fill_combobox(driver, el, val) if meta["field_type"] == "select" else fill_input(driver, el, val)
        audit.log_field(
            platform="instahyre",
            company=company,
            job_title=title,
            job_url=job_url,
            field_id=fid,
            field_label=meta["label"],
            field_type=meta["field_type"],
            answer_filled=val,
            source=source,
            status="filled" if ok else "failed",
            options=meta["options"],
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="HireMeAI Instahyre Adapter")
    p.add_argument("--keyword", default="data engineer", help="Accepted for CLI parity with run.sh")
    p.add_argument("--experience", type=int, default=2, help="Accepted for CLI parity with run.sh")
    p.add_argument("--freshness", type=int, default=3, help="Skip opportunities older than N days (default: 3, max: 5)")
    p.add_argument("--min-score", type=int, default=60, help="Minimum /score threshold (default: 60)")
    p.add_argument("--max-apply", type=int, default=15, help="Max jobs to apply to per run")
    p.add_argument("--review", action="store_true", help="Pause for manual review before clicking Apply (default: auto-submit)")
    p.add_argument("--dry-run", action="store_true", help="Score opportunities without clicking Apply")
    p.add_argument("--port", type=int, default=9323, help="Chrome remote-debugging port")
    p.add_argument("--no-report", action="store_true", help="Do not open HTML report after run")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    client = HireMeClient()
    client.health()

    store = JobLogStore(INSTAHYRE_CSV)
    driver = connect_or_launch_chrome("instahyre", debug_port=args.port)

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
        _ensure_logged_in(driver)

        card_selectors = (
            ".employer-block",
            "[ng-repeat*='opportunity']",
            ".opportunity-card",
            ".job-card",
        )
        cards = []
        for css in card_selectors:
            found = [el for el in driver.find_elements(By.CSS_SELECTOR, css) if el.is_displayed()]
            if found:
                cards = found
                break
        print(f"[INSTAHYRE] Found {len(cards)} opportunity card(s).")

        for idx, card_el in enumerate(cards):
            if counts["applied"] >= args.max_apply:
                break
            try:
                summary = _extract_card_summary(card_el, idx)
            except StaleElementReferenceException:
                continue

            url = summary["url"]
            if store.has_url(url):
                counts["skipped_already_applied"] += 1
                continue

            if summary["age_days"] is not None and summary["age_days"] > args.freshness:
                counts["skipped_low_score"] += 1
                continue

            ok_pre, pre_reason = passes_quick_prefilter(
                title=summary["title"],
                min_exp_years=summary["min_exp"],
                company=summary["company"],
            )
            if not ok_pre:
                print(f"[PRE-FILTER SKIP] {summary['company']} | {summary['title']} -> {pre_reason}")
                counts["skipped_excluded_company"] += 1
                continue

            # Open inline detail view
            view_btns = card_el.find_elements(By.XPATH, ".//button[contains(., 'View')] | .//a[contains(., 'View')]")
            if view_btns:
                safe_click(driver, view_btns[0])
            else:
                safe_click(driver, card_el)
            human_pause(1.2, 2.2)

            attempts += 1
            jd_text = driver.find_element(By.TAG_NAME, "body").text[:6000]
            try:
                score_res = client.score(
                    job_description=jd_text,
                    title=summary["title"],
                    experience=summary["experience_text"],
                )
            except RateLimitExceededError as e:
                print(f"[STOP] {e}")
                break

            score = int(score_res.get("score", 0))
            verdict = score_res.get("verdict", "")
            reason = score_res.get("reason", "")
            print(f"[SCORE {score}] {summary['company']} — {summary['title']} | {reason}")

            if score < args.min_score:
                counts["skipped_low_score"] += 1
                skipped_jobs.append(
                    {
                        "title": summary["title"],
                        "company": summary["company"],
                        "score": score,
                        "verdict": verdict,
                        "reason": reason,
                        "url": url,
                    }
                )
                continue

            if args.dry_run:
                counts["applied"] += 1
                applied_jobs.append(
                    {
                        "title": summary["title"],
                        "company": summary["company"],
                        "score": score,
                        "verdict": verdict,
                        "reason": f"[DRY-RUN] {reason}",
                        "url": url,
                    }
                )
                continue

            apply_btns = [
                b
                for b in driver.find_elements(By.XPATH, "//button[normalize-space()='Apply' or contains(., 'Apply')]")
                if b.is_displayed() and b.is_enabled()
            ]
            if not apply_btns:
                counts["failed"] += 1
                continue

            submitted = False
            if not args.review:
                safe_click(driver, apply_btns[0])
                human_pause(1.5, 2.5)
                _handle_screening_modal(driver, client, summary["company"], summary["title"], jd_text, job_url=url)
                submitted = True
            else:
                choice = input(f"  [REVIEW] Apply to {summary['company']} ({summary['title']})? [Enter=yes / s=skip]: ").strip().lower()
                if choice != "s":
                    safe_click(driver, apply_btns[0])
                    human_pause(1.5, 2.5)
                    _handle_screening_modal(driver, client, summary["company"], summary["title"], jd_text, job_url=url)
                    submitted = True

            if submitted:
                counts["applied"] += 1
                applied_jobs.append(
                    {
                        "title": summary["title"],
                        "company": summary["company"],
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
                    "title": summary["title"],
                    "company": summary["company"],
                    "score": score,
                    "verdict": verdict,
                    "reason": reason,
                    "url": url,
                    "status": "applied" if submitted else "skipped_review",
                }
            )
    finally:
        shutdown_chrome(driver)
        generate_run_report(
            counts=counts,
            applied_jobs=applied_jobs,
            skipped_or_external_jobs=skipped_jobs,
            attempts=attempts,
            applied_csv=INSTAHYRE_CSV,
            open_in_browser=not args.no_report,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
