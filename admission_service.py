from __future__ import annotations

import csv
import io
import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from config import DAY_SEQUENCE, PROGRAMS, PROGRAM_NAMES, SEATS
from pdf_report import build_pdf_report


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _norm(text: str) -> str:
    return "".join(char for char in text.lower().strip() if char.isalnum())


def _to_int(value: object, default: Optional[int] = None) -> Optional[int]:
    if value is None:
        return default
    text = str(value).strip()
    if not text:
        return default
    text = text.replace(",", ".")
    try:
        return int(float(text))
    except ValueError:
        return default


def _to_bool_int(value: object) -> int:
    if value is None:
        return 0
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "да", "y", "t"}:
        return 1
    return 0


PROGRAM_ALIASES = {
    "pm": "PM",
    "пм": "PM",
    "прикладнаяматематика": "PM",
    "ivt": "IVT",
    "ивт": "IVT",
    "информатикаивычислительнаятехника": "IVT",
    "itss": "ITSS",
    "итсс": "ITSS",
    "инфокоммуникационныетехнологииисистемысвязи": "ITSS",
    "ib": "IB",
    "иб": "IB",
    "информационнаябезопасность": "IB",
}


@dataclass
class ParsedFile:
    name: str
    text: str


def _extract_program_from_name(file_name: str) -> Optional[str]:
    base = file_name.replace(".", "_").replace("-", "_")
    parts = [part for part in base.split("_") if part]
    for part in parts:
        code = PROGRAM_ALIASES.get(_norm(part))
        if code:
            return code
    return None


def _read_text_file(path: Path) -> str:
    for encoding in ("utf-8-sig", "utf-8", "cp1251", "windows-1251"):
        try:
            return path.read_text(encoding=encoding)
        except UnicodeDecodeError:
            continue
    return path.read_text(encoding="utf-8", errors="replace")


class AdmissionService:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.db_path), check_same_thread=False)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON;")
        return connection

    def _ensure_schema(self) -> None:
        with self._connect() as connection:
            cursor = connection.cursor()
            cursor.executescript(
                """
                CREATE TABLE IF NOT EXISTS snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    day TEXT NOT NULL UNIQUE,
                    day_order INTEGER NOT NULL,
                    loaded_at TEXT NOT NULL,
                    source TEXT NOT NULL,
                    import_seconds REAL NOT NULL,
                    added_count INTEGER NOT NULL,
                    removed_count INTEGER NOT NULL,
                    updated_count INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS applicants (
                    applicant_id INTEGER PRIMARY KEY,
                    physics_score INTEGER NOT NULL,
                    russian_score INTEGER NOT NULL,
                    math_score INTEGER NOT NULL,
                    achievements_score INTEGER NOT NULL,
                    total_score INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS applications (
                    snapshot_id INTEGER NOT NULL,
                    applicant_id INTEGER NOT NULL,
                    consent INTEGER NOT NULL,
                    priority_pm INTEGER,
                    priority_ivt INTEGER,
                    priority_itss INTEGER,
                    priority_ib INTEGER,
                    load_date TEXT NOT NULL,
                    PRIMARY KEY (snapshot_id, applicant_id),
                    FOREIGN KEY(snapshot_id) REFERENCES snapshots(id) ON DELETE CASCADE,
                    FOREIGN KEY(applicant_id) REFERENCES applicants(applicant_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS current_state (
                    applicant_id INTEGER PRIMARY KEY,
                    consent INTEGER NOT NULL,
                    priority_pm INTEGER,
                    priority_ivt INTEGER,
                    priority_itss INTEGER,
                    priority_ib INTEGER,
                    physics_score INTEGER NOT NULL,
                    russian_score INTEGER NOT NULL,
                    math_score INTEGER NOT NULL,
                    achievements_score INTEGER NOT NULL,
                    total_score INTEGER NOT NULL,
                    load_date TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            connection.commit()

    def load_generated_day(self, day: str, generated_root: Path) -> dict:
        day_code = day.replace(".", "")
        day_dir = generated_root / f"day_{day_code}"
        if not day_dir.exists():
            raise FileNotFoundError(f"Generated directory not found: {day_dir}")

        files: List[ParsedFile] = []
        all_file = day_dir / f"applicants_all_{day_code}.csv"
        if all_file.exists():
            files.append(ParsedFile(name=all_file.name, text=_read_text_file(all_file)))
        else:
            for program in PROGRAMS:
                file_path = day_dir / f"applicants_{program}_{day_code}.csv"
                if file_path.exists():
                    files.append(ParsedFile(name=file_path.name, text=_read_text_file(file_path)))
        if not files:
            raise FileNotFoundError(f"No CSV files found in {day_dir}")
        return self.import_day(day, files, source=str(day_dir))

    def import_day(self, day: str, files: Sequence[ParsedFile], source: str = "upload") -> dict:
        if not files:
            raise ValueError("No files to import")
        if day not in DAY_SEQUENCE:
            raise ValueError(f"Unsupported day: {day}")

        started = time.perf_counter()
        records = self._parse_records(day=day, files=files)
        if not records:
            raise ValueError("Parsed zero applicant records")

        with self._lock:
            with self._connect() as connection:
                cursor = connection.cursor()

                existing_ids = {
                    row["applicant_id"]
                    for row in cursor.execute("SELECT applicant_id FROM current_state;").fetchall()
                }
                new_ids = set(records.keys())
                removed_ids = existing_ids - new_ids
                added_ids = new_ids - existing_ids
                updated_ids = new_ids & existing_ids

                if removed_ids:
                    cursor.executemany(
                        "DELETE FROM current_state WHERE applicant_id = ?;",
                        [(applicant_id,) for applicant_id in removed_ids],
                    )

                now = _now_iso()
                current_rows = [
                    (
                        record["id"],
                        record["consent"],
                        record["priority_pm"],
                        record["priority_ivt"],
                        record["priority_itss"],
                        record["priority_ib"],
                        record["physics_score"],
                        record["russian_score"],
                        record["math_score"],
                        record["achievements_score"],
                        record["total_score"],
                        record["load_date"],
                        now,
                    )
                    for record in records.values()
                ]
                cursor.executemany(
                    """
                    INSERT INTO current_state (
                        applicant_id, consent, priority_pm, priority_ivt, priority_itss, priority_ib,
                        physics_score, russian_score, math_score, achievements_score, total_score,
                        load_date, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(applicant_id) DO UPDATE SET
                        consent=excluded.consent,
                        priority_pm=excluded.priority_pm,
                        priority_ivt=excluded.priority_ivt,
                        priority_itss=excluded.priority_itss,
                        priority_ib=excluded.priority_ib,
                        physics_score=excluded.physics_score,
                        russian_score=excluded.russian_score,
                        math_score=excluded.math_score,
                        achievements_score=excluded.achievements_score,
                        total_score=excluded.total_score,
                        load_date=excluded.load_date,
                        updated_at=excluded.updated_at;
                    """,
                    current_rows,
                )

                applicant_rows = [
                    (
                        record["id"],
                        record["physics_score"],
                        record["russian_score"],
                        record["math_score"],
                        record["achievements_score"],
                        record["total_score"],
                    )
                    for record in records.values()
                ]
                cursor.executemany(
                    """
                    INSERT INTO applicants (
                        applicant_id, physics_score, russian_score, math_score, achievements_score, total_score
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(applicant_id) DO UPDATE SET
                        physics_score=excluded.physics_score,
                        russian_score=excluded.russian_score,
                        math_score=excluded.math_score,
                        achievements_score=excluded.achievements_score,
                        total_score=excluded.total_score;
                    """,
                    applicant_rows,
                )

                snapshot_row = cursor.execute(
                    "SELECT id FROM snapshots WHERE day = ?;",
                    (day,),
                ).fetchone()
                if snapshot_row is None:
                    cursor.execute(
                        """
                        INSERT INTO snapshots (
                            day, day_order, loaded_at, source, import_seconds, added_count, removed_count, updated_count
                        ) VALUES (?, ?, ?, ?, 0.0, 0, 0, 0);
                        """,
                        (day, DAY_SEQUENCE.index(day) + 1, now, source),
                    )
                    snapshot_id = int(cursor.lastrowid)
                else:
                    snapshot_id = int(snapshot_row["id"])
                    cursor.execute(
                        "DELETE FROM applications WHERE snapshot_id = ?;",
                        (snapshot_id,),
                    )

                app_rows = [
                    (
                        snapshot_id,
                        record["id"],
                        record["consent"],
                        record["priority_pm"],
                        record["priority_ivt"],
                        record["priority_itss"],
                        record["priority_ib"],
                        record["load_date"],
                    )
                    for record in records.values()
                ]
                cursor.executemany(
                    """
                    INSERT INTO applications (
                        snapshot_id, applicant_id, consent, priority_pm, priority_ivt, priority_itss, priority_ib, load_date
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    app_rows,
                )

                elapsed = time.perf_counter() - started
                cursor.execute(
                    """
                    UPDATE snapshots
                    SET loaded_at = ?, source = ?, import_seconds = ?,
                        added_count = ?, removed_count = ?, updated_count = ?
                    WHERE id = ?;
                    """,
                    (
                        now,
                        source,
                        elapsed,
                        len(added_ids),
                        len(removed_ids),
                        len(updated_ids),
                        snapshot_id,
                    ),
                )

                connection.commit()

        return {
            "day": day,
            "total_records": len(records),
            "added": len(added_ids),
            "removed": len(removed_ids),
            "updated": len(updated_ids),
            "import_seconds": round(elapsed, 4),
        }

    def clear_database(self) -> dict:
        tables = ("snapshots", "applicants", "applications", "current_state")
        with self._lock:
            with self._connect() as connection:
                cursor = connection.cursor()
                deleted = {
                    table: int(cursor.execute(f"SELECT COUNT(1) FROM {table};").fetchone()[0])
                    for table in tables
                }
                cursor.execute("DELETE FROM applications;")
                cursor.execute("DELETE FROM current_state;")
                cursor.execute("DELETE FROM snapshots;")
                cursor.execute("DELETE FROM applicants;")
                cursor.execute("DELETE FROM sqlite_sequence WHERE name = 'snapshots';")
                connection.commit()
        return {
            "cleared_at": _now_iso(),
            "deleted": deleted,
        }

    def list_loaded_days(self) -> List[dict]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT day, loaded_at, source, import_seconds, added_count, removed_count, updated_count
                FROM snapshots
                ORDER BY day_order ASC;
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def get_latest_day(self) -> Optional[str]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT day FROM snapshots ORDER BY day_order DESC LIMIT 1;"
            ).fetchone()
        return None if row is None else str(row["day"])

    def query_applicants(
        self,
        day: Optional[str] = None,
        program: str = "ALL",
        consent: str = "all",
        min_total: Optional[int] = None,
        max_total: Optional[int] = None,
        priority: Optional[int] = None,
        sort_by: str = "total_score",
        sort_dir: str = "desc",
        limit: int = 200,
        offset: int = 0,
    ) -> dict:
        selected_day = day or self.get_latest_day()
        if not selected_day:
            return {"day": None, "total": 0, "items": []}

        sort_map = {
            "id": "ap.applicant_id",
            "total_score": "a.total_score",
            "physics_score": "a.physics_score",
            "russian_score": "a.russian_score",
            "math_score": "a.math_score",
            "achievements_score": "a.achievements_score",
            "consent": "ap.consent",
            "priority": "priority_for_program",
        }
        sort_column = sort_map.get(sort_by, "a.total_score")
        sort_direction = "ASC" if str(sort_dir).lower() == "asc" else "DESC"

        where_parts = ["s.day = ?"]
        params: List[object] = [selected_day]

        priority_column = None
        if program in PROGRAMS:
            priority_column = f"ap.priority_{program.lower()}"
            where_parts.append(f"{priority_column} IS NOT NULL")
            if priority is not None:
                where_parts.append(f"{priority_column} = ?")
                params.append(priority)
        elif priority is not None:
            priority = None

        if consent in {"0", "1"}:
            where_parts.append("ap.consent = ?")
            params.append(int(consent))
        if min_total is not None:
            where_parts.append("a.total_score >= ?")
            params.append(min_total)
        if max_total is not None:
            where_parts.append("a.total_score <= ?")
            params.append(max_total)

        where_sql = " AND ".join(where_parts)
        priority_expr = "NULL" if priority_column is None else priority_column

        count_sql = f"""
            SELECT COUNT(1)
            FROM applications ap
            JOIN snapshots s ON s.id = ap.snapshot_id
            JOIN applicants a ON a.applicant_id = ap.applicant_id
            WHERE {where_sql};
        """
        data_sql = f"""
            SELECT
                ap.applicant_id AS id,
                ap.consent,
                ap.priority_pm,
                ap.priority_ivt,
                ap.priority_itss,
                ap.priority_ib,
                a.physics_score,
                a.russian_score,
                a.math_score,
                a.achievements_score,
                a.total_score,
                ap.load_date,
                {priority_expr} AS priority_for_program
            FROM applications ap
            JOIN snapshots s ON s.id = ap.snapshot_id
            JOIN applicants a ON a.applicant_id = ap.applicant_id
            WHERE {where_sql}
            ORDER BY {sort_column} {sort_direction}, ap.applicant_id ASC
            LIMIT ? OFFSET ?;
        """

        with self._connect() as connection:
            total = int(connection.execute(count_sql, params).fetchone()[0])
            rows = connection.execute(data_sql, [*params, max(1, min(limit, 1000)), max(0, offset)]).fetchall()

        items = []
        for row in rows:
            items.append(
                {
                    "id": row["id"],
                    "consent": row["consent"],
                    "priority_pm": row["priority_pm"],
                    "priority_ivt": row["priority_ivt"],
                    "priority_itss": row["priority_itss"],
                    "priority_ib": row["priority_ib"],
                    "priority_for_program": row["priority_for_program"],
                    "physics_score": row["physics_score"],
                    "russian_score": row["russian_score"],
                    "math_score": row["math_score"],
                    "achievements_score": row["achievements_score"],
                    "total_score": row["total_score"],
                    "load_date": row["load_date"],
                }
            )

        return {
            "day": selected_day,
            "total": total,
            "items": items,
        }

    def get_day_records(self, day: Optional[str]) -> List[dict]:
        selected_day = day or self.get_latest_day()
        if not selected_day:
            return []

        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT
                    ap.applicant_id AS id,
                    ap.consent,
                    ap.priority_pm,
                    ap.priority_ivt,
                    ap.priority_itss,
                    ap.priority_ib,
                    a.physics_score,
                    a.russian_score,
                    a.math_score,
                    a.achievements_score,
                    a.total_score,
                    ap.load_date
                FROM applications ap
                JOIN snapshots s ON s.id = ap.snapshot_id
                JOIN applicants a ON a.applicant_id = ap.applicant_id
                WHERE s.day = ?;
                """,
                (selected_day,),
            ).fetchall()

        return [dict(row) for row in rows]

    def calculate_admission(self, day: Optional[str]) -> dict:
        selected_day = day or self.get_latest_day()
        if not selected_day:
            return {"day": None, "programs": {}}

        records = self.get_day_records(selected_day)
        remaining = dict(SEATS)
        assigned: set[int] = set()
        admitted: Dict[str, List[dict]] = {program: [] for program in PROGRAMS}

        for priority_level in (1, 2, 3, 4):
            for program in PROGRAMS:
                key = f"priority_{program.lower()}"
                seats_left = remaining[program]
                if seats_left <= 0:
                    continue
                candidates = [
                    record
                    for record in records
                    if record["consent"] == 1
                    and record["id"] not in assigned
                    and record[key] == priority_level
                ]
                candidates.sort(key=lambda row: (-row["total_score"], row["id"]))
                selected = candidates[:seats_left]
                for row in selected:
                    assigned.add(row["id"])
                    admitted[program].append(
                        {
                            "id": row["id"],
                            "total_score": row["total_score"],
                            "priority": priority_level,
                        }
                    )
                remaining[program] -= len(selected)

        program_result: Dict[str, dict] = {}
        for program in PROGRAMS:
            admitted_list = admitted[program]
            admitted_list.sort(key=lambda row: (-row["total_score"], row["id"]))
            admitted_count = len(admitted_list)
            seats = SEATS[program]
            passing_score = admitted_list[-1]["total_score"] if admitted_count >= seats and admitted_list else None
            program_result[program] = {
                "program_name": PROGRAM_NAMES[program],
                "seats": seats,
                "admitted_count": admitted_count,
                "vacancies": max(0, seats - admitted_count),
                "passing_score": passing_score,
                "status": "OK" if passing_score is not None else "NEDOBOR",
                "admitted": admitted_list,
            }

        return {"day": selected_day, "programs": program_result}

    def get_summary(self, day: Optional[str]) -> dict:
        selected_day = day or self.get_latest_day()
        if not selected_day:
            return {
                "day": None,
                "total_unique": 0,
                "consent_yes": 0,
                "consent_no": 0,
                "program_counts": {},
                "passing": {},
            }

        records = self.get_day_records(selected_day)
        program_counts = {}
        for program in PROGRAMS:
            key = f"priority_{program.lower()}"
            program_counts[program] = sum(1 for row in records if row[key] is not None)

        consent_yes = sum(1 for row in records if row["consent"] == 1)
        consent_no = len(records) - consent_yes

        passing = self.calculate_admission(selected_day)
        passing_scores = {
            program: {
                "status": info["status"],
                "passing_score": info["passing_score"],
                "admitted_count": info["admitted_count"],
                "seats": info["seats"],
            }
            for program, info in passing["programs"].items()
        }

        return {
            "day": selected_day,
            "total_unique": len(records),
            "consent_yes": consent_yes,
            "consent_no": consent_no,
            "program_counts": program_counts,
            "passing": passing_scores,
        }

    def get_passing_dynamics(self) -> dict:
        loaded_days = {item["day"] for item in self.list_loaded_days()}
        days = list(DAY_SEQUENCE)
        series = {program: [] for program in PROGRAMS}
        labels: List[str] = []

        for day in days:
            labels.append(day)
            admission = self.calculate_admission(day) if day in loaded_days else None
            for program in PROGRAMS:
                if admission is None:
                    series[program].append(None)
                    continue
                series[program].append(admission["programs"][program]["passing_score"])

        return {"days": labels, "series": series}

    def build_report(self, day: Optional[str], output_dir: Path) -> Tuple[bytes, str]:
        selected_day = day or self.get_latest_day()
        if not selected_day:
            raise ValueError("No loaded days for report")

        admission = self.calculate_admission(selected_day)
        dynamics = self.get_passing_dynamics()
        stats = self._build_stats_table(selected_day, admission)

        output_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        file_name = f"report_{selected_day.replace('.', '')}_{stamp}.pdf"
        file_path = output_dir / file_name

        pdf_bytes = build_pdf_report(
            report_day=selected_day,
            generated_at=_now_iso(),
            admission=admission,
            dynamics=dynamics,
            stats=stats,
        )
        file_path.write_bytes(pdf_bytes)
        return pdf_bytes, file_name

    def _build_stats_table(self, day: str, admission: dict) -> dict:
        records = self.get_day_records(day)
        by_program = {}
        admitted_by_program = {
            program: admission["programs"][program]["admitted"] for program in PROGRAMS
        }

        for program in PROGRAMS:
            key = f"priority_{program.lower()}"
            priority_applications = {
                level: sum(1 for row in records if row[key] == level)
                for level in (1, 2, 3, 4)
            }
            priority_admitted = {
                level: sum(1 for row in admitted_by_program[program] if row["priority"] == level)
                for level in (1, 2, 3, 4)
            }
            total_applications = sum(1 for row in records if row[key] is not None)
            by_program[program] = {
                "program_name": PROGRAM_NAMES[program],
                "total_applications": total_applications,
                "seats": SEATS[program],
                "applications_priority_1": priority_applications[1],
                "applications_priority_2": priority_applications[2],
                "applications_priority_3": priority_applications[3],
                "applications_priority_4": priority_applications[4],
                "admitted_priority_1": priority_admitted[1],
                "admitted_priority_2": priority_admitted[2],
                "admitted_priority_3": priority_admitted[3],
                "admitted_priority_4": priority_admitted[4],
            }

        return {"day": day, "programs": by_program}

    def _parse_records(self, day: str, files: Sequence[ParsedFile]) -> Dict[int, dict]:
        all_files = [file for file in files if "all" in file.name.lower()]
        if all_files:
            return self._parse_all_records(day, all_files[0].text)
        return self._parse_program_records(day, files)

    def _parse_all_records(self, day: str, text: str) -> Dict[int, dict]:
        reader = self._iter_csv_rows(text)
        records: Dict[int, dict] = {}
        for raw_row in reader:
            parsed = self._parse_row(day=day, row=raw_row, file_program=None)
            records[parsed["id"]] = parsed
        self._normalize_record_priorities(records.values())
        return records

    def _parse_program_records(self, day: str, files: Sequence[ParsedFile]) -> Dict[int, dict]:
        records: Dict[int, dict] = {}
        for file in files:
            program_hint = _extract_program_from_name(file.name)
            reader = self._iter_csv_rows(file.text)
            for raw_row in reader:
                parsed = self._parse_row(day=day, row=raw_row, file_program=program_hint)
                applicant_id = parsed["id"]
                existing = records.get(applicant_id)
                if existing is None:
                    records[applicant_id] = parsed
                    continue

                existing["consent"] = max(existing["consent"], parsed["consent"])
                for field in (
                    "physics_score",
                    "russian_score",
                    "math_score",
                    "achievements_score",
                    "total_score",
                ):
                    if parsed[field] is not None:
                        existing[field] = parsed[field]
                for program in PROGRAMS:
                    key = f"priority_{program.lower()}"
                    if parsed[key] is not None:
                        existing[key] = parsed[key]

        self._normalize_record_priorities(records.values())
        return records

    def _parse_row(self, day: str, row: Dict[str, object], file_program: Optional[str]) -> dict:
        normalized = {(_norm(key) if key else ""): value for key, value in row.items()}

        applicant_id = _to_int(
            self._pick(normalized, ["id", "ид", "абитуриентid", "applicantid"])
        )
        if applicant_id is None:
            raise ValueError("CSV row does not contain valid ID")

        consent = _to_bool_int(
            self._pick(normalized, ["consent", "согласие", "согласиеназачисление"])
        )

        record = {
            "id": applicant_id,
            "consent": consent,
            "priority_pm": None,
            "priority_ivt": None,
            "priority_itss": None,
            "priority_ib": None,
            "physics_score": _to_int(
                self._pick(
                    normalized,
                    ["physicsict", "physics", "баллфизикаикт", "баллфизика", "балликт"],
                ),
                default=0,
            ),
            "russian_score": _to_int(
                self._pick(normalized, ["russian", "баллрусскийязык", "баллрусский"]),
                default=0,
            ),
            "math_score": _to_int(
                self._pick(normalized, ["math", "баллматематика"]),
                default=0,
            ),
            "achievements_score": _to_int(
                self._pick(
                    normalized,
                    ["achievements", "achievement", "баллзаиндивидуальныедостижения"],
                ),
                default=0,
            ),
            "total_score": _to_int(
                self._pick(normalized, ["total", "totalscore", "суммабаллов"]),
                default=None,
            ),
            "load_date": self._pick(normalized, ["loaddate", "датазагрузки", "date"])
            ,
        }

        per_program_priorities = {
            "PM": _to_int(self._pick(normalized, ["prioritypm", "приоритетпм"])),
            "IVT": _to_int(self._pick(normalized, ["priorityivt", "приоритетивт"])),
            "ITSS": _to_int(self._pick(normalized, ["priorityitss", "приоритетитсс"])),
            "IB": _to_int(self._pick(normalized, ["priorityib", "приоритетиб"])),
        }
        if any(value is not None for value in per_program_priorities.values()):
            for program, value in per_program_priorities.items():
                record[f"priority_{program.lower()}"] = value
        else:
            self._parse_priority_order_columns(normalized, record)

        generic_priority = _to_int(self._pick(normalized, ["priority", "приоритет"]))
        if generic_priority is not None:
            program = file_program
            if program is None:
                raw_program = self._pick(
                    normalized, ["program", "оп", "направление", "образовательнаяпрограмма"]
                )
                if raw_program:
                    program = PROGRAM_ALIASES.get(_norm(str(raw_program)))
            if program in PROGRAMS:
                record[f"priority_{program.lower()}"] = generic_priority

        if record["total_score"] is None:
            record["total_score"] = (
                record["physics_score"]
                + record["russian_score"]
                + record["math_score"]
                + record["achievements_score"]
            )

        return record

    def _parse_priority_order_columns(self, normalized: Dict[str, object], record: dict) -> None:
        priority_columns = [
            self._pick(normalized, ["priority1", "приоритет1"]),
            self._pick(normalized, ["priority2", "приоритет2"]),
            self._pick(normalized, ["priority3", "приоритет3"]),
            self._pick(normalized, ["priority4", "приоритет4"]),
        ]
        for idx, value in enumerate(priority_columns, start=1):
            if value is None:
                continue
            program = PROGRAM_ALIASES.get(_norm(str(value)))
            if not program:
                continue
            record[f"priority_{program.lower()}"] = idx

    def _normalize_record_priorities(self, records: Iterable[dict]) -> None:
        for record in records:
            selected = []
            for program in PROGRAMS:
                key = f"priority_{program.lower()}"
                value = _to_int(record.get(key))
                if value is not None:
                    value = max(1, min(4, value))
                    selected.append((program, value))
                record[key] = None

            if not selected:
                continue

            selected.sort(key=lambda item: (item[1], item[0]))
            used = {}
            next_priority = 1
            for program, _old in selected:
                used[program] = next_priority
                next_priority += 1
            for program, value in used.items():
                record[f"priority_{program.lower()}"] = value

    def _iter_csv_rows(self, text: str) -> csv.DictReader:
        sample = text[:4096]
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        return csv.DictReader(io.StringIO(text), dialect=dialect)

    def _pick(self, normalized: Dict[str, object], keys: Sequence[str]) -> Optional[object]:
        for key in keys:
            value = normalized.get(_norm(key))
            if value is None:
                continue
            if str(value).strip() == "":
                continue
            return value
        return None


def parsed_files_from_payload(payload: dict) -> List[ParsedFile]:
    files_payload = payload.get("files", [])
    files: List[ParsedFile] = []
    for item in files_payload:
        name = str(item.get("name", "")).strip()
        text = str(item.get("text", ""))
        if name and text:
            files.append(ParsedFile(name=name, text=text))
    return files


def json_dump(data: object) -> bytes:
    return json.dumps(data, ensure_ascii=False).encode("utf-8")
