"""Automated verification tests for HireMeAI multi-platform extensions."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = PROJECT_ROOT / "backend"
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from fastapi.testclient import TestClient  # noqa: E402

import backend.field_rules as field_rules  # noqa: E402
import backend.main as backend_main  # noqa: E402
from bots.ats_filler import detect_ats, load_recent_csv_jobs  # noqa: E402
from bots.base import (  # noqa: E402
    FieldAuditLogger,
    _pick_best_option,
    parse_age_days,
    parse_min_experience_years,
    parse_salary_lpa,
    parse_team_size,
    passes_quick_prefilter,
)
from bots.wellfound import build_wellfound_search_url, passes_startup_signals  # noqa: E402


class TestFieldRules(unittest.TestCase):
    def test_ctc_unit_awareness(self):
        self.assertEqual(field_rules.resolve_field("Current CTC (in INR)", field_type="number"), "520000")
        self.assertEqual(field_rules.resolve_field("Current CTC (in LPA)", field_type="number"), "5.2")
        self.assertEqual(field_rules.resolve_field("Current CTC", field_type="text"), "5.2 LPA")
        self.assertEqual(field_rules.resolve_field("Expected Salary per annum (INR)", field_type="number"), "1000000")
        self.assertEqual(field_rules.resolve_field("Expected CTC", field_type="text"), "10 LPA")

    def test_notice_period_leads_with_45_days(self):
        self.assertEqual(field_rules.resolve_field("Notice period (in days)", field_type="number"), "45")
        self.assertIn("45", field_rules.resolve_field("What is your notice period?", field_type="text"))
        self.assertEqual(
            field_rules.resolve_field(
                "Notice period",
                field_type="select",
                options=["Immediate", "15 Days", "45 Days", "90 Days"],
            ),
            "45 Days",
        )

    def test_experience_and_zero_exp_skills(self):
        self.assertEqual(field_rules.resolve_field("Total years of experience", field_type="number"), "2")
        self.assertEqual(field_rules.resolve_field("Years of experience in Python", field_type="number"), "2")
        self.assertEqual(field_rules.resolve_field("How many years of experience do you have in Python?", field_type="text"), "Near about 2 years")
        self.assertEqual(field_rules.resolve_field("Years of experience with Snowflake", field_type="number"), "0")
        self.assertEqual(field_rules.resolve_field("Years of experience with Snowflake", field_type="text"), "Less than 1 year")
        # Unknown skill not in resume must NOT falsely return "2 years"
        self.assertIsNone(field_rules.resolve_field("How many years of experience do you have in YOLO?", field_type="text"))
        # Yes/No question must NOT falsely return "2 years"
        self.assertIsNone(
            field_rules.resolve_field(
                "Do you have hands-on experience in building ETL/ELT pipelines and managing Data Lakehouse using Unity Catalog?",
                field_type="text",
            )
        )

    def test_company_specific_questions_bypass_rules(self):
        self.assertIsNone(field_rules.resolve_field("Why do you want to join Acme AI?", field_type="textarea"))
        self.assertIsNone(field_rules.resolve_field("Describe your proudest data pipeline project", field_type="textarea"))


class TestBackendEndpoints(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(backend_main.app)

    def test_health_and_profile(self):
        r = self.client.get("/health")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(body["status"], "ok")
        self.assertIn("/fill_fields", body["endpoints"])
        self.assertIn("/pitch", body["endpoints"])

        p = self.client.get("/profile")
        self.assertEqual(p.status_code, 200)
        prof = p.json()
        self.assertEqual(prof["name"], "Dheeraj Baghel")
        self.assertEqual(prof["current_ctc_lpa"], 5.2)
        self.assertEqual(prof["notice_period_days"], 45)
        self.assertTrue(prof["resume_path"].endswith("dheeraj_baghel_resume_21Nov.pdf"))

    def test_fill_fields_zero_groq_calls_for_deterministic_fields(self):
        with patch.object(backend_main, "get_client") as mock_get_client:
            resp = self.client.post(
                "/fill_fields",
                json={
                    "company": "TestCo",
                    "title": "Data Engineer",
                    "fields": [
                        {"id": "f1", "label": "Full Name", "field_type": "text"},
                        {"id": "f2", "label": "Current CTC (in INR)", "field_type": "number"},
                        {"id": "f3", "label": "Notice period (in days)", "field_type": "number"},
                    ],
                },
            )
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertEqual(data["answers"]["f1"], "Dheeraj Baghel")
            self.assertEqual(data["answers"]["f2"], "520000")
            self.assertEqual(data["answers"]["f3"], "45")
            self.assertEqual(len(data["resolved_by_rules"]), 3)
            self.assertEqual(len(data["resolved_by_llm"]), 0)
            mock_get_client.assert_not_called()

    def test_fill_fields_batches_only_unresolved_fields(self):
        fake_resp = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=json.dumps(
                            {"answers": [{"id": "custom1", "value": "Built 20M+ rows/day PySpark ETL on AWS/GCP."}]}
                        )
                    )
                )
            ]
        )
        fake_client = MagicMock()
        fake_client.chat.completions.create.return_value = fake_resp

        with patch.object(backend_main, "get_client", return_value=fake_client):
            resp = self.client.post(
                "/fill_fields",
                json={
                    "company": "DataStartup",
                    "title": "Data Engineer",
                    "job_description": "PySpark and Databricks pipelines",
                    "fields": [
                        {"id": "f1", "label": "Email", "field_type": "email"},
                        {"id": "custom1", "label": "Why do you want to join DataStartup?", "field_type": "textarea"},
                    ],
                },
            )
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertEqual(data["answers"]["f1"], "dheeraj25062003@gmail.com")
            self.assertIn("20M+", data["answers"]["custom1"])
            self.assertEqual(data["resolved_by_rules"], ["f1"])
            self.assertEqual(data["resolved_by_llm"], ["custom1"])
            fake_client.chat.completions.create.assert_called_once()

    def test_pitch_endpoint_returns_clean_json(self):
        fake_pitch = (
            "Hi Yash, I built PySpark ETL pipelines at MfilterIt processing 20M+ rows/day on AWS/GCP "
            "(35% faster runtime). My Databricks/Delta Lake Medallion work matches your stack — "
            "currently serving notice (45 days, negotiable) and happy to share a quick walkthrough."
        )
        fake_resp = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"pitch": fake_pitch})))]
        )
        fake_client = MagicMock()
        fake_client.chat.completions.create.return_value = fake_resp

        with patch.object(backend_main, "get_client", return_value=fake_client):
            resp = self.client.post(
                "/pitch",
                json={
                    "company": "Intelligence Factory",
                    "title": "Data Engineer",
                    "job_description": "Build robotics data pipelines in Python and Spark.",
                    "hiring_manager": "Yash Sinha",
                },
            )
            self.assertEqual(resp.status_code, 200)
            pitch = resp.json()["pitch"]
            self.assertTrue(pitch.startswith("Hi Yash,"))
            for banned in backend_main._BANNED_PITCH_WORDS:
                self.assertNotIn(banned, pitch.lower())


class TestAdaptersAndHelpers(unittest.TestCase):
    def test_ats_domain_detection(self):
        self.assertEqual(detect_ats("https://boards.greenhouse.io/razorpay/jobs/1234"), "greenhouse")
        self.assertEqual(detect_ats("https://job-boards.greenhouse.io/databricks/jobs/5678"), "greenhouse")
        self.assertEqual(detect_ats("https://jobs.lever.co/acme/abc-123"), "lever")
        self.assertEqual(detect_ats("https://jobs.ashbyhq.com/startup/def-456"), "ashby")
        self.assertEqual(detect_ats("https://accenture.wd3.myworkdayjobs.com/en-US/jobs/1"), "unsupported")

    def test_prefilter_and_parsers(self):
        ok, _ = passes_quick_prefilter("Data Engineer", min_exp_years=2, company="Acme AI")
        self.assertTrue(ok)
        ok, _ = passes_quick_prefilter("Senior Data Engineer", min_exp_years=5, company="Acme AI")
        self.assertFalse(ok)
        ok, _ = passes_quick_prefilter("Frontend React Developer", min_exp_years=1, company="Acme AI")
        self.assertFalse(ok)
        ok, _ = passes_quick_prefilter("Data Engineer", min_exp_years=1, company="MfilterIt")
        self.assertFalse(ok)

        self.assertEqual(parse_age_days("Active today"), 0)
        self.assertEqual(parse_age_days("Posted 3 days ago"), 3)
        self.assertEqual(parse_age_days("2 weeks ago"), 14)
        self.assertEqual(parse_min_experience_years("3-5 yrs"), 3)
        self.assertEqual(parse_salary_lpa("₹12L – ₹18L"), 18.0)
        self.assertEqual(parse_team_size("11-50 employees"), 50)

    def test_wellfound_startup_signals_and_url(self):
        self.assertEqual(build_wellfound_search_url("Data Engineer"), "https://wellfound.com/role/l/data-engineer/india")
        ok, _ = passes_startup_signals("₹10L - ₹15L", "11-50 employees")
        self.assertTrue(ok)
        ok, _ = passes_startup_signals("₹4L - ₹5L", "11-50 employees", min_salary_lpa=7.0)
        self.assertFalse(ok)
        ok, _ = passes_startup_signals("₹12L - ₹18L", "501-1000 employees", max_team_size=200)
        self.assertFalse(ok)

    def test_csv_max_age_filter(self):
        now = datetime(2026, 12, 29, 12, 0)
        recent = (now - timedelta(days=2)).strftime("%Y-%m-%d %H:%M")
        stale = (now - timedelta(days=40)).strftime("%Y-%m-%d %H:%M")
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "jobs.csv"
            p.write_text(
                "saved_at,title,company,score,verdict,reason,url,company_site_url,ats_type\n"
                f"{stale},Old DE,OldCo,95,strong,old,https://naukri.com/old,https://boards.greenhouse.io/old/jobs/1,greenhouse\n"
                f"{recent},Fresh DE,FreshCo,85,strong,new,https://naukri.com/new,https://boards.greenhouse.io/fresh/jobs/2,greenhouse\n"
                f"{recent},Low DE,LowCo,60,partial,low,https://naukri.com/low,https://jobs.lever.co/low/3,lever\n",
                encoding="utf-8",
            )
            loaded = load_recent_csv_jobs(p, max_age_days=7, min_score=75, reference_now=now)
            self.assertEqual(len(loaded), 1)
            self.assertEqual(loaded[0]["company"], "FreshCo")
            self.assertEqual(loaded[0]["url"], "https://boards.greenhouse.io/fresh/jobs/2")
            self.assertEqual(loaded[0]["ats_type"], "greenhouse")

    def test_field_audit_logger_writes_csv_and_jsonl(self):
        with tempfile.TemporaryDirectory() as tmp:
            csv_p = Path(tmp) / "filled_fields.csv"
            jsonl_p = Path(tmp) / "filled_fields.jsonl"
            logger = FieldAuditLogger(csv_path=csv_p, jsonl_path=jsonl_p)
            logger.log_field(
                platform="ats:greenhouse",
                company="Ethos",
                job_title="Data Engineer",
                job_url="https://job-boards.greenhouse.io/ethoslife/jobs/1",
                field_id="first_name",
                field_label="First Name *",
                field_type="text",
                answer_filled="Dheeraj",
                source="rules",
                status="filled",
            )
            self.assertTrue(csv_p.exists())
            self.assertTrue(jsonl_p.exists())
            self.assertIn("First Name *", csv_p.read_text(encoding="utf-8"))
            obj = json.loads(jsonl_p.read_text(encoding="utf-8").strip())
            self.assertEqual(obj["answer_filled"], "Dheeraj")
            self.assertEqual(obj["source"], "rules")

    def test_combobox_option_ranking_prefers_india_over_british_indian_ocean(self):
        opts = [
            SimpleNamespace(text="British Indian Ocean Territory +246"),
            SimpleNamespace(text="India +91"),
            SimpleNamespace(text="Indonesia +62"),
        ]
        picked = _pick_best_option(opts, "india")
        self.assertIsNotNone(picked)
        self.assertEqual(picked.text, "India +91")

    def test_combined_single_html_report(self):
        from utils.report import build_combined_report_from_dir, save_and_open_job_report
        import os

        with tempfile.TemporaryDirectory() as tmp:
            frag_dir = Path(tmp) / "frags"
            out_dir = Path(tmp) / "out"
            with patch.dict(os.environ, {"HIREMEAI_COMBINED_REPORT_DIR": str(frag_dir), "HIREMEAI_PLATFORM": "naukri"}):
                save_and_open_job_report({"applied": 2}, [{"title": "DE", "company": "CoA", "score": 85}], [], 5, 1, open_in_browser=False)
            with patch.dict(os.environ, {"HIREMEAI_COMBINED_REPORT_DIR": str(frag_dir), "HIREMEAI_PLATFORM": "wellfound"}):
                save_and_open_job_report({"applied": 1}, [{"title": "AI DE", "company": "CoB", "score": 80}], [], 3, 1, open_in_browser=False)

            combined = build_combined_report_from_dir(frag_dir, output_dir=out_dir, open_in_browser=False)
            self.assertIsNotNone(combined)
            self.assertEqual(len(list(out_dir.glob("*.html"))), 1)
            html_txt = combined.read_text(encoding="utf-8")
            self.assertIn("Platform Breakdown", html_txt)
            self.assertIn("[naukri] CoA", html_txt)
            self.assertIn("[wellfound] CoB", html_txt)


if __name__ == "__main__":
    unittest.main()
