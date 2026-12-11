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
WEBAPP_URL = os.environ.get("WEBAPP_URL", "https://olenabook.github.io/bot-vasileva/")


def is_admin(uid):
    return uid in ADMIN_IDS
