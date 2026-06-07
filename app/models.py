from datetime import datetime

from sqlalchemy import Column, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import relationship

from app.database import base


class user(base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, index=True, nullable=False)
    hashed_password = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    jobs = relationship("job", back_populates="owner")


class job(base):
    __tablename__ = "jobs"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    status = Column(String, default="pending")  # pending | processing | done | failed
    filename = Column(String)
    duration_seconds = Column(Float, default=0.0)
    transcript = Column(Text)
    report = Column(Text)  # stored as json string
    error = Column(Text)
    created_at = Column(DateTime, default=datetime.utcnow)

    owner = relationship("user", back_populates="jobs")
