import json
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.database import base, get_db
from app.main import app
from app import models

# --- isolated sqlite db for tests ---

test_engine = create_engine(
    "sqlite:///./test_transcribify.db",
    connect_args={"check_same_thread": False},
)
test_session_local = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)


def override_get_db():
    db = test_session_local()
    try:
        yield db
    finally:
        db.close()


app.dependency_overrides[get_db] = override_get_db


@pytest.fixture(autouse=True)
def fresh_db():
    base.metadata.create_all(bind=test_engine)
    yield
    base.metadata.drop_all(bind=test_engine)


client = TestClient(app)

FAKE_AUDIO = b"fake audio content"
FAKE_DURATION = 60.0  # 1 minute


# --- helpers ---


def register_and_login(email="user@example.com", password="secret123"):
    client.post("/auth/register", json={"email": email, "password": password})
    resp = client.post("/auth/login", json={"email": email, "password": password})
    return resp.json()["access_token"]


def auth_headers(token):
    return {"Authorization": f"Bearer {token}"}


def set_job_done(job_id, transcript="hello world", report=None):
    if report is None:
        report = {
            "summary": "a test summary",
            "key_points": ["point one", "point two"],
            "topics": ["testing"],
            "sentiment": "neutral",
        }
    db = test_session_local()
    job = db.query(models.job).filter(models.job.id == job_id).first()
    job.status = "done"
    job.transcript = transcript
    job.report = json.dumps(report)
    db.commit()
    db.close()


# --- happy path ---


@patch("app.main.process_job", new_callable=AsyncMock)
@patch("app.main.get_audio_duration", return_value=FAKE_DURATION)
def test_happy_path(mock_duration, mock_process):
    token = register_and_login()

    resp = client.post(
        "/jobs",
        files={"file": ("audio.mp3", FAKE_AUDIO, "audio/mpeg")},
        headers=auth_headers(token),
    )
    assert resp.status_code == 202
    job_id = resp.json()["id"]
    assert resp.json()["status"] == "pending"

    set_job_done(job_id)

    resp = client.get(f"/jobs/{job_id}", headers=auth_headers(token))
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "done"
    assert data["transcript"] == "hello world"
    assert data["report"]["sentiment"] == "neutral"


# --- invalid json from llm ---


def test_invalid_json_from_llm():
    import asyncio
    from app.providers import openrouter_llm_provider

    bad_body = json.dumps(
        {"choices": [{"message": {"content": "not valid json {{"}}]}
    ).encode()

    with patch("app.providers._request_with_retry", new_callable=AsyncMock) as mock_req:
        mock_req.return_value = (200, bad_body)
        provider = openrouter_llm_provider()
        with pytest.raises(ValueError, match="invalid json from llm"):
            asyncio.run(provider.generate_report("some transcript"))


# --- transcription 500 error ---


def test_transcription_network_error():
    import asyncio
    from app.providers import groq_whisper_provider

    with patch("app.providers._request_with_retry", new_callable=AsyncMock) as mock_req:
        mock_req.return_value = (500, b"internal server error")
        provider = groq_whisper_provider()
        with pytest.raises(ValueError, match="groq returned 500"):
            asyncio.run(provider.transcribe(b"audio bytes", "test.mp3"))


# --- missing / unreadable audio file ---


@patch(
    "app.main.get_audio_duration",
    side_effect=ValueError("ffprobe failed to analyze the audio file — make sure the format is valid"),
)
def test_unreadable_audio_file(mock_duration):
    token = register_and_login()

    resp = client.post(
        "/jobs",
        files={"file": ("broken.mp3", b"not audio at all", "audio/mpeg")},
        headers=auth_headers(token),
    )
    assert resp.status_code == 422
    assert "ffprobe" in resp.json()["detail"]


# --- limit exceeded ---


@patch("app.main.process_job", new_callable=AsyncMock)
@patch("app.main.get_audio_duration")
def test_limit_exceeded(mock_duration, mock_process):
    token = register_and_login()

    # upload 29 minutes (1740s) — should succeed
    mock_duration.return_value = 1740.0
    resp = client.post(
        "/jobs",
        files={"file": ("long.mp3", FAKE_AUDIO, "audio/mpeg")},
        headers=auth_headers(token),
    )
    assert resp.status_code == 202

    # try to upload 2 more minutes (1740 + 120 = 1860 > 1800) — should fail
    mock_duration.return_value = 120.0
    resp = client.post(
        "/jobs",
        files={"file": ("extra.mp3", FAKE_AUDIO, "audio/mpeg")},
        headers=auth_headers(token),
    )
    assert resp.status_code == 429
    assert "limit exceeded" in resp.json()["detail"]


# --- user isolation ---


@patch("app.main.process_job", new_callable=AsyncMock)
@patch("app.main.get_audio_duration", return_value=FAKE_DURATION)
def test_user_isolation(mock_duration, mock_process):
    token_a = register_and_login("a@example.com", "password_a")
    token_b = register_and_login("b@example.com", "password_b")

    # user a creates a job
    resp = client.post(
        "/jobs",
        files={"file": ("a.mp3", FAKE_AUDIO, "audio/mpeg")},
        headers=auth_headers(token_a),
    )
    assert resp.status_code == 202
    job_id = resp.json()["id"]

    # user b cannot access user a's job
    resp = client.get(f"/jobs/{job_id}", headers=auth_headers(token_b))
    assert resp.status_code == 404

    # user a can still access it
    resp = client.get(f"/jobs/{job_id}", headers=auth_headers(token_a))
    assert resp.status_code == 200


# --- report structure ---


@patch("app.main.process_job", new_callable=AsyncMock)
@patch("app.main.get_audio_duration", return_value=FAKE_DURATION)
def test_report_structure(mock_duration, mock_process):
    token = register_and_login()

    resp = client.post(
        "/jobs",
        files={"file": ("meeting.mp3", FAKE_AUDIO, "audio/mpeg")},
        headers=auth_headers(token),
    )
    job_id = resp.json()["id"]

    report = {
        "summary": "a productive meeting about q2 targets",
        "key_points": ["revenue target raised by 15%", "new feature launch in july"],
        "topics": ["revenue", "product roadmap"],
        "sentiment": "positive",
    }
    set_job_done(job_id, transcript="we discussed q2 revenue targets today", report=report)

    resp = client.get(f"/jobs/{job_id}", headers=auth_headers(token))
    assert resp.status_code == 200

    r = resp.json()["report"]
    assert isinstance(r["summary"], str)
    assert isinstance(r["key_points"], list)
    assert len(r["key_points"]) > 0
    assert isinstance(r["topics"], list)
    assert r["sentiment"] in ("positive", "neutral", "negative")
