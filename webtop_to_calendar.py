#!/usr/bin/env python3
"""
Webtop -> Google Calendar homework sync.

For each child on your Webtop parent account, reads the homework for a given
day and creates (or updates) ONE event on the Family Google Calendar:
  - title:  the child's name
  - colour: red (Google colorId 11, "Tomato")
  - time:   17:00-19:00 (configurable)
  - body:   "<subject>: <homework>" lines, in Hebrew as shown in Webtop
Nothing is created for a child with no homework that day. If an event for that
child and day already exists, it is updated instead of duplicated.

SETUP
  pip install pywebtop google-api-python-client google-auth-oauthlib

  Google Calendar access (one time):
    1. console.cloud.google.com -> create a project -> enable "Google Calendar API"
    2. APIs & Services -> Credentials -> Create credentials -> OAuth client ID
       -> Application type "Desktop app" -> download JSON as credentials.json
       (next to this script). Add your Google account as a test user if asked.
    3. First run opens a browser to approve access; token.json is saved after.

USAGE
  export WEBTOP_USERNAME=...   # preferred over --username/--password, because
  export WEBTOP_PASSWORD=...   # command-line args are visible in `ps`
  python webtop_to_calendar.py                  # today
  python webtop_to_calendar.py --dry-run        # show what would happen
  python webtop_to_calendar.py --date 2026-11-01 --days 3
  python webtop_to_calendar.py --dump           # print raw Webtop JSON (debugging)

IMPORTANT: pywebtop is an unofficial wrapper and I could not see the exact JSON
that Webtop returns for your school. find_homework() below therefore searches
the schedule JSON generically. Run once with --dump --dry-run, compare to the
Webtop app, and adjust HW_KEY / DATE_KEY / SUBJECT_KEYS / the student-name keys
if something is missed.
"""
import argparse
import asyncio
import getpass
import json
import os
import re
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

SCOPES = ["https://www.googleapis.com/auth/calendar.events"]
DEFAULT_CALENDAR_ID = "family03172467100974787327@group.calendar.google.com"
RED = "11"  # Google Calendar "Tomato" (red)
TZ = ZoneInfo("Asia/Jerusalem")
FAMILY_NAME = "גולדנשטיין"  # removed from Webtop names ("גולדנשטיין נילי" -> "נילי")

# ---- Parsing knobs: adjust after looking at --dump output -------------------
HW_KEY = re.compile(r"home\s*_?work|שיעורי\s*בית", re.I)
DATE_KEY = re.compile(r"date|day", re.I)
SUBJECT_KEYS = ("subjectName", "subject", "lessonName", "courseName", "name", "title")
STUDENT_NAME_KEYS = ("studentName", "fullName", "name", "studentLogin", "firstName")
# -----------------------------------------------------------------------------


def parse_date(value):
    if not isinstance(value, str):
        return None
    try:
        m = re.search(r"(\d{4})-(\d{2})-(\d{2})", value)
        if m:
            return date(int(m[1]), int(m[2]), int(m[3]))
        m = re.search(r"(\d{1,2})[/.](\d{1,2})[/.](\d{4})", value)
        if m:
            return date(int(m[3]), int(m[2]), int(m[1]))
    except ValueError:
        pass
    return None


def find_homework(node, target, ctx_date=None):
    """Walk any JSON; return [(subject, homework_text)] for dicts dated `target`
    that carry a non-empty homework-like field."""
    found = []
    if isinstance(node, dict):
        own = ctx_date
        for k, v in node.items():
            if DATE_KEY.search(k):
                d = parse_date(v)
                if d:
                    own = d
                    break
        for k, v in node.items():
            if (HW_KEY.search(k) and not re.search(r"id$", k, re.I)
                    and isinstance(v, str) and v.strip() and own == target):
                subject = next((str(node[s]).strip() for s in SUBJECT_KEYS if node.get(s)), "")
                found.append((subject, v.strip()))
        for v in node.values():
            if isinstance(v, (dict, list)):
                found.extend(find_homework(v, target, own))
    elif isinstance(node, list):
        for item in node:
            found.extend(find_homework(item, target, ctx_date))
    seen, unique = set(), []
    for item in found:
        if item not in seen:
            seen.add(item)
            unique.append(item)
    return unique


def kid_name(student):
    for k in STUDENT_NAME_KEYS:
        if student.get(k):
            return str(student[k]).replace(FAMILY_NAME, "").strip() or str(student[k]).strip()
    return "ילד"


def week_start(d):  # Israeli week starts on Sunday
    return d - timedelta(days=(d.weekday() + 1) % 7)


async def load_students(client):
    dash = await client.get_students()
    students = dash.get("data", []) if isinstance(dash, dict) else (dash or [])
    if len(students) >= 2:
        return students
    # Fallback: sibling accounts reachable only by switching
    try:
        linked = await client.get_linked_students()
        if len(linked) > len(students):
            students = []
            for link in linked:
                await client.switch_student(student_id=link.get("studentId"))
                d = await client.get_students()
                data = d.get("data", []) if isinstance(d, dict) else (d or [])
                if data:
                    students.append(data[0])
    except Exception as e:  # noqa: BLE001
        print(f"(could not list linked students: {e})", file=sys.stderr)
    return students


def calendar_service(creds_file, token_file):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow
    from googleapiclient.discovery import build

    creds = None
    if Path(token_file).exists():
        creds = Credentials.from_authorized_user_file(token_file, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(creds_file, SCOPES)
            creds = flow.run_local_server(port=0)
        Path(token_file).write_text(creds.to_json())
    return build("calendar", "v3", credentials=creds)


def is_ours(event, kid):
    props = (event.get("extendedProperties") or {}).get("private") or {}
    summary = (event.get("summary") or "").strip()
    return (props.get("webtopKid") == kid
            or summary == kid
            or (summary.startswith(kid) and "שיעורי בית" in summary))


def upsert_event(service, cal_id, kid, day, description, start_t, end_t, dry):
    day_start = datetime.combine(day, time.min, tzinfo=TZ)
    day_end = day_start + timedelta(days=1)
    items = service.events().list(
        calendarId=cal_id, timeMin=day_start.isoformat(), timeMax=day_end.isoformat(),
        singleEvents=True, maxResults=250).execute().get("items", [])
    existing = next((e for e in items if is_ours(e, kid)), None)

    body = {
        "summary": kid,
        "description": description,
        "colorId": RED,
        "extendedProperties": {"private": {"webtopKid": kid, "webtopDate": day.isoformat()}},
    }
    if existing:
        unchanged = (existing.get("description") == description
                     and existing.get("summary") == kid
                     and existing.get("colorId") == RED)
        if unchanged:
            print(f"  = {kid} {day}: already up to date")
            return
        print(f"  ~ {kid} {day}: updating existing event")
        if not dry:
            service.events().patch(calendarId=cal_id, eventId=existing["id"], body=body).execute()
    else:
        print(f"  + {kid} {day}: creating event")
        body["start"] = {"dateTime": datetime.combine(day, start_t, tzinfo=TZ).isoformat(),
                         "timeZone": "Asia/Jerusalem"}
        body["end"] = {"dateTime": datetime.combine(day, end_t, tzinfo=TZ).isoformat(),
                       "timeZone": "Asia/Jerusalem"}
        if not dry:
            service.events().insert(calendarId=cal_id, body=body).execute()


async def main():
    ap = argparse.ArgumentParser(description="Sync Webtop homework to Google Calendar")
    ap.add_argument("--username", default=os.getenv("WEBTOP_USERNAME"))
    ap.add_argument("--password", default=os.getenv("WEBTOP_PASSWORD"))
    ap.add_argument("--date", help="YYYY-MM-DD (default: today)")
    ap.add_argument("--days", type=int, default=1, help="how many days from --date (default 1)")
    ap.add_argument("--study-year", type=int, help="Webtop study year (default: guessed)")
    ap.add_argument("--calendar-id", default=DEFAULT_CALENDAR_ID)
    ap.add_argument("--start", default="17:00")
    ap.add_argument("--end", default="19:00")
    ap.add_argument("--credentials", default="credentials.json")
    ap.add_argument("--token", default="token.json")
    ap.add_argument("--dry-run", action="store_true", help="don't touch the calendar")
    ap.add_argument("--dump", action="store_true", help="print raw Webtop JSON")
    args = ap.parse_args()

    username = args.username or input("Webtop username: ")
    password = args.password or getpass.getpass("Webtop password: ")
    first_day = date.fromisoformat(args.date) if args.date else datetime.now(TZ).date()
    start_t = datetime.strptime(args.start, "%H:%M").time()
    end_t = datetime.strptime(args.end, "%H:%M").time()
    today = datetime.now(TZ).date()

    from webtop import WebtopClient, WebtopLoginError, WebtopRequestError

    service = None if args.dry_run else calendar_service(args.credentials, args.token)

    try:
        async with WebtopClient(username=username, password=password) as client:
            await client.login()
            students = await load_students(client)
            if not students:
                print("No students found on this Webtop account.", file=sys.stderr)
                return 1
            if args.dump:
                print("--- students ---")
                print(json.dumps(students, ensure_ascii=False, indent=2))

            for s in students:
                kid = kid_name(s)
                print(f"{kid}:")
                schedules = {}
                for offset in range(args.days):
                    day = first_day + timedelta(days=offset)
                    week_index = (week_start(day) - week_start(today)).days // 7
                    if week_index not in schedules:
                        study_year = args.study_year or (day.year + 1 if day.month >= 9 else day.year)
                        schedules[week_index] = await client.get_pupil_schedule(
                            week_index=week_index,
                            study_year=study_year,
                            encrypted_student_id=s["id"],
                            class_code=s.get("classCode"),
                        )
                        if args.dump:
                            print(f"--- schedule {kid}, week_index {week_index} ---")
                            print(json.dumps(schedules[week_index], ensure_ascii=False, indent=2))
                    lessons = find_homework(schedules[week_index], day)
                    if not lessons:
                        print(f"  - {day}: no homework found")
                        continue
                    description = "\n".join(f"{subj}: {hw}" if subj else hw for subj, hw in lessons)
                    if args.dry_run:
                        print(f"  [dry-run] {day}\n    " + description.replace("\n", "\n    "))
                        continue
                    upsert_event(service, args.calendar_id, kid, day, description,
                                 start_t, end_t, False)
    except WebtopLoginError as e:
        print(f"Webtop login failed: {e}", file=sys.stderr)
        return 2
    except WebtopRequestError as e:
        print(f"Webtop request failed: {e}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
