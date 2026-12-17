"""Секретарь Елены: встречи, дела, свободное время, утренний план, напоминания за 30 минут, вечерний итог.
Работает только кнопками (голос не распознаётся). Видит только тот, чей номер в config.SECRETARY_IDS.
Записи хранятся в таблице sec_items (создаётся в db.init), настройки и шаги ввода в db.kv. Тексты в texts.py (SEC_...)."""
import html
import json
import logging
import re
import time
from datetime import date, datetime, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode

import config
import db
import texts as T

log = logging.getLogger("secretary")
HTML = ParseMode.HTML
WD = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]
MONTHS = {"янв": 1, "фев": 2, "мар": 3, "апр": 4, "мая": 5, "май": 5, "июн": 6, "июл": 7, "авг": 8,
          "сен": 9, "окт": 10, "ноя": 11, "дек": 12}
DEFAULTS = {"ws": 10, "we": 19, "mo": 8, "ev": 20, "rm": 1}
HOURS = {"ws": range(6, 14), "we": range(13, 24), "mo": range(5, 12), "ev": range(16, 24)}
DURS = [30, 60, 90, 120, 180]
TAIL_DAYS = 14   # сколько дней назад показывать несделанные дела в «Сегодня»


def allowed(uid):
    return uid in config.SECRETARY_IDS


# ================== мелочи ==================

def esc(s):
    return html.escape(str(s or ""))


def kb(rows):
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t, d in r] for r in rows if r])


def now():
    return datetime.now(config.TZ)


def today():
    return now().date()


def ds(d):
    return d.strftime("%Y%m%d")


def sd(s):
    return datetime.strptime(s, "%Y%m%d").date()


def hm(m):
    return f"{m // 60:02d}:{m % 60:02d}"


def day_label(d):
    t = today()
    base = f"{WD[d.weekday()]} {d:%d.%m}"
    if d.year != t.year:
        base += f".{d.year}"
    if d == t:
        return "Сегодня, " + base
    if d == t + timedelta(days=1):
        return "Завтра, " + base
    return base[0].upper() + base[1:]


def st(uid, value=None):
    """Тот же шаг человека, что и в bot.py (st:uid): кнопки нижнего меню его сбрасывают."""
    if value is None:
        return db.kv(f"st:{uid}") or ""
    return db.kv(f"st:{uid}", value)


def draft(uid, value=None):
    if value is None:
        try:
            return json.loads(db.kv(f"sec_draft:{uid}") or "{}")
        except ValueError:
            return {}
    db.kv(f"sec_draft:{uid}", json.dumps(value))


def setting(uid, k, v=None):
    if v is None:
        x = db.kv(f"sec_{k}:{uid}")
        return int(x) if x not in (None, "") else DEFAULTS[k]
    db.kv(f"sec_{k}:{uid}", int(v))


# ================== база ==================

def add_item(owner, day, start, dur, text):
    with db.conn() as c:
        cur = c.execute("INSERT INTO sec_items (owner, day, start, dur, text, done, reminded, created) VALUES (?,?,?,?,?,0,0,?)",
                        (owner, day, start, dur, text, int(time.time())))
        return cur.lastrowid


def get_item(owner, iid):
    with db.conn() as c:
        r = c.execute("SELECT * FROM sec_items WHERE owner=? AND id=?", (owner, iid)).fetchone()
    return dict(r) if r else None


def update_item(owner, iid, **f):
    if not f:
        return
    sets = ", ".join(f"{k}=?" for k in f)
    with db.conn() as c:
        c.execute(f"UPDATE sec_items SET {sets} WHERE owner=? AND id=?", (*f.values(), owner, iid))


def del_item(owner, iid):
    with db.conn() as c:
        c.execute("DELETE FROM sec_items WHERE owner=? AND id=?", (owner, iid))


def items(owner, day):
    """Записи дня: сначала встречи по времени, потом дела в том порядке, как добавляли."""
    with db.conn() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM sec_items WHERE owner=? AND day=?", (owner, day)).fetchall()]
    meets = sorted([r for r in rows if r["start"] is not None], key=lambda r: (r["start"], r["id"]))
    tasks = sorted([r for r in rows if r["start"] is None], key=lambda r: r["id"])
    return meets, tasks


def tails(owner):
    """Несделанные дела за прошлые дни (встречи в прошлом не показываем: они уже прошли)."""
    t = today()
    with db.conn() as c:
        rows = c.execute("SELECT * FROM sec_items WHERE owner=? AND done=0 AND start IS NULL AND day<? AND day>=? "
                         "ORDER BY day, id", (owner, ds(t), ds(t - timedelta(days=TAIL_DAYS)))).fetchall()
    return [dict(r) for r in rows]


# ================== как показывать ==================

def line(it, with_day=False, plain=False):
    if it["start"] is not None:
        s = f"{hm(it['start'])}–{hm(it['start'] + it['dur'])} {esc(it['text'])}"
    else:
        s = esc(it["text"])
    if with_day:
        s = f"{day_label(sd(it['day']))}: {s}"
    if it["done"]:
        return f"✅ <s>{s}</s>"
    return ("🤝 " if it["start"] is not None and not plain else "• ") + s


def btn_label(it, with_day=False):
    t = it["text"] if len(it["text"]) <= 34 else it["text"][:33] + "…"
    if it["start"] is not None:
        t = f"{hm(it['start'])} {t}"
    if with_day:
        t = f"{sd(it['day']):%d.%m} {t}"
    return ("✅ " if it["done"] else ("🤝 " if it["start"] is not None else "📝 ")) + t


def free_slots(uid, d):
    ws, we = setting(uid, "ws") * 60, setting(uid, "we") * 60
    start = ws
    if d == today():
        n = now()
        cur = n.hour * 60 + n.minute
        cur = (cur + 14) // 15 * 15
        start = max(ws, cur)
    meets, _ = items(uid, ds(d))
    busy = sorted((m["start"], m["start"] + m["dur"]) for m in meets)
    slots, pos = [], start
    for a, b in busy:
        if a > pos and min(a, we) - pos >= 30:
            slots.append((pos, min(a, we)))
        pos = max(pos, b)
    if we - pos >= 30:
        slots.append((pos, we))
    return slots


def free_text(uid, d):
    s = free_slots(uid, d)
    return ", ".join(f"{hm(a)}–{hm(b)}" for a, b in s) if s else T.SEC_FREE_NONE


def day_body(uid, d, with_tails=False):
    meets, tasks = items(uid, ds(d))
    parts = []
    if meets:
        parts.append(T.SEC_MEETS + "\n" + "\n".join(line(m, plain=True) for m in meets))
    if tasks:
        parts.append(T.SEC_TASKS + "\n" + "\n".join(line(t) for t in tasks))
    if not parts:
        parts.append(T.SEC_DAY_EMPTY)
    import booking
    wins = booking.day_windows(ds(d))
    if wins:
        parts.append(T.SEC_DAY_WINDOWS + "\n" + "\n".join(f"• {w}" for w in wins))
    tl = tails(uid) if with_tails else []
    if tl:
        parts.append(T.SEC_TAILS + "\n" + "\n".join(line(t, with_day=True) for t in tl))
    parts.append(T.SEC_FREE_LINE.format(free=free_text(uid, d)))
    return "\n\n".join(parts), meets + tasks, tl


def nav(back):
    return [(T.BTN_BACK, back), (T.SEC_B_SEC, "sc:m")]


async def show(bot, chat_id, text, markup, q=None):
    """Если нажата кнопка, меняем то же сообщение (чат не засоряется), иначе присылаем новое."""
    if q is not None:
        try:
            await q.edit_message_text(text, parse_mode=HTML, reply_markup=markup, disable_web_page_preview=True)
            return
        except Exception as e:
            if "not modified" in str(e):
                return
    await bot.send_message(chat_id, text, parse_mode=HTML, reply_markup=markup, disable_web_page_preview=True)


# ================== экраны ==================

async def show_main(bot, chat_id, uid, q=None):
    st(uid, "")
    meets, tasks = items(uid, ds(today()))
    allx = meets + tasks
    if allx:
        summary = T.SEC_SUM.format(m=len(meets), t=len(tasks), done=sum(1 for x in allx if x["done"]))
        n = now()
        cur = n.hour * 60 + n.minute
        nxt = [m for m in meets if not m["done"] and m["start"] + m["dur"] > cur]
        if nxt:
            summary += T.SEC_SUM_NEXT.format(time=hm(nxt[0]["start"]), text=esc(nxt[0]["text"]))
    else:
        summary = T.SEC_SUM_EMPTY
    rows = [[(T.SEC_B_TODAY, f"sc:d:{ds(today())}"), (T.SEC_B_WEEK, "sc:w")],
            [(T.SEC_B_FREE, "sc:f"), (T.SEC_B_ADD, "sc:a")],
            [(T.SEC_B_WINDOWS, "sc:o")], [(T.SEC_B_SET, "sc:s")], [(T.BTN_HOME, "home")]]
    await show(bot, chat_id, T.SEC_MAIN.format(summary=summary), kb(rows), q)


async def show_day(bot, chat_id, uid, d, q=None, back="sc:m"):
    body, its, tl = day_body(uid, d, with_tails=d == today())
    text = T.SEC_DAY_HEAD.format(day=day_label(d)) + "\n\n" + body
    rows = [[(btn_label(it), f"sc:i:{it['id']}")] for it in its]
    rows += [[(btn_label(it, with_day=True), f"sc:i:{it['id']}")] for it in tl]
    if its or tl:
        text += "\n\n" + T.SEC_DAY_HINT
    rows.append([(T.SEC_B_ADD, f"sc:a:{ds(d)}")])
    rows.append(nav(back))
    await show(bot, chat_id, text, kb(rows), q)


async def show_week(bot, chat_id, uid, q=None):
    t = today()
    lines, rows, row = [], [], []
    for i in range(7):
        d = t + timedelta(days=i)
        meets, tasks = items(uid, ds(d))
        what = []
        if meets:
            what.append(", ".join(f"{hm(m['start'])} {esc(m['text'])}" for m in meets))
        if tasks:
            what.append(T.SEC_WEEK_TASKS.format(n=len(tasks)))
        lines.append(T.SEC_WEEK_DAY.format(day=day_label(d), what="; ".join(what) or T.SEC_WEEK_NONE))
        row.append((day_label(d).replace("Сегодня, ", "").replace("Завтра, ", ""), f"sc:d:{ds(d)}:w"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([(T.SEC_B_ADD, "sc:a")])
    rows.append(nav("sc:m"))
    await show(bot, chat_id, T.SEC_WEEK_HEAD + "\n".join(lines) + "\n\n" + T.SEC_WEEK_HINT, kb(rows), q)


async def show_free(bot, chat_id, uid, q=None):
    t = today()
    lines = [T.SEC_WEEK_DAY.format(day=day_label(t + timedelta(days=i)), what=free_text(uid, t + timedelta(days=i)))
             for i in range(7)]
    head = T.SEC_FREE_HEAD.format(ws=hm(setting(uid, "ws") * 60), we=hm(setting(uid, "we") * 60))
    await show(bot, chat_id, head + "\n".join(lines), kb([[(T.SEC_B_ADD, "sc:a")], nav("sc:m")]), q)


async def show_item(bot, chat_id, uid, iid, q=None):
    it = get_item(uid, iid)
    if not it:
        await show(bot, chat_id, T.SEC_GONE, kb([nav("sc:m")]), q)
        return
    meet = it["start"] is not None
    text = T.SEC_ITEM.format(kind=T.SEC_KIND_M if meet else T.SEC_KIND_T, day=day_label(sd(it["day"])),
                             line=line(it), status=T.SEC_ST_DONE if it["done"] else T.SEC_ST_OPEN)
    rows = [[(T.SEC_B_UNDONE, f"sc:x:{iid}") if it["done"] else (T.SEC_B_DONE, f"sc:x:{iid}")],
            [(T.SEC_B_MOVE, f"sc:p:{iid}"), (T.SEC_B_EDIT, f"sc:e:{iid}")],
            [(T.SEC_B_TIME if meet else T.SEC_B_SETTIME, f"sc:t:{iid}"), (T.SEC_B_DEL, f"sc:r:{iid}")],
            nav(f"sc:d:{it['day']}")]
    await show(bot, chat_id, text, kb(rows), q)


def day_buttons(prefix, other, start_offset=0):
    """Кнопки дней: сегодня (если start_offset=0), завтра и дальше на неделю, плюс «Другая дата»."""
    t = today()
    rows, row = [], []
    for i in range(start_offset, 7):
        d = t + timedelta(days=i)
        label = "Сегодня" if i == 0 else "Завтра" if i == 1 else f"{WD[d.weekday()].capitalize()} {d:%d.%m}"
        row.append((label, f"{prefix}{ds(d)}"))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([(T.SEC_B_OTHER_DATE, other)])
    return rows


# ================== добавление по шагам ==================

async def add_next(bot, chat_id, uid, q=None):
    """Следующий шаг добавления: день → (час → минуты → длительность) → текст."""
    dr = draft(uid)
    if not dr.get("kind"):
        rows = [[(T.SEC_B_MEET, "sc:k:m"), (T.SEC_B_TASK, "sc:k:t")], [(T.BTN_CANCEL, "sc:m")]]
        await show(bot, chat_id, T.SEC_ADD_KIND, kb(rows), q)
    elif not dr.get("day"):
        rows = day_buttons("sc:y:", "sc:yx") + [[(T.BTN_CANCEL, "sc:m")]]
        await show(bot, chat_id, T.SEC_WIN_DAY if dr["kind"] == "w" else T.SEC_ADD_DAY, kb(rows), q)
    elif dr["kind"] in ("m", "w") and dr.get("h") is None:
        hours = list(range(7, 22))
        rows = [[(f"{h:02d}", f"sc:h:{h}") for h in hours[i:i + 5]] for i in range(0, len(hours), 5)]
        rows.append([(T.BTN_CANCEL, "sc:m")])
        await show(bot, chat_id, T.SEC_ASK_HOUR.format(day=day_label(sd(dr["day"]))), kb(rows), q)
    elif dr["kind"] in ("m", "w") and dr.get("mi") is None:
        h = dr["h"]
        rows = [[(f"{h:02d}:{m:02d}", f"sc:n:{m}") for m in (0, 15, 30, 45)], [(T.BTN_BACK, "sc:hb"), (T.BTN_CANCEL, "sc:m")]]
        await show(bot, chat_id, T.SEC_ASK_MIN, kb(rows), q)
    elif dr["kind"] in ("m", "w") and dr.get("dur") is None:
        rows = [[(T.SEC_DURS[x], f"sc:u:{x}") for x in DURS[:3]], [(T.SEC_DURS[x], f"sc:u:{x}") for x in DURS[3:]],
                [(T.BTN_BACK, "sc:nb"), (T.BTN_CANCEL, "sc:m")]]
        ask = T.SEC_ASK_WDUR if dr["kind"] == "w" else T.SEC_ASK_DUR
        await show(bot, chat_id, ask.format(time=hm(dr["h"] * 60 + dr["mi"])), kb(rows), q)
    elif dr["kind"] == "w":  # окно для записи готово: сразу видно в календаре
        import booking
        draft(uid, {})
        await booking.window_saved(bot, chat_id, uid, dr["day"], dr["h"] * 60 + dr["mi"], dr["dur"], q)
    elif dr.get("edit"):  # меняли только время у готовой записи
        iid = dr["edit"]
        draft(uid, {})
        it = get_item(uid, iid)
        if not it:
            await show(bot, chat_id, T.SEC_GONE, kb([nav("sc:m")]), q)
            return
        start = dr["h"] * 60 + dr["mi"]
        update_item(uid, iid, start=start, dur=dr["dur"], reminded=0)
        it = get_item(uid, iid)
        await show(bot, chat_id, T.SEC_EDITED.format(line=line(it)) + conflict_text(uid, it), kb(after_rows(it)), q)
    else:
        st(uid, "sec:text")
        ex = T.SEC_EX_MEET if dr["kind"] == "m" else T.SEC_EX_TASK
        await show(bot, chat_id, T.SEC_ASK_TEXT.format(example=ex), kb([[(T.BTN_CANCEL, "sc:m")]]), q)


def conflict_text(uid, it):
    if it["start"] is None:
        return ""
    meets, _ = items(uid, it["day"])
    a, b = it["start"], it["start"] + it["dur"]
    over = [m for m in meets if m["id"] != it["id"] and not m["done"] and m["start"] < b and m["start"] + m["dur"] > a]
    if not over:
        return ""
    return T.SEC_CONFLICT.format(what="; ".join(f"{hm(m['start'])}–{hm(m['start'] + m['dur'])} {esc(m['text'])}" for m in over))


def after_rows(it):
    return [[(T.SEC_B_MORE, f"sc:a:{it['day']}"), (T.SEC_B_OPEN_DAY, f"sc:d:{it['day']}")], [(T.SEC_B_SEC, "sc:m")]]


def parse_day(text):
    """«05.01», «5.1.2027», «5 января» → дата. Без года: ближайшая такая дата (сегодня или позже)."""
    t = (text or "").strip().lower().replace("ё", "е")
    t0 = today()
    if t == "сегодня":
        return t0
    if t == "завтра":
        return t0 + timedelta(days=1)
    m = re.match(r"^(\d{1,2})[.\-/ ](\d{1,2})(?:[.\-/ ](\d{2,4}))?\.?$", t)
    if m:
        dd, mm, yy = int(m[1]), int(m[2]), m[3]
    else:
        m = re.match(r"^(\d{1,2})\s+([а-я]+)(?:\s+(\d{4}))?", t)
        if not m or m[2][:3] not in MONTHS:
            return None
        dd, mm, yy = int(m[1]), MONTHS[m[2][:3]], m[3]
    try:
        if yy:
            y = int(yy)
            return date(y + 2000 if y < 100 else y, mm, dd)
        d = date(t0.year, mm, dd)
        return d if d >= t0 else date(t0.year + 1, mm, dd)
    except ValueError:
        return None


# ================== вечер: перенос несделанного ==================

def undone_today(uid, day):
    meets, tasks = items(uid, day)
    return [x for x in meets + tasks if not x["done"]]


async def move_all(bot, chat_id, uid, day, q=None):
    nxt = ds(sd(day) + timedelta(days=1))
    und = undone_today(uid, day)
    for it in und:
        update_item(uid, it["id"], day=nxt, reminded=0)
    await show(bot, chat_id, T.SEC_MOVED_ALL.format(n=len(und), day=day_label(sd(nxt))),
               kb([[(T.SEC_B_OPEN_DAY, f"sc:d:{nxt}")], [(T.SEC_B_SEC, "sc:m")]]), q)


async def move_one_list(bot, chat_id, uid, day, q=None):
    und = undone_today(uid, day)
    rows = [[(btn_label(it), f"sc:p:{it['id']}")] for it in und] + [nav("sc:m")]
    await show(bot, chat_id, T.SEC_MOVE_PICK if und else T.SEC_EV_ALL_DONE, kb(rows), q)


# ================== настройки ==================

async def show_settings(bot, chat_id, uid, q=None):
    rm = setting(uid, "rm")
    text = T.SEC_SET.format(ws=hm(setting(uid, "ws") * 60), we=hm(setting(uid, "we") * 60), mo=hm(setting(uid, "mo") * 60),
                            ev=hm(setting(uid, "ev") * 60), rm=T.SEC_ON if rm else T.SEC_OFF)
    rows = [[(T.SEC_B_WS, "sc:sk:ws"), (T.SEC_B_WE, "sc:sk:we")], [(T.SEC_B_MO, "sc:sk:mo"), (T.SEC_B_EV, "sc:sk:ev")],
            [(T.SEC_B_RM.format(v=T.SEC_ON if rm else T.SEC_OFF), "sc:sr")], nav("sc:m")]
    await show(bot, chat_id, text, kb(rows), q)


# ================== кнопки ==================

async def on_callback(q, context, uid, chat_id, data):
    bot = context.bot
    st(uid, "")  # любая кнопка секретаря отменяет начатый ввод текста или даты
    p = data.split(":")
    cmd, a = p[1], (p[2] if len(p) > 2 else "")
    try:
        if cmd in ("o", "oa", "oi", "od", "ody", "oc", "ocy", "oz", "zl", "zx"):  # окна для записи (booking.py)
            import booking
            await booking.sec_callback(q, context, uid, chat_id, cmd, a, p)
        elif cmd == "m":
            draft(uid, {})
            await show_main(bot, chat_id, uid, q)
        elif cmd == "d":
            await show_day(bot, chat_id, uid, sd(a), q, back="sc:w" if len(p) > 3 else "sc:m")
        elif cmd == "w":
            await show_week(bot, chat_id, uid, q)
        elif cmd == "f":
            await show_free(bot, chat_id, uid, q)
        elif cmd == "a":
            draft(uid, {"day": a} if a else {})
            await add_next(bot, chat_id, uid, q)
        elif cmd == "k":
            dr = draft(uid)
            dr["kind"] = a
            draft(uid, dr)
            await add_next(bot, chat_id, uid, q)
        elif cmd == "y":
            dr = draft(uid)
            dr["day"] = a
            draft(uid, dr)
            await add_next(bot, chat_id, uid, q)
        elif cmd == "yx":
            st(uid, "sec:date")
            await show(bot, chat_id, T.SEC_ASK_DATE, kb([[(T.BTN_CANCEL, "sc:m")]]), q)
        elif cmd in ("h", "n", "u"):
            dr = draft(uid)
            dr[{"h": "h", "n": "mi", "u": "dur"}[cmd]] = int(a)
            draft(uid, dr)
            await add_next(bot, chat_id, uid, q)
        elif cmd in ("hb", "nb"):  # «Назад» на шаге минут или длительности
            dr = draft(uid)
            dr.pop("h" if cmd == "hb" else "mi", None)
            draft(uid, dr)
            await add_next(bot, chat_id, uid, q)
        elif cmd == "i":
            await show_item(bot, chat_id, uid, int(a), q)
        elif cmd == "x":
            it = get_item(uid, int(a))
            if it:
                update_item(uid, it["id"], done=0 if it["done"] else 1)
                await show_day(bot, chat_id, uid, sd(it["day"]), q)
            else:
                await show(bot, chat_id, T.SEC_GONE, kb([nav("sc:m")]), q)
        elif cmd == "p":
            it = get_item(uid, int(a))
            if not it:
                await show(bot, chat_id, T.SEC_GONE, kb([nav("sc:m")]), q)
                return
            rows = day_buttons(f"sc:pm:{it['id']}:", f"sc:px:{it['id']}", start_offset=0)
            rows.append(nav(f"sc:i:{it['id']}"))
            await show(bot, chat_id, T.SEC_MOVE_ASK.format(line=line(it, with_day=True)), kb(rows), q)
        elif cmd == "pm":
            await do_move(bot, chat_id, uid, int(a), p[3], q)
        elif cmd == "px":
            st(uid, f"sec:mv:{a}")
            await show(bot, chat_id, T.SEC_ASK_DATE, kb([[(T.BTN_CANCEL, f"sc:i:{a}")]]), q)
        elif cmd == "e":
            it = get_item(uid, int(a))
            if not it:
                await show(bot, chat_id, T.SEC_GONE, kb([nav("sc:m")]), q)
                return
            st(uid, f"sec:edit:{a}")
            await show(bot, chat_id, T.SEC_EDIT_ASK.format(text=esc(it["text"])), kb([[(T.BTN_CANCEL, f"sc:i:{a}")]]), q)
        elif cmd == "t":
            it = get_item(uid, int(a))
            if not it:
                await show(bot, chat_id, T.SEC_GONE, kb([nav("sc:m")]), q)
                return
            draft(uid, {"edit": it["id"], "kind": "m", "day": it["day"]})
            await add_next(bot, chat_id, uid, q)
        elif cmd == "r":
            it = get_item(uid, int(a))
            if not it:
                await show(bot, chat_id, T.SEC_GONE, kb([nav("sc:m")]), q)
                return
            await show(bot, chat_id, T.SEC_DEL_ASK.format(line=line(it, with_day=True)),
                       kb([[(T.SEC_B_DEL_YES, f"sc:ry:{a}"), (T.SEC_B_DEL_NO, f"sc:i:{a}")]]), q)
        elif cmd == "ry":
            it = get_item(uid, int(a))
            del_item(uid, int(a))
            if it:
                await show_day(bot, chat_id, uid, sd(it["day"]), q)
            else:
                await show_main(bot, chat_id, uid, q)
        elif cmd == "ma":
            await move_all(bot, chat_id, uid, a, q)
        elif cmd == "mo":
            await move_one_list(bot, chat_id, uid, a, q)
        elif cmd == "s":
            await show_settings(bot, chat_id, uid, q)
        elif cmd == "sk":
            hours = list(HOURS[a])
            rows = [[(f"{h:02d}:00", f"sc:sh:{a}:{h}") for h in hours[i:i + 4]] for i in range(0, len(hours), 4)]
            rows.append(nav("sc:s"))
            await show(bot, chat_id, T.SEC_SET_HOUR[a], kb(rows), q)
        elif cmd == "sh":
            k, h = a, int(p[3])
            ws = h if k == "ws" else setting(uid, "ws")
            we = h if k == "we" else setting(uid, "we")
            if ws >= we:
                await show(bot, chat_id, T.SEC_SET_BAD, kb([[(T.BTN_BACK, f"sc:sk:{k}")]]), q)
                return
            setting(uid, k, h)
            await show_settings(bot, chat_id, uid, q)
        elif cmd == "sr":
            setting(uid, "rm", 0 if setting(uid, "rm") else 1)
            await show_settings(bot, chat_id, uid, q)
        else:
            await show_main(bot, chat_id, uid, q)
    except (ValueError, IndexError):  # старая или испорченная кнопка
        await show_main(bot, chat_id, uid)


async def do_move(bot, chat_id, uid, iid, day, q=None):
    it = get_item(uid, iid)
    if not it:
        await show(bot, chat_id, T.SEC_GONE, kb([nav("sc:m")]), q)
        return
    old = it["day"]
    update_item(uid, iid, day=day, reminded=0)
    it = get_item(uid, iid)
    rows = [[(T.SEC_B_OPEN_NEW, f"sc:d:{day}"), (T.SEC_B_OPEN_OLD, f"sc:d:{old}")], [(T.SEC_B_SEC, "sc:m")]]
    await show(bot, chat_id, T.SEC_MOVED.format(day=day_label(sd(day)), line=line(it)) + conflict_text(uid, it), kb(rows), q)


# ================== сообщения (текст и дата) ==================

async def on_text(context, msg, uid, state_value):
    """Вызывается из bot.py, если шаг человека начинается с «sec:». Возвращает True: сообщение обработано."""
    bot, chat_id = context.bot, msg.chat_id
    text = (msg.text or "").strip()
    if not text:
        await msg.reply_text(T.SEC_VOICE)
        return True
    if state_value == "sec:zoom" or state_value.startswith("sec:zoom1:"):
        import booking
        await booking.sec_text(context, msg, uid, state_value, text)
        return True
    if state_value in ("sec:date",) or state_value.startswith("sec:mv:"):
        d = parse_day(text)
        if not d:
            await msg.reply_text(T.SEC_BAD_DATE, parse_mode=HTML)
            return True
        if d < today():
            await msg.reply_text(T.SEC_PAST_DATE)
            return True
        st(uid, "")
        if state_value == "sec:date":
            dr = draft(uid)
            dr["day"] = ds(d)
            draft(uid, dr)
            await add_next(bot, chat_id, uid)
        else:
            await do_move(bot, chat_id, uid, int(state_value.split(":")[2]), ds(d))
        return True
    text = text[:200]
    if state_value.startswith("sec:edit:"):
        st(uid, "")
        iid = int(state_value.split(":")[2])
        if not get_item(uid, iid):
            await msg.reply_text(T.SEC_GONE)
            return True
        update_item(uid, iid, text=text)
        it = get_item(uid, iid)
        await bot.send_message(chat_id, T.SEC_EDITED.format(line=line(it)), parse_mode=HTML, reply_markup=kb(after_rows(it)))
        return True
    if state_value == "sec:text":
        dr = draft(uid)
        if not dr.get("day") or not dr.get("kind"):
            st(uid, "")
            await show_main(bot, chat_id, uid)
            return True
        st(uid, "")
        draft(uid, {})
        start = dr["h"] * 60 + dr["mi"] if dr["kind"] == "m" else None
        iid = add_item(uid, dr["day"], start, dr.get("dur") or 0, text)
        it = get_item(uid, iid)
        await bot.send_message(chat_id, T.SEC_SAVED.format(day=day_label(sd(it["day"])), line=line(it)) + conflict_text(uid, it),
                               parse_mode=HTML, reply_markup=kb(after_rows(it)))
        return True
    st(uid, "")
    await show_main(bot, chat_id, uid)
    return True


# ================== сам по расписанию: утро, напоминания, вечер ==================

async def sec_job(context):
    """Раз в минуту. Флажок ставится ДО отправки, чтобы после перезапуска не было повтора."""
    n = now()
    day, cur = ds(n.date()), n.hour * 60 + n.minute
    for uid in config.SECRETARY_IDS:
        try:
            await _job_for(context.bot, uid, n, day, cur)
        except Exception as e:
            log.warning("secretary job %s: %s", uid, e)


async def _job_for(bot, uid, n, day, cur):
    # утренний план (если бот был выключен утром, пришлём до полудня, позже уже нет смысла)
    mo = setting(uid, "mo")
    if mo <= n.hour < 12 and db.kv(f"sec_mday:{uid}") != day:
        db.kv(f"sec_mday:{uid}", day)
        meets, tasks = items(uid, day)
        if meets or tasks or tails(uid):
            body, _, _ = day_body(uid, n.date(), with_tails=True)
            text = T.SEC_MORNING.format(day=day_label(n.date()).replace("Сегодня, ", ""), body=body)
        else:
            text = T.SEC_MORNING_EMPTY.format(free=free_text(uid, n.date()))
        await bot.send_message(uid, text, parse_mode=HTML,
                               reply_markup=kb([[(T.SEC_B_OPEN_DAY, f"sc:d:{day}"), (T.SEC_B_ADD, f"sc:a:{day}")]]))
    # напоминания за 30 минут до встречи
    if setting(uid, "rm"):
        meets, _ = items(uid, day)
        for m in meets:
            left = m["start"] - cur
            if not m["done"] and not m["reminded"] and 0 < left <= 30:
                update_item(uid, m["id"], reminded=1)
                await bot.send_message(uid, T.SEC_REMIND.format(n=left, line=line(m)), parse_mode=HTML,
                                       reply_markup=kb([[(T.SEC_B_OPEN, f"sc:i:{m['id']}")]]))
    # вечерний итог
    ev = setting(uid, "ev")
    if n.hour >= ev and db.kv(f"sec_eday:{uid}") != day:
        db.kv(f"sec_eday:{uid}", day)
        meets, tasks = items(uid, day)
        allx = meets + tasks
        if not allx:
            return
        done = [x for x in allx if x["done"]]
        und = [x for x in allx if not x["done"]]
        text = T.SEC_EVENING_HEAD
        if done:
            text += T.SEC_EV_DONE.format(lines="\n".join(line(x) for x in done))
        if und:
            text += T.SEC_EV_OPEN.format(lines="\n".join(line(x) for x in und))
            rows = [[(T.SEC_B_MOVE_ALL, f"sc:ma:{day}")], [(T.SEC_B_MOVE_ONE, f"sc:mo:{day}"), (T.SEC_B_MARK, f"sc:d:{day}")]]
        else:
            text += T.SEC_EV_ALL_DONE
            rows = [[(T.SEC_B_SEC, "sc:m")]]
        await bot.send_message(uid, text, parse_mode=HTML, reply_markup=kb(rows))
