"""Электронный менеджер приёмной комиссии Московского международного университета.

Сценарий:
  1. согласие на обработку персональных данных;
  2. знакомство: ФИО → школа → телефон;
  3. главное меню: узнать о направлениях (профили, формы, срок, стоимость, льготы,
     что сдавать) или записаться на День открытых дверей через календарь.

Все сведения об университете лежат в university.json (источник — памятка для
абитуриентов). Заявки сохраняются локально (leads.json) и, если настроено,
в Google-таблицу; менеджерам уходят уведомления.
"""

import asyncio
import calendar
import html
import json
import logging
import os
import re
import threading
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    User,
)

CONFIG_PATH = os.getenv("CONFIG_PATH", "config.json")
DATA_PATH = os.getenv("DATA_PATH", "university.json")
CONSENT_PATH = os.getenv("CONSENT_PATH", "consent.txt")
LEADS_PATH = os.getenv("LEADS_PATH", "leads.json")
GOOGLE_CREDENTIALS = os.getenv("GOOGLE_CREDENTIALS", "credentials.json")
TZ = ZoneInfo(os.getenv("TIMEZONE", "Europe/Moscow"))


def _ids(name: str) -> set[int]:
    return {int(x) for x in os.getenv(name, "").replace(" ", "").split(",") if x}


def _cfg_ids(key: str) -> set[int]:
    """ID из config.json (поля admin_ids / manager_ids) — удобно, если деплой берёт файл, а не переменные."""
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            return {int(x) for x in json.load(f).get(key, [])}
    except (FileNotFoundError, json.JSONDecodeError, ValueError, TypeError):
        return set()


ADMIN_IDS = _ids("ADMIN_IDS") | _cfg_ids("admin_ids")
MANAGER_IDS = _ids("MANAGER_IDS") | _cfg_ids("manager_ids") or ADMIN_IDS

SEP = "__"  # разделитель в ссылке: <человек>__<УЗ>
HEADER = [
    "Дата первого контакта", "Telegram ID", "Ник", "ФИО", "Школа", "Телефон",
    "Согласие на обработку ПДн", "Смотрел направления", "Запись на День открытых дверей",
    "Просил перезвонить", "Источник",
]
COL_ID = 2

log = logging.getLogger("bot")

WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август",
          "сентябрь", "октябрь", "ноябрь", "декабрь"]
MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа",
              "сентября", "октября", "ноября", "декабря"]
ACC_ICON = {"accel": "⚡", "noaccel": "", "only": "⛔"}


# ---------------------------------------------------------------- данные

def esc(x) -> str:
    return html.escape(str(x), quote=False)


def money(n: int) -> str:
    return f"{n:,}".replace(",", " ") + " ₽"


def load_data(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_consent(path: str) -> str:
    try:
        return Path(path).read_text("utf-8").strip()
    except FileNotFoundError:
        return ("Для знакомства мне нужны ваши ФИО, школа и номер телефона. Нажимая «Согласен», "
                "вы даёте согласие на их обработку для консультирования по поступлению.")


def load_config(path: str) -> tuple[dict, str | None]:
    """Необязательный config.json: менеджеры (свои ссылки, ID, таблицы) и таблица по умолчанию."""
    default_id = os.getenv("LEADS_SPREADSHEET_ID") or None
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        return {}, default_id
    managers = raw.get("managers") or raw.get("persons") or {}
    key_re = re.compile(r"^[A-Za-z0-9_-]+$")
    for m_key, manager in managers.items():
        if not key_re.match(m_key) or SEP in m_key or len(m_key) > 64:
            raise ValueError(f"Недопустимый ключ менеджера «{m_key}»: только латиница, цифры, _ и -, без «{SEP}»")
        manager.setdefault("title", m_key)
        for i_key in manager.get("institutions", {}):
            payload = f"{m_key}{SEP}{i_key}"
            if not key_re.match(payload) or SEP in i_key or len(payload) > 64:
                raise ValueError(
                    f"Недопустимый ключ «{payload}»: только латиница, цифры, _ и -, "
                    f"без «{SEP}» внутри ключа, до 64 символов вместе"
                )
    return managers, raw.get("default_spreadsheet_id") or default_id


def sheet_title(name: str) -> str:
    return re.sub(r"[\[\]:*?/\\]", " ", name).strip()[:100] or "Без названия"


def now() -> datetime:
    return datetime.now(TZ)


def stamp() -> str:
    return now().strftime("%d.%m.%Y %H:%M")


def nick(user: User) -> str:
    return f"@{user.username}" if user.username else "—"


DATA = load_data(DATA_PATH)
UNI = DATA["university"]
FORMS: dict = DATA["forms"]
TARIFFS: dict = DATA["tariffs"]
DIRS: dict[str, dict] = {d["id"]: d for d in DATA["directions"]}
GROUPS = DATA["groups"]
OD = DATA["open_day"]
OD_PLACE = f"{OD['location']['address']} ({OD['location']['metro']})"
CONSENT_TEXT = load_consent(CONSENT_PATH)
SUBJECTS = ["математика", "обществознание", "история", "литература", "информатика",
            "физика", "биология", "география", "иностранный язык"]
managers, DEFAULT_SHEET_ID = load_config(CONFIG_PATH)


# ---------------------------------------------------------------- таблицы

class Sheets:
    """Один лист на источник (человек + учебное заведение) или общий лист «Заявки»."""

    def __init__(self, creds_path: str, managers: dict, default_id: str | None):
        import gspread

        self.gspread = gspread
        raw = os.getenv("GOOGLE_CREDENTIALS_JSON")  # содержимое ключа целиком — для хостингов без файлов
        self.gc = (gspread.service_account_from_dict(json.loads(raw)) if raw
                   else gspread.service_account(filename=creds_path))
        self.managers = managers
        self.default_id = default_id
        self._books: dict[str, object] = {}
        self._sheets: dict[tuple[str, str], object] = {}
        self._lock = threading.Lock()

    def _target(self, source) -> tuple[str, str] | None:
        """Куда писать заявку: таблица менеджера (или общая) и название листа."""
        m = self.managers.get(source[0]) if source else None
        if m:
            inst = m.get("institutions", {}).get(source[1]) if len(source) > 1 else None
            if m.get("spreadsheet_id"):
                return m["spreadsheet_id"], sheet_title(inst or "Заявки")
            if self.default_id:
                return self.default_id, sheet_title(f"{m['title']} — {inst}" if inst else m["title"])
        if self.default_id:
            return self.default_id, "Заявки"
        return None

    def _ws(self, target: tuple[str, str]):
        if target in self._sheets:
            return self._sheets[target]
        book_id, title = target
        book = self._books.get(book_id)
        if book is None:
            book = self._books[book_id] = self.gc.open_by_key(book_id)
        try:
            ws = book.worksheet(title)
        except self.gspread.WorksheetNotFound:
            ws = book.add_worksheet(title=title, rows=1000, cols=len(HEADER))
            ws.append_row(HEADER)
            ws.freeze(rows=1)
        self._sheets[target] = ws
        return ws

    def ensure_all(self) -> None:
        with self._lock:
            targets = {self._target(None)}
            for key, m in self.managers.items():
                for inst in ["", *m.get("institutions", {})]:
                    targets.add(self._target([key, inst]))
            for t in sorted(x for x in targets if x):
                self._ws(t)

    def upsert(self, source, uid: int, row: list) -> None:
        target = self._target(source)
        if target is None:
            return
        with self._lock:
            ws = self._ws(target)
            ids = ws.col_values(COL_ID)
            if str(uid) in ids:
                n = ids.index(str(uid)) + 1
                ws.update(range_name=f"A{n}:{chr(64 + len(HEADER))}{n}", values=[row],
                          value_input_option="RAW")
            else:
                ws.append_row(row, value_input_option="RAW")

    def delete(self, source, uid: int) -> None:
        target = self._target(source)
        if target is None:
            return
        with self._lock:
            ws = self._ws(target)
            ids = ws.col_values(COL_ID)
            if str(uid) in ids:
                ws.delete_rows(ids.index(str(uid)) + 1)


# ---------------------------------------------------------------- заявки

def source_label(source) -> str:
    m = managers.get(source[0]) if source else None
    if not m:
        return "прямой переход"
    inst = m.get("institutions", {}).get(source[1]) if len(source) > 1 else None
    return f"{m['title']} / {inst}" if inst else m["title"]

def dod_label(dod: dict | None) -> str:
    if not dod:
        return ""
    d = date.fromisoformat(dod["date"])
    return f"{d.strftime('%d.%m.%Y')} {dod['time']}" + (f", {dod['location']}" if dod.get("location") else "")


def lead_row(lead: dict) -> list:
    return [
        lead["created"], str(lead["id"]), lead.get("nick", "—"), lead.get("full_name", ""),
        lead.get("school", ""), lead.get("phone", ""), lead.get("consent_at", ""),
        "; ".join(lead.get("viewed", [])), dod_label(lead.get("dod")),
        lead.get("callback", ""), source_label(lead.get("source")),
    ]


class Leads:
    """Состояние каждого абитуриента: шаг знакомства, выбор, запись. Переживает перезапуск."""

    def __init__(self, path: str, sheets: "Sheets | None"):
        self.path = Path(path)
        self.sheets = sheets
        try:
            self.data: dict[str, dict] = json.loads(self.path.read_text("utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            self.data = {}

    def get(self, uid: int) -> dict | None:
        return self.data.get(str(uid))

    def create(self, user: User, source) -> dict:
        lead = {"id": user.id, "created": stamp(), "step": "consent", "source": source,
                "viewed": [], "subjects": []}
        self.data[str(user.id)] = lead
        return lead

    def _flush(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False), "utf-8")
        tmp.replace(self.path)

    async def save(self, lead: dict, sync: bool = True) -> None:
        self._flush()
        # В таблицу данные попадают только после согласия на обработку
        if sync and self.sheets and lead.get("consent_at"):
            try:
                await asyncio.to_thread(self.sheets.upsert, lead.get("source"), lead["id"], lead_row(lead))
            except Exception:
                log.exception("Не удалось записать заявку %s в таблицу", lead["id"])

    async def forget(self, uid: int) -> bool:
        lead = self.data.pop(str(uid), None)
        if lead is None:
            return False
        self._flush()
        if self.sheets:
            try:
                await asyncio.to_thread(self.sheets.delete, lead.get("source"), uid)
            except Exception:
                log.exception("Не удалось удалить строку %s из таблицы", uid)
        return True


# ---------------------------------------------------------------- тексты

def short_name(lead: dict) -> str:
    parts = (lead.get("full_name") or "").split()
    return parts[1] if len(parts) >= 2 else (parts[0] if parts else "")


def forms_of(d: dict, with_only: bool = False) -> list[str]:
    seen = {f for p in d["profiles"] for f, acc in p["forms"].items() if with_only or acc != "only"}
    return [f for f in FORMS if f in seen]


def tariff_ids(d: dict, form: str) -> list[tuple[str | None, str]]:
    """[(подпись профиля или None, id тарифа)] для формы обучения направления."""
    ref = d["tariffs"][form]
    if isinstance(ref, str):
        return [(None, ref)]
    return [(name, tid) for name, tid in ref.items()
            if any(p["name"] == name and form in p["forms"] for p in d["profiles"])]


def tariff_text(t: dict) -> str:
    lines = []
    for r in t["rows"]:
        when = f" · оплата {r['period']}" if r["period"] else ""
        lines.append(f"▫️ <b>{esc(r['name'])}</b>{when}\n      {money(r['semester'])} / семестр · {money(r['year'])} / год")
    disc = t.get("ege_discount")
    if disc:
        lines.append(f"\n🎯 <b>Снижение по результатам ЕГЭ</b> (оплата {disc['period']})")
        for r in disc["rows"]:
            lines.append(f"▫️ {r['scores']} баллов: −{r['percent']}% → {money(r['semester'])} / сем · {money(r['year'])} / год")
    for n in t.get("notes", []):
        lines.append(f"\n<i>{esc(n)}</i>")
    return "\n".join(lines)


def direction_card(d: dict) -> str:
    lines = [f"🎓 <b>{esc(d['name'])}</b> · {d['code']}", "", "<b>Профили:</b>"]
    lines += [f"• {esc(p['name'])}" for p in d["profiles"]]
    forms = [FORMS[f]["title"] for f in forms_of(d)]
    lines += ["", "<b>Формы обучения:</b> " + ", ".join(forms) if forms else "<b>Формы обучения:</b> уточняйте"]
    lines += ["", "Выберите, что рассказать подробнее 👇"]
    return "\n".join(lines)


def forms_text(d: dict) -> str:
    lines = [f"🕘 <b>Формы обучения — {esc(d['name'])}</b>", ""]
    for p in d["profiles"]:
        lines.append(f"<b>{esc(p['name'])}</b>")
        for f, acc in p["forms"].items():
            note = DATA["form_notes"].get(f"{f}|{d['name']}")
            extra = f" ({note})" if note else ""
            lines.append(f"• {FORMS[f]['title']} {ACC_ICON[acc]}{extra}".rstrip())
        lines.append("")
    lines.append("⚡ возможно ускорение · без значка — без ускорения · ⛔ только для ускорения, набор не ведётся")
    used = forms_of(d, with_only=True)
    lines += ["", "<b>Как проходят занятия</b>"]
    lines += [f"<b>{FORMS[f]['title']}.</b> {FORMS[f]['text']}" for f in used]
    if d["name"] == "Лингвистика":
        lines += ["", "<b>Языки для изучения:</b> английский / немецкий / испанский / французский / китайский"]
    return "\n".join(lines)


def term_text(d: dict) -> str:
    dur = DATA.get("durations") or {}
    own = dur.get(d["id"])
    if own:
        return f"⏳ <b>Срок обучения — {esc(d['name'])}</b>\n\n{esc(own)}"
    accel = {acc for p in d["profiles"] for acc in p["forms"].values()}
    hint = ""
    if "accel" in accel:
        hint = "\nНа этом направлении по некоторым формам возможно <b>ускорение</b> — см. раздел «Формы обучения»."
    return (f"⏳ <b>Срок обучения — {esc(d['name'])}</b>\n\n"
            "В памятке для абитуриентов точный срок не указан: он зависит от формы обучения "
            f"и от возможности ускорения.{hint}\n\n"
            "Точный срок для вашей формы подтвердит менеджер — нажмите «Уточнить у менеджера».")


def benefits_text(d: dict | None = None) -> str:
    lines = ["🎁 <b>Льготы и способы снизить стоимость</b>", ""]
    for b in DATA["benefits"]:
        lines.append(f"▫️ <b>{esc(b['title'])}</b>\n{esc(b['text'])}\n")
    if d is not None:
        has = any("ege_discount" in TARIFFS[tid] for _, tid in
                  (tariff_ids(d, "och") if "och" in d["tariffs"] else []))
        if has:
            lines.append(f"✅ Для «{esc(d['name'])}» очная форма участвует в снижении по ЕГЭ.")
        else:
            lines.append(f"ℹ️ Для «{esc(d['name'])}» в памятке нет таблицы снижения по ЕГЭ — "
                         "детали по льготам уточнит менеджер.")
    return "\n".join(lines)


def exam_line(x: dict) -> str:
    star = "*" if x["subject"].startswith("иностранный язык") else ""
    return f"• {esc(x['subject'])}{star} — {x['min']}"


def ege_block(title: str, e: dict) -> list[str]:
    lines = [f"<b>{title}</b>"]
    lines += [exam_line(x) for x in e["required"]]
    if e["choice"]:
        lines.append("<i>и один предмет по выбору:</i>")
        lines += [exam_line(x) for x in e["choice"]]
    if e["internal"]:
        lines.append("<i>вступительные испытания в университете:</i>")
        lines += [exam_line(x) for x in e["internal"]]
    return lines


def ege_text(d: dict) -> str:
    e = d["ege"]
    lines = [f"📝 <b>Что сдавать — {esc(d['name'])}</b>", "Проходные баллы ЕГЭ и вступительных испытаний", ""]
    lines += ege_block("На базе среднего общего образования (11 классов)", e["school"])
    lines += [""] + ege_block("На базе СПО и ВО", e["spo"])
    lines += ["", f"* {DATA['foreign_languages']}"]
    return "\n".join(lines)


def subjects_match(d: dict, chosen: set[str]) -> bool:
    e = d["ege"]["school"]
    need = {x["subject"] for x in e["required"]} - {"русский язык"}
    pick = {x["subject"] for x in e["choice"]}
    return need <= chosen and (not pick or bool(pick & chosen))


def schedule_text() -> str:
    lines = ["🗓 <b>График приёма</b>", ""]
    lines += [f"▫️ {esc(x['event'])} — <b>{esc(x['date'])}</b>" for x in DATA["admission_schedule"]]
    lines += ["", "Конкурсные списки и приказы о зачислении публикуются на сайте "
                  f"{UNI['site'].replace('https://', '')}."]
    return "\n".join(lines)


def contacts_text() -> str:
    lines = [f"☎️ <b>{esc(UNI['name'])}</b>", "", "<b>Телефоны приёмной комиссии:</b>"]
    lines += [f"• {p}" for p in UNI["phones"]]
    lines += ["", "<b>Адреса:</b>"]
    lines += [f"• {esc(c['address'])} ({esc(c['metro'])})" for c in UNI["campuses"]]
    lines += ["", "<b>Мы в сети:</b>"]
    lines += [f"• {k}: {esc(v)}" for k, v in UNI["socials"].items()]
    return "\n".join(lines)


# ---------------------------------------------------------------- клавиатуры

def B(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def KB(*rows: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[list(r) for r in rows])


BACK_MENU = [B("← В главное меню", "menu")]

PHONE_KB = ReplyKeyboardMarkup(
    keyboard=[[KeyboardButton(text="📱 Поделиться номером", request_contact=True)]],
    resize_keyboard=True,
    one_time_keyboard=True,
)


def main_menu_kb() -> InlineKeyboardMarkup:
    return KB(
        [B("🎓 Узнать о направлениях", "dirs")],
        [B("📅 Записаться на День открытых дверей", "dod")],
        [B("💳 Стоимость и льготы", "ben"), B("🗓 График приёма", "sched")],
        [B("☎️ Связаться с менеджером", "mgr")],
    )


def dirs_menu_kb() -> InlineKeyboardMarkup:
    return KB(
        [B("🧭 По областям", "dgrp")],
        [B("📝 Подобрать по предметам ЕГЭ", "ege")],
        [B("📚 Все направления", "dall")],
        BACK_MENU,
    )


def dir_buttons(ids: list[str]) -> list[list[InlineKeyboardButton]]:
    return [[B(f"{DIRS[i]['name']} · {DIRS[i]['code']}", f"dir:{i}")] for i in ids]


def direction_kb(d: dict) -> InlineKeyboardMarkup:
    i = d["id"]
    return KB(
        [B("🕘 Формы обучения", f"ds:{i}:forms"), B("⏳ Срок", f"ds:{i}:term")],
        [B("💳 Стоимость", f"ds:{i}:price"), B("🎁 Льготы", f"ds:{i}:ben")],
        [B("📝 Что сдавать", f"ds:{i}:ege")],
        [B("📅 Записаться на День открытых дверей", "dod")],
        [B("← К направлениям", "dirs"), B("🏠 Меню", "menu")],
    )


def back_to_dir(d: dict, *extra: list[InlineKeyboardButton]) -> InlineKeyboardMarkup:
    return KB(*extra, [B("📅 Записаться на День открытых дверей", "dod")],
              [B(f"← {d['name']}", f"dir:{d['id']}"), B("🏠 Меню", "menu")])


def subjects_kb(chosen: set[str]) -> InlineKeyboardMarkup:
    rows, row = [], []
    for i, s in enumerate(SUBJECTS):
        row.append(B(("✅ " if s in chosen else "▫️ ") + s, f"sj:{i}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([B("🔍 Показать подходящие направления", "sjgo")])
    rows.append([B("← Назад", "dirs")])
    return KB(*rows)


# ---------------------------------------------------------------- календарь Дня открытых дверей

def hhmm_to_min(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def day_hours(d: date) -> tuple[str, str] | None:
    hours = OD["weekly_hours"]
    if d.isoformat() in OD.get("closed_dates", []):
        return None
    if d.weekday() < 5:
        return tuple(hours["mon_fri"])
    if d.weekday() == 5:
        return tuple(hours["sat"])
    return None  # воскресенье — выходной


def slots_for(d: date, at: datetime) -> list[str]:
    h = day_hours(d)
    if not h:
        return []
    step = OD["slot_minutes"]
    start, end = hhmm_to_min(h[0]), hhmm_to_min(h[1])
    earliest = at + timedelta(hours=OD["min_notice_hours"])
    out = []
    for m in range(start, end - step + 1, step):
        moment = datetime(d.year, d.month, d.day, m // 60, m % 60, tzinfo=TZ)
        if moment >= earliest:
            out.append(f"{m // 60:02d}:{m % 60:02d}")
    return out


def last_day(at: datetime) -> date:
    return at.date() + timedelta(days=OD["horizon_days"])


def calendar_kb(year: int, month: int, at: datetime) -> InlineKeyboardMarkup:
    first = date(year, month, 1)
    prev_month = (first - timedelta(days=1)).replace(day=1)
    next_month = (first + timedelta(days=32)).replace(day=1)
    can_prev = prev_month >= at.date().replace(day=1)
    can_next = next_month <= last_day(at)
    rows = [[
        B("‹", f"dm:{prev_month:%Y-%m}") if can_prev else B(" ", "noop"),
        B(f"{MONTHS[month - 1].capitalize()} {year}", "noop"),
        B("›", f"dm:{next_month:%Y-%m}") if can_next else B(" ", "noop"),
    ], [B(w, "noop") for w in ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")]]
    for week in calendar.Calendar(firstweekday=0).monthdatescalendar(year, month):
        row = []
        for d in week:
            if d.month != month:
                row.append(B(" ", "noop"))
            elif d <= last_day(at) and slots_for(d, at):
                row.append(B(str(d.day), f"dd:{d.isoformat()}"))
            else:
                row.append(B("·", "noop"))
        rows.append(row)
    rows.append([B("← В главное меню", "menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def dod_intro() -> str:
    h = OD["weekly_hours"]
    return ("📅 <b>Запись на День открытых дверей</b>\n\n"
            f"Принимаем с понедельника по пятницу с {h['mon_fri'][0]} до {h['mon_fri'][1]}, "
            f"в субботу с {h['sat'][0]} до {h['sat'][1]}. Воскресенье — выходной.\n\n"
            f"📍 Адрес: {esc(OD_PLACE)}\n\n"
            "Выберите удобный день в календаре 👇 (точки — дни без записи)")


def fmt_date_ru(d: date) -> str:
    return f"{WEEKDAYS[d.weekday()]}, {d.day} {MONTHS_GEN[d.month - 1]} {d.year}"


def make_ics(lead: dict, dod: dict) -> bytes:
    d = date.fromisoformat(dod["date"])
    h, m = map(int, dod["time"].split(":"))
    start = datetime(d.year, d.month, d.day, h, m, tzinfo=TZ).astimezone(ZoneInfo("UTC"))
    end = start + timedelta(minutes=OD["slot_minutes"])
    where = (dod.get("location") or "").replace(",", "\\,")
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//MMU//Open Day Bot//RU", "BEGIN:VEVENT",
        f"UID:{lead['id']}-{dod['date']}-{dod['time']}@mi.university",
        f"DTSTAMP:{datetime.now(ZoneInfo('UTC')):%Y%m%dT%H%M%SZ}",
        f"DTSTART:{start:%Y%m%dT%H%M%SZ}", f"DTEND:{end:%Y%m%dT%H%M%SZ}",
        f"SUMMARY:День открытых дверей — {UNI['name']}", f"LOCATION:{where}",
        "BEGIN:VALARM", "TRIGGER:-PT2H", "ACTION:DISPLAY", "DESCRIPTION:День открытых дверей ММУ", "END:VALARM",
        "END:VEVENT", "END:VCALENDAR",
    ]
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")


# ---------------------------------------------------------------- проверка ввода

NAME_RE = re.compile(r"^[A-Za-zА-Яа-яЁё][A-Za-zА-Яа-яЁё\-' .]*$")


def clean_name(text: str) -> str | None:
    text = " ".join(text.split())
    parts = text.split(" ")
    if not (2 <= len(parts) <= 5) or len(text) > 100 or not NAME_RE.match(text):
        return None
    if any(len(p.strip(".")) < 2 for p in parts[:2]):
        return None
    return " ".join(p[:1].upper() + p[1:] for p in parts)


def clean_school(text: str) -> str | None:
    text = " ".join(text.split())
    return text if 2 <= len(text) <= 150 and re.search(r"[A-Za-zА-Яа-я0-9]", text) else None


def norm_phone(raw: str, trusted: bool = False) -> str | None:
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 11 and digits[0] in "78":
        return "+7" + digits[1:]
    if len(digits) == 10 and digits[0] == "9":
        return "+7" + digits
    if 10 <= len(digits) <= 15 and (trusted or raw.strip().startswith("+")):
        return "+" + digits
    return None


# ---------------------------------------------------------------- бот

dp = Dispatcher()
sheets: Sheets | None = None
leads = Leads(LEADS_PATH, None)


def parse_payload(payload: str | None) -> list[str] | None:
    """start-параметр: «<менеджер>» или «<менеджер>__<учебное заведение>»."""
    if not payload:
        return None
    key, _, inst = payload.partition(SEP)
    m = managers.get(key)
    if not m:
        return None
    return [key, inst if inst in m.get("institutions", {}) else ""]


def recipients(lead: dict | None) -> set[int]:
    """Заявка менеджера уходит ему; без ссылки — общим менеджерам."""
    src = lead.get("source") if lead else None
    m = managers.get(src[0]) if src else None
    return set(m["telegram_ids"]) if m and m.get("telegram_ids") else set(MANAGER_IDS)

async def notify_managers(bot: Bot, text: str, lead: dict | None = None) -> None:
    for uid in recipients(lead):
        try:
            await bot.send_message(uid, text)
        except Exception:
            log.warning("Не удалось отправить уведомление менеджеру %s", uid)


def lead_card(lead: dict) -> str:
    return (f"👤 {esc(lead.get('full_name', '—'))}\n🏫 {esc(lead.get('school', '—'))}\n"
            f"📞 {esc(lead.get('phone', '—'))}\n💬 {esc(lead.get('nick', '—'))} · ID {lead['id']}\n"
            f"🔗 {esc(source_label(lead.get('source')))}")


async def ask_step(message: Message, lead: dict) -> None:
    step = lead["step"]
    if step == "consent":
        await message.answer(
            f"Здравствуйте! 👋 Я — электронный менеджер приёмной комиссии «{esc(UNI['name'])}». "
            "Помогу выбрать направление, расскажу о формах обучения, стоимости и льготах "
            "и запишу вас на День открытых дверей.\n\nСначала — короткое знакомство, это займёт минуту."
        )
        await message.answer(
            esc(CONSENT_TEXT),
            reply_markup=KB([B("✅ Согласен(на)", "consent:yes")], [B("❌ Не согласен(на)", "consent:no")]),
        )
    elif step == "name":
        await message.answer("Как вас зовут? Напишите <b>ФИО полностью</b>, например: "
                             "<i>Иванов Иван Иванович</i>", reply_markup=ReplyKeyboardRemove())
    elif step == "school":
        await message.answer("В какой <b>школе</b> вы учитесь (или учились)? "
                             "Напишите номер или название и город.")
    elif step == "phone":
        await message.answer("Поделитесь <b>номером телефона</b> кнопкой ниже "
                             "или напишите его в формате <i>+7 999 123-45-67</i>.", reply_markup=PHONE_KB)
    else:
        await message.answer(f"С возвращением, {esc(short_name(lead))}! Что вас интересует?",
                             reply_markup=main_menu_kb())


async def finish_registration(message: Message, lead: dict) -> None:
    lead["step"] = "done"
    await leads.save(lead)
    await message.answer(f"Спасибо, {esc(short_name(lead))}! Знакомство завершено ✅",
                         reply_markup=ReplyKeyboardRemove())
    await message.answer("Что вас интересует? Выберите, с чего начать 👇", reply_markup=main_menu_kb())
    await notify_managers(message.bot, "🆕 <b>Новый абитуриент</b>\n" + lead_card(lead), lead)


@dp.message(CommandStart())
async def on_start(message: Message, command: CommandObject) -> None:
    user = message.from_user
    lead = leads.get(user.id) or leads.create(user, parse_payload(command.args))
    if not lead.get("source") and not lead.get("consent_at"):
        lead["source"] = parse_payload(command.args)
    lead["nick"] = nick(user)
    await leads.save(lead)
    await ask_step(message, lead)


@dp.message(Command("menu"))
async def on_menu(message: Message) -> None:
    lead = leads.get(message.from_user.id)
    if lead and lead["step"] == "done":
        await message.answer("Главное меню 👇", reply_markup=main_menu_kb())
    else:
        await on_start(message, CommandObject(command="start"))


@dp.message(Command("forget"))
async def on_forget(message: Message) -> None:
    done = await leads.forget(message.from_user.id)
    await message.answer(
        "Ваши данные удалены, согласие отозвано. Если захотите вернуться — нажмите /start."
        if done else "У меня нет сохранённых данных о вас.",
        reply_markup=ReplyKeyboardRemove(),
    )


@dp.message(F.contact)
async def on_contact(message: Message) -> None:
    lead = leads.get(message.from_user.id)
    if not lead or lead["step"] != "phone":
        return
    if message.contact.user_id != message.from_user.id:
        await message.answer("Отправьте, пожалуйста, <b>свой</b> номер кнопкой ниже.", reply_markup=PHONE_KB)
        return
    phone = norm_phone(message.contact.phone_number, trusted=True)
    if not phone:
        await message.answer("Не удалось разобрать номер. Напишите его вручную: <i>+7 999 123-45-67</i>")
        return
    lead["phone"] = phone
    await finish_registration(message, lead)


@dp.message(F.text & ~F.text.startswith("/"))
async def on_text(message: Message) -> None:
    lead = leads.get(message.from_user.id)
    if not lead:
        await message.answer("Нажмите /start, чтобы познакомиться 🙂")
        return
    step, text = lead["step"], message.text
    if step == "consent":
        await message.answer("Чтобы продолжить, нужно ваше согласие — нажмите кнопку «Согласен(на)» выше "
                             "или отправьте /start.")
    elif step == "name":
        name = clean_name(text)
        if not name:
            await message.answer("Напишите, пожалуйста, фамилию и имя (и отчество) буквами, "
                                 "например: <i>Иванов Иван Иванович</i>")
            return
        lead["full_name"], lead["step"] = name, "school"
        await leads.save(lead)
        await ask_step(message, lead)
    elif step == "school":
        school = clean_school(text)
        if not school:
            await message.answer("Напишите номер или название школы, например: <i>школа №57, Москва</i>")
            return
        lead["school"], lead["step"] = school, "phone"
        await leads.save(lead)
        await ask_step(message, lead)
    elif step == "phone":
        phone = norm_phone(text)
        if not phone:
            await message.answer("Не получилось распознать номер. Напишите его так: <i>+7 999 123-45-67</i> "
                                 "или нажмите кнопку «Поделиться номером».", reply_markup=PHONE_KB)
            return
        lead["phone"] = phone
        await finish_registration(message, lead)
    else:
        await message.answer("Я пока отвечаю по кнопкам 👇 Выберите раздел, а если вопрос особенный — "
                             "нажмите «Связаться с менеджером».", reply_markup=main_menu_kb())


async def show(cb: CallbackQuery, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    text = text if len(text) <= 4000 else text[:3990] + "…"
    try:
        await cb.message.edit_text(text, reply_markup=markup, disable_web_page_preview=True)
    except TelegramBadRequest as e:
        if "not modified" in str(e):
            return
        await cb.message.answer(text, reply_markup=markup, disable_web_page_preview=True)


@dp.callback_query()
async def on_callback(cb: CallbackQuery) -> None:
    data = cb.data or ""
    await cb.answer()
    user = cb.from_user
    lead = leads.get(user.id)

    # --- согласие
    if data.startswith("consent:"):
        if not lead:
            lead = leads.create(user, None)
        if data == "consent:yes":
            lead.update(consent_at=stamp(), step="name", nick=nick(user))
            await leads.save(lead)
            await cb.message.edit_reply_markup(reply_markup=None)
            await ask_step(cb.message, lead)
        else:
            await show(cb, "Без согласия на обработку данных я не смогу продолжить. "
                           "Если передумаете — нажмите /start. Вопросы можно задать по телефону: "
                           + ", ".join(UNI["phones"]))
        return

    if not lead or lead["step"] != "done":
        await cb.message.answer("Сначала давайте познакомимся — нажмите /start 🙂")
        return
    lead["nick"] = nick(user)

    if data == "noop":
        return
    if data == "menu":
        await show(cb, "Главное меню. Что вас интересует?", main_menu_kb())

    # --- направления
    elif data == "dirs":
        await show(cb, "🎓 <b>Направления подготовки</b>\n\nВыберите, как удобнее искать:", dirs_menu_kb())
    elif data == "dall":
        await show(cb, f"📚 <b>Все направления</b> ({len(DIRS)})", KB(*dir_buttons(list(DIRS)), [B("← Назад", "dirs")]))
    elif data == "dgrp":
        await show(cb, "🧭 <b>Выберите область</b>",
                   KB(*[[B(g["title"], f"grp:{g['id']}")] for g in GROUPS], [B("← Назад", "dirs")]))
    elif data.startswith("grp:"):
        g = next((x for x in GROUPS if x["id"] == data[4:]), None)
        if g:
            ids = [i for i, d in DIRS.items() if d["group"] == g["id"]]
            await show(cb, f"<b>{g['title']}</b>", KB(*dir_buttons(ids), [B("← Области", "dgrp")]))
    elif data.startswith("dir:") and data[4:] in DIRS:
        d = DIRS[data[4:]]
        if d["name"] not in lead["viewed"]:
            lead["viewed"].append(d["name"])
            await leads.save(lead, sync=False)
        await show(cb, direction_card(d), direction_kb(d))
    elif data.startswith("ds:"):
        _, did, sec = data.split(":")
        d = DIRS.get(did)
        if not d:
            return
        if sec == "forms":
            await show(cb, forms_text(d), back_to_dir(d))
        elif sec == "term":
            await show(cb, term_text(d), back_to_dir(d, [B("☎️ Уточнить у менеджера", "cb")]))
        elif sec == "price":
            rows = [[B(f"💳 {FORMS[f]['title']}", f"dp:{did}:{f}")] for f in forms_of(d)]
            await show(cb, f"💳 <b>Стоимость — {esc(d['name'])}</b>\n\nВыберите форму обучения:", back_to_dir(d, *rows))
        elif sec == "ben":
            await show(cb, benefits_text(d), back_to_dir(d))
        elif sec == "ege":
            await show(cb, ege_text(d), back_to_dir(d))
    elif data.startswith("dp:"):
        _, did, form = data.split(":")
        d = DIRS.get(did)
        if not d or form not in d["tariffs"]:
            return
        parts = [f"💳 <b>{esc(d['name'])} — {FORMS[form]['title']}</b>", "Стоимость на 2026/2027 учебный год", ""]
        for label, tid in tariff_ids(d, form):
            if label:
                parts.append(f"<b>Профиль «{esc(label)}»</b>")
            parts.append(tariff_text(TARIFFS[tid]))
            parts.append("")
        other = [[B(f"💳 {FORMS[f]['title']}", f"dp:{did}:{f}")] for f in forms_of(d) if f != form]
        await show(cb, "\n".join(parts), back_to_dir(d, *other))

    # --- подбор по предметам
    elif data == "ege":
        chosen = set(lead.get("subjects", []))
        await show(cb, "📝 <b>Подбор по предметам ЕГЭ</b>\n\nОтметьте предметы, которые вы сдаёте или готовы сдавать "
                       "(русский язык нужен везде, его отмечать не надо), и нажмите «Показать».", subjects_kb(chosen))
    elif data.startswith("sj:"):
        subj = SUBJECTS[int(data[3:])]
        chosen = set(lead.get("subjects", []))
        chosen ^= {subj}
        lead["subjects"] = sorted(chosen)
        await leads.save(lead, sync=False)
        await cb.message.edit_reply_markup(reply_markup=subjects_kb(chosen))
    elif data == "sjgo":
        chosen = set(lead.get("subjects", []))
        ids = [i for i, d in DIRS.items() if subjects_match(d, chosen)]
        if not chosen:
            await show(cb, "Отметьте хотя бы один предмет 🙂", subjects_kb(chosen))
        elif not ids:
            await show(cb, "С таким набором предметов подходящих направлений нет. Попробуйте добавить предметы "
                           "или свяжитесь с менеджером — подскажем варианты.", subjects_kb(chosen))
        else:
            await show(cb, f"🔍 Подходит <b>{len(ids)}</b> направлений для: {esc(', '.join(sorted(chosen)))}.\n"
                           "Некоторым нужны ещё вступительные испытания в вузе — это видно в разделе «Что сдавать».",
                       KB(*dir_buttons(ids), [B("✏️ Изменить предметы", "ege"), B("🏠 Меню", "menu")]))

    # --- общие разделы
    elif data == "ben":
        await show(cb, benefits_text(), KB(BACK_MENU, [B("🎓 Стоимость по направлениям", "dall")]))
    elif data == "sched":
        await show(cb, schedule_text(), KB([B("📅 Записаться на День открытых дверей", "dod")], BACK_MENU))
    elif data == "mgr":
        await show(cb, contacts_text(), KB([B("📞 Попросить перезвонить", "cb")], BACK_MENU))
    elif data == "cb":
        lead["callback"] = stamp()
        await leads.save(lead)
        await notify_managers(cb.bot, "📞 <b>Просьба перезвонить</b>\n" + lead_card(lead), lead)
        await show(cb, f"Готово! Передал вашу просьбу менеджеру — он перезвонит на {esc(lead['phone'])}. "
                       "Или позвоните сами: " + ", ".join(UNI["phones"]), KB(BACK_MENU))

    # --- день открытых дверей
    elif data == "dod":
        at = now()
        text = dod_intro()
        if lead.get("dod"):
            text += f"\n\n✅ Сейчас вы записаны на <b>{esc(dod_label(lead['dod']))}</b>. Выберите новую дату, чтобы перенести запись."
        await show(cb, text, calendar_kb(at.year, at.month, at))
    elif data.startswith("dm:"):
        y, m = map(int, data[3:].split("-"))
        await show(cb, dod_intro(), calendar_kb(y, m, now()))
    elif data.startswith("dd:"):
        d = date.fromisoformat(data[3:])
        at = now()
        slots = slots_for(d, at)
        if not slots:
            await show(cb, "На эту дату запись закрыта, выберите другую 🙂", calendar_kb(d.year, d.month, at))
            return
        rows = [[B(s, f"dt:{d.isoformat()}:{s.replace(':', '')}") for s in slots[i:i + 4]]
                for i in range(0, len(slots), 4)]
        rows.append([B("← Другая дата", f"dm:{d:%Y-%m}")])
        await show(cb, f"📅 <b>{fmt_date_ru(d)}</b>\n\nВыберите время визита:", KB(*rows))
    elif data.startswith("dt:"):
        _, iso, hm = data.split(":")
        d = date.fromisoformat(iso)
        time_s = f"{hm[:2]}:{hm[2:]}"
        if time_s not in slots_for(d, now()):
            await show(cb, "Это время уже недоступно, выберите другое 🙂", calendar_kb(d.year, d.month, now()))
            return
        await book(cb, lead, iso, time_s)
    elif data == "dodx":
        lead["dod"] = None
        await leads.save(lead)
        await notify_managers(cb.bot, "🚫 <b>Отмена записи на День открытых дверей</b>\n" + lead_card(lead), lead)
        await show(cb, "Запись отменена. Если захотите — запишитесь снова в любой момент.", KB(BACK_MENU))


async def book(cb: CallbackQuery, lead: dict, iso: str, time_s: str) -> None:
    d = date.fromisoformat(iso)
    if time_s not in slots_for(d, now()):
        await show(cb, "Это время уже недоступно, выберите другое 🙂", calendar_kb(d.year, d.month, now()))
        return
    dod = {"date": iso, "time": time_s, "location": OD_PLACE, "booked_at": stamp()}
    lead["dod"] = dod
    await leads.save(lead)
    await notify_managers(cb.bot, f"📅 <b>Запись на День открытых дверей</b>\n{fmt_date_ru(d)}, {time_s}\n"
                                  f"📍 {esc(dod['location'])}\n" + lead_card(lead), lead)
    await show(
        cb,
        "✅ <b>Вы записаны на День открытых дверей!</b>\n\n"
        f"📅 {fmt_date_ru(d)}\n🕘 {time_s}\n📍 {esc(dod['location'])}\n\n"
        "Я передал вашу запись приёмной комиссии. Файл ниже добавит событие в ваш календарь. "
        "Если планы изменятся — отмените запись или выберите другое время.",
        KB([B("🗓 Перенести", "dod"), B("🚫 Отменить запись", "dodx")], [B("🎓 Узнать о направлениях", "dirs")], BACK_MENU),
    )
    await cb.message.answer_document(
        BufferedInputFile(make_ics(lead, dod), filename="den-otkrytyh-dverei.ics"),
        caption="Напоминание для календаря 📅",
    )


# ---------------------------------------------------------------- служебные команды

@dp.message(Command("myid"))
async def on_myid(message: Message) -> None:
    """Подсказка для настройки: свой Telegram ID для ADMIN_IDS / MANAGER_IDS."""
    await message.answer(f"Ваш Telegram ID: <code>{message.from_user.id}</code>")


@dp.message(Command("stats"))
async def on_stats(message: Message) -> None:
    """Админ видит всех, менеджер — только своих абитуриентов."""
    uid = message.from_user.id
    mine = {k for k, m in managers.items() if uid in m.get("telegram_ids", [])}
    if uid not in ADMIN_IDS and not mine:
        return
    pool = [x for x in leads.data.values()
            if uid in ADMIN_IDS or (x.get("source") and x["source"][0] in mine)]
    done = [x for x in pool if x["step"] == "done"]
    booked = [x for x in done if x.get("dod")]
    by_day: dict[str, int] = {}
    for x in booked:
        by_day[x["dod"]["date"]] = by_day.get(x["dod"]["date"], 0) + 1
    lines = ["📊 <b>Статистика</b>", f"Начали диалог: {len(pool)}",
             f"Прошли знакомство: {len(done)}", f"Записаны на День открытых дверей: {len(booked)}",
             f"Просили перезвонить: {sum(1 for x in done if x.get('callback'))}"]
    if by_day:
        lines += ["", "<b>Записи по датам:</b>"]
        lines += [f"{date.fromisoformat(k):%d.%m.%Y} — {v}" for k, v in sorted(by_day.items())]
    await message.answer("\n".join(lines))


@dp.message(Command("links"))
async def on_links(message: Message, bot: Bot) -> None:
    """Админ получает ссылки всех менеджеров, менеджер из конфига — только свои."""
    uid = message.from_user.id
    visible = {k: m for k, m in managers.items() if uid in ADMIN_IDS or uid in m.get("telegram_ids", [])}
    if not visible:
        return
    me = await bot.get_me()
    for key, m in visible.items():
        lines = [f"<b>{esc(m['title'])}</b>", f"Ссылка менеджера:\nhttps://t.me/{me.username}?start={key}"]
        for inst, title in m.get("institutions", {}).items():
            lines.append(f"{esc(title)}:\nhttps://t.me/{me.username}?start={key}{SEP}{inst}")
        await message.answer("\n\n".join(lines), disable_web_page_preview=True)


async def main() -> None:
    global sheets
    logging.basicConfig(level=logging.INFO)
    bad = sum(1 for d in DIRS.values() for p in d["profiles"] for f in p["forms"] if f not in d["tariffs"])
    if bad:
        raise SystemExit(f"university.json: у {bad} форм обучения нет тарифа")
    if (os.getenv("GOOGLE_CREDENTIALS_JSON") or Path(GOOGLE_CREDENTIALS).exists()) and (managers or DEFAULT_SHEET_ID):
        try:
            sheets = Sheets(GOOGLE_CREDENTIALS, managers, DEFAULT_SHEET_ID)
            await asyncio.to_thread(sheets.ensure_all)
            leads.sheets = sheets
        except Exception:
            log.exception("Google-таблицы недоступны — заявки сохраняются только в %s", LEADS_PATH)
    else:
        log.warning("Google-таблицы не настроены — заявки сохраняются только в %s", LEADS_PATH)
    if not MANAGER_IDS:
        log.warning("MANAGER_IDS/ADMIN_IDS не заданы — уведомления менеджерам отключены")
    bot = Bot(os.environ["BOT_TOKEN"], default=DefaultBotProperties(parse_mode="HTML"))
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
