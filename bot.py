"""Каркас AI-бота в Telegram: меню, обо мне, продукты, кабинет, вопросы владельцу, рассылки, фото, подарок,
подписка на канал (по желанию), отчёт админам в 7:00 по Киеву, «Бот обновлён».
Запуск: python bot.py. Тексты в texts.py, настройки в config.py, база в db.py.
Дополнение продаж (launch.py + wfp.py + texts_launch.py) подключается само, если эти файлы есть в папке."""
import asyncio
import html
import logging
import os
import re
import tempfile
from collections import Counter
from datetime import datetime, timedelta

from telegram import (BotCommand, ReplyKeyboardRemove, MenuButtonCommands, MenuButtonDefault, BotCommandScopeChat, InlineKeyboardButton, InlineKeyboardMarkup, MenuButtonWebApp,
                      ReplyKeyboardMarkup, Update, WebAppInfo)
from telegram.constants import ParseMode
from telegram.error import Forbidden
from telegram.ext import (Application, ApplicationBuilder, CallbackQueryHandler, ChatMemberHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

import config
import booking
import db
import secretary
import texts as T

# Дополнение продаж: если в папке есть launch.py, бот умеет запуски и оплату. Ошибки в нём не прячем.
if os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), "launch.py")):
    import launch
else:
    launch = None

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("agent")
HTML = ParseMode.HTML
HERE = os.path.dirname(os.path.abspath(__file__))


# ================== клавиатуры ==================

def main_button():
    return T.BTN_LAUNCH if launch else T.BTN_MAIN


def menu_buttons():
    b = [T.BTN_KARTA, main_button(), T.BTN_MAIN, T.BTN_PRODUCTS, T.BTN_PRODUCTS_OLD, T.BTN_ASK, T.BTN_CABINET, *T.BTN_CABINET_OLD, T.BTN_CONTACTS, T.BTN_ADMIN]
    return set(b)


def kb_bottom(uid):
    """Нижнее меню: широкая главная кнопка сверху, дальше по 2 в ряд. Админам ещё «Управление»."""
    rows = [[T.BTN_KARTA], [main_button(), T.BTN_PRODUCTS], [T.BTN_ASK, T.BTN_CABINET], [T.BTN_CONTACTS]]
    if config.is_admin(uid):
        rows.append([T.BTN_ADMIN])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, is_persistent=True)


def kb(rows):
    """rows: [[("Текст", "callback или https://ссылка"), ...], ...]"""
    return InlineKeyboardMarkup([[btn(t, d) for t, d in r] for r in rows if r])


def btn(t, d):
    """Кнопка: ссылка, приложение «app:место» (открывает сайт на нужной услуге) или обычная кнопка."""
    if d.startswith("http"):
        return InlineKeyboardButton(t, url=d)
    if d.startswith("zp:"):  # «📅 Записаться»: календарь записи (если домен в Railway ещё не сделан, пишем «скоро»)
        u = booking.url(d[3:])
        return InlineKeyboardButton(t, web_app=WebAppInfo(u)) if u else InlineKeyboardButton(t, callback_data="zpoff")
    if d.startswith("app:"):
        return InlineKeyboardButton(t, web_app=WebAppInfo(f"{config.WEBAPP_URL}?s={d[4:]}"))
    return InlineKeyboardButton(t, callback_data=d)


def kb_nav(back=None):
    row = [(T.BTN_BACK, back)] if back else []
    return kb([row + [(T.BTN_HOME, "home")]])


def esc(s):
    return html.escape(str(s or ""))


def who(u):
    name = esc(u.full_name if hasattr(u, "full_name") else u.get("name"))
    nick = u.username if hasattr(u, "username") else u.get("username")
    return f"{name} (@{nick})" if nick else name


# ================== состояние человека (хранится в базе, не теряется после обновления) ==================

def state(uid, value=None):
    if value is None:
        return db.kv(f"st:{uid}") or ""
    return db.kv(f"st:{uid}", value)


def q_mark(chat_id, message_id, uid, pere=False):
    """Запомнить, кому отвечать, если админ нажмёт «Ответить» на этом сообщении.
    Номера сообщений у каждого админа свои, поэтому ключ = чат админа + номер сообщения."""
    db.kv(f"q:{chat_id}:{message_id}", f"{uid}|pere" if pere else uid)


def q_target(chat_id, reply):
    """Кому отвечать: (uid, это ответы «Пересборки»?). Сообщения до версии 1.26 записаны без чата:
    берём их, только если номер человека виден в тексте самого сообщения (иначе можно ошибиться человеком)."""
    v = db.kv(f"q:{chat_id}:{reply.message_id}")
    if v:
        uid, _, tag = v.partition("|")
        return int(uid), tag == "pere"
    old = db.kv(f"q:{reply.message_id}")
    if old and f"ID {old}" in ((reply.text or "") + (reply.caption or "")):
        return int(old), False
    return (-1, False) if old else (None, False)


# ================== отправка с фото / видео ==================

def media_path(rel):
    p = os.path.join(HERE, rel or "")
    return p if rel and os.path.isfile(p) else ""


async def send(bot, chat_id, text, markup=None, media=""):
    """Текст, а если есть файл в images/, то фото или видео с текстом. Telegram даёт под фото до 1024 знаков:
    более длинный текст идёт отдельным сообщением после фото. file_id запоминаем, чтобы не загружать файл каждый раз."""
    path = media_path(media)
    if path:
        fid_key = f"fid:{media}:{int(os.path.getmtime(path))}"
        fid = db.kv(fid_key)
        short = len(text) <= 1000
        is_video = path.lower().endswith((".mp4", ".mov"))
        try:
            src = fid or open(path, "rb")
            k = dict(caption=text if short else None, parse_mode=HTML, reply_markup=markup if short else None)
            m = await (bot.send_video(chat_id, src, **k) if is_video else bot.send_photo(chat_id, src, **k))
            if not fid:
                got = m.video.file_id if is_video and m.video else (m.photo[-1].file_id if m.photo else "")
                if got:
                    db.kv(fid_key, got)
            if short:
                return m
        except Exception as e:
            log.warning("media %s: %s", media, e)
    return await bot.send_message(chat_id, text, parse_mode=HTML, reply_markup=markup, disable_web_page_preview=True)


# ================== админам ==================

async def notify_admins(bot, text, **k):
    for a in config.ADMIN_IDS:
        try:
            await bot.send_message(a, text, parse_mode=HTML, disable_web_page_preview=True, **k)
        except Exception as e:
            log.warning("admin notify %s: %s", a, e)


# ================== подписка на канал (по желанию) ==================

async def gate_ok(bot, chat_id, uid, src=None, is_new=False):
    """True, если можно дальше. Если канал не задан, человек уже подписан или бот не может проверить, пропускаем."""
    if not T.CHANNEL or config.is_admin(uid) or db.kv(f"gate:{uid}") == "1":
        return True
    try:
        m = await bot.get_chat_member(T.CHANNEL, uid)
        if m.status in ("member", "administrator", "creator", "restricted"):
            db.kv(f"gate:{uid}", "1")
            db.log_ev(uid, "gate_ok")
            return True
    except Exception as e:
        log.warning("gate %s: %s", T.CHANNEL, e)
        day = datetime.now(config.TZ).strftime("%Y-%m-%d")
        if db.kv("gate_warn") != day:  # админам раз в сутки
            db.kv("gate_warn", day)
            await notify_admins(bot, T.ADMIN_GATE_WARN.format(channel=esc(T.CHANNEL)))
        return True
    if src is not None:  # запомнить, куда человек шёл, чтобы продолжить после подписки
        db.kv(f"gate_src:{uid}", src)
        db.kv(f"gate_new:{uid}", "1" if is_new else "")
    url = "https://t.me/" + T.CHANNEL.lstrip("@")
    await bot.send_message(chat_id, T.GATE, parse_mode=HTML,
                           reply_markup=kb([[(T.BTN_GATE_SUB, url)], [(T.BTN_GATE_CHECK, "gate")]]))
    return False


# ================== старт и меню ==================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    chat_id = update.effective_chat.id
    src = (context.args[0] if context.args else "")[:40]
    is_new = db.touch_user(u.id, u.full_name, u.username or "", src)
    await restore_app_button(context.bot, chat_id, u.id)  # человек не дописал дату или вопрос
    state(u.id, "")
    db.log_ev(u.id, "start", src)
    if is_new:
        await send(context.bot, chat_id, T.WELCOME.format(name=esc(u.first_name), owner=T.OWNER_ROD),
                   kb_bottom(u.id), T.PHOTOS.get("welcome"))
        total, _, _ = db.stats()
        if not config.is_admin(u.id):
            await notify_admins(context.bot, T.ADMIN_NEW_USER.format(who=who(u), src=esc(src or "напрямую"), total=total))
    elif src not in ("karta", "pere") and not src.startswith("zapis"):  # по ссылке на прогноз или «Пересборку» сразу к делу, без «С возвращением»
        await update.message.reply_text(T.WELCOME_BACK.format(name=esc(u.first_name)), parse_mode=HTML,
                                        reply_markup=kb_bottom(u.id))
    if not await gate_ok(context.bot, chat_id, u.id, src, is_new):
        return
    await after_start(context, chat_id, u.id, src, is_new)


async def after_start(context, chat_id, uid, src, is_new):
    """Что делать после старта (и после подписки на канал): подарок новым и раздел по метке ?start=..."""
    if (is_new or src == "gift") and T.GIFT_FILE:
        await send_gift(context.bot, chat_id, uid)
    if is_new and src not in ("karta", "pere") and not src.startswith("zapis"):
        await context.bot.send_message(chat_id, T.KARTA_OFFER.format(year=T.KARTA_YEAR), parse_mode=HTML,
                                       reply_markup=kb([[(T.BTN_KARTA_GO, "karta")]]))
    # Метка ?start=... может сразу открывать раздел: ?start=p1 → продукт p1, ?start=ask → вопрос, ?start=about
    if launch and await launch.on_start(context, chat_id, uid, src):
        pass  # продажи: карточка запуска, воронка-магнит или тест по метке
    elif src in T.PRODUCTS:
        await show_product(chat_id, context, src, uid=uid)
    elif src.startswith("w_") and src[2:] in T.PRODUCTS:  # из приложения: «Написать Елене» по услуге
        await ask_start(chat_id, context, uid, src[2:])
    elif src == "ask":
        await ask_start(chat_id, context, uid)
    elif src == "about":
        await show_about(chat_id, context, uid)
    elif src == "karta":
        await karta_choose(chat_id, context, uid)
    elif src == "pere":
        await pere_open(chat_id, context, uid)
    elif src == "zapis" or src.startswith("zapis_"):  # запись через календарь, можно сразу с услугой: zapis_diag
        await booking.send_invite(context.bot, chat_id, uid, src[6:])


async def send_gift(bot, chat_id, uid):
    path = media_path(T.GIFT_FILE)
    if not path:
        return
    fid_key = f"fid:{T.GIFT_FILE}:{int(os.path.getmtime(path))}"
    fid = db.kv(fid_key)
    try:
        m = await bot.send_document(chat_id, fid or open(path, "rb"), caption=T.GIFT_TEXT, parse_mode=HTML)
        if not fid and m.document:
            db.kv(fid_key, m.document.file_id)
        db.log_ev(uid, "gift")
    except Exception as e:
        log.warning("gift: %s", e)


async def menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state(update.effective_user.id, "")
    await update.message.reply_text(T.MENU_HINT, reply_markup=kb_bottom(update.effective_user.id))


async def myid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(f"Ваш Telegram ID: <code>{update.effective_user.id}</code>", parse_mode=HTML)


# ================== разделы ==================

async def show_about(chat_id, context, uid=0):
    db.log_ev(uid, "about")
    await send(context.bot, chat_id, T.ABOUT, kb_nav(), T.PHOTOS.get("about"))


async def show_products(chat_id, context, edit_msg=None, uid=0):
    db.log_ev(uid, "products")
    rows = [[(name, f"prod:{key}")] for key, (name, _) in T.PRODUCTS.items()]
    if config.WEBAPP_URL:  # первой кнопкой красивая мастерская (сайт)
        rows.insert(0, [(T.BTN_OPEN_MASTERSKAYA, "app:uslugi")])
    if launch:
        rows = launch.product_rows() + rows
    rows.append([(T.BTN_HOME, "home")])
    if edit_msg and getattr(edit_msg, "text", None):
        try:
            await edit_msg.edit_text(T.PRODUCTS_TITLE, parse_mode=HTML, reply_markup=kb(rows))
            return
        except Exception:
            pass
    await context.bot.send_message(chat_id, T.PRODUCTS_TITLE, parse_mode=HTML, reply_markup=kb(rows))


async def show_product(chat_id, context, key, edit_msg=None, uid=0):
    name, text = T.PRODUCTS[key]
    rows = [[(T.BTN_WRITE_ME, f"write:{key}")], [(T.BTN_BACK, "products"), (T.BTN_HOME, "home")]]
    if key in T.BOOK_SERVICES:  # запись через календарь
        rows.insert(0, [(T.BTN_BOOK, f"zp:{key}")])
    if config.WEBAPP_URL:  # эта же услуга красиво, на сайте
        rows.insert(0, [(T.BTN_SEE_PRETTY, f"app:{key}")])
    if T.PRICES.get(key):
        rows.insert(0, [(T.BTN_WANT, f"want:{key}")])
    elif config.is_admin(uid):  # цены ещё нет: админы видят кнопку, чтобы проверить оплату
        rows.insert(0, [(T.BTN_WANT_ADMIN, f"want:{key}")])
    markup = kb(rows)
    media = T.PRODUCT_PHOTOS.get(key)
    if edit_msg and getattr(edit_msg, "text", None) and not media_path(media):
        try:
            await edit_msg.edit_text(text, parse_mode=HTML, reply_markup=markup, disable_web_page_preview=True)
            return
        except Exception:
            pass
    await send(context.bot, chat_id, text, markup, media)


async def show_cabinet(chat_id, context, uid):
    db.log_ev(uid, "cabinet")
    u = db.user(uid) or {}
    since = datetime.fromtimestamp(u.get("joined") or 0, config.TZ).strftime("%d.%m.%Y") if u.get("joined") else "сегодня"
    extra, markup = "", None
    if launch:
        extra = launch.cabinet_line(uid)
        m = launch.member(uid)
        markup = (launch.pay_more_kb(m) if m else None) or kb([[(T.BTN_LAUNCH, "lc:card")], [(T.BTN_HOME, "home")]])
    markup = markup or kb([[(T.BTN_PRODUCTS, "products")], [(T.BTN_HOME, "home")]])
    await context.bot.send_message(chat_id, T.CABINET.format(name=esc(u.get("name")), since=since, extra=extra or T.CABINET_EMPTY_EXTRA),
                                   parse_mode=HTML, reply_markup=markup)


async def show_contacts(chat_id, context, uid=0):
    db.log_ev(uid, "contacts")
    rows = [[(T.BTN_WRITE_ME, "write:contacts")], [(T.BTN_HOME, "home")]]
    if launch:  # в боте с продажами «Обо мне» живёт здесь, потому что главная кнопка меню занята запуском
        rows[1].insert(0, (T.BTN_MAIN, "about"))
    await send(context.bot, chat_id, T.CONTACTS, kb(rows), T.PHOTOS.get("contacts"))


async def ask_start(chat_id, context, uid, topic=""):
    state(uid, f"ask:{topic}")
    # На Android синяя кнопка приложения сжимает поле для сообщения почти до нуля: убираем её, пока человек пишет.
    await set_app_button(context.bot, chat_id, False)
    if topic in ("karta", "karta2") and is_uk(uid):
        text, cancel = T.KARTA_UK["Q"], T.KARTA_UK["BTN_CANCEL"]
    else:
        text, cancel = T.ASK, T.BTN_CANCEL
    await context.bot.send_message(chat_id, text, parse_mode=HTML, reply_markup=kb([[(cancel, "ask_cancel")]]))


async def show_admin(chat_id, context, edit_msg=None):
    total, week, src = db.stats()
    sources = "\n".join(f"• {esc(s)}: {n}" for s, n in src) or "• пока никого"
    text = T.ADMIN_MENU.format(total=total, week=week, sources=sources)
    rows = [[(T.BTN_BROADCAST, "bc"), (T.BTN_REPORT, "report")], [(T.BTN_PERE_LIST, "pa:0")],
            [(T.BTN_POST, "wp")], [(T.BTN_KRUG_POST, "kp"), (T.BTN_KRUG_FIX, "kfix")], [(T.BTN_KRUG_MOVE, "km")], [(T.BTN_STATS, "adm")]]
    if launch:
        rows = launch.admin_rows() + rows
    if secretary.allowed(chat_id):  # секретарь только у Елены
        rows = [[(T.BTN_SEC, "sc:m")]] + rows
    markup = kb(rows)
    if edit_msg:
        try:
            await edit_msg.edit_text(text, parse_mode=HTML, reply_markup=markup)
            return
        except Exception:
            pass
    await context.bot.send_message(chat_id, text, parse_mode=HTML, reply_markup=markup)


# ================== подарок: что принесёт год (карта года по дате рождения) ==================

def reduce22(n):
    while n > 22:
        n -= 22
    return n


def digit_sum(year):
    return sum(int(c) for c in str(year))


def karta_numbers(birth_year):
    """Расчёт Елены. А = сумма цифр года рождения (>22 → −22). Б = сумма цифр года прогноза (2027 → 11, Сила).
    Личный аркан года = А + Б (>22 → −22). Возвращает (А, личный аркан). 22 = Шут."""
    a = reduce22(digit_sum(birth_year))
    return a, reduce22(a + reduce22(digit_sum(T.KARTA_YEAR)))


MONTHS = {"янв": 1, "фев": 2, "мар": 3, "апр": 4, "мая": 5, "май": 5, "июн": 6, "июл": 7, "авг": 8, "сен": 9,
          "окт": 10, "ноя": 11, "дек": 12, "січ": 1, "лют": 2, "бер": 3, "кві": 4, "тра": 5, "чер": 6, "лип": 7,
          "сер": 8, "вер": 9, "жов": 10, "лис": 11, "гру": 12}


def parse_date(text):
    """Дата рождения: «14.03.1985», «14 03 1985», «14/3/1985», «14 марта 1985». Возвращает datetime или None."""
    t = (text or "").lower()
    m = re.search(r"(\d{1,2})\D+(\d{1,2})\D+(\d{4})", t)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    else:
        m = re.search(r"(\d{1,2})\s*([а-яіїєґ]+)\.?\s*(\d{4})", t)
        if not m or m.group(2)[:3] not in MONTHS:
            return None
        d, mo, y = int(m.group(1)), MONTHS[m.group(2)[:3]], int(m.group(3))
    try:
        dt = datetime(y, mo, d)
    except ValueError:
        return None
    return dt if 1900 <= y and dt <= datetime.now() else None


def is_uk(uid):
    return db.kv(f"lang:{uid}") == "uk"


def kt(uid, key, ru):
    """Текст прогноза на языке, который выбрал человек (русский по умолчанию)."""
    return T.KARTA_UK[key] if is_uk(uid) else ru


async def karta_choose(chat_id, context, uid):
    """Первый шаг прогноза: выбор языка."""
    state(uid, "")
    db.log_ev(uid, "karta_open")
    await context.bot.send_message(chat_id, T.KARTA_LANG.format(year=T.KARTA_YEAR), parse_mode=HTML,
                                   reply_markup=kb([[(T.BTN_LANG_UK, "kl:uk"), (T.BTN_LANG_RU, "kl:ru")]]))


async def karta_start(chat_id, context, uid, other=False):
    state(uid, "karta2" if other else "karta")
    if other:
        text = kt(uid, "ASK_OTHER", T.KARTA_ASK_OTHER)
    else:
        text = kt(uid, "ASK", T.KARTA_ASK).format(year=T.KARTA_YEAR)
    # На некоторых телефонах (Android) синяя кнопка приложения и нижнее меню сжимают поле для сообщения
    # почти до нуля. На время ввода даты убираем и то и другое, после прогноза возвращаем.
    await set_app_button(context.bot, chat_id, False)
    await context.bot.send_message(chat_id, text, parse_mode=HTML, reply_markup=ReplyKeyboardRemove())


async def restore_app_button(bot_, chat_id, uid):
    """Вернуть кнопку приложения, если человек ушёл из ввода даты или вопроса."""
    st = state(uid)
    if st in ("karta", "karta2") or st.startswith("ask") or st.startswith("pere:"):
        await set_app_button(bot_, chat_id, True)


async def set_app_button(bot_, chat_id, on):
    if config.is_admin(chat_id):  # у админов на этом месте всегда «Меню» со служебными командами
        on = False
    try:
        await bot_.set_chat_menu_button(chat_id=chat_id, menu_button=MenuButtonDefault() if on else MenuButtonCommands())
    except Exception as e:
        log.warning("menu button: %s", e)


async def karta_result(chat_id, context, uid, d, other=False):
    """d: дата рождения. Расчёт только по году (система Елены), дату показываем человеку."""
    a, n = karta_numbers(d.year)
    uk = is_uk(uid)
    ru_name, roman = T.ARKAN_NAMES[n]
    names = T.ARKAN_NAMES_UK if uk else {k: v[0] for k, v in T.ARKAN_NAMES.items()}
    body = (T.ARKANS_UK if uk else T.ARKANS)[n]
    state(uid, "")
    db.log_ev(uid, "karta", ru_name)
    if uk:
        db.log_ev(uid, "karta_uk", ru_name)
    db.kv(f"karta{'2' if other else ''}:{uid}", f"дата рождения {d:%d.%m.%Y}, аркан года {ru_name}" + (", по-украински" if uk else ""))
    y = T.KARTA_YEAR
    head = kt(uid, "HEAD", T.KARTA_HEAD).format(year=y, name=names[n], roman=roman, birth=names[a],
                                                fon=T.KARTA_FON_UK if uk else T.KARTA_FON, date=f"{d:%d.%m.%Y}")
    text = head + body + kt(uid, "TAIL", T.KARTA_TAIL)
    media = T.KARTA_CARD_PHOTO.format(n=n)
    media = media if media_path(media) else T.KARTA_PHOTO
    # возвращаем кнопку приложения и нижнее меню, потом прогноз с кнопками
    await set_app_button(context.bot, chat_id, True)
    await context.bot.send_message(chat_id, kt(uid, "MENU_BACK", T.KARTA_MENU_BACK), reply_markup=kb_bottom(uid))
    markup = kb([[(kt(uid, "BTN_MORE", T.BTN_KARTA_MORE).format(year=y), "write:karta2" if other else "write:karta")],
                 [(kt(uid, "BTN_OTHER", T.BTN_KARTA_OTHER), "karta2")], [(kt(uid, "BTN_HOME", T.BTN_HOME), "home")]])
    await send(context.bot, chat_id, text, markup, media)


# ================== кнопки под сообщениями ==================

async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    try:
        await q.answer()
    except Exception:
        pass
    uid, chat_id, data = update.effective_user.id, update.effective_chat.id, q.data or ""
    if data.startswith("rs:") and config.is_admin(uid):
        await restore_callback(q, context, uid, data)
        return
    if data == "gate":
        if T.CHANNEL and not config.is_admin(uid):
            db.kv(f"gate:{uid}", "")
        if await gate_ok(context.bot, chat_id, uid):
            await context.bot.send_message(chat_id, T.GATE_OK, reply_markup=kb_bottom(uid))
            src = db.kv(f"gate_src:{uid}") or ""
            fresh = db.kv(f"gate_new:{uid}") == "1"
            db.kv(f"gate_src:{uid}", "")
            db.kv(f"gate_new:{uid}", "")
            await after_start(context, chat_id, uid, src, fresh)
        else:
            await context.bot.send_message(chat_id, T.GATE_NOT_YET)
        return
    if not config.is_admin(uid) and not await gate_ok(context.bot, chat_id, uid):
        return
    if launch and data.startswith("lc:"):
        await launch.on_callback(update, context, data)
    elif data.startswith("bk:"):
        await booking.person_callback(q, context, uid, chat_id, data)
    elif data == "zpoff":
        await context.bot.send_message(chat_id, T.BK_OFF, parse_mode=HTML, reply_markup=kb([[(T.BTN_WRITE_ME, "write:zapis")]]))
    elif data.startswith("sc:") and secretary.allowed(uid):
        await secretary.on_callback(q, context, uid, chat_id, data)
    elif data == "home":
        await restore_app_button(context.bot, chat_id, uid)
        state(uid, "")
        await context.bot.send_message(chat_id, T.MENU_HINT, reply_markup=kb_bottom(uid))
    elif data == "about":
        await show_about(chat_id, context, uid)
    elif data == "karta":
        await karta_choose(chat_id, context, uid)
    elif data in ("kl:ru", "kl:uk"):
        db.kv(f"lang:{uid}", data[3:])
        await karta_start(chat_id, context, uid)
    elif data == "karta2":
        await karta_start(chat_id, context, uid, other=True)
    elif data == "products":
        await show_products(chat_id, context, q.message, uid)
    elif data.startswith("prod:") and data[5:] in T.PRODUCTS:
        db.log_ev(uid, "product", data[5:])
        await show_product(chat_id, context, data[5:], q.message, uid)
    elif data.startswith("want:") and data[5:] in T.PRODUCTS:
        await pay_start(chat_id, context, uid, data[5:])
    elif config.is_admin(uid) and data[:3] in ("po:", "pn:"):
        await pay_decide(q, context, uid, data[3:], data[:3] == "po:")
    elif data.startswith("pr:"):
        await pere_callback(q, context, uid, chat_id, data)
    elif config.is_admin(uid) and data.startswith("pa:"):
        await pere_list(chat_id, context, int(data[3:]), q.message)
    elif config.is_admin(uid) and data.startswith("pv:"):
        await pere_send_answers(context, chat_id, int(data[3:]))
    elif config.is_admin(uid) and data.startswith("pf:"):
        state(uid, f"pfb:{data[3:]}")
        await context.bot.send_message(chat_id, T.PERE_FB_ASK.format(who=pere_who(int(data[3:]))), parse_mode=HTML,
                                       reply_markup=kb([[(T.BTN_CANCEL, "ask_cancel")]]))
    elif config.is_admin(uid) and data == "kfix":
        await krug_fix(chat_id, context)
    elif config.is_admin(uid) and data == "kp":
        await krug_preview(chat_id, context, uid)
    elif config.is_admin(uid) and data == "kp_go":
        await krug_publish(chat_id, context, uid)
    elif config.is_admin(uid) and data == "km":
        await krug_move_preview(chat_id, context, uid)
    elif config.is_admin(uid) and data == "km_go":
        await krug_move_publish(chat_id, context, uid)
    elif config.is_admin(uid) and data == "wp":
        await post_preview(chat_id, context, uid)
    elif config.is_admin(uid) and data == "wp_go":
        await post_publish(chat_id, context, uid)
    elif config.is_admin(uid) and data == "wp_no":
        state(uid, "")
        await context.bot.send_message(chat_id, T.POST_CANCELLED)
    elif data.startswith("write:"):
        await ask_start(chat_id, context, uid, data[6:])
    elif data == "ask_cancel":
        await restore_app_button(context.bot, chat_id, uid)
        state(uid, "")
        await context.bot.send_message(chat_id, T.ASK_CANCELLED, reply_markup=kb_bottom(uid))
    elif config.is_admin(uid) and data == "adm":
        await show_admin(chat_id, context, q.message)
    elif config.is_admin(uid) and data == "report":
        await context.bot.send_message(chat_id, report_text(), parse_mode=HTML)
    elif config.is_admin(uid) and launch and data == "members":
        await context.bot.send_message(chat_id, launch.members_text(), parse_mode=HTML)
    elif config.is_admin(uid) and launch and data == "wfptest":
        await launch.wfptest(context.bot, chat_id, uid)
    elif config.is_admin(uid) and data == "bc":
        state(uid, "bc_wait")
        await context.bot.send_message(chat_id, T.BC_ASK, reply_markup=kb([[(T.BTN_CANCEL, "bc_no")]]))
    elif config.is_admin(uid) and data == "bc_go":
        await broadcast(context, chat_id, uid)
    elif config.is_admin(uid) and data == "bc_edit":
        state(uid, "bc_wait")
        await context.bot.send_message(chat_id, T.BC_ASK, reply_markup=kb([[(T.BTN_CANCEL, "bc_no")]]))
    elif config.is_admin(uid) and data == "bc_no":
        state(uid, "")
        db.kv(f"bc_src:{uid}", "")
        await context.bot.send_message(chat_id, T.BC_CANCELLED, reply_markup=kb_bottom(uid))


# ================== сообщения людей ==================


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if not msg or update.effective_chat.type != "private":
        return
    u = update.effective_user
    uid, chat_id = u.id, msg.chat_id
    db.touch_user(uid, u.full_name, u.username or "")
    text = msg.text or ""

    # 1) Кнопки нижнего меню всегда первыми: человек не «застревает» в вопросе или рассылке
    if text in menu_buttons():
        await restore_app_button(context.bot, chat_id, uid)
        state(uid, "")
        if not await gate_ok(context.bot, chat_id, uid):
            return
        if text == T.BTN_KARTA:
            await karta_choose(chat_id, context, uid)
        elif launch and text == T.BTN_LAUNCH:
            await launch.show_card(context.bot, chat_id, uid)
        elif text == T.BTN_MAIN:
            await show_about(chat_id, context, uid)
        elif text in (T.BTN_PRODUCTS, T.BTN_PRODUCTS_OLD):
            if text == T.BTN_PRODUCTS_OLD:  # у человека старое меню: присылаем новое с «Моя мастерская»
                await context.bot.send_message(chat_id, T.MENU_UPDATED, reply_markup=kb_bottom(uid))
            await show_products(chat_id, context, uid=uid)
        elif text == T.BTN_ASK:
            await ask_start(chat_id, context, uid)
        elif text == T.BTN_CABINET or text in T.BTN_CABINET_OLD:
            if text in T.BTN_CABINET_OLD:  # у человека старое меню: присылаем новое с «Твои приобретения»
                await context.bot.send_message(chat_id, T.MENU_UPDATED, reply_markup=kb_bottom(uid))
            await show_cabinet(chat_id, context, uid)
        elif text == T.BTN_CONTACTS:
            await show_contacts(chat_id, context, uid)
        elif text == T.BTN_ADMIN and config.is_admin(uid):
            await show_admin(chat_id, context)
        elif text == T.BTN_ADMIN:  # у человека осталось старое меню с «Управлением»
            await msg.reply_text(T.MENU_HINT, reply_markup=kb_bottom(uid))
        return

    # 2) Админ отвечает на вопрос: «Ответить» на сообщение с вопросом
    if config.is_admin(uid) and msg.reply_to_message:
        target, is_pere = q_target(chat_id, msg.reply_to_message)
        if target == -1:  # старое сообщение, по которому нельзя точно понять, кому ответ
            await msg.reply_text(T.ADMIN_ANSWER_OLD)
            return
        if target:
            try:
                await context.bot.send_message(int(target), T.ANSWER_FROM_OWNER.format(owner=T.OWNER_ROD, text=esc(text or msg.caption)),
                                               parse_mode=HTML)
                if not text:  # голосовое, фото, видео: пересылаем как есть
                    await context.bot.copy_message(int(target), chat_id, msg.message_id)
                if is_pere:  # обратная связь по «Пересборке» дана: значок 🙏 в списке убирается
                    db.kv(f"pere_fbreq:{target}", "")
                await msg.reply_text(T.ADMIN_ANSWER_OK)
            except Exception:
                await msg.reply_text(T.ADMIN_ANSWER_FAIL)
            return

    st = state(uid)

    # 3б) Секретарь Елены: ждёт текст записи или дату
    if st.startswith("sec:") and secretary.allowed(uid):
        await secretary.on_text(context, msg, uid, st)
        return

    # 3а) Админ даёт обратную связь по «Пересборке»: уходит человеку как «Ответ от Елены»
    if config.is_admin(uid) and st.startswith("pfb:"):
        target = int(st[4:])
        state(uid, "")
        try:
            if text:
                await context.bot.send_message(target, T.ANSWER_FROM_OWNER.format(owner=T.OWNER_ROD, text=esc(text)), parse_mode=HTML)
            else:
                await context.bot.send_message(target, T.ANSWER_FROM_OWNER.format(owner=T.OWNER_ROD, text=esc(msg.caption or "")).rstrip(),
                                               parse_mode=HTML)
                await context.bot.copy_message(target, chat_id, msg.message_id)
            db.kv(f"pere_fbreq:{target}", "")  # ответ дан: значок 🙏 в списке убирается
            await msg.reply_text(T.PERE_FB_SENT, reply_markup=kb_bottom(uid))
        except Exception:
            await msg.reply_text(T.ADMIN_ANSWER_FAIL, reply_markup=kb_bottom(uid))
        return

    # 3) Админ готовит рассылку: показываем превью
    if config.is_admin(uid) and st == "bc_wait":
        db.kv(f"bc_src:{uid}", f"{chat_id}:{msg.message_id}")
        state(uid, "bc_ready")
        await context.bot.copy_message(chat_id, chat_id, msg.message_id)
        n = len([i for i in db.active_ids() if not config.is_admin(i)])
        await context.bot.send_message(chat_id, T.BC_PREVIEW.format(n=n),
                                       reply_markup=kb([[(T.BTN_SEND, "bc_go")], [(T.BTN_EDIT, "bc_edit"), (T.BTN_NOT_NOW, "bc_no")]]))
        return

    # 4а) Человек пишет дату рождения для прогноза на год
    if st in ("karta", "karta2"):
        d = parse_date(text)
        if d:
            await karta_result(chat_id, context, uid, d, other=st == "karta2")
        else:
            await msg.reply_text(kt(uid, "BAD", T.KARTA_BAD), parse_mode=HTML)
        return

    # 4в) «Пересборка»: ответ на вопрос (текст или голосовое)
    if st.startswith("pere:"):
        await pere_answer(context, msg, uid, st)
        return

    # 4б) Человек присылает квитанцию об оплате
    if st.startswith("pay:"):
        await pay_receipt(context, msg, u, st[4:])
        return

    # 4) Человек задаёт вопрос: передаём админам
    if st.startswith("ask"):
        topic = st.split(":", 1)[1] if ":" in st else ""
        await set_app_button(context.bot, chat_id, True)
        state(uid, "")
        db.log_ev(uid, "question", topic)
        head = T.ADMIN_QUESTION.format(who=who(u), uid=uid, text=esc(text or msg.caption or "(голосовое или файл ниже)"))
        if topic:
            title = launch.topic_title(topic) if launch else ""
            if topic == "karta":
                title = T.KARTA_TOPIC.format(year=T.KARTA_YEAR) + f" ({db.kv(f'karta:{uid}') or ''})"
            elif topic == "karta2":
                title = T.KARTA_TOPIC_OTHER.format(year=T.KARTA_YEAR) + f" ({db.kv(f'karta2:{uid}') or ''})"
            elif topic in T.TOPIC_TITLES:
                title = T.TOPIC_TITLES[topic]
            title = title or T.PRODUCTS.get(topic, (topic,))[0]
            head = f"Тема: <b>{esc(title)}</b>\n" + head
        for a in config.ADMIN_IDS:
            try:
                m = await context.bot.send_message(a, head, parse_mode=HTML)
                q_mark(a, m.message_id, uid)
                if not text:
                    m2 = await context.bot.copy_message(a, chat_id, msg.message_id)
                    q_mark(a, m2.message_id, uid)
            except Exception as e:
                log.warning("question to admin: %s", e)
        sent = T.KARTA_UK["Q_SENT"] if topic in ("karta", "karta2") and is_uk(uid) else T.ASK_SENT
        await msg.reply_text(sent, reply_markup=kb_bottom(uid))
        return

    # 5) Кодовые слова продаж (воронки, тест) и служебные сообщения админов, если подключена система продаж
    if launch and await launch.on_message(context, msg, u):
        return

    # 6) Всё остальное: мягко возвращаем в меню
    await msg.reply_text(T.UNKNOWN, reply_markup=kb_bottom(uid))


# ================== оплата на карту: квитанцию проверяет человек ==================

def product_price(key):
    return T.PRICES.get(key) or "уточняется"


async def pay_start(chat_id, context, uid, key):
    name = T.PRODUCTS[key][0]
    db.log_ev(uid, "want", key)
    if not config.PAY_CARD:
        await context.bot.send_message(chat_id, T.PAY_NO_CARD, reply_markup=kb([[(T.BTN_WRITE_ME, f"write:{key}")]]))
        await notify_admins(context.bot, T.ADMIN_PAY_NO_CARD)
        return
    state(uid, f"pay:{key}")
    card = " ".join(config.PAY_CARD[i:i + 4] for i in range(0, len(config.PAY_CARD), 4))
    await context.bot.send_message(chat_id, T.PAY_REQ.format(name=esc(name), price=esc(product_price(key)), card=card),
                                   parse_mode=HTML, reply_markup=kb([[(T.BTN_CANCEL, "ask_cancel")]]))


async def pay_receipt(context, msg, u, key):
    uid, chat_id = u.id, msg.chat_id
    if not (msg.photo or msg.document):
        await msg.reply_text(T.PAY_NEED_PHOTO, reply_markup=kb([[(T.BTN_CANCEL, "ask_cancel")]]))
        return
    if key not in T.PRODUCTS:
        state(uid, "")
        return
    state(uid, "")
    db.log_ev(uid, "pay_sent", key)
    pid = str(int(db.kv("pay_n") or 0) + 1)
    db.kv("pay_n", pid)
    db.kv(f"pay:{pid}", f"{uid}|{key}|wait")
    head = T.ADMIN_PAY.format(who=who(u), uid=uid, name=esc(T.PRODUCTS[key][0]), price=esc(product_price(key)))
    markup = kb([[(T.BTN_PAY_OK, f"po:{pid}")], [(T.BTN_PAY_NO, f"pn:{pid}")]])
    sent = []
    for a in config.ADMIN_IDS:
        try:
            m = await context.bot.copy_message(a, chat_id, msg.message_id, caption=head, parse_mode=HTML, reply_markup=markup)
            sent.append(f"{a}:{m.message_id}")
        except Exception as e:
            log.warning("receipt to admin %s: %s", a, e)
    db.kv(f"paymsg:{pid}", ",".join(sent))
    await msg.reply_text(T.PAY_SENT, reply_markup=kb_bottom(uid))


async def pay_decide(q, context, admin_id, pid, ok):
    rec = db.kv(f"pay:{pid}") or ""
    if rec.count("|") != 2:
        return
    uid, key, status = rec.split("|")
    admin_name = esc(q.from_user.first_name or "админ")
    if status != "wait":
        await context.bot.send_message(admin_id, T.ADMIN_PAY_ALREADY.format(admin=esc(status.split(":", 1)[-1])))
        return
    db.kv(f"pay:{pid}", f"{uid}|{key}|{'ok' if ok else 'no'}:{q.from_user.first_name or 'админ'}")  # сразу: второй не выдаст повторно
    name = T.PRODUCTS[key][0]
    try:
        if ok:
            db.log_ev(int(uid), "paid", key)
            await context.bot.send_message(int(uid), T.PAY_OK_USER.format(name=esc(name), deliver=T.PAY_DELIVER.get(key, T.PAY_DELIVER_DEFAULT)),
                                           parse_mode=HTML, reply_markup=kb_bottom(int(uid)))
        else:
            await context.bot.send_message(int(uid), T.PAY_NO_USER, reply_markup=kb(
                [[(T.BTN_PAY_AGAIN, f"want:{key}")], [(T.BTN_WRITE_ME, f"write:{key}")]]))
    except Exception as e:
        log.warning("pay answer %s: %s", uid, e)
    done = T.ADMIN_PAY_DONE if key in T.PAY_DELIVER else T.ADMIN_PAY_DONE_CONTACT
    note = (done if ok else T.ADMIN_PAY_REJECTED).format(admin=admin_name, name=esc(name))
    for item in (db.kv(f"paymsg:{pid}") or "").split(","):
        if ":" not in item:
            continue
        a, mid = item.split(":")
        try:
            await context.bot.edit_message_reply_markup(int(a), int(mid), reply_markup=None)
        except Exception:
            pass
        try:
            await context.bot.send_message(int(a), note, parse_mode=HTML, reply_to_message_id=int(mid))
        except Exception as e:
            log.warning("pay note %s: %s", a, e)


# ================== приветственный пост в канал ==================

async def post_preview(chat_id, context, uid):
    state(uid, "wp_ready")
    await context.bot.send_message(chat_id, T.CHANNEL_POST, parse_mode=HTML, disable_web_page_preview=True)
    await context.bot.send_message(chat_id, T.POST_PREVIEW.format(channel=T.POST_CHANNEL),
                                   reply_markup=kb([[(T.BTN_POST_GO, "wp_go")], [(T.BTN_NOT_NOW, "wp_no")]]))


async def post_publish(chat_id, context, uid):
    if state(uid) != "wp_ready":
        return  # повторное нажатие ничего не публикует
    state(uid, "")
    ch = T.POST_CHANNEL
    try:
        m = await context.bot.send_message(ch, T.CHANNEL_POST, parse_mode=HTML, disable_web_page_preview=True)
    except Exception as e:
        await context.bot.send_message(chat_id, T.POST_FAIL.format(channel=ch, err=esc(str(e)[:200])))
        return
    try:
        await context.bot.pin_chat_message(ch, m.message_id, disable_notification=True)
        note = T.POST_DONE
    except Exception as e:
        log.warning("pin: %s", e)
        note = T.POST_NOT_PINNED
    await notify_admins(context.bot, note.format(channel=ch))


# ================== «Пересборка» (подарок для женского круга, ?start=pere) ==================

async def pere_subscribed(bot_, uid):
    try:
        m = await bot_.get_chat_member(T.PERE_CHANNEL, uid)
        return m.status in ("member", "administrator", "creator", "restricted")
    except Exception as e:  # бот не может проверить канал: пропускаем, чтобы подарок не сломался
        log.warning("pere sub check: %s", e)
        return True


async def pere_open(chat_id, context, uid):
    db.log_ev(uid, "pere_open")
    state(uid, "")
    if not await pere_subscribed(context.bot, uid):
        url = "https://t.me/" + T.PERE_CHANNEL.lstrip("@")
        await context.bot.send_message(chat_id, T.PERE_GATE, parse_mode=HTML,
                                       reply_markup=kb([[(T.BTN_PERE_SUB, url)], [(T.BTN_PERE_CHECK, "pr:chk")]]))
        return
    await pere_intro(chat_id, context, uid)


async def pere_intro(chat_id, context, uid):
    raw = db.kv(f"pere_q:{uid}") or ""
    q = int(raw) if raw.isdigit() else 0
    if 1 <= q <= 9:  # прервалась: продолжаем с того же вопроса
        await context.bot.send_message(chat_id, T.PERE_RESUME)
        await pere_ask(chat_id, context, uid, q, resume=True)
        return
    if db.kv(f"pere_q:{uid}") == "done":
        await context.bot.send_message(chat_id, T.PERE_DONE_BEFORE, reply_markup=kb(
            [[(T.BTN_PERE_AGAIN, "pr:new")], [(T.BTN_HOME, "home")]]))
        return
    await send(context.bot, chat_id, T.PERE_INTRO, kb([[(T.BTN_PERE_GO, "pr:go")]]), T.PERE_PHOTO)


async def pere_ask(chat_id, context, uid, n, resume=False):
    db.kv(f"pere_q:{uid}", n)
    state(uid, f"pere:{n}")
    await set_app_button(context.bot, chat_id, False)  # на Android кнопка приложения прячет поле для ответа
    head = T.PERE_STEPS[n] + "\n\n" if n in T.PERE_STEPS and not resume else ""
    await context.bot.send_message(chat_id, head + T.PERE_Q_HEAD.format(n=n) + T.PERE_Q[n], parse_mode=HTML)


async def pere_answer(context, msg, uid, st):
    chat_id = msg.chat_id
    if st == "pere:wait":  # ждём «Дальше», а человек пишет: просто показываем следующий шаг
        await pere_ask(chat_id, context, uid, int(db.kv(f"pere_q:{uid}") or 1))
        return
    n = int(st.split(":")[1])
    if msg.text:
        db.kv(f"pere_a:{uid}:{n}", msg.text[:1500])
    elif msg.voice or msg.audio or msg.video_note:
        db.kv(f"pere_a:{uid}:{n}", f"§media:{msg.message_id}")
    else:
        await msg.reply_text(T.PERE_ONLY_ANSWER)
        return
    if n in T.PERE_AFTER:
        db.kv(f"pere_q:{uid}", n + 1)
        state(uid, "pere:wait")
        await context.bot.send_message(chat_id, T.PERE_AFTER[n], reply_markup=kb([[(T.BTN_PERE_NEXT, "pr:next")]]))
    elif n < 9:
        await pere_ask(chat_id, context, uid, n + 1)
    else:
        await pere_letter_done(chat_id, context, uid)


def pere_letter(uid):
    def a(n):
        v = db.kv(f"pere_a:{uid}:{n}") or ""
        return T.PERE_VOICE if v.startswith("§media:") else esc(v)
    return T.PERE_LETTER.format(a3=a(3), a4=a(4), a6=a(6), a7=a(7), a9=a(9))


async def pere_letter_done(chat_id, context, uid):
    state(uid, "")
    db.kv(f"pere_q:{uid}", "done")
    db.log_ev(uid, "pere_done")
    await pere_to_owner(context, uid)
    await set_app_button(context.bot, chat_id, True)
    await context.bot.send_message(chat_id, pere_letter(uid), parse_mode=HTML, reply_markup=kb_bottom(uid))
    await context.bot.send_message(chat_id, T.PERE_LETTER_ASK, parse_mode=HTML,
                                   reply_markup=kb([[(T.BTN_PERE_KEEP, "pr:keep")], [(T.BTN_PERE_SELF, "pr:self")]]))


async def pere_to_owner(context, uid):
    """Женщина прошла «Пересборку»: ответы сразу приходят Елене (первый номер в ADMIN_ID).
    Оба админа могут открыть их позже: «Управление» → «Ответы «Пересборки»»."""
    if not config.ADMIN_IDS:
        return
    try:
        await pere_send_answers(context, config.ADMIN_IDS[0], uid)
    except Exception as e:
        log.warning("pere to owner: %s", e)


def pere_who(uid):
    u = db.user(uid) or {}
    name = esc(u.get("name") or str(uid))
    return f"{name} (@{esc(u['username'])})" if u.get("username") else name


async def pere_send_answers(context, chat_id, uid):
    """Все ответы человека одному админу; под ними «Дать обратную связь». «Ответить» на сообщение тоже работает."""
    lines, media = [], []
    for n in range(1, 10):
        v = db.kv(f"pere_a:{uid}:{n}") or ""
        if not v:
            continue
        if v.startswith("§media:"):
            media.append(int(v.split(":")[1]))
            v = T.OWNER_PERE_VOICE
        else:
            v = esc(v)
        lines.append(f"<b>{n}.</b> {esc(re.sub('<[^>]+>', '', T.PERE_Q[n]).splitlines()[0])}\n{v}")
    if not lines:
        await context.bot.send_message(chat_id, T.PERE_NO_ANSWERS)
        return
    # Длинные ответы делим на несколько сообщений (в одном не больше ~3800 знаков), кнопка под последним
    parts, cur = [], ""
    for ln in lines:
        if cur and len(cur) + len(ln) > 3300:
            parts.append(cur)
            cur = ""
        cur = (cur + "\n\n" + ln) if cur else ln
    parts.append(cur)
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        text_ = T.OWNER_PERE_ANSWERS.format(who=pere_who(uid), answers=part) if last and i == 0 else (
            T.OWNER_PERE_ANSWERS.format(who=pere_who(uid), answers=part) if last else
            (f"🕯 <b>«Пересборка»: ответы от {pere_who(uid)}</b>\n\n" if i == 0 else "") + part)
        m = await context.bot.send_message(chat_id, text_, parse_mode=HTML,
                                           reply_markup=kb([[(T.BTN_PERE_FEEDBACK, f"pf:{uid}")]]) if last else None)
        q_mark(chat_id, m.message_id, uid, pere=True)
    for mid in media:
        try:
            m2 = await context.bot.copy_message(chat_id, uid, mid)
            q_mark(chat_id, m2.message_id, uid, pere=True)
        except Exception as e:
            log.warning("pere voice copy: %s", e)


def pere_people():
    """Кто проходил «Пересборку»: [(uid, статус, время последнего действия)], новые сверху."""
    out = []
    for key in db.kv_keys("pere_q:"):
        v = db.kv(key) or ""
        uid = int(key.split(":")[1])
        if not v or config.is_admin(uid) and not db.kv(f"pere_a:{uid}:1"):
            continue
        with db.conn() as c:
            r = c.execute("SELECT MAX(at) FROM events WHERE user_id=? AND ev LIKE 'pere%'", (uid,)).fetchone()
        out.append((uid, v, r[0] or 0))
    return sorted(out, key=lambda x: -x[2])


async def pere_list(chat_id, context, page=0, edit_msg=None):
    people = pere_people()
    if not people:
        await context.bot.send_message(chat_id, T.PERE_LIST_EMPTY)
        return
    per = 10
    chunk = people[page * per:(page + 1) * per]
    rows = []
    for uid, v, at in chunk:
        u = db.user(uid) or {}
        day = datetime.fromtimestamp(at, config.TZ).strftime("%d.%m") if at else ""
        st = T.PERE_ST_DONE if v == "done" else T.PERE_ST_STEP.format(n=v)
        if db.kv(f"pere_fbreq:{uid}") == "1":
            st = T.PERE_ST_FB
        rows.append([(f"{u.get('name') or uid} · {day} · {st}", f"pv:{uid}")])
    nav = []
    if page > 0:
        nav.append((T.BTN_BACK, f"pa:{page - 1}"))
    if len(people) > (page + 1) * per:
        nav.append((T.BTN_NEXT_PAGE, f"pa:{page + 1}"))
    rows.append(nav)
    if edit_msg:
        try:
            await edit_msg.edit_text(T.PERE_LIST_HEAD, parse_mode=HTML, reply_markup=kb(rows))
            return
        except Exception:
            pass
    await context.bot.send_message(chat_id, T.PERE_LIST_HEAD, parse_mode=HTML, reply_markup=kb(rows))


async def krug_fix(chat_id, context):
    """Заменить пост в женском круге на текущий T.KRUG_POST (подпись под фото)."""
    ch = db.kv("krug_chat")
    if not ch:
        await context.bot.send_message(chat_id, T.KRUG_NONE)
        return
    mid = db.kv("krug_post_id")
    try:
        if not mid:  # пост опубликован до версии 1.19: берём закреплённое сообщение группы
            chat = await context.bot.get_chat(int(ch))
            if not chat.pinned_message:
                raise RuntimeError("в группе нет закреплённого поста")
            mid = chat.pinned_message.message_id
        await context.bot.edit_message_caption(int(ch), int(mid), caption=T.KRUG_POST, parse_mode=HTML)
        db.kv("krug_post_id", mid)
        await context.bot.send_message(chat_id, T.KRUG_FIX_DONE)
    except Exception as e:
        if "not modified" in str(e):
            await context.bot.send_message(chat_id, T.KRUG_FIX_DONE)
        else:
            await context.bot.send_message(chat_id, T.KRUG_FIX_FAIL.format(err=esc(str(e)[:200])))


async def pere_final(chat_id, context):
    await context.bot.send_message(chat_id, T.PERE_FINAL, parse_mode=HTML, reply_markup=kb([
        [(T.BTN_PERE_DIAG, "prod:diag")], [(T.BTN_PERE_PRAKT, "prod:hozyayka")], [(T.BTN_PERE_SOPROV, "prod:soprov")],
        [(T.BTN_PERE_WRITE, "write:pere")], [(T.BTN_PERE_FB_REQ, "pr:fb")], [(T.BTN_HOME, "home")]]))


async def pere_callback(q, context, uid, chat_id, data):
    if data == "pr:chk":
        if await pere_subscribed(context.bot, uid):
            db.log_ev(uid, "pere_sub")
            await pere_intro(chat_id, context, uid)
        else:
            await context.bot.send_message(chat_id, T.PERE_NOT_YET)
    elif data == "pr:go":
        if db.kv(f"pere_q:{uid}"):  # старая кнопка: уже прошла или в процессе, не сбрасываем
            await pere_intro(chat_id, context, uid)
            return
        db.log_ev(uid, "pere_start")
        await pere_ask(chat_id, context, uid, 1)
    elif data == "pr:new":
        for n in range(1, 10):
            db.kv(f"pere_a:{uid}:{n}", "")
        db.kv(f"pere_q:{uid}", "")
        db.kv(f"pere_fbreq:{uid}", "")
        await pere_intro(chat_id, context, uid)
    elif data == "pr:next":
        raw = db.kv(f"pere_q:{uid}") or ""
        n = int(raw) if raw.isdigit() else 0
        if 1 <= n <= 9 and state(uid) == "pere:wait":
            await pere_ask(chat_id, context, uid, n)
    elif data in ("pr:keep", "pr:self"):
        if data == "pr:keep" and db.kv(f"pere_mail:{uid}") != "1":
            db.kv(f"pere_mail:{uid}", "1")
            db.log_ev(uid, "pere_mail")
        try:
            await q.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        await pere_final(chat_id, context)
    elif data == "pr:fb":  # женщина просит обратную связь: сразу обоим админам ответы и кнопка
        if db.kv(f"pere_fbreq:{uid}") == "1":
            await context.bot.send_message(chat_id, T.PERE_FB_REQ_AGAIN)
            return
        db.kv(f"pere_fbreq:{uid}", "1")
        db.log_ev(uid, "pere_fb_req")
        await context.bot.send_message(chat_id, T.PERE_FB_REQ_OK)
        for a in config.ADMIN_IDS:
            try:
                await context.bot.send_message(a, T.OWNER_PERE_FB_REQ.format(who=pere_who(uid)), parse_mode=HTML)
                await pere_send_answers(context, a, uid)
            except Exception as e:
                log.warning("pere fb request %s: %s", a, e)
    elif data == "pr:yes":
        await context.bot.send_message(chat_id, T.PERE_YES, reply_markup=kb([[(T.BTN_PERE_WRITE, "write:pere")]]))
    elif data == "pr:no":
        await context.bot.send_message(chat_id, T.PERE_NO, reply_markup=kb(
            [[(T.BTN_PERE_DIAG, "prod:diag")], [(T.BTN_PERE_WRITE, "write:pere")]]))


async def pere_spring_job(context):
    """1 марта 2027: возвращаем письма тем, кто нажал «Да, пришлите мне весной». Флажок ставим ДО отправки."""
    y, mo, d, h = T.PERE_RETURN
    if datetime.now(config.TZ) < datetime(y, mo, d, h, tzinfo=config.TZ):
        return
    ok = fail = 0
    for key in db.kv_keys("pere_mail:"):
        if db.kv(key) != "1":
            continue
        uid = int(key.split(":")[1])
        db.kv(key, "sent")
        try:
            await context.bot.send_message(uid, T.PERE_SPRING)
            await context.bot.send_message(uid, pere_letter(uid), parse_mode=HTML)
            for n in (3, 4, 6, 7, 9):
                v = db.kv(f"pere_a:{uid}:{n}") or ""
                if v.startswith("§media:"):
                    await context.bot.copy_message(uid, uid, int(v.split(":")[1]))
            await context.bot.send_message(uid, T.PERE_SPRING_ASK, reply_markup=kb(
                [[(T.BTN_PERE_YES, "pr:yes")], [(T.BTN_PERE_NO, "pr:no")]]))
            ok += 1
        except Exception as e:
            log.warning("pere spring %s: %s", uid, e)
            fail += 1
        await asyncio.sleep(0.1)
    if ok or fail:
        await notify_admins(context.bot, T.ADMIN_PERE_SPRING.format(ok=ok, fail=fail))


# ================== женский круг: группа для поста ==================

async def on_my_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Бота сделали администратором в группе или канале: говорим админам."""
    m = update.my_chat_member
    if not m:
        return
    if m.chat.type == "private":  # человек заблокировал бота или снова запустил его
        if m.new_chat_member.status == "kicked":
            db.set_blocked(m.chat.id)
        elif m.new_chat_member.status == "member":
            db.set_unblocked(m.chat.id)
        return
    if m.new_chat_member.status == "administrator" and m.old_chat_member.status != "administrator":
        await notify_admins(context.bot, T.BOT_ADDED.format(title=esc(m.chat.title or "")))


async def krug_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/krug в группе: запоминаем её как женский круг (только от админов бота)."""
    chat, u = update.effective_chat, update.effective_user
    if not u or not config.is_admin(u.id) or chat.type == "private":
        return
    db.kv("krug_chat", chat.id)
    db.kv("krug_title", chat.title or "")
    try:
        await update.effective_message.delete()  # чтобы команда не смущала участниц
    except Exception:
        pass
    await notify_admins(context.bot, T.KRUG_SAVED.format(title=esc(chat.title or "")))


async def krug_preview(chat_id, context, uid):
    if not db.kv("krug_chat"):
        await context.bot.send_message(chat_id, T.KRUG_NONE)
        return
    state(uid, "kp_ready")
    await send(context.bot, chat_id, T.KRUG_POST, None, T.PERE_PHOTO)
    await context.bot.send_message(chat_id, T.KRUG_PREVIEW.format(title=esc(db.kv("krug_title") or "")), parse_mode=HTML,
                                   reply_markup=kb([[(T.BTN_POST_GO, "kp_go")], [(T.BTN_NOT_NOW, "wp_no")]]))


async def krug_publish(chat_id, context, uid):
    if state(uid) != "kp_ready":
        return  # повторное нажатие ничего не публикует
    state(uid, "")
    ch, title = int(db.kv("krug_chat")), esc(db.kv("krug_title") or "")
    try:
        with open(media_path(T.PERE_PHOTO), "rb") as f:
            m = await context.bot.send_photo(ch, f, caption=T.KRUG_POST, parse_mode=HTML)
        db.kv("krug_post_id", m.message_id)
    except Exception as e:
        await context.bot.send_message(chat_id, T.POST_FAIL.format(channel=title, err=esc(str(e)[:200])))
        return
    try:
        await context.bot.pin_chat_message(ch, m.message_id, disable_notification=True)
        note = T.POST_DONE
    except Exception as e:
        log.warning("krug pin: %s", e)
        note = T.POST_NOT_PINNED
    await notify_admins(context.bot, note.format(channel=f"«{title}»"))


async def krug_move_preview(chat_id, context, uid):
    """Пост о переезде энергонастроек в канал: сначала превью админу."""
    if not db.kv("krug_chat"):
        await context.bot.send_message(chat_id, T.KRUG_NONE)
        return
    state(uid, "km_ready")
    await context.bot.send_message(chat_id, T.KRUG_MOVE_POST)
    await context.bot.send_message(chat_id, T.KRUG_MOVE_PREVIEW.format(title=esc(db.kv("krug_title") or "")), parse_mode=HTML,
                                   reply_markup=kb([[(T.BTN_POST_GO, "km_go")], [(T.BTN_NOT_NOW, "wp_no")]]))


async def krug_move_publish(chat_id, context, uid):
    if state(uid) != "km_ready":
        return  # повторное нажатие ничего не публикует
    state(uid, "")
    ch, title = int(db.kv("krug_chat")), esc(db.kv("krug_title") or "")
    try:
        m = await context.bot.send_message(ch, T.KRUG_MOVE_POST)
        db.kv("krug_move_id", m.message_id)
    except Exception as e:
        await context.bot.send_message(chat_id, T.POST_FAIL.format(channel=title, err=esc(str(e)[:200])))
        return
    try:
        await context.bot.pin_chat_message(ch, m.message_id, disable_notification=False)  # закрепить и уведомить всех
        note = T.KRUG_MOVE_DONE
    except Exception as e:
        log.warning("krug move pin: %s", e)
        note = T.KRUG_MOVE_NOT_PINNED
    await notify_admins(context.bot, note.format(title=title))


# ================== рассылка ==================

async def broadcast(context, chat_id, uid):
    src = db.kv(f"bc_src:{uid}") or ""
    if state(uid) != "bc_ready" or ":" not in src:
        await context.bot.send_message(chat_id, T.BC_CANCELLED)
        return
    state(uid, "")
    db.kv(f"bc_src:{uid}", "")  # сразу: повторное нажатие ничего не разошлёт
    from_chat, mid = src.split(":")
    ok = fail = 0
    for target in db.active_ids():
        if config.is_admin(target):
            continue
        try:
            await context.bot.copy_message(target, int(from_chat), int(mid))
            ok += 1
        except Forbidden:
            db.set_blocked(target)
            fail += 1
        except Exception as e:
            log.warning("broadcast %s: %s", target, e)
            fail += 1
        await asyncio.sleep(0.06)
    await context.bot.send_message(chat_id, T.BC_DONE.format(ok=ok, fail=fail), reply_markup=kb_bottom(uid))


# ================== отчёт админам в 7:00 по Киеву ==================

def report_text(day=None):
    """Отчёт за вчерашние сутки (по часовому поясу из config.TZ): кто заходил, новые и откуда, что делали. Плюс строки продаж, если есть launch."""
    today = (day or datetime.now(config.TZ)).replace(hour=0, minute=0, second=0, microsecond=0)
    a = int((today - timedelta(days=1)).timestamp())
    b = a + 86400
    with db.conn() as c:
        new = [dict(r) for r in c.execute("SELECT src FROM users WHERE joined>=? AND joined<?", (a, b)).fetchall()]
        evs = [dict(r) for r in c.execute("SELECT user_id, ev, extra FROM events WHERE at>=? AND at<?", (a, b)).fetchall()]
    admins = set(config.ADMIN_IDS)
    evs = [e for e in evs if e["user_id"] not in admins and e["user_id"]]
    src = Counter((r["src"] if r["src"] not in ("", "direct") else "напрямую") for r in new)
    acts = {}
    for e in evs:
        name = T.EV_NAMES.get(e["ev"], e["ev"])
        if e["ev"] == "product" and e["extra"] in T.PRODUCTS:
            name = f"{T.EV_NAMES['product']} «{T.PRODUCTS[e['extra']][0]}»"
        acts.setdefault(name, set()).add(e["user_id"])
    top = sorted(acts.items(), key=lambda x: -len(x[1]))[:10]
    text = T.REPORT.format(
        date=(today - timedelta(days=1)).strftime("%d.%m"), active=len({e["user_id"] for e in evs}), new=len(new),
        questions=sum(1 for e in evs if e["ev"] == "question"),
        sources="\n".join(f"• {esc(k)}: {v}" for k, v in src.most_common(8)) or T.REPORT_NONE,
        acts="\n".join(f"• {esc(k)}: {len(v)}" for k, v in top) or T.REPORT_NONE)
    if launch:
        text += "\n\n" + launch.report_lines(a, b)
    return text


async def report_job(context):
    now = datetime.now(config.TZ)
    if now.hour < T.REPORT_HOUR or not config.ADMIN_IDS:
        return
    day = now.strftime("%Y-%m-%d")
    if db.kv("report_day") == day:
        return
    db.kv("report_day", day)  # ДО отправки: после перезапуска второго отчёта не будет
    await notify_admins(context.bot, report_text(now))


# ================== команды админов, статистика, копии базы ==================

def lang_of(uid):
    return "uk" if uid in config.UK_ADMINS else "ru"


def cmd_visible(name, uid):
    """Команда есть в меню этого админа? /sekretar только у Елены."""
    return name in ADMIN_HANDLERS and (name != "sekretar" or secretary.allowed(uid))


def admin_list_text(uid):
    lang = lang_of(uid)
    i = 1 if lang == "uk" else 3
    lines = [f"/{c[0]} {c[i]}\n<i>{c[i + 1]}</i>" for c in T.ADMIN_COMMANDS if cmd_visible(c[0], uid)]
    return T.ADMIN_LIST_HEAD[lang] + "\n\n".join(lines) + "\n" + T.ADMIN_LIST_CLIENT[lang]


async def set_commands(bot_):
    """Меню команд: людям 3 команды, админам ещё все служебные (из T.ADMIN_COMMANDS) и кнопка «Меню» у поля ввода."""
    client = [BotCommand(c, d) for c, d in T.CLIENT_COMMANDS]
    await bot_.set_my_commands(client)
    for a in config.ADMIN_IDS:
        i = 1 if lang_of(a) == "uk" else 3
        cmds = [BotCommand(c[0], c[i]) for c in T.ADMIN_COMMANDS if cmd_visible(c[0], a)]
        try:
            await bot_.set_my_commands(cmds + client, scope=BotCommandScopeChat(a))
            await bot_.set_chat_menu_button(chat_id=a, menu_button=MenuButtonCommands())
        except Exception as e:
            log.warning("admin commands %s: %s", a, e)


async def refresh_pinned(bot_):
    """После обновления бота закреплённый список /admin у админов обновляется сам."""
    for a in config.ADMIN_IDS:
        mid = db.kv(f"admin_pin:{a}")
        if mid:
            try:
                await bot_.edit_message_text(admin_list_text(a), chat_id=a, message_id=int(mid), parse_mode=HTML)
            except Exception as e:
                log.info("pinned list %s: %s", a, e)  # «не изменилось» или сообщение удалено


async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    m = await update.message.reply_text(admin_list_text(uid), parse_mode=HTML)
    old = db.kv(f"admin_pin:{uid}")
    if old:
        try:
            await context.bot.unpin_chat_message(uid, message_id=int(old))
        except Exception:
            pass
    try:
        await context.bot.pin_chat_message(uid, m.message_id, disable_notification=True)
        db.kv(f"admin_pin:{uid}", m.message_id)
    except Exception as e:
        log.warning("pin: %s", e)


def db_on_disk():
    """База лежит на диске Railway (Volume)? Локально (не на Railway) считаем, что всё в порядке."""
    if not os.environ.get("RAILWAY_ENVIRONMENT") and not os.environ.get("RAILWAY_PROJECT_ID"):
        return True
    d = os.path.dirname(os.path.abspath(config.DB_PATH))
    while d not in ("/", ""):
        if os.path.ismount(d):
            return True
        d = os.path.dirname(d)
    return False


def src_name(s):
    return T.SRC_NAMES.get(s, s)


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    st = db.full_stats()
    sources = "\n".join(f"• {esc(src_name(s))}: {n}" for s, n in st["src"]) or T.REPORT_NONE
    last = []
    for r in st["last"]:
        nick = f" @{esc(r['username'])}" if r["username"] else ""
        when = datetime.fromtimestamp(r["joined"] or 0, config.TZ).strftime("%d.%m %H:%M")
        last.append(f"• {esc(r['name'])}{nick}, {esc(src_name(r['src'] or 'direct'))}, {when}")
    text = T.STATS.format(total=st["total"], day=st["day"], week=st["week"], blocked=st["blocked"],
                          sources=sources, last="\n".join(last) or T.REPORT_NONE, bot=context.bot.username,
                          disk=T.STATS_DISK_OK if db_on_disk() else T.STATS_DISK_BAD)
    await update.message.reply_text(text, parse_mode=HTML, disable_web_page_preview=True)


async def send_backup(bot_, chat_id, caption_tpl=None):
    now = datetime.now(config.TZ)
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, f"kopiia_{now:%Y-%m-%d_%H%M}.db")
        n = db.backup_to(path)
        with open(path, "rb") as f:
            await bot_.send_document(chat_id, f, caption=(caption_tpl or T.BACKUP_CAPTION).format(date=f"{now:%d.%m.%Y}", n=n))


async def cmd_kopiia(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_backup(context.bot, update.effective_chat.id)


async def backup_job(context):
    """Копия базы каждый день в 03:00 по Киеву, только администратору (config.BACKUP_ID)."""
    now = datetime.now(config.TZ)
    if now.hour < 3 or not config.BACKUP_ID:
        return
    day = now.strftime("%Y-%m-%d")
    if db.kv("backup_day") == day:
        return
    db.kv("backup_day", day)  # ДО отправки: после перезапуска второй копии не будет
    try:
        await send_backup(context.bot, config.BACKUP_ID)
    except Exception as e:
        log.warning("backup: %s", e)


async def cmd_vidnovyty(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Файл копии с подписью /vidnovyty (или «Ответить» /vidnovyty на сообщение с файлом): сначала спрашиваем."""
    msg = update.message
    uid = update.effective_user.id
    doc = msg.document or (msg.reply_to_message.document if msg.reply_to_message else None)
    if not doc:
        await msg.reply_text(T.RESTORE_NEED_FILE)
        return
    path = os.path.join(os.path.dirname(os.path.abspath(config.DB_PATH)), f"restore_{uid}.db")
    f = await context.bot.get_file(doc.file_id)
    await f.download_to_drive(path)
    n = db.count_users_in(path)
    if n is None:
        os.remove(path)
        await msg.reply_text(T.RESTORE_BAD)
        return
    now_n = db.full_stats()["total"]
    await msg.reply_text(T.RESTORE_ASK.format(n=n, now=now_n), parse_mode=HTML,
                         reply_markup=kb([[(T.BTN_YES, "rs:yes"), (T.BTN_NO, "rs:no")]]))


async def restore_callback(q, context, uid, data):
    path = os.path.join(os.path.dirname(os.path.abspath(config.DB_PATH)), f"restore_{uid}.db")
    try:
        await q.edit_message_reply_markup(None)
    except Exception:
        pass
    if not os.path.exists(path):
        await context.bot.send_message(uid, T.RESTORE_EXPIRED)
        return
    if data == "rs:no":
        os.remove(path)
        await context.bot.send_message(uid, T.RESTORE_NO)
        return
    try:
        await send_backup(context.bot, uid, T.BACKUP_BEFORE)  # на всякий случай: текущая база до замены
        db.restore_from(path)
        os.remove(path)
        n = db.full_stats()["total"]
        await context.bot.send_message(uid, T.RESTORE_DONE.format(n=n))
        log.info("база восстановлена админом %s", uid)
    except Exception as e:
        await context.bot.send_message(uid, T.RESTORE_FAIL.format(err=esc(str(e)[:200])), parse_mode=HTML)


async def cmd_napisat(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    db.touch_user(u.id, u.full_name, u.username or "")
    if not await gate_ok(context.bot, update.effective_chat.id, u.id):
        return
    db.log_ev(u.id, "napisat")
    await ask_start(update.effective_chat.id, context, u.id)


async def cmd_sekretar(update: Update, context: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not secretary.allowed(uid):
        return
    await secretary.show_main(context.bot, update.effective_chat.id, uid)


# Служебные команды: имя из T.ADMIN_COMMANDS → функция. Работают только у админов.
ADMIN_HANDLERS = {"admin": cmd_admin, "stats": cmd_stats, "kopiia": cmd_kopiia, "vidnovyty": cmd_vidnovyty,
                  "sekretar": cmd_sekretar, "myid": myid}


# ================== ошибки, запуск ==================

async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.exception("error", exc_info=context.error)
    try:
        if isinstance(update, Update) and update.effective_chat and update.effective_chat.type == "private":
            await context.bot.send_message(update.effective_chat.id, T.ERROR_USER)
    except Exception:
        pass
    await notify_admins(context.bot, T.ADMIN_ERROR.format(err=esc(str(context.error)[:300])))


async def post_init(app: Application):
    db.init()
    if launch:
        launch.setup()
    # Кнопка приложения слева от поля ввода (для всех людей)
    if config.WEBAPP_URL:
        try:
            await app.bot.set_chat_menu_button(menu_button=MenuButtonWebApp(T.BTN_APP, WebAppInfo(config.WEBAPP_URL)))
        except Exception as e:
            log.warning("webapp menu button: %s", e)
    try:
        await booking.start_server(app)  # календарь записи (адрес из Railway → Generate Domain)
    except Exception as e:
        log.warning("booking server: %s", e)
    await set_commands(app.bot)  # после кнопки приложения: у админов на этом месте «Меню» с командами
    if not db_on_disk():
        await notify_admins(app.bot, T.DISK_WARN)
    # «Бот обновлён»: один раз на каждую новую версию из texts.VERSION
    if db.kv("version") != T.VERSION:
        db.kv("version", T.VERSION)
        await notify_admins(app.bot, T.ADMIN_UPDATED.format(version=T.VERSION, notes="\n".join(f"• {n}" for n in T.NOTES)))
        await refresh_pinned(app.bot)


def main():
    if not config.BOT_TOKEN:
        raise SystemExit("Нет BOT_TOKEN. Добавьте его в Railway → Variables.")
    app = ApplicationBuilder().token(config.BOT_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("menu", menu_cmd))
    app.add_handler(CommandHandler("napisat", cmd_napisat, filters=filters.ChatType.PRIVATE))
    admins = filters.ChatType.PRIVATE & filters.User(user_id=config.ADMIN_IDS)
    for name, fn in ADMIN_HANDLERS.items():
        app.add_handler(CommandHandler(name, fn, filters=admins))
    # файл копии с подписью /vidnovyty (подпись к файлу не считается командой, поэтому отдельно)
    app.add_handler(MessageHandler(admins & filters.Document.ALL & filters.CaptionRegex(r"^/vidnovyty"), cmd_vidnovyty))
    app.add_handler(CommandHandler("myid", myid))  # /myid работает у всех: так новый админ узнаёт свой номер
    app.add_handler(CommandHandler("krug", krug_cmd, filters=filters.ChatType.GROUPS))
    app.add_handler(ChatMemberHandler(on_my_member, ChatMemberHandler.MY_CHAT_MEMBER))
    app.add_handler(CallbackQueryHandler(on_callback))
    if launch:
        launch.add_handlers(app)  # /grupa и задачи продаж по расписанию
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & ~filters.COMMAND, on_message))
    app.job_queue.run_repeating(report_job, interval=600, first=60)  # отчёт в 7:00 (T.REPORT_HOUR), один раз в день
    app.job_queue.run_repeating(backup_job, interval=300, first=90)  # копия базы в 03:00 по Киеву администратору
    app.job_queue.run_repeating(pere_spring_job, interval=600, first=120)  # письма «Пересборки» 1 марта 2027
    app.job_queue.run_repeating(booking.book_job, interval=60, first=50)  # напоминания людям: за сутки и за 30 минут
    app.job_queue.run_repeating(secretary.sec_job, interval=60, first=45)  # секретарь: утро, напоминания, вечер
    app.add_error_handler(on_error)
    log.info("Бот запускается")
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)


if __name__ == "__main__":
    main()
