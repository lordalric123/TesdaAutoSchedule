"""TESDA Southern Leyte Competency Assessment Scheduler."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import uuid
import zipfile
from datetime import date, datetime
from io import BytesIO
from pathlib import Path
from urllib.parse import quote

from flask import Flask, jsonify, request, send_file, send_from_directory
from werkzeug.utils import secure_filename

from date_rules import calculate_derived_dates, parse_iso_date
from excel_loader import ExcelRegistry
from monitoring_export import (
    build_assessor_history_workbook,
    build_monitoring_workbook,
    build_monitoring_workbook_range,
)
from storage import JsonStore, storage_mode, push_dir as push_files_to_db, sync_on_startup as sync_files_on_startup, refresh_files_if_changed

ROOT = Path(__file__).resolve().parent
# The bundled/default Excel files shipped with the code — used only to seed a fresh
# persistent data directory the first time the app runs there. Never written to.
SEED_EXCEL_DIR = ROOT / "data" / "excel"

# All writable app state (assessments, settings, uploaded Excel files, task checkmarks)
# lives under DATA_DIR.
# Prefer an existing non-empty saved dataset so app restarts don't silently reset user
# records. If APP_DATA_DIR is explicitly set, it wins. Otherwise, we choose the
# project data folder if it already contains records; otherwise we fall back to a
# user-level persistent directory. This avoids wiping valid data when switching
# versions or moving the project.
PROJECT_DATA_DIR = ROOT / "data"
LEGACY_PERSISTENT_DIR = Path.home() / ".tesda_auto_schedule_data"

def resolve_data_dir() -> Path:
    env_path = os.environ.get("APP_DATA_DIR")
    if env_path:
        return Path(env_path).resolve()

    # Keep the repo data folder as the primary/default source of truth. This matches
    # the requirement that the GitHub repository be authoritative, while Render can be
    # a secondary/public deployment only.
    if PROJECT_DATA_DIR.exists():
        return PROJECT_DATA_DIR.resolve()

    return LEGACY_PERSISTENT_DIR.resolve()


DATA_DIR = resolve_data_dir()
EXCEL_DIR = DATA_DIR / "excel"
STATIC_DIR = ROOT / "static"

DEFAULT_CENTERS = EXCEL_DIR / "assessment_centers.xlsx"
DEFAULT_PROVINCE_ASSESSORS = EXCEL_DIR / "competency_assessors.xlsx"
DEFAULT_REGION_ASSESSORS = EXCEL_DIR / "region_assessors.xlsx"
DEFAULT_ASSESSORS = DEFAULT_PROVINCE_ASSESSORS
DEFAULT_HOME_PROVINCE = "Southern Leyte"


def seed_excel_dir() -> None:
    """Copy the bundled default Excel files into EXCEL_DIR if it's empty.

    Only relevant the first time the app boots against a fresh, empty persistent
    volume (APP_DATA_DIR pointed somewhere new). Never overwrites files that are
    already there (e.g. ones a user has already uploaded).
    """
    if EXCEL_DIR.resolve() == SEED_EXCEL_DIR.resolve():
        return
    if not SEED_EXCEL_DIR.exists():
        return
    EXCEL_DIR.mkdir(parents=True, exist_ok=True)
    for seed_file in SEED_EXCEL_DIR.glob("*.xlsx"):
        dest = EXCEL_DIR / seed_file.name
        if not dest.exists():
            shutil.copy2(seed_file, dest)


seed_excel_dir()
try:
    sync_files_on_startup(DATA_DIR, ["excel", "branding"])
except Exception as _exc:  # database unreachable: fall back to whatever is on disk
    print(f"File sync from database failed: {_exc}")


DEFAULT_THEME = {
    "preset": "default",
    "primary": "#0f766e",
    "secondary": "#5eead4",
    "background": "#071018",
    "text": "#e8f4f2",
    "highlight": "#e8c36a",
}

THEME_PRESETS = {
    "default": dict(DEFAULT_THEME),
    "dark": {
        "preset": "dark",
        "primary": "#22d3ee",
        "secondary": "#67e8f9",
        "background": "#020617",
        "text": "#f8fafc",
        "highlight": "#fbbf24",
    },
    "light": {
        "preset": "light",
        "primary": "#0f766e",
        "secondary": "#0d9488",
        "background": "#f4f7f8",
        "text": "#12303a",
        "highlight": "#b45309",
    },
}

DEFAULT_BRANDING = {
    "initials": "TL",
    "kicker": "TESDA Region VIII",
    "title": "Southern Leyte",
    "sub": "Competency Assessment Control",
    "logo_filename": "",
    "logo_version": "",
}
BRANDING_DIR_NAME = "branding"
LOGO_ALLOWED_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".svg"}
LOGO_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".svg": "image/svg+xml",
}
LOGO_MAX_BYTES = 3 * 1024 * 1024

app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="/static")
registry = ExcelRegistry()
settings_store = JsonStore(
    DATA_DIR / "settings.json",
    {
        "centers_path": str(DEFAULT_CENTERS),
        "province_assessors_path": str(DEFAULT_PROVINCE_ASSESSORS),
        "region_assessors_path": str(DEFAULT_REGION_ASSESSORS),
        "assessors_path": str(DEFAULT_PROVINCE_ASSESSORS),
        "home_province": DEFAULT_HOME_PROVINCE,
        "theme": dict(DEFAULT_THEME),
        "branding": dict(DEFAULT_BRANDING),
    },
)
BRANDING_DIR = DATA_DIR / BRANDING_DIR_NAME
assessments_store = JsonStore(DATA_DIR / "assessments.json", [])
representatives_store = JsonStore(DATA_DIR / "representatives.json", [])
task_status_store = JsonStore(DATA_DIR / "task_status.json", {})


def task_id(assessment_id: str, kind: str, event_date: str) -> str:
    return f"{assessment_id}::{kind}::{event_date}"


def today() -> date:
    return date.today()


def normalize_settings(raw: dict | None = None) -> dict:
    settings = dict(raw or settings_store.read())
    if not settings.get("province_assessors_path"):
        settings["province_assessors_path"] = settings.get("assessors_path") or str(DEFAULT_PROVINCE_ASSESSORS)
    settings.setdefault("region_assessors_path", str(DEFAULT_REGION_ASSESSORS))
    # Settings are shared between devices through the database, so a stored path like
    # C:\Users\...\assessment_centers.xlsx written by your computer means nothing on Render.
    # Always resolve by file name inside this device's own excel folder.
    for key, default in (
        ("centers_path", DEFAULT_CENTERS),
        ("province_assessors_path", DEFAULT_PROVINCE_ASSESSORS),
        ("region_assessors_path", DEFAULT_REGION_ASSESSORS),
    ):
        stored = str(settings.get(key) or "")
        name = stored.replace("\\", "/").rsplit("/", 1)[-1]
        settings[key] = str(EXCEL_DIR / name) if name else str(default)
    settings["assessors_path"] = settings["province_assessors_path"]
    settings.setdefault("home_province", DEFAULT_HOME_PROVINCE)
    if settings.get("date_format") not in {"long", "numeric"}:
        settings["date_format"] = "long"  # "long" = December 17, 2026 · "numeric" = 12/17/2026
    theme = dict(DEFAULT_THEME)
    theme.update(settings.get("theme") or {})
    settings["theme"] = theme
    branding = dict(DEFAULT_BRANDING)
    branding.update(settings.get("branding") or {})
    settings["branding"] = branding
    return settings


def load_registry() -> None:
    settings = normalize_settings()
    settings_store.write(settings)
    registry.load(
        settings["centers_path"],
        settings["province_assessors_path"],
        settings.get("region_assessors_path"),
        settings.get("home_province") or DEFAULT_HOME_PROVINCE,
    )


def unique_dates(pairs: list[dict], key: str = "date") -> list[str]:
    seen: list[str] = []
    for pair in pairs:
        value = pair[key]
        if value not in seen:
            seen.append(value)
    return seen


def format_range(start: str, end: str) -> str:
    start_d = parse_iso_date(start)
    end_d = parse_iso_date(end)
    if start == end:
        return start_d.strftime("%B %d, %Y")
    if start_d.year == end_d.year and start_d.month == end_d.month:
        return f"{start_d.strftime('%B')} {start_d.day}–{end_d.day}, {start_d.year}"
    if start_d.year == end_d.year:
        return f"{start_d.strftime('%B %d')}–{end_d.strftime('%B %d, %Y')}"
    return f"{start_d.strftime('%B %d, %Y')}–{end_d.strftime('%B %d, %Y')}"


def numeric_date(value) -> str:
    d = parse_iso_date(value) if isinstance(value, str) else value
    return f"{d.month:02d}/{d.day:02d}/{d.year}"


def format_range_numeric(start: str, end: str) -> str:
    return numeric_date(start) if start == end else f"{numeric_date(start)} – {numeric_date(end)}"


def format_multi_numeric(dates: list[str]) -> str:
    return ", ".join(numeric_date(d) for d in dates)


def format_multi_dates(dates: list[str]) -> str:
    """Label for a non-continuous ('multiple') schedule, e.g. Oct 28, 30, 31, 2026."""
    parsed = [parse_iso_date(d) for d in dates]
    if not parsed:
        return ""
    if len(parsed) == 1:
        return parsed[0].strftime("%B %d, %Y")
    same_month_year = all(d.year == parsed[0].year and d.month == parsed[0].month for d in parsed)
    if same_month_year:
        days = ", ".join(str(d.day) for d in parsed)
        return f"{parsed[0].strftime('%B')} {days}, {parsed[0].year}"
    return ", ".join(d.strftime("%b %d, %Y") for d in parsed)


def normalize_assessors(payload: dict, existing: dict | None = None) -> list[dict]:
    """Build the assessors list from a payload, tolerating the old single-assessor shape."""
    raw = payload.get("assessors")
    if not isinstance(raw, list) or not raw:
        legacy_name = (payload.get("assessor") or "").strip()
        if legacy_name:
            raw = [{"name": legacy_name, "assessor_type": payload.get("assessor_type") or "province"}]
        elif existing and existing.get("assessors"):
            raw = existing["assessors"]
        elif existing and existing.get("assessor"):
            raw = [{"name": existing["assessor"], "assessor_type": existing.get("assessor_type") or "province"}]
        else:
            raw = []

    assessors: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        name = (entry.get("name") or "").strip()
        assessor_type = entry.get("assessor_type") or "province"
        if assessor_type not in {"province", "region"}:
            raise ValueError("Assessor type must be province or region.")
        if not name:
            continue
        key = (name.casefold(), assessor_type)
        if key in seen:
            continue
        seen.add(key)
        assessors.append({"name": name, "assessor_type": assessor_type})
    return assessors


_TYPE_MAP_CACHE: dict = {"stamp": None, "map": {}}


def _current_type_map() -> dict[str, str]:
    """name -> 'province'/'region' using the Excel data as it stands now (province wins)."""
    stamp = registry.loaded_at
    if _TYPE_MAP_CACHE["stamp"] != stamp:
        mapping: dict[str, str] = {}
        for row in registry.assessor_rows:
            key = " ".join(row["name"].casefold().split())
            if row["source"] == "province":
                mapping[key] = "province"
            else:
                mapping.setdefault(key, "region")
        _TYPE_MAP_CACHE["stamp"] = stamp
        _TYPE_MAP_CACHE["map"] = mapping
    return _TYPE_MAP_CACHE["map"]


def _reclassify_assessors(assessors: list[dict]) -> list[dict]:
    """Assessments remember the type an assessor had when they were saved. Re-check each
    name against the current Excel data (PROVINCE column vs. home province) so old records
    never show a province-based assessor as region-based, or vice versa."""
    type_map = _current_type_map()
    result: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for entry in assessors:
        name = entry.get("name", "")
        current = type_map.get(" ".join(name.casefold().split()))
        assessor_type = current or entry.get("assessor_type") or "province"
        key = (" ".join(name.casefold().split()), assessor_type)
        if key in seen:
            continue
        seen.add(key)
        result.append({**entry, "assessor_type": assessor_type})
    return result


def decorate(assessment: dict) -> dict:
    item = dict(assessment)
    if not item.get("assessors"):
        item["assessors"] = [
            {
                "name": item.get("assessor", ""),
                "assessor_type": _assessor_type_value(item),
            }
        ]
    item["assessors"] = _reclassify_assessors(item["assessors"])
    item["assessor"] = item["assessors"][0]["name"]
    item["assessor_type"] = item["assessors"][0]["assessor_type"]
    item["assessor_type_label"] = "Region-Based" if item["assessor_type"] == "region" else "Province-Based"
    item["assessors_label"] = "; ".join(
        f"{a['name']} ({'Region-Based' if a['assessor_type'] == 'region' else 'Province-Based'})"
        for a in item["assessors"]
    )
    item.setdefault("remarks", "")
    item["date_label"] = (
        format_multi_dates(item.get("assessment_dates") or [])
        if item.get("duration_type") == "multiple"
        else format_range(item["start_date"], item["end_date"])
    )
    item["date_label_numeric"] = (
        format_multi_numeric(item.get("assessment_dates") or [])
        if item.get("duration_type") == "multiple"
        else format_range_numeric(item["start_date"], item["end_date"])
    )
    item["approved_date_list"] = unique_dates(item["approved_dates"])
    item["schedule_reminder_list"] = unique_dates(item["schedule_reminder_dates"])
    item["results_reminder_list"] = unique_dates(item["results_reminder_dates"])
    return item


def build_assessment(payload: dict, existing: dict | None = None) -> dict:
    center = (payload.get("assessment_center") or "").strip()
    qualification = (payload.get("qualification") or "").strip()
    duration_type = payload.get("duration_type") or "continuous"
    if duration_type not in {"single", "multiple", "continuous"}:
        raise ValueError("Assessment duration must be single, multiple, or continuous.")
    explicit_dates = None
    if duration_type == "multiple":
        raw_dates = payload.get("assessment_dates") or []
        explicit_dates = sorted({parse_iso_date(d) for d in raw_dates if d})
        if not explicit_dates:
            raise ValueError("Select at least one assessment date for a multiple-day assessment.")
        start = explicit_dates[0]
        end = explicit_dates[-1]
    else:
        start = parse_iso_date(payload["start_date"])
        end = parse_iso_date(payload.get("end_date") or payload["start_date"])
        if duration_type == "single":
            end = start
    pax = int(payload.get("pax") or 0)
    if pax < 1:
        raise ValueError("Number of pax must be at least 1.")
    assessors = normalize_assessors(payload, existing)
    representative = (payload.get("tesda_representative") or "").strip()
    remarks = (payload.get("remarks") or "").strip()
    if not center or not qualification:
        raise ValueError("Assessment center and qualification are required.")
    if not assessors:
        raise ValueError("At least one assessor is required.")

    derived = calculate_derived_dates(start, end, duration_type, explicit_dates)
    approved_dates = apply_approved_date_overrides(derived["approved_dates"], payload.get("approved_dates"))
    now = datetime.now().isoformat(timespec="seconds")
    return {
        "id": existing["id"] if existing else str(uuid.uuid4()),
        "assessment_center": center,
        "qualification": qualification,
        "duration_type": duration_type,
        "start_date": derived["start_date"],
        "end_date": derived["end_date"],
        "pax": pax,
        "assessors": assessors,
        # legacy single-assessor fields kept in sync for any old code/exports that read them
        "assessor": assessors[0]["name"],
        "assessor_type": assessors[0]["assessor_type"],
        "tesda_representative": representative,
        "remarks": remarks,
        "assessment_dates": derived["assessment_dates"],
        "approved_dates": approved_dates,
        # schedule reminders mirror the (possibly manually edited) approved/portal-schedule dates
        "schedule_reminder_dates": approved_dates,
        "results_reminder_dates": derived["results_reminder_dates"],
        "created_at": existing["created_at"] if existing else now,
        "updated_at": now,
    }


def apply_approved_date_overrides(auto_pairs: list[dict], provided: list | None) -> list[dict]:
    """Use the auto-calculated portal-schedule ("approved") date for each assessment date,
    unless the caller explicitly supplied a different date for that assessment date — in which
    case the manual date is kept and the pair is flagged so the UI can show it was edited.
    """
    provided_map: dict[str, str] = {}
    for row in provided or []:
        if not isinstance(row, dict):
            continue
        a_date = (row.get("assessment_date") or "").strip()
        chosen = (row.get("date") or "").strip()
        if a_date and chosen:
            provided_map[a_date] = chosen

    result = []
    for pair in auto_pairs:
        a_date = pair["assessment_date"]
        auto_date = pair["date"]
        chosen = provided_map.get(a_date, auto_date)
        try:
            parse_iso_date(chosen)
        except Exception:
            raise ValueError(f"Invalid approved date: {chosen}")
        result.append({
            "assessment_date": a_date,
            "date": chosen,
            "manual": chosen != auto_date,
        })
    return result


def get_assessment(assessment_id: str) -> dict | None:
    for item in assessments_store.read():
        if item["id"] == assessment_id:
            return item
    return None


def overlaps_year(assessment: dict, year: int) -> bool:
    start = parse_iso_date(assessment["start_date"])
    end = parse_iso_date(assessment["end_date"])
    return start.year <= year <= end.year


def overlaps_month(assessment: dict, year: int, month: int) -> bool:
    start = parse_iso_date(assessment["start_date"])
    end = parse_iso_date(assessment["end_date"])
    month_start = date(year, month, 1)
    if month == 12:
        month_end = date(year + 1, 1, 1)
    else:
        month_end = date(year, month + 1, 1)
    return start < month_end and end >= month_start


def _assessor_type_value(item: dict) -> str:
    value = item.get("assessor_type") or "province"
    return value if value in {"province", "region"} else "province"


def build_assessor_rotation(
    assessments: list[dict],
    registry: "ExcelRegistry",
    qualification: str = "",
    assessor_type: str = "",
    province: str = "",
) -> dict:
    """For a qualification, show every eligible assessor with their assessment history,
    ordered so the assessor who has gone longest without an assignment (or has never
    been assigned) appears first — i.e. who's next in the rotation.
    """
    qualification = (qualification or "").strip()
    assessor_type = (assessor_type or "").strip()
    if assessor_type not in {"", "province", "region"}:
        raise ValueError("Assessor type must be province or region.")

    province = " ".join((province or "").split())
    province_key = province.casefold()
    everyone = registry.assessors(None, None)
    province_by_name: dict[str, str] = {}
    for person in everyone:
        if person.get("province"):
            province_by_name.setdefault(" ".join(person["name"].casefold().split()), person["province"])
    all_provinces = sorted({p_["province"] for p_ in everyone if p_.get("province")}, key=str.casefold)

    def province_of(name: str) -> str:
        return province_by_name.get(" ".join((name or "").casefold().split()), "")

    decorated_all = [decorate(item) for item in assessments]
    all_qualifications = sorted(
        set(registry.all_qualifications()) | {item["qualification"] for item in decorated_all},
        key=str.casefold,
    )
    decorated = (
        [item for item in decorated_all if item["qualification"] == qualification]
        if qualification
        else []
    )

    entries: dict[tuple[str, str], dict] = {}

    def ensure(key: tuple[str, str], name: str, source: str) -> dict:
        row = entries.get(key)
        if not row:
            row = {
                "assessor": name,
                "assessor_type": source,
                "assessor_type_label": "Region-Based" if source == "region" else "Province-Based",
                "address": "",
                "province": province_of(name),
                "designation": "",
                "accreditation_number": "",
                "valid_until": "",
                "is_expired": False,
                "history": [],
            }
            entries[key] = row
        return row

    today_iso_early = date.today().isoformat()
    if qualification:
        for person in registry.assessors(qualification):
            source = person.get("assessor_type") or "province"
            if assessor_type and source != assessor_type:
                continue
            key = (person["name"].casefold(), source)
            row = ensure(key, person.get("display_name") or person["name"], source)
            row["address"] = person.get("address", "")
            row["province"] = person.get("province") or row["province"]
            row["designation"] = person.get("designation") or person.get("company") or ""
            valid_until = person.get("valid_until") or ""
            row["accreditation_number"] = person.get("accreditation_number") or ""
            row["valid_until"] = valid_until
            row["is_expired"] = bool(valid_until) and valid_until < today_iso_early

        for item in decorated:
            for entry in item["assessors"]:
                source = entry["assessor_type"]
                if assessor_type and source != assessor_type:
                    continue
                key = (entry["name"].casefold(), source)
                row = ensure(key, entry["name"], source)
                row["history"].append(
                    {
                        "date": item["start_date"],
                        "end_date": item["end_date"],
                        "assessment_center": item["assessment_center"],
                        "pax": item["pax"],
                    }
                )

    assessment_log = []
    log_source = decorated if qualification else decorated_all
    for item in log_source:
        entry_assessors = [{**a, "province": province_of(a["name"])} for a in item["assessors"]]
        if assessor_type:
            entry_assessors = [a for a in entry_assessors if a["assessor_type"] == assessor_type]
            if not entry_assessors:
                continue
        if province_key:
            entry_assessors = [a for a in entry_assessors if a["province"].casefold() == province_key]
            if not entry_assessors:
                continue
        assessment_log.append(
            {
                "id": item["id"],
                "start_date": item["start_date"],
                "end_date": item["end_date"],
                "date_label": item["date_label"],
                "assessment_center": item["assessment_center"],
                "qualification": item["qualification"],
                "pax": item["pax"],
                "assessors": entry_assessors,
                "tesda_representative": item.get("tesda_representative", ""),
            }
        )
    assessment_log.sort(key=lambda x: x["start_date"], reverse=True)

    today_iso = date.today().isoformat()
    rotation = []
    for row in entries.values():
        if province_key and (row.get("province") or "").casefold() != province_key:
            continue
        history_sorted = sorted(row["history"], key=lambda h: h["date"], reverse=True)
        row["history"] = history_sorted
        row["assessments_conducted"] = len(history_sorted)
        last_date = history_sorted[0]["date"] if history_sorted else None
        row["last_assessment_date"] = last_date
        row["days_since_last"] = (
            (parse_iso_date(today_iso) - parse_iso_date(last_date)).days if last_date else None
        )
        rotation.append(row)

    rotation.sort(
        key=lambda r: (
            r["last_assessment_date"] is not None,
            r["last_assessment_date"] or "",
            r["assessor"].casefold(),
        )
    )

    return {
        "qualification": qualification,
        "assessor_type": assessor_type,
        "province": province,
        "provinces": all_provinces,
        "today": today_iso,
        "qualifications": all_qualifications,
        "rotation": rotation,
        "assessment_log": assessment_log,
    }


def calendar_events(calendar_type: str, year: int, month: int) -> dict[str, list[dict]]:
    statuses = task_status_store.read()
    events: dict[str, list[dict]] = {}
    for assessment in assessments_store.read():
        item = decorate(assessment)
        if calendar_type == "approved":
            for pair in item["approved_dates"]:
                event_date = pair["date"]
                if _in_month(event_date, year, month):
                    tid = task_id(item["id"], "schedule", pair["assessment_date"])
                    events.setdefault(event_date, []).append(
                        {
                            "kind": "approved",
                            "title": "Create portal schedule",
                            "detail": f"Create portal schedule for {format_range(pair['assessment_date'], pair['assessment_date'])}.",
                            "detail_numeric": f"Create portal schedule for {numeric_date(pair['assessment_date'])}.",
                            "assessment": item,
                            "task_id": tid,
                            "done": bool(statuses.get(tid, {}).get("done")),
                            "flagged": bool(statuses.get(tid, {}).get("flagged")), "note": statuses.get(tid, {}).get("note", ""),
                        }
                    )
        elif calendar_type == "results":
            for pair in item["results_reminder_dates"]:
                event_date = pair["date"]
                if _in_month(event_date, year, month):
                    tid = task_id(item["id"], "results", pair["assessment_date"])
                    events.setdefault(event_date, []).append(
                        {
                            "kind": "results",
                            "title": "Results reminder",
                            "detail": f"Show/submit results for the assessment conducted on {format_range(pair['assessment_date'], pair['assessment_date'])}.",
                            "detail_numeric": f"Show/submit results for the assessment conducted on {numeric_date(pair['assessment_date'])}.",
                            "assessment": item,
                            "task_id": tid,
                            "done": bool(statuses.get(tid, {}).get("done")),
                            "flagged": bool(statuses.get(tid, {}).get("flagged")), "note": statuses.get(tid, {}).get("note", ""),
                        }
                    )
        else:
            if overlaps_month(item, year, month):
                # Place the range on every assessment date so the month grid can show it,
                # but the UI treats it as one continuous record, and one checklist task.
                tid = task_id(item["id"], "assessment", item["start_date"])
                done = bool(statuses.get(tid, {}).get("done"))
                for day in item["assessment_dates"]:
                    if _in_month(day, year, month):
                        events.setdefault(day, []).append(
                            {
                                "kind": "assessment",
                                "title": item["qualification"],
                                "detail": item["date_label"],
                                "assessment": item,
                                "range_id": item["id"],
                                "task_id": tid,
                                "done": done,
                            }
                        )
    return events


def _in_month(iso_value: str, year: int, month: int) -> bool:
    value = parse_iso_date(iso_value)
    return value.year == year and value.month == month


@app.get("/")
def index():
    return send_from_directory(STATIC_DIR, "index.html")


@app.get("/api/health")
def health():
    return jsonify({"ok": True, "today": today().isoformat()})


@app.get("/api/settings")
def get_settings():
    settings = normalize_settings()
    branding = dict(settings["branding"])
    branding["logo_url"] = (
        f"/api/branding/logo?v={quote(branding.get('logo_version') or branding['logo_filename'])}"
        if branding.get("logo_filename")
        else ""
    )
    return jsonify({**settings, "branding": branding, **registry.summary(), "theme_presets": THEME_PRESETS})


@app.post("/api/settings/theme")
def save_theme():
    payload = request.get_json(force=True) or {}
    preset = payload.get("preset") or "custom"
    if preset in THEME_PRESETS and preset != "custom":
        theme = dict(THEME_PRESETS[preset])
    else:
        theme = dict(DEFAULT_THEME)
        theme.update(payload)
        theme["preset"] = "custom"
    settings = normalize_settings()
    settings["theme"] = {
        "preset": theme.get("preset", "custom"),
        "primary": theme.get("primary") or DEFAULT_THEME["primary"],
        "secondary": theme.get("secondary") or DEFAULT_THEME["secondary"],
        "background": theme.get("background") or DEFAULT_THEME["background"],
        "text": theme.get("text") or DEFAULT_THEME["text"],
        "highlight": theme.get("highlight") or DEFAULT_THEME["highlight"],
    }
    settings_store.write(settings)
    return jsonify({"ok": True, "theme": settings["theme"]})


@app.post("/api/settings/theme/reset")
def reset_theme():
    settings = normalize_settings()
    settings["theme"] = dict(DEFAULT_THEME)
    settings_store.write(settings)
    return jsonify({"ok": True, "theme": settings["theme"]})


def _branding_response(settings: dict) -> dict:
    branding = dict(settings["branding"])
    branding["logo_url"] = (
        f"/api/branding/logo?v={quote(branding.get('logo_version') or branding['logo_filename'])}"
        if branding.get("logo_filename")
        else ""
    )
    return branding


@app.post("/api/settings/branding")
def save_branding():
    payload = request.get_json(force=True) or {}
    settings = normalize_settings()
    branding = dict(settings["branding"])
    if "initials" in payload:
        branding["initials"] = (payload.get("initials") or "").strip()[:4] or DEFAULT_BRANDING["initials"]
    if "kicker" in payload:
        branding["kicker"] = (payload.get("kicker") or "").strip()
    if "title" in payload:
        branding["title"] = (payload.get("title") or "").strip()
    if "sub" in payload:
        branding["sub"] = (payload.get("sub") or "").strip()
    if not branding["title"]:
        return jsonify({"error": "Organization name is required."}), 400
    settings["branding"] = branding
    settings_store.write(settings)
    return jsonify({"ok": True, "branding": _branding_response(settings)})


@app.post("/api/settings/branding/logo")
def upload_logo():
    uploaded = request.files.get("file")
    if not uploaded or not uploaded.filename:
        return jsonify({"error": "Choose an image file to upload."}), 400
    suffix = Path(secure_filename(uploaded.filename)).suffix.lower()
    if suffix not in LOGO_ALLOWED_EXTENSIONS:
        return jsonify({"error": "Logo must be a PNG, JPG, WEBP, or SVG image."}), 400
    uploaded.seek(0, os.SEEK_END)
    size = uploaded.tell()
    uploaded.seek(0)
    if size > LOGO_MAX_BYTES:
        return jsonify({"error": "Logo image must be 3 MB or smaller."}), 400

    BRANDING_DIR.mkdir(parents=True, exist_ok=True)
    # Remove any previously uploaded logo (possibly a different extension) before saving the new one.
    for existing in BRANDING_DIR.glob("logo.*"):
        existing.unlink(missing_ok=True)
    dest = BRANDING_DIR / f"logo{suffix}"
    uploaded.save(dest)
    push_files_to_db(DATA_DIR, "branding")

    settings = normalize_settings()
    settings["branding"]["logo_filename"] = dest.name
    settings["branding"]["logo_version"] = uuid.uuid4().hex
    settings_store.write(settings)
    return jsonify({"ok": True, "branding": _branding_response(settings)})


@app.post("/api/settings/branding/logo/reset")
def reset_logo():
    settings = normalize_settings()
    if BRANDING_DIR.exists():
        for existing in BRANDING_DIR.glob("logo.*"):
            existing.unlink(missing_ok=True)
    push_files_to_db(DATA_DIR, "branding")
    settings["branding"]["logo_filename"] = ""
    settings["branding"]["logo_version"] = ""
    settings_store.write(settings)
    return jsonify({"ok": True, "branding": _branding_response(settings)})


@app.get("/api/branding/logo")
def get_logo():
    settings = normalize_settings()
    filename = settings["branding"].get("logo_filename")
    if not filename or not (BRANDING_DIR / filename).exists():
        return jsonify({"error": "No logo uploaded."}), 404
    suffix = Path(filename).suffix.lower()
    return send_from_directory(BRANDING_DIR, filename, mimetype=LOGO_MIME_TYPES.get(suffix))


@app.post("/api/settings/reload")
def reload_data():
    try:
        load_registry()
        return jsonify({"ok": True, **registry.summary()})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


@app.post("/api/settings/upload")
def upload_excel():
    kind = request.form.get("kind")
    uploaded = request.files.get("file")
    if kind == "assessors":
        kind = "province"
    if kind not in {"centers", "province", "region"} or not uploaded or not uploaded.filename:
        return jsonify({"ok": False, "error": "Upload an Excel file for centers or assessors."}), 400
    filename = secure_filename(uploaded.filename)
    suffix = Path(filename).suffix.lower()
    if suffix not in {".xlsx", ".xls"}:
        return jsonify({"ok": False, "error": "Please upload an .xlsx Excel file."}), 400
    dest_name = {
        "centers": "assessment_centers.xlsx",
        "province": "competency_assessors.xlsx",
        "region": "region_assessors.xlsx",
    }[kind]
    dest = EXCEL_DIR / dest_name
    EXCEL_DIR.mkdir(parents=True, exist_ok=True)
    uploaded.save(dest)
    push_files_to_db(DATA_DIR, "excel")
    settings = normalize_settings()
    if kind == "centers":
        settings["centers_path"] = str(dest)
    elif kind == "region":
        settings["region_assessors_path"] = str(dest)
    else:
        settings["province_assessors_path"] = str(dest)
        settings["assessors_path"] = str(dest)
    settings_store.write(settings)
    try:
        load_registry()
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc), **registry.summary()}), 400
    return jsonify({"ok": True, **registry.summary()})


@app.before_request
def pick_up_files_from_other_devices():
    # Another device (e.g. your computer) may have uploaded new Excel files / a logo to the
    # shared database. Notice that here and reload, so no restart is needed.
    if not request.path.startswith("/api/"):
        return None
    try:
        if refresh_files_if_changed(DATA_DIR, ["excel", "branding"]):
            load_registry()
    except Exception as exc:
        print(f"File refresh from database failed: {exc}")
    return None


@app.get("/api/storage-status")
def storage_status():
    info = storage_mode()
    try:
        info["task_status_entries"] = len(task_status_store.read())
        info["assessments"] = len(assessments_store.read())
    except Exception as exc:
        info["error"] = str(exc)
    return jsonify(info)


@app.post("/api/settings/date-format")
def save_date_format():
    payload = request.get_json(force=True) or {}
    date_format = payload.get("date_format")
    if date_format not in {"long", "numeric"}:
        return jsonify({"ok": False, "error": "date_format must be 'long' or 'numeric'."}), 400
    settings = normalize_settings()
    settings["date_format"] = date_format
    settings_store.write(settings)
    return jsonify({"ok": True, "date_format": date_format})


@app.post("/api/settings/home-province")
def save_home_province():
    payload = request.get_json(force=True) or {}
    home_province = (payload.get("home_province") or "").strip()
    settings = normalize_settings()
    settings["home_province"] = home_province or DEFAULT_HOME_PROVINCE
    settings_store.write(settings)
    try:
        load_registry()
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc), **registry.summary()}), 400
    return jsonify({"ok": True, **registry.summary()})


@app.get("/api/centers")
def centers():
    return jsonify(registry.assessment_centers())


@app.get("/api/qualifications")
def qualifications():
    center = request.args.get("center", "")
    if center:
        return jsonify(registry.qualifications_for_center(center))
    return jsonify(registry.all_qualifications())


@app.get("/api/assessors")
def assessors():
    qualification = request.args.get("qualification") or None
    source = request.args.get("source") or request.args.get("assessor_type") or None
    if source not in {None, "", "province", "region"}:
        return jsonify({"error": "Assessor source must be province or region."}), 400
    people = registry.assessors(qualification, source or None)
    return jsonify({"filtered": bool(qualification), "assessors": people, "source": source or "all"})


@app.get("/api/assessor-directory")
def assessor_directory():
    # Every assessor across both Excel sources, merged by identity so a person
    # who's accredited for several qualifications (common — one assessor can
    # hold multiple competency certifications) shows up once with the full
    # list, not once per qualification. Searchable by name.
    query = (request.args.get("q") or "").strip()
    source = request.args.get("source") or None
    if source not in {None, "", "province", "region"}:
        return jsonify({"error": "Assessor source must be province or region."}), 400
    people = registry.assessors(None, source or None)
    if query:
        needle = query.strip().casefold()
        people = [
            p
            for p in people
            if needle in p["name"].casefold()
            or needle in (p.get("display_name") or "").casefold()
        ]
    # Per-qualification assessment history for each person (name + qualification match), so the
    # directory can expand a qualification to show when they last assessed it.
    def norm(value: str) -> str:
        return " ".join((value or "").casefold().split())

    history: dict[tuple[str, str], list[dict]] = {}
    for raw in assessments_store.read():
        item = decorate(raw)
        for entry in item["assessors"]:
            history.setdefault((norm(entry["name"]), norm(item["qualification"])), []).append(
                {
                    "id": item["id"],
                    "start_date": item["start_date"],
                    "date_label": item["date_label"],
                    "date_label_numeric": item["date_label_numeric"],
                    "assessment_center": item["assessment_center"],
                    "pax": item["pax"],
                }
            )
    for person in people:
        for detail in person.get("qualification_details") or []:
            seen_ids: set[str] = set()
            rows = []
            for h in history.get((norm(person["name"]), norm(detail["qualification"])), []):
                if h["id"] in seen_ids:
                    continue
                seen_ids.add(h["id"])
                rows.append(h)
            rows.sort(key=lambda h: h["start_date"], reverse=True)
            detail["history"] = rows
    return jsonify({"query": query, "source": source or "all", "assessors": people, "count": len(people)})


@app.get("/api/finder")
def finder():
    query = request.args.get("q", "").strip()
    suggestions = registry.find_qualification(query)
    selected = request.args.get("qualification", "").strip()
    source = request.args.get("source") or None
    if source not in {None, "", "province", "region"}:
        return jsonify({"error": "Assessor source must be province or region."}), 400
    if not selected and len(suggestions) == 1:
        selected = suggestions[0]
    result = registry.finder(selected, source) if selected else {"qualification": "", "assessors": [], "centers": []}
    return jsonify(
        {
            "query": query,
            "suggestions": suggestions,
            "source": source or "",
            **result,
            "assessor_count": len(result["assessors"]),
            "center_count": len(result["centers"]),
        }
    )


@app.get("/api/representatives")
def list_representatives():
    people = sorted(representatives_store.read(), key=lambda x: x["name"].casefold())
    return jsonify(people)


@app.post("/api/representatives")
def create_representative():
    payload = request.get_json(force=True)
    name = (payload.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Representative name is required."}), 400
    people = representatives_store.read()
    person = {
        "id": str(uuid.uuid4()),
        "name": name,
        "position": (payload.get("position") or "").strip(),
        "contact": (payload.get("contact") or "").strip(),
        "notes": (payload.get("notes") or "").strip(),
    }
    people.append(person)
    representatives_store.write(people)
    return jsonify(person), 201


@app.put("/api/representatives/<rep_id>")
def update_representative(rep_id: str):
    payload = request.get_json(force=True)
    people = representatives_store.read()
    for index, person in enumerate(people):
        if person["id"] == rep_id:
            person = {
                **person,
                "name": (payload.get("name") or person["name"]).strip(),
                "position": (payload.get("position") or "").strip(),
                "contact": (payload.get("contact") or "").strip(),
                "notes": (payload.get("notes") or "").strip(),
            }
            if not person["name"]:
                return jsonify({"error": "Representative name is required."}), 400
            people[index] = person
            representatives_store.write(people)
            return jsonify(person)
    return jsonify({"error": "Representative not found."}), 404


@app.delete("/api/representatives/<rep_id>")
def delete_representative(rep_id: str):
    people = [person for person in representatives_store.read() if person["id"] != rep_id]
    representatives_store.write(people)
    return jsonify({"ok": True})


@app.get("/api/assessments")
def list_assessments():
    items = [decorate(item) for item in assessments_store.read()]
    items.sort(key=lambda x: x["start_date"], reverse=True)
    return jsonify(items)


@app.post("/api/assessments")
def create_assessment():
    try:
        item = build_assessment(request.get_json(force=True))
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400
    items = assessments_store.read()
    items.append(item)
    assessments_store.write(items)
    return jsonify(decorate(item)), 201


@app.put("/api/assessments/<assessment_id>")
def update_assessment(assessment_id: str):
    existing = get_assessment(assessment_id)
    if not existing:
        return jsonify({"error": "Assessment not found."}), 404
    try:
        item = build_assessment(request.get_json(force=True), existing)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400
    items = [item if row["id"] == assessment_id else row for row in assessments_store.read()]
    assessments_store.write(items)
    return jsonify(decorate(item))


@app.delete("/api/assessments/<assessment_id>")
def delete_assessment(assessment_id: str):
    items = [row for row in assessments_store.read() if row["id"] != assessment_id]
    assessments_store.write(items)
    statuses = task_status_store.read()
    remaining = {tid: v for tid, v in statuses.items() if not tid.startswith(f"{assessment_id}::")}
    if len(remaining) != len(statuses):
        task_status_store.write(remaining)
    return jsonify({"ok": True})


@app.get("/api/dashboard")
def dashboard():
    real_today = today()
    view = real_today
    date_arg = (request.args.get("date") or "").strip()
    if date_arg:
        try:
            view = parse_iso_date(date_arg)
        except Exception:
            return jsonify({"error": "date must be YYYY-MM-DD."}), 400
    current = view.isoformat()  # the day whose tasks are shown (today unless browsing other days)
    real_current = real_today.isoformat()
    statuses = task_status_store.read()
    assessments = [decorate(item) for item in assessments_store.read()]
    schedule_today = []
    results_today = []
    assessments_today = []
    upcoming = []
    needing_schedule = []
    results_due_count = 0
    this_month = 0

    seen_schedule = set()
    seen_results = set()

    def with_task(item: dict, kind: str, event_date: str) -> dict:
        tid = task_id(item["id"], kind, event_date)
        return {**item, "task_id": tid, "done": bool(statuses.get(tid, {}).get("done")), "flagged": bool(statuses.get(tid, {}).get("flagged")), "note": statuses.get(tid, {}).get("note", "")}

    for item in assessments:
        start = parse_iso_date(item["start_date"])
        end = parse_iso_date(item["end_date"])
        if start.year == real_today.year and start.month == real_today.month:
            this_month += 1
        if start <= view <= end:
            assessments_today.append(with_task(item, "assessment", item["start_date"]))
        if start > real_today:
            upcoming.append(with_task(item, "assessment", item["start_date"]))
        for pair in item["schedule_reminder_dates"]:
            key = (item["id"], pair["assessment_date"], "schedule")
            if pair["date"] == current and key not in seen_schedule:
                seen_schedule.add(key)
                tid = task_id(item["id"], "schedule", pair["assessment_date"])
                schedule_today.append({**pair, "assessment": item, "task_id": tid, "done": bool(statuses.get(tid, {}).get("done")), "flagged": bool(statuses.get(tid, {}).get("flagged")), "note": statuses.get(tid, {}).get("note", "")})
            if pair["date"] >= real_current:
                needing_schedule.append(key)
        for pair in item["results_reminder_dates"]:
            key = (item["id"], pair["assessment_date"], "results")
            if pair["date"] == current and key not in seen_results:
                seen_results.add(key)
                tid = task_id(item["id"], "results", pair["assessment_date"])
                results_today.append({**pair, "assessment": item, "task_id": tid, "done": bool(statuses.get(tid, {}).get("done")), "flagged": bool(statuses.get(tid, {}).get("flagged")), "note": statuses.get(tid, {}).get("note", "")})
            if pair["date"] == current:
                results_due_count += 1

    # Every flagged ("!") portal-schedule / results task on any date, so concerns never get lost.
    flagged_tasks = []
    for item in assessments:
        for kind, field in (("schedule", "schedule_reminder_dates"), ("results", "results_reminder_dates")):
            seen_flagged = set()
            for pair in item[field]:
                tid = task_id(item["id"], kind, pair["assessment_date"])
                if tid in seen_flagged or not statuses.get(tid, {}).get("flagged"):
                    continue
                seen_flagged.add(tid)
                flagged_tasks.append(
                    {**pair, "kind": kind, "assessment": item, "task_id": tid,
                     "done": bool(statuses.get(tid, {}).get("done")), "flagged": True,
                     "note": statuses.get(tid, {}).get("note", "")}
                )
    flagged_tasks.sort(key=lambda x: (x["date"], x["kind"]))

    upcoming.sort(key=lambda x: x["start_date"])
    tasks_today_all = schedule_today + results_today  # assessments have no checkbox
    return jsonify(
        {
            "today": real_current,
            "date": current,
            "is_today": current == real_current,
            "schedule_today": schedule_today,
            "results_today": results_today,
            "assessments_today": assessments_today,
            "flagged_tasks": flagged_tasks,
            "upcoming": upcoming[:8],
            "summary": {
                "assessments_this_month": this_month,
                "upcoming_assessments": len(upcoming),
                "requiring_scheduling": len(set(needing_schedule)),
                "results_due_today": results_due_count,
                "tasks_today": len(tasks_today_all),
                "tasks_pending_today": sum(1 for t in tasks_today_all if not t.get("done")),
            },
        }
    )


@app.get("/api/calendar")
def calendar():
    calendar_type = request.args.get("type", "assessment")
    if calendar_type not in {"approved", "assessment", "results"}:
        return jsonify({"error": "Unknown calendar type."}), 400
    year = int(request.args.get("year", today().year))
    month = int(request.args.get("month", today().month))
    events = calendar_events(calendar_type, year, month)
    compact = {
        day: {
            "count": len(items),
            "pending": sum(1 for item in items if not item.get("done")),
            "flagged": sum(1 for item in items if item.get("flagged")),
            "kinds": sorted({item["kind"] for item in items}),
        }
        for day, items in events.items()
    }
    return jsonify(
        {
            "type": calendar_type,
            "year": year,
            "month": month,
            "today": today().isoformat(),
            "compact": compact,
            "events": events,
        }
    )


@app.post("/api/tasks/toggle")
def toggle_task():
    payload = request.get_json(force=True) or {}
    tid = (payload.get("task_id") or "").strip()
    if not tid:
        return jsonify({"error": "task_id is required."}), 400
    done = bool(payload.get("done", True))
    statuses = task_status_store.read()
    entry = dict(statuses.get(tid) or {})
    if done:
        entry["done"] = True
        entry["done_at"] = datetime.now().isoformat(timespec="seconds")
    else:
        entry.pop("done", None)
        entry.pop("done_at", None)
    _store_task_entry(statuses, tid, entry)
    task_status_store.write(statuses)
    return jsonify({"task_id": tid, "done": done, "flagged": bool(entry.get("flagged"))})


@app.post("/api/tasks/flag")
def flag_task():
    """Mark/unmark a task as 'has a concern' (yellow). Independent of done."""
    payload = request.get_json(force=True) or {}
    tid = (payload.get("task_id") or "").strip()
    if not tid:
        return jsonify({"error": "task_id is required."}), 400
    flagged = bool(payload.get("flagged", True))
    statuses = task_status_store.read()
    entry = dict(statuses.get(tid) or {})
    if flagged:
        entry["flagged"] = True
    else:
        entry.pop("flagged", None)
    _store_task_entry(statuses, tid, entry)
    task_status_store.write(statuses)
    return jsonify({"task_id": tid, "flagged": flagged, "done": bool(entry.get("done"))})


@app.post("/api/tasks/note")
def note_task():
    """Save a free-text remark on a task (shown on flagged tasks)."""
    payload = request.get_json(force=True) or {}
    tid = (payload.get("task_id") or "").strip()
    if not tid:
        return jsonify({"error": "task_id is required."}), 400
    note = "\n".join(line.strip() for line in str(payload.get("note") or "").splitlines() if line.strip())[:500]
    statuses = task_status_store.read()
    entry = dict(statuses.get(tid) or {})
    if note:
        entry["note"] = note
    else:
        entry.pop("note", None)
    _store_task_entry(statuses, tid, entry)
    task_status_store.write(statuses)
    return jsonify({"task_id": tid, "note": note})


def _store_task_entry(statuses: dict, tid: str, entry: dict) -> None:
    if entry.get("done") or entry.get("flagged") or entry.get("note"):
        statuses[tid] = entry
    else:
        statuses.pop(tid, None)


@app.get("/api/assessor-rotation/export")
def export_assessor_history():
    # The export always includes every qualification — the Qualification dropdown
    # on screen only narrows what's displayed, not what gets exported. Only the
    # assessor type (province/region/all) and the optional date range scope it.
    assessor_type = request.args.get("assessor_type") or ""
    start_date_arg = (request.args.get("start_date") or "").strip()
    end_date_arg = (request.args.get("end_date") or "").strip()
    group_by = "year" if (request.args.get("group_by") or "").strip().lower() == "year" else "month"
    try:
        data = build_assessor_rotation(assessments_store.read(), registry, "", assessor_type)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    assessment_log = data["assessment_log"]
    range_start = range_end = None
    if start_date_arg or end_date_arg:
        try:
            range_start = parse_iso_date(start_date_arg) if start_date_arg else None
            range_end = parse_iso_date(end_date_arg) if end_date_arg else None
        except Exception:
            return jsonify({"error": "Invalid start or end date."}), 400
        if range_start and range_end and range_end < range_start:
            return jsonify({"error": "End date must be on or after the start date."}), 400

        def in_range(item: dict) -> bool:
            item_start = parse_iso_date(item["start_date"])
            item_end = parse_iso_date(item.get("end_date") or item["start_date"])
            if range_start and item_end < range_start:
                return False
            if range_end and item_start > range_end:
                return False
            return True

        assessment_log = [item for item in assessment_log if in_range(item)]

    home_province = normalize_settings().get("home_province") or DEFAULT_HOME_PROVINCE
    buffer = build_assessor_history_workbook(
        assessment_log, assessor_type=assessor_type, group_by=group_by, home_province=home_province
    )
    stamp = datetime.now().strftime("%Y%m%d")
    name_bits = ["Assessor_History"]
    if assessor_type:
        name_bits.append(assessor_type)
    name_bits.append("by_year" if group_by == "year" else "by_month")
    if range_start or range_end:
        name_bits.append(range_start.isoformat() if range_start else "start")
        name_bits.append(range_end.isoformat() if range_end else "present")
    name_bits.append(stamp)
    filename = secure_filename("_".join(name_bits) + ".xlsx")
    return send_file(
        buffer,
        as_attachment=True,
        download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.get("/api/reports")
def reports():
    year = int(request.args.get("year", today().year))
    month = int(request.args.get("month", today().month))
    query = (request.args.get("q") or "").strip().casefold()
    items = [decorate(item) for item in assessments_store.read() if overlaps_month(item, year, month)]
    if query:
        items = [
            item
            for item in items
            if query in item["assessment_center"].casefold()
            or query in item["qualification"].casefold()
            or any(query in a["name"].casefold() for a in item["assessors"])
            or query in item["tesda_representative"].casefold()
            or query in (item.get("remarks") or "").casefold()
        ]
    items.sort(key=lambda x: (x["start_date"], x.get("created_at") or ""))
    return jsonify({"year": year, "month": month, "items": items})


@app.get("/api/assessor-rotation")
def assessor_rotation():
    qualification = (request.args.get("qualification") or "").strip()
    assessor_type = request.args.get("assessor_type") or ""
    province = request.args.get("province") or ""
    try:
        data = build_assessor_rotation(assessments_store.read(), registry, qualification, assessor_type, province)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify(data)


@app.get("/api/reports/export")
def export_reports():
    year = int(request.args.get("year", today().year))
    month = int(request.args.get("month", today().month))
    items = [decorate(item) for item in assessments_store.read() if overlaps_month(item, year, month)]
    items.sort(key=lambda x: (x["start_date"], x.get("created_at") or ""))
    buffer = build_monitoring_workbook(year, month, items)
    filename = f"Assessment_Schedule_{date(year, month, 1).strftime('%B_%Y')}.xlsx"
    return send_file(
        buffer,
        as_attachment=True,
        download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.get("/api/reports/export-range")
def export_reports_range():
    start_year = int(request.args.get("start_year", today().year))
    start_month = int(request.args.get("start_month", today().month))
    end_year = int(request.args.get("end_year", start_year))
    end_month = int(request.args.get("end_month", start_month))

    if not (1 <= start_month <= 12) or not (1 <= end_month <= 12):
        return jsonify({"error": "Month must be between 1 and 12."}), 400
    start_index = start_year * 12 + (start_month - 1)
    end_index = end_year * 12 + (end_month - 1)
    if end_index < start_index:
        return jsonify({"error": "End month must be on or after the start month."}), 400
    if end_index - start_index > 23:
        return jsonify({"error": "Choose a range of 24 months or fewer."}), 400

    range_start = date(start_year, start_month, 1)
    range_end_month_start = date(end_year, end_month, 1)
    range_end = date(end_year + 1, 1, 1) if end_month == 12 else date(end_year, end_month + 1, 1)

    items = []
    for item in assessments_store.read():
        decorated = decorate(item)
        start = parse_iso_date(decorated["start_date"])
        end = parse_iso_date(decorated["end_date"])
        if start < range_end and end >= range_start:
            items.append(decorated)

    buffer = build_monitoring_workbook_range(start_year, start_month, end_year, end_month, items)
    start_label = range_start.strftime("%b%Y")
    end_label = range_end_month_start.strftime("%b%Y")
    filename = (
        f"Assessment_Schedule_{start_label}.xlsx"
        if start_label == end_label
        else f"Assessment_Schedule_{start_label}-{end_label}.xlsx"
    )
    return send_file(
        buffer,
        as_attachment=True,
        download_name=filename,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


def build_all_data_workbook() -> "BytesIO":
    """Readable Excel copy of everything in the app (assessments, tasks with flags/remarks,
    representatives) so the data survives even if this server is gone."""
    from datetime import date as _date
    from io import BytesIO
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    def as_date(value):
        try:
            return parse_iso_date(value) if value else None
        except Exception:
            return None

    wb = Workbook()
    header_fill = PatternFill("solid", fgColor="1F4E78")
    header_font = Font(bold=True, color="FFFFFF")

    def sheet(ws, headers, rows, widths):
        ws.append(headers)
        for cell in ws[1]:
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(vertical="center", wrap_text=True)
        for row in rows:
            ws.append(row)
        for index, width in enumerate(widths, start=1):
            ws.column_dimensions[get_column_letter(index)].width = width
        for row in ws.iter_rows(min_row=2):
            for cell in row:
                cell.alignment = Alignment(vertical="top", wrap_text=True)
                if isinstance(cell.value, _date):
                    cell.number_format = "mmmm d, yyyy"
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions

    raw_assessments = assessments_store.read()
    items = sorted((decorate(a) for a in raw_assessments), key=lambda x: (x["start_date"], x.get("created_at") or ""))
    statuses = task_status_store.read()

    def join_dates(values):
        return "; ".join(parse_iso_date(v).strftime("%B %d, %Y") for v in values)

    ws = wb.active
    ws.title = "Assessments"
    sheet(
        ws,
        ["Start Date", "End Date", "Dates", "Duration", "Assessment Center", "Qualification", "Pax",
         "Assessors", "Assessor Type(s)", "TESDA Representative", "Remarks",
         "Portal Schedule Date(s)", "Results Due Date(s)", "Approved Date(s)", "Added On", "ID"],
        [
            [
                as_date(i["start_date"]), as_date(i["end_date"]), i["date_label"], i["duration_type"],
                i["assessment_center"], i["qualification"], i.get("pax"),
                "; ".join(a["name"] for a in i["assessors"]),
                "; ".join("Region" if a["assessor_type"] == "region" else "Province" for a in i["assessors"]),
                i.get("tesda_representative") or "", i.get("remarks") or "",
                join_dates(i["schedule_reminder_list"]), join_dates(i["results_reminder_list"]),
                join_dates(i["approved_date_list"]), i.get("created_at") or "", i["id"],
            ]
            for i in items
        ],
        [13, 13, 24, 12, 34, 34, 7, 36, 16, 24, 30, 26, 26, 26, 20, 38],
    )

    task_rows = []
    for item in items:
        for kind, label, field in (
            ("schedule", "Create portal schedule", "schedule_reminder_dates"),
            ("results", "Submit results", "results_reminder_dates"),
        ):
            seen = set()
            for pair in item[field]:
                tid = task_id(item["id"], kind, pair["assessment_date"])
                if tid in seen:
                    continue
                seen.add(tid)
                status = statuses.get(tid, {})
                task_rows.append(
                    [
                        as_date(pair["date"]), label, item["assessment_center"], item["qualification"],
                        as_date(pair["assessment_date"]), "Yes" if status.get("done") else "No",
                        status.get("done_at") or "", "Yes" if status.get("flagged") else "No",
                        status.get("note") or "", tid,
                    ]
                )
    task_rows.sort(key=lambda r: (r[0] or _date.min, r[1]))
    sheet(
        wb.create_sheet("Tasks"),
        ["Due Date", "Task", "Assessment Center", "Qualification", "Assessment Date", "Done",
         "Done At", "Flagged (!)", "Remark", "Task ID"],
        task_rows,
        [13, 22, 34, 34, 15, 7, 20, 11, 40, 44],
    )

    reps = representatives_store.read()
    rep_keys = []
    for person in reps:
        for key in person:
            if key not in rep_keys:
                rep_keys.append(key)
    sheet(
        wb.create_sheet("TESDA Representatives"),
        [k.replace("_", " ").title() for k in rep_keys] or ["Name"],
        [[person.get(k, "") for k in rep_keys] for person in reps],
        [28] * max(len(rep_keys), 1),
    )

    buffer = BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    return buffer


@app.get("/api/export/all-data")
def export_all_data():
    stamp = datetime.now().strftime("%Y%m%d")
    return send_file(
        build_all_data_workbook(),
        as_attachment=True,
        download_name=f"TESDA_Scheduler_All_Data_{stamp}.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.get("/api/backup/export")
def export_backup():
    import io

    buffer = io.BytesIO()
    settings = settings_store.read()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "manifest.json",
            json.dumps(
                {
                    "app": "TESDA Competency Assessment Scheduler",
                    "exported_at": datetime.now().isoformat(timespec="seconds"),
                    "version": 1,
                },
                indent=2,
            ),
        )
        archive.writestr("all_data_readable.xlsx", build_all_data_workbook().getvalue())
        archive.writestr("assessments.json", json.dumps(assessments_store.read(), indent=2, ensure_ascii=False))
        archive.writestr("representatives.json", json.dumps(representatives_store.read(), indent=2, ensure_ascii=False))
        archive.writestr("task_status.json", json.dumps(task_status_store.read(), indent=2, ensure_ascii=False))
        archive.writestr("settings.json", json.dumps(normalize_settings(settings), indent=2, ensure_ascii=False))
        for label, path_value in {
            "excel/assessment_centers.xlsx": settings.get("centers_path"),
            "excel/competency_assessors.xlsx": settings.get("province_assessors_path")
            or settings.get("assessors_path"),
            "excel/region_assessors.xlsx": settings.get("region_assessors_path"),
        }.items():
            path = Path(path_value) if path_value else None
            if path and path.exists():
                archive.write(path, label)
        logo_filename = normalize_settings(settings)["branding"].get("logo_filename")
        if logo_filename and (BRANDING_DIR / logo_filename).exists():
            archive.write(BRANDING_DIR / logo_filename, f"branding/{logo_filename}")
    buffer.seek(0)
    stamp = datetime.now().strftime("%Y%m%d")
    return send_file(
        buffer,
        as_attachment=True,
        download_name=f"TESDA_Scheduler_Backup_{stamp}.zip",
        mimetype="application/zip",
    )


@app.post("/api/backup/import")
def import_backup():
    uploaded = request.files.get("file")
    if not uploaded or not uploaded.filename:
        return jsonify({"ok": False, "error": "Choose a TESDA scheduler backup .zip file."}), 400
    if not uploaded.filename.lower().endswith(".zip"):
        return jsonify({"ok": False, "error": "Backup files must be a .zip export from this program."}), 400
    with tempfile.TemporaryDirectory() as raw_tmp:
        tmp = Path(raw_tmp)
        zip_path = tmp / "backup.zip"
        uploaded.save(zip_path)
        extract_dir = tmp / "extracted"
        extract_dir.mkdir()
        try:
            with zipfile.ZipFile(zip_path) as archive:
                archive.extractall(extract_dir)
        except zipfile.BadZipFile:
            return jsonify({"ok": False, "error": "That file is not a valid zip backup."}), 400

        assessments_file = _find_backup_file(extract_dir, "assessments.json")
        representatives_file = _find_backup_file(extract_dir, "representatives.json")
        if not assessments_file:
            return jsonify({"ok": False, "error": "Backup is missing assessments.json."}), 400
        try:
            assessments = json.loads(assessments_file.read_text(encoding="utf-8"))
            representatives = json.loads(representatives_file.read_text(encoding="utf-8")) if representatives_file else []
        except json.JSONDecodeError:
            return jsonify({"ok": False, "error": "Backup JSON could not be read."}), 400
        if not isinstance(assessments, list) or not isinstance(representatives, list):
            return jsonify({"ok": False, "error": "Backup data is not in the expected list format."}), 400

        assessments_store.write(assessments)
        representatives_store.write(representatives)

        task_status_file = _find_backup_file(extract_dir, "task_status.json")
        if task_status_file:
            try:
                task_statuses = json.loads(task_status_file.read_text(encoding="utf-8"))
                if isinstance(task_statuses, dict):
                    task_status_store.write(task_statuses)
            except json.JSONDecodeError:
                pass

        centers_src = _find_backup_file(extract_dir, "assessment_centers.xlsx")
        assessors_src = _find_backup_file(extract_dir, "competency_assessors.xlsx")
        region_src = _find_backup_file(extract_dir, "region_assessors.xlsx")
        EXCEL_DIR.mkdir(parents=True, exist_ok=True)
        if centers_src:
            shutil.copyfile(centers_src, DEFAULT_CENTERS)
        if assessors_src:
            shutil.copyfile(assessors_src, DEFAULT_PROVINCE_ASSESSORS)
        if region_src:
            shutil.copyfile(region_src, DEFAULT_REGION_ASSESSORS)
        for logo_candidate in extract_dir.rglob("branding/logo.*"):
            BRANDING_DIR.mkdir(parents=True, exist_ok=True)
            for existing in BRANDING_DIR.glob("logo.*"):
                existing.unlink(missing_ok=True)
            shutil.copyfile(logo_candidate, BRANDING_DIR / logo_candidate.name)
            break
        push_files_to_db(DATA_DIR, "excel")
        push_files_to_db(DATA_DIR, "branding")

        imported_settings = {}
        settings_file = _find_backup_file(extract_dir, "settings.json")
        if settings_file:
            try:
                imported_settings = json.loads(settings_file.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                imported_settings = {}
        merged = normalize_settings(
            {
                "centers_path": str(DEFAULT_CENTERS),
                "province_assessors_path": str(DEFAULT_PROVINCE_ASSESSORS),
                "assessors_path": str(DEFAULT_PROVINCE_ASSESSORS),
                "region_assessors_path": str(DEFAULT_REGION_ASSESSORS),
                "home_province": (imported_settings or {}).get("home_province") or DEFAULT_HOME_PROVINCE,
                "date_format": (imported_settings or {}).get("date_format") or "long",
                "theme": (imported_settings or {}).get("theme") or dict(DEFAULT_THEME),
                "branding": (imported_settings or {}).get("branding") or dict(DEFAULT_BRANDING),
            }
        )
        settings_store.write(merged)
        try:
            load_registry()
        except Exception as exc:
            return jsonify({"ok": False, "error": f"Data imported, but Excel reload failed: {exc}"}), 400
    return jsonify(
        {
            "ok": True,
            "assessments": len(assessments_store.read()),
            "representatives": len(representatives_store.read()),
            **registry.summary(),
        }
    )


def _find_backup_file(root: Path, name: str) -> Path | None:
    matches = [path for path in root.rglob(name) if path.is_file()]
    return matches[0] if matches else None


try:
    load_registry()
except Exception as exc:
    registry.error = str(exc)


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "5050"))
    debug = os.environ.get("DEBUG", "false").lower() in {"1", "true", "yes"}
    app.run(host=host, port=port, debug=debug, use_reloader=debug)
