import asyncio
import logging
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(__file__))

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import MenuButtonWebApp, MenuButtonDefault, WebAppInfo

from config import BOT_TOKEN, WEBAPP_URL, PORT, ADMIN_IDS
from db import create_tables, get_user, give_premium_admin, award_season_rewards, publish_release_notes
from db.bulk import preloaded          # пояса и настройки всех людей — двумя запросами на проход рассылки (11.11)
from bot_middlewares import edit_photo_fallback, log_outbox, retry_flood_control
from bot_style import royal_dress
from webapp.webapp_server import run_webapp
from logging_config import setup_logging
from scheduler import scheduler
from streak_scheduler import run_streak_rollover, run_streak_risk_notifications, run_streak_reengagement_notifications, run_weekly_streak_bonus, run_personal_record_notifications, run_rank_overtaken_notifications, run_pair_quest_notifications, run_rescue_notifications
from coach import (
    run_weekly_report,
    run_weekly_habit_analysis, run_monthly_habit_analysis, run_task_reminder_check,
    run_habit_checkpoint_10, run_habit_checkpoint_12, run_habit_checkpoint_17, run_habit_checkpoint_22,
    run_day_progress_check,
    run_week_start_ping, run_week_end_ping, run_month_start_ping, run_month_end_ping,
    run_planned_time_reminders,
    run_ai_welcome_nudge,
)
from onboarding_auto import run_auto_approve
from goal_feedback import run_goal_feedback
from morning_ping import run_morning_ping
from adam_proactive import run_adam_checkins
from referral_mailing import run_referral_mailing, run_referral_notices
from username_sync import run_username_sync
from abuse_alerts import run_abuse_alerts
from subscription_scheduler import run_trial_reminders
from subscription_flow import retry_failed_payments
from partner_scheduler import run_partner_jobs
from admin_digest_scheduler import run_admin_daily_digest, DIGEST_HOUR_UTC
from error_alert_scheduler import run_error_spike_check
from backups.backup import start_backup_scheduler, send_offsite_backup, send_code_archive
from middlewares.access_control import AccessControlMiddleware
from middlewares.usage import UsageMiddleware
from db import usage as usage_db
from analyst_scheduler import run_weekly_analyst
from channel_sync import run_channel_sync
from subscription_renewal import run_renewal_reminders

# ====================== ИМПОРТЫ ХЕНДЛЕРОВ ======================
from handlers.admin import router as admin_router
from handlers.calendar import router as calendar_router
from handlers.start import router as start_router
from handlers.onboarding import router as onboarding_router
from handlers.goals import router as goals_router
from handlers.payments import router as payments_router
from handlers.menu import router as menu_router
from handlers.profile import router as profile_router
from handlers.habits import router as habits_router
from handlers.ai import router as ai_router
from handlers.progress import router as progress_router
from handlers.settings import router as settings_router
from handlers.rating import router as rating_router
from handlers.shop import router as shop_router
from handlers.achievements import router as achievements_router
from handlers.daily import router as daily_router
from handlers.community import router as community_router
from handlers.plan_bot import router as plan_bot_router
from handlers.channel_join import router as channel_join_router
from handlers.fallback import router as fallback_router

# ====================== НАСТРОЙКА ЛОГГИРОВАНИЯ ======================
setup_logging()
logger = logging.getLogger("main")

# ====================== ИНИЦИАЛИЗАЦИЯ БД ======================
create_tables()
logger.info("✅ База данных подключена")

# «Что нового» про релиз: записи из db/changelog.py::RELEASE_NOTES добавляются
# в журнал один раз (по заголовку), повторные запуски ничего не дублируют.
for _title in publish_release_notes():
    logger.info("📰 Опубликована запись «Что нового»: %s", _title)

# Администраторы бота всегда получают Premium навсегда, без покупки.
# add_user() уже делает это для НОВЫХ пользователей (db/users.py
# _ensure_admin_premium) — здесь то же самое для админов, которые уже
# существуют в базе с прошлых запусков.
for _admin_id in ADMIN_IDS:
    if get_user(_admin_id):
        give_premium_admin(_admin_id)

# ====================== БЭКАПЫ ======================
start_backup_scheduler()

# ====================== ОСНОВНАЯ ФУНКЦИЯ ======================
async def main():
    # --- БОТ ---
    bot = Bot(
        token=BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML)
    )
    # Рассылки напоминаний (coach.py/streak_scheduler.py) проходят циклом по
    # всем пользователям — при flood control (429) от Telegram один повтор
    # с ожиданием retry_after надёжнее, чем терять сообщение и ждать
    # следующего тика планировщика. Работает для всех методов Bot API сразу.
    # Журнал отправок (db/outbox.py): что, кому, когда и какая рассылка отправила — видно в карточке человека в админке.
    # Первым (самым внешним): повтор после 429 внутри retry_flood_control не должен записываться как «не дошло» (прогон 11.11).
    bot.session.middleware(log_outbox)
    bot.session.middleware(retry_flood_control)
    # Оформление «Royal Gold» (bot_style.py, режим в админке): золотая шапка на длинных сообщениях тем, у кого оно включено; остальным ничего не меняется.
    bot.session.middleware(royal_dress)
    # Кнопка под фото-баннером правит «текст», которого у фото нет, — отвечаем новым сообщением (bot_middlewares.edit_photo_fallback).
    bot.session.middleware(edit_photo_fallback)

    # --- ДИСПЕТЧЕР ---
    dp = Dispatcher()

    # Middleware: учёт действий в боте для аналитики (первым, чтобы считались и заблокированные доступом), затем доступ
    dp.message.outer_middleware(UsageMiddleware())
    dp.callback_query.outer_middleware(UsageMiddleware())
    dp.message.outer_middleware(AccessControlMiddleware())
    dp.callback_query.outer_middleware(AccessControlMiddleware())

    # Роутеры
    dp.include_router(channel_join_router)          # заявки в закрытый канал (прогон 07.11)
    dp.include_router(admin_router)
    dp.include_router(shop_router)
    dp.include_router(calendar_router)
    dp.include_router(start_router)
    dp.include_router(onboarding_router)
    dp.include_router(goals_router)
    dp.include_router(payments_router)
    dp.include_router(menu_router)
    dp.include_router(profile_router)
    dp.include_router(habits_router)
    dp.include_router(ai_router)
    dp.include_router(progress_router)
    dp.include_router(settings_router)
    dp.include_router(rating_router)
    dp.include_router(achievements_router)
    dp.include_router(daily_router)
    dp.include_router(community_router)
    dp.include_router(plan_bot_router)
    dp.include_router(fallback_router)                 # строго последним: только текст, который никто выше не взял

    # --- ПЛАНИРОВЩИК ---
    # Счётчики использования (вызовы API и действия в боте) копятся в памяти — раз в минуту сбрасываем в базу (db/usage.py).
    scheduler.add_job(usage_db.flush, "interval", minutes=1, max_instances=1, coalesce=True)
    scheduler.add_job(usage_db.cleanup, "cron", hour=4, minute=10)        # раз в сутки убираем счётчики старше 180 дней
    from db import outbox as _outbox
    scheduler.add_job(_outbox.cleanup, "cron", hour=4, minute=15)          # журнал отправок — 30 дней
    scheduler.add_job(_outbox.flush, "interval", seconds=30, max_instances=1, coalesce=True)   # журнал пишется пачками
    scheduler.add_job(preloaded(run_task_reminder_check), "interval", minutes=15, args=[bot])
    # Своё время напоминания у привычки (habits.planned_time) — опционально,
    # молчит для тех, у кого не задано. Каждую минуту, как и остальные
    # job'ы, завязанные на точную локальную минуту пользователя.
    scheduler.add_job(preloaded(run_planned_time_reminders), "interval", minutes=1, args=[bot])
    # Контрольная точка проверяется каждую минуту и сама учитывает
    # локальный часовой пояс каждого пользователя. Это важно на Railway,
    # где timezone контейнера может отличаться от timezone пользователя.
    scheduler.add_job(preloaded(run_weekly_report), "interval", minutes=15, args=[bot])            # по местному времени человека (coach._local_due, 07.11)
    scheduler.add_job(preloaded(run_weekly_habit_analysis), "interval", minutes=15, args=[bot])
    # Roadmap #24: тот же разбор, но раз в месяц (1-го числа) — сдвинут по
    # минутам от run_month_start_ping (7:30), чтобы не бить по OpenAI и
    # Telegram API одним и тем же пользователям одновременно.
    scheduler.add_job(preloaded(run_monthly_habit_analysis), "interval", minutes=15, args=[bot])
    # Утреннее приветствие — в 06:00, не в 12:00/08:00 (промт п.12)
    scheduler.add_job(preloaded(run_morning_ping), "interval", minutes=1, args=[bot])
    scheduler.add_job(preloaded(run_goal_feedback), "interval", minutes=15, args=[bot])            # пн 10:00 по местному времени (09.11)
    scheduler.add_job(run_auto_approve, "interval", minutes=15, args=[bot])
    # Ударный режим работает по локальному времени каждого пользователя.
    # Rollover идёт каждую минуту и идемпотентно обрабатывает только тех,
    # у кого наступил новый локальный день.
    scheduler.add_job(run_streak_rollover, "interval", minutes=1)
    scheduler.add_job(preloaded(run_streak_risk_notifications), "interval", minutes=1, args=[bot])
    # Закрытый канал: серия сгорела или подписка кончилась — убрать (channel_sync.py). Без CLOSED_CHANNEL_ID ничего не делает.
    scheduler.add_job(run_channel_sync, "interval", minutes=15, args=[bot], max_instances=1, coalesce=True)
    # Конец оплаченного срока: за 7/3/1 день и в день окончания — продлить или включить автопродление; при автопродлении — честное
    # предупреждение за 3 дня и «не получилось продлить» (subscription_renewal.py).
    scheduler.add_job(preloaded(run_renewal_reminders), "interval", minutes=2, args=[bot], max_instances=1, coalesce=True)
    # Автоудаление неактивных (db/inactive_purge.py): выключено, пока не задан INACTIVE_PURGE_MONTHS; за 30 дней — предупреждение.
    from db.inactive_purge import run_inactive_purge
    scheduler.add_job(run_inactive_purge, "cron", hour=4, minute=40, args=[bot], max_instances=1, coalesce=True)
    # Возврат в ударный режим: 10:00 / 16:00 / 21:00 после срыва, затем
    # постепенно реже для тех, кто пропал надолго. Проверка каждую минуту
    # учитывает локальный час пользователя и останавливается после первого
    # выполненного действия в текущем дне.
    scheduler.add_job(preloaded(run_streak_reengagement_notifications), "interval", minutes=1, args=[bot])
    scheduler.add_job(preloaded(run_weekly_streak_bonus), "interval", minutes=1, args=[bot])
    # Улучшение #49: в 9:00 по локальному времени — мотивирующий пуш тем, кто
    # на 1 день короче своего же исторического рекорда серии.
    scheduler.add_job(preloaded(run_personal_record_notifications), "interval", minutes=1, args=[bot])
    # Улучшение #40: раз в сутки (8:00 UTC) — кого обогнали в сезонном рейтинге.
    scheduler.add_job(preloaded(run_rank_overtaken_notifications), "interval", minutes=1, args=[bot])
    # Парное задание: засчёт цели, набранной через бота, и вечернее напоминание
    # в последний день окна (db/pair_quests.py).
    scheduler.add_job(preloaded(run_pair_quest_notifications), "interval", minutes=1, args=[bot])
    # Серия друга погасла, но её ещё можно вернуть — пуш друзьям (db/rescue.py, как «восстановить дружеский забег» в Duolingo).
    scheduler.add_job(preloaded(run_rescue_notifications), "interval", minutes=5, args=[bot], max_instances=1, coalesce=True)
    # Раздача наград топ-3 сезона 1-го числа (см. db/seasons.py::award_season_rewards)
    # была определена, но нигде не вызывалась — реальный пробел, найденный
    # попутно при работе над #40, чинится тем же коммитом.
    scheduler.add_job(award_season_rewards, "cron", day=1, hour=6, minute=0)

    # --- Умные напоминания ---
    # Не больше 5 напоминаний по привычкам в день (решение владельца 05.11): точка 10:00 — только группе «7» эксперимента
    # «до 5 или до 7» (db/reminder_experiment.py, флаг reminders_7). Пока флаг выключен, она никому не уходит.
    scheduler.add_job(preloaded(run_habit_checkpoint_10), "interval", minutes=1, args=[bot])
    # 12:00 — дневная проверка привычек. Отдельные 2-часовые пинги по привычкам
    # отключены: здесь одно сводное сообщение только по невыполненным привычкам.
    scheduler.add_job(preloaded(run_habit_checkpoint_12), "interval", minutes=1, args=[bot])
    # 17:00 и 22:00 — закрывают дыру между 12:00 и 23:00 risk-уведомлением:
    # то молчит, если за день закрыта хотя бы одна привычка из нескольких.
    scheduler.add_job(preloaded(run_habit_checkpoint_17), "interval", minutes=1, args=[bot])
    scheduler.add_job(preloaded(run_habit_checkpoint_22), "interval", minutes=1, args=[bot])
    scheduler.add_job(preloaded(run_day_progress_check), "interval", minutes=1, args=[bot])
    # 19:00 — единая сверка главной + второстепенных задач.
    # Разовое приглашение начать диалог с ADAM — 4-30 минут после
    # регистрации, только если человек так и не написал ему ни разу.
    scheduler.add_job(preloaded(run_ai_welcome_nudge), "interval", minutes=1, args=[bot])
    # «Адам пишет первым» (adam_proactive.py): в случайный момент окон 14:00–16:30 и 19:30–21:30 по местному времени человека
    # решает, нужно ли сообщение (отстаёт от своего темпа / итог вечера / чатовый день), и шлёт его. Раскатка — флаг adam_checkin.
    scheduler.add_job(preloaded(run_adam_checkins), "interval", minutes=3, args=[bot], max_instances=1, coalesce=True)
    # «Позови друга» (referral_mailing.py): новичкам на 2-й/4-й/6-й день в обеденное окно по местному времени, плюс уведомления о наградах,
    # выплаченных после первой отметки друга. Выключатель — флаг referral_mailing.
    scheduler.add_job(preloaded(run_referral_mailing), "interval", minutes=5, args=[bot], max_instances=1, coalesce=True)
    scheduler.add_job(run_referral_notices, "interval", minutes=2, args=[bot], max_instances=1, coalesce=True)
    # Сверка Telegram-ников (username_sync.py): раз в сутки ночью бот спрашивает у Telegram ник тех, кого не проверяли 7 дней.
    scheduler.add_job(run_username_sync, "cron", hour=4, minute=20, args=[bot], max_instances=1, coalesce=True)
    # Накрутка наград (db/habit_guard.py): новые подозрения уходят админам одним сообщением.
    scheduler.add_job(run_abuse_alerts, "interval", minutes=3, args=[bot], max_instances=1, coalesce=True)

    # --- Промт п.8: начало/конец недели и месяца ---
    scheduler.add_job(preloaded(run_week_start_ping), "interval", minutes=15, args=[bot])            # все четыре — по местному времени (07.11)
    scheduler.add_job(preloaded(run_week_end_ping), "interval", minutes=15, args=[bot])
    scheduler.add_job(preloaded(run_month_start_ping), "interval", minutes=15, args=[bot])
    scheduler.add_job(preloaded(run_month_end_ping), "interval", minutes=15, args=[bot])

    # --- Пром 13: напоминания триала → подписки (сам гейт по умолчанию
    # выключен, см. config.SUBSCRIPTION_GATE_ENABLED) ---
    scheduler.add_job(preloaded(run_trial_reminders), "interval", minutes=1, args=[bot])
    # Деньги получены, а начисление упало (ТЗ 28.10 §19): повторяем начисление и сообщаем, когда получилось.
    scheduler.add_job(retry_failed_payments, "interval", minutes=3, args=[bot])
    scheduler.add_job(run_partner_jobs, "interval", minutes=5, args=[bot])

    # Ежедневная проактивная сводка админам (DAU, ошибки за 24ч, расход
    # AI-квоты против общего потолка, воронки, конверсия подписки) — не
    # ждём, пока кто-то сам зайдёт в /admin → "Статистика".
    scheduler.add_job(run_admin_daily_digest, "cron", hour=DIGEST_HOUR_UTC, minute=0, args=[bot])

    # Еженедельный разбор ИИ-аналитика (db/analyst.py): понедельник 06:30 UTC (09:30 МСК) — читает цифры, помнит прошлые выводы, шлёт выжимку админам.
    scheduler.add_job(run_weekly_analyst, "cron", day_of_week="mon", hour=6, minute=30, args=[bot])

    # Реалтайм-алерт при всплеске ошибок — не ждём до утренней сводки.
    scheduler.add_job(run_error_spike_check, "interval", minutes=10, args=[bot])

    # Раз в сутки — свежая копия БД за пределы Railway volume, админу в Telegram
    # (см. backups/backup.py::send_offsite_backup): 05:00 UTC, вне пиковых job'ов.
    # Раньше уходила раз в неделю — при потере тома терялась до недели данных.
    scheduler.add_job(send_offsite_backup, "cron", hour=5, minute=0, args=[bot], max_instances=1, coalesce=True)
    # Архив кода — вторая копия кода вне GitHub (backups/backup.py::send_code_archive): проверка каждый день, уходит раз в 7 дней.
    scheduler.add_job(send_code_archive, "cron", hour=5, minute=20, args=[bot], max_instances=1, coalesce=True)
    # И через две минуты после каждого запуска процесса — но только если за последние
    # 20 часов копия не уходила (отметка лежит на томе): после простоя или деплоя
    # копия не ждёт утра, а серия перезапусков не засыпает админа файлами.
    scheduler.add_job(
        send_offsite_backup, "date", run_date=datetime.now(timezone.utc) + timedelta(minutes=2),
        args=[bot], kwargs={"min_interval_hours": 20},
    )

    scheduler.start()
    logger.info("✅ Планировщик запущен")

    # --- КНОПКА MINIAPP ---
    if WEBAPP_URL:
        await bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(
                text="Открыть ADAM",
                web_app=WebAppInfo(url=WEBAPP_URL)
            )
        )
        logger.info(f"✅ MiniApp кнопка установлена: {WEBAPP_URL}")
    else:
        await bot.set_chat_menu_button(menu_button=MenuButtonDefault())
        logger.warning("⚠️ WEBAPP_URL не задан — кнопка MiniApp не установлена")

    # --- ЗАПУСК ВЕБ-СЕРВЕРА ---
    logger.info("🌐 Запуск веб-сервера...")
    try:
        web_runner = await run_webapp(PORT, bot)
        logger.info(f"✅ Веб-сервер запущен на порту {PORT}")
    except Exception:
        # Прогон 09.11: без веб-сервера не работают Mini App и вебхуки оплаты. Падаем, чтобы Railway перезапустил процесс,
        # а не продолжали жить «наполовину», когда этого никто не заметит.
        logger.exception("❌ Ошибка запуска веб-сервера — останавливаю процесс")
        raise

    # --- СТАРТОВОЕ СООБЩЕНИЕ ---
    print("\n" + "=" * 50)
    print("🤖 Project ADAM v1.0")
    print("✅ База данных подключена")
    print("✅ Планировщик запущен")
    print(f"🌐 Веб-сервер: порт {PORT}" + (f" ({WEBAPP_URL})" if WEBAPP_URL else ""))
    print("🚀 Бот успешно запущен")
    print("=" * 50 + "\n")
    logger.info("🚀 Бот успешно запущен")

    # Компенсация простоя (db/downtime.py): переменная COMPENSATE_DOWNTIME="ГГГГ-ММ-ДД:дни" — один раз дарит дни тем, у кого доступ
    # закончился, пока сервер стоял. Фоном: запуск бота не ждёт рассылки уведомлений.
    if os.getenv("COMPENSATE_DOWNTIME", "").strip():
        from db.downtime import run_on_start as _compensate_downtime
        asyncio.create_task(_compensate_downtime(bot, os.getenv("COMPENSATE_DOWNTIME")))

    # --- ЗАПУСК ПОЛЛИНГА ---
    try:
        await dp.start_polling(bot)
    finally:
        if web_runner:
            await web_runner.cleanup()
            logger.info("🛑 Веб-сервер остановлен")

# ====================== ТОЧКА ВХОДА ======================
if __name__ == "__main__":
    asyncio.run(main())