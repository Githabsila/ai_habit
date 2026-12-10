"""
Компенсация простоя (10.12, db/downtime.py): тем, у кого триал или подписка закончились, пока сервер стоял, — подарочные дни,
один раз; тех, у кого всё закончилось ДО простоя или ещё идёт, не трогаем.
"""
import itertools
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from db import add_user, get_user
from db.core import connect
from db import downtime

_counter = itertools.count(877_000_000, 100)
NOW = datetime.now(timezone.utc).replace(tzinfo=None)
SINCE = NOW - timedelta(days=11)


@pytest.fixture(autouse=True)
def _gate(monkeypatch):
    """Как на проде: общий гейт подписки включён — без него закончившаяся подписка ничего не закрывает и дарить нечего."""
    import config
    monkeypatch.setattr(config, "SUBSCRIPTION_GATE_ENABLED", True)
    monkeypatch.setattr(config, "SUBSCRIPTION_GATE_CUTOVER", "all")


@pytest.fixture
def uid():
    return next(_counter)


def _user(uid_, **cols):
    add_user(uid_, f"d{uid_}", "Аня")
    conn = connect()
    try:
        for k, v in cols.items():
            conn.execute(f"UPDATE users SET {k}=? WHERE telegram_id=?", (v, uid_))
        conn.commit()
    finally:
        conn.close()
    return uid_


def _iso(dt):
    return dt.isoformat()


def test_parse_setting():
    assert downtime.parse_setting("2026-11-29:3") == (datetime(2026, 11, 29), 3)
    assert downtime.parse_setting("") is None and downtime.parse_setting("вчера") is None


def test_gifts_only_those_whose_access_ended_during_the_downtime_and_only_once(uid):
    sub_ended = _user(uid, subscription_paid_until=_iso(NOW - timedelta(days=5)), access_mode="open")
    trial_ended = _user(uid + 1, access_mode="trial", trial_started_at=_iso(NOW - timedelta(days=8)),
                        trial_ends_at=_iso(NOW - timedelta(days=5)), trial_tz="UTC")
    before = _user(uid + 2, subscription_paid_until=_iso(NOW - timedelta(days=40)))           # закончилось задолго до простоя
    active = _user(uid + 3, subscription_paid_until=_iso(NOW + timedelta(days=10)))            # ещё идёт
    banned = _user(uid + 4, subscription_paid_until=_iso(NOW - timedelta(days=3)), banned=1)

    given = {u for u, _ in downtime.compensate(SINCE, 3, now=NOW)}
    assert {sub_ended, trial_ended} <= given
    assert not given & {before, active, banned}
    until = get_user(trial_ended)["access_until"]
    assert until and datetime.fromisoformat(str(until)) > NOW + timedelta(days=2), "три дня доступа с сегодняшнего дня"
    again = {u for u, _ in downtime.compensate(SINCE, 3, now=NOW)}
    assert not again & {sub_ended, trial_ended}, "повторный запуск ничего не добавляет"


async def test_run_on_start_writes_to_people_and_admins(uid, monkeypatch):
    import alerts
    _user(uid, subscription_paid_until=_iso(datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=2)))
    admins = AsyncMock()
    monkeypatch.setattr(alerts, "notify_admins", admins)
    bot = SimpleNamespace(send_message=AsyncMock())
    since = (datetime.now(timezone.utc) - timedelta(days=11)).strftime("%Y-%m-%d")
    given = await downtime.run_on_start(bot, f"{since}:3")
    assert uid in {u for u, _ in given}
    assert any(c.args[0] == uid and "дарим 3 дн." in c.args[1] for c in bot.send_message.await_args_list)
    admins.assert_awaited()
