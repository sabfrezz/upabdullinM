"""Server-rendered booking pages, shared by successful and invalid submissions."""
from html import escape

from classroom_bookings import as_local, revision

STATUS = {"pending": "Ожидает подтверждения", "active": "Подтверждена", "cancelled": "Отменена"}
LABELS = {
    "classroom_id": "Аудитория", "date": "Дата", "start": "Начало", "end": "Окончание",
    "purpose": "Цель", "participants": "Участники", "comment": "Комментарий",
}


def booking_url(booking_id, action=None):
    return f"/bookings/{booking_id}/" + (f"{action}/" if action else "")


def esc(value):
    return escape(str(value), quote=True)


def button(text, url):
    return f'<a class="button secondary" href="{esc(url)}">{esc(text)}</a>'


def booking_interval(booking):
    start = as_local(booking["start_utc"])
    end = as_local(booking["end_utc"])
    return f'{start:%d.%m.%Y} · {start:%H:%M}–{end:%H:%M} МСК'


def can_change(booking, now):
    return (booking["source"] == "request" and booking["status"] != "cancelled"
            and as_local(booking["start_utc"]) > now)


def booking_list_page(rows, actor, now):
    title = "Заявки на аудитории" if actor["role"] == "admin" else "Мои брони"
    entries = []
    for row in rows:
        href = booking_url(row["id"])
        actions = button("Открыть бронь", href)
        if can_change(row, now):
            actions += button("Редактировать", booking_url(row["id"], "edit"))
        entries.append(f"""
<li class="panel booking-row">
  <div><h2>{esc(row["code"])} · {esc(row["purpose"])}</h2>
  <p>{booking_interval(row)}</p><p class="muted">{STATUS[row["status"]]}</p></div>
  <div class="booking-actions">{actions}</div>
</li>""")
    listing = f'<ul class="booking-list">{"".join(entries)}</ul>' if entries else (
        '<p class="panel state">Заявок пока нет.</p>'
    )
    return title, f'<h1>{title}</h1><div class="booking-actions">{button("Новая бронь", "/bookings/new/")}</div>{listing}'


def booking_detail_page(booking, now, result=None):
    title = f'Бронь №{booking["id"]}'
    actions = button("К списку броней", "/bookings/my/")
    if can_change(booking, now):
        actions += button("Редактировать", booking_url(booking["id"], "edit"))
        actions += button("Отменить бронь", booking_url(booking["id"], "cancel"))
    if result:
        actions = button("Открыть сохранённую бронь", booking_url(booking["id"])) + actions
    alert = f'<p class="booking-success" role="status">{esc(result)}</p>' if result else ""
    return title, f"""
<h1>{title}</h1>
{alert}
<section class="panel booking-panel"><h2>Аудитория {esc(booking["code"])}</h2>
  <p>{booking_interval(booking)}</p>
  <dl><dt>Статус</dt><dd>{STATUS[booking["status"]]}</dd>
  <dt>Цель</dt><dd>{esc(booking["purpose"])}</dd>
  <dt>Участники</dt><dd>{booking["participants"]}</dd>
  <dt>Комментарий</dt><dd>{esc(booking["comment"]) if booking["comment"] else "—"}</dd></dl>
  <div class="booking-actions">{actions}</div>
</section>"""


def hidden(name, value):
    return f'<input type="hidden" name="{name}" value="{esc(value)}">'


def booking_form(values, rooms, token, booking=None, problem=None, submitted_revision=None):
    title = "Новая бронь" if booking is None else f'Редактирование брони №{booking["id"]}'
    action = "/bookings/new/" if booking is None else booking_url(booking["id"], "edit")
    errors = problem.errors if problem else {}
    summary = f'<p class="booking-problem" role="alert">{esc(problem)}</p>' if problem else ""
    security = hidden("csrf", token)
    if booking is not None:
        security += hidden("revision", submitted_revision if submitted_revision is not None else revision(booking))

    def field(name, input_type="text", attributes=""):
        error = errors.get(name)
        accessibility = f' aria-invalid="true" aria-describedby="{name}-error"' if error else ""
        required = " required" if name != "comment" else ""
        shared = f'id="{name}" name="{name}"{required}{accessibility}'
        value = esc(values[name])
        if name == "classroom_id":
            options = ['<option value="">Выберите аудиторию</option>']
            for room in rooms:
                selected = " selected" if str(room["id"]) == values[name] else ""
                unavailable = " · недоступна" if room["status"] != "available" else ""
                options.append(f'<option value="{room["id"]}"{selected}>{esc(room["code"])} (мест: {room["capacity"]}){unavailable}</option>')
            control = f'<select {shared}>{"".join(options)}</select>'
        elif name == "comment":
            control = f'<textarea {shared} maxlength="500" rows="3">{value}</textarea>'
        else:
            control = f'<input {shared} type="{input_type}" value="{value}" {attributes}>'
        hint = f'<p class="field-error" id="{name}-error">{esc(error)}</p>' if error else ""
        label = LABELS[name] + (" *" if name != "comment" else "")
        return f'<div class="field"><label for="{name}">{label}</label>{control}{hint}</div>'

    return title, f"""
<h1>{title}</h1>
<p class="intro">Время московское. Поля со звёздочкой обязательны.</p>
<form class="panel booking-panel" action="{action}" method="post">
  {security}{summary}
  <div class="booking-fields">
    {field("classroom_id")}{field("date", "date")}
    {field("start", "time")}{field("end", "time")}
    {field("purpose", attributes='maxlength="200"')}
    {field("participants", "number", 'min="1" step="1"')}
  </div>
  <div class="booking-comment">{field("comment")}</div>
  <div class="booking-actions"><button class="button primary" type="submit">Сохранить</button>
    {button("Назад", booking_url(booking["id"]) if booking is not None else "/bookings/my/")}</div>
</form>"""


def cancellation_page(booking, token, problem=None):
    title = f'Отменить бронь №{booking["id"]}?'
    action = booking_url(booking["id"], "cancel")
    alert = f'<p class="booking-problem" role="alert">{esc(problem)}</p>' if problem else ""
    return title, f"""
<h1>{title}</h1>
<form class="panel booking-panel" action="{action}" method="post">
  {alert}{hidden("csrf", token)}{hidden("revision", revision(booking))}
  <p>Аудитория {esc(booking["code"])} · {booking_interval(booking)}</p>
  <p>После подтверждения время освободится. Запись и журнал останутся в истории.</p>
  <div class="booking-actions"><button class="button danger" name="confirm" value="yes" type="submit">
    Подтвердить отмену</button>{button("Оставить бронь", booking_url(booking["id"]))}</div>
</form>"""

