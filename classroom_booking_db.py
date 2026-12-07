"""Classroom booking, practice 3. Python 3.12+, SQLite 3.37+."""
import argparse
import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

VERSION = "3.0.0"
TABLES = ("account", "classroom", "booking", "audit_log")
SCHEMA = """
CREATE TABLE account (
    id INTEGER PRIMARY KEY,
    username TEXT NOT NULL UNIQUE CHECK (length(trim(username)) > 0),
    role TEXT NOT NULL CHECK (role IN ('user', 'admin', 'head'))
) STRICT;

CREATE TABLE classroom (
    id INTEGER PRIMARY KEY,
    code TEXT NOT NULL UNIQUE CHECK (length(trim(code)) > 0),
    building TEXT NOT NULL CHECK (length(trim(building)) > 0),
    room_no TEXT NOT NULL CHECK (length(trim(room_no)) > 0),
    capacity INTEGER NOT NULL CHECK (capacity > 0),
    room_type TEXT NOT NULL CHECK (length(trim(room_type)) > 0),
    facilities TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'available'
        CHECK (status IN ('available', 'unavailable')),
    created_at_utc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
        CHECK (strftime('%Y-%m-%dT%H:%M:%SZ', created_at_utc) IS created_at_utc),
    UNIQUE (building, room_no)
) STRICT;

CREATE TABLE booking (
    id INTEGER PRIMARY KEY,
    classroom_id INTEGER NOT NULL REFERENCES classroom(id) ON DELETE RESTRICT,
    account_id INTEGER NOT NULL REFERENCES account(id) ON DELETE RESTRICT,
    start_utc TEXT NOT NULL
        CHECK (strftime('%Y-%m-%dT%H:%M:%SZ', start_utc) IS start_utc),
    end_utc TEXT NOT NULL
        CHECK (strftime('%Y-%m-%dT%H:%M:%SZ', end_utc) IS end_utc),
    utc_offset_minutes INTEGER NOT NULL CHECK (utc_offset_minutes BETWEEN -840 AND 840),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'active', 'cancelled')),
    purpose TEXT NOT NULL CHECK (length(trim(purpose)) > 0),
    participants INTEGER NOT NULL CHECK (participants > 0),
    source TEXT NOT NULL DEFAULT 'request' CHECK (source IN ('request', 'lesson')),
    comment TEXT NOT NULL DEFAULT '',
    created_at_utc TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ','now'))
        CHECK (strftime('%Y-%m-%dT%H:%M:%SZ', created_at_utc) IS created_at_utc),
    cancelled_at_utc TEXT
        CHECK (cancelled_at_utc IS NULL OR
               strftime('%Y-%m-%dT%H:%M:%SZ', cancelled_at_utc) IS cancelled_at_utc),
    CONSTRAINT booking_duration CHECK (
        unixepoch(end_utc) - unixepoch(start_utc) BETWEEN 900 AND 43200
    ),
    CONSTRAINT booking_same_local_day CHECK (
        date(start_utc, printf('%+d minutes', utc_offset_minutes)) IS
        date(end_utc, printf('%+d minutes', utc_offset_minutes))
        AND date(start_utc, printf('%+d minutes', utc_offset_minutes)) IS NOT NULL
    ),
    CONSTRAINT booking_cancellation_date CHECK (
        (status = 'cancelled') = (cancelled_at_utc IS NOT NULL)
        AND (cancelled_at_utc IS NULL OR cancelled_at_utc >= created_at_utc)
    ),
    CONSTRAINT lesson_status CHECK (source <> 'lesson' OR status = 'active')
) STRICT;

CREATE TABLE audit_log (
    id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES account(id) ON DELETE RESTRICT,
    booking_id INTEGER REFERENCES booking(id) ON DELETE RESTRICT,
    action TEXT NOT NULL CHECK (action IN ('create', 'confirm', 'update', 'cancel', 'reject')),
    occurred_at_utc TEXT NOT NULL
        CHECK (strftime('%Y-%m-%dT%H:%M:%SZ', occurred_at_utc) IS occurred_at_utc),
    details TEXT NOT NULL CHECK (length(trim(details)) > 0),
    CONSTRAINT audit_booking_required CHECK (action = 'reject' OR booking_id IS NOT NULL)
) STRICT;

CREATE INDEX booking_blocking_intervals
    ON booking (classroom_id, start_utc, end_utc) WHERE status IN ('pending', 'active');
CREATE INDEX booking_by_classroom ON booking (classroom_id);
CREATE INDEX booking_by_account ON booking (account_id);
CREATE INDEX audit_by_booking ON audit_log (booking_id);
CREATE INDEX audit_by_account ON audit_log (account_id);

CREATE TRIGGER classroom_capacity_update
BEFORE UPDATE OF capacity ON classroom
WHEN EXISTS (
    SELECT 1 FROM booking
    WHERE classroom_id = OLD.id AND status IN ('pending', 'active')
          AND participants > NEW.capacity
)
BEGIN
    SELECT RAISE(ABORT, 'classroom_capacity_for_existing_booking');
END;
"""

BOOKING_GUARD = """
BEGIN
    SELECT RAISE(ABORT, 'booking_classroom_unavailable')
    WHERE NEW.status IN ('pending', 'active')
      AND (SELECT status FROM classroom WHERE id = NEW.classroom_id) = 'unavailable';

    SELECT RAISE(ABORT, 'booking_capacity')
    WHERE NEW.participants > (SELECT capacity FROM classroom WHERE id = NEW.classroom_id);

    SELECT RAISE(ABORT, 'booking_interval_overlap')
    WHERE NEW.status IN ('pending', 'active') AND EXISTS (
        SELECT 1 FROM booking AS existing
        WHERE existing.classroom_id = NEW.classroom_id
          AND existing.status IN ('pending', 'active')
          AND NEW.start_utc < existing.end_utc AND NEW.end_utc > existing.start_utc
          {exclude_current}
    );
END;
"""

for operation, exclude_current in (("INSERT", ""), ("UPDATE", "AND existing.id <> OLD.id")):
    SCHEMA += (
        f"\nCREATE TRIGGER booking_validate_{operation.lower()} "
        f"BEFORE {operation} ON booking\n"
        + BOOKING_GUARD.format(exclude_current=exclude_current)
    )

ACCOUNTS = [
    (1, "ivanov_demo", "user"), (2, "petrov_demo", "user"),
    (3, "admin_demo", "admin"), (4, "head_demo", "head"),
]
CLASSROOMS = [
    (1, "А-101", "А", "101", 40, "Лекционная", "Проектор", "available"),
    (2, "Б-202", "Б", "202", 24, "Семинарская", "Доска", "available"),
    (3, "В-305", "В", "305", 20, "Компьютерный класс", "20 компьютеров", "available"),
    (4, "А-102", "А", "102", 30, "Семинарская", "Экран", "available"),
    (5, "Б-204", "Б", "204", 18, "Лаборатория", "Стенды", "available"),
    (6, "В-306", "В", "306", 35, "Лекционная", "Проектор", "unavailable"),
]
# All intervals below use UTC. Local time for this fixture is UTC+03:00.
BOOKINGS = [
    (1, 1, 1, "10", "07:00", "09:00", "active", "Семинар", 20, "request"),
    (2, 1, 2, "10", "09:00", "11:00", "pending", "Клуб проектов", 18, "request"),
    (3, 1, 2, "10", "07:00", "09:00", "cancelled", "Консультация", 12, "request"),
    (4, 1, 3, "10", "11:00", "12:00", "active", "Занятие по расписанию", 28, "lesson"),
    (5, 2, 2, "10", "07:00", "09:00", "active", "Разбор задач", 22, "request"),
    (6, 3, 3, "10", "07:00", "09:00", "active", "Лабораторная работа", 20, "lesson"),
    (7, 4, 1, "10", "06:00", "07:30", "pending", "Групповая консультация", 10, "request"),
    (8, 5, 3, "11", "07:30", "09:00", "active", "Практическое занятие", 16, "lesson"),
    (9, 2, 1, "11", "10:00", "11:00", "pending", "Собрание группы", 16, "request"),
    (10, 4, 2, "12", "06:30", "08:00", "cancelled", "Работа над проектом", 8, "request"),
]
BOOKING_INSERT = """
INSERT INTO booking (
    id, classroom_id, account_id, start_utc, end_utc, utc_offset_minutes,
    status, purpose, participants, source, created_at_utc, cancelled_at_utc
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""
CREATED = "2027-03-01T08:00:00Z"


def timestamp(day, time):
    return f"2027-03-{day}T{time}:00Z"


def seed(connection):
    connection.executemany("INSERT INTO account VALUES (?, ?, ?)", ACCOUNTS)
    connection.executemany(
        "INSERT INTO classroom VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(*room, CREATED) for room in CLASSROOMS],
    )
    bookings = []
    audit = []
    for booking_id, room, account, day, begins, ends, status, purpose, count, source in BOOKINGS:
        cancelled_at = timestamp("03", "08:00") if status == "cancelled" else None
        first_status = "pending" if source == "request" else status
        # Заявка №1 занимает интервал после отмены заявки №3.
        created_at = timestamp("03", "09:00") if booking_id == 1 else CREATED
        bookings.append((
            booking_id, room, account, timestamp(day, begins), timestamp(day, ends),
            180, first_status, purpose, count, source, created_at, None,
        ))
        audit.append((account, booking_id, "create", created_at, f"Создание: {purpose}"))
        if cancelled_at:
            audit.append((account, booking_id, "cancel", cancelled_at, "Отмена заявления"))
        elif status == "active" and source == "request":
            audit.append((3, booking_id, "confirm", timestamp("04", "08:00"), "Подтверждена"))
    # Сначала создаём и отменяем неактуальные брони, затем добавляем замещающие.
    cancelled = {item[0] for item in BOOKINGS if item[6] == "cancelled"}
    connection.executemany(BOOKING_INSERT, (row for row in bookings if row[0] in cancelled))
    connection.executemany(
        "UPDATE booking SET status='cancelled', cancelled_at_utc=? WHERE id=?",
        ((at, booking_id) for _, booking_id, action, at, _ in audit if action == "cancel"),
    )
    connection.executemany(BOOKING_INSERT, (row for row in bookings if row[0] not in cancelled))
    connection.executemany(
        "UPDATE booking SET status='active' WHERE id=?",
        ((booking_id,) for _, booking_id, action, _, _ in audit if action == "confirm"),
    )
    audit.append((2, None, "reject", timestamp("05", "08:00"), "А-101: пересечение 10:00–12:00 UTC+03"))
    connection.executemany(
        "INSERT INTO audit_log(account_id, booking_id, action, occurred_at_utc, details) VALUES (?, ?, ?, ?, ?)",
        sorted(audit, key=lambda event: event[3]),
    )


def connect(path):
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True)
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


def snapshot(connection):
    return {
        table: connection.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
        for table in TABLES
    }


def summarize(connection, path):
    state = snapshot(connection)
    print(f"database={path.absolute()}")
    print(f"script={VERSION}; sqlite={sqlite3.sqlite_version}; foreign_keys="
          f"{connection.execute('PRAGMA foreign_keys').fetchone()[0]}")
    for table, rows in state.items():
        print(f"{table}={len(rows)}")
    print(f"domain_records={sum(len(state[table]) for table in TABLES[1:])}")
    encoded = json.dumps(state, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    print("data_sha256=" + hashlib.sha256(encoded).hexdigest())


def initialize(path):
    # Exclusive creation protects any existing database, including one created concurrently.
    if sqlite3.sqlite_version_info < (3, 37, 0):
        raise SystemExit("SQLite 3.37 or newer is required.")
    try:
        path.touch(exist_ok=False)
    except FileExistsError as error:
        raise SystemExit(f"Refusing to overwrite an existing file: {path}") from error
    with closing(connect(path)) as connection, connection:
        connection.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
        seed(connection)
        if connection.execute("PRAGMA foreign_key_check").fetchall():
            raise RuntimeError("Seed data failed its foreign key check")
        summarize(connection, path)


def verify(path):
    with closing(connect(path)) as connection:
        baseline = snapshot(connection)
        if tuple(map(len, baseline.values())) != (4, 6, 10, 15):
            raise RuntimeError("Use a fresh practice database created by the init command.")
        summarize(connection, path)
        integrity = connection.execute("PRAGMA integrity_check").fetchall()
        foreign_key_issues = connection.execute("PRAGMA foreign_key_check").fetchall()
        if integrity != [("ok",)] or foreign_key_issues:
            raise RuntimeError((integrity, foreign_key_issues))
        print("PASS integrity_check: ok")
        print("PASS foreign_key_check: 0 violations")

        def insert(room, begins, ends, participants=9, day="10"):
            return BOOKING_INSERT, (
                100, room, 1, timestamp(day, begins), timestamp(day, ends),
                180, "pending", "Проверка", participants, "request", CREATED, None,
            )

        def probe(name, statement, params=(), expected=None):
            connection.execute("SAVEPOINT practice_probe")
            try:
                connection.execute(statement, params)
            except sqlite3.IntegrityError as error:
                if expected is None or expected not in str(error):
                    raise
                print(f"PASS {name}: rejected ({error})")
            else:
                if expected is not None:
                    raise RuntimeError(f"{name}: accepted, expected {expected}")
                print(f"PASS {name}: accepted")
            finally:
                connection.execute("ROLLBACK TO practice_probe")
                connection.execute("RELEASE practice_probe")

        probe("valid_free_interval", *insert(1, "12:00", "13:00"))
        probe("adjacent_interval", *insert(1, "06:00", "07:00"))
        probe("parallel_different_rooms", *insert(4, "07:30", "09:00"))
        probe("cancelled_does_not_block", *insert(4, "06:30", "08:00", day="12"))
        probe("broken_foreign_key", *insert(999, "12:00", "13:00"),
              expected="FOREIGN KEY constraint failed")
        probe("duplicate_classroom_code",
              "UPDATE classroom SET code='А-101' WHERE id=2",
              expected="UNIQUE constraint failed: classroom.code")
        probe("duplicate_building_and_number",
              "UPDATE classroom SET building='А', room_no='101' WHERE id=2",
              expected="UNIQUE constraint failed: classroom.building, classroom.room_no")
        probe("duration_limit", *insert(1, "12:00", "12:05"), expected="booking_duration")
        probe("across_local_midnight", *insert(1, "20:30", "21:30"),
              expected="booking_same_local_day")
        probe("room_capacity", *insert(1, "12:00", "13:00", participants=41),
              expected="booking_capacity")
        probe("capacity_reduction", "UPDATE classroom SET capacity=19 WHERE id=1",
              expected="classroom_capacity_for_existing_booking")
        probe("unavailable_classroom", *insert(6, "12:00", "13:00"),
              expected="booking_classroom_unavailable")
        probe("pending_lesson", "UPDATE booking SET status='pending' WHERE id=4",
              expected="lesson_status")
        probe("overlapping_booking", *insert(1, "08:00", "10:00"),
              expected="booking_interval_overlap")
        probe("overlapping_lesson", *insert(1, "11:15", "11:45"),
              expected="booking_interval_overlap")
        probe("overlap_on_update", "UPDATE booking SET start_utc=? WHERE id=2",
              (timestamp("10", "08:30"),), expected="booking_interval_overlap")
        probe("delete_referenced_classroom", "DELETE FROM classroom WHERE id=1",
              expected="FOREIGN KEY constraint failed")
        probe("delete_audited_booking", "DELETE FROM booking WHERE id=1",
              expected="FOREIGN KEY constraint failed")
        if snapshot(connection) != baseline:
            raise RuntimeError("Verification changed the seed data")
        print("PASS verification_rollback: dataset unchanged")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("command", choices=("init", "verify"))
    parser.add_argument("database", type=Path)
    args = parser.parse_args()
    print("started_local=" + datetime.now().astimezone().isoformat(timespec="seconds"))
    command = initialize if args.command == "init" else verify
    command(args.database)
    print("finished_local=" + datetime.now().astimezone().isoformat(timespec="seconds"))


if __name__ == "__main__":
    main()

