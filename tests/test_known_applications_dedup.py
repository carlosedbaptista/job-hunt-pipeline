"""Already-applied/rejected jobs must never come back as a new decision.

Regression class: a multi-city posting the candidate had already applied
to (and been rejected from) reappeared in a digest as REVIEW. Ingestion
only consulted seen_jobs, whose identity is location-sensitive, and never
the applications tracker, so the same role arriving under its other city
-- or through a different source naming the employer directly instead of
an aggregator -- looked brand new. All companies here are fictional.
"""
import sqlite3

import pytest

import deduplicator as dd


def _tracker(tmp_path, rows):
    path = str(tmp_path / "applications.db")
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE applications (id INTEGER PRIMARY KEY, company TEXT, "
        "title TEXT, url TEXT, status TEXT, response_type TEXT)")
    conn.executemany(
        "INSERT INTO applications (company, title, url, status, "
        "response_type) VALUES (?, ?, ?, ?, ?)", rows)
    conn.commit()
    conn.close()
    return path


def _job(company="Fictional Dataworks", title="Data and AI Engineer",
         location="Lausanne", url=""):
    return {"company": company, "title": title, "location": location,
            "url": url, "portal": "test"}


def test_rejected_job_in_other_city_variant_is_filtered(tmp_path):
    tracker = _tracker(tmp_path, [
        ("Fictional Dataworks", "Data and AI Engineer", "", "rejected",
         "rejection")])
    known = []
    new = dd.filter_new_jobs(
        [_job(title="Data and AI Engineer (Lausanne / Zurich, Switzerland)",
              location="Zurich")],
        db_path=str(tmp_path / "jobs.db"),
        applications_db_path=tracker, known_out=known)
    assert new == []
    assert known == [{"company": "Fictional Dataworks",
                      "title": "Data and AI Engineer (Lausanne / Zurich, "
                               "Switzerland)",
                      "location": "Zurich", "status": "rejected",
                      "matched_by": "company_title"}]


def test_sent_job_is_filtered_and_not_marked_seen(tmp_path):
    tracker = _tracker(tmp_path, [
        ("Fictional Dataworks AG", "Data and AI Engineer", "", "sent",
         None)])
    db = str(tmp_path / "jobs.db")
    known = []
    assert dd.filter_new_jobs([_job()], db_path=db,
                              applications_db_path=tracker,
                              known_out=known) == []
    assert known[0]["status"] == "sent"
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM seen_jobs").fetchone()[0] == 0
    conn.close()


def test_recommended_only_does_not_block(tmp_path):
    # 'recommended' means the system picked it; the candidate never
    # applied, so it may still be presented.
    tracker = _tracker(tmp_path, [
        ("Fictional Dataworks", "Data and AI Engineer", "",
         "recommended", None)])
    new = dd.filter_new_jobs([_job()], db_path=str(tmp_path / "jobs.db"),
                             applications_db_path=tracker)
    assert len(new) == 1


def test_rejection_response_type_wins_over_status(tmp_path):
    tracker = _tracker(tmp_path, [
        ("Fictional Dataworks", "Data and AI Engineer", "", "sent",
         "rejection")])
    fresh, known = dd.filter_known_applications(
        [_job()], applications_db_path=tracker)
    assert fresh == []
    assert known[0]["status"] == "rejected"


def test_same_title_other_company_and_other_title_pass(tmp_path):
    tracker = _tracker(tmp_path, [
        ("Fictional Dataworks", "Data and AI Engineer", "", "rejected",
         "rejection")])
    fresh, known = dd.filter_known_applications(
        [_job(company="Other Fictional Labs"),
         _job(title="Platform Engineer")],
        applications_db_path=tracker)
    assert len(fresh) == 2
    assert known == []


def test_url_match_survives_aggregator_company_and_tracking(tmp_path):
    tracker = _tracker(tmp_path, [
        ("Fictional Dataworks", "Data and AI Engineer",
         "https://boards.example/jobs/123", "sent", None)])
    fresh, known = dd.filter_known_applications(
        [_job(company="Example Job Board",
              url="https://boards.example/jobs/123/?trackingId=abc")],
        applications_db_path=tracker)
    assert fresh == []
    assert known[0]["matched_by"] == "url"
    assert known[0]["status"] == "sent"


def test_missing_tracker_means_no_history(tmp_path):
    fresh, known = dd.filter_known_applications(
        [_job()], applications_db_path=str(tmp_path / "absent.db"))
    assert len(fresh) == 1
    assert known == []


def test_unreadable_tracker_fails_closed(tmp_path):
    broken = tmp_path / "applications.db"
    broken.write_bytes(b"this is not sqlite")
    with pytest.raises(RuntimeError, match="already-applied check"):
        dd.filter_known_applications([_job()],
                                     applications_db_path=str(broken))
