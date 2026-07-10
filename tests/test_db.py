from pathlib import Path

import pytest

from jobscout.db import Database


@pytest.fixture
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "test.db")


def test_insert_and_get(db: Database):
    job_id = db.insert_job("https://example.com/job", "Some posting text")
    job = db.get_job(job_id)
    assert job["url"] == "https://example.com/job"
    assert job["status"] == "new"
    assert job["cost_usd"] == 0


def test_update_serializes_json_fields(db: Database):
    job_id = db.insert_job(None, "text")
    db.update_job(job_id, title="AI Engineer", requirements=["Python", "RAG"], match_score=85)
    job = db.get_job(job_id)
    assert job["title"] == "AI Engineer"
    assert job["requirements"] == ["Python", "RAG"]
    assert job["match_score"] == 85


def test_usage_accumulates(db: Database):
    job_id = db.insert_job(None, "text")
    db.add_usage(job_id, 1000, 500, 0.0175)
    db.add_usage(job_id, 200, 100, 0.0035)
    job = db.get_job(job_id)
    assert job["tokens_in"] == 1200
    assert job["tokens_out"] == 600
    assert job["cost_usd"] == pytest.approx(0.021)


def test_list_orders_by_score(db: Database):
    low = db.insert_job(None, "a")
    high = db.insert_job(None, "b")
    db.update_job(low, match_score=40)
    db.update_job(high, match_score=90)
    jobs = db.list_jobs()
    assert [j["id"] for j in jobs] == [high, low]


def test_status_validation(db: Database):
    job_id = db.insert_job(None, "text")
    db.set_status(job_id, "applied")
    assert db.get_job(job_id)["status"] == "applied"
    with pytest.raises(ValueError):
        db.set_status(job_id, "nonsense")
