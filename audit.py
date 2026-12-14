"""Builds Google Sheet log rows for every data change and queues them in the outbox.

Rows are only ever appended; nothing here reads from or edits the sheet.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import db

logger = logging.getLogger(__name__)

CHANGE_LOG_TAB = "Change Log"
LEADS_BACKUP_TAB = "Leads Backup"
CHANGE_LOG_HEADERS = [
    "Event ID", "Time (UTC)", "Time (IST)", "User", "IP address", "Action",
    "Lead ID", "Lead name", "Field", "Old value", "New value", "Details",
]
WORK_FIELDS = [
    ("status", "Status"), ("remarks", "Remarks"), ("attempts", "Attempts"),
    ("home_visit_date", "Home visit date"), ("sales_person", "Called by"),
    ("sales_value", "Sales value"), ("model_name", "Model name"),
]
LEADS_BACKUP_HEADERS = (
    ["Event ID", "Recorded at (UTC)", "Source ZIP"] + list(db.LEAD_FIELDS) + [label for _, label in WORK_FIELDS]
)
TAB_HEADERS: Dict[str, List[str]] = {
    CHANGE_LOG_TAB: CHANGE_LOG_HEADERS,
    LEADS_BACKUP_TAB: LEADS_BACKUP_HEADERS,
}
INDIA_TIME = timezone(timedelta(hours=5, minutes=30))
Entry = Tuple[str, List[str]]


@dataclass(frozen=True)
class Actor:
    user: str
    ip: str


@dataclass(frozen=True)
class UploadSummary:
    filename: str
    inserted: int
    updated: int
    skipped_rows: int


MAX_CELL_CHARS = 45000


def cell(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)[:MAX_CELL_CHARS]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def change_log_row(actor: Actor, action: str, lead_id: str = "", lead_name: str = "", field: str = "",
                   old: object = None, new: object = None, details: str = "",
                   now: Optional[datetime] = None) -> List[str]:
    moment = now or _now()
    return [
        uuid.uuid4().hex,
        moment.strftime("%Y-%m-%d %H:%M:%S"),
        moment.astimezone(INDIA_TIME).strftime("%Y-%m-%d %H:%M:%S"),
        actor.user, actor.ip, action, lead_id, lead_name, field, cell(old), cell(new), details,
    ]


def leads_backup_row(record: dict, source_zip: str, event_id: Optional[str] = None,
                     recorded_at: Optional[datetime] = None) -> List[str]:
    moment = recorded_at or _now()
    work = {"status": db.DEFAULT_STATUS, "attempts": 0, **{k: record[k] for k, _ in WORK_FIELDS if k in record}}
    return (
        [event_id or uuid.uuid4().hex, moment.strftime("%Y-%m-%d %H:%M:%S"), source_zip]
        + [cell(record.get(name)) for name in db.LEAD_FIELDS]
        + [cell(work.get(name)) for name, _ in WORK_FIELDS]
    )


def _enqueue_safely(entries: Sequence[Entry]) -> None:
    if not entries:
        return
    try:
        db.enqueue_sheet_rows(entries)
    except Exception:
        logger.exception("Could not queue %d Google Sheet log row(s); the change itself was saved", len(entries))


def record_lead_changes(actor: Actor, update: db.LeadUpdate) -> None:
    lead_id = update.lead["id"]
    entries = [
        (CHANGE_LOG_TAB, change_log_row(actor, "lead_edit", lead_id, update.lead_name,
                                         change.field, change.old, change.new))
        for change in update.changes
    ]
    _enqueue_safely(entries)


def record_campaign_area_change(actor: Actor, campaign: str, old_area: Optional[str], new_area: Optional[str]) -> None:
    if old_area == new_area:
        return
    row = change_log_row(actor, "campaign_area", field=campaign, old=old_area, new=new_area)
    _enqueue_safely([(CHANGE_LOG_TAB, row)])


def record_upload(actor: Actor, files: Iterable[UploadSummary], new_leads: Sequence[Tuple[dict, str]]) -> None:
    entries: List[Entry] = []
    for item in files:
        details = f"{item.filename}: {item.inserted} new, {item.updated} refreshed, {item.skipped_rows} skipped"
        entries.append((CHANGE_LOG_TAB, change_log_row(actor, "upload", details=details)))
    entries.extend((LEADS_BACKUP_TAB, leads_backup_row(record, source_zip)) for record, source_zip in new_leads)
    _enqueue_safely(entries)
