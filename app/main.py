import json
import logging
import os
import subprocess
import tempfile
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, Depends, FastAPI, File, HTTPException, UploadFile, status
from pydantic import BaseModel, EmailStr
from rich.logging import RichHandler
from sqlalchemy.orm import Session

from app import models
from app.auth import create_access_token, get_current_user, hash_password, verify_password
from app.config import settings
from app.database import base, engine, get_db, session_local
from app.providers import groq_whisper_provider, openrouter_llm_provider

# --- logging ---
logging.basicConfig(
    level=logging.INFO,
    format="%(message)s",
    datefmt="[%X]",
    handlers=[RichHandler(rich_tracebacks=True, show_path=False)],
)
log = logging.getLogger("transcribify")


# --- app lifecycle ---


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("starting up — creating database tables...")
    base.metadata.create_all(bind=engine)
    log.info("transcribify is ready")
    yield
    log.info("shutting down")


app = FastAPI(title="transcribify", version="1.0.0", lifespan=lifespan)

# providers — swap by replacing these two lines
transcription = groq_whisper_provider()
llm = openrouter_llm_provider()


# --- request/response schemas ---


class register_request(BaseModel):
    email: EmailStr
    password: str


class login_request(BaseModel):
    email: EmailStr
    password: str


class token_response(BaseModel):
    access_token: str
    token_type: str = "bearer"


# --- helpers ---


def get_audio_duration(file_bytes: bytes, filename: str) -> float:
    """runs ffprobe on a temp file and returns duration in seconds"""
    suffix = os.path.splitext(filename)[-1] or ".audio"
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
        tmp.write(file_bytes)
        tmp_path = tmp.name

    try:
        result = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", tmp_path],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if result.returncode != 0:
            raise ValueError("ffprobe failed to analyze the audio file — make sure the format is valid")
        data = json.loads(result.stdout)
        return float(data["format"]["duration"])
    except (json.JSONDecodeError, KeyError) as exc:
        raise ValueError(f"could not parse ffprobe output: {exc}")
    finally:
        os.unlink(tmp_path)


def get_user_total_duration(db: Session, user_id: int) -> float:
    """sums duration of all non-failed jobs for a user"""
    rows = (
        db.query(models.job)
        .filter(
            models.job.user_id == user_id,
            models.job.status.in_(["pending", "processing", "done"]),
        )
        .all()
    )
    return sum(r.duration_seconds or 0.0 for r in rows)


async def process_job(job_id: int, audio_bytes: bytes, filename: str) -> None:
    """background task: transcribe audio then generate llm report"""
    db = session_local()
    job = None
    try:
        job = db.query(models.job).filter(models.job.id == job_id).first()
        if not job:
            return

        job.status = "processing"
        db.commit()
        log.info(f"[job {job_id}] transcribing '{filename}'...")

        try:
            transcript = await transcription.transcribe(audio_bytes, filename)
        except Exception as exc:
            log.error(f"[job {job_id}] transcription failed: {exc}")
            job.status = "failed"
            job.error = f"transcription error: {exc}"
            db.commit()
            return

        job.transcript = transcript
        db.commit()
        log.info(f"[job {job_id}] transcription done — generating report...")

        try:
            report = await llm.generate_report(transcript)
        except Exception as exc:
            log.error(f"[job {job_id}] report generation failed: {exc}")
            job.status = "failed"
            job.error = f"report error: {exc}"
            db.commit()
            return

        job.report = json.dumps(report, ensure_ascii=False)
        job.status = "done"
        db.commit()
        log.info(f"[job {job_id}] completed successfully")

    except Exception as exc:
        log.error(f"[job {job_id}] unexpected error: {exc}")
        if job:
            job.status = "failed"
            job.error = str(exc)
            db.commit()
    finally:
        db.close()


# --- routes ---


@app.post("/auth/register", status_code=status.HTTP_201_CREATED)
def register(req: register_request, db: Session = Depends(get_db)):
    if db.query(models.user).filter(models.user.email == req.email).first():
        raise HTTPException(status_code=400, detail="email already registered")
    if len(req.password) < 6:
        raise HTTPException(status_code=400, detail="password must be at least 6 characters")

    new_user = models.user(email=req.email, hashed_password=hash_password(req.password))
    db.add(new_user)
    db.commit()
    db.refresh(new_user)

    log.info(f"new user registered: {req.email}")
    return {"id": new_user.id, "email": new_user.email}


@app.post("/auth/login", response_model=token_response)
def login(req: login_request, db: Session = Depends(get_db)):
    found = db.query(models.user).filter(models.user.email == req.email).first()
    if not found or not verify_password(req.password, found.hashed_password):
        raise HTTPException(status_code=401, detail="invalid email or password")

    token = create_access_token({"sub": found.email})
    log.info(f"user logged in: {req.email}")
    return token_response(access_token=token)


@app.post("/jobs", status_code=status.HTTP_202_ACCEPTED)
async def create_job(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    current_user: models.user = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not file.filename:
        raise HTTPException(status_code=400, detail="no file provided")

    audio_bytes = await file.read()
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="uploaded file is empty")

    try:
        duration = get_audio_duration(audio_bytes, file.filename)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except FileNotFoundError:
        raise HTTPException(status_code=500, detail="ffprobe not installed on the server")
    except subprocess.TimeoutExpired:
        raise HTTPException(status_code=422, detail="audio analysis timed out")

    used = get_user_total_duration(db, current_user.id)
    remaining = settings.audio_limit_seconds - used
    if used + duration > settings.audio_limit_seconds:
        raise HTTPException(
            status_code=429,
            detail=(
                f"audio limit exceeded. you have {max(0, remaining):.0f}s "
                f"remaining out of {settings.audio_limit_seconds}s total"
            ),
        )

    new_job = models.job(
        user_id=current_user.id,
        filename=file.filename,
        duration_seconds=duration,
        status="pending",
    )
    db.add(new_job)
    db.commit()
    db.refresh(new_job)

    log.info(
        f"[user {current_user.id}] job {new_job.id} created: '{file.filename}' ({duration:.1f}s)"
    )
    background_tasks.add_task(process_job, new_job.id, audio_bytes, file.filename)

    return {
        "id": new_job.id,
        "status": new_job.status,
        "filename": new_job.filename,
        "duration_seconds": round(duration, 2),
    }


@app.get("/jobs/{job_id}")
def get_job(
    job_id: int,
    current_user: models.user = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    job = (
        db.query(models.job)
        .filter(models.job.id == job_id, models.job.user_id == current_user.id)
        .first()
    )
    if not job:
        raise HTTPException(status_code=404, detail="job not found")

    return {
        "id": job.id,
        "status": job.status,
        "filename": job.filename,
        "duration_seconds": job.duration_seconds,
        "transcript": job.transcript,
        "report": json.loads(job.report) if job.report else None,
        "error": job.error,
        "created_at": job.created_at.isoformat(),
    }


@app.get("/me/usage")
def get_usage(
    current_user: models.user = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    used = get_user_total_duration(db, current_user.id)
    limit = settings.audio_limit_seconds
    return {
        "used_seconds": round(used, 1),
        "limit_seconds": limit,
        "remaining_seconds": round(max(0.0, limit - used), 1),
        "used_minutes": round(used / 60, 2),
        "limit_minutes": round(limit / 60, 2),
    }
