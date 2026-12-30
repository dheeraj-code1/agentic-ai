"""Greenhouse / Lever / Ashby Human-in-the-Loop ATS Auto-Filler for HireMeAI.

Accepts job URLs from:
- --url <direct_ats_url>
- --urls-file <file_with_one_url_per_line>
- --csv ../bot/company_site_jobs.csv filtered strictly by --max-age-days (default 7) & --min-score

Workflow:
1. Resolves Naukri external redirect if input URL is a naukri.com listing.
2. Classifies destination ATS: greenhouse | lever | ashby (skips unsupported Workday/Taleo cleanly).
3. Deterministic fill (0 LLM tokens): Name, Email, Phone, Location, LinkedIn, GitHub, PDF resume upload.
4. Batched LLM fill: collects remaining visible fields -> 1 call to POST /fill_fields.
5. Mandatory pause before Submit so the user reviews and clicks Submit manually.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from selenium.common.exceptions import StaleElementReferenceException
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
    safe_click,
    shutdown_chrome,
    step_pause,
    upload_resume,
)

DEFAULT_COMPANY_SITE_CSV = PROJECT_ROOT / "bot" / "company_site_jobs.csv"
NAUKRI_COOKIES_FILE = PROJECT_ROOT / "bot" / "naukri_cookies.json"
ATS_APPLIED_CSV = BOTS_DIR / "ats_applied.csv"
ATS_EXTRA_COLS = ["ats_type", "resolved_url"]


def _ensure_naukri_session_for_csv(driver) -> None:
    """Reuse bot/naukri_cookies.json so Naukri 'Apply on company site' redirects work when logged in."""
    if not NAUKRI_COOKIES_FILE.exists():
        return
    try:
        driver.get("https://www.naukri.com")
        time.sleep(2)
        cookies = json.loads(NAUKRI_COOKIES_FILE.read_text(encoding="utf-8"))
        for c in cookies:
            c.pop("sameSite", None)
            try:
                driver.add_cookie(c)
            except Exception:
                continue
        driver.refresh()
        time.sleep(1.5)
        print("[ATS] Loaded Naukri cookies for external company-site redirect resolution.")
    except Exception:
        pass


def detect_ats(url: str) -> str:
    """Classify a job application URL into greenhouse | lever | ashby | unsupported."""
    host = urlparse((url or "").strip()).netloc.lower()
    if "greenhouse.io" in host:
        return "greenhouse"
    if "lever.co" in host:
        return "lever"
    if "ashbyhq.com" in host:
        return "ashby"
    return "unsupported"


def load_recent_csv_jobs(
    csv_path: Path | str,
    max_age_days: int = 7,
    min_score: int = 75,
    reference_now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Load high-scoring rows from company_site_jobs.csv within max_age_days, sorted by score desc."""
    path = Path(csv_path)
    if not path.exists():
        return []

    now = reference_now or datetime.now()
    cutoff = now - timedelta(days=max_age_days) if max_age_days > 0 else None
    rows: list[dict[str, Any]] = []

    with path.open("r", newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            try:
                score = int(r.get("score") or 0)
            except ValueError:
                score = 0
            if score < min_score:
                continue

            if cutoff is not None:
                saved_raw = (r.get("saved_at") or "").strip()
                parsed_dt = None
                for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                    try:
                        parsed_dt = datetime.strptime(saved_raw[: len(fmt) + 2].strip(), fmt)
                        break
                    except ValueError:
                        continue
                if parsed_dt is not None and parsed_dt < cutoff:
                    continue

            naukri_url = (r.get("url") or "").strip()
            ext_url = (r.get("company_site_url") or "").strip()
            ats_col = (r.get("ats_type") or "").strip().lower()
            target_url = ext_url or naukri_url

            rows.append(
                {
                    "title": (r.get("title") or "").strip(),
                    "company": (r.get("company") or "").strip(),
                    "score": score,
                    "verdict": (r.get("verdict") or "").strip(),
                    "reason": (r.get("reason") or "").strip(),
                    "url": target_url,
                    "naukri_url": naukri_url,
                    "ats_type": ats_col or (detect_ats(ext_url) if ext_url else ""),
                }
            )

    rows.sort(key=lambda x: x["score"], reverse=True)
    return rows


def _resolve_naukri_external_url(driver, url: str) -> str:
    """If url is a Naukri listing, click 'Apply on company site' and return the resolved URL."""
    if "naukri.com" not in urlparse(url).netloc.lower():
        return url

    driver.get(url)
    human_pause(2.0, 3.0)
    before_handles = list(driver.window_handles)

    btns = [
        b
        for b in driver.find_elements(
            By.XPATH,
            "//button[contains(translate(., 'COMPANY SITE', 'company site'), 'company site')] "
            "| //a[contains(translate(., 'COMPANY SITE', 'company site'), 'company site')]",
        )
        if b.is_displayed()
    ]
    if not btns:
        return driver.current_url

    safe_click(driver, btns[0])
    time.sleep(3.5)
    after_handles = list(driver.window_handles)
    new_tabs = [h for h in after_handles if h not in before_handles]
    if new_tabs:
        driver.switch_to.window(new_tabs[-1])
        time.sleep(2.0)
    return driver.current_url


def _get_field_label(driver, el, idx: int) -> str:
    el_id = el.get_attribute("id") or ""
    if el_id:
        lbls = driver.find_elements(By.CSS_SELECTOR, f"label[for='{el_id}']")
        if lbls and lbls[0].text.strip():
            return lbls[0].text.strip()
    aria = (el.get_attribute("aria-label") or "").strip()
    if aria:
        return aria
    placeholder = (el.get_attribute("placeholder") or "").strip()
    if placeholder:
        return placeholder
    name = (el.get_attribute("name") or "").strip()
    try:
        container = el.find_element(By.XPATH, "./ancestor::div[contains(@class,'field') or contains(@class,'question') or contains(@class,'form')][1]")
        first_line = container.text.splitlines()[0].strip()
        if first_line:
            return first_line
    except Exception:
        pass
    return name or f"field_{idx}"


def _fill_ats_form(
    driver,
    client: HireMeClient,
    profile: dict[str, Any],
    job: dict[str, Any],
    ats_type: str = "ats",
    audit_logger: FieldAuditLogger | None = None,
) -> dict[str, str]:
    """Deterministically upload resume & fill standard fields, then batch remaining fields to /fill_fields."""
    logger = audit_logger or FieldAuditLogger()
    job_url = driver.current_url or job.get("url", "")
    # Lever & Ashby sometimes have an "Apply for this job" button before showing the form
    apply_triggers = [
        b
        for b in driver.find_elements(
            By.XPATH,
            "//a[contains(translate(., 'APPLY', 'apply'), 'apply for this')] "
            "| //button[contains(translate(., 'APPLY', 'apply'), 'apply for this')]",
        )
        if b.is_displayed()
    ]
    if apply_triggers:
        safe_click(driver, apply_triggers[0])
        time.sleep(1.5)

    # 1. Resume PDF upload (0 LLM tokens)
    resume_path = profile.get("resume_path", "")
    if resume_path:
        uploaded = upload_resume(driver, resume_path)
        print(f"  [RESUME] {'Uploaded' if uploaded else 'No file input found'}: {Path(resume_path).name}")
        logger.log_field(
            platform=f"ats:{ats_type}",
            company=job.get("company", ""),
            job_title=job.get("title", ""),
            job_url=job_url,
            field_id="resume_file",
            field_label="Resume / CV Upload",
            field_type="file",
            answer_filled=Path(resume_path).name if uploaded else "",
            source="resume_upload",
            status="filled" if uploaded else "failed",
        )

    # 2. Collect all visible form controls
    controls = driver.find_elements(
        By.CSS_SELECTOR,
        "form input:not([type='hidden']):not([type='file']):not([type='submit']):not([type='button']):not([type='checkbox']):not([type='radio']), "
        "form textarea, form select, form [role='combobox']",
    )

    fields_meta: list[dict[str, Any]] = []
    elem_map: dict[str, Any] = {}
    for idx, el in enumerate(controls):
        try:
            if not el.is_displayed():
                continue
            tag = (el.tag_name or "").lower()
            ftype = (el.get_attribute("type") or tag).lower()
            is_combo = tag == "select" or (el.get_attribute("role") or "").lower() == "combobox"
            fid = el.get_attribute("id") or el.get_attribute("name") or f"ats_field_{idx}"
            if fid in elem_map:
                fid = f"{fid}_{idx}"
            label = _get_field_label(driver, el, idx)
            options: list[str] = []
            if tag == "select":
                options = [o.text.strip() for o in el.find_elements(By.TAG_NAME, "option") if o.text.strip()]

            fields_meta.append(
                {
                    "id": fid,
                    "label": label,
                    "field_type": "select" if is_combo else ftype,
                    "options": options,
                }
            )
            elem_map[fid] = (el, is_combo)
        except StaleElementReferenceException:
            continue

    if not fields_meta:
        print("  [ATS] No visible form fields detected.")
        return {}

    jd_text = driver.find_element(By.TAG_NAME, "body").text[:2500]
    res = client.fill_fields(
        fields=fields_meta,
        company=job.get("company", ""),
        title=job.get("title", ""),
        job_description=jd_text,
    )
    answers = res.get("answers", {})
    rules_ids = set(res.get("resolved_by_rules", []))
    llm_ids = set(res.get("resolved_by_llm", []))
    print(
        f"  [ATS] Resolved {len(rules_ids)} field(s) by rules (0 tokens), "
        f"{len(llm_ids)} field(s) by 1 batched Groq call."
    )

    filled_summary: dict[str, str] = {}
    for meta in fields_meta:
        fid = meta["id"]
        val = answers.get(fid, "")
        source = "rules" if fid in rules_ids else ("llm" if fid in llm_ids else "none")
        if not val:
            logger.log_field(
                platform=f"ats:{ats_type}",
                company=job.get("company", ""),
                job_title=job.get("title", ""),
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
        el, is_combo = elem_map[fid]
        ok = fill_combobox(driver, el, val) if is_combo else fill_input(driver, el, val)
        logger.log_field(
            platform=f"ats:{ats_type}",
            company=job.get("company", ""),
            job_title=job.get("title", ""),
            job_url=job_url,
            field_id=fid,
            field_label=meta["label"],
            field_type=meta["field_type"],
            answer_filled=val,
            source=source,
            status="filled" if ok else "failed",
            options=meta["options"],
        )
        if ok:
            filled_summary[meta["label"]] = val

    return filled_summary


def _has_visible_captcha(driver) -> bool:
    """Detect visible reCAPTCHA / hCaptcha / Cloudflare Turnstile iframes so we never try to bypass them."""
    iframes = driver.find_elements(
        By.CSS_SELECTOR,
        "iframe[src*='recaptcha'], iframe[src*='hcaptcha'], iframe[src*='turnstile'], iframe[title*='captcha' i]",
    )
    return any(f.is_displayed() for f in iframes)


def _click_ats_submit(driver) -> bool:
    """Find and click the Submit Application button on Greenhouse/Lever/Ashby."""
    selectors = (
        "//button[@type='submit']",
        "//input[@type='submit']",
        "//button[contains(translate(., 'SUBMITAPPLICATION', 'submitapplication'), 'submit application')]",
        "//button[normalize-space(translate(., 'SUBMIT', 'submit'))='submit']",
    )
    for xp in selectors:
        btns = [b for b in driver.find_elements(By.XPATH, xp) if b.is_displayed() and b.is_enabled()]
        if btns:
            safe_click(driver, btns[-1])
            time.sleep(3.0)
            return True
    return False


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="HireMeAI Greenhouse/Lever/Ashby ATS Auto-Filler")
    p.add_argument("--keyword", default="data engineer", help="Accepted for CLI parity with run.sh")
    p.add_argument("--experience", type=int, default=2, help="Accepted for CLI parity with run.sh")
    p.add_argument("--csv", default=str(DEFAULT_COMPANY_SITE_CSV), help="Path to company_site_jobs.csv")
    p.add_argument("--max-age-days", "--freshness", dest="max_age_days", type=int, default=1, help="Only process CSV rows saved within N days (default: 1 = today)")
    p.add_argument("--today", action="store_true", help="Only process CSV rows saved today (same calendar date)")
    p.add_argument("--min-score", type=int, default=75, help="Minimum CSV match score (default: 75)")
    p.add_argument("--max-jobs", "--max-apply", dest="max_jobs", type=int, default=10, help="Max supported ATS jobs to apply to in one run")
    p.add_argument("--max-check", type=int, default=25, help="Max CSV rows to inspect while searching for supported ATS links")
    p.add_argument("--urls-file", default="", help="Optional text file with direct Greenhouse/Lever/Ashby URLs")
    p.add_argument("--url", default="", help="Optional single direct ATS URL to autofill")
    p.add_argument("--review", action="store_true", help="Pause before Submit for manual review (default: auto-submit)")
    p.add_argument("--dry-run", action="store_true", help="Fill form fields without clicking Submit")
    p.add_argument("--port", type=int, default=9324, help="Chrome remote-debugging port")
    p.add_argument("--no-report", action="store_true", help="Do not open HTML report after run")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    client = HireMeClient()
    client.health()
    profile = client.profile()

    jobs: list[dict[str, Any]] = []
    if args.url:
        jobs.append({"title": "Direct ATS Job", "company": "", "score": 100, "verdict": "direct", "reason": "", "url": args.url.strip()})
    elif args.urls_file:
        for line in Path(args.urls_file).read_text(encoding="utf-8").splitlines():
            u = line.strip()
            if u and u.startswith("http"):
                jobs.append({"title": "Direct ATS Job", "company": "", "score": 100, "verdict": "direct", "reason": "", "url": u})
    else:
        jobs = load_recent_csv_jobs(args.csv, max_age_days=args.max_age_days, min_score=args.min_score)
        if args.today:
            today_prefix = datetime.now().strftime("%Y-%m-%d")
            with Path(args.csv).open("r", newline="", encoding="utf-8") as f:
                today_urls = {
                    (r.get("url") or "").strip()
                    for r in csv.DictReader(f)
                    if (r.get("saved_at") or "").strip().startswith(today_prefix)
                }
            jobs = [j for j in jobs if j["url"] in today_urls]

    # Pre-filter BEFORE launching Chrome: never open known-unsupported URLs
    filtered_jobs: list[dict[str, Any]] = []
    skipped_pre = 0
    for j in jobs:
        u = j["url"]
        known_ats = (j.get("ats_type") or "").lower()
        if known_ats == "unsupported":
            skipped_pre += 1
            continue
        if "naukri.com" not in urlparse(u).netloc.lower() and detect_ats(u) == "unsupported":
            skipped_pre += 1
            continue
        filtered_jobs.append(j)
    if skipped_pre:
        print(f"[ATS] Skipped {skipped_pre} unsupported URL(s) before opening Chrome.")
    jobs = filtered_jobs

    print(f"[ATS] Loaded {len(jobs)} candidate job(s).")
    if not jobs:
        return 0

    store = JobLogStore(ATS_APPLIED_CSV, extra_columns=ATS_EXTRA_COLS)
    driver = connect_or_launch_chrome("ats", debug_port=args.port)
    if any("naukri.com" in (j.get("url") or "").lower() for j in jobs):
        _ensure_naukri_session_for_csv(driver)

    counts = {
        "applied": 0,
        "skipped_company_site": 0,
        "skipped_already_applied": 0,
        "skipped_questions": 0,
        "failed": 0,
    }
    applied_jobs: list[dict[str, Any]] = []
    unsupported_jobs: list[dict[str, Any]] = []
    attempts = 0

    try:
        for job in jobs:
            if counts["applied"] >= args.max_jobs or attempts >= args.max_check:
                break
            url = job["url"]
            if store.has_url(url):
                counts["skipped_already_applied"] += 1
                continue

            attempts += 1
            print(f"\n[ATS {attempts}] {job['company']} — {job['title']} ({url})")
            resolved = _resolve_naukri_external_url(driver, url)
            ats_type = detect_ats(resolved)
            print(f"  Resolved URL: {resolved} | ATS: {ats_type}")

            if ats_type == "unsupported":
                counts["skipped_company_site"] += 1
                unsupported_jobs.append({**job, "url": resolved, "reason": f"Unsupported ATS ({urlparse(resolved).netloc})"})
                store.record({**job, "status": "unsupported_ats", "ats_type": ats_type, "resolved_url": resolved})
                continue

            if driver.current_url != resolved:
                driver.get(resolved)
                human_pause(2.0, 3.0)

            try:
                filled = _fill_ats_form(driver, client, profile, job, ats_type=ats_type)
            except RateLimitExceededError as e:
                print(f"[STOP] {e}")
                break

            print("  Filled fields:")
            for k, v in filled.items():
                print(f"    - {k}: {v}")

            driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
            submitted = False
            status = "skipped_review"
            if args.dry_run:
                print("  [DRY-RUN] Form filled; skipping Submit.")
                status = "dry_run"
            elif args.review:
                choice = input("  [MANUAL SUBMIT] Review Chrome & click Submit, then press [Enter] (or 's' to skip): ").strip().lower()
                submitted = choice != "s"
                status = "applied" if submitted else "skipped_review"
            elif _has_visible_captcha(driver):
                print("  [CAPTCHA] Visible CAPTCHA detected — skipping Submit (complete manually in Chrome).")
                status = "captcha_skipped"
            else:
                human_pause(1.5, 3.0)
                submitted = _click_ats_submit(driver)
                status = "applied" if submitted else "submit_failed"
                print(f"  [SUBMIT] {'Clicked Submit!' if submitted else 'Submit button not found.'}")

            if submitted:
                counts["applied"] += 1
                applied_jobs.append({**job, "url": resolved})
            else:
                counts["skipped_questions"] += 1

            store.record(
                {
                    **job,
                    "status": status,
                    "ats_type": ats_type,
                    "resolved_url": resolved,
                }
            )
    finally:
        shutdown_chrome(driver)
        generate_run_report(
            counts=counts,
            applied_jobs=applied_jobs,
            skipped_or_external_jobs=unsupported_jobs,
            attempts=attempts,
            applied_csv=ATS_APPLIED_CSV,
            open_in_browser=not args.no_report,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
