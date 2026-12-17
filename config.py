"""Настройки. Значения ключей берутся ТОЛЬКО из Railway → Variables, в коде их нет."""
import os
from zoneinfo import ZoneInfo

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
# Telegram ID админов (можно несколько через запятую). Узнать свой ID: напишите боту /myid.
ADMIN_IDS = [int(x) for x in os.environ.get("ADMIN_ID", "").replace(" ", "").split(",") if x.strip().isdigit()]
DB_PATH = os.environ.get("DB_PATH", "bot.db")  # на Railway: /data/bot.db (диск Volume в /data)
TZ = ZoneInfo(os.environ.get("TZ_NAME", "Europe/Kyiv"))
# Приложение (Mini App): страница из папки docs/, опубликованная через GitHub Pages. Пусто = кнопки приложения нет.
# Номер карты Елены для оплаты. ТОЛЬКО в Railway → Variables (папка на GitHub открытая), в коде его нет.
PAY_CARD = os.environ.get("PAY_CARD", "").replace(" ", "")
# Кому каждый день в 03:00 приходит копия базы (администратор). Можно поменять в Railway → Variables → BACKUP_ID.
BACKUP_ID = int(os.environ.get("BACKUP_ID", "361942262") or 0)
# Админы, у которых команды по-украински (остальные админы видят их по-русски)
UK_ADMINS = {361942262}
# Кто видит «🗓 Секретарь» (только Елена). Можно поменять в Railway → Variables → SECRETARY_ID (номера через запятую).
SECRETARY_IDS = [int(x) for x in os.environ.get("SECRETARY_ID", "5747966042").replace(" ", "").split(",") if x.isdigit()]
# Адрес бота в интернете для календаря записи: Railway → сервис → Settings → Networking → «Generate Domain».
# Railway сам передаёт его в RAILWAY_PUBLIC_DOMAIN. Можно задать вручную в Variables → PUBLIC_URL.
PUBLIC_URL = (os.environ.get("PUBLIC_URL") or os.environ.get("RAILWAY_PUBLIC_DOMAIN") or "").strip().rstrip("/")
if PUBLIC_URL and not PUBLIC_URL.startswith("https://"):  # Telegram открывает приложения только по https
    PUBLIC_URL = "https://" + PUBLIC_URL.split("://", 1)[-1]
WEBAPP_URL = os.environ.get("WEBAPP_URL", "https://olenabook.github.io/bot-vasileva/")


def is_admin(uid):
    return uid in ADMIN_IDS
