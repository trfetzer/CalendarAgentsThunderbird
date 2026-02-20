"""Calendar adapter: reads local ICS/CalDAV caches for busy-time lookup.

Scans Thunderbird's calendar-data directory for .ics files and extracts
VEVENT components to build busy intervals.  Also supports explicit
calendar file paths from per-stream config.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

import structlog
from icalendar import Calendar

log = structlog.get_logger()


@dataclass
class BusyInterval:
    start: int  # UTC epoch seconds
    end: int  # UTC epoch seconds
    summary: str = ""


@dataclass
class CalendarAdapter:
    """Read-only calendar adapter that scans local ICS files for busy times."""

    profile_path: Path | None = None
    extra_ics_paths: list[Path] = field(default_factory=list)
    _cache: list[BusyInterval] | None = field(default=None, repr=False)
    _cache_ts: float = field(default=0.0, repr=False)
    _cache_ttl: float = field(default=120.0, repr=False)  # seconds

    def list_busy(self, start_ts: int, end_ts: int) -> list[BusyInterval]:
        """Return busy intervals overlapping [start_ts, end_ts] (UTC epoch seconds)."""
        events = self._load_events()
        return [
            ev for ev in events
            if ev.end > start_ts and ev.start < end_ts
        ]

    def busy_minutes(self, start_ts: int, end_ts: int, granularity: int = 30) -> set[int]:
        """Return set of epoch-minutes that overlap with busy intervals.

        Each busy interval is expanded to cover all granularity-aligned
        minute slots it touches, so they can be subtracted from an
        availability vector.
        """
        busy = self.list_busy(start_ts, end_ts)
        blocked: set[int] = set()
        for interval in busy:
            slot_start = (interval.start // 60 // granularity) * granularity
            slot_end = ((interval.end + 59) // 60 // granularity) * granularity
            for m in range(slot_start, slot_end + granularity, granularity):
                blocked.add(m)
        return blocked

    def invalidate_cache(self) -> None:
        self._cache = None
        self._cache_ts = 0.0

    def _load_events(self) -> list[BusyInterval]:
        """Load and cache events from all discovered ICS sources."""
        import time

        now = time.monotonic()
        if self._cache is not None and (now - self._cache_ts) < self._cache_ttl:
            return self._cache

        events: list[BusyInterval] = []

        # 1. Scan Thunderbird calendar-data directory
        if self.profile_path:
            cal_dir = Path(self.profile_path).expanduser() / "calendar-data"
            if cal_dir.is_dir():
                events.extend(self._scan_ics_directory(cal_dir))
                events.extend(self._scan_sqlite_cache(cal_dir))

        # 2. Load explicitly configured ICS files
        for ics_path in self.extra_ics_paths:
            p = Path(ics_path).expanduser()
            if p.is_file():
                events.extend(self._parse_ics_file(p))
            elif p.is_dir():
                events.extend(self._scan_ics_directory(p))

        self._cache = events
        self._cache_ts = now
        log.info("calendar.loaded", event_count=len(events), sources=self._source_summary())
        return events

    def _source_summary(self) -> str:
        parts = []
        if self.profile_path:
            parts.append(f"profile:{self.profile_path}")
        if self.extra_ics_paths:
            parts.append(f"extra:{len(self.extra_ics_paths)}")
        return ", ".join(parts) or "none"

    def _scan_ics_directory(self, directory: Path) -> list[BusyInterval]:
        """Recursively find and parse .ics files in a directory."""
        events: list[BusyInterval] = []
        try:
            for ics_file in directory.rglob("*.ics"):
                events.extend(self._parse_ics_file(ics_file))
        except Exception as exc:
            log.warning("calendar.scan_error", directory=str(directory), error=str(exc))
        return events

    def _scan_sqlite_cache(self, cal_dir: Path) -> list[BusyInterval]:
        """Read events from Thunderbird's local.sqlite or cache.sqlite."""
        events: list[BusyInterval] = []
        for db_name in ("local.sqlite", "cache.sqlite"):
            db_path = cal_dir / db_name
            if not db_path.is_file():
                continue
            try:
                events.extend(self._read_sqlite_events(db_path))
            except Exception as exc:
                log.warning("calendar.sqlite_error", db=str(db_path), error=str(exc))
        return events

    def _read_sqlite_events(self, db_path: Path) -> list[BusyInterval]:
        """Extract events from Thunderbird's calendar SQLite database.

        Uses read-only mode and a short timeout to avoid blocking
        when Thunderbird holds a write lock.
        """
        events: list[BusyInterval] = []
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()

            # Thunderbird stores events in cal_events table
            # event_start and event_end are in microseconds since epoch
            try:
                cursor.execute(
                    "SELECT title, event_start, event_end, flags "
                    "FROM cal_events WHERE event_start IS NOT NULL AND event_end IS NOT NULL"
                )
                for row in cursor.fetchall():
                    try:
                        # Thunderbird stores times as microseconds since epoch (or sometimes nanos)
                        start_us = int(row["event_start"])
                        end_us = int(row["event_end"])
                        # Heuristic: if value > 1e15, it's microseconds; if > 1e18, nanoseconds
                        if start_us > 1e18:
                            start_s = start_us // 1_000_000_000
                            end_s = end_us // 1_000_000_000
                        elif start_us > 1e15:
                            start_s = start_us // 1_000_000
                            end_s = end_us // 1_000_000
                        else:
                            start_s = start_us
                            end_s = end_us
                        title = row["title"] or ""
                        # Skip cancelled events (flags & 1 == cancelled in some schemas)
                        flags = row["flags"] if row["flags"] else 0
                        if flags & 1:
                            continue
                        events.append(BusyInterval(start=start_s, end=end_s, summary=title))
                    except (ValueError, TypeError):
                        continue
            except sqlite3.OperationalError:
                # Table doesn't exist or schema mismatch — try alternative schema
                log.debug("calendar.sqlite_no_cal_events", db=str(db_path))

            conn.close()
        except Exception as exc:
            log.warning("calendar.sqlite_read_error", db=str(db_path), error=str(exc))
        return events

    def _parse_ics_file(self, path: Path) -> list[BusyInterval]:
        """Parse a single .ics file and extract VEVENT busy intervals."""
        events: list[BusyInterval] = []
        try:
            data = path.read_bytes()
            cal = Calendar.from_ical(data)
            for component in cal.walk():
                if component.name != "VEVENT":
                    continue
                dtstart = component.get("dtstart")
                dtend = component.get("dtend")
                duration = component.get("duration")
                summary = str(component.get("summary", ""))
                status = str(component.get("status", "")).upper()

                # Skip cancelled events
                if status == "CANCELLED":
                    continue

                # Skip transparent (free) events
                transp = str(component.get("transp", "")).upper()
                if transp == "TRANSPARENT":
                    continue

                if dtstart is None:
                    continue

                start_dt = self._to_utc_datetime(dtstart.dt)
                if start_dt is None:
                    continue

                if dtend is not None:
                    end_dt = self._to_utc_datetime(dtend.dt)
                elif duration is not None:
                    end_dt = start_dt + duration.dt
                else:
                    # Default: 1 hour
                    end_dt = start_dt + timedelta(hours=1)

                if end_dt is None:
                    continue

                # Handle recurring events — expand simple RRULE for next 30 days
                rrule = component.get("rrule")
                if rrule:
                    expanded = self._expand_rrule(start_dt, end_dt, rrule, summary)
                    events.extend(expanded)
                else:
                    events.append(BusyInterval(
                        start=int(start_dt.timestamp()),
                        end=int(end_dt.timestamp()),
                        summary=summary,
                    ))
        except Exception as exc:
            log.warning("calendar.ics_parse_error", path=str(path), error=str(exc))
        return events

    def _to_utc_datetime(self, dt) -> datetime | None:
        """Convert a date or datetime to UTC datetime."""
        from datetime import date as date_type

        if isinstance(dt, datetime):
            if dt.tzinfo is None:
                # Assume local timezone
                local_tz = datetime.now().astimezone().tzinfo or timezone.utc
                dt = dt.replace(tzinfo=local_tz)
            return dt.astimezone(timezone.utc)
        elif isinstance(dt, date_type):
            # All-day event: treat as midnight-to-midnight UTC
            return datetime(dt.year, dt.month, dt.day, tzinfo=timezone.utc)
        return None

    def _expand_rrule(
        self,
        start_dt: datetime,
        end_dt: datetime,
        rrule: dict,
        summary: str,
        horizon_days: int = 30,
    ) -> list[BusyInterval]:
        """Expand simple recurring events for the next horizon_days."""
        events: list[BusyInterval] = []
        now = datetime.now(timezone.utc)
        horizon = now + timedelta(days=horizon_days)
        duration = end_dt - start_dt

        freq = rrule.get("FREQ", [None])[0] if isinstance(rrule.get("FREQ"), list) else rrule.get("FREQ")
        count = None
        until = None

        if isinstance(rrule.get("COUNT"), list):
            count = int(rrule["COUNT"][0])
        elif rrule.get("COUNT"):
            count = int(rrule["COUNT"])

        if isinstance(rrule.get("UNTIL"), list):
            until_val = rrule["UNTIL"][0]
        else:
            until_val = rrule.get("UNTIL")
        if until_val:
            until = self._to_utc_datetime(until_val)

        interval = 1
        if isinstance(rrule.get("INTERVAL"), list):
            interval = int(rrule["INTERVAL"][0])
        elif rrule.get("INTERVAL"):
            interval = int(rrule["INTERVAL"])

        if freq == "DAILY":
            delta = timedelta(days=interval)
        elif freq == "WEEKLY":
            delta = timedelta(weeks=interval)
        elif freq == "MONTHLY":
            delta = timedelta(days=30 * interval)  # approximate
        elif freq == "YEARLY":
            delta = timedelta(days=365 * interval)
        else:
            # Unknown frequency — just return the single event
            if start_dt < horizon:
                events.append(BusyInterval(
                    start=int(start_dt.timestamp()),
                    end=int(end_dt.timestamp()),
                    summary=summary,
                ))
            return events

        current = start_dt
        generated = 0
        max_iterations = 500  # safety limit

        while current < horizon and generated < max_iterations:
            if count is not None and generated >= count:
                break
            if until is not None and current > until:
                break
            if current >= now - timedelta(days=1):  # include recent past
                events.append(BusyInterval(
                    start=int(current.timestamp()),
                    end=int((current + duration).timestamp()),
                    summary=summary,
                ))
            current += delta
            generated += 1

        return events
