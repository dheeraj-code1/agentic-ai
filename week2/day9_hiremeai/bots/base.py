"""Shared infrastructure for HireMeAI multi-platform adapters.

Provides:
- Chrome remote-debugging attach mode (beats Cloudflare cdc_ leaks & SingletonLock crashes)
- IPv4-safe ChromeDriver resolution (reusing cached ~/.wdm drivers)
- Universal form controls (native <select> + React/ARIA comboboxes + file upload)
- 0-token title/experience/company pre-filter
- Typed HTTP client for backend /health, /profile, /score, /pitch, /fill_fields
- CSV job log store with URL deduplication & utils/report.py integration
"""

from __future__ import annotations

import atexit
import csv
import json
import os
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

from selenium import webdriver
from selenium.common.exceptions import (
    ElementClickInterceptedException,
    NoSuchElementException,
    StaleElementReferenceException,
    TimeoutException,
    UnexpectedTagNameException,
)
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import Select, WebDriverWait
from webdriver_manager.chrome import ChromeDriverManager

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BOTS_DIR = Path(__file__).resolve().parent
CHROME_PROFILES_DIR = BOTS_DIR / ".chrome_profile"
LOGS_DIR = PROJECT_ROOT / "logs"
FILLED_FIELDS_CSV = LOGS_DIR / "filled_fields.csv"
FILLED_FIELDS_JSONL = LOGS_DIR / "filled_fields.jsonl"

if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from utils.report import save_and_open_job_report  # noqa: E402

DEFAULT_EXCLUDED_COMPANIES = ["infosys", "mfilterit", "six dee"]

_NON_DATA_TITLE_PATTERNS = (
    r"\bfront[\s-]?end\b",
    r"\breact\s+(native|developer|engineer)\b",
    r"\bangular\b",
    r"\bios\b",
    r"\bandroid\b",
    r"\bflutter\b",
    r"\bqa\b",
    r"\bquality\s+assurance\b",
    r"\bmanual\s+test",
    r"\bsales\b",
    r"\bbusiness\s+development\b",
    r"\baccount\s+executive\b",
    r"\bhr\b",
    r"\brecruiter\b",
    r"\bui/ux\b",
    r"\bgraphic\s+design",
    r"\bcontent\s+writer\b",
    r"\bcustomer\s+support\b",
    r"\bsap\b",
    r"\bsalesforce\b",
    r"\bdevops\s+architect\b",
    r"\bprincipal\b",
    r"\bstaff\s+engineer\b",
    r"\bdirector\b",
    r"\bvp\b",
    r"\bhead\s+of\b",
)

_POSITIVE_ROLE_KEYWORDS = (
    "data",
    "etl",
    "elt",
    "spark",
    "pyspark",
    "databricks",
    "analytics",
    "pipeline",
    "warehouse",
    "bi ",
    "python",
    "backend",
    "back-end",
    "back end",
    "platform",
    "ai ",
    "ml ",
    "machine learning",
    "software engineer",
    "founding engineer",
)


class RateLimitExceededError(RuntimeError):
    """Raised when the backend returns HTTP 429 (Groq daily token cap hit)."""


# =========================================================
# ChromeDriver & Chrome Remote-Debugging Attach Mode
# =========================================================
def _find_chrome_binary() -> str:
    for binary in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        path = shutil.which(binary)
        if path:
            return path
    raise RuntimeError("No Chrome/Chromium binary found in PATH.")


def _installed_chrome_major() -> int | None:
    try:
        binary = _find_chrome_binary()
        out = subprocess.check_output([binary, "--version"], text=True, timeout=10)
        match = re.search(r"(\d+)\.", out)
        return int(match.group(1)) if match else None
    except Exception:
        return None


def _cached_chromedriver() -> str | None:
    """Return newest cached chromedriver matching installed Chrome major version."""
    root = Path.home() / ".wdm" / "drivers" / "chromedriver" / "linux64"
    if not root.is_dir():
        return None
    major = _installed_chrome_major()
    candidates = []
    for binary in root.glob("*/chromedriver-linux64/chromedriver"):
        version = binary.parents[1].name
        parts = version.split(".")
        if not parts[0].isdigit():
            continue
        if major is not None and int(parts[0]) != major:
            continue
        if not os.access(binary, os.X_OK):
            continue
        candidates.append((tuple(int(p) if p.isdigit() else 0 for p in parts), binary))
    if not candidates:
        return None
    candidates.sort()
    return str(candidates[-1][1])


def _install_chromedriver_over_ipv4() -> str:
    original = socket.getaddrinfo

    def getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        if family == socket.AF_UNSPEC:
            family = socket.AF_INET
        return original(host, port, family, type, proto, flags)

    socket.getaddrinfo = getaddrinfo
    try:
        return ChromeDriverManager().install()
    finally:
        socket.getaddrinfo = original


def _is_port_open(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


_MANAGED_CHROME_PROCS: dict[int, subprocess.Popen] = {}


def connect_or_launch_chrome(profile_name: str, debug_port: int = 9322) -> webdriver.Chrome:
    """Launch a real OS Chrome process on debug_port (if not running) and attach Selenium.

    Attaching via debuggerAddress avoids Cloudflare cdc_ leaks on initial navigation
    and prevents SingletonLock crashes if a previous Python run exited unexpectedly.
    Tracks the spawned Chrome process so shutdown_chrome() closes everything cleanly.
    """
    profile_dir = CHROME_PROFILES_DIR / profile_name
    profile_dir.mkdir(parents=True, exist_ok=True)

    proc: subprocess.Popen | None = None
    if not _is_port_open(debug_port):
        chrome_bin = _find_chrome_binary()
        cmd = [
            chrome_bin,
            f"--remote-debugging-port={debug_port}",
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-size=1360,900",
        ]
        print(f"[CHROME] Launching persistent Chrome ({profile_name}) on port {debug_port}...")
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        for _ in range(30):
            if _is_port_open(debug_port):
                break
            time.sleep(0.5)
        else:
            _terminate_proc_group(proc)
            raise RuntimeError(f"Chrome did not open debug port {debug_port} within 15s.")
    else:
        print(f"[CHROME] Attaching to existing Chrome session on port {debug_port}...")

    options = Options()
    options.add_experimental_option("debuggerAddress", f"127.0.0.1:{debug_port}")

    driver_path = _cached_chromedriver() or _install_chromedriver_over_ipv4()
    service = Service(driver_path)
    driver = webdriver.Chrome(service=service, options=options)
    if proc is not None:
        _MANAGED_CHROME_PROCS[id(driver)] = proc
    setattr(driver, "_hireme_debug_port", debug_port)
    return driver


def _terminate_proc_group(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def shutdown_chrome(driver: webdriver.Chrome | None) -> None:
    """Dedicated shutdown: close Selenium, close Chrome browser process, and clean up port."""
    if driver is None:
        return
    proc = _MANAGED_CHROME_PROCS.pop(id(driver), None)
    debug_port = getattr(driver, "_hireme_debug_port", None)
    try:
        # Ask Chrome to close cleanly via DevTools / Selenium
        for handle in list(driver.window_handles):
            try:
                driver.switch_to.window(handle)
                driver.close()
            except Exception:
                pass
    except Exception:
        pass
    try:
        driver.quit()
    except Exception:
        pass
    _terminate_proc_group(proc)
    # If attached to an already-open Chrome on our dedicated debug port, close it cleanly too
    if proc is None and debug_port is not None:
        try:
            subprocess.run(
                ["pkill", "-f", f"--remote-debugging-port={debug_port}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
        except Exception:
            pass
    print(f"[SHUTDOWN] Closed Chrome session cleanly (port {debug_port}).")


def _cleanup_all_managed_chrome() -> None:
    for proc in list(_MANAGED_CHROME_PROCS.values()):
        _terminate_proc_group(proc)
    _MANAGED_CHROME_PROCS.clear()


atexit.register(_cleanup_all_managed_chrome)


def step_pause(low: float = 1.0, high: float = 2.0) -> None:
    """Consistent 1-2 second human-paced pause after every browser step."""
    time.sleep(random.uniform(low, high))


def human_pause(low: float = 1.2, high: float = 2.2) -> None:
    time.sleep(random.uniform(low, high))


def load_cookies(driver: webdriver.Chrome, domain_url: str, cookie_file: Path | str) -> bool:
    """Load saved Selenium cookies from JSON (same pattern as bot/naukri_cookies.json)."""
    path = Path(cookie_file)
    if not path.is_file():
        return False
    try:
        driver.get(domain_url)
        time.sleep(1.5)
        cookies = json.loads(path.read_text(encoding="utf-8"))
        for c in cookies:
            c = dict(c)
            c.pop("sameSite", None)
            try:
                driver.add_cookie(c)
            except Exception:
                continue
        driver.refresh()
        time.sleep(1.5)
        print(f"[COOKIES] Loaded session cookies from {path.name}")
        return True
    except Exception as e:
        print(f"[COOKIES] Could not load {path.name}: {e}")
        return False


def save_cookies(driver: webdriver.Chrome, cookie_file: Path | str) -> None:
    """Persist current browser session cookies to JSON for future runs."""
    path = Path(cookie_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(driver.get_cookies(), indent=2), encoding="utf-8")
    print(f"[COOKIES] Saved session cookies to {path.name}")


# =========================================================
# Universal Form Controls (Native + React/ARIA Comboboxes)
# =========================================================
def safe_click(driver: webdriver.Chrome, element) -> None:
    driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", element)
    time.sleep(0.2)
    try:
        element.click()
    except ElementClickInterceptedException:
        driver.execute_script("arguments[0].click();", element)
    step_pause(1.0, 1.8)


def fill_input(driver: webdriver.Chrome, element, value: str) -> bool:
    """Clear and fill an <input> or <textarea> (works with React controlled inputs)."""
    if value is None or str(value) == "":
        return False
    val_str = str(value)
    driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", element)
    time.sleep(0.15)
    try:
        element.click()
        element.send_keys(Keys.CONTROL, "a")
        element.send_keys(Keys.BACKSPACE)
        element.send_keys(val_str)
        step_pause(1.0, 1.6)
        return True
    except Exception:
        # Fallback for React controlled inputs via native setter
        driver.execute_script(
            """
            const el = arguments[0];
            const val = arguments[1];
            const proto = el.tagName === 'TEXTAREA'
                ? window.HTMLTextAreaElement.prototype
                : window.HTMLInputElement.prototype;
            const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
            setter.call(el, val);
            el.dispatchEvent(new Event('input', { bubbles: true }));
            el.dispatchEvent(new Event('change', { bubbles: true }));
            """,
            element,
            val_str,
        )
        step_pause(1.0, 1.6)
        return True


def _pick_best_option(opts: list[Any], target_lower: str) -> Any | None:
    """Rank dropdown options: exact > starts-with > whole-word > substring.

    Prevents bugs like 'India' matching 'British Indian Ocean Territory (+246)' before 'India (+91)'.
    """
    scored: list[tuple[int, int, Any]] = []
    word_rx = re.compile(rf"\b{re.escape(target_lower)}\b")
    for idx, o in enumerate(opts):
        try:
            txt = o.text.strip().lower()
        except StaleElementReferenceException:
            continue
        if not txt or txt in ("select...", "select", "loading...", "no options"):
            continue
        if txt == target_lower:
            rank = 0
        elif txt.startswith(target_lower) and (
            len(txt) == len(target_lower) or txt[len(target_lower)] in (" ", ",", "(", "+", "-", "/")
        ):
            rank = 1
        elif word_rx.search(txt):
            rank = 2
        elif target_lower in txt:
            rank = 3
        else:
            continue
        scored.append((rank, idx, o))
    if not scored:
        return None
    scored.sort(key=lambda x: (x[0], x[1]))
    return scored[0][2]


def fill_combobox(driver: webdriver.Chrome, element, value: str, timeout: float = 5.0) -> bool:
    """Fill either a native <select> or a React-Select / ARIA role='combobox' control."""
    if not value:
        return False
    target = str(value).strip()
    target_lower = target.lower()

    tag = (element.tag_name or "").lower()
    if tag == "select":
        try:
            sel = Select(element)
            best = _pick_best_option(sel.options, target_lower)
            if best is not None:
                sel.select_by_visible_text(best.text)
                return True
        except UnexpectedTagNameException:
            pass
        return False

    # React-Select / ARIA combobox (Greenhouse job-boards, Ashby, Wellfound)
    try:
        safe_click(driver, element)
        time.sleep(0.35)

        input_el = element if tag == "input" else None
        if input_el is None:
            inputs = element.find_elements(By.CSS_SELECTOR, "input")
            input_el = inputs[0] if inputs else None

        if input_el is not None:
            try:
                input_el.send_keys(Keys.CONTROL, "a")
                input_el.send_keys(Keys.BACKSPACE)
                input_el.send_keys(target)
                time.sleep(0.8)  # allow async autocomplete (e.g. Google Places city lookup) to populate
            except Exception:
                pass

        option_selectors = (
            "[role='option']",
            "[id*='-option-']",
            "li[id*='option']",
        )
        end_time = time.time() + timeout
        while time.time() < end_time:
            for css in option_selectors:
                opts = [o for o in driver.find_elements(By.CSS_SELECTOR, css) if o.is_displayed()]
                if not opts:
                    continue
                best = _pick_best_option(opts, target_lower)
                if best is not None:
                    safe_click(driver, best)
                    time.sleep(0.3)
                    return True
            time.sleep(0.35)
    except (StaleElementReferenceException, TimeoutException, NoSuchElementException):
        return False
    return False


def upload_resume(driver: webdriver.Chrome, resume_path: str) -> bool:
    """Locate the first file input on the page and upload resume_path."""
    path = Path(resume_path)
    if not path.is_file():
        print(f"[UPLOAD] Resume file not found: {resume_path}")
        return False
    file_inputs = driver.find_elements(By.CSS_SELECTOR, "input[type='file']")
    for inp in file_inputs:
        try:
            inp.send_keys(str(path.resolve()))
            time.sleep(0.8)
            return True
        except Exception:
            continue
    return False


# =========================================================
# 0-Token Pre-Filter & Freshness Parsers
# =========================================================
def parse_age_days(text: str) -> int | None:
    """Parse relative posting/activity strings like '2 days ago', '1 week ago', 'today'."""
    if not text:
        return None
    s = text.lower().strip()
    if any(k in s for k in ("today", "just now", "minute", "hour", "moments ago")):
        return 0
    if "yesterday" in s:
        return 1
    m = re.search(r"(\d+)\s*\+?\s*(days?|d)\b", s)
    if m:
        return int(m.group(1))
    m = re.search(r"(\d+)\s*\+?\s*(weeks?|wks?|w)\b", s)
    if m:
        return int(m.group(1)) * 7
    m = re.search(r"(\d+)\s*\+?\s*(months?|mos?)\b", s)
    if m:
        return int(m.group(1)) * 30
    return None


def parse_min_experience_years(text: str) -> int | None:
    """Extract minimum required years of experience from strings like '3-5 yrs', '4+ years'."""
    if not text:
        return None
    s = text.lower()
    m = re.search(r"(\d+)\s*(?:[-–to]+\s*\d+|\+)?\s*(?:yrs?|years?)", s)
    return int(m.group(1)) if m else None


def parse_salary_lpa(text: str) -> float | None:
    """Extract maximum listed INR salary in LPA from Wellfound/Instahyre salary text."""
    if not text:
        return None
    s = text.lower().replace(",", "")
    if "unpaid" in s:
        return 0.0
    # ₹10L – ₹18L or 8-12 LPA
    lakhs = [float(x) for x in re.findall(r"(\d+(?:\.\d+)?)\s*(?:lpa|l\b|lakhs?|lacs?)", s)]
    if lakhs:
        return max(lakhs)
    # ₹1000000 – ₹1500000
    inr = [float(x) / 100000.0 for x in re.findall(r"(?:₹|inr|rs\.?)\s*(\d{6,8})", s)]
    if inr:
        return max(inr)
    return None


def parse_team_size(text: str) -> int | None:
    """Extract approximate upper team size from strings like '11-50 employees', '51-200'."""
    if not text:
        return None
    s = text.lower().replace(",", "")
    m = re.search(r"(\d+)\s*[-–]\s*(\d+)", s)
    if m:
        return int(m.group(2))
    m = re.search(r"(\d+)\+?\s*(?:employees|people|members)", s)
    if m:
        return int(m.group(1))
    return None


def passes_quick_prefilter(
    title: str,
    min_exp_years: int | None = None,
    company: str = "",
    excluded_companies: list[str] | None = None,
    max_required_min_exp: int = 3,
) -> tuple[bool, str]:
    """0-token pre-filter before calling /score. Returns (passed, reason)."""
    comp_lower = (company or "").lower().strip()
    for exc in excluded_companies if excluded_companies is not None else DEFAULT_EXCLUDED_COMPANIES:
        if exc.lower().strip() and exc.lower().strip() in comp_lower:
            return False, f"excluded company ({exc})"

    if min_exp_years is not None and min_exp_years > max_required_min_exp:
        return False, f"requires {min_exp_years}+ yrs exp"

    title_lower = (title or "").lower().strip()
    if title_lower:
        for pat in _NON_DATA_TITLE_PATTERNS:
            if re.search(pat, title_lower):
                return False, f"non-target title ({title})"
        if not any(kw in title_lower for kw in _POSITIVE_ROLE_KEYWORDS):
            return False, f"title lacks data/backend keywords ({title})"

    return True, "ok"


# =========================================================
# Backend HTTP Client
# =========================================================
class HireMeClient:
    def __init__(self, base_url: str | None = None, timeout: int = 60):
        self.base_url = (base_url or os.getenv("API_BASE_URL", "http://127.0.0.1:8000")).rstrip("/")
        self.timeout = timeout

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="ignore")
            if e.code == 429:
                raise RateLimitExceededError(body or "Groq rate limit exceeded") from e
            raise RuntimeError(f"{method} {url} -> HTTP {e.code}: {body}") from e

    def health(self) -> dict[str, Any]:
        return self._request("GET", "/health")

    def profile(self) -> dict[str, Any]:
        return self._request("GET", "/profile")

    def score(
        self,
        job_description: str,
        title: str = "",
        experience: str = "",
        location: str = "",
        salary: str = "",
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/score",
            {
                "job_description": job_description,
                "title": title,
                "experience": experience,
                "location": location,
                "salary": salary,
            },
        )

    def pitch(
        self,
        company: str,
        title: str,
        job_description: str,
        hiring_manager: str = "",
        max_words: int = 50,
    ) -> str:
        res = self._request(
            "POST",
            "/pitch",
            {
                "company": company,
                "title": title,
                "job_description": job_description,
                "hiring_manager": hiring_manager,
                "max_words": max_words,
            },
        )
        return res.get("pitch", "")

    def fill_fields(
        self,
        fields: list[dict[str, Any]],
        company: str = "",
        title: str = "",
        job_description: str = "",
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            "/fill_fields",
            {
                "company": company,
                "title": title,
                "job_description": job_description,
                "fields": fields,
            },
        )


# =========================================================
# CSV Job Log Store & Report Helper
# =========================================================
class JobLogStore:
    BASE_COLUMNS = ["saved_at", "title", "company", "score", "verdict", "reason", "url", "status"]

    def __init__(self, csv_path: Path | str, extra_columns: list[str] | None = None):
        self.csv_path = Path(csv_path)
        self.columns = list(self.BASE_COLUMNS) + [c for c in (extra_columns or []) if c not in self.BASE_COLUMNS]
        self.seen_urls: set[str] = set()
        self._load_existing()

    def _load_existing(self) -> None:
        if not self.csv_path.exists():
            return
        with self.csv_path.open("r", newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                url = (row.get("url") or "").strip()
                if url:
                    self.seen_urls.add(url)

    def has_url(self, url: str) -> bool:
        return (url or "").strip() in self.seen_urls

    def record(self, row: dict[str, Any]) -> None:
        url = (row.get("url") or "").strip()
        if url and url in self.seen_urls:
            return
        self.csv_path.parent.mkdir(parents=True, exist_ok=True)
        write_header = not self.csv_path.exists() or self.csv_path.stat().st_size == 0
        payload = {col: row.get(col, "") for col in self.columns}
        if not payload["saved_at"]:
            payload["saved_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
        with self.csv_path.open("a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=self.columns)
            if write_header:
                writer.writeheader()
            writer.writerow(payload)
        if url:
            self.seen_urls.add(url)


def generate_run_report(
    counts: dict[str, int],
    applied_jobs: list[dict[str, Any]],
    skipped_or_external_jobs: list[dict[str, Any]],
    attempts: int,
    pages_visited: int = 1,
    applied_csv: Path | str | None = None,
    open_in_browser: bool = True,
) -> Path:
    return save_and_open_job_report(
        counts=counts,
        applied_jobs=applied_jobs,
        company_site_jobs=skipped_or_external_jobs,
        attempts=attempts,
        pages_visited=pages_visited,
        applied_csv=applied_csv,
        open_in_browser=open_in_browser,
    )


# =========================================================
# Persistent Per-Field Q&A Audit Logger (CSV + JSONL)
# =========================================================
class FieldAuditLogger:
    """Logs every form field / screening question and the exact answer filled."""

    COLUMNS = [
        "timestamp",
        "platform",
        "company",
        "job_title",
        "job_url",
        "field_id",
        "field_label",
        "field_type",
        "options",
        "answer_filled",
        "source",
        "status",
    ]

    def __init__(
        self,
        csv_path: Path | str = FILLED_FIELDS_CSV,
        jsonl_path: Path | str = FILLED_FIELDS_JSONL,
    ):
        self.csv_path = Path(csv_path)
        self.jsonl_path = Path(jsonl_path)

    def log_field(
        self,
        *,
        platform: str,
        company: str,
        job_title: str,
        job_url: str,
        field_id: str,
        field_label: str,
        field_type: str,
        answer_filled: str,
        source: str,
        status: str = "filled",
        options: list[str] | None = None,
    ) -> None:
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        opts_list = options or []
        opts_str = " | ".join(opts_list[:15])
        row = {
            "timestamp": ts,
            "platform": platform,
            "company": company or "",
            "job_title": job_title or "",
            "job_url": job_url or "",
            "field_id": field_id or "",
            "field_label": (field_label or "").replace("\n", " ").strip(),
            "field_type": field_type or "text",
            "options": opts_str,
            "answer_filled": (answer_filled or "").replace("\n", " ").strip(),
            "source": source,
            "status": status,
        }

        self.csv_path.parent.mkdir(parents=True, exist_ok=True)
        write_header = not self.csv_path.exists() or self.csv_path.stat().st_size == 0
        with self.csv_path.open("a", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=self.COLUMNS)
            if write_header:
                writer.writeheader()
            writer.writerow(row)

        self.jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        jsonl_obj = {**row, "options": opts_list}
        with self.jsonl_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(jsonl_obj, ensure_ascii=False) + "\n")

        print(f"    [Q&A LOG | {source} | {status}] {row['field_label']} ({row['field_id']}) => {row['answer_filled']!r}")
