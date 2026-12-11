from datetime import time, timedelta

from core.timezone import get_ist_now


CUTOFF = time(23, 50)
SETTING = "daily_summary_auto_submit_enabled"


async def auto_close_enabled(db):
    config = await db.settings.find_one({"id": "global_settings"}, {SETTING: 1})
    return bool(config and config.get(SETTING))


async def payment_reporting_date(db, now):
    day = now.date()
    if now.time() >= CUTOFF and await auto_close_enabled(db):
        day += timedelta(days=1)
    while await db.daily_summaries.find_one({"date": day.isoformat()}, {"_id": 1}):
        day += timedelta(days=1)
    return day.isoformat()
