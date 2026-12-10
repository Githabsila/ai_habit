"""
Компенсация простоя (просьба владельца 10.12): сервер стоял с 29.11 (Railway снял выкладку из-за неоплаты), и у людей за это время
закончились пробный период или оплаченная подписка — пользоваться приложением они не могли не по своей вине.

Включается переменной окружения COMPENSATE_DOWNTIME="ГГГГ-ММ-ДД:дни" (например "2026-11-29:3") и срабатывает при запуске:
каждому, у кого бесплатный период (триал, временный доступ, подарок) или подписка закончились С этой даты и до сейчас, дарим
столько дней тем же путём, что кнопка «Подарить дни» в админке (db/access.gift_days: платящему сдвигается срок подписки,
остальным — бесплатный период). Каждый человек получает компенсацию за эту дату один раз (таблица downtime_compensation),
поэтому перезапуски и повторные выкладки ничего не добавляют. Забаненных и «без ограничений» не трогаем.
"""
import logging
from datetime import datetime, timezone

from .core import connect

logger = logging.getLogger(__name__)

SCHEMA = """CREATE TABLE IF NOT EXISTS downtime_compensation(
    since TEXT NOT NULL, user_id INTEGER NOT NULL, days INTEGER NOT NULL, given_at TEXT NOT NULL, PRIMARY KEY(since, user_id))"""


def parse_setting(value):
    """'2026-11-29:3' → (datetime 2026-11-29 00:00 UTC без пояса, 3). Пусто или ошибка — None."""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        date_part, days_part = text.split(":", 1)
        since = datetime.strptime(date_part.strip(), "%Y-%m-%d")
        days = int(days_part)
    except ValueError:
        logger.warning("COMPENSATE_DOWNTIME=%r: ожидается ГГГГ-ММ-ДД:дни — компенсация не выдана", text)
        return None
    return since, days


def _ended_between(user, since, now):
    """Что у человека закончилось за время простоя: 'subscription', 'free' или None."""
    from .access import free_end
    from .subscription import _parse_dt
    paid = _parse_dt(user["subscription_paid_until"]) if "subscription_paid_until" in user.keys() else None
    if paid is not None and since <= paid <= now:
        return "subscription"
    free = free_end(user)
    if free is not None and since <= free <= now:
        return "free"
    return None


def compensate(since, days, now=None):
    """Дарит `days` дней всем, у кого доступ закончился с `since` до `now`. Возвращает [(user_id, что закончилось)] выданных сейчас."""
    from .access import MODE_UNLIMITED, _row_mode, gift_days
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    key = since.strftime("%Y-%m-%d")
    conn = connect()
    try:
        conn.execute(SCHEMA)
        conn.commit()
        users = conn.execute("SELECT * FROM users WHERE COALESCE(banned,0)=0").fetchall()
        done = {r["user_id"] for r in conn.execute("SELECT user_id FROM downtime_compensation WHERE since=?", (key,)).fetchall()}
    finally:
        conn.close()
    given = []
    for user in users:
        uid = user["telegram_id"]
        if uid in done or _row_mode(user) == MODE_UNLIMITED:
            continue
        what = _ended_between(user, since, now)
        if what is None:
            continue
        result = gift_days(uid, days, admin_id=None)
        if isinstance(result, dict) and result.get("error"):
            if result["error"] != "unlimited":                  # «unlimited» — доступ у человека и так не ограничен, дарить нечего
                logger.warning("Компенсация простоя %s: %s", uid, result["error"])
            continue
        conn = connect()
        try:
            conn.execute("INSERT OR IGNORE INTO downtime_compensation(since, user_id, days, given_at) VALUES (?,?,?,?)",
                         (key, uid, int(days), now.strftime("%Y-%m-%d %H:%M:%S")))
            conn.commit()
        finally:
            conn.close()
        given.append((uid, what))
    return given


NOTICE_TEXT = ("Прости за перерыв: несколько дней ADAM был недоступен. Время, которое ты не мог пользоваться приложением, "
               "мы возвращаем — дарим {days} дн. доступа. Серия начнётся заново с первой отметки, привычки и история на месте 🙌")


async def run_on_start(bot, setting):
    """Вызывается из main.py при запуске: выдаёт компенсацию, пишет людям и админам. Сбой не мешает запуску бота."""
    parsed = parse_setting(setting)
    if parsed is None:
        return []
    since, days = parsed
    try:
        given = compensate(since, days)
    except Exception:
        logger.exception("Компенсация простоя не выдана")
        return []
    from keyboards import open_app_markup
    for uid, _what in given:
        try:
            await bot.send_message(uid, NOTICE_TEXT.format(days=days), parse_mode=None, reply_markup=open_app_markup())
        except Exception:
            logger.info("Не удалось сообщить о компенсации %s", uid)
    if given:
        from alerts import notify_admins
        subs = sum(1 for _, w in given if w == "subscription")
        try:
            await notify_admins(bot, f"Компенсация простоя с {since:%d.%m}: подарено по {days} дн. — {len(given)} чел. "
                                     f"(подписка закончилась у {subs}, бесплатный период — у {len(given) - subs}).")
        except Exception:
            pass
    logger.info("Компенсация простоя: %s чел.", len(given))
    return given
