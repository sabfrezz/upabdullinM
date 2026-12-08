"""Check sign-in, session revocation and server-side authorization with real SQLite."""
import io
import re
import secrets
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.parse import urlencode

import classroom_auth as auth
from classroom_bookings import create_fixture, database
from classroom_web_checks import LocalTransport, TestedHandler

NOW = datetime(2027, 3, 9, 12, tzinfo=timezone.utc)
NEW = "/bookings/new/"
USERS = ("ivanov_demo", "petrov_demo", "admin_demo", "head_demo")


def exchange(db, path, *, form=None, cookie="", now=NOW):
    method = "POST" if form is not None else "GET"
    lines = [f"{method} {path} HTTP/1.1", "Host: localhost", "Connection: close"]
    if cookie:
        lines.append("Cookie: " + cookie)
    payload = b""
    if form is not None:
        payload = urlencode(form).encode()
        lines.extend(("Content-Type: application/x-www-form-urlencoded", f"Content-Length: {len(payload)}"))
    channel = LocalTransport(path, method)
    channel.payload = ("\r\n".join(lines) + "\r\n\r\n").encode() + payload
    server = SimpleNamespace(database=db, booking_clock=lambda: now)
    TestedHandler(channel, ("127.0.0.1", 0), server)
    headers, _, body = bytes(channel.response).partition(b"\r\n\r\n")
    return int(headers.split()[1]), headers.decode(), body.decode()


def session_cookie(token):
    return f"{auth.SESSION_COOKIE}={token}"


def login(db, user, password, *, now=NOW):
    code, headers, body = exchange(db, "/login/", now=now)
    assert code == 200 and 'type="password"' in body
    nonce = re.search(r'name="csrf" value="([^"]+)"', body)[1]
    assert f"Set-Cookie: {auth.LOGIN_COOKIE}={nonce};" in headers
    return exchange(db, "/login/", cookie=f"{auth.LOGIN_COOKIE}={nonce}",
                    form={"username": user, "password": password, "csrf": nonce}, now=now)


def open_session(db, user, password, *, now=NOW):
    status, headers, _ = login(db, user, password, now=now)
    assert status == 303 and "Location: /classrooms/" in headers
    assert "HttpOnly; SameSite=Lax" in headers and "Max-Age=3600" in headers
    return re.search(rf"Set-Cookie: {auth.SESSION_COOKIE}=([A-Za-z0-9_-]+);", headers)[1]


def fixture(db, users=USERS):
    with redirect_stdout(io.StringIO()):
        create_fixture(db)
    passwords = {user: secrets.token_urlsafe(22) for user in users}
    for username, password in passwords.items():
        auth.provision(db, username, password)
    return passwords


def test(db):
    passwords = fixture(db)
    request = lambda path, **kwargs: exchange(db, path, **kwargs)
    for path in ("/classrooms/", "/classrooms/1/", "/bookings/1/", NEW):
        code, headers, _ = request(path)
        assert code == 303 and "Location: /login/" in headers
    assert request("/bookings/1/edit/", form={})[0] == 303
    print("PASS anonymous: protected GET and direct POST redirected to /login/")

    incorrect = secrets.token_urlsafe(22)
    for username in ("ivanov_demo", "unknown_demo"):
        code, headers, body = login(db, username, incorrect)
        assert code == 401 and "Неверный логин или пароль." in body
        assert f"Set-Cookie: {auth.SESSION_COOKIE}=" not in headers and incorrect not in body
    assert request("/login/", form={"username": "ivanov_demo", "password": passwords["ivanov_demo"]})[0] == 403
    print("PASS failed_login: generic 401; no session issued; missing login CSRF 403")

    sessions = {user: open_session(db, user, password) for user, password in passwords.items()}
    student, other, admin, head = (session_cookie(sessions[user]) for user in USERS)
    for cookie in (student, other, admin, head):
        assert request("/classrooms/", cookie=cookie)[0] == 200
    assert request("/bookings/1/", cookie=student)[0] == 200
    assert request("/bookings/1/edit/", cookie=student)[0] == 200
    assert request("/bookings/1/cancel/", cookie=student)[0] == 200
    print("PASS allowed: all authenticated roles see catalog; owner reads and opens own forms")

    before = request("/bookings/1/", cookie=student)[2]
    fake_edit = {"csrf": auth.csrf(sessions["petrov_demo"]), "purpose": "Недопустимое изменение"}
    for suffix in ("", "edit/", "cancel/"):
        assert request("/bookings/1/" + suffix, cookie=other)[0] == 403
    for suffix in ("edit/", "cancel/"):
        assert request("/bookings/1/" + suffix, cookie=other, form=fake_edit)[0] == 403
    assert request("/bookings/1/", cookie=student)[2] == before
    print("PASS ownership: foreign reads and direct edit/cancel denied 403; data unchanged")

    assert request("/bookings/1/", cookie=admin)[0] == 200
    assert request("/bookings/1/edit/", cookie=admin)[0] == 200
    assert request("/bookings/4/edit/", cookie=admin)[0] == 403
    rev = re.search(r'name="revision" value="([^"]+)"', request("/bookings/1/edit/", cookie=admin)[2])[1]
    allowed = {
        "csrf": auth.csrf(sessions["admin_demo"]), "revision": rev, "classroom_id": "1",
        "date": "2027-03-10", "start": "10:00", "end": "12:00", "purpose": "Новая учебная цель",
        "participants": "20",
    }
    assert request("/bookings/1/edit/", cookie=admin, form=allowed)[0] == 200
    assert "Новая учебная цель" in request("/bookings/1/", cookie=student)[2]
    assert "Забронировать" not in request("/classrooms/1/", cookie=head)[2]
    assert request(NEW, cookie=head)[0] == 403
    assert request(NEW, cookie=head, form={"csrf": auth.csrf(sessions["head_demo"])})[0] == 403
    print("PASS roles: admin changes another request; lesson protected; read-only role gets direct 403")

    assert request(NEW, cookie=student, form={"csrf": auth.csrf(sessions["admin_demo"])})[0] == 403
    assert request("/logout/", cookie=student)[0] == 405
    assert request("/logout/", cookie=student, form={"csrf": "invalid"})[0] == 403
    assert request("/bookings/1/", cookie=student)[0] == 200
    print("PASS csrf: token from another session rejected; GET and invalid POST do not log out")

    code, headers, _ = request("/logout/", cookie=student, form={"csrf": auth.csrf(sessions["ivanov_demo"])})
    assert code == 303 and "Location: /login/?signed-out=1" in headers
    assert f"Set-Cookie: {auth.SESSION_COOKIE}=;" in headers and "Max-Age=0" in headers
    assert request("/bookings/1/", cookie=student)[0] == 303
    assert request("/bookings/1/cancel/", cookie=student,
                   form={"csrf": auth.csrf(sessions["ivanov_demo"]), "confirm": "yes"})[0] == 303
    with database(db) as db_connection:
        assert db_connection.execute("SELECT status FROM booking WHERE id=1").fetchone()[0] == "pending"
        assert not db_connection.execute("SELECT 1 FROM login_session WHERE token_hash=?",
                                         (auth.token_hash(sessions["ivanov_demo"]),)).fetchone()
        assert not db_connection.execute("PRAGMA foreign_key_check").fetchall()
    assert request("/bookings/1/", cookie=admin)[0] == 200
    print("PASS logout: session deleted; replay of old cookie and direct POST denied; admin session remains")

    expired_at = NOW + timedelta(seconds=auth.SESSION_SECONDS)
    assert request("/classrooms/", cookie=other, now=expired_at)[0] == 303
    print("PASS expiration: cookie denied at the one-hour boundary")


if __name__ == "__main__":
    print("verified_at=" + datetime.now().astimezone().isoformat(timespec="seconds"))
    with TemporaryDirectory(prefix="classroom-auth-check-") as directory:
        test(Path(directory) / "auth.sqlite")

