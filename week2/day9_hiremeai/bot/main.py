import argparse
import re
import shutil
import socket
import subprocess
import time
import os
import sys
import csv
import json
from datetime import date, datetime
from pathlib import Path
import traceback
import urllib.parse
import urllib.request
import urllib.error
from html import unescape
from dotenv import load_dotenv
# from naukri_credentials import EMAIL, PASSWORD
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait, Select
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.common.action_chains import ActionChains
from selenium.common.exceptions import (
    ElementClickInterceptedException,
    StaleElementReferenceException,
    TimeoutException,
    NoSuchElementException,
)
from webdriver_manager.chrome import ChromeDriverManager

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from utils.report import save_and_open_job_report
HEADLESS_MODE = False
BROWSER_SCALE = 0.80  # Chrome UI/page zoom scale
BROWSER_SCREEN_COVERAGE = 0.75  # Fraction of screen width & height (0.75 = 75% of screen)
BROWSER_WINDOW_SIZE = None  # Optional explicit (width, height) in px; overrides BROWSER_SCREEN_COVERAGE
BROWSER_WINDOW_POSITION = None  # Optional (x, y) in px, e.g. (0, 0); None lets OS place it

load_dotenv(Path(__file__).resolve().parent / ".env")

EMAIL = os.environ["NAUKRI_EMAIL"]
PASSWORD = os.environ["NAUKRI_PASSWORD"]
COOKIE_FILE = "naukri_cookies.json"

MAX_JOBS_TO_APPLY = 10
MAX_JOBS_TO_CHECK = 200   # total jobs to open across all pages, applied or skipped
MAX_SCROLLS_TO_LOAD_JOBS = 20
MAX_PAGES = 10       # how many result pages to walk through before giving up
SEARCH_KEYWORD = "data engineer"
FRESHNESS_DAYS = 1    # Naukri's "jobAge" filter: 1, 3, 7, 15, 30
EXPERIENCE_YEARS = 2    # Naukri's "experience" filter, in years (0-30)

CHAT_API_URL = os.getenv("CHAT_API_URL", "http://127.0.0.1:8000/chat_naukari")
SCORE_API_URL = os.getenv("SCORE_API_URL", "http://127.0.0.1:8000/score")
MAX_FORM_QUESTIONS = 15
AFTER_ANSWER_WAIT_SECONDS = 4  # wait for next question, always under 1 minute
FINALIZE_WAIT_SECONDS = 20  # after thank-you: wait for final Save / popup close / Applied
POST_APPLY_WAIT_SECONDS = 15  # poll for screening chat OR Applied after clicking Apply

SCORE_FILTER_ENABLED = True # Turn this on to score resume vs JD and apply only when score >= MIN_MATCH_SCORE.
MIN_MATCH_SCORE = 55 # Minimum score to apply to a job

EXCLUDED_COMPANIES = ['infosys','mfilterit'] # Companies to skip. Matched case-insensitively as a substring, so "infosys" also skips "Infosys Limited". Leave empty to process all.
MAX_APPLIES_PER_COMPANY = 5  # Cap successful applies per company (0 = no cap).
COMPANY_CAP_COOLDOWN_DAYS = 2  # After hitting the cap, allow again once this many calendar days have passed.
COMPANY_APPLY_LIMITS_FILE = "company_apply_limits.json"  # {company_key: {count, last_applied}}
COMPANY_SITE_JOBS_FILE = "company_site_jobs.csv" # Jobs that pass the score check but only offer "Apply on company site".
APPLIED_JOBS_FILE = "applied_jobs.csv" # Jobs the bot applied to, same columns as COMPANY_SITE_JOBS_FILE.
OPEN_HTML_REPORT = True # Save an HTML run summary and open it in the browser when the bot finishes.
LOCATION_FILTER_ENABLED = False # True: tick the LOCATIONS below in the sidebar. False: search all locations.

LOCATIONS = {
    "noida":         ["noida"],
    "greater noida": ["greater noida"],
    "delhi":         ["delhi / ncr", "delhi", "new delhi"],
    "gurugram":      ["gurugram", "gurgaon", "gurugram/gurgaon", "gurgaon/gurugram"],
}

# Temporary test list. If non-empty, get_job_links() returns these instead of
# scraping the search page. Clear this list to restore normal search.
TEST_JOB_URLS = []


# =========================================================
# Driver setup
# =========================================================
def _installed_chrome_major():
    for binary in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        path = shutil.which(binary)
        if not path:
            continue
        try:
            out = subprocess.check_output([path, "--version"], text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            continue
        match = re.search(r"(\d+)\.", out)
        if match:
            return int(match.group(1))
    return None


def _cached_chromedriver():
    """Newest on-disk chromedriver for this Chrome major.

    ChromeDriverManager asks googlechromelabs.github.io for the version before
    it uses the cache. That lookup prefers IPv6 here and the handshake never
    finishes, so startup hangs with no further output.
    """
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
        candidates.append((tuple(int(part) if part.isdigit() else 0 for part in parts), binary))
    if not candidates:
        return None
    candidates.sort()
    return str(candidates[-1][1])


def _install_chromedriver_over_ipv4():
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


def _detect_screen_size():
    """Return the primary display resolution (width, height) in physical pixels."""
    if sys.platform.startswith("linux"):
        if shutil.which("xrandr") and os.environ.get("DISPLAY"):
            try:
                out = subprocess.check_output(["xrandr", "--current"], text=True, timeout=5)
                for pattern in (
                    r"\bconnected\s+primary\s+(\d+)x(\d+)",
                    r"\bconnected\s+(\d+)x(\d+)\+",
                    r"^\s+(\d+)x(\d+)\s+.*\*",
                ):
                    match = re.search(pattern, out, re.MULTILINE)
                    if match:
                        return int(match.group(1)), int(match.group(2))
            except (OSError, subprocess.SubprocessError):
                pass

        for status_path in sorted(Path("/sys/class/drm").glob("card*-*/status")):
            try:
                if status_path.read_text().strip() != "connected":
                    continue
                modes_path = status_path.with_name("modes")
                first_mode = modes_path.read_text().splitlines()[0].strip()
                match = re.match(r"^(\d+)x(\d+)$", first_mode)
                if match:
                    return int(match.group(1)), int(match.group(2))
            except (OSError, IndexError):
                continue

    elif sys.platform == "win32":
        try:
            import ctypes
            user32 = ctypes.windll.user32
            w, h = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
            if w > 0 and h > 0:
                return int(w), int(h)
        except Exception:
            pass

    return 1920, 1080


def _resolve_browser_window_size():
    """Return (dip_width, dip_height, target_px_w, target_px_h, screen_size)."""
    screen_size = _detect_screen_size()
    if BROWSER_WINDOW_SIZE:
        target_w, target_h = BROWSER_WINDOW_SIZE
    elif BROWSER_SCREEN_COVERAGE:
        target_w = int(round(screen_size[0] * BROWSER_SCREEN_COVERAGE))
        target_h = int(round(screen_size[1] * BROWSER_SCREEN_COVERAGE))
    else:
        return None

    scale = BROWSER_SCALE or 1.0
    # Chrome interprets --window-size in DIPs and multiplies by --force-device-scale-factor.
    dip_w = int(round(target_w / scale))
    dip_h = int(round(target_h / scale))
    return dip_w, dip_h, target_w, target_h, screen_size


def create_driver():
    options = Options()
    if HEADLESS_MODE:
        options.add_argument("--headless=new")
    resolved = _resolve_browser_window_size()
    if resolved:
        dip_w, dip_h, target_w, target_h, (screen_w, screen_h) = resolved
        options.add_argument(f"--window-size={dip_w},{dip_h}")
        print(
            f"Browser window: {target_w}x{target_h} px "
            f"(screen {screen_w}x{screen_h}, scale {BROWSER_SCALE})"
        )
    if BROWSER_WINDOW_POSITION:
        x, y = BROWSER_WINDOW_POSITION
        options.add_argument(f"--window-position={x},{y}")
    options.add_argument(f"--force-device-scale-factor={BROWSER_SCALE}")
    options.add_argument("--disable-blink-features=AutomationControlled")
    # Keep the bot running at normal speed when covered behind other windows.
    options.add_argument("--disable-backgrounding-occluded-windows")
    options.add_argument("--disable-renderer-backgrounding")
    options.add_argument("--disable-background-timer-throttling")
    driver_path = _cached_chromedriver()
    if driver_path:
        print(f"Using cached chromedriver: {driver_path}")
    else:
        print("No cached chromedriver for this Chrome; downloading over IPv4")
        driver_path = _install_chromedriver_over_ipv4()
    return webdriver.Chrome(
        service=Service(driver_path),
        options=options,
    )


# =========================================================
# Cookies
# =========================================================
def save_cookies(driver):
    try:
        cookies = driver.get_cookies()
        with open(COOKIE_FILE, "w") as f:
            json.dump(cookies, f, indent=4)
        print("Cookies saved")
    except Exception:
        print("Could not save cookies")
        traceback.print_exc()


def load_cookies(driver):
    if not os.path.exists(COOKIE_FILE):
        return False
    try:
        with open(COOKIE_FILE, "r") as f:
            cookies = json.load(f)
        for cookie in cookies:
            try:
                cookie.pop("sameSite", None)
                driver.add_cookie(cookie)
            except Exception as e:
                print("Cookie error:", e)
        print("Cookies loaded")
        return True
    except Exception:
        print("Could not load cookies")
        traceback.print_exc()
        return False


# =========================================================
# Login
# =========================================================
def login(driver):
    driver.get("https://www.naukri.com")
    time.sleep(3)

    if os.path.exists(COOKIE_FILE):
        print("Trying saved cookies...")
        load_cookies(driver)
        driver.refresh()
        time.sleep(5)

        if "nlogin" not in driver.current_url:
            print("Login successful using cookies")
            return

    driver.get("https://www.naukri.com/nlogin/login")
    wait = WebDriverWait(driver, 20)

    try:
        email = wait.until(EC.presence_of_element_located((By.ID, "usernameField")))
        email.send_keys(EMAIL)

        password = driver.find_element(By.ID, "passwordField")
        password.send_keys(PASSWORD)

        login_btn = driver.find_element(By.XPATH, "//button[contains(text(),'Login')]")
        login_btn.click()

        time.sleep(8)
        print("Login successful")
        save_cookies(driver)

    except Exception:
        print("Login failed")
        traceback.print_exc()


# =========================================================
# Build search URL (keyword + experience + freshness).
# Locations are chosen through the sidebar UI, because the URL
# only reliably carries ONE city (that is why only Noida stuck).
# =========================================================
def build_search_url(page=1):
    """
    Naukri encodes the page number in the path:
      /data-engineer-jobs      -> page 1
      /data-engineer-jobs-2    -> page 2
    """
    params = {
        "k": SEARCH_KEYWORD,
        "jobAge": str(FRESHNESS_DAYS),
        "experience": str(EXPERIENCE_YEARS),
    }
    query_string = urllib.parse.urlencode(params, quote_via=urllib.parse.quote)

    slug = SEARCH_KEYWORD.strip().lower().replace(" ", "-")
    path = f"{slug}-jobs" if page == 1 else f"{slug}-jobs-{page}"
    return f"https://www.naukri.com/{path}?{query_string}"


# =========================================================
# Location filter (sidebar checkboxes, selects ALL configured cities)
# =========================================================
LOCATION_SECTION_XPATH = (
    "//div[contains(@class,'styles_filterContainer')]"
    "[.//div[contains(@class,'styles_filterHeading')]"
    "//span[normalize-space()='Location' or normalize-space()='Locations']]"
)


def _clean_label(text):
    """'Delhi / NCR (1234)' -> ['delhi', 'ncr'] parts plus the full cleaned string."""
    text = (text or "").lower()
    text = re.sub(r"\(.*?\)", "", text)       # drop counts like (120)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _label_matches(label_text, aliases):
    cleaned = _clean_label(label_text)
    if not cleaned:
        return False
    parts = [p.strip() for p in cleaned.split("/")]
    for alias in aliases:
        if cleaned == alias or alias in parts:
            return True
    return False


def _get_location_section(driver):
    try:
        return driver.find_element(By.XPATH, LOCATION_SECTION_XPATH)
    except NoSuchElementException:
        return None


def _expand_section_if_collapsed(driver, section):
    try:
        arrow = section.find_element(
            By.CSS_SELECTOR, "[class*='filterHeading'] i[data-opened]"
        )
        if arrow.get_attribute("data-opened") == "false":
            heading = section.find_element(By.CSS_SELECTOR, "[class*='filterHeading']")
            driver.execute_script("arguments[0].click();", heading)
            time.sleep(1)
            print("  Expanded the Location filter panel")
    except NoSuchElementException:
        pass


def _click_view_more(driver, section):
    """Shows the hidden cities (e.g. Greater Noida) if a 'View More' link exists."""
    try:
        candidates = section.find_elements(
            By.XPATH,
            ".//*[self::a or self::span or self::button]"
            "[contains(translate(normalize-space(.),'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
            "'abcdefghijklmnopqrstuvwxyz'),'view more')]",
        )
        for c in candidates:
            if c.is_displayed():
                driver.execute_script("arguments[0].click();", c)
                time.sleep(1)
                print("  Clicked 'View More' in Location filter")
                return True
    except Exception:
        pass
    return False


def _find_location_label(driver, aliases):
    """Returns the matching <label> element or None. Searches the Location section first."""
    section = _get_location_section(driver)
    scope = section if section is not None else driver

    for label in scope.find_elements(By.XPATH, ".//label"):
        try:
            text = label.get_attribute("textContent")
            if _label_matches(text, aliases):
                return label
        except StaleElementReferenceException:
            continue
    return None


def _label_is_checked(driver, label):
    try:
        input_id = label.get_attribute("for")
        if input_id:
            return driver.find_element(By.ID, input_id).is_selected()
        inner = label.find_element(By.CSS_SELECTOR, "input[type='checkbox']")
        return inner.is_selected()
    except Exception:
        return False


def apply_location_filter(driver, locations=LOCATIONS):
    """
    Ticks every configured location in the sidebar, one by one.
    After each click it waits for the results to reload and re-finds
    the elements (the DOM is re-rendered every time).
    """
    wait = WebDriverWait(driver, 15)
    selected, missing = [], []

    try:
        wait.until(EC.presence_of_element_located((By.XPATH, LOCATION_SECTION_XPATH)))
    except TimeoutException:
        print("Could not find the Location filter section")
        driver.save_screenshot("debug_location_filter_not_found.png")
        return False

    section = _get_location_section(driver)
    driver.execute_script("arguments[0].scrollIntoView({block:'center'});", section)
    time.sleep(0.5)
    _expand_section_if_collapsed(driver, section)

    for name, aliases in locations.items():
        try:
            label = _find_location_label(driver, aliases)

            # Not visible? Try expanding 'View More' then search again
            if label is None:
                section = _get_location_section(driver)
                if section is not None and _click_view_more(driver, section):
                    label = _find_location_label(driver, aliases)

            if label is None:
                print(f"  Location option NOT found: {name}")
                missing.append(name)
                continue

            if _label_is_checked(driver, label):
                print(f"  Location already selected: {name}")
                selected.append(name)
                continue

            driver.execute_script("arguments[0].scrollIntoView({block:'center'});", label)
            time.sleep(0.4)
            driver.execute_script("arguments[0].click();", label)
            print(f"  Selected location: {name}")
            selected.append(name)
            time.sleep(4)  # let results reload before the next click

        except StaleElementReferenceException:
            print(f"  Stale element while selecting {name} — retrying once")
            time.sleep(2)
            try:
                label = _find_location_label(driver, aliases)
                if label is not None:
                    driver.execute_script("arguments[0].click();", label)
                    selected.append(name)
                    time.sleep(4)
                else:
                    missing.append(name)
            except Exception:
                missing.append(name)
        except Exception:
            print(f"  Error selecting location {name}")
            traceback.print_exc()
            missing.append(name)

    print(f"  Locations selected: {selected}")
    if missing:
        print(f"  WARNING - locations not found/selected: {missing}")
        driver.save_screenshot("debug_location_missing.png")
    print("  Current URL:", driver.current_url)
    return not missing


def verify_location_filter(driver, locations=LOCATIONS):
    """Returns the list of configured locations that are NOT currently ticked."""
    not_checked = []
    for name, aliases in locations.items():
        try:
            label = _find_location_label(driver, aliases)
            if label is None or not _label_is_checked(driver, label):
                not_checked.append(name)
        except Exception:
            not_checked.append(name)
    return not_checked


# =========================================================
# Freshness filter
# =========================================================
def _freshness_is_set(driver, days):
    """Checks BOTH the button label and the URL param."""
    label_ok = False
    try:
        label = driver.find_element(By.ID, "filter-freshness").text.strip()
        print(f"  Freshness filter reads: '{label}'")
        label_ok = bool(re.search(rf"\b{days}\b", label)) and "select" not in label.lower()
    except NoSuchElementException:
        print("  Could not read freshness label")

    url_ok = f"jobAge={days}" in driver.current_url
    return label_ok or url_ok


def apply_freshness_filter(driver, days=1):
    """
    Clicks the Freshness dropdown and selects 'Last N day(s)'.

      button id="filter-freshness"
      a data-id="filter-freshness-{30|15|7|3|1}"
    """
    wait = WebDriverWait(driver, 15)

    try:
        filter_btn = wait.until(EC.presence_of_element_located((By.ID, "filter-freshness")))
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", filter_btn)
        time.sleep(0.5)

        if _freshness_is_set(driver, days):
            print(f"  Freshness already set to {days} day(s)")
            return True

        for attempt in range(1, 4):
            print(f"  Applying freshness (attempt {attempt})")
            filter_btn = driver.find_element(By.ID, "filter-freshness")

            # Open the dropdown: click, then hover as a fallback
            try:
                filter_btn.click()
            except ElementClickInterceptedException:
                driver.execute_script("arguments[0].click();", filter_btn)
            try:
                ActionChains(driver).move_to_element(filter_btn).perform()
            except Exception:
                pass
            time.sleep(1)

            option_selector = f"a[data-id='filter-freshness-{days}']"
            try:
                option = wait.until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, option_selector))
                )
                driver.execute_script("arguments[0].click();", option)
                print(f"  Clicked freshness option: Last {days} day(s)")
            except TimeoutException:
                print("  Freshness option not found in dropdown")
                continue

            time.sleep(4)  # let results re-render
            if _freshness_is_set(driver, days):
                print("  Current URL:", driver.current_url)
                return True

        print("  WARNING: freshness filter could not be confirmed")
        driver.save_screenshot("debug_freshness.png")
        print("  Current URL:", driver.current_url)
        return False

    except TimeoutException:
        print("Could not find the freshness filter button")
        driver.save_screenshot("debug_freshness_not_found.png")
        return False
    except Exception:
        print("Unexpected error applying freshness filter")
        traceback.print_exc()
        return False


# =========================================================
# Experience filter (results-page rc-slider, not a dropdown)
# =========================================================
EXPERIENCE_FILTER_SECTION_XPATHS = [
    (
        "//div[contains(@class,'styles_filterHeading')]"
        "//span[normalize-space()='Experience']"
        "/ancestor::div[contains(@class,'styles_filterContainer')][1]"
    ),
    (
        "//*[contains(@class,'filterHeading')]"
        "//*[normalize-space()='Experience']"
        "/ancestor::div[contains(@class,'filterContainer') or contains(@class,'filter-container')][1]"
    ),
    (
        "//*[normalize-space()='Experience']"
        "/ancestor::div[.//*[contains(@class,'rc-slider') or contains(@class,'handle')]][1]"
    ),
]
EXPERIENCE_FILTER_SECTION_XPATH = EXPERIENCE_FILTER_SECTION_XPATHS[0]
EXPERIENCE_MIN_YEARS = 0
EXPERIENCE_MAX_YEARS = 30


def _experience_in_url(driver, years):
    try:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(driver.current_url).query)
        vals = qs.get("experience") or []
        return any(v.strip() == str(years) for v in vals)
    except Exception:
        return False


def _find_experience_filter_section(driver, timeout=0):
    def _locate(_driver):
        for xpath in EXPERIENCE_FILTER_SECTION_XPATHS:
            els = _driver.find_elements(By.XPATH, xpath)
            if els:
                return els[0]
        return None

    if timeout > 0:
        return WebDriverWait(driver, timeout).until(_locate)
    return _locate(driver)


def _read_experience_slider_value(filter_section):
    handle = filter_section.find_element(By.CSS_SELECTOR, ".handle")
    label = handle.find_element(By.CSS_SELECTOR, ".inside span").text.strip()
    return handle, label


def _ensure_experience_filter_expanded(driver, filter_section):
    try:
        arrow = filter_section.find_element(
            By.CSS_SELECTOR, "[class*='filterHeading'] i[data-opened]"
        )
        if arrow.get_attribute("data-opened") == "false":
            heading = filter_section.find_element(By.CSS_SELECTOR, "[class*='filterHeading']")
            driver.execute_script("arguments[0].click();", heading)
            time.sleep(1)
            print("  Expanded the Experience filter panel")
    except NoSuchElementException:
        pass


def _move_slider_via_keyboard(driver, handle, steps, key):
    try:
        ActionChains(driver).move_to_element(handle).click().perform()
        time.sleep(0.3)
        driver.execute_script("arguments[0].focus();", handle)
        time.sleep(0.2)

        for _ in range(steps):
            ActionChains(driver).send_keys(key).perform()
            time.sleep(0.15)
        return True
    except Exception:
        print("  Keyboard control of the slider raised an error")
        traceback.print_exc()
        return False


def _move_slider_via_drag(driver, filter_section, handle, current_value, target_value):
    try:
        rail = filter_section.find_element(By.CSS_SELECTOR, ".rc-slider")
        rail_width = rail.size.get("width", 0)
        if not rail_width:
            print("  Could not measure slider rail width — skipping drag fallback")
            return False

        pixels_per_year = rail_width / (EXPERIENCE_MAX_YEARS - EXPERIENCE_MIN_YEARS)
        offset_px = round((target_value - current_value) * pixels_per_year)

        print(f"  Dragging slider handle by {offset_px}px ({rail_width}px rail)")
        ActionChains(driver).click_and_hold(handle).move_by_offset(offset_px, 0).release().perform()
        time.sleep(1)
        return True
    except Exception:
        print("  Drag fallback raised an error")
        traceback.print_exc()
        return False


def verify_experience_filter(driver, years):
    try:
        filter_section = _find_experience_filter_section(driver)
        if filter_section is not None:
            _, label = _read_experience_slider_value(filter_section)
            print(f"  Experience slider now reads: '{label}'")
            ok = label == str(years)
            if not ok:
                print("  WARNING: experience slider value does not match target")
            return ok
    except NoSuchElementException:
        pass

    if _experience_in_url(driver, years):
        print(f"  Experience slider not in DOM, but URL confirms experience={years}")
        return True

    print("  Could not read experience slider value back")
    return False


def apply_experience_filter(driver, years=2):
    # Scroll to top so the Experience slider near the top of the sidebar is rendered/reachable.
    try:
        driver.execute_script("window.scrollTo(0, 0);")
        time.sleep(0.3)
    except Exception:
        pass

    url_has_exp = _experience_in_url(driver, years)
    wait_seconds = 4 if url_has_exp else 15

    try:
        filter_section = _find_experience_filter_section(driver, timeout=wait_seconds)
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", filter_section)
        time.sleep(0.5)

        _ensure_experience_filter_expanded(driver, filter_section)

        filter_section = _find_experience_filter_section(driver) or filter_section
        handle, current_label = _read_experience_slider_value(filter_section)
        current_value = int(current_label) if current_label.isdigit() else EXPERIENCE_MIN_YEARS
        print(f"  Experience slider currently at {current_value} yr(s), target {years} yr(s)")

        if current_value == years:
            print("  Experience filter already at target value")
            return True

        diff = years - current_value
        key = Keys.ARROW_RIGHT if diff > 0 else Keys.ARROW_LEFT
        steps = abs(diff)

        _move_slider_via_keyboard(driver, handle, steps, key)
        time.sleep(2)

        if verify_experience_filter(driver, years):
            return True

        print("  Slider did not reach target via keyboard — trying drag fallback")
        filter_section = _find_experience_filter_section(driver) or filter_section
        handle, current_label = _read_experience_slider_value(filter_section)
        current_value = int(current_label) if current_label.isdigit() else EXPERIENCE_MIN_YEARS

        if current_value != years:
            _move_slider_via_drag(driver, filter_section, handle, current_value, years)
            time.sleep(2)

        return verify_experience_filter(driver, years)

    except TimeoutException:
        if _experience_in_url(driver, years):
            print(f"  Experience slider not in DOM; keeping experience={years} from URL")
            return True
        print("Could not find the Experience slider filter")
        driver.save_screenshot("debug_experience_filter_not_found.png")
        return False
    except NoSuchElementException:
        if _experience_in_url(driver, years):
            print(f"  Experience slider markup changed; keeping experience={years} from URL")
            return True
        print("Experience filter markup did not match expected structure")
        driver.save_screenshot("debug_experience_filter_markup.png")
        return False
    except Exception:
        print("Unexpected error applying experience filter")
        traceback.print_exc()
        return False


# =========================================================
# Apply ALL filters in a safe order
# =========================================================
def apply_all_filters(driver):
    """
    Order matters: every filter change re-renders the results and can
    reset an earlier one, so we do location -> experience -> freshness,
    then re-check everything and repair anything that got dropped.
    """
    print("\n--- Applying filters ---")
    if LOCATION_FILTER_ENABLED:
        apply_location_filter(driver)
    else:
        print("  Location filter is OFF — searching all locations")
    apply_experience_filter(driver, years=EXPERIENCE_YEARS)
    apply_freshness_filter(driver, days=FRESHNESS_DAYS)

    # Final verification + one repair pass
    for round_num in range(1, 3):
        problems = []

        if LOCATION_FILTER_ENABLED:
            not_checked = verify_location_filter(driver)
            if not_checked:
                problems.append(("location", not_checked))
        if not verify_experience_filter(driver, EXPERIENCE_YEARS):
            problems.append(("experience", None))
        if not _freshness_is_set(driver, FRESHNESS_DAYS):
            problems.append(("freshness", None))

        if not problems:
            print("--- All filters confirmed ---")
            break

        print(f"--- Repair pass {round_num}: {problems} ---")
        for kind, _ in problems:
            if kind == "location":
                apply_location_filter(driver)
            elif kind == "experience":
                apply_experience_filter(driver, years=EXPERIENCE_YEARS)
        # freshness always re-applied last
        apply_freshness_filter(driver, days=FRESHNESS_DAYS)

    print("Final URL:", driver.current_url)


# =========================================================
# Search + pagination
# =========================================================
def load_all_jobs_on_page(driver):
    """Scroll to the bottom repeatedly so Naukri lazy-loads the full page of jobs."""
    last_count = 0
    for scroll_num in range(MAX_SCROLLS_TO_LOAD_JOBS):
        driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
        time.sleep(2)

        jobs_now = driver.find_elements(By.XPATH, "//a[contains(@class,'title')]")
        print(f"  Scroll {scroll_num + 1}: {len(jobs_now)} jobs visible in DOM")

        if len(jobs_now) == last_count:
            break
        last_count = len(jobs_now)

    driver.execute_script("window.scrollTo(0, 0);")
    time.sleep(1)
    return last_count


def open_page(driver, page):
    """Navigate to a results page, apply all filters, then load the jobs."""
    url = build_search_url(page)
    print(f"\n########## PAGE {page} ##########")
    print("Opening:", url)
    driver.get(url)
    time.sleep(5)

    apply_all_filters(driver)
    count = load_all_jobs_on_page(driver)

    if count == 0:
        print(f"Page {page} has no job cards — likely past the last page")
        return False
    return True


NEXT_PAGE_SELECTORS = [
    "//a[contains(@class,'styles_btn-secondary') and .//span[normalize-space()='Next']]",
    "//a[normalize-space()='Next']",
    "//span[normalize-space()='Next']/parent::a",
]


def get_next_page_url(driver):
    """Return the href of Naukri's 'Next' link on the current results page, if any."""
    for xpath in NEXT_PAGE_SELECTORS:
        try:
            for btn in driver.find_elements(By.XPATH, xpath):
                if btn.is_displayed() and btn.is_enabled():
                    href = (btn.get_attribute("href") or "").strip()
                    if href.startswith(("http://", "https://")):
                        return href
        except Exception:
            continue
    return None


def go_to_next_page(driver, next_page, next_page_url=None, search_page_url=None):
    """
    Advance to the next search results page while preserving active filters.
    Uses the captured 'Next' URL when available (single-tab, no focus steal),
    then falls back to returning to search_page_url and clicking 'Next',
    and finally to loading the page URL directly and re-applying filters.
    """
    if next_page_url:
        # Preserve active query filters (jobAge, experience, k) if Naukri's Next link stripped them
        parsed = urllib.parse.urlparse(next_page_url)
        q = urllib.parse.parse_qs(parsed.query)
        if "jobAge" not in q or "experience" not in q:
            q.setdefault("k", [SEARCH_KEYWORD])
            q["jobAge"] = [str(FRESHNESS_DAYS)]
            q["experience"] = [str(EXPERIENCE_YEARS)]
            new_query = urllib.parse.urlencode(q, doseq=True, quote_via=urllib.parse.quote)
            next_page_url = urllib.parse.urlunparse(parsed._replace(query=new_query))
        print(f"\n########## PAGE {next_page} (via Next URL) ##########")
        print("Opening:", next_page_url)
        driver.get(next_page_url)
        time.sleep(5)
        count = load_all_jobs_on_page(driver)
        print("  Current URL:", driver.current_url)
        if count > 0:
            return True
        print("  Next URL led to an empty page")
        return False

    if search_page_url and driver.current_url != search_page_url:
        driver.get(search_page_url)
        time.sleep(5)

    for xpath in NEXT_PAGE_SELECTORS:
        try:
            btns = driver.find_elements(By.XPATH, xpath)
            for btn in btns:
                if btn.is_displayed() and btn.is_enabled():
                    print(f"\n########## PAGE {next_page} (via Next button) ##########")
                    driver.execute_script("arguments[0].scrollIntoView({block:'center'});", btn)
                    time.sleep(0.5)
                    driver.execute_script("arguments[0].click();", btn)
                    time.sleep(5)

                    count = load_all_jobs_on_page(driver)
                    print("  Current URL:", driver.current_url)
                    if count > 0:
                        return True
                    print("  Next button led to an empty page")
                    return False
        except StaleElementReferenceException:
            continue
        except Exception:
            continue

    print("\nNo usable 'Next' button — falling back to direct URL")
    return open_page(driver, next_page)


def get_job_links(driver):
    if TEST_JOB_URLS:
        print(f"  Using TEST_JOB_URLS ({len(TEST_JOB_URLS)} job(s)) — search scrape skipped")
        return list(TEST_JOB_URLS)

    elements = driver.find_elements(By.XPATH, "//a[contains(@class,'title')]")
    results = []
    for el in elements:
        try:
            href = el.get_attribute("href")
            title = el.text.strip()
            if href:
                results.append((title, href))
        except StaleElementReferenceException:
            continue
    return results


# =========================================================
# Skip-condition checks
# =========================================================
def classify_missing_apply_button(driver):
    """When there is no #apply-button, read the header buttons to see why."""
    try:
        for el in driver.find_elements(
            By.CSS_SELECTOR, "#already-applied, .already-applied, [class*='already-applied']"
        ):
            if el.is_displayed() and "applied" in (el.text or "").lower():
                print("  Header buttons: ['Applied']")
                return "skipped_already_applied"
    except Exception:
        pass
    try:
        buttons = driver.find_elements(By.CSS_SELECTOR, "#job_header button")
    except Exception:
        buttons = []
    texts = []
    for btn in buttons:
        try:
            text = (btn.text or "").strip()
            if text:
                texts.append(text)
        except StaleElementReferenceException:
            continue
    print(f"  Header buttons: {texts or '(none)'}")
    lowered = [t.lower() for t in texts]
    if any("company site" in t for t in lowered):
        return "skipped_company_site"
    if any(t.startswith("applied") or "already applied" in t for t in lowered):
        return "skipped_already_applied"
    return "failed"


def is_company_site_apply(apply_buttons):
    for btn in apply_buttons:
        try:
            text = btn.text.strip().lower()
            if "company site" in text or "external" in text:
                return True
        except StaleElementReferenceException:
            continue
    return False


CHAT_CONTAINER_SELECTORS = [
    ".chatbot_DrawerContentWrapper",
    "[class*='DrawerContentWrapper']",
    "[class*='chatbot_Drawer']",
    "[class*='chatDrawer']",
    "[class*='chat-drawer']",
    "[class*='ChatDrawer']",
    "[class*='questionnaire']",
    "[class*='Questionnaire']",
    "[class*='applyChat']",
    "div[class*='chatbot']",
    "div[class*='chat-bot']",
    "div[role='dialog']",
]


FIND_CHAT_CONTAINER_JS = r"""
const selectors = arguments[0];
function hasBox(el) {
  if (!el) return false;
  const s = window.getComputedStyle(el);
  if (s.display === 'none') return false;
  const r = el.getBoundingClientRect();
  // Off-screen drawers still have a box; do not require visibility/opacity.
  return r.width > 40 && r.height > 40;
}
function pinOnScreen(drawer) {
  if (!drawer) return;
  // Naukri parks .chatbot_right at the viewport edge with translateX(+width).
  // Inline transform:none loses to that stylesheet; !important is required.
  drawer.style.setProperty('transform', 'none', 'important');
  drawer.style.setProperty('translate', 'none', 'important');
  drawer.style.setProperty('right', '0px', 'important');
  drawer.style.setProperty('left', 'auto', 'important');
  drawer.style.setProperty('visibility', 'visible', 'important');
  drawer.style.setProperty('opacity', '1', 'important');
  const r = drawer.getBoundingClientRect();
  if (r.x >= window.innerWidth - 8 || r.x + r.width <= 8) {
    const w = r.width || 472;
    drawer.style.setProperty('left', Math.max(0, window.innerWidth - w) + 'px', 'important');
    drawer.style.setProperty('right', 'auto', 'important');
    drawer.style.setProperty('transform', 'none', 'important');
  }
}
for (const sel of selectors) {
  for (const el of document.querySelectorAll(sel)) {
    if (!hasBox(el)) continue;
    const drawer = el.closest('.chatbot_Drawer')
      || el.closest('[class*="chatbot_Drawer"]')
      || el;
    pinOnScreen(drawer);
    return el;
  }
}
return null;
"""

VISIBLE_ELEMENTS_JS = r"""
const root = arguments[0] || document;
const sel = arguments[1];
function isVis(el) {
  if (!el) return false;
  const s = window.getComputedStyle(el);
  if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity) === 0) return false;
  const r = el.getBoundingClientRect();
  return r.width > 0 && r.height > 0;
}
return [...root.querySelectorAll(sel)].filter(isVis);
"""


def find_chat_container(driver):
    """Find the screening drawer even when Naukri parks it off-screen."""
    try:
        el = driver.execute_script(FIND_CHAT_CONTAINER_JS, CHAT_CONTAINER_SELECTORS)
        if el is not None:
            return el
    except Exception:
        pass
    for selector in CHAT_CONTAINER_SELECTORS:
        try:
            for el in driver.find_elements(By.CSS_SELECTOR, selector):
                try:
                    size = el.size or {}
                    if (size.get("width") or 0) > 0 and (size.get("height") or 0) > 0:
                        return el
                except StaleElementReferenceException:
                    continue
        except StaleElementReferenceException:
            continue
    return None


def apply_still_clickable(driver):
    """True if a visible Naukri Apply button is still available."""
    try:
        for btn in driver.find_elements(By.CSS_SELECTOR, "button#apply-button"):
            if not btn.is_displayed() or not btn.is_enabled():
                continue
            text = (btn.text or "").strip().lower()
            if "company site" in text:
                continue
            if text == "apply" or text.startswith("apply"):
                return True
    except Exception:
        pass
    return False


def detect_screening_questions_popup(driver, wait_seconds=POST_APPLY_WAIT_SECONDS):
    """
    Poll after Apply for a screening chatbot/drawer.
    Returns True as soon as a chat container is visible (does not sleep the full
    wait if the drawer appears earlier).
    """
    end = time.time() + wait_seconds
    while time.time() < end:
        if application_looks_complete(driver):
            return False
        container = find_chat_container(driver)
        if container is not None:
            try:
                controls = container.find_elements(
                    By.CSS_SELECTOR,
                    "input, textarea, select, [contenteditable='true'], "
                    "[class*='radio'], [class*='chip']",
                )
                for el in controls:
                    if el.is_displayed():
                        print("  Detected screening questions in chatbot")
                        return True
            except StaleElementReferenceException:
                print("  Detected screening chatbot drawer")
                return True
            print("  Detected screening chatbot drawer")
            return True
        time.sleep(0.5)
    return False


def close_any_open_popup(driver):
    close_selectors = [
        "button[class*='close']",
        "span[class*='close']",
        "i[class*='close']",
        "button[aria-label='close']",
    ]
    for selector in close_selectors:
        try:
            elements = driver.find_elements(By.CSS_SELECTOR, selector)
            for el in elements:
                if el.is_displayed():
                    driver.execute_script("arguments[0].click();", el)
                    time.sleep(1)
                    return
        except Exception:
            continue


# =========================================================
# Fill screening form via backend /chat_naukari
# =========================================================
COMPLETION_PHRASES = (
    "thank you for your response",
    "thanks for your response",
    "thank you for applying",
    "application submitted",
    "applied successfully",
    "you have applied",
    "application sent",
    "successfully applied",
    "we have received your application",
)

INSPECT_QUESTION_JS = r"""
const container = arguments[0];
function vis(el) {
  if (!el) return false;
  const r = el.getBoundingClientRect();
  if (r.width === 0 && r.height === 0) return false;
  const s = window.getComputedStyle(el);
  return s.display !== 'none' && s.visibility !== 'hidden' && parseFloat(s.opacity) > 0;
}
const botMsgs = [...container.querySelectorAll('.botMsg.msg, .botMsg, li.botItem')];
const greetingRe = /kindly answer all the recruiter's questions|thank you for showing interest/i;
let question = '';
for (let i = botMsgs.length - 1; i >= 0; i--) {
  const t = (botMsgs[i].innerText || '').replace(/\s+/g, ' ').trim();
  if (t && !greetingRe.test(t)) { question = t; break; }
}
const skip = /^(save|send|skip|close|cancel|submit|apply|next|done|type message here)$/i;
const options = [];
const seen = new Set();
function pushOpt(el, htmlEl) {
  const t = (el.innerText || el.value || '').replace(/\s+/g, ' ').trim();
  if (!t || skip.test(t) || t.includes('?') || t.length > 120) return;
  const key = t.toLowerCase();
  if (seen.has(key)) return;
  seen.add(key);
  options.push({text: t, html: (htmlEl || el).outerHTML});
}
container.querySelectorAll('input[type="radio"], input[type="checkbox"]').forEach(inp => {
  let target = inp.closest('label') || inp;
  if (inp.id) {
    try {
      const lbl = container.querySelector('label[for="' + CSS.escape(inp.id) + '"]');
      if (lbl) target = lbl;
    } catch (e) {}
  }
  if (vis(target) || vis(inp)) pushOpt(target, target);
});
container.querySelectorAll(
  '[role="radio"], [role="option"], [class*="chip"], [class*="Chip"], [class*="RadioLabel"], [class*="radioLabel"], [class*="botItem-option"]'
).forEach(el => { if (vis(el)) pushOpt(el, el); });
container.querySelectorAll('select option').forEach(opt => {
  const t = (opt.textContent || '').trim();
  const v = (opt.value || '').trim();
  if (t && v && v.toLowerCase() !== 'select') pushOpt(opt, opt);
});
const textInput = container.querySelector(
  'div.textArea[contenteditable="true"], [contenteditable="true"], textarea, input[type="text"]'
);
const hasText = !!(textInput && vis(textInput));
const dobDay = container.querySelector('input.dob__input.day, input.dob__input[name="day"]');
let type = 'unknown';
if (dobDay) {
  type = 'dob';
  if (!question) question = 'Date of Birth';
} else if (options.length) type = 'choice';
else if (hasText) type = 'type';
return {type, question, options, hasText};
"""

CLICK_CHOICE_BY_TEXT_JS = r"""
const wanted = (arguments[0] || '').replace(/\s+/g, ' ').trim().toLowerCase();
if (!wanted) return false;
function vis(el) {
  const r = el.getBoundingClientRect();
  if (r.width === 0 && r.height === 0) return false;
  const s = window.getComputedStyle(el);
  return s.display !== 'none' && s.visibility !== 'hidden';
}
const root = arguments[1] || document;
const nodes = root.querySelectorAll(
  'label, button, [role="button"], [role="radio"], [role="option"], [class*="chip"], [class*="Chip"], [class*="option"], [class*="RadioLabel"], [class*="radioLabel"], li, option'
);
let best = null;
for (const el of nodes) {
  if (!vis(el)) continue;
  const t = (el.innerText || el.getAttribute('value') || '').replace(/\s+/g, ' ').trim().toLowerCase();
  if (t !== wanted) continue;
  const area = el.getBoundingClientRect().width * el.getBoundingClientRect().height;
  if (!best || area < best.area) best = {el, area};
}
if (best) { best.el.click(); return true; }
return false;
"""

IS_SAVE_ENABLED_JS = r"""
const wrap = document.querySelector('.send');
const btn = document.querySelector('.sendMsg');
if (!btn) return false;
if (wrap && wrap.classList.contains('disabled')) return false;
return true;
"""

CLICK_SAVE_JS = r"""
const force = arguments[0] === true;
const wrap = document.querySelector('.send');
const btn = document.querySelector('.sendMsg');
if (!btn) return false;
if (!force && wrap && wrap.classList.contains('disabled')) return false;
if (force && wrap) wrap.classList.remove('disabled');
btn.click();
return true;
"""


def _html_to_text(html):
    text = re.sub(r"<[^>]+>", " ", html or "")
    return re.sub(r"\s+", " ", unescape(text)).strip()


def _clean_api_answer(text):
    text = (text or "").strip()
    text = re.sub(r"^```(?:html|HTML)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    return text.strip()


def is_completion_message(text):
    lowered = (text or "").strip().lower()
    if lowered == "done":
        return True
    return any(phrase in lowered for phrase in COMPLETION_PHRASES)


def ask_form_api(question):
    print("\n========== FORM API REQUEST ==========")
    print(f"URL: {CHAT_API_URL}")
    print(question)
    print("========== END REQUEST ==========\n")

    payload = json.dumps({"question": question}).encode("utf-8")
    request = urllib.request.Request(
        CHAT_API_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            answer = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = _http_error_body(exc)
        if _is_groq_rate_limit(exc.code, body):
            raise GroqRateLimitExceeded(body or str(exc)) from exc
        print(f"  Form API HTTP {exc.code} at {CHAT_API_URL}: {body or exc}")
        return ""
    except urllib.error.URLError as exc:
        print(f"  Form API is not reachable at {CHAT_API_URL}: {exc}")
        print("  Start it with: uv run uvicorn main:app --reload --port 8000")
        return ""
    except GroqRateLimitExceeded:
        raise
    except Exception:
        print("  Form API request failed")
        traceback.print_exc()
        return ""

    print("\n========== FORM API RESPONSE ==========")
    print(answer)
    print("========== END RESPONSE ==========\n")
    return _clean_api_answer(answer)


def _visible_elements(container, selector):
    try:
        els = container.parent.execute_script(VISIBLE_ELEMENTS_JS, container, selector)
        if els:
            return els
    except Exception:
        pass
    found = []
    try:
        for el in container.find_elements(By.CSS_SELECTOR, selector):
            try:
                if el.is_displayed():
                    found.append(el)
            except StaleElementReferenceException:
                continue
    except Exception:
        return []
    return found


def inspect_current_question(driver, container):
    try:
        data = driver.execute_script(INSPECT_QUESTION_JS, container) or {}
    except StaleElementReferenceException:
        return {"type": "unknown", "question": "", "options": [], "hasText": False}
    return {
        "type": data.get("type") or "unknown",
        "question": (data.get("question") or "").strip(),
        "options": data.get("options") or [],
        "hasText": bool(data.get("hasText")),
    }


def click_choice_by_text(driver, text, container=None):
    try:
        return bool(driver.execute_script(CLICK_CHOICE_BY_TEXT_JS, text, container))
    except StaleElementReferenceException:
        time.sleep(0.5)
        try:
            return bool(driver.execute_script(CLICK_CHOICE_BY_TEXT_JS, text, container))
        except Exception:
            return False
    except Exception:
        traceback.print_exc()
        return False


def select_dropdown_by_text(driver, text):
    container = find_chat_container(driver)
    if container is None:
        return False
    for select_el in _visible_elements(container, "select"):
        try:
            Select(select_el).select_by_visible_text(text)
            return True
        except Exception:
            try:
                for option_el in select_el.find_elements(By.TAG_NAME, "option"):
                    if _clean_label(option_el.text) == _clean_label(text):
                        option_el.click()
                        return True
            except StaleElementReferenceException:
                continue
    return False


def find_text_input(container):
    for el in _visible_elements(
        container,
        "div.textArea[contenteditable='true'], .chatbot_inputText[contenteditable='true']",
    ):
        return el
    for el in _visible_elements(container, "[contenteditable='true']"):
        return el
    for el in _visible_elements(container, "textarea"):
        return el
    for el in _visible_elements(container, "input[type='text'], input:not([type]), input[placeholder]"):
        input_type = (el.get_attribute("type") or "text").lower()
        if input_type in ("hidden", "radio", "checkbox", "submit", "button"):
            continue
        return el
    return None


def type_into_field(driver, element, text):
    try:
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", element)
        element.click()
        time.sleep(0.2)
        element.send_keys(Keys.CONTROL, "a")
        element.send_keys(Keys.BACKSPACE)
        element.send_keys(text)
    except Exception:
        pass
    driver.execute_script(
        """
        const el = arguments[0];
        const value = arguments[1];
        el.focus();
        if (el.isContentEditable) {
            document.execCommand('selectAll', false, null);
            document.execCommand('insertText', false, value);
            el.dispatchEvent(new InputEvent('input', {
                bubbles: true, cancelable: true, inputType: 'insertText', data: value
            }));
            el.dispatchEvent(new Event('keyup', {bubbles: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
            el.dispatchEvent(new Event('blur', {bubbles: true}));
            el.focus();
        } else {
            const proto = el.tagName === 'TEXTAREA'
                ? window.HTMLTextAreaElement.prototype
                : window.HTMLInputElement.prototype;
            const desc = Object.getOwnPropertyDescriptor(proto, 'value');
            if (desc && desc.set) desc.set.call(el, value);
            else el.value = value;
            el.dispatchEvent(new Event('input', {bubbles: true}));
            el.dispatchEvent(new Event('change', {bubbles: true}));
        }
        """,
        element,
        text,
    )


def wait_for_save_enabled(driver, timeout=5):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if driver.execute_script(IS_SAVE_ENABLED_JS):
                return True
        except Exception:
            pass
        time.sleep(0.2)
    return False


def click_save_button(driver, container=None, force=False):
    try:
        if driver.execute_script(CLICK_SAVE_JS, force):
            print("  Clicked Save")
            return True
    except Exception:
        pass

    selectors = [
        ".sendMsg",
        "[class*='sendMsg']",
        "[class*='sendMsgbtn']",
        "[class*='send-msg']",
        "button[type='submit']",
    ]
    for selector in selectors:
        for el in driver.find_elements(By.CSS_SELECTOR, selector):
            try:
                if el.is_displayed():
                    driver.execute_script("arguments[0].click();", el)
                    print("  Clicked Save")
                    return True
            except StaleElementReferenceException:
                continue

    for el in driver.find_elements(By.XPATH, "//div[normalize-space()='Save'] | //span[normalize-space()='Save'] | //button[normalize-space()='Save']"):
        try:
            if el.is_displayed():
                driver.execute_script("arguments[0].click();", el)
                print("  Clicked Save")
                return True
        except StaleElementReferenceException:
            continue
    print("  Save button not found")
    return False


def application_looks_complete(driver):
    """True only when Naukri confirms the application went through."""
    try:
        for el in driver.find_elements(
            By.CSS_SELECTOR, "#already-applied, .already-applied, [class*='already-applied']"
        ):
            if el.is_displayed() and "applied" in (el.text or "").lower():
                return True
    except Exception:
        pass
    try:
        page = (driver.page_source or "").lower()
        if "applied successfully" in page or "application sent" in page:
            return True
        if "you have successfully applied" in page:
            return True
        if "applied to '" in page or 'applied to "' in page:
            return True
        for btn in driver.find_elements(By.CSS_SELECTOR, "button#apply-button"):
            if btn.is_displayed() and "applied" in (btn.text or "").lower():
                return True
    except Exception:
        return False
    return False


def apply_confirmed(driver):
    """Success if Applied marker shows, or Apply is no longer clickable."""
    if application_looks_complete(driver):
        return True
    return not apply_still_clickable(driver)


def finalize_after_thank_you(driver):
    """
    After Naukri says thank-you, do not stop yet.
    Click final Save if present, then wait until popup closes or Applied shows.
    Returns True / False, or "continue" if another question appeared.
    """
    print("  Thank-you seen — finalizing (Save and/or wait for popup to close)")
    container = find_chat_container(driver)
    if container is not None:
        if click_save_button(driver, container, force=True):
            print("  Clicked final Save after thank-you")
        else:
            print("  No final Save clickable after thank-you")

    end = time.time() + FINALIZE_WAIT_SECONDS
    while time.time() < end:
        if application_looks_complete(driver):
            print("  Applied confirmed — success")
            return True
        container = find_chat_container(driver)
        if container is None:
            if apply_confirmed(driver):
                print("  Popup closed and Apply no longer available — success")
                return True
            print("  Popup closed but Apply still clickable — failure")
            return False
        info = inspect_current_question(driver, container)
        q = info.get("question") or ""
        if q and not is_completion_message(q) and info.get("type") in ("choice", "type", "dob"):
            print("  New question appeared after thank-you — continue filling")
            return "continue"
        time.sleep(0.5)

    print("  Finalize timeout — popup still open and not Applied")
    return False


def apply_typed_answer(driver, container, answer):
    text_input = find_text_input(container)
    if text_input is None:
        print("  No text box found for typing question")
        return False
    type_into_field(driver, text_input, answer)
    print(f"  Typed answer: {answer}")

    if not wait_for_save_enabled(driver, timeout=5):
        print("  Save still disabled — sending Enter, then forcing Save")
        try:
            text_input.send_keys(Keys.ENTER)
            time.sleep(0.4)
        except Exception:
            pass

    if click_save_button(driver):
        print("  Saved typed response")
        return True
    if click_save_button(driver, force=True):
        print("  Saved typed response (forced)")
        return True
    print("  Could not click Save after typing")
    return False


def apply_dob_answer(driver, container, answer):
    digits = re.findall(r"\d+", answer or "")
    if len(digits) < 3:
        print(f"  Could not parse DOB from: {answer!r}")
        return False
    day, month, year = digits[0].zfill(2), digits[1].zfill(2), digits[2]
    fields = (
        ("day", day, "input.dob__input.day, input[name='day']"),
        ("month", month, "input.dob__input.month, input[name='month']"),
        ("year", year, "input.dob__input.year, input[name='year']"),
    )
    for name, value, selector in fields:
        el = None
        for found in container.find_elements(By.CSS_SELECTOR, selector):
            el = found
            break
        if el is None:
            print(f"  DOB {name} field not found")
            return False
        type_into_field(driver, el, value)
    print(f"  Typed DOB: {day}/{month}/{year}")
    time.sleep(0.4)
    if click_save_button(driver, container, force=True):
        print("  Saved DOB")
        return True
    print("  Could not click Save after DOB")
    return False


def apply_choice_answer(driver, container, answer, options):
    option_text = _html_to_text(answer) if re.search(r"<[a-zA-Z][^>]*>", answer or "") else answer
    option_text = (option_text or "").strip()
    wanted = _clean_label(option_text)

    match_text = option_text
    for opt in options:
        opt_html = (opt.get("html") or "").strip()
        opt_text = (opt.get("text") or "").strip()
        if opt_html and answer and (opt_html in answer or answer in opt_html):
            match_text = opt_text
            break
        if wanted and _clean_label(opt_text) == wanted:
            match_text = opt_text
            break

    if select_dropdown_by_text(driver, match_text):
        print(f"  Selected dropdown: {match_text}")
        return True
    if click_choice_by_text(driver, match_text, container):
        print(f"  Selected option: {match_text}")
        return True
    print(f"  Could not click option: {match_text}")
    return False


def wait_for_next_question(driver, previous_question, timeout=AFTER_ANSWER_WAIT_SECONDS):
    print(f"  Waiting after answer (up to {timeout}s)")
    end = time.time() + timeout
    while time.time() < end:
        container = find_chat_container(driver)
        if container is None:
            return "closed"
        info = inspect_current_question(driver, container)
        current = info.get("question") or ""
        if is_completion_message(current):
            return "done"
        if current and current != previous_question:
            print("  Next question appeared")
            return "next"
        time.sleep(0.5)
    return "timeout"


def fill_screening_form(driver, max_questions=MAX_FORM_QUESTIONS):
    """
    Answer screening questions until final Save lands or the popup closes.
    Does not treat a thank-you message alone as success.
    """
    answered = 0
    last_question = None
    stagnant = 0

    for _ in range(max_questions):
        time.sleep(1)
        if application_looks_complete(driver):
            print("  Application marked complete")
            return True

        container = find_chat_container(driver)
        if container is None:
            if answered > 0 and apply_confirmed(driver):
                print("  Chat closed after answering — success")
                return True
            if answered > 0 and apply_still_clickable(driver):
                print("  Chat closed but Apply still enabled — failure")
                return False
            print("  Screening chat disappeared before a question was answered")
            return False

        info = inspect_current_question(driver, container)
        q_type = info["type"]
        question = info["question"]
        options = info["options"]

        if is_completion_message(question):
            result = finalize_after_thank_you(driver)
            if result == "continue":
                last_question = None
                stagnant = 0
                continue
            return bool(result)

        if not question:
            print("  Waiting for the first screening question")
            last_question = question
            time.sleep(1)
            continue

        if question == last_question:
            stagnant += 1
            if stagnant >= 2:
                print("  Same question still showing — trying finalize")
                result = finalize_after_thank_you(driver)
                if result == "continue":
                    last_question = None
                    stagnant = 0
                    continue
                return bool(result)
        else:
            stagnant = 0
        last_question = question

        print(f"  Detected {q_type} question: {question[:160]}")

        try:
            if q_type == "choice":
                options_html = "\n\n".join(opt.get("html", "") for opt in options)
                payload = (
                    "SELECT QUESTION. Return ONLY the exact HTML of the correct option.\n\n"
                    f"Question: {question}\n\n"
                    f"Options HTML:\n{options_html}"
                )
                answer = ask_form_api(payload)
                if not answer:
                    return False
                if is_completion_message(answer):
                    return finalize_after_thank_you(driver) is True
                if not apply_choice_answer(driver, container, answer, options):
                    return False
                time.sleep(0.4)
                if not click_save_button(driver, container, force=True):
                    print("  Could not submit this answer")
                    return False
            elif q_type == "type":
                payload = (
                    "TYPING QUESTION. Return only the short answer to type. "
                    "One word or a short number/phrase. Do not return HTML.\n\n"
                    f"Question: {question}"
                )
                answer = ask_form_api(payload)
                if not answer:
                    return False
                if is_completion_message(answer):
                    return finalize_after_thank_you(driver) is True
                container = find_chat_container(driver)
                if container is None or not apply_typed_answer(driver, container, answer):
                    return False
            elif q_type == "dob":
                payload = (
                    "TYPING QUESTION. Return date of birth as DD MM YYYY only. "
                    "No HTML, no extra words.\n\n"
                    f"Question: {question or 'Date of Birth'}"
                )
                answer = ask_form_api(payload)
                if not answer:
                    return False
                container = find_chat_container(driver)
                if container is None or not apply_dob_answer(driver, container, answer):
                    return False
            else:
                if not question:
                    print("  Chat open but question still loading — waiting")
                    time.sleep(1)
                    continue
                print("  Could not tell if this is a typing or select question")
                result = finalize_after_thank_you(driver)
                if result == "continue":
                    continue
                return bool(result) if answered > 0 else False
        except StaleElementReferenceException:
            print("  Chat UI refreshed while answering — retrying")
            time.sleep(1)
            continue

        answered += 1
        status = wait_for_next_question(driver, question, timeout=AFTER_ANSWER_WAIT_SECONDS)
        if status == "done":
            result = finalize_after_thank_you(driver)
            if result == "continue":
                last_question = None
                stagnant = 0
                continue
            return bool(result)
        if status == "closed":
            if apply_confirmed(driver):
                print("  Chat closed after answering — success")
                return True
            print("  Chat closed but Apply still enabled — failure")
            return False
        if status == "timeout":
            print(f"  Next question did not appear within {AFTER_ANSWER_WAIT_SECONDS}s")

    print("  Question loop ended — finalizing")
    result = finalize_after_thank_you(driver)
    return result is True


# =========================================================
# Company exclude list
# =========================================================
def get_company_name(driver):
    selectors = [
        "[class*='jd-header-comp-name'] a",
        "[class*='jd-header-comp-name']",
        "#job_header a[href*='-jobs-careers-']",
    ]
    for selector in selectors:
        try:
            for el in driver.find_elements(By.CSS_SELECTOR, selector):
                text = (el.text or "").strip()
                if text:
                    return text.splitlines()[0].strip()
        except StaleElementReferenceException:
            continue
    return ""


def is_company_excluded(company):
    name = (company or "").lower()
    if not name:
        return False
    return any(ex.strip().lower() in name for ex in EXCLUDED_COMPANIES if ex.strip())


def company_key(company):
    """Normalize company names so 'Soul AI' and 'soul.ai' share one apply bucket."""
    name = (company or "").lower().strip()
    return re.sub(r"[^a-z0-9]+", "", name)


def load_company_apply_limits(path=COMPANY_APPLY_LIMITS_FILE):
    """Load {company_key: {count, last_applied}} from JSON. Empty dict if missing."""
    file_path = Path(path)
    if not file_path.exists():
        return {}
    try:
        with file_path.open(encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            print(f"  Warning: {file_path} is not a JSON object — starting fresh")
            return {}
        limits = {}
        for key, entry in data.items():
            if not key or not isinstance(entry, dict):
                continue
            try:
                count = max(0, int(entry.get("count", 0) or 0))
            except (TypeError, ValueError):
                count = 0
            last_applied = str(entry.get("last_applied") or "").strip()
            limits[str(key)] = {"count": count, "last_applied": last_applied}
        return limits
    except Exception:
        print(f"  Warning: could not read company apply limits from {file_path}")
        traceback.print_exc()
        return {}


def save_company_apply_limits(limits, path=COMPANY_APPLY_LIMITS_FILE):
    """Persist the in-memory company apply limits dict to JSON."""
    file_path = Path(path)
    try:
        with file_path.open("w", encoding="utf-8") as f:
            json.dump(limits, f, indent=2, sort_keys=True)
    except Exception:
        print(f"  Warning: could not save company apply limits to {file_path}")
        traceback.print_exc()


def company_apply_count(run, company):
    key = company_key(company)
    if not key:
        return 0
    entry = run.get("company_apply_counts", {}).get(key) or {}
    try:
        return int(entry.get("count", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _days_since_last_applied(entry):
    raw = str((entry or {}).get("last_applied") or "").strip()
    if not raw:
        return None
    try:
        last = datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return None
    return (date.today() - last).days


def is_company_at_apply_cap(run, company):
    """
    True when this company is over the per-run/per-window apply cap.
    If over cap but last_applied is >= COMPANY_CAP_COOLDOWN_DAYS ago, reset count to 0 and allow.
    """
    if MAX_APPLIES_PER_COMPANY <= 0:
        return False
    key = company_key(company)
    if not key:
        return False

    limits = run.setdefault("company_apply_counts", {})
    entry = limits.get(key)
    if not entry:
        return False

    count = company_apply_count(run, company)
    if count < MAX_APPLIES_PER_COMPANY:
        return False

    days = _days_since_last_applied(entry)
    if days is None or days >= COMPANY_CAP_COOLDOWN_DAYS:
        age = "unknown" if days is None else f"{days}"
        print(
            f"  Company apply cap cooled down ({age} day(s) since last apply, "
            f"need {COMPANY_CAP_COOLDOWN_DAYS}) — resetting counter"
        )
        entry = dict(entry)
        entry["count"] = 0
        limits[key] = entry
        return False

    return True


def note_company_applied(run, company):
    """Increment company apply count, stamp today's date, and persist JSON."""
    key = company_key(company)
    if not key:
        return
    limits = run.setdefault("company_apply_counts", {})
    entry = dict(limits.get(key) or {"count": 0, "last_applied": ""})
    try:
        entry["count"] = int(entry.get("count", 0) or 0) + 1
    except (TypeError, ValueError):
        entry["count"] = 1
    entry["last_applied"] = date.today().isoformat()
    limits[key] = entry
    save_company_apply_limits(limits)


# =========================================================
# Resume vs JD score
# =========================================================
class GroqRateLimitExceeded(Exception):
    """Raised when Groq's daily token limit is hit; the run should stop and generate the report."""


def _http_error_body(exc):
    try:
        return exc.read().decode("utf-8", errors="replace")
    except Exception:
        return ""


def _is_groq_rate_limit(status_code, body):
    if status_code == 429:
        return True
    text = (body or "").lower()
    return (
        "rate_limit" in text
        or "rate limit" in text
        or "tokens per day" in text
        or "tpd" in text
    )


def get_job_description(driver):
    # The hash suffix in Naukri's class names changes between deploys.
    for selector in ("section.styles_job-desc-container__txpYf", "section[class*='job-desc-container']"):
        try:
            for el in driver.find_elements(By.CSS_SELECTOR, selector):
                text = (driver.execute_script("return arguments[0].innerText;", el) or "").strip()
                if text:
                    return text
        except StaleElementReferenceException:
            continue

    selectors = [
        ".dang-inner-html",
        "[class*='dang-inner-html']",
        "[class*='job-desc']",
        "[class*='jobDesc']",
        "#jobDescription",
        "section.job-desc",
    ]
    for selector in selectors:
        try:
            for el in driver.find_elements(By.CSS_SELECTOR, selector):
                text = (el.text or "").strip()
                if len(text) > 80:
                    return text
        except StaleElementReferenceException:
            continue
    try:
        return (driver.find_element(By.TAG_NAME, "body").text or "")[:8000]
    except Exception:
        return ""


def _first_nonempty_text(driver, selectors):
    for selector in selectors:
        try:
            for el in driver.find_elements(By.CSS_SELECTOR, selector):
                text = (el.text or "").strip()
                if text:
                    return re.sub(r"\s+", " ", text)
        except StaleElementReferenceException:
            continue
    return ""


def get_job_header_meta(driver):
    """Extract experience range, location, and salary from Naukri's #job_header card."""
    experience = _first_nonempty_text(
        driver,
        (
            "#job_header [class*='jhc__exp']",
            "#job_header [class*='exp']",
            "[class*='jhc__exp']",
        ),
    )
    location = _first_nonempty_text(
        driver,
        (
            "#job_header [class*='jhc__location']",
            "#job_header [class*='loc']",
            "[class*='jhc__location']",
        ),
    )
    salary = _first_nonempty_text(
        driver,
        (
            "#job_header [class*='jhc__salary']",
            "#job_header [class*='salary']",
            "[class*='jhc__salary']",
        ),
    )

    if not experience:
        try:
            header_text = (driver.find_element(By.ID, "job_header").text or "")
            match = re.search(
                r"\b(\d+\s*(?:[-–]|to)\s*\d+\s*(?:years?|yrs?)|\d+\+?\s*(?:years?|yrs?))\b",
                header_text,
                re.IGNORECASE,
            )
            if match:
                experience = re.sub(r"\s+", " ", match.group(1)).strip()
        except Exception:
            pass

    if not experience:
        # Naukri job URLs encode experience like "...-2-to-5-years-..."
        try:
            url_match = re.search(r"-(\d+)-to-(\d+)-years-", driver.current_url or "", re.IGNORECASE)
            if url_match:
                experience = f"{url_match.group(1)} - {url_match.group(2)} years"
        except Exception:
            pass

    return {
        "experience": experience,
        "location": location,
        "salary": salary,
    }


def score_resume_against_jd(title, job_description, experience="", location="", salary=""):
    payload = json.dumps({
        "title": title,
        "job_description": job_description,
        "experience": experience,
        "location": location,
        "salary": salary,
    }).encode("utf-8")
    request = urllib.request.Request(
        SCORE_API_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            data = json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        body = _http_error_body(exc)
        if _is_groq_rate_limit(exc.code, body):
            raise GroqRateLimitExceeded(body or str(exc)) from exc
        print(f"  Score API HTTP {exc.code} at {SCORE_API_URL}: {body or exc}")
        return {"score": 0, "verdict": "score api unavailable", "reason": ""}
    except urllib.error.URLError as exc:
        print(f"  Score API is not reachable at {SCORE_API_URL}: {exc}")
        return {"score": 0, "verdict": "score api unavailable", "reason": ""}
    except GroqRateLimitExceeded:
        raise
    except Exception:
        print("  Score API request failed")
        traceback.print_exc()
        return {"score": 0, "verdict": "score api failed", "reason": ""}

    print(f"  Score API response: {data}")
    return {
        "score": int(data.get("score", 0) or 0),
        "verdict": data.get("verdict", "unknown"),
        "reason": data.get("reason", ""),
    }


def should_apply_by_score(driver, title):
    """Returns (ok, score_result). score_result is None when scoring is off."""
    if not SCORE_FILTER_ENABLED:
        print("  Score filter is OFF — applying without JD match")
        return True, None

    jd = get_job_description(driver)
    if not jd:
        print("  Could not read job description — skipping")
        return False, None

    meta = get_job_header_meta(driver)
    print(
        f"  Scoring resume against JD ({len(jd)} chars) | "
        f"Exp: {meta['experience'] or 'unknown'} | Loc: {meta['location'] or 'unknown'}"
    )
    result = score_resume_against_jd(
        title,
        jd,
        experience=meta["experience"],
        location=meta["location"],
        salary=meta["salary"],
    )
    score = result["score"]
    verdict = result["verdict"]
    print(f"  Match score: {score}/100 ({verdict})")
    if result["reason"]:
        print(f"  Reason: {result['reason']}")
    if score >= MIN_MATCH_SCORE:
        return True, result
    print(f"  Skipping: score {score} is below {MIN_MATCH_SCORE}")
    return False, result


JOB_CSV_FIELDS = ["saved_at", "title", "company", "score", "verdict", "reason", "url"]
COMPANY_SITE_CSV_FIELDS = JOB_CSV_FIELDS + ["company_site_url", "ats_type"]


def _detect_ats_type(url):
    host = urllib.parse.urlparse((url or "").strip()).netloc.lower()
    if not host or "naukri.com" in host:
        return ""
    if "greenhouse.io" in host:
        return "greenhouse"
    if "lever.co" in host:
        return "lever"
    if "ashbyhq.com" in host:
        return "ashby"
    return "unsupported"


def extract_company_site_url(driver, wait_seconds=5.0):
    """Click 'Apply on company site' on Naukri, grab redirected external URL, and close extra tab."""
    original_handles = list(driver.window_handles)
    original_handle = original_handles[0]
    btns = [
        b
        for b in driver.find_elements(
            By.XPATH,
            "//button[@id='company-site-button'] "
            "| //button[contains(translate(., 'COMPANY SITE', 'company site'), 'company site')] "
            "| //a[contains(translate(., 'COMPANY SITE', 'company site'), 'company site')]",
        )
        if b.is_displayed()
    ]
    if not btns:
        return ""

    btn = btns[0]
    for attr in ("href", "data-href"):
        val = (btn.get_attribute(attr) or "").strip()
        if val.startswith("http") and "naukri.com" not in val.lower():
            return val

    resolved = ""
    try:
        driver.execute_script("arguments[0].scrollIntoView({block:'center'});", btn)
        time.sleep(0.3)
        driver.execute_script("arguments[0].click();", btn)

        deadline = time.time() + wait_seconds
        new_handle = None
        while time.time() < deadline:
            cur_handles = list(driver.window_handles)
            extras = [h for h in cur_handles if h not in original_handles]
            if extras:
                new_handle = extras[-1]
                break
            time.sleep(0.3)

        if new_handle:
            driver.switch_to.window(new_handle)
            # Wait briefly for redirect off naukri.com / about:blank
            while time.time() < deadline + 2.0:
                cur_url = (driver.current_url or "").strip()
                if cur_url.startswith("http") and "naukri.com" not in cur_url.lower():
                    resolved = cur_url
                    break
                time.sleep(0.3)
            if not resolved:
                cur_url = (driver.current_url or "").strip()
                if cur_url.startswith("http") and "naukri.com" not in cur_url.lower():
                    resolved = cur_url
            driver.close()
            driver.switch_to.window(original_handle)
    except Exception as e:
        print(f"  Could not extract external company site URL: {e}")
        try:
            for extra in list(driver.window_handles)[1:]:
                driver.switch_to.window(extra)
                driver.close()
            driver.switch_to.window(original_handle)
        except Exception:
            pass
    return resolved


def _ensure_csv_header(path, fieldnames):
    """If an existing CSV is missing newly added columns, rewrite it cleanly preserving all rows."""
    if not path.exists() or path.stat().st_size == 0:
        return
    with path.open("r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        existing_fields = reader.fieldnames or []
        if all(col in existing_fields for col in fieldnames):
            return
        rows = list(reader)
    with path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for r in rows:
            writer.writerow({col: r.get(col, "") for col in fieldnames})


def save_job_row(csv_file, title, company, href, score_result, extra_fields=None, fieldnames=None):
    """Append a job to csv_file, once per URL. Returns (row, is_new)."""
    score_result = score_result or {}
    cols = fieldnames or JOB_CSV_FIELDS
    row = {
        "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "title": title,
        "company": company,
        "score": score_result.get("score", ""),
        "verdict": score_result.get("verdict", ""),
        "reason": score_result.get("reason", ""),
        "url": href,
    }
    if extra_fields:
        row.update(extra_fields)

    path = Path(csv_file)
    is_new_file = not path.exists()
    if not is_new_file:
        _ensure_csv_header(path, cols)
        with path.open(newline="", encoding="utf-8") as f:
            if any(saved.get("url") == href for saved in csv.DictReader(f)):
                print(f"  Job already saved in {path}")
                return row, False

    with path.open("a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=cols)
        if is_new_file:
            writer.writeheader()
        writer.writerow({col: row.get(col, "") for col in cols})
    print(f"  Saved job to {path}")
    return row, True


def save_company_site_job(run, title, company, href, score_result, company_site_url=""):
    ats_type = _detect_ats_type(company_site_url)
    if company_site_url:
        print(f"  External URL: {company_site_url} | ATS: {ats_type}")
    row, _ = save_job_row(
        COMPANY_SITE_JOBS_FILE,
        title,
        company,
        href,
        score_result,
        extra_fields={"company_site_url": company_site_url, "ats_type": ats_type},
        fieldnames=COMPANY_SITE_CSV_FIELDS,
    )
    run["company_site_jobs"].append(row)


def save_applied_job(run, title, company, href, score_result):
    row, is_new = save_job_row(APPLIED_JOBS_FILE, title, company, href, score_result)
    run["applied_jobs"].append(row)
    if is_new:
        note_company_applied(run, company)


# =========================================================
# Apply to a single job
# =========================================================
def apply_to_single_job(driver, run, title, href, wait_timeout=20):
    """
    Returns one of: "applied", "skipped_company_site", "skipped_questions",
    "skipped_low_score", "skipped_excluded_company", "skipped_company_cap",
    "failed". Jobs with screening questions are filled via /chat_naukari.
    If SCORE_FILTER_ENABLED, applies only when score >= MIN_MATCH_SCORE.

    Navigates in the existing tab (driver.get) instead of opening/switching
    tabs, so Chrome does not pull OS window focus away while you work.
    """
    try:
        driver.get(href)

        wait = WebDriverWait(driver, wait_timeout)
        wait.until(EC.presence_of_element_located((By.ID, "job_header")))
        print("  Job details loaded")
        time.sleep(2)

        company = get_company_name(driver)
        print(f"  Company: {company or '(not found)'}")
        if EXCLUDED_COMPANIES and is_company_excluded(company):
            print("  Skipping: company is in exclude list")
            return "skipped_excluded_company"

        if is_company_at_apply_cap(run, company):
            used = company_apply_count(run, company)
            print(
                f"  Skipping: already applied to {used}/{MAX_APPLIES_PER_COMPANY} "
                f"jobs at this company (cooldown {COMPANY_CAP_COOLDOWN_DAYS} day(s))"
            )
            return "skipped_company_cap"

        score_ok, score_result = should_apply_by_score(driver, title)
        if not score_ok:
            return "skipped_low_score"

        apply_buttons = driver.find_elements(By.CSS_SELECTOR, "button#apply-button")
        print(f"  Found {len(apply_buttons)} apply button(s)")

        if not apply_buttons:
            reason = classify_missing_apply_button(driver)
            if reason == "skipped_company_site":
                print("  Skipping: Apply redirects to company site")
                ext_url = extract_company_site_url(driver)
                save_company_site_job(run, title, company, href, score_result, company_site_url=ext_url)
            elif reason == "skipped_already_applied":
                print("  Skipping: already applied to this job")
            else:
                safe_name = "".join(c if c.isalnum() else "_" for c in title)[:50]
                screenshot_path = f"debug_no_apply_{safe_name}.png"
                driver.save_screenshot(screenshot_path)
                print(f"  No apply button found. Screenshot: {screenshot_path}")
            return reason

        if is_company_site_apply(apply_buttons):
            print("  Skipping: Apply redirects to company site")
            ext_url = extract_company_site_url(driver)
            save_company_site_job(run, title, company, href, score_result, company_site_url=ext_url)
            return "skipped_company_site"

        clicked = False
        for idx, btn in enumerate(apply_buttons):
            try:
                displayed = btn.is_displayed()
                enabled = btn.is_enabled()
                print(f"    [{idx}] displayed={displayed} enabled={enabled} text='{btn.text}'")

                if displayed and enabled:
                    driver.execute_script(
                        "arguments[0].scrollIntoView({block:'center'});", btn
                    )
                    time.sleep(0.5)
                    driver.execute_script("arguments[0].click();", btn)
                    clicked = True
                    break
            except StaleElementReferenceException:
                continue

        if not clicked:
            safe_name = "".join(c if c.isalnum() else "_" for c in title)[:50]
            screenshot_path = f"debug_{safe_name}.png"
            driver.save_screenshot(screenshot_path)
            print(f"  No clickable Apply button. Screenshot: {screenshot_path}")
            return "failed"

        # Poll for screening chat OR Applied confirmation (do not assume click = applied)
        if detect_screening_questions_popup(driver):
            print("  Screening questions detected — filling via API")
            if fill_screening_form(driver) and apply_confirmed(driver):
                print("  Applied (form filled):", title)
                save_applied_job(run, title, company, href, score_result)
                print("  Waiting 3 seconds after apply")
                time.sleep(3)
                return "applied"
            print("  Could not complete screening form")
            close_any_open_popup(driver)
            return "failed"

        if application_looks_complete(driver) or apply_confirmed(driver):
            print("  Applied:", title)
            save_applied_job(run, title, company, href, score_result)
            print("  Waiting 3 seconds after apply")
            time.sleep(3)
            return "applied"

        print("  Apply click did not confirm — Apply still enabled or no Applied marker")
        safe_name = "".join(c if c.isalnum() else "_" for c in title)[:50]
        screenshot_path = f"debug_not_applied_{safe_name}.png"
        driver.save_screenshot(screenshot_path)
        print(f"  Screenshot: {screenshot_path}")
        return "failed"

    except GroqRateLimitExceeded:
        raise

    except TimeoutException:
        print("  Timed out waiting for job page to load:", title)
        return "failed"

    except Exception:
        print("  Unexpected error on job:", title)
        traceback.print_exc()
        return "failed"

    finally:
        # Only touch window handles if a job/apply click unexpectedly spawned an extra tab.
        try:
            handles = driver.window_handles
            if len(handles) > 1:
                for extra in handles[1:]:
                    driver.switch_to.window(extra)
                    driver.close()
                driver.switch_to.window(handles[0])
        except Exception:
            print("  Warning: could not cleanly close extra tab")


# =========================================================
# Main apply loop (walks across pages)
# =========================================================
def apply_jobs(driver):
    attempted = set()
    counts = {
        "applied": 0,
        "skipped_company_site": 0,
        "skipped_questions": 0,
        "skipped_low_score": 0,
        "skipped_excluded_company": 0,
        "skipped_company_cap": 0,
        "skipped_already_applied": 0,
        "failed": 0,
    }

    company_apply_counts = load_company_apply_limits(COMPANY_APPLY_LIMITS_FILE)
    if MAX_APPLIES_PER_COMPANY > 0:
        print(
            f"Company apply limits: cap {MAX_APPLIES_PER_COMPANY}/company, "
            f"cooldown {COMPANY_CAP_COOLDOWN_DAYS} day(s), "
            f"{len(company_apply_counts)} compan"
            f"{'ies' if len(company_apply_counts) != 1 else 'y'} tracked"
        )

    run = {
        "counts": counts,
        "applied_jobs": [],
        "company_site_jobs": [],
        "company_apply_counts": company_apply_counts,
        "attempts": 0,
        "pages_visited": 1,
    }
    page = 1

    try:
        page_jobs = get_job_links(driver)
        next_page_url = None if TEST_JOB_URLS else get_next_page_url(driver)
        search_page_url = driver.current_url

        while counts["applied"] < MAX_JOBS_TO_APPLY and run["attempts"] < MAX_JOBS_TO_CHECK:
            remaining = [(t, h) for (t, h) in page_jobs if h not in attempted]

            if not remaining:
                if TEST_JOB_URLS:
                    break
                if run["pages_visited"] >= MAX_PAGES:
                    print(f"\nReached MAX_PAGES ({MAX_PAGES}). Stopping.")
                    break

                page += 1
                run["pages_visited"] += 1
                print(f"\nPage exhausted — moving to page {page}")

                if not go_to_next_page(
                    driver,
                    page,
                    next_page_url=next_page_url,
                    search_page_url=search_page_url,
                ):
                    print("Could not load another page. Stopping.")
                    break

                page_jobs = get_job_links(driver)
                next_page_url = get_next_page_url(driver)
                search_page_url = driver.current_url
                remaining = [(t, h) for (t, h) in page_jobs if h not in attempted]

                if not remaining:
                    print("New page had no unseen jobs. Stopping.")
                    break

            title, href = remaining[0]
            attempted.add(href)
            run["attempts"] += 1

            print(f"\n[{run['attempts']}] (page {page}) Opening: {title}")
            print(f"  Job URL: {href}")
            result = apply_to_single_job(driver, run, title, href)
            counts[result] += 1

            time.sleep(2)

    except GroqRateLimitExceeded as exc:
        print("\n===== GROQ RATE LIMIT =====")
        print("Daily token limit hit — stopping the run and generating the HTML report.")
        print(f"Detail: {exc}")

    finally:
        print("\n===== SUMMARY =====")
        print(f"Applied:                {counts['applied']}")
        print(f"Skipped (company site): {counts['skipped_company_site']}")
        print(f"Skipped (low score):    {counts['skipped_low_score']}")
        print(f"Skipped (excluded co.): {counts['skipped_excluded_company']}")
        print(f"Skipped (company cap):  {counts['skipped_company_cap']}")
        print(f"Skipped (already appl): {counts['skipped_already_applied']}")
        print(f"Skipped (questions):    {counts['skipped_questions']}")
        print(f"Failed:                 {counts['failed']}")
        print(f"Total attempts:         {run['attempts']}")
        print(f"Pages visited:          {run['pages_visited']}")
        open_run_report(run)

    return run


def open_run_report(run):
    if not OPEN_HTML_REPORT or run["attempts"] == 0:
        return
    try:
        return save_and_open_job_report(
            run["counts"],
            run["applied_jobs"],
            run["company_site_jobs"],
            run["attempts"],
            run["pages_visited"],
            company_site_csv=COMPANY_SITE_JOBS_FILE,
            applied_csv=APPLIED_JOBS_FILE,
        )
    except Exception:
        print("Could not generate/open HTML report:")
        traceback.print_exc()

 


# =========================================================
# Main
# =========================================================
def parse_args():
    parser = argparse.ArgumentParser(description="Naukri auto-apply bot")
    parser.add_argument(
        "--max-apply", type=int, default=MAX_JOBS_TO_APPLY,
        help=f"stop after applying to this many jobs (default: {MAX_JOBS_TO_APPLY})",
    )
    parser.add_argument(
        "--min-score", type=int, default=MIN_MATCH_SCORE,
        help=f"apply only if JD match score >= this, 0-100 (default: {MIN_MATCH_SCORE})",
    )
    parser.add_argument(
        "--freshness", type=int, choices=[1, 3, 7, 15, 30], default=FRESHNESS_DAYS,
        help=f"only jobs posted in the last N days (default: {FRESHNESS_DAYS})",
    )
    parser.add_argument(
        "--keyword", default=SEARCH_KEYWORD,
        help=f'job search text, quote it if it has spaces (default: "{SEARCH_KEYWORD}")',
    )
    parser.add_argument(
        "--experience", type=int, default=EXPERIENCE_YEARS,
        help=f"your experience in years for Naukri's filter, 0-30 (default: {EXPERIENCE_YEARS})",
    )
    args = parser.parse_args()
    args.keyword = " ".join(args.keyword.split())
    if not args.keyword:
        parser.error("--keyword must not be empty")
    if not EXPERIENCE_MIN_YEARS <= args.experience <= EXPERIENCE_MAX_YEARS:
        parser.error(f"--experience must be between {EXPERIENCE_MIN_YEARS} and {EXPERIENCE_MAX_YEARS}")
    if args.max_apply < 1:
        parser.error("--max-apply must be at least 1")
    if not 0 <= args.min_score <= 100:
        parser.error("--min-score must be between 0 and 100")
    return args


if __name__ == "__main__":
    args = parse_args()
    MAX_JOBS_TO_APPLY = args.max_apply
    MIN_MATCH_SCORE = args.min_score
    FRESHNESS_DAYS = args.freshness
    SEARCH_KEYWORD = args.keyword
    EXPERIENCE_YEARS = args.experience
    print(
        f'Keyword: "{SEARCH_KEYWORD}" | Experience: {EXPERIENCE_YEARS} yr(s) '
        f"| Freshness: last {FRESHNESS_DAYS} day(s)\n"
        f"Max jobs to apply: {MAX_JOBS_TO_APPLY} | Min match score: {MIN_MATCH_SCORE}"
    )

    driver = create_driver()

    try:
        login(driver)
        open_page(driver, 1)
        apply_jobs(driver)

    except Exception:
        print("Fatal error in main flow:")
        traceback.print_exc()

    finally:
        time.sleep(5)
        driver.quit()