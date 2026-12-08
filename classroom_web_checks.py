"""Exercise the HTTP handler with raw requests and fresh SQLite fixtures."""
import io
import logging
import sqlite3
from contextlib import closing, redirect_stdout
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.parse import quote

from classroom_booking_db import SCHEMA, initialize
from classroom_web import CalendarHandler, STYLE


class LocalTransport:
    def __init__(self, path, method):
        self.payload = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n".encode("ascii")
        self.response = bytearray()

    def makefile(self, mode, *_args):
        if mode != "rb":
            raise ValueError(f"Unexpected mode: {mode}")
        return io.BytesIO(self.payload)

    def sendall(self, value):
        self.response.extend(value)


class TestedHandler(CalendarHandler):
    def log_message(self, *_args):
        pass


def request(database, path, method="GET"):
    channel = LocalTransport(path, method)
    TestedHandler(channel, ("127.0.0.1", 0), SimpleNamespace(database=database.resolve(), catalog_only=True))
    headers, _, body = bytes(channel.response).partition(b"\r\n\r\n")
    return int(headers.split()[1]), headers.decode(), body.decode()


def contains(database, path, expected_status, *terms):
    status, headers, body = request(database, path)
    assert status == expected_status, (path, status, expected_status)
    assert all(term in body for term in terms), (path, terms)
    return headers, body


class PageControls(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.labels = set()
        self.controls = set()
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "label" and "for" in values:
            self.labels.add(values["for"])
        if tag in {"input", "select"} and "id" in values:
            self.controls.add(values["id"])


def test(root):
    calendar = "/classrooms/?date=2027-03-10"
    detail = "/classrooms/1/?date=2027-03-10"
    demo = root / "original.sqlite"
    with redirect_stdout(io.StringIO()):
        initialize(demo)

    _, list_html = contains(demo, calendar, 200, "Календарь аудиторий", "Ожидает подтверждения")
    rooms = ("А-101", "А-102", "Б-202", "Б-204", "В-305", "В-306")
    assert all(f"<h2>{room}</h2>" in list_html for room in rooms)
    print("PASS calendar: HTTP 200; six classrooms from SQLite")

    _, detail_html = contains(demo, detail, 200, "Аудитория А-101", "40 мест", "Проектор",
                              "10:00–12:00", "12:00–14:00", "14:00–15:00", "Занятие", "15:00–18:00")
    assert "ivanov_demo" not in detail_html and "Клуб проектов" not in detail_html
    print("PASS detail: HTTP 200; classroom and schedule, without owners or purposes")

    _, filtered = contains(demo, calendar + "&building=" + quote("Б"), 200, "Б-202", "Б-204")
    assert all(f"<h2>{room}</h2>" not in filtered for room in rooms if not room.startswith("Б-"))
    contains(demo, calendar + "&building=" + quote("Г"), 200, "Аудитории не найдены", "Сбросить фильтры")
    print("PASS filters: matching building and empty result")

    for path in ("/classrooms/999/", "/classrooms/9999999999999999999/"):
        contains(demo, path, 404, "Аудитория не найдена")
    contains(demo, "/classrooms/?date=2027-02-31", 400, "Проверьте параметры запроса")
    print("PASS request_errors: missing IDs 404; invalid date 400")

    empty = root / "empty.sqlite"
    with closing(sqlite3.connect(empty)) as connection, connection:
        connection.executescript(SCHEMA)
    contains(empty, calendar, 200, "В справочнике пока нет записей.")
    print("PASS empty_database: HTTP 200 with empty-catalog message")

    invalid = root / "invalid.sqlite"
    sqlite3.connect(invalid).close()
    logging.disable(logging.CRITICAL)
    try:
        for path in (calendar, detail):
            _, html = contains(invalid, path, 503, "Не удалось загрузить данные")
            assert not any(token in html for token in ("sqlite", "Traceback", "SELECT", "no such table"))
    finally:
        logging.disable(logging.NOTSET)
    print("PASS read_error: list and card 503, without internal details in HTML")

    modified = root / "modified.sqlite"
    with closing(sqlite3.connect(demo)) as original, closing(sqlite3.connect(modified)) as test_copy:
        original.backup(test_copy)
    contains(modified, detail, 200, "40 мест")
    with closing(sqlite3.connect(modified)) as test_copy, test_copy:
        assert test_copy.execute("UPDATE classroom SET capacity=42 WHERE id=1").rowcount == 1
    headers, after = contains(modified, detail, 200, "42 места")
    assert "40 мест" not in after and "Cache-Control: no-store" in headers
    contains(demo, detail, 200, "40 мест")
    print("PASS refresh: 40 -> 42 after new GET; original fixture retained 40")

    for html in (list_html, detail_html):
        assert '<html lang="ru">' in html and 'href="#main"' in html
        assert 'id="main"' in html and 'rel="stylesheet"' in html
    controls = PageControls(list_html)
    assert controls.labels == controls.controls == {"schedule-date", "building"}
    assert '<button class="button primary" type="submit">Показать</button>' in list_html
    assert 'href="/classrooms/1/?date=2027-03-10"' in list_html
    assert 'href="/classrooms/?date=2027-03-10">К календарю</a>' in detail_html
    print("PASS markup: labelled inputs, skip link, native button and navigation links")

    status, css_headers, css = request(demo, "/assets/classroom_styles.css")
    assert status == 200 and "text/css" in css_headers and css == STYLE.read_bytes().decode()
    assert ":focus-visible" in css and "min-width: 610px" in css and "min-width: 1000px" in css
    status, _, body = request(demo, detail, "HEAD")
    assert status == 200 and body == ""
    print("PASS assets_and_head: styles, breakpoints and focus rules delivered; HEAD has no body")


if __name__ == "__main__":
    print("verified_at=" + datetime.now().astimezone().isoformat(timespec="seconds"))
    with TemporaryDirectory(prefix="classroom-web-check-") as directory:
        test(Path(directory))

