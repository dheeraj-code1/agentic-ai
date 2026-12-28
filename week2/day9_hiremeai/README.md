# HireMeAI

Naukri auto-apply bot. A Selenium bot searches jobs, scores each JD against your resume, and applies to good matches, answering screening questions with an LLM.

- `backend/` – FastAPI app (Groq LLM): `/score` (resume vs JD match) and `/chat_naukari` (answers screening questions)
- `bot/` – Selenium bot that logs in to Naukri and applies
- `utils/report.py` – generates an HTML summary report after each bot run and opens it in the browser

## Requirements

- Python 3.11+
- Google Chrome (the matching ChromeDriver is downloaded automatically)
- A [Groq API key](https://console.groq.com/keys)

## Setup

1. Clone and enter the project:

```bash
git clone https://github.com/dheeraj-code1/agentic-ai.git
cd agentic-ai/week2/day9_hiremeai
```

2. Install dependencies, with uv:

```bash
uv sync
```

or with pip:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

3. Create the env files from the samples (`.env` files are gitignored):

```bash
cp backend/.env.sample backend/.env
cp bot/.env.sample bot/.env
```

4. Fill in your values:

| File | Variable | Value |
|---|---|---|
| `backend/.env` | `GROQ_API_KEY` | Your Groq API key |
| `bot/.env` | `NAUKRI_EMAIL`, `NAUKRI_PASSWORD` | Your Naukri login (keep the password in quotes) |
| `bot/.env` | `CHAT_API_URL`, `SCORE_API_URL` | Optional, only if the backend is not on `127.0.0.1:8000` |

## Resume

On first start the backend parses your resume into `backend/profile.json`. Set `resume_path` in `backend/main.py` to your PDF/DOCX before the first run. Delete `profile.json` to re-parse.

Also update `personal_informations` in `backend/main.py` (salary, notice period, etc.) – it is used to answer screening questions.

## Run

Run everything with one command (starts the backend, runs the bot, stops the backend when the bot finishes):

```bash
./run.sh
```

Optional flags override the defaults at the top of `bot/main.py`:

```bash
./run.sh --keyword "python developer" --experience 2 --freshness 3 --max-apply 5 --min-score 70
```

| Flag | Overrides | Meaning |
|---|---|---|
| `--max-apply N` | `MAX_JOBS_TO_APPLY` | Stop after applying to N jobs |
| `--min-score N` | `MIN_MATCH_SCORE` | Apply only if the JD match score is at least N (0-100) |
| `--freshness N` | `FRESHNESS_DAYS` | Only jobs posted in the last N days (1, 3, 7, 15 or 30) |
| `--keyword "TEXT"` | `SEARCH_KEYWORD` | Job search text (quote it if it has spaces) |
| `--experience N` | `EXPERIENCE_YEARS` | Your experience in years for Naukri's filter (0-30) |

Or start them separately:

Start the backend (from `backend/`, since it reads `profile.json` from the current folder):

```bash
cd backend
uv run uvicorn main:app --reload --port 8000
```

In another terminal, start the bot:

```bash
cd bot
uv run python main.py
```

Without uv, activate `.venv` and drop the `uv run` prefix.

## Bot settings

Edit the constants at the top of `bot/main.py`:

| Setting | Meaning |
|---|---|
| `SEARCH_KEYWORD` | Job search text |
| `MAX_JOBS_TO_APPLY` | Stop after this many applications |
| `MAX_JOBS_TO_CHECK` / `MAX_PAGES` | Limits on jobs opened and result pages walked |
| `FRESHNESS_DAYS`, `EXPERIENCE_YEARS` | Naukri filters |
| `SCORE_FILTER_ENABLED`, `MIN_MATCH_SCORE` | Apply only if the JD score is at least this |
| `EXCLUDED_COMPANIES` | Companies to skip (empty list = none) |
| `LOCATION_FILTER_ENABLED`, `LOCATIONS` | Location filter on/off and which cities |
| `HEADLESS_MODE` | Run Chrome without a window |
| `BROWSER_SCREEN_COVERAGE`, `BROWSER_WINDOW_SIZE`, `BROWSER_SCALE` | Auto-size Chrome to a fraction of the screen (`0.75` = 75%), or override with explicit `(width, height)`, plus zoom scale |
| `OPEN_HTML_REPORT` | Save an HTML run summary in `reports/` and open it in the browser when the bot finishes |

## Output files

Both CSVs have the same columns (`saved_at, title, company, score, verdict, reason, url`) and each job URL is saved once:

- `bot/applied_jobs.csv` – jobs the bot applied to
- `bot/company_site_jobs.csv` – jobs that passed the score but only offer "Apply on company site", to apply manually

The bot also saves your Naukri login session to `bot/naukri_cookies.json` so later runs skip the login. It is gitignored; never commit it, since anyone with it can use your account. Delete it to force a fresh login.

## HTML report

When `OPEN_HTML_REPORT = True`, the bot saves a timestamped HTML summary to `reports/job_report_<timestamp>.html` at the end of every run (also if it stops mid-run) and opens it automatically in your default browser: counts per result, a table of applied jobs, and a table of company-site jobs.

## Tests

With the backend running, send the JD in `test.txt` to `/score`:

```bash
uv run python test.py
```

Generate and open a sample HTML report built from `bot/applied_jobs.csv` and `bot/company_site_jobs.csv`:

```bash
uv run python test.py report
```

## Notes

- Groq's free tier allows about 200k tokens/day for `openai/gpt-oss-20b`. Each `/score` call uses about 2k tokens; when the limit is hit, the API returns errors until it resets.
