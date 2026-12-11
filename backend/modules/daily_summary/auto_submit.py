import asyncio
import logging

from fastapi import HTTPException
from core.daily_close import CUTOFF, auto_close_enabled
from core.exceptions import BadRequestException
from core.timezone import get_ist_now
from modules.daily_summary.routes import get_daily_summary, submit_daily_summary
from modules.sale_report.routes import admin_submit_sale_report
from modules.sale_report.schemas import AdminSaleReportSubmitRequest


logger = logging.getLogger(__name__)
SYSTEM_USER = {"sub": "daily-summary-auto-submit", "role": "superadmin"}


async def submit_if_open(db, date):
    if await db.daily_summaries.find_one({"date": date}, {"_id": 1}):
        return

    summary = await get_daily_summary(date=date, db=db, current_user=SYSTEM_USER)
    for salesman in summary["data"]["salesman_status"]["salesmen"]:
        if salesman["is_active_today"] and not salesman["submitted"]:
            try:
                await admin_submit_sale_report(
                    salesman_id=salesman["id"],
                    request=AdminSaleReportSubmitRequest(date=date),
                    db=db,
                    current_user=SYSTEM_USER,
                )
            except (BadRequestException, HTTPException):
                if not await db.sale_reports.find_one(
                    {"report_date": date, "salesman_id": salesman["id"]}, {"_id": 1}
                ):
                    raise

    try:
        await submit_daily_summary(date=date, db=db, current_user=SYSTEM_USER)
    except HTTPException:
        if not await db.daily_summaries.find_one({"date": date}, {"_id": 1}):
            raise


async def run_auto_submit(db):
    while True:
        try:
            now = get_ist_now()
            if now.time() >= CUTOFF and await auto_close_enabled(db):
                await submit_if_open(db, now.date().isoformat())
        except Exception:
            logger.exception("Automatic Daily Summary submission failed")
        await asyncio.sleep(15)
