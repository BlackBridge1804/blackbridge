"""
"I mailed it" dates and automatic follow-up reminders for dispute letters.

What this adds:
  * The client (or the client's staff) records the date a letter was mailed, and
    optionally the certified-mail tracking number. The 30 / 45 day clocks count
    from that date, not from the day the letter was generated.
  * A reminder job emails the client about each letter still waiting for an outcome:
    about day 25 ("reply due soon"), day 31 ("30 days have passed"), day 46
    ("no answer after 45 days"). It also nudges once when letters were generated a
    week ago but were never marked as mailed.
  * Each reminder is sent at most once per letter. Nothing is ever sent unless email is
    set up (see mailer.py). The job only emails; it never records an outcome, never
    mails a letter, and never touches money.

Tables have NO foreign keys on purpose (same reason as letter_responses.py: creating a
table with foreign keys can hang a deploy). Ownership is checked in code.

Draft for attorney review. Not legal advice.
"""
import logging
import re
import threading
import time
import uuid
from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import Column, Date, DateTime, String, UniqueConstraint
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import mailer, models
from ..auth import get_current_principal
from ..config import settings
from ..database import Base, SessionLocal, engine, get_db
from ..models import UserRole
from .letter_responses import _is_staff, _load_letter
from .. import notices

log = logging.getLogger("blackbridge.reminders")

# (kind, days after the mailing date). Order matters: the latest one reached is the one sent.
THRESHOLDS = [("soon", 25), ("due", 31), ("overdue", 46)]
UNMAILED_AFTER_DAYS = 7      # generated this long ago and still not marked as mailed
STOP_AFTER_DAYS = 120        # never remind about letters this old
MAX_SENDS_PER_RUN = 200
SEND_HOURS_UTC = range(14, 23)   # about 9am to 6pm Eastern


def _uuid() -> str:
    return str(uuid.uuid4())


class LetterMailing(Base):
    __tablename__ = "letter_mailings"

    id = Column(String, primary_key=True, default=_uuid)
    organization_id = Column(String, nullable=False, index=True)
    client_id = Column(String, nullable=False, index=True)
    report_id = Column(String, nullable=False, index=True)
    letter_id = Column(String, nullable=False, unique=True, index=True)
    mailed_on = Column(Date, nullable=False)
    tracking_number = Column(String, nullable=True)
    recorded_by = Column(String, nullable=False)  # "client" or "staff"
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class LetterReminder(Base):
    __tablename__ = "letter_reminders"
    __table_args__ = (UniqueConstraint("letter_id", "kind", name="uq_letter_reminder"),)

    id = Column(String, primary_key=True, default=_uuid)
    letter_id = Column(String, nullable=False, index=True)
    kind = Column(String, nullable=False)  # soon | due | overdue | unmailed
    sent_at = Column(DateTime, default=datetime.utcnow, nullable=False)


Base.metadata.create_all(bind=engine, tables=[LetterMailing.__table__, LetterReminder.__table__])

router = APIRouter(prefix="/letter-mailings", tags=["letter mailings"])


# ---------- recording the mailing date ----------

class MailedIn(BaseModel):
    mailed_on: date
    tracking_number: Optional[str] = None


_TRACK_RE = re.compile(r"^[A-Za-z0-9 \-]{0,40}$")


def _out(m: LetterMailing) -> dict:
    return {"letter_id": m.letter_id, "mailed_on": m.mailed_on.isoformat(),
            "tracking_number": m.tracking_number, "recorded_by": m.recorded_by}


@router.post("/letters/{letter_id}")
def record_mailing(letter_id: str, payload: MailedIn, db: Session = Depends(get_db),
                   principal=Depends(get_current_principal)):
    letter, report = _load_letter(db, letter_id, principal)
    if str(letter.id).startswith("secondary-"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "This kind of letter is not tracked here.")
    latest = datetime.utcnow().date() + timedelta(days=1)   # slack for time zones
    if payload.mailed_on > latest:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The mailing date cannot be in the future.")
    earliest = (letter.generated_at or datetime.utcnow()).date() - timedelta(days=1)
    if payload.mailed_on < earliest:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The mailing date cannot be before the letter was created.")
    track = (payload.tracking_number or "").strip()
    if not _TRACK_RE.match(track):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The tracking number can only use letters, numbers, spaces and dashes (40 characters at most).")
    m = db.query(LetterMailing).filter(LetterMailing.letter_id == letter.id).first()
    if m is None:
        m = LetterMailing(organization_id=report.organization_id, client_id=report.client_id,
                          report_id=report.id, letter_id=letter.id, recorded_by="staff" if _is_staff(principal) else "client",
                          mailed_on=payload.mailed_on, tracking_number=track or None)
        db.add(m)
    else:
        m.mailed_on = payload.mailed_on
        m.tracking_number = track or None
        m.recorded_by = "staff" if _is_staff(principal) else "client"
        # A changed date restarts the schedule.
        db.query(LetterReminder).filter(LetterReminder.letter_id == letter.id).delete(synchronize_session=False)
    db.commit()
    return _out(m)


@router.delete("/letters/{letter_id}", status_code=status.HTTP_204_NO_CONTENT)
def clear_mailing(letter_id: str, db: Session = Depends(get_db), principal=Depends(get_current_principal)):
    letter, _ = _load_letter(db, letter_id, principal)
    db.query(LetterMailing).filter(LetterMailing.letter_id == letter.id).delete(synchronize_session=False)
    db.query(LetterReminder).filter(LetterReminder.letter_id == letter.id).delete(synchronize_session=False)
    db.commit()


@router.get("/report/{report_id}")
def report_mailings(report_id: str, db: Session = Depends(get_db), principal=Depends(get_current_principal)):
    """Every mailing record on one report, keyed by letter id."""
    from ..deps import assert_same_org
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
    rows = db.query(LetterMailing).filter(LetterMailing.report_id == report.id).all()
    return {m.letter_id: _out(m) for m in rows}


# ---------- reminders ----------

def days_since(d: date, today: date) -> int:
    return (today - d).days


def kinds_reached(days: int) -> list:
    return [k for k, t in THRESHOLDS if days >= t]


_SUBJECTS = {
    "soon": "Your dispute reply is due soon",
    "due": "30 days have passed since you mailed your dispute",
    "overdue": "No reply after 45 days? Here is what to do",
    "unmailed": "Your dispute letters are ready to mail",
}


def _line(letter, mailing) -> str:
    what = f"{letter.recipient} ({letter.letter_type})"
    if mailing is not None:
        extra = f", mailed {mailing.mailed_on.strftime('%b %d, %Y')}"
        if mailing.tracking_number:
            extra += f", tracking {mailing.tracking_number}"
        return f"  - {what}{extra}"
    return f"  - {what}"


def _body(kind: str, lines: list) -> str:
    items = "\n".join(lines)
    login = notices._login_link()
    if kind == "soon":
        return (f"These dispute letters are coming up on the 30-day mark:\n{items}\n\n"
                "A bureau normally has about 30 days after it receives your letter to answer. "
                f"Watch your mail and your online accounts, and log in at {login} when something arrives. "
                "Add a photo or PDF of the reply under the letter and record what it says.")
    if kind == "due":
        return (f"It has now been 30 days since you mailed these letters:\n{items}\n\n"
                "If you have an answer, log in at " + login + ", add it under the letter and record the outcome. "
                "If nothing has come yet, check your mail and your online account at each bureau. "
                "Replies can take a little longer when extra documents were sent.")
    if kind == "overdue":
        return (f"It has been more than 45 days since you mailed these letters:\n{items}\n\n"
                f"If you still have no answer, log in at {login} and record \"No response\" under each letter. "
                "The app will then show you the next step. Please keep your certified mail receipts.")
    return (f"You have dispute letters that were created but are not marked as mailed yet:\n{items}\n\n"
            f"Once you mail them, log in at {login} and enter the mailing date under each letter. "
            "The app uses that date to count the 30 days and to remind you when an answer is due.")


def _send_group(db: Session, client: models.Client, kind: str, lines: list) -> bool:
    """One email to one client. Returns True only if the provider accepted it."""
    try:
        org = db.query(models.Organization).filter(models.Organization.id == client.organization_id).first()
        if org is None:
            return False
        name, foot = notices._footer(db, org)
        who = (client.full_name or "").split(" ")[0] or "there"
        text = f"Hello {who},\n\n{_body(kind, lines)}{foot}\n\n{name}"
        return mailer.send_mail_now(client.email, _SUBJECTS[kind], text, from_name=name)
    except Exception as exc:  # never let one client stop the run
        log.warning("reminder email failed: %s", type(exc).__name__)
        return False


def _candidates(db: Session, now: datetime):
    """All letters that might need a reminder: (letter, report, client, mailing_or_None)."""
    today = now.date()
    q = (
        db.query(models.DisputeLetter, models.Report, models.Client)
        .join(models.Violation, models.DisputeLetter.violation_id == models.Violation.id)
        .join(models.Tradeline, models.Violation.tradeline_id == models.Tradeline.id)
        .join(models.Report, models.Tradeline.report_id == models.Report.id)
        .join(models.Client, models.Report.client_id == models.Client.id)
        .filter(models.DisputeLetter.outcome_status.is_(None))
        .filter(models.Report.is_paid.is_(True))
        .filter(~models.Client.email.like("%@removed.invalid"))
        .filter(models.DisputeLetter.generated_at >= now - timedelta(days=STOP_AFTER_DAYS + 60))
    )
    rows = q.all()
    ids = [l.id for l, _, _ in rows]
    mailings = {}
    sent = {}
    if ids:
        for m in db.query(LetterMailing).filter(LetterMailing.letter_id.in_(ids)).all():
            mailings[m.letter_id] = m
        for r in db.query(LetterReminder).filter(LetterReminder.letter_id.in_(ids)).all():
            sent.setdefault(r.letter_id, set()).add(r.kind)
    return rows, mailings, sent, today


def plan_reminders(db: Session, now: Optional[datetime] = None) -> dict:
    """Works out who would be emailed, without sending anything.
    Returns {(client_id, kind): {"client": Client, "items": [(letter, mailing, [kinds to record])]}}."""
    now = now or datetime.utcnow()
    rows, mailings, sent, today = _candidates(db, now)
    groups: dict = {}
    for letter, report, client in rows:
        done = sent.get(letter.id, set())
        m = mailings.get(letter.id)
        if m is not None:
            d = days_since(m.mailed_on, today)
            if d > STOP_AFTER_DAYS:
                continue
            reached = kinds_reached(d)
            if not reached:
                continue
            latest = reached[-1]
            if latest in done:
                continue
            record = reached  # earlier ones are marked as sent too, so they never fire late
        else:
            gen = (letter.generated_at or now).date()
            if days_since(gen, today) < UNMAILED_AFTER_DAYS or days_since(gen, today) > STOP_AFTER_DAYS:
                continue
            if "unmailed" in done:
                continue
            latest, record = "unmailed", ["unmailed"]
        g = groups.setdefault((client.id, latest), {"client": client, "items": []})
        g["items"].append((letter, m, record))
    return groups


def in_send_window(now: datetime) -> bool:
    return now.hour in SEND_HOURS_UTC


def run_reminders(db: Session, now: Optional[datetime] = None, dry_run: bool = False) -> dict:
    """Sends the reminder emails that are due. Safe to run any number of times."""
    now = now or datetime.utcnow()
    result = {"mail_enabled": mailer.mail_enabled(), "dry_run": dry_run, "clients": 0, "letters": 0,
              "sent": 0, "failed": 0}
    groups = plan_reminders(db, now)
    result["clients"] = len({cid for cid, _ in groups})
    result["letters"] = sum(len(g["items"]) for g in groups.values())
    if dry_run or not result["mail_enabled"]:
        return result
    sends = 0
    for (client_id, kind), g in groups.items():
        if sends >= MAX_SENDS_PER_RUN:
            break
        # Claim the reminders first (unique constraint), so two copies of the job can never both send.
        claimed = []
        try:
            for letter, m, record in g["items"]:
                for k in record:
                    db.add(LetterReminder(letter_id=letter.id, kind=k))
                    claimed.append((letter.id, k))
            db.commit()
        except IntegrityError:
            db.rollback()
            continue
        lines = [_line(letter, m) for letter, m, _ in g["items"]]
        if _send_group(db, g["client"], kind, lines):
            result["sent"] += 1
            sends += 1
        else:
            result["failed"] += 1
            for lid, k in claimed:   # let the next run try again
                db.query(LetterReminder).filter(LetterReminder.letter_id == lid, LetterReminder.kind == k).delete(synchronize_session=False)
            db.commit()
    return result


@router.post("/run-reminders")
def run_reminders_now(dry_run: bool = Query(default=True), db: Session = Depends(get_db),
                      principal=Depends(get_current_principal)):
    """Platform admin only. By default it only reports what WOULD be sent."""
    if not (_is_staff(principal) and principal.role == UserRole.platform_admin):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Platform admin only")
    return run_reminders(db, dry_run=dry_run)


# ---------- the background loop ----------

_started = False


def _loop():
    time.sleep(300)  # let the app settle after a deploy
    while True:
        try:
            now = datetime.utcnow()
            if settings.reminders_enabled and mailer.mail_enabled() and in_send_window(now):
                db = SessionLocal()
                try:
                    r = run_reminders(db, now)
                    if r["sent"] or r["failed"]:
                        log.info("reminders: %s", r)
                finally:
                    db.close()
        except Exception as exc:
            log.warning("reminder run failed: %s", type(exc).__name__)
        time.sleep(3600)


def start_scheduler() -> None:
    global _started
    if _started:
        return
    _started = True
    threading.Thread(target=_loop, name="reminders", daemon=True).start()
