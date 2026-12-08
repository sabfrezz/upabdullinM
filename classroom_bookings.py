"""Booking validation and transactional persistence for the classroom calendar."""
import argparse
import hashlib
import re
import sqlite3
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

LOCAL_ZONE = timezone(timedelta(hours=3), "МСК")
MAX_ID = (1 << 63) - 1
FORM_FIELDS = ("classroom_id", "date", "start", "end", "purpose", "participants", "comment")


class BookingProblem(Exception):
    def __init__(self, status, message, *, errors=None, reason=""):
        super().__init__(message)
        self.status = status
        self.errors = errors or {}
        self.reason = reason


def missing():
    return BookingProblem(404, "Бронь не найдена.")


def forbidden():
    return BookingProblem(403, "У вас нет прав на эту операцию.")


def as_utc(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def as_local(value):
    return datetime.fromisoformat(value).astimezone(LOCAL_ZONE)


def positive_integer(value):
    value = value.strip()
    if not re.fullmatch(r"[0-9]{1,19}", value):
        return None
    number = int(value)
    return number if 0 < number <= MAX_ID else None


@contextmanager
def database(path, *, write=False):
    mode = "rw" if write else "ro"
    uri = path.resolve().as_uri() + "?mode=" + mode
    with closing(sqlite3.connect(uri, uri=True, timeout=3)) as connection, connection:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        yield connection


def account(connection, username):
    return connection.execute(
        "SELECT id, username, role FROM account WHERE username = ?", (username,)
    ).fetchone()


def room_choices(connection):
    return connection.execute(
        "SELECT id, code, capacity, status FROM classroom ORDER BY building, room_no, id"
    ).fetchall()


def booking_list(connection, actor):
    if actor["role"] == "admin":
        return connection.execute(
            "SELECT b.*, c.code FROM booking b JOIN classroom c ON c.id=b.classroom_id "
            "WHERE b.source='request' ORDER BY b.start_utc DESC, b.id DESC"
        ).fetchall()
    return connection.execute(
        "SELECT b.*, c.code FROM booking b JOIN classroom c ON c.id=b.classroom_id "
        "WHERE b.account_id=? AND b.source='request' ORDER BY b.start_utc DESC, b.id DESC",
        (actor["id"],),
    ).fetchall()


def get_booking(connection, booking_id, actor):
    row = connection.execute(
        "SELECT b.*, c.code FROM booking b JOIN classroom c ON c.id=b.classroom_id WHERE b.id=?",
        (booking_id,),
    ).fetchone()
    if row is None:
        raise missing()
    if actor["role"] != "admin" and row["account_id"] != actor["id"]:
        raise forbidden()
    return row


def valid_actor(actor):
    if actor["role"] not in ("user", "admin"):
        raise forbidden()


def require_editable(row, now):
    if row["source"] != "request":
        raise forbidden()
    if row["status"] == "cancelled" or as_local(row["start_utc"]) <= now:
        raise BookingProblem(409, "Изменить или отменить можно только действующую будущую заявку.",
                             reason="booking_not_editable")


def revision(row):
    values = tuple(row[name] for name in (
        "id", "classroom_id", "start_utc", "end_utc", "status", "purpose",
        "participants", "comment", "cancelled_at_utc",
    ))
    return hashlib.sha256(repr(values).encode()).hexdigest()


def form_values(row=None):
    if row is None:
        return dict.fromkeys(FORM_FIELDS, "")
    start = as_local(row["start_utc"])
    end = as_local(row["end_utc"])
    return {
        "classroom_id": str(row["classroom_id"]),
        "date": start.date().isoformat(),
        "start": start.strftime("%H:%M"),
        "end": end.strftime("%H:%M"),
        "purpose": row["purpose"],
        "participants": str(row["participants"]),
        "comment": row["comment"],
    }


def parse_date(value):
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        return None
    try:
        result = date.fromisoformat(value)
    except ValueError:
        return None
    return result if 1900 <= result.year <= 9998 else None


def parse_time(value):
    if not re.fullmatch(r"[0-9]{2}:[0-9]{2}", value):
        return None
    try:
        return time.fromisoformat(value)
    except ValueError:
        return None


def validate(connection, data, now):
    errors = {}
    room_id = positive_integer(data["classroom_id"])
    room = None
    if room_id:
        room = connection.execute("SELECT id, status, capacity FROM classroom WHERE id=?", (room_id,)).fetchone()
    if room is None:
        errors["classroom_id"] = "Выберите существующую аудиторию."
    elif room["status"] != "available":
        errors["classroom_id"] = "Эта аудитория недоступна для бронирования."

    purpose = data["purpose"].strip()
    comment = data["comment"].strip()
    if not 1 <= len(purpose) <= 200:
        errors["purpose"] = "Укажите цель длиной от 1 до 200 символов."
    if len(comment) > 500:
        errors["comment"] = "Комментарий должен содержать не более 500 символов."
    participants = positive_integer(data["participants"])
    if participants is None:
        errors["participants"] = "Введите целое положительное число участников."
    elif room is not None and participants > room["capacity"]:
        errors["participants"] = f'Число участников превышает вместимость аудитории ({room["capacity"]}).'

    day = parse_date(data["date"])
    begins = parse_time(data["start"])
    finishes = parse_time(data["end"])
    if day is None:
        errors["date"] = "Выберите корректную дату."
    if begins is None:
        errors["start"] = "Укажите время начала в формате ЧЧ:ММ."
    if finishes is None:
        errors["end"] = "Укажите время окончания в формате ЧЧ:ММ."
    if day and begins is not None and finishes is not None:
        start = datetime.combine(day, begins, LOCAL_ZONE)
        end = datetime.combine(day, finishes, LOCAL_ZONE)
        if start <= now:
            errors["start"] = "Начало брони должно быть в будущем."
        if not timedelta(minutes=15) <= end - start <= timedelta(hours=12):
            errors["end"] = "Бронь длится от 15 минут до 12 часов в пределах одной даты."
    if errors:
        raise BookingProblem(400, "Проверьте выделенные поля.", errors=errors,
                             reason="validation:" + ",".join(errors))
    return room_id, as_utc(start), as_utc(end), purpose, participants, comment


def raise_on_overlap(connection, room_id, start, end, edited_id):
    conflict = connection.execute(
        "SELECT start_utc, end_utc FROM booking WHERE classroom_id=? "
        "AND status IN ('pending','active') AND start_utc<? AND end_utc>? "
        "AND id<>? ORDER BY start_utc, id LIMIT 1",
        (room_id, end, start, edited_id or 0),
    ).fetchone()
    if conflict:
        begin = as_local(conflict["start_utc"]).strftime("%H:%M")
        finish = as_local(conflict["end_utc"]).strftime("%H:%M")
        raise BookingProblem(409, f"Интервал пересекается с бронью или расписанием ({begin}–{finish}).",
                             reason="overlap")


def audit(connection, account_id, booking_id, action, at, details):
    connection.execute(
        "INSERT INTO audit_log(account_id, booking_id, action, occurred_at_utc, details) VALUES (?, ?, ?, ?, ?)",
        (account_id, booking_id, action, as_utc(at), details),
    )


def change_booking(path, actor, action, booking_id, data, now):
    valid_actor(actor)
    audit_booking_id = None
    try:
        with database(path, write=True) as connection:
            active = connection.execute(
                "SELECT 1 FROM login_session WHERE token_hash=? AND account_id=? AND expires>?",
                (actor["session_id"], actor["id"], int(now.timestamp())),
            ).fetchone()
            if active is None:
                raise BookingProblem(403, "Сеанс завершён. Войдите снова.")
            current = None
            if booking_id is not None:
                current = get_booking(connection, booking_id, actor)
                audit_booking_id = booking_id
                require_editable(current, now)
                if data.get("revision") != revision(current):
                    raise BookingProblem(409, "Заявка изменилась. Откройте её заново и проверьте данные.",
                                         reason="stale_revision")

            if action == "cancel":
                if data.get("confirm") != "yes":
                    raise BookingProblem(400, "Подтвердите отмену заявки.", reason="confirmation_required")
                if as_utc(now) < current["created_at_utc"]:
                    raise BookingProblem(409, "Время отмены раньше времени создания заявки.",
                                         reason="invalid_cancellation_time")
                connection.execute(
                    "UPDATE booking SET status='cancelled', cancelled_at_utc=? WHERE id=?",
                    (as_utc(now), booking_id),
                )
                audit(connection, actor["id"], booking_id, "cancel", now, "Отмена заявки")
            else:
                fields = validate(connection, data, now)
                raise_on_overlap(connection, *fields[:3], edited_id=booking_id)
                if action == "create":
                    cursor = connection.execute(
                        "INSERT INTO booking(classroom_id,start_utc,end_utc,purpose,participants,comment,"
                        "account_id,utc_offset_minutes,created_at_utc) VALUES (?,?,?,?,?,?,?,?,?)",
                        (*fields, actor["id"], 180, as_utc(now)),
                    )
                    booking_id = cursor.lastrowid
                    audit(connection, actor["id"], booking_id, "create", now, "Создание заявки")
                else:
                    connection.execute(
                        "UPDATE booking SET classroom_id=?, start_utc=?, end_utc=?, purpose=?, "
                        "participants=?, comment=?, status='pending', utc_offset_minutes=180 WHERE id=?",
                        (*fields, booking_id),
                    )
                    audit(connection, actor["id"], booking_id, "update", now, "Изменение и повторное согласование")
            return booking_id
    except BookingProblem as error:
        if error.reason:
            with database(path, write=True) as connection:
                audit(connection, actor["id"], audit_booking_id, "reject", now, error.reason)
        raise


def create_fixture(path):
    """Create a fresh practice database whose fixture events precede December 2026."""
    from classroom_booking_db import initialize

    initialize(path)
    with database(path, write=True) as connection:
        connection.execute("UPDATE classroom SET created_at_utc=replace(created_at_utc,'2027-03-','2026-03-')")
        connection.execute(
            "UPDATE booking SET created_at_utc=replace(created_at_utc,'2027-03-','2026-03-'), "
            "cancelled_at_utc=replace(cancelled_at_utc,'2027-03-','2026-03-')"
        )
        connection.execute("UPDATE audit_log SET occurred_at_utc=replace(occurred_at_utc,'2027-03-','2026-03-')")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Create and load a fresh CRUD practice database.")
    parser.add_argument("database", type=Path)
    create_fixture(parser.parse_args().database)

