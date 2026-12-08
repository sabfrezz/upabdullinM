"""Classroom calendar and booking forms for the practice SQLite database."""
import argparse
import logging
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, time, timedelta, timezone
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import classroom_booking_pages as booking_pages
import classroom_bookings as bookings
import classroom_auth as auth

VERSION = "1.0.0"
LOCAL_ZONE = timezone(timedelta(hours=3), "МСК")
WORKDAY_START = time(8)
WORKDAY_END = time(18)
STYLE = Path(__file__).with_name("classroom_styles.css")
ROOM_PATH = re.compile(r"/classrooms/([1-9][0-9]{0,18})/?")
BOOKING_PATH = re.compile(r"/bookings/([1-9][0-9]{0,18})/(?:(edit|cancel)/)?")
ROOM_COLUMNS = "id, code, building, room_no, capacity, room_type, facilities, status"
BOOKING_WHERE = "status IN ('pending', 'active') AND start_utc < ? AND end_utc > ?"
LOG = logging.getLogger("classroom_calendar")


def classroom_url(day=None, building="", room_id=None):
    path = "/classrooms/" if room_id is None else f"/classrooms/{room_id}/"
    params = {}
    if day is not None:
        params["date"] = day.isoformat()
    if building:
        params["building"] = building
    return path + ("?" + urlencode(params) if params else "")


def parse_day(value):
    if not value:
        return None
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("Invalid date format")
    result = date.fromisoformat(value)
    if not date(1900, 1, 1) <= result <= date(9998, 12, 31):
        raise ValueError("Date outside supported range")
    return result


def utc_text(moment):
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def local_datetime(day, clock):
    return datetime.combine(day, clock, LOCAL_ZONE)


def day_bounds(day):
    return (
        utc_text(local_datetime(day + timedelta(days=1), time.min)),
        utc_text(local_datetime(day, time.min)),
    )


def as_local(value):
    return datetime.fromisoformat(value).astimezone(LOCAL_ZONE)


def demo_default_day(connection):
    example = connection.execute(
        "SELECT min(start_utc) FROM booking WHERE status IN ('pending', 'active')"
    ).fetchone()[0]
    return as_local(example).date() if example else datetime.now(LOCAL_ZONE).date()


def read_rooms(connection, day, building):
    day = day or demo_default_day(connection)
    buildings = connection.execute(
        "SELECT DISTINCT building FROM classroom ORDER BY building"
    ).fetchall()
    rooms = connection.execute(
        f"SELECT {ROOM_COLUMNS} FROM classroom WHERE ? = '' OR building = ? "
        "ORDER BY building, room_no, id", (building, building)
    ).fetchall()
    by_room = defaultdict(list)
    if rooms:
        bookings = connection.execute(
            "SELECT booking.classroom_id, booking.start_utc, booking.end_utc, "
            "booking.source, booking.status FROM booking JOIN classroom ON classroom.id = booking.classroom_id "
            "WHERE booking.status IN ('pending', 'active') AND booking.start_utc < ? AND booking.end_utc > ? "
            "AND (? = '' OR classroom.building = ?) "
            "ORDER BY booking.start_utc, booking.id",
            (*day_bounds(day), building, building),
        )
        for booking in bookings:
            by_room[booking["classroom_id"]].append(booking)
    return day, buildings, rooms, by_room


def read_room(connection, day, room_id):
    room = connection.execute(
        f"SELECT {ROOM_COLUMNS} FROM classroom WHERE id = ?", (room_id,)
    ).fetchone()
    if room is None:
        return None, day, []
    day = day or demo_default_day(connection)
    bookings = connection.execute(
        "SELECT start_utc, end_utc, source, status FROM booking "
        f"WHERE classroom_id = ? AND {BOOKING_WHERE} ORDER BY start_utc, id",
        (room_id, *day_bounds(day)),
    ).fetchall()
    return room, day, bookings


def schedule(day, bookings, available):
    day_start = local_datetime(day, time.min)
    day_end = day_start + timedelta(days=1)
    work_end = local_datetime(day, WORKDAY_END)
    free_from = local_datetime(day, WORKDAY_START)
    slots = []
    for booking in bookings:
        start = max(day_start, as_local(booking["start_utc"]))
        end = min(day_end, as_local(booking["end_utc"]))
        if available and free_from < min(start, work_end):
            slots.append((free_from, min(start, work_end), "Свободно", "free"))
        free_from = max(free_from, end)
        if booking["source"] == "lesson":
            label = "Занятие"
        else:
            label = "Ожидает подтверждения" if booking["status"] == "pending" else "Занято"
        slots.append((start, end, label, "busy"))
    if available and free_from < work_end:
        slots.append((free_from, work_end, "Свободно", "free"))
    return slots


def main_layout(title, body, booking_enabled=False, logout_token=""):
    booking_link = (
        '<a class="header-link" href="/bookings/my/">Мои брони</a>' if booking_enabled else ""
    )
    logout = (
        '<form method="post" action="/logout/">'
        + booking_pages.hidden("csrf", logout_token)
        + '<button class="button secondary" type="submit">Выйти</button></form>'
        if logout_token else ""
    )
    return f"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)} — Аудитории</title>
<link rel="stylesheet" href="/assets/classroom_styles.css">
</head>
<body>
<a class="skip" href="#main">К основному содержимому</a>
<header class="site-header">
  <nav class="shell header-layout" aria-label="Основная навигация">
    <a class="brand" href="/classrooms/"><span class="mark" aria-hidden="true">А</span>Аудитории</a>
    <div class="header-actions"><a class="header-link" href="/classrooms/">Календарь</a>{booking_link}{logout}</div>
  </nav>
</header>
<main id="main" class="shell" tabindex="-1">{body}</main>
</body>
</html>"""


def time_value(moment, day):
    return "24:00" if moment.date() > day else moment.strftime("%H:%M")


def interval_list(slots, day, compact=False):
    if not slots:
        return '<p class="muted note">На выбранную дату записей нет.</p>'
    shown = slots[:3] if compact else slots
    items = "".join(
        f'<li><span class="interval-time">{time_value(start, day)}–{time_value(end, day)}</span>'
        f'<span class="badge {kind}">{label}</span></li>'
        for start, end, label, kind in shown
    )
    remaining = ""
    if len(shown) < len(slots):
        remaining = '<p class="muted note">Полное расписание в карточке</p>'
    return f'<ul class="intervals" aria-label="Интервалы">{items}</ul>{remaining}'


def room_status(room):
    if room["status"] == "available":
        return '<span class="badge free">Доступна</span>'
    return '<span class="badge closed">Недоступна</span>'


def capacity_label(capacity):
    last_two = capacity % 100
    last_digit = capacity % 10
    if 11 <= last_two <= 14:
        word = "мест"
    elif last_digit == 1:
        word = "место"
    elif 2 <= last_digit <= 4:
        word = "места"
    else:
        word = "мест"
    return f"{capacity} {word}"


def room_card(room, day, building, bookings):
    name = escape(room["code"])
    url = escape(classroom_url(day, building, room["id"]), quote=True)
    slots = schedule(day, bookings, room["status"] == "available")
    return f"""<li><article class="panel room-card">
  <div class="room-top"><h2>{name}</h2>{room_status(room)}</div>
  <p class="muted room-meta">{escape(room["room_type"])} · {capacity_label(room["capacity"])}</p>
  {interval_list(slots, day, compact=True)}
  <a class="button secondary room-link" href="{url}">Открыть <span>{name}</span></a>
</article></li>"""


def calendar_page(day, buildings, building, rooms, by_room, booking_enabled=False, logout_token=""):
    options = ['<option value="">Все корпуса</option>']
    choices = [item["building"] for item in buildings]
    if building and building not in choices:
        choices.append(building)
    for code in choices:
        display = escape(code)
        selected = " selected" if code == building else ""
        options.append(f'<option value="{display}"{selected}>Корпус {display}</option>')
    if rooms:
        cards = "".join(room_card(room, day, building, by_room[room["id"]]) for room in rooms)
        results = f'<ul class="room-grid" aria-label="Список аудиторий">{cards}</ul>'
    else:
        results = message(
            "Аудитории не найдены",
            "Измените фильтры, чтобы увидеть доступные помещения." if building else
            "В справочнике пока нет записей.",
            "Сбросить фильтры" if building else "",
            classroom_url(day),
            level=2,
        )
    return main_layout("Календарь аудиторий", f"""
<h1>Календарь аудиторий</h1>
<p class="intro">Занятость помещений на выбранную дату. Время московское.</p>
<form class="filter panel" method="get" action="/classrooms/">
  <div class="field"><label for="schedule-date">Дата</label>
    <input id="schedule-date" name="date" type="date" min="1900-01-01" max="9998-12-31"
      value="{day.isoformat()}" required></div>
  <div class="field"><label for="building">Корпус</label>
    <select id="building" name="building">{"".join(options)}</select></div>
  <button class="button primary" type="submit">Показать</button>
</form>
<div class="results-heading">
  <h2>Аудитории</h2><p>{day.strftime("%d.%m.%Y")}</p>
</div>
{results}""", booking_enabled, logout_token)


def detail_page(room, day, building, bookings, booking_enabled=False, logout_token=""):
    name = escape(room["code"])
    url = escape(classroom_url(day, building), quote=True)
    slots = schedule(day, bookings, room["status"] == "available")
    facilities = escape(room["facilities"]) if room["facilities"].strip() else "Не указано"
    reserve = ""
    if booking_enabled and room["status"] == "available":
        query = urlencode({"classroom_id": room["id"], "date": day.isoformat()})
        reserve = booking_pages.button("Забронировать", f"/bookings/new/?{query}")
    return main_layout(f"Аудитория {room['code']}", f"""
<div class="booking-actions back"><a class="button secondary" href="{url}">К календарю</a>{reserve}</div>
<h1>Аудитория {name}</h1>
<p class="intro">Корпус {escape(room["building"])} · {escape(room["room_type"])}</p>
<section class="panel facts" aria-label="Параметры аудитории">
  <dl>
    <div><dt>Вместимость</dt><dd>{capacity_label(room["capacity"])}</dd></div>
    <div><dt>Оснащение</dt><dd>{facilities}</dd></div>
    <div><dt>Статус</dt><dd>{room_status(room)}</dd></div>
  </dl>
</section>
<section class="panel schedule-panel" aria-labelledby="schedule-heading">
  <h2 id="schedule-heading">Расписание на {day.strftime("%d.%m.%Y")}</h2>
  {interval_list(slots, day)}
  <p class="muted note">Время московское. Свободные интервалы показаны с 08:00 до 18:00.</p>
</section>""", booking_enabled, logout_token)


def message(title, description, label="", url="/classrooms/", level=1):
    link = f'<a class="button secondary" href="{escape(url, quote=True)}">{escape(label)}</a>' if label else ""
    return (
        f'<section class="panel state"><h{level}>{escape(title)}</h{level}>'
        f'<p class="muted">{escape(description)}</p>{link}</section>'
    )


class CalendarHandler(BaseHTTPRequestHandler):
    server_version = "ClassroomCalendar"
    sys_version = ""

    def do_GET(self):
        self.route(send_body=True)

    def do_HEAD(self):
        self.route(send_body=False)

    def do_POST(self):
        self.route(send_body=True)

    def route(self, send_body):
        target = urlsplit(self.path)
        self.identity = None
        self.session = ""
        if target.path.startswith(("/classrooms", "/bookings/")) or target.path in ("/login/", "/logout/"):
            if not getattr(self.server, "catalog_only", False):
                try:
                    self.session = auth.cookie_value(self.headers.get("Cookie", ""), auth.SESSION_COOKIE)
                    self.identity = auth.actor(self.server.database, self.session, self.session_now())
                    if target.path in ("/login/", "/logout/"):
                        return self.route_auth(target.path, send_body)
                except bookings.BookingProblem as problem:
                    return self.booking_problem(problem, send_body)
                except ValueError:
                    return self.booking_problem(
                        bookings.BookingProblem(400, "Проверьте параметры запроса."), send_body)
                except sqlite3.Error:
                    LOG.exception("Could not read the authentication store")
                    return self.error_page(503, "Не удалось выполнить операцию",
                                           "Повторите попытку позже.", send_body)
                if self.identity is None:
                    return self.auth_redirect("/login/", send_body)
        if target.path.startswith("/bookings/"):
            self.route_booking(target, send_body)
            return
        if self.command == "POST":
            self.error_page(HTTPStatus.METHOD_NOT_ALLOWED, "Действие недоступно",
                            "Откройте страницу через календарь.", send_body)
            return
        if target.path == "/":
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", "/classrooms/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if target.path == "/assets/classroom_styles.css":
            try:
                css = STYLE.read_bytes()
            except OSError:
                self.error_page(HTTPStatus.SERVICE_UNAVAILABLE, "Не удалось загрузить страницу",
                                "Повторите попытку позже.", send_body)
                return
            self.respond(HTTPStatus.OK, css, "text/css; charset=utf-8", send_body)
            return
        match = ROOM_PATH.fullmatch(target.path)
        room_id = int(match[1]) if match else None
        if room_id is not None and room_id > (1 << 63) - 1:
            self.not_found(send_body, "Аудитория не найдена")
            return
        if target.path not in ("/classrooms", "/classrooms/") and room_id is None:
            self.not_found(send_body, "Страница не найдена")
            return
        try:
            query = parse_qs(target.query, max_num_fields=16)
            day = parse_day(query.get("date", [""])[0])
            building = query.get("building", [""])[0].strip()
            if len(building) > 40:
                raise ValueError("Invalid building")
        except ValueError:
            self.error_page(HTTPStatus.BAD_REQUEST, "Проверьте параметры запроса",
                            "Выберите дату и корпус в календаре.", send_body)
            return
        try:
            uri = self.server.database.as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=1)) as connection, connection:
                connection.row_factory = sqlite3.Row
                connection.execute("BEGIN")
                if room_id is None:
                    day, buildings, rooms, by_room = read_rooms(connection, day, building)
                    content = calendar_page(day, buildings, building, rooms, by_room,
                                            self.booking_enabled(), self.logout_token())
                else:
                    room, day, events = read_room(connection, day, room_id)
                    if room is None:
                        self.not_found(send_body, "Аудитория не найдена", classroom_url(day, building))
                        return
                    content = detail_page(room, day, building, events,
                                          self.booking_enabled(), self.logout_token())
        except (sqlite3.Error, ValueError, OverflowError):
            LOG.exception("Could not read the classroom calendar")
            self.error_page(HTTPStatus.SERVICE_UNAVAILABLE, "Не удалось загрузить данные",
                            "Повторите попытку позже.", send_body)
            return
        self.respond(HTTPStatus.OK, content.encode(), "text/html; charset=utf-8", send_body)

    def booking_enabled(self):
        return self.identity is not None and self.identity["role"] in ("user", "admin")

    def logout_token(self):
        return auth.csrf(self.session) if self.identity is not None else ""

    def booking_now(self):
        clock = getattr(self.server, "booking_clock", None)
        return clock() if clock else datetime.now(timezone.utc)

    def session_now(self):
        return int(self.booking_now().timestamp())

    def auth_redirect(self, location, send_body, cookies=()):
        self.respond(303, b"", "text/plain; charset=utf-8", send_body,
                     [("Location", location), *(("Set-Cookie", value) for value in cookies)])

    def login_page(self, send_body, status=200, username="", error=""):
        nonce = auth.new_token()
        alert = f'<p class="booking-problem" role="alert">{escape(error)}</p>' if error else ""
        notice = (
            '<p class="booking-success" role="status">Вы вышли из приложения.</p>'
            if auth.cookie_value(self.headers.get("Cookie", ""), auth.SESSION_COOKIE) == ""
            and urlsplit(self.path).query == "signed-out=1" else ""
        )
        content = main_layout("Вход", f"""
<h1>Вход в приложение</h1>{alert}{notice}
<form class="panel booking-panel auth-form" method="post" action="/login/">
  {booking_pages.hidden("csrf", nonce)}
  <div class="field"><label for="username">Логин</label>
    <input id="username" name="username" value="{escape(username, quote=True)}" autocomplete="username" maxlength="80" required></div>
  <div class="field"><label for="password">Пароль</label>
    <input id="password" name="password" type="password" autocomplete="current-password" maxlength="256" required></div>
  <button class="button primary" type="submit">Войти</button>
</form>""")
        self.respond(status, content.encode(), "text/html; charset=utf-8", send_body,
                     [("Set-Cookie", auth.cookie(auth.LOGIN_COOKIE, nonce, auth.LOGIN_SECONDS))])

    def route_auth(self, path, send_body):
        if path == "/logout/":
            if self.identity is None:
                return self.auth_redirect("/login/", send_body)
            if self.command != "POST":
                return self.booking_response(405, (
                    "Выход", message("Используйте кнопку «Выйти»", "Выход выполняется через форму."),
                ), send_body, {"Allow": "POST"})
            form = self.booking_data()
            if not auth.matches(self.logout_token(), form.get("csrf", "")):
                raise bookings.BookingProblem(403, "Форма устарела. Откройте её заново.")
            auth.sign_out(self.server.database, self.session)
            return self.auth_redirect("/login/?signed-out=1", send_body,
                                      [auth.cookie(auth.SESSION_COOKIE, "", 0)])
        if self.command != "POST":
            return self.login_page(send_body)
        form = self.booking_data()
        nonce = auth.cookie_value(self.headers.get("Cookie", ""), auth.LOGIN_COOKIE)
        if not auth.matches(nonce, form.get("csrf", "")):
            return self.login_page(send_body, 403, error="Форма входа устарела. Повторите попытку.")
        username = form.get("username", "").strip()
        token = auth.sign_in(self.server.database, username, form.get("password", ""),
                             self.session, self.session_now())
        if token is None:
            return self.login_page(send_body, 401, username[:80], "Неверный логин или пароль.")
        return self.auth_redirect("/classrooms/", send_body, [
            auth.cookie(auth.SESSION_COOKIE, token, auth.SESSION_SECONDS),
            auth.cookie(auth.LOGIN_COOKIE, "", 0),
        ])

    def route_booking(self, target, send_body):
        if self.identity is None:
            return self.error_page(HTTPStatus.SERVICE_UNAVAILABLE, "Работа с бронями недоступна",
                                   "Сервер запущен в режиме просмотра.", send_body)
        matched = BOOKING_PATH.fullmatch(target.path)
        booking_id = bookings.positive_integer(matched[1]) if matched else None
        mode = (matched[2] or "detail") if booking_id else {
            "/bookings/new/": "create", "/bookings/my/": "list",
        }.get(target.path)
        if mode is None:
            return self.not_found(send_body, "Бронь не найдена")
        if self.command == "POST" and mode in ("list", "detail"):
            return self.booking_response(
                HTTPStatus.METHOD_NOT_ALLOWED, ("Действие недоступно", message(
                    "Действие недоступно", "Для этого адреса используется просмотр.")),
                send_body, {"Allow": "GET, HEAD"},
            )
        now = self.booking_now()
        try:
            with bookings.database(self.server.database) as connection:
                actor = self.identity
                bookings.valid_actor(actor)
                row = bookings.get_booking(connection, booking_id, actor) if booking_id else None
                if mode == "list":
                    return self.booking_response(HTTPStatus.OK, booking_pages.booking_list_page(
                        bookings.booking_list(connection, actor), actor, now), send_body)
                if mode == "detail":
                    return self.booking_response(HTTPStatus.OK, booking_pages.booking_detail_page(
                        row, now), send_body)
                rooms = bookings.room_choices(connection) if mode in ("create", "edit") else ()
            token = self.logout_token()
            if self.command == "POST":
                return self.submit_booking(actor, mode, row, rooms, token, now, send_body)
            if row is not None:
                bookings.require_editable(row, now)
            if mode == "cancel":
                return self.booking_response(
                    HTTPStatus.OK, booking_pages.cancellation_page(row, token), send_body)
            values = bookings.form_values(row)
            if mode == "create":
                query = parse_qs(target.query, max_num_fields=16)
                room_value = query.get("classroom_id", [""])[0]
                date_value = bookings.parse_date(query.get("date", [""])[0])
                if bookings.positive_integer(room_value):
                    values["classroom_id"] = room_value
                if date_value:
                    values["date"] = date_value.isoformat()
            return self.booking_response(
                HTTPStatus.OK, booking_pages.booking_form(values, rooms, token, row), send_body)
        except bookings.BookingProblem as problem:
            return self.booking_problem(problem, send_body)
        except ValueError:
            return self.booking_problem(
                bookings.BookingProblem(400, "Проверьте параметры запроса."), send_body)
        except sqlite3.Error:
            LOG.exception("Could not process booking request")
            return self.booking_problem(
                bookings.BookingProblem(503, "Не удалось выполнить операцию. Повторите попытку."),
                send_body)

    def booking_data(self):
        if self.headers.get_content_type() != "application/x-www-form-urlencoded":
            raise bookings.BookingProblem(400, "Отправьте данные из формы бронирования.")
        length = self.headers.get("Content-Length", "")
        if not re.fullmatch(r"[0-9]{1,6}", length) or int(length) > 16000:
            raise bookings.BookingProblem(400, "Размер данных формы превышен или не указан.")
        fields = parse_qs(self.rfile.read(int(length)).decode("utf-8"), keep_blank_values=True,
                          max_num_fields=12, errors="strict")
        if any(len(value) != 1 for value in fields.values()):
            raise bookings.BookingProblem(400, "Отправьте по одному значению для каждого поля.")
        return {key: values[0] for key, values in fields.items()}

    def submit_booking(self, actor, mode, row, rooms, token, now, send_body):
        submitted = self.booking_data()
        if not auth.matches(token, submitted.get("csrf", "")):
            raise bookings.BookingProblem(403, "Форма устарела. Откройте её заново.")
        values = {name: submitted.get(name, "") for name in bookings.FORM_FIELDS}
        values.update(revision=submitted.get("revision", ""), confirm=submitted.get("confirm", ""))
        booking_id = row["id"] if row is not None else None
        action = "update" if mode == "edit" else mode
        try:
            saved_id = bookings.change_booking(self.server.database, actor, action, booking_id, values, now)
        except bookings.BookingProblem as problem:
            if problem.status not in (400, 409):
                raise
            if mode == "cancel":
                page = booking_pages.cancellation_page(row, token, problem)
            else:
                page = booking_pages.booking_form(values, rooms, token, row, problem, values["revision"])
            return self.booking_response(problem.status, page, send_body)

        with bookings.database(self.server.database) as connection:
            saved = bookings.get_booking(connection, saved_id, actor)
        status = HTTPStatus.CREATED if mode == "create" else HTTPStatus.OK
        result = {
            "create": "Заявка создана и ожидает подтверждения.",
            "edit": "Изменения сохранены. Заявка снова ожидает подтверждения.",
            "cancel": "Заявка отменена. Интервал освобождён.",
        }[mode]
        extra = {"Location": booking_pages.booking_url(saved_id)} if mode == "create" else None
        return self.booking_response(
            status, booking_pages.booking_detail_page(saved, now, result), send_body, extra)

    def booking_problem(self, problem, send_body):
        return self.booking_response(problem.status, (
            "Бронирование", message(str(problem), "", "К списку броней", "/bookings/my/"),
        ), send_body)

    def booking_response(self, status, page, send_body, extra_headers=None):
        title, body = page
        payload = main_layout(title, body, self.booking_enabled(), self.logout_token()).encode()
        self.respond(status, payload, "text/html; charset=utf-8", send_body, extra_headers)

    def not_found(self, send_body, title, back="/classrooms/"):
        self.error_page(HTTPStatus.NOT_FOUND, title, "Выберите аудиторию в календаре.", send_body, back)

    def error_page(self, status, title, description, send_body, back="/classrooms/"):
        content = main_layout(title, message(title, description, "К календарю", back))
        self.respond(status, content.encode(), "text/html; charset=utf-8", send_body)

    def respond(self, status, payload, content_type, send_body, extra_headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            fields = extra_headers.items() if isinstance(extra_headers, dict) else extra_headers
            for name, value in fields:
                self.send_header(name, value)
        self.end_headers()
        if send_body:
            self.wfile.write(payload)


def serve(database, port=8000, catalog_only=False):
    database = database.resolve()
    if not catalog_only:
        auth.install(database)
    with ThreadingHTTPServer(("127.0.0.1", port), CalendarHandler) as server:
        server.database = database
        server.catalog_only = catalog_only
        entry = "/classrooms/" if catalog_only else "/login/"
        print(f"Calendar {VERSION}: http://127.0.0.1:{server.server_port}{entry}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=VERSION)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--catalog-only", action="store_true", help="Show the read-only calendar for layout checks.")
    args = parser.parse_args()
    serve(args.database, args.port, args.catalog_only)


if __name__ == "__main__":
    main()

