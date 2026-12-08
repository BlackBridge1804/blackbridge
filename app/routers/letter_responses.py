"""
Replies to dispute letters: where the answer from the bureau or creditor lives.

What this adds:
  * Upload a reply (PDF, JPG or PNG) to a letter -- the client, or the staff of
    the client's organization.
  * See and download the replies that were uploaded.
  * "Read it for me": the AI SUGGESTS an outcome (deleted / updated / verified
    / unclear). It never saves anything. A person presses Save outcome.
  * A list of letters still waiting for an outcome after 30 / 45 days, for staff.
  * Staff can record an outcome for a client (done-for-you service).

Storage: the file bytes live in the database, in a table with NO foreign keys on
purpose (same reason as receipts.py: creating a table with foreign keys needs a
lock on organizations/clients and can hang a deploy). Ownership is checked in
code on every read and write. Removing a client deletes their replies
(see client_removal.py).

Draft for attorney review. Not legal advice.
"""
import re
import uuid
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile, status
from sqlalchemy import Column, DateTime, Integer, LargeBinary, String, Text
from sqlalchemy.orm import Session, deferred

from .. import models, schemas
from ..auth import get_current_principal
from ..config import settings
from ..database import Base, engine, get_db
from ..deps import assert_same_org
from ..models import UserRole
from ..reply_reader import ReplyReadError, read_reply

MAX_BYTES = 6 * 1024 * 1024
MAX_FILES_PER_LETTER = 8
DUE_DAYS = 30
OVERDUE_DAYS = 45
VALID_OUTCOMES = {"deleted", "updated", "verified", "no_response"}


def _uuid() -> str:
    return str(uuid.uuid4())


class LetterResponse(Base):
    __tablename__ = "letter_responses"

    id = Column(String, primary_key=True, default=_uuid)
    # No foreign keys on purpose: see the module note.
    organization_id = Column(String, nullable=False, index=True)
    client_id = Column(String, nullable=False, index=True)
    report_id = Column(String, nullable=False, index=True)
    letter_id = Column(String, nullable=False, index=True)
    uploaded_by = Column(String, nullable=False)  # "client" or "staff"
    note = Column(String, nullable=True)
    filename = Column(String, nullable=False)
    content_type = Column(String, nullable=False)
    size_bytes = Column(Integer, nullable=False)
    data = deferred(Column(LargeBinary, nullable=False))  # not loaded unless asked for
    suggested_outcome = Column(String, nullable=True)
    suggestion_reason = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


Base.metadata.create_all(bind=engine, tables=[LetterResponse.__table__])

router = APIRouter(prefix="/letter-responses", tags=["letter responses"])


# ---------- helpers ----------

def _sniff(data: bytes) -> Optional[str]:
    """The file's real type from its first bytes; the browser's label is not trusted."""
    if data[:5] == b"%PDF-":
        return "application/pdf"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    return None


def _clean_name(name: Optional[str], content_type: str) -> str:
    base = (name or "").replace("\\", "/").split("/")[-1]
    base = re.sub(r"[^\w.\- ()]", "_", base).strip(" .")[:100]
    ext = {"application/pdf": ".pdf", "image/jpeg": ".jpg", "image/png": ".png"}[content_type]
    if not base:
        base = "reply"
    if not base.lower().endswith(ext) and not (ext == ".jpg" and base.lower().endswith(".jpeg")):
        base += ext
    return base


def _is_staff(principal) -> bool:
    return isinstance(principal, models.User)


def _load_letter(db: Session, letter_id: str, principal):
    """Returns (letter, report). Raises 404 unless this person may use the letter."""
    row = (
        db.query(models.DisputeLetter, models.Report)
        .join(models.Violation, models.DisputeLetter.violation_id == models.Violation.id)
        .join(models.Tradeline, models.Violation.tradeline_id == models.Tradeline.id)
        .join(models.Report, models.Tradeline.report_id == models.Report.id)
        .filter(models.DisputeLetter.id == letter_id)
        .first()
    )
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Letter not found")
    letter, report = row
    if _is_staff(principal):
        assert_same_org(principal, report.organization_id)
    elif isinstance(principal, models.Client):
        if report.client_id != principal.id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Letter not found")
    else:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not allowed")
    return letter, report


def _meta(r: LetterResponse) -> dict:
    return {
        "id": r.id,
        "letter_id": r.letter_id,
        "filename": r.filename,
        "content_type": r.content_type,
        "size_bytes": r.size_bytes,
        "uploaded_by": r.uploaded_by,
        "note": r.note,
        "created_at": r.created_at.isoformat() + "Z" if r.created_at else None,
        "suggested_outcome": r.suggested_outcome,
        "suggestion_reason": r.suggestion_reason,
    }


def _load_response(db: Session, response_id: str, principal) -> LetterResponse:
    r = db.query(LetterResponse).filter(LetterResponse.id == response_id).first()
    if r is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Reply not found")
    if _is_staff(principal):
        assert_same_org(principal, r.organization_id)
    elif isinstance(principal, models.Client):
        if r.client_id != principal.id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Reply not found")
    else:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not allowed")
    return r


def days_waiting(generated_at: Optional[datetime], now: Optional[datetime] = None) -> int:
    if not generated_at:
        return 0
    return max(0, ((now or datetime.utcnow()) - generated_at).days)


def due_level(days: int) -> Optional[str]:
    if days >= OVERDUE_DAYS:
        return "overdue"
    if days >= DUE_DAYS:
        return "due"
    return None


# ---------- upload / list / download / delete ----------

@router.post("/letters/{letter_id}", status_code=status.HTTP_201_CREATED)
async def upload_reply(
    letter_id: str,
    file: UploadFile = File(...),
    note: Optional[str] = Form(default=None),
    db: Session = Depends(get_db),
    principal=Depends(get_current_principal),
):
    letter, report = _load_letter(db, letter_id, principal)
    data = await file.read(MAX_BYTES + 1)
    if not data:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "That file is empty.")
    if len(data) > MAX_BYTES:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "That file is too big. The limit is 6 MB. Try a smaller photo or a PDF.")
    content_type = _sniff(data)
    if content_type is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Only PDF, JPG or PNG files can be added. If it is an iPhone photo, change the camera format to Most Compatible, or take a screenshot of it.",
        )
    count = db.query(LetterResponse).filter(LetterResponse.letter_id == letter.id).count()
    if count >= MAX_FILES_PER_LETTER:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Up to {MAX_FILES_PER_LETTER} files can be added to one letter.")
    row = LetterResponse(
        organization_id=report.organization_id,
        client_id=report.client_id,
        report_id=report.id,
        letter_id=letter.id,
        uploaded_by="staff" if _is_staff(principal) else "client",
        note=(note or "").strip()[:300] or None,
        filename=_clean_name(file.filename, content_type),
        content_type=content_type,
        size_bytes=len(data),
        data=data,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return _meta(row)


@router.get("/letters/{letter_id}")
def list_replies(letter_id: str, db: Session = Depends(get_db), principal=Depends(get_current_principal)):
    letter, _ = _load_letter(db, letter_id, principal)
    rows = db.query(LetterResponse).filter(LetterResponse.letter_id == letter.id).order_by(LetterResponse.created_at).all()
    return [_meta(r) for r in rows]


@router.get("/report/{report_id}")
def list_report_replies(report_id: str, db: Session = Depends(get_db), principal=Depends(get_current_principal)):
    """Every reply on one report, grouped by letter id -- one call for the whole screen."""
    report = db.query(models.Report).filter(models.Report.id == report_id).first()
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Report not found")
    if _is_staff(principal):
        assert_same_org(principal, report.organization_id)
    elif isinstance(principal, models.Client):
        if report.client_id != principal.id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Report not found")
    else:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not allowed")
    rows = db.query(LetterResponse).filter(LetterResponse.report_id == report.id).order_by(LetterResponse.created_at).all()
    out: dict = {}
    for r in rows:
        out.setdefault(r.letter_id, []).append(_meta(r))
    return out


@router.get("/files/{response_id}")
def download_reply(response_id: str, db: Session = Depends(get_db), principal=Depends(get_current_principal)):
    r = _load_response(db, response_id, principal)
    return Response(
        content=r.data,
        media_type=r.content_type,
        headers={
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(r.filename),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


@router.delete("/files/{response_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_reply(response_id: str, db: Session = Depends(get_db), principal=Depends(get_current_principal)):
    r = _load_response(db, response_id, principal)
    db.delete(r)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------- "read it for me": a suggestion only ----------

@router.post("/files/{response_id}/suggest")
def suggest_outcome(response_id: str, db: Session = Depends(get_db), principal=Depends(get_current_principal)):
    r = _load_response(db, response_id, principal)
    try:
        result = read_reply(r.data, r.content_type, settings.anthropic_api_key, settings.reply_reader_model)
    except ReplyReadError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, str(exc))
    r.suggested_outcome = result["outcome"]
    r.suggestion_reason = result["reason"]
    db.commit()
    return {
        "id": r.id,
        "suggested_outcome": r.suggested_outcome,
        "suggestion_reason": r.suggestion_reason,
        "note": "This is only a suggestion. Look at the reply yourself, then choose and save the outcome.",
    }


# ---------- staff: record an outcome, and who is still waiting ----------

@router.post("/letters/{letter_id}/staff-outcome")
def staff_record_outcome(
    letter_id: str,
    payload: schemas.OutcomeIn,
    db: Session = Depends(get_db),
    principal=Depends(get_current_principal),
):
    if not _is_staff(principal):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Staff only")
    if payload.outcome_status not in VALID_OUTCOMES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"outcome_status must be one of {sorted(VALID_OUTCOMES)}")
    letter, _ = _load_letter(db, letter_id, principal)
    letter.outcome_status = payload.outcome_status
    letter.outcome_notes = payload.outcome_notes
    letter.outcome_reported_at = datetime.utcnow()
    db.commit()
    return {"id": letter.id, "outcome_status": letter.outcome_status}


@router.get("/due")
def letters_waiting(
    org_id: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
    principal=Depends(get_current_principal),
):
    """Letters with no outcome recorded yet that were created 30+ days ago. Staff only."""
    if not _is_staff(principal):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Staff only")
    if principal.role == UserRole.platform_admin:
        scope_org = org_id
    else:
        scope_org = principal.organization_id
    cutoff = datetime.utcnow() - timedelta(days=DUE_DAYS)
    q = (
        db.query(models.DisputeLetter, models.Report, models.Client)
        .join(models.Violation, models.DisputeLetter.violation_id == models.Violation.id)
        .join(models.Tradeline, models.Violation.tradeline_id == models.Tradeline.id)
        .join(models.Report, models.Tradeline.report_id == models.Report.id)
        .join(models.Client, models.Report.client_id == models.Client.id)
        .filter(models.DisputeLetter.outcome_status.is_(None))
        .filter(models.DisputeLetter.generated_at <= cutoff)
        .filter(~models.Client.email.like("%@removed.invalid"))
    )
    if scope_org:
        q = q.filter(models.Report.organization_id == scope_org)
    rows = q.order_by(models.DisputeLetter.generated_at).limit(200).all()
    ids = [l.id for l, _, _ in rows]
    counts: dict = {}
    if ids:
        for (lid,) in db.query(LetterResponse.letter_id).filter(LetterResponse.letter_id.in_(ids)).all():
            counts[lid] = counts.get(lid, 0) + 1
    now = datetime.utcnow()
    mailed = {}
    if ids:
        from .letter_mailings import LetterMailing  # lazy: that module imports this one
        for m in db.query(LetterMailing).filter(LetterMailing.letter_id.in_(ids)).all():
            mailed[m.letter_id] = m
    out = []
    for letter, report, client in rows:
        m = mailed.get(letter.id)
        # The clock runs from the day it was mailed, when the client told us that date.
        d = days_waiting(datetime(m.mailed_on.year, m.mailed_on.month, m.mailed_on.day), now) if m else days_waiting(letter.generated_at, now)
        if d < DUE_DAYS:
            continue
        out.append(
            {
                "letter_id": letter.id,
                "report_id": report.id,
                "client_id": client.id,
                "client_name": client.full_name or client.email,
                "letter_type": letter.letter_type,
                "recipient": letter.recipient,
                "days_waiting": d,
                "level": due_level(d),
                "replies": counts.get(letter.id, 0),
                "mailed_on": m.mailed_on.isoformat() if m else None,
            }
        )
    return out
