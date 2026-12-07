"""HTTP handler and SQLite checks for practice 5. All databases are temporary."""
import base64
import io
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.parse import urlencode

from classroom_bookings import create_fixture, database
from classroom_web_checks import LocalTransport, TestedHandler

NOW = datetime(2027, 3, 9, 12, tzinfo=timezone.utc)
TEST_PASSWORD = "only-used-by-the-tests"
TOKEN = "only-used-by-the-tests-csrf"
NEW = "/bookings/new/"
VALID = {
    "classroom_id": "1", "date": "2027-03-10", "start": "15:00", "end": "16:00",
    "purpose": "Разбор задач", "participants": "18", "comment": "Нужен проектор",
}


def request(db, path, status, *, form=None, username="ivanov_demo", terms=()):
    method = "POST" if form is not None else "GET"
    lines = [f"{method} {path} HTTP/1.1", "Host: localhost", "Connection: close"]
    if username:
        credentials = f"{username}:{TEST_PASSWORD}".encode()
        lines.append("Authorization: Basic " + base64.b64encode(credentials).decode())
    payload = b""
    if form is not None:
        payload = urlencode(form).encode()
        lines.extend(("Content-Type: application/x-www-form-urlencoded", f"Content-Length: {len(payload)}"))
    channel = LocalTransport(path, method)
    channel.payload = ("\r\n".join(lines) + "\r\n\r\n").encode() + payload
    server = SimpleNamespace(
        database=db, booking_user=username or "ivanov_demo",
        booking_credentials=f"{username or 'ivanov_demo'}:{TEST_PASSWORD}".encode(),
        booking_csrf=TOKEN, booking_clock=lambda: NOW,
    )
    TestedHandler(channel, ("127.0.0.1", 0), server)
    headers, _, body = bytes(channel.response).partition(b"\r\n\r\n")
    actual = int(headers.split()[1])
    html = body.decode()
    if status is not None:
        assert actual == status, (method, path, actual, status, html)
    for term in terms:
        assert term in html, (path, term)
    return actual, headers.decode(), html


def token_from(html):
    return re.search(r'name="revision" value="([a-f0-9]+)"', html)[1]


def rows(db):
    with database(db) as connection:
        return [tuple(row) for row in connection.execute("SELECT * FROM booking ORDER BY id")]


def audit_for(db, booking_id):
    with database(db) as connection:
        return [row[0] for row in connection.execute(
            "SELECT action FROM audit_log WHERE booking_id=? ORDER BY id", (booking_id,)
        )]


def test(root):
    db = root / "booking_crud.sqlite"
    with redirect_stdout(io.StringIO()):
        create_fixture(db)
    baseline = rows(db)
    assert len(baseline) == 10
    form = {**VALID, "csrf": TOKEN}

    _, headers, _ = request(db, NEW, 401, username=None)
    assert "WWW-Authenticate: Basic" in headers
    request(db, NEW, 403, form={**form, "csrf": "wrong"})
    request(db, "/bookings/my/", 403, username="head_demo")
    assert rows(db) == baseline
    print("PASS auth: anonymous 401, invalid CSRF and head scope 403")

    request(db, NEW + "?classroom_id=1&date=2027-03-10", 200,
            terms=('value="1" selected', 'value="2027-03-10"', 'for="participants"'))
    _, headers, _ = request(db, NEW, 201, form=form, terms=("Заявка создана",))
    location = re.search(r"Location: (/bookings/[0-9]+/)", headers)[1]
    booking_id = int(location.split("/")[2])
    request(db, location, 200, terms=("Разбор задач", "18", "Ожидает подтверждения", "15:00–16:00"))
    request(db, "/bookings/my/", 200, terms=(location, "Разбор задач"))
    assert audit_for(db, booking_id) == ["create"]
    print(f"PASS create_read: POST 201, then GET 200 for {location} and own list; create logged")

    snapshot = rows(db)
    for changes, term in (
        ({"purpose": ""}, "Укажите цель"),
        ({"participants": "девять"}, "целое положительное число"),
        ({"participants": "41"}, "превышает вместимость"),
        ({"classroom_id": "999"}, "существующую аудиторию"),
        ({"classroom_id": "6"}, "аудитория недоступна"),
        ({"end": "15:05"}, "от 15 минут до 12 часов"),
        ({"start": "01:00", "end": "14:00"}, "от 15 минут до 12 часов"),
        ({"date": "2027-02-31"}, "корректную дату"),
        ({"date": "2027-03-08"}, "должно быть в будущем"),
    ):
        request(db, NEW, 400, form={**form, **changes}, terms=(term, "Нужен проектор"))
    assert rows(db) == snapshot
    print("PASS validation: 9 bad submissions returned 400; valid comment survived; rows unchanged")

    for start, end, expected in (("11:00", "13:00", "10:00–12:00"), ("14:15", "14:45", "14:00–15:00")):
        request(db, NEW, 409, form={**form, "start": start, "end": end}, terms=(
            "Интервал пересекается", expected, "Разбор задач", 'value="18"', "Нужен проектор",
        ))
    assert rows(db) == snapshot
    with database(db) as connection:
        rejects = connection.execute(
            "SELECT count(*) FROM audit_log WHERE action='reject' AND details='overlap'"
        ).fetchone()[0]
        assert rejects == 2
    print("PASS rule: booking and lesson conflicts 409; valid inputs retained; both rejects logged")

    edit = location + "edit/"
    _, _, edit_html = request(db, edit, 200, terms=('value="15:00"', 'value="Разбор задач"'))
    old_revision = token_from(edit_html)
    _, _, edited = request(db, edit, 200, form={
        **form, "purpose": "Семинар с проектором", "start": "16:00", "end": "17:00",
        "revision": old_revision,
    }, terms=("Изменения сохранены", "Семинар с проектором"))
    request(db, location, 200, terms=("Семинар с проектором", "16:00–17:00", "Ожидает подтверждения"))
    assert audit_for(db, booking_id) == ["create", "update"]
    snapshot = rows(db)
    request(db, edit, 409, form={**form, "revision": old_revision}, terms=("Заявка изменилась",))
    assert rows(db) == snapshot and "Изменения сохранены" in edited
    print("PASS edit_reload: 200 then GET verifies values and pending; stale form returned 409")

    _, _, existing_form = request(db, "/bookings/1/edit/", 200, terms=('value="10:00"',))
    request(db, "/bookings/1/edit/", 200, form={
        **form, "start": "10:00", "end": "12:00", "revision": token_from(existing_form),
    }, terms=("снова ожидает подтверждения",))
    request(db, "/bookings/1/", 200, terms=("10:00–12:00", "Ожидает подтверждения"))
    print("PASS edit_active: existing active booking became pending; self and adjacent interval accepted")

    request(db, edit, 403, username="petrov_demo")
    request(db, location + "cancel/", 403, username="petrov_demo")
    request(db, "/bookings/4/edit/", 403, username="admin_demo")
    request(db, edit, 200, username="admin_demo")
    request(db, "/bookings/999999/", 404)
    print("PASS rights: foreign edit/cancel 403, lesson edit 403, admin access 200, absent booking 404")

    cancel = location + "cancel/"
    previous = rows(db)
    _, _, cancellation = request(db, cancel, 200, terms=("Подтвердить отмену", "Оставить бронь"))
    assert rows(db) == previous
    rev = token_from(cancellation)
    request(db, cancel, 400, form={"csrf": TOKEN, "revision": rev}, terms=("Подтвердите отмену",))
    assert rows(db) == previous
    request(db, cancel, 200, form={"csrf": TOKEN, "revision": rev, "confirm": "yes"},
            terms=("Интервал освобождён",))
    request(db, location, 200, terms=("Отменена", "Семинар с проектором"))
    assert audit_for(db, booking_id) == ["create", "update", "reject", "reject", "cancel"]
    with database(db) as connection:
        row = connection.execute("SELECT status, cancelled_at_utc FROM booking WHERE id=?", (booking_id,)).fetchone()
        assert tuple(row) == ("cancelled", "2027-03-09T12:00:00Z")
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
    request(db, NEW, 201, form={**form, "start": "16:00", "end": "17:00"})
    print("PASS cancel: GET unchanged, confirmation required, GET retained cancelled record and audit; interval reused")

    concurrent = {**form, "date": "2027-03-13", "start": "10:00", "end": "11:00"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: request(db, NEW, None, form=concurrent)[0], range(2)))
    assert sorted(responses) == [201, 409]
    print("PASS sqlite_race: simultaneous submissions returned one 201 and one 409")


if __name__ == "__main__":
    print("verified_at=" + datetime.now().astimezone().isoformat(timespec="seconds"))
    with TemporaryDirectory(prefix="classroom-crud-check-") as directory:
        test(Path(directory))

