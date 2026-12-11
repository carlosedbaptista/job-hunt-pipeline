"""Phase 3: source registry honesty, normalized schema, ATS ingestion,
Adzuna country parameterization, and Zurich schedule logic.

No network: ATS payloads are injected, Adzuna HTTP is faked.
"""
from datetime import date, datetime, timedelta, timezone

import pytest

import adzuna_ingestor as adz
import ats_ingestor as ats
import email_ingestor
import job_sources as js
import schedule_logic as sl
import unified_ingestor as ui


# ─── Registry honesty ─────────────────────────────────────────────────────

class TestRegistry:
    def test_every_source_declares_method_status_countries(self):
        for spec in js.SOURCE_REGISTRY:
            assert spec.method in (js.OFFICIAL_API, js.MANUAL_EMAIL_ALERT,
                                   js.OFFICIAL_ROUTE)
            assert spec.status in (js.INTEGRATED, js.CONFIGURABLE, js.PLANNED)
            assert spec.countries and set(spec.countries) <= {"CH", "AE"}

    def test_uae_sources_exist_and_none_is_adzuna(self):
        ae = js.sources_for_country("AE")
        assert ae
        assert all(s.id != "adzuna_ch" for s in ae)

    def test_alert_sources_are_configurable_not_integrated(self):
        # The candidate creates alerts by hand; code only reads e-mail.
        for spec in js.SOURCE_REGISTRY:
            if spec.method == js.MANUAL_EMAIL_ALERT:
                assert spec.status == js.CONFIGURABLE

    def test_linkedin_is_alert_only(self):
        spec = js.get_source("linkedin_alerts")
        assert spec.method == js.MANUAL_EMAIL_ALERT
        assert "No LinkedIn browsing" in spec.note

    def test_email_allowlist_comes_from_registry(self):
        assert set(email_ingestor.JOB_ALERT_SENDERS) == set(js.alert_sender_domains())
        for domain in ("bayt.com", "gulftalent.com", "naukrigulf.com"):
            assert domain in email_ingestor.JOB_ALERT_SENDERS


# ─── Normalized schema and confidence ─────────────────────────────────────

def _job(**kw):
    base = {"company": "Acme AG", "title": "AI Engineer",
            "location": "Zurich, Switzerland", "description": "",
            "url": "", "portal": "adzuna"}
    base.update(kw)
    return base


class TestSchema:
    def test_country_inference_never_guesses(self):
        assert js.infer_country_code("Dubai, UAE") == "AE"
        assert js.infer_country_code("Abu Dhabi") == "AE"
        assert js.infer_country_code("Zug, Switzerland") == "CH"
        assert js.infer_country_code("Remote") == ""
        assert js.infer_country_code("Berlin, Germany") == ""

    def test_text_confidence_tiers(self):
        assert js.text_confidence("") == "none"
        assert js.text_confidence("x" * 500) == "teaser"
        assert js.text_confidence("x" * 700) == "full"

    def test_route_confidence_official_vs_aggregator(self):
        assert js.route_confidence(
            "https://job-boards.greenhouse.io/acme/jobs/1") == "official"
        assert js.route_confidence(
            "https://www.adzuna.ch/details/1", "adzuna_ch") == "aggregator"
        assert js.route_confidence("https://example.com/job") == "unknown"

    def test_normalize_adds_schema_and_keeps_extras(self):
        job = js.normalize_job(_job(salary_min=100, description="x" * 700))
        assert job["source_id"] == "adzuna_ch"
        assert job["country_code"] == "CH"
        assert job["text_confidence"] == "full"
        assert job["salary_min"] == 100
        assert job["dedup_key"] and job["sources"] == ["adzuna_ch"]

    def test_cross_source_dedup_keeps_richest_and_provenance(self):
        thin = _job(description="", portal="linkedin.com",
                    url="https://www.linkedin.com/jobs/view/1")
        rich = _job(company="Acme", description="x" * 900, portal="ashby",
                    url="https://jobs.ashbyhq.com/acme/1")
        merged = js.dedupe_normalized([thin, rich])
        assert len(merged) == 1
        assert merged[0]["text_confidence"] == "full"
        assert merged[0]["route_confidence"] == "official"
        assert set(merged[0]["sources"]) == {"linkedin_alerts", "ats_boards"}

    def test_distinct_jobs_do_not_merge(self):
        merged = js.dedupe_normalized([
            _job(title="AI Engineer"), _job(title="Data Engineer")])
        assert len(merged) == 2


# ─── ATS ingestion (mocked payloads) ──────────────────────────────────────

class TestAts:
    def test_parse_boards_rejects_unknown_and_malformed(self):
        assert ats.parse_boards(
            "greenhouse:acme, bogus:x, lever:acme-inc, nope, ashby:") == [
            ("greenhouse", "acme"), ("lever", "acme-inc")]

    def test_greenhouse_uae_full_text_official_route(self):
        payload = {"jobs": [
            {"title": "AI Engineer", "location": {"name": "Dubai, UAE"},
             "content": "<p>" + "Build agents. " * 80 + "</p>",
             "absolute_url": "https://job-boards.greenhouse.io/acme/jobs/1"},
            {"title": "Sales Manager", "location": {"name": "Zurich, Switzerland"},
             "content": "sell", "absolute_url": "https://x/2"},
            {"title": "AI Engineer", "location": {"name": "Berlin, Germany"},
             "content": "x" * 900, "absolute_url": "https://x/3"},
        ]}
        jobs = ats.fetch_configured_boards(
            [("greenhouse", "acme")], getter=lambda url: payload)
        assert len(jobs) == 1
        assert jobs[0]["country_code"] == "AE"
        assert jobs[0]["text_confidence"] == "full"
        assert jobs[0]["route_confidence"] == "official"
        assert jobs[0]["source_id"] == "ats_boards"

    def test_lever_and_ashby_shapes(self):
        lever = [{"text": "ML Engineer",
                   "categories": {"location": "Zurich, Switzerland"},
                   "descriptionPlain": "y" * 800,
                   "hostedUrl": "https://jobs.lever.co/acme/1"}]
        ashby = {"jobs": [{"title": "Data Engineer", "location": "Abu Dhabi, UAE",
                           "descriptionHtml": "<p>" + "z" * 800 + "</p>",
                           "jobUrl": "https://jobs.ashbyhq.com/acme/2",
                           "isListed": True}]}
        payloads = iter([lever, ashby])
        jobs = ats.fetch_configured_boards(
            [("lever", "acme"), ("ashby", "acme")],
            getter=lambda url: next(payloads))
        assert {j["country_code"] for j in jobs} == {"CH", "AE"}

    def test_unconfigured_and_failure_are_empty_not_fabricated(self):
        assert ats.fetch_configured_boards([]) == []

        def boom(url):
            raise RuntimeError("down")
        assert ats.fetch_board("greenhouse", "acme", getter=boom) == []


# ─── Adzuna parameterization ──────────────────────────────────────────────

class TestAdzunaCountry:
    def test_country_endpoint_and_uae_rejected(self):
        assert adz.adzuna_base("ch").endswith("/jobs/ch/search/1")
        with pytest.raises(ValueError):
            adz.adzuna_base("ae")

    def test_fetch_uses_configured_country(self, monkeypatch):
        seen = {}

        class FakeResponse:
            def raise_for_status(self):
                pass

            def json(self):
                return {"results": []}

        class FakeClient:
            def __init__(self, timeout=None):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def get(self, url, params=None):
                seen["url"] = url
                return FakeResponse()

        monkeypatch.setattr(adz, "ADZUNA_APP_ID", "id")
        monkeypatch.setattr(adz, "ADZUNA_APP_KEY", "key")
        monkeypatch.setattr(adz.httpx, "Client", FakeClient)
        adz.fetch_adzuna("AI Engineer", "Zurich", country="ch")
        assert "/jobs/ch/search/1" in seen["url"]

    def test_normalized_adzuna_carries_schema(self):
        job = adz.normalize_job({
            "title": "AI Engineer", "company": {"display_name": "Acme AG"},
            "location": {"display_name": "Zurich, Zurich"},
            "description": "x" * 500,
            "redirect_url": "https://www.adzuna.ch/details/1?utm_source=secret"})
        assert job["country_code"] == "CH"
        assert job["text_confidence"] == "teaser"
        assert job["route_confidence"] == "aggregator"
        assert "secret" not in job["url"]


# ─── Schedule logic ───────────────────────────────────────────────────────

class TestSchedule:
    def test_weekday_slots_and_weekend_empty(self):
        assert [s.key for s in sl.slots_for_date(date(2026, 12, 11))] == [
            "2026-12-11T09:00", "2026-12-11T14:00", "2026-12-11T19:00"]
        assert sl.slots_for_date(date(2026, 12, 12)) == []  # Saturday
        assert sl.slots_for_date(date(2026, 12, 13)) == []  # Sunday

    def test_holiday_still_runs(self):
        # 2026-12-25 is a Friday and a Swiss public holiday: still a run day.
        assert date(2026, 12, 25).weekday() == 4
        assert len(sl.slots_for_date(date(2026, 12, 25))) == 3

    def test_dst_shifts_utc_not_local(self):
        winter = sl.slots_for_date(date(2026, 3, 27))[0]   # CET
        summer = sl.slots_for_date(date(2026, 3, 30))[0]   # CEST
        assert winter.starts_at_utc.hour == 8
        assert summer.starts_at_utc.hour == 7
        assert winter.starts_at.hour == summer.starts_at.hour == 9
        assert sl.utc_cron_expressions(date(2026, 3, 30))[0] == "0 7 * * 1-5"
        assert sl.utc_cron_expressions(date(2026, 10, 26))[0] == "0 8 * * 1-5"

    def test_next_slot_skips_weekend(self):
        friday_evening_utc = datetime(2026, 12, 11, 18, 0, tzinfo=timezone.utc)
        assert sl.next_slot(friday_evening_utc).key == "2026-12-14T09:00"

    def test_due_slots_idempotent_and_grace_bounded(self):
        now = datetime(2026, 12, 11, 8, 30, tzinfo=timezone.utc)  # 09:30 Zurich
        assert [s.key for s in sl.due_slots(now)] == ["2026-12-11T09:00"]
        assert sl.due_slots(now, completed_keys=["2026-12-11T09:00"]) == []
        late = now + timedelta(hours=3)
        assert sl.due_slots(late) == []

    def test_naive_datetime_rejected(self):
        with pytest.raises(ValueError):
            sl.next_slot(datetime(2026, 12, 11, 9, 0))


# ─── Unified run state ────────────────────────────────────────────────────

class TestRunState:
    def test_stats_trace_source_country_confidence(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        jobs = [
            _job(description="x" * 700),
            _job(company="Beta", title="ML Engineer",
                 location="Dubai, UAE", portal="bayt.com", description=""),
        ]
        ui.save_evaluator_input(jobs, db_path=str(tmp_path / "seen.db"))
        import json
        stats = json.loads(
            (tmp_path / "digests" / "ingestion_stats_latest.json").read_text())
        assert stats["by_source"] == {"adzuna_ch": 1, "bayt_alerts": 1}
        assert stats["by_country"] == {"CH": 1, "AE": 1}
        assert stats["by_text_confidence"] == {"full": 1, "none": 1}
        # Counts only: no posting text in the run-state record.
        assert "x" * 50 not in json.dumps(stats)
