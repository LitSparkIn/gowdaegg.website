from datetime import datetime, timezone
from typing import Optional
import uuid
from motor.motor_asyncio import AsyncIOMotorDatabase

from modules.sale_report.repository import SaleReportRepository
from modules.sale_report.models import SaleReportModel
from modules.sale_report.schemas import SaleReportSubmitRequest, SaleReportResponse
from core.exceptions import NotFoundException, BadRequestException
from core.timezone import get_ist_date, get_ist_now
import logging

logger = logging.getLogger(__name__)

class SaleReportService:
    """Service layer for Sale Report business logic."""
    
    def __init__(self, db: AsyncIOMotorDatabase):
        self.db = db
        self.repository = SaleReportRepository(db)
    
    def _get_today_date(self) -> str:
        """Get today's date in YYYY-MM-DD format (IST)"""
        return get_ist_date()
    
    async def submit_sale_report(self, salesman_id: str, request: SaleReportSubmitRequest, image_url: str = None) -> SaleReportResponse:
        """Submit a sale report for today"""
        today_date = self._get_today_date()
        if await self.db.daily_summaries.find_one({"date": today_date}, {"_id": 1}):
            raise BadRequestException("The Daily Summary has already been closed")
        
        # Check if multiple reports are allowed
        settings = await self.db.settings.find_one({"id": "global_settings"}, {"_id": 0, "allow_multiple_reports": 1})
        allow_multiple_reports = settings.get("allow_multiple_reports", False) if settings else False
        
        if not allow_multiple_reports:
            # Check if report already submitted for today (single report mode)
            existing_report = await self.repository.get_by_salesman_and_date(salesman_id, today_date)
            if existing_report:
                raise BadRequestException(f"Sale report already submitted for {today_date}. You can only submit one report per day.")
        
        # Get salesman details
        salesman = await self.db.salesmen.find_one({"id": salesman_id}, {"_id": 0})
        if not salesman:
            raise BadRequestException("Salesman not found")
        
        salesman_name = salesman.get("name", "Unknown")
        
        # Calculate derived fields
        remaining_crates = request.initial_crates - request.crates_sold - request.crates_damaged
        remaining_cash = request.cash_collected - request.expense
        
        now = get_ist_now()
        report_id = str(uuid.uuid4())
        
        report = SaleReportModel(
            id=report_id,
            salesman_id=salesman_id,
            salesman_name=salesman_name,
            report_date=today_date,
            initial_crates=request.initial_crates,
            crates_sold=request.crates_sold,
            crates_damaged=request.crates_damaged,
            remaining_crates=remaining_crates,
            cash_collected=request.cash_collected,
            expense=request.expense,
            food_expense=request.food_expense,
            diesel_expense=request.diesel_expense,
            other_expense=request.other_expense,
            remaining_cash=remaining_cash,
            cheque=request.cheque,
            online=request.online,
            return_tray=request.return_tray,
            comments=request.comments,
            image_url=image_url,
            denomination=request.denomination,
            submitted_at=now.isoformat()
        )
        
        load_query = {
            "salesman_id": salesman_id, "load_date": today_date,
            "report_submitted": {"$ne": True},
        }
        sales_query = {
            "salesman_id": salesman_id, "sale_date": today_date,
            "report_submitted": {"$ne": True},
        }
        batch_key = None
        if allow_multiple_reports:
            load_ids = [row["_id"] async for row in self.db.initial_loads.find(load_query, {"_id": 1}).sort("_id", 1)]
            sale_ids = [row["_id"] async for row in self.db.sales.find(sales_query, {"_id": 1}).sort("_id", 1)]
            if not load_ids and not sale_ids:
                raise BadRequestException("No new loading or sales activity to submit")
            batch_key = f"load:{load_ids[0]}" if load_ids else f"sale:{sale_ids[0]}"
            load_query["_id"] = {"$in": load_ids}
            sales_query["_id"] = {"$in": sale_ids}

        await self.repository.create(report, batch_key=batch_key)
        
        # Mark all non-submitted initial_loads and sales for this salesman today as submitted
        # This is the key part for "allow_multiple_reports" to work correctly
        await self.db.initial_loads.update_many(
            load_query,
            {
                "$set": {
                    "report_submitted": True,
                    "sale_report_id": report_id
                }
            }
        )
        
        await self.db.sales.update_many(
            sales_query,
            {
                "$set": {
                    "report_submitted": True,
                    "sale_report_id": report_id
                }
            }
        )
        
        # Auto-create cash transaction (excluding expenses)
        actual_cash = round(request.cash_collected - request.expense, 2)
        if actual_cash > 0:
            try:
                cash_txn = {
                    "id": str(uuid.uuid4()),
                    "date": today_date,
                    "type": "credit",
                    "amount": actual_cash,
                    "denomination": request.denomination,
                    "comments": f"Cash Submitted by {salesman_name}",
                    "source": "sale_report",
                    "source_id": report_id,
                    "created_by": salesman_name,
                    "created_at": now.isoformat()
                }
                await self.db.cash_transactions.insert_one(cash_txn)
            except Exception as e:
                logger.error(f"Error creating cash transaction: {str(e)}")
        
        return SaleReportResponse(**report.model_dump())
    
    async def get_salesman_reports(self, salesman_id: str) -> dict:
        """Get all sale reports for a salesman"""
        reports = await self.repository.get_all(salesman_id=salesman_id)
        count = await self.repository.get_count(salesman_id=salesman_id)
        
        return {
            "reports": [SaleReportResponse(**r).model_dump() for r in reports],
            "total_records": count
        }
    
    async def get_today_report(self, salesman_id: str) -> Optional[SaleReportResponse]:
        """Get today's sale report for a salesman"""
        today_date = self._get_today_date()
        report = await self.repository.get_by_salesman_and_date(salesman_id, today_date)
        if report:
            return SaleReportResponse(**report)
        return None
    
    async def get_all_reports_admin(
        self,
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        salesman_id: Optional[str] = None
    ) -> dict:
        """Get all sale reports for admin"""
        reports = await self.repository.get_all(
            from_date=from_date,
            to_date=to_date,
            salesman_id=salesman_id
        )
        count = await self.repository.get_count(
            from_date=from_date,
            to_date=to_date,
            salesman_id=salesman_id
        )
        
        return {
            "reports": [SaleReportResponse(**r).model_dump() for r in reports],
            "total_records": count
        }
    
    async def delete_report(self, report_id: str) -> bool:
        """Delete a sale report (admin only)"""
        report = await self.repository.get_by_id(report_id)
        if not report:
            raise NotFoundException(f"Sale report with id '{report_id}' not found")
        return await self.repository.delete(report_id)
