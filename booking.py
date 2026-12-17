"""Запись к Елене через календарь (Mini App).
Елена открывает «окна» в секретаре (🪟 Окна для записи), люди выбирают время в календаре docs/zapis.html.
Календарь и данные отдаёт сам бот: маленький веб-сервер (aiohttp) на Railway, адрес из «Generate Domain».
Окна и записи хранятся в таблице slots (создаётся в db.init), поэтому ничего сливать не нужно: всё видно сразу.
После записи: человеку подтверждение и Zoom, напоминания за сутки и за 30 минут; Елене запись в секретарь."""
import hashlib
import hmac
import html
import json
import logging
import os
import time
from datetime import datetime, timedelta
from urllib.parse import parse_qsl

from aiohttp import web
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from telegram.constants import ParseMode

import config
import db
import secretary as S
import texts as T

log = logging.getLogger("booking")
HTML = ParseMode.HTML
HERE = os.path.dirname(os.path.abspath(__file__))
MIN_LEAD = 60 * 60          # записаться можно не позже чем за час до начала
DAYS_AHEAD = 60             # окна дальше 60 дней в календаре не показываем
MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября", "декабря"]
WD_FULL = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]


def url(service="", move=0):
    """Адрес календаря для кнопки web_app. Пусто, если в Railway ещё не сделан домен."""
    if not config.PUBLIC_URL:
        return ""
    u = f"{config.PUBLIC_URL}/zapis?v={T.VERSION}"
    if service in T.BOOK_SERVICES:
        u += f"&s={service}"
    if move:
        u += f"&move={move}"
    return u


def owner():
    """Чей секретарь получает записи людей: первый номер в SECRETARY_ID (Елена)."""
    return config.SECRETARY_IDS[0] if config.SECRETARY_IDS else (config.ADMIN_IDS[0] if config.ADMIN_IDS else 0)


def esc(s):
    return html.escape(str(s or ""))


def kb(rows):
    out = []
    for r in rows:
        line = []
        for t, d in r:
            if d.startswith("web:"):
                line.append(InlineKeyboardButton(t, web_app=WebAppInfo(d[4:])))
            elif d.startswith("http"):
                line.append(InlineKeyboardButton(t, url=d))
            else:
                line.append(InlineKeyboardButton(t, callback_data=d))
        if line:
            out.append(line)
    return InlineKeyboardMarkup(out)


def book_button(service="", move=0, label=None):
    """Кнопка «📅 Записаться»: открывает календарь, а если домена ещё нет, пишет, что запись скоро откроется."""
    u = url(service, move)
    return (label or T.BTN_BOOK, f"web:{u}" if u else "zpoff")


# ================== база ==================

def ts_of(s):
    d = S.sd(s["day"])
    return int(datetime(d.year, d.month, d.day, s["start"] // 60, s["start"] % 60, tzinfo=config.TZ).timestamp())


def date_text(s, weekday=True):
    d = S.sd(s["day"])
    t = f"{d.day} {MONTHS_GEN[d.month - 1]}"
    return f"{WD_FULL[d.weekday()]}, {t}" if weekday else t


def time_text(s):
    return f"{S.hm(s['start'])}–{S.hm(s['start'] + s['dur'])}"


def zoom_link(s=None):
    return (s or {}).get("zoom") or db.kv("book_zoom") or ""


def zoom_line(s):
    z = zoom_link(s)
    return T.BK_ZOOM_LINE.format(link=esc(z)) if z else T.BK_ZOOM_LATER


def service_title(key):
    return T.BOOK_SERVICES.get(key, (key or T.BK_SERVICE_NONE,))[0]


def add_slot(day, start, dur):
    with db.conn() as c:
        return c.execute("INSERT INTO slots (day, start, dur, status, created, r24, r30) VALUES (?,?,?,'free',?,0,0)",
                         (day, start, dur, int(time.time()))).lastrowid


def get(sid):
    with db.conn() as c:
        r = c.execute("SELECT * FROM slots WHERE id=?", (sid,)).fetchone()
    return dict(r) if r else None


def upd(sid, **f):
    sets = ", ".join(f"{k}=?" for k in f)
    with db.conn() as c:
        c.execute(f"UPDATE slots SET {sets} WHERE id=?", (*f.values(), sid))


def delete(sid):
    with db.conn() as c:
        c.execute("DELETE FROM slots WHERE id=?", (sid,))


def upcoming(status=None, day=None):
    """Окна с сегодняшнего дня (или одного дня), по порядку."""
    q, a = "SELECT * FROM slots WHERE day>=?", [S.ds(S.today())]
    if day:
        q, a = "SELECT * FROM slots WHERE day=?", [day]
    if status:
        q += " AND status=?"
        a.append(status)
    with db.conn() as c:
        rows = [dict(r) for r in c.execute(q + " ORDER BY day, start", a).fetchall()]
    return rows


def free_for_people():
    now = time.time()
    return [s for s in upcoming("free") if ts_of(s) - now >= MIN_LEAD and ts_of(s) - now <= DAYS_AHEAD * 86400]


def active_of(uid):
    now = time.time()
    return [s for s in upcoming("booked") if s["uid"] == uid and ts_of(s) > now]


def release(s):
    """Окно снова свободно, запись в секретаре удаляется."""
    if s.get("item_id"):
        S.del_item(owner(), s["item_id"])
    upd(s["id"], status="free", uid=None, name=None, username=None, service=None, item_id=None, zoom=None, r24=0, r30=0,
        booked_at=None)


def who_text(s):
    nick = f" (@{esc(s['username'])})" if s.get("username") else ""
    return f"{esc(s.get('name') or '')}{nick}"


# ================== запись ==================

def book(uid, name, username, sid, service, move_from=0):
    """Возвращает (код, окно). Код: ok, taken, has, gone, late."""
    s = get(sid)
    if not s or s["status"] != "free":
        return ("taken" if s else "gone"), None
    left = ts_of(s) - time.time()
    if left < MIN_LEAD:
        return "late", None
    old = get(move_from) if move_from else None
    if old and (old["uid"] != uid or old["status"] != "booked"):
        old = None
    if not old and active_of(uid):
        return "has", active_of(uid)[0]
    with db.conn() as c:
        n = c.execute("UPDATE slots SET status='booked', uid=?, name=?, username=?, service=?, booked_at=?, r24=?, r30=0 "
                      "WHERE id=? AND status='free'",
                      (uid, name, username, service, int(time.time()), 1 if left < 25 * 3600 else 0, sid)).rowcount
    if not n:
        return "taken", None
    s = get(sid)
    nick = f" @{username}" if username else ""
    iid = S.add_item(owner(), s["day"], s["start"], s["dur"], f"{service_title(service)}: {name}{nick}")
    upd(sid, item_id=iid)
    if old:
        release(old)
    return "ok", get(sid)


def person_rows(s):
    return [[(T.BK_B_MOVE, f"bk:mv:{s['id']}"), (T.BK_B_CANCEL, f"bk:cx:{s['id']}")]]


async def after_booking(bot, s, old=None):
    """Сообщения после записи: человеку подтверждение, Елене и администратору новость."""
    info = dict(service=esc(service_title(s["service"])), date=date_text(s), time=S.hm(s["start"]),
                dur=T.SEC_DURS.get(s["dur"], f"{s['dur']} мин"), zoom=zoom_line(s))
    try:
        await bot.send_message(s["uid"], T.BK_CONFIRM.format(**info), parse_mode=HTML, disable_web_page_preview=True,
                               reply_markup=kb(person_rows(s)))
    except Exception as e:
        log.warning("booking confirm %s: %s", s["uid"], e)
    db.log_ev(s["uid"], "book_moved" if old else "booked", s["service"] or "")
    if old:
        text = T.BK_OWNER_MOVED.format(who=who_text(s), uid=s["uid"], service=info["service"],
                                       old=f"{date_text(old, False)}, {S.hm(old['start'])}",
                                       new=f"{date_text(s, False)}, {time_text(s)}")
    else:
        text = T.BK_OWNER_NEW.format(who=who_text(s), uid=s["uid"], service=info["service"], date=date_text(s),
                                     time=time_text(s))
    for a in sorted(set(config.ADMIN_IDS) | set(config.SECRETARY_IDS)):
        rows = []
        if a in config.SECRETARY_IDS:
            if not zoom_link(s):
                rows.append([(T.SEC_B_ZOOM_ONE, f"sc:oz:{s['id']}")])
            rows.append([(T.SEC_B_OPEN, f"sc:oi:{s['id']}")])
        try:
            m = await bot.send_message(a, text, parse_mode=HTML, reply_markup=kb(rows) if rows else None)
            db.kv(f"q:{a}:{m.message_id}", s["uid"])  # «Ответить» на этом сообщении = написать человеку
        except Exception as e:
            log.warning("booking notify %s: %s", a, e)


async def notify_staff(bot, text):
    for a in sorted(set(config.ADMIN_IDS) | set(config.SECRETARY_IDS)):
        try:
            await bot.send_message(a, text, parse_mode=HTML)
        except Exception as e:
            log.warning("booking notify %s: %s", a, e)


# ================== кнопки человека (bk:...) ==================

async def send_invite(bot, chat_id, uid, service=""):
    db.log_ev(uid, "book_open", service)
    mine = active_of(uid)
    if mine:
        s = mine[0]
        await bot.send_message(chat_id, T.BK_YOU_HAVE.format(service=esc(service_title(s["service"])), date=date_text(s),
                                                              time=S.hm(s["start"]), zoom=zoom_line(s)),
                               parse_mode=HTML, disable_web_page_preview=True, reply_markup=kb(person_rows(s)))
        return
    if not url():
        await bot.send_message(chat_id, T.BK_OFF, parse_mode=HTML, reply_markup=kb([[(T.BTN_WRITE_ME, f"write:{service or 'zapis'}")]]))
        return
    await bot.send_message(chat_id, T.BK_INVITE, parse_mode=HTML, reply_markup=kb([[book_button(service)]]))


async def person_callback(q, context, uid, chat_id, data):
    bot = context.bot
    p = data.split(":")
    cmd = p[1]
    try:
        sid = int(p[2]) if len(p) > 2 else 0
    except ValueError:
        return
    s = get(sid) if sid else None
    mine = s and s["status"] == "booked" and s["uid"] == uid and ts_of(s) > time.time()
    if cmd in ("cx", "cy", "mv") and not mine:
        await bot.send_message(chat_id, T.BK_NOT_ACTIVE, reply_markup=kb([[book_button()]]))
        return
    if cmd == "cx":
        await bot.send_message(chat_id, T.BK_CANCEL_ASK.format(date=date_text(s), time=S.hm(s["start"])), parse_mode=HTML,
                               reply_markup=kb([[(T.BK_B_CANCEL_YES, f"bk:cy:{sid}"), (T.BK_B_CANCEL_NO, "bk:keep")]]))
    elif cmd == "cy":
        old = dict(s)
        release(s)
        db.log_ev(uid, "book_cancel", old["service"] or "")
        try:
            await q.edit_message_reply_markup(None)
        except Exception:
            pass
        await bot.send_message(chat_id, T.BK_CANCELLED, parse_mode=HTML, reply_markup=kb([[book_button(label=T.BK_B_PICK)]]))
        await notify_staff(bot, T.BK_OWNER_CANCELLED.format(who=who_text(old), uid=uid, service=esc(service_title(old["service"])),
                                                           date=date_text(old), time=time_text(old)))
    elif cmd == "mv":
        if not url():
            await bot.send_message(chat_id, T.BK_OFF, parse_mode=HTML)
            return
        await bot.send_message(chat_id, T.BK_MOVE_INVITE.format(date=date_text(s), time=S.hm(s["start"])), parse_mode=HTML,
                               reply_markup=kb([[book_button(s["service"] or "", move=sid, label=T.BK_B_PICK)]]))
    elif cmd == "keep":
        await bot.send_message(chat_id, T.BK_KEPT)


# ================== окна в секретаре Елены (sc:o...) ==================

def slot_line(s):
    if s["status"] == "booked":
        return f"👤 {S.day_label(S.sd(s['day']))}, {time_text(s)} — {who_text(s)}"
    return f"🪟 {S.day_label(S.sd(s['day']))}, {time_text(s)} — {T.SEC_WIN_FREE}"


def slot_btn(s):
    d = S.sd(s["day"])
    who = (s.get("name") or "")[:16] if s["status"] == "booked" else T.SEC_WIN_FREE
    return f"{'👤' if s['status'] == 'booked' else '🪟'} {S.WD[d.weekday()]} {d:%d.%m} {S.hm(s['start'])} · {who}"


async def show_windows(bot, chat_id, uid, q=None):
    sl = [s for s in upcoming() if ts_of(s) + s["dur"] * 60 > time.time()]
    body = "\n".join(slot_line(s) for s in sl[:40]) or T.SEC_WIN_NONE
    z = db.kv("book_zoom")
    text = T.SEC_WIN_HEAD.format(list=body, zoom=esc(z) if z else T.SEC_ZOOM_NONE_SHORT, bot=T.BOT_USERNAME)
    if not url():
        text += "\n\n" + T.SEC_WIN_NO_DOMAIN
    rows = [[(slot_btn(s), f"sc:oi:{s['id']}")] for s in sl[:40]]
    rows += [[(T.SEC_B_WIN_ADD, "sc:oa")], [(T.SEC_B_ZOOM, "sc:zl")], S.nav("sc:m")]
    await S.show(bot, chat_id, text, S.kb(rows), q)


async def show_window(bot, chat_id, uid, sid, q=None):
    s = get(sid)
    if not s:
        await S.show(bot, chat_id, S.T.SEC_GONE, S.kb([[(T.BTN_BACK, "sc:o")]]), q)
        return
    if s["status"] == "booked":
        z = zoom_link(s)
        text = T.SEC_WIN_BOOKED.format(day=S.day_label(S.sd(s["day"])), time=time_text(s), who=who_text(s), uid=s["uid"],
                                       service=esc(service_title(s["service"])), zoom=esc(z) if z else T.SEC_ZOOM_NONE_SHORT)
        rows = [[(T.SEC_B_ZOOM_ONE, f"sc:oz:{sid}")], [(T.SEC_B_WIN_CANCEL, f"sc:oc:{sid}")]]
    else:
        text = T.SEC_WIN_FREE_ITEM.format(day=S.day_label(S.sd(s["day"])), time=time_text(s))
        rows = [[(T.SEC_B_WIN_CLOSE, f"sc:od:{sid}")]]
    rows.append([(T.BTN_BACK, "sc:o"), (T.SEC_B_SEC, "sc:m")])
    await S.show(bot, chat_id, text, S.kb(rows), q)


def overlap_text(s):
    """Окно пересекается со встречами Елены или другими окнами?"""
    a, b = s["start"], s["start"] + s["dur"]
    meets, _ = S.items(owner(), s["day"])
    over = [f"{S.hm(m['start'])} {esc(m['text'])}" for m in meets if not m["done"] and m["start"] < b and m["start"] + m["dur"] > a
            and m["id"] != s.get("item_id")]
    over += [f"{S.hm(w['start'])} {T.SEC_WIN_WORD}" for w in upcoming("free", s["day"])
             if w["id"] != s["id"] and w["start"] < b and w["start"] + w["dur"] > a]
    return T.SEC_CONFLICT.format(what="; ".join(over)) if over else ""


async def window_saved(bot, chat_id, uid, day, start, dur, q=None):
    sid = add_slot(day, start, dur)
    s = get(sid)
    text = T.SEC_WIN_SAVED.format(day=S.day_label(S.sd(day)), time=time_text(s)) + overlap_text(s)
    rows = [[(T.SEC_B_WIN_MORE, f"sc:oa:{day}")], [(T.SEC_B_WIN_LIST, "sc:o"), (T.SEC_B_SEC, "sc:m")]]
    await S.show(bot, chat_id, text, S.kb(rows), q)


async def sec_callback(q, context, uid, chat_id, cmd, a, p):
    """Кнопки окон из секретаря: sc:o, sc:oa, sc:oi:id, sc:od, sc:ody, sc:oc, sc:ocy, sc:oz, sc:zl, sc:zx."""
    bot = context.bot
    if cmd == "o":
        await show_windows(bot, chat_id, uid, q)
    elif cmd == "oa":
        S.draft(uid, {"kind": "w", "day": a} if a else {"kind": "w"})
        await S.add_next(bot, chat_id, uid, q)
    elif cmd == "oi":
        await show_window(bot, chat_id, uid, int(a), q)
    elif cmd == "od":
        s = get(int(a))
        if s and s["status"] == "free":
            await S.show(bot, chat_id, T.SEC_WIN_CLOSE_ASK.format(day=S.day_label(S.sd(s["day"])), time=time_text(s)),
                         S.kb([[(T.SEC_B_WIN_CLOSE_YES, f"sc:ody:{a}"), (T.SEC_B_DEL_NO, f"sc:oi:{a}")]]), q)
        else:
            await show_window(bot, chat_id, uid, int(a), q)
    elif cmd == "ody":
        s = get(int(a))
        if s and s["status"] == "free":
            delete(s["id"])
        await show_windows(bot, chat_id, uid, q)
    elif cmd == "oc":
        s = get(int(a))
        if s and s["status"] == "booked":
            await S.show(bot, chat_id, T.SEC_WIN_CANCEL_ASK.format(who=who_text(s), day=S.day_label(S.sd(s["day"])), time=time_text(s)),
                         S.kb([[(T.SEC_B_WIN_CANCEL_YES, f"sc:ocy:{a}"), (T.SEC_B_DEL_NO, f"sc:oi:{a}")]]), q)
        else:
            await show_window(bot, chat_id, uid, int(a), q)
    elif cmd == "ocy":
        s = get(int(a))
        if s and s["status"] == "booked":
            old = dict(s)
            release(s)
            try:
                await bot.send_message(old["uid"], T.BK_CANCELLED_BY_OWNER.format(date=date_text(old, False), time=S.hm(old["start"])),
                                       parse_mode=HTML, reply_markup=kb([[book_button(old["service"] or "", label=T.BK_B_PICK)]]))
                done = T.SEC_WIN_CANCELLED
            except Exception:
                done = T.SEC_WIN_CANCELLED_FAIL
            await S.show(bot, chat_id, done, S.kb([[(T.SEC_B_WIN_LIST, "sc:o"), (T.SEC_B_SEC, "sc:m")]]), q)
        else:
            await show_window(bot, chat_id, uid, int(a), q)
    elif cmd == "oz":
        s = get(int(a))
        if not s or s["status"] != "booked":
            await show_window(bot, chat_id, uid, int(a), q)
            return
        S.st(uid, f"sec:zoom1:{a}")
        await S.show(bot, chat_id, T.SEC_ZOOM_ONE_ASK.format(who=who_text(s), day=S.day_label(S.sd(s["day"])), time=time_text(s)),
                     S.kb([[(T.BTN_CANCEL, f"sc:oi:{a}")]]), q)
    elif cmd == "zl":
        S.st(uid, "sec:zoom")
        z = db.kv("book_zoom")
        rows = [[(T.SEC_B_ZOOM_CLEAR, "sc:zx")]] if z else []
        rows.append([(T.BTN_CANCEL, "sc:o")])
        await S.show(bot, chat_id, T.SEC_ZOOM_ASK.format(zoom=esc(z) if z else T.SEC_ZOOM_NONE), S.kb(rows), q)
    elif cmd == "zx":
        db.kv("book_zoom", "")
        await show_windows(bot, chat_id, uid, q)


async def sec_text(context, msg, uid, state_value, text):
    """Елена прислала ссылку на Zoom (общую или для одной встречи)."""
    bot, chat_id = context.bot, msg.chat_id
    link = text.split()[0] if text else ""
    if not link.startswith(("https://", "http://")):
        await msg.reply_text(T.SEC_ZOOM_BAD)
        return
    S.st(uid, "")
    back = S.kb([[(T.SEC_B_WIN_LIST, "sc:o"), (T.SEC_B_SEC, "sc:m")]])
    if state_value == "sec:zoom":
        db.kv("book_zoom", link)
        await bot.send_message(chat_id, T.SEC_ZOOM_SAVED, reply_markup=back)
        return
    s = get(int(state_value.split(":")[2]))
    if not s or s["status"] != "booked":
        await msg.reply_text(T.SEC_GONE, reply_markup=back)
        return
    upd(s["id"], zoom=link)
    try:
        await bot.send_message(s["uid"], T.BK_ZOOM_SENT.format(date=date_text(s), time=S.hm(s["start"]), link=esc(link)),
                               parse_mode=HTML, disable_web_page_preview=True)
        await bot.send_message(chat_id, T.SEC_ZOOM_ONE_SENT, reply_markup=back)
    except Exception:
        await bot.send_message(chat_id, T.SEC_WIN_CANCELLED_FAIL, reply_markup=back)


def day_windows(day):
    """Свободные окна дня для экрана «Сегодня» в секретаре."""
    return [f"{time_text(s)}" for s in upcoming("free", day)]


# ================== напоминания людям ==================

async def book_job(context):
    """Раз в минуту: за сутки и за 30 минут до встречи. Флажок ставится ДО отправки (после перезапуска без повторов)."""
    now = time.time()
    for s in upcoming("booked"):
        left = ts_of(s) - now
        if left <= 0:
            continue
        info = dict(service=esc(service_title(s["service"])), date=date_text(s), time=S.hm(s["start"]), zoom=zoom_line(s))
        try:
            if not s["r24"] and left <= 24 * 3600:
                upd(s["id"], r24=1)
                if left > 3 * 3600:
                    await context.bot.send_message(s["uid"], T.BK_R24.format(**info), parse_mode=HTML,
                                                   disable_web_page_preview=True, reply_markup=kb(person_rows(s)))
            if not s["r30"] and left <= 30 * 60:
                upd(s["id"], r30=1)
                await context.bot.send_message(s["uid"], T.BK_R30.format(**info), parse_mode=HTML, disable_web_page_preview=True)
        except Exception as e:
            log.warning("booking reminder %s: %s", s["id"], e)


# ================== веб-сервер: календарь и данные для него ==================

def check_init_data(init):
    """Проверка, что запрос пришёл из Telegram от этого человека (подпись ключом бота). Возвращает user или None."""
    try:
        data = dict(parse_qsl(init or "", keep_blank_values=True))
        h = data.pop("hash", "")
        dcs = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        secret = hmac.new(b"WebAppData", config.BOT_TOKEN.encode(), hashlib.sha256).digest()
        if not h or not hmac.compare_digest(hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest(), h):
            return None
        if time.time() - int(data.get("auth_date", 0)) > 24 * 3600:
            return None
        return json.loads(data.get("user", "null"))
    except Exception:
        return None


CORS = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "Content-Type",
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS", "Cache-Control": "no-store"}


async def api_slots(request):
    out = []
    for s in free_for_people():
        d = S.sd(s["day"])
        out.append({"id": s["id"], "ts": ts_of(s), "day": d.isoformat(), "time": S.hm(s["start"]), "dur": s["dur"]})
    services = [{"key": k, "title": v[0], "sub": v[1], "img": f"img/{k}.jpg"} for k, v in T.BOOK_SERVICES.items()]
    res = {"ok": True, "slots": out, "services": services, "bot": T.BOT_USERNAME, "today": S.today().isoformat()}
    mv = request.query.get("move", "")
    if mv.isdigit():
        old = get(int(mv))
        if old and old["status"] == "booked":
            res["move"] = {"date": date_text(old), "time": S.hm(old["start"]), "service": old["service"] or ""}
    return web.json_response(res, headers=CORS)


async def api_book(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "err": "bad"}, headers=CORS)
    user = check_init_data(body.get("init", ""))
    if not user or not user.get("id"):
        return web.json_response({"ok": False, "err": "auth"}, headers=CORS)
    service = body.get("service") if body.get("service") in T.BOOK_SERVICES else ""
    try:
        sid, move = int(body.get("slot", 0)), int(body.get("move") or 0)
    except (TypeError, ValueError):
        return web.json_response({"ok": False, "err": "bad"}, headers=CORS)
    uid = int(user["id"])
    name = " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x) or "Без имени"
    username = user.get("username") or ""
    db.touch_user(uid, name, username, "zapis")
    old = get(move) if move else None
    code, s = book(uid, name, username, sid, service, move)
    bot = request.app["bot"]
    if code == "ok":
        await after_booking(bot, s, old if old and old["uid"] == uid else None)
        return web.json_response({"ok": True, "date": date_text(s), "time": S.hm(s["start"])}, headers=CORS)
    res = {"ok": False, "err": code}
    if code == "has" and s:
        res.update(date=date_text(s), time=S.hm(s["start"]))
    return web.json_response(res, headers=CORS)


async def page(request):
    path = os.path.join(HERE, "docs", "zapis.html")
    return web.FileResponse(path, headers={"Cache-Control": "no-cache"})


async def options(request):
    return web.Response(headers=CORS)


async def health(request):
    return web.Response(text="ok")


async def start_server(ptb_app):
    """Запускается из post_init в bot.py. Порт даёт Railway (PORT), иначе 8080."""
    app = web.Application()
    app["bot"] = ptb_app.bot
    app.router.add_get("/", health)
    app.router.add_get("/zapis", page)
    app.router.add_get("/api/slots", api_slots)
    app.router.add_post("/api/book", api_book)
    app.router.add_route("OPTIONS", "/api/book", options)
    app.router.add_static("/img/", os.path.join(HERE, "docs", "img"))
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.environ.get("PORT") or 8080)
    await web.TCPSite(runner, "0.0.0.0", port).start()
    ptb_app.bot_data["web_runner"] = runner
    log.info("календарь записи: порт %s, адрес %s", port, config.PUBLIC_URL or "(домен в Railway ещё не сделан)")
