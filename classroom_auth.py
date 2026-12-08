"""Local sign-in and database-backed sessions for the classroom application."""
import argparse
import getpass
import hashlib
import hmac
import re
import secrets
from http.cookies import CookieError, SimpleCookie
from pathlib import Path

from classroom_bookings import account, database

SESSION_COOKIE = "classroom_session"
LOGIN_COOKIE = "classroom_login"
SESSION_SECONDS = 3600
LOGIN_SECONDS = 600
ROUNDS = 600_000
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
DUMMY_SALT = bytes(16)
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS account_password (
        account_id INTEGER PRIMARY KEY REFERENCES account(id) ON DELETE CASCADE,
        salt BLOB NOT NULL,
        verifier BLOB NOT NULL
    ) STRICT""",
    """CREATE TABLE IF NOT EXISTS login_session (
        token_hash TEXT PRIMARY KEY NOT NULL,
        account_id INTEGER NOT NULL REFERENCES account(id) ON DELETE CASCADE,
        expires INTEGER NOT NULL
    ) STRICT""",
    "CREATE INDEX IF NOT EXISTS login_session_account ON login_session(account_id)",
    "CREATE INDEX IF NOT EXISTS login_session_expiration ON login_session(expires)",
)


def install(path):
    with database(path, write=True) as db:
        for statement in SCHEMA:
            db.execute(statement)


def derive(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ROUNDS)


def provision(path, username, password):
    if not 12 <= len(password) <= 256:
        raise ValueError("Пароль должен содержать от 12 до 256 символов.")
    salt = secrets.token_bytes(16)
    verifier = derive(password, salt)
    install(path)
    with database(path, write=True) as db:
        user = account(db, username)
        if user is None:
            raise ValueError("Учётная запись не найдена.")
        db.execute(
            "INSERT INTO account_password VALUES (?,?,?) "
            "ON CONFLICT(account_id) DO UPDATE SET salt=excluded.salt, verifier=excluded.verifier",
            (user["id"], salt, verifier),
        )
        db.execute("DELETE FROM login_session WHERE account_id=?", (user["id"],))


def cookie_value(header, name):
    cookies = SimpleCookie()
    try:
        cookies.load(header)
    except CookieError:
        return ""
    value = cookies[name].value if name in cookies else ""
    return value if TOKEN.fullmatch(value) else ""


def cookie(name, value, max_age):
    return f"{name}={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax"


def new_token():
    return secrets.token_urlsafe(32)


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def csrf(token):
    return token_hash("csrf:" + token)


def matches(expected, actual):
    return bool(expected) and hmac.compare_digest(expected.encode(), actual.encode())


def sign_in(path, username, password, previous, now):
    if len(username) > 80 or len(password) > 256:
        return None
    with database(path) as db:
        credentials = db.execute(
            "SELECT account.id, salt, verifier FROM account JOIN account_password "
            "ON account.id=account_password.account_id WHERE username=?",
            (username,),
        ).fetchone()
    salt = credentials["salt"] if credentials else DUMMY_SALT
    candidate = derive(password, salt)
    expected = credentials["verifier"] if credentials else bytes(32)
    if not hmac.compare_digest(candidate, expected) or credentials is None:
        return None
    token = new_token()
    with database(path, write=True) as db:
        current = db.execute("SELECT verifier FROM account_password WHERE account_id=?",
                             (credentials["id"],)).fetchone()
        if current is None or not hmac.compare_digest(candidate, current["verifier"]):
            return None
        db.execute("DELETE FROM login_session WHERE expires<=? OR token_hash=?",
                   (now, token_hash(previous)))
        db.execute("INSERT INTO login_session VALUES (?,?,?)",
                   (token_hash(token), credentials["id"], now + SESSION_SECONDS))
    return token


def actor(path, token, now):
    if not token:
        return None
    with database(path) as db:
        return db.execute(
            "SELECT account.id, account.username, account.role, s.token_hash AS session_id "
            "FROM login_session s JOIN account ON s.account_id=account.id "
            "WHERE s.token_hash=? AND s.expires>?", (token_hash(token), now),
        ).fetchone()


def sign_out(path, token):
    with database(path, write=True) as db:
        db.execute("DELETE FROM login_session WHERE token_hash=?", (token_hash(token),))


def main():
    parser = argparse.ArgumentParser(description="Set a password for an existing local practice account.")
    parser.add_argument("database", type=Path)
    parser.add_argument("username")
    args = parser.parse_args()
    password = getpass.getpass("Новый пароль: ")
    if password != getpass.getpass("Повторите пароль: "):
        parser.error("Пароли не совпадают.")
    try:
        provision(args.database, args.username, password)
    except ValueError as error:
        parser.error(str(error))
    print("Пароль настроен. Прежние сеансы этой учётной записи завершены.")


if __name__ == "__main__":
    main()

