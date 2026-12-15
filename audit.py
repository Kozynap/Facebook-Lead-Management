"""Builds Google Sheet rows for every data change and queues them in the outbox.

Change Log rows are appended; a Leads row replaces that lead's old row.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import db

logger = logging.getLogger(__name__)

CHANGE_LOG_TAB = "Change Log"
LEADS_TAB = "Leads"
CHANGE_LOG_HEADERS = [
    "Event ID", "Time (UTC)", "Time (IST)", "User", "IP address", "Action",
    "Lead ID", "Lead name", "Field", "Old value", "New value", "Details",
]
WORK_FIELDS = [
    ("status", "Status"), ("remarks", "Remarks"), ("attempts", "Attempts"),
    ("home_visit_date", "Home visit date"), ("sales_person", "Called by"),
    ("sales_value", "Sales value"), ("model_name", "Model name"),
]
LEADS_TAB_COLUMNS = (
    [("id", "Lead ID"), ("full_name", "Full name"), ("phone", "Phone")]
    + WORK_FIELDS
    + [("status_updated_at", "Status updated at"), ("created_time", "Created"),
       ("campaign_name", "Campaign"), ("ad_name", "Ad name"),
       ("email", "Email"), ("street_address", "Street address")]
)
TAB_HEADERS: Dict[str, List[str]] = {
    CHANGE_LOG_TAB: CHANGE_LOG_HEADERS,
    LEADS_TAB: [label for _, label in LEADS_TAB_COLUMNS],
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


def lead_row(record: dict) -> List[str]:
    values = {"status": db.DEFAULT_STATUS, "attempts": 0, **record}
    return [cell(values.get(name)) for name, _ in LEADS_TAB_COLUMNS]


def snapshot_table(records: Iterable[dict]) -> Dict[str, list]:
    return {"headers": TAB_HEADERS[LEADS_TAB], "rows": [lead_row(record) for record in records]}


def _enqueue_safely(entries: Sequence[Entry]) -> None:
    if not entries:
        return
    try:
        db.enqueue_sheet_rows(entries)
    except Exception:
        logger.exception("Could not queue %d Google Sheet log row(s); the change itself was saved", len(entries))


def _current_lead_entries(lead_id: str) -> List[Entry]:
    try:
        return [(LEADS_TAB, lead_row(row)) for row in db.get_leads_for_snapshot(lead_id)]
    except Exception:
        logger.exception("Could not read lead %s for the Leads tab; the nightly refresh will catch up", lead_id)
        return []


def record_lead_changes(actor: Actor, update: db.LeadUpdate) -> None:
    lead_id = update.lead["id"]
    entries = [
        (CHANGE_LOG_TAB, change_log_row(actor, "lead_edit", lead_id, update.lead_name,
                                         change.field, change.old, change.new))
        for change in update.changes
    ]
    if entries:
        entries.extend(_current_lead_entries(lead_id))
    _enqueue_safely(entries)


def record_campaign_area_change(actor: Actor, campaign: str, old_area: Optional[str], new_area: Optional[str]) -> None:
    if old_area == new_area:
        return
    row = change_log_row(actor, "campaign_area", field=campaign, old=old_area, new=new_area)
    _enqueue_safely([(CHANGE_LOG_TAB, row)])


def record_backup_read(actor: Actor, lead_count: int, purpose: str) -> None:
    row = change_log_row(actor, "backup_read", details=f"{lead_count} leads sent for the nightly {purpose}")
    _enqueue_safely([(CHANGE_LOG_TAB, row)])


def record_upload(actor: Actor, files: Iterable[UploadSummary], new_leads: Sequence[Tuple[dict, str]]) -> None:
    entries: List[Entry] = []
    for item in files:
        details = f"{item.filename}: {item.inserted} new, {item.updated} refreshed, {item.skipped_rows} skipped"
        entries.append((CHANGE_LOG_TAB, change_log_row(actor, "upload", details=details)))
    entries.extend((LEADS_TAB, lead_row(record)) for record, _ in new_leads)
    _enqueue_safely(entries)
