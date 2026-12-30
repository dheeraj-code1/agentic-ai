import csv
import html as html_lib
import os
import shutil
import subprocess
import sys
import webbrowser
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
REPORTS_DIR = PROJECT_ROOT / "reports"

COUNT_LABELS = {
    "applied": "Applied",
    "skipped_company_site": "Skipped - apply on company site",
    "skipped_low_score": "Skipped - low match score",
    "skipped_excluded_company": "Skipped - excluded company",
    "skipped_company_cap": "Skipped - company cap",
    "skipped_already_applied": "Skipped - already applied",
    "skipped_questions": "Skipped - screening questions",
    "failed": "Failed",
}


def _score_value(job):
    try:
        return int(job.get("score"))
    except (TypeError, ValueError):
        return -1


def _score_badge(score):
    raw = "" if score is None else str(score).strip()
    if not raw:
        return '<span class="badge badge-neutral">-</span>'
    try:
        val = int(raw)
    except ValueError:
        return f'<span class="badge badge-neutral">{html_lib.escape(raw)}</span>'
    if val >= 75:
        cls = "badge-high"
    elif val >= 55:
        cls = "badge-mid"
    else:
        cls = "badge-low"
    return f'<span class="badge {cls}">{val}</span>'


def _job_link(url):
    href = (url or "").strip()
    if href.startswith(("http://", "https://")):
        safe_href = html_lib.escape(href, quote=True)
        return f'<a href="{safe_href}" target="_blank" rel="noopener noreferrer">Open</a>'
    return "-"


def _jobs_table(jobs):
    if not jobs:
        return '<p class="empty">None</p>'
    rows = "".join(
        "<tr>"
        f"<td>{html_lib.escape(str(j.get('title') or ''))}</td>"
        f"<td>{html_lib.escape(str(j.get('company') or ''))}</td>"
        f"<td class=\"num\">{_score_badge(j.get('score'))}</td>"
        f"<td>{html_lib.escape(str(j.get('verdict') or '-'))}</td>"
        f"<td class=\"reason\">{html_lib.escape(str(j.get('reason') or '-'))}</td>"
        f"<td class=\"link\">{_job_link(j.get('url'))}</td>"
        "</tr>"
        for j in jobs
    )
    return (
        '<div class="table-wrap">'
        "<table>"
        "<thead><tr>"
        "<th>Title</th><th>Company</th><th>Score</th>"
        "<th>Verdict</th><th>Reason</th><th>URL</th>"
        "</tr></thead>"
        f"<tbody>{rows}</tbody>"
        "</table>"
        "</div>"
    )


def _count_csv_rows(csv_path):
    if not csv_path:
        return 0
    path = Path(csv_path)
    if not path.exists():
        return 0
    with path.open(newline="", encoding="utf-8") as f:
        return sum(1 for _ in csv.DictReader(f))


def build_job_report_html(
    counts,
    applied_jobs,
    company_site_jobs,
    attempts,
    pages_visited,
    company_site_csv=None,
    applied_csv=None,
    generated_at=None,
):
    """Build a standalone HTML document summarizing one bot run."""
    now = generated_at or datetime.now()
    today = now.strftime("%d %b %Y %H:%M")

    count_rows = "".join(
        f"<tr><td>{html_lib.escape(label)}</td><td class=\"num\">{counts.get(key, 0)}</td></tr>"
        for key, label in COUNT_LABELS.items()
    )

    total_applied = _count_csv_rows(applied_csv)
    total_company_site = _count_csv_rows(company_site_csv)

    sorted_applied = sorted(applied_jobs, key=_score_value, reverse=True)
    sorted_company_site = sorted(company_site_jobs, key=_score_value, reverse=True)

    title_text = f"HireMeAI - Applied {counts.get('applied', 0)} job(s) ({today})"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html_lib.escape(title_text)}</title>
  <style>
    :root {{
      --bg: #f6f8fa;
      --card: #ffffff;
      --text: #1f2328;
      --muted: #59636e;
      --border: #d0d7de;
      --accent: #0969da;
      --row-alt: #f9fbfc;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 28px 20px 48px;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
    }}
    .container {{
      max-width: 1120px;
      margin: 0 auto;
    }}
    header {{
      margin-bottom: 24px;
    }}
    h1 {{
      margin: 0 0 6px;
      font-size: 1.65rem;
    }}
    .subtitle {{
      margin: 0;
      color: var(--muted);
      font-size: 0.95rem;
    }}
    .stats-grid {{
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
      gap: 12px;
      margin: 20px 0 24px;
    }}
    .stat-card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 14px 16px;
    }}
    .stat-label {{
      font-size: 0.82rem;
      color: var(--muted);
      text-transform: uppercase;
      letter-spacing: 0.03em;
    }}
    .stat-value {{
      font-size: 1.6rem;
      font-weight: 700;
      margin-top: 4px;
    }}
    section {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 18px 20px;
      margin-bottom: 20px;
    }}
    h2 {{
      margin: 0 0 12px;
      font-size: 1.15rem;
    }}
    .table-wrap {{
      overflow-x: auto;
    }}
    table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 0.92rem;
    }}
    th, td {{
      padding: 9px 12px;
      border-bottom: 1px solid var(--border);
      text-align: left;
      vertical-align: top;
    }}
    thead th {{
      background: #f0f3f6;
      font-weight: 600;
      white-space: nowrap;
    }}
    tbody tr:nth-child(even) {{
      background: var(--row-alt);
    }}
    .summary-table {{
      max-width: 480px;
    }}
    .num {{
      text-align: right;
      white-space: nowrap;
    }}
    .link {{
      white-space: nowrap;
    }}
    .reason {{
      max-width: 380px;
      color: var(--muted);
      font-size: 0.88rem;
    }}
    a {{
      color: var(--accent);
      text-decoration: none;
      font-weight: 500;
    }}
    a:hover {{
      text-decoration: underline;
    }}
    .badge {{
      display: inline-block;
      min-width: 34px;
      text-align: center;
      padding: 2px 8px;
      border-radius: 999px;
      font-weight: 600;
      font-size: 0.85rem;
    }}
    .badge-high {{ background: #dafbe1; color: #116329; }}
    .badge-mid {{ background: #fff8c5; color: #7d4e00; }}
    .badge-low {{ background: #ffebe9; color: #cf222e; }}
    .badge-neutral {{ background: #eaeef2; color: #59636e; }}
    .empty {{
      margin: 0;
      color: var(--muted);
    }}
    footer {{
      color: var(--muted);
      font-size: 0.88rem;
      margin-top: 8px;
    }}
  </style>
</head>
<body>
  <div class="container">
    <header>
      <h1>HireMeAI - Naukri Job Apply Summary</h1>
      <p class="subtitle">Generated on {html_lib.escape(today)}</p>
    </header>

    <div class="stats-grid">
      <div class="stat-card">
        <div class="stat-label">Applied</div>
        <div class="stat-value">{counts.get("applied", 0)}</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">Company Site</div>
        <div class="stat-value">{counts.get("skipped_company_site", 0)}</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">Jobs Opened</div>
        <div class="stat-value">{attempts}</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">Pages Visited</div>
        <div class="stat-value">{pages_visited}</div>
      </div>
    </div>

    <section>
      <h2>Run Breakdown</h2>
      <div class="table-wrap">
        <table class="summary-table">
          <thead><tr><th>Metric</th><th class="num">Count</th></tr></thead>
          <tbody>
            <tr><td>Jobs opened</td><td class="num">{attempts}</td></tr>
            <tr><td>Pages visited</td><td class="num">{pages_visited}</td></tr>
            {count_rows}
          </tbody>
        </table>
      </div>
    </section>

    <section>
      <h2>Applied this run ({len(sorted_applied)})</h2>
      {_jobs_table(sorted_applied)}
    </section>

    <section>
      <h2>Company-site jobs this run ({len(sorted_company_site)})</h2>
      {_jobs_table(sorted_company_site)}
    </section>

    <footer>
      All saved applied jobs: {total_applied} &middot; All saved company-site jobs: {total_company_site}
    </footer>
  </div>
</body>
</html>
"""


def open_report_in_browser(report_path):
    """Open the saved HTML report in the user's default web browser."""
    report_uri = Path(report_path).resolve().as_uri()
    if sys.platform.startswith("linux") and not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    ):
        print(f"No display detected; open the report manually: {report_uri}")
        return False

    # Open directly in Chrome/Chromium so OS text/html handlers (e.g. Wispr Flow) don't hijack reports
    for browser_bin in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "firefox"):
        bin_path = shutil.which(browser_bin)
        if bin_path:
            try:
                subprocess.Popen(
                    [bin_path, report_uri],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                print(f"Opened HTML report in {browser_bin}: {report_uri}")
                return True
            except OSError:
                continue

    opened = webbrowser.open(report_uri, new=2)
    if opened:
        print(f"Opened HTML report in browser: {report_uri}")
    else:
        print(f"Could not automatically open browser; open manually: {report_uri}")
    return opened


def save_and_open_job_report(
    counts,
    applied_jobs,
    company_site_jobs,
    attempts,
    pages_visited,
    company_site_csv=None,
    applied_csv=None,
    output_dir=None,
    open_in_browser=True,
):
    """Save an HTML summary of one bot run and open it in the browser."""
    now = datetime.now()
    html_content = build_job_report_html(
        counts,
        applied_jobs,
        company_site_jobs,
        attempts,
        pages_visited,
        company_site_csv=company_site_csv,
        applied_csv=applied_csv,
        generated_at=now,
    )

    target_dir = Path(output_dir) if output_dir else REPORTS_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    filename = f"job_report_{now.strftime('%Y-%m-%d_%H-%M-%S')}.html"
    report_path = target_dir / filename
    report_path.write_text(html_content, encoding="utf-8")
    print(f"HTML report saved to: {report_path}")

    if open_in_browser:
        open_report_in_browser(report_path)

    return report_path


if __name__ == "__main__":
    sample_counts = {"applied": 1, "skipped_company_site": 1}
    sample_applied = [
        {
            "title": "Data Engineer",
            "company": "Example Corp",
            "score": 82,
            "verdict": "strong match",
            "reason": "Python, SQL, Spark",
            "url": "https://www.naukri.com",
        }
    ]
    sample_company = [
        {
            "title": "Senior Data Engineer",
            "company": "Sample Labs",
            "score": 68,
            "verdict": "partial match",
            "reason": "Good ETL; missing Java",
            "url": "https://www.naukri.com",
        }
    ]
    save_and_open_job_report(sample_counts, sample_applied, sample_company, 2, 1)
