from datetime import datetime, timezone
from typing import Optional
import uuid
import asyncio
import logging
from motor.motor_asyncio import AsyncIOMotorDatabase

from modules.sales.repository import SaleRepository
from modules.sales.models import SaleModel
from modules.sales.schemas import SaleCreateRequest, SaleUpdateRequest, SaleResponse, SaleWithDetailsResponse
from core.exceptions import NotFoundException, BadRequestException
from core.timezone import get_ist_date, get_ist_time, get_ist_now
from modules.settings.notification_service import NotificationService

logger = logging.getLogger(__name__)

class SaleService:
    """Service layer for Sale business logic."""
    
    def __init__(self, db: AsyncIOMotorDatabase):
        self.db = db
        self.repository = SaleRepository(db)
    
    def _get_today_date(self) -> str:
        """Get today's date in YYYY-MM-DD format (IST)"""
        return get_ist_date()
    
    async def _check_sale_report_submitted(self, salesman_id: str, date: str) -> bool:
        """Check if sale report has been submitted for the given date"""
        # First check if multiple reports are allowed
        settings = await self.db.settings.find_one({"id": "global_settings"}, {"_id": 0, "allow_multiple_reports": 1})
        if settings and settings.get("allow_multiple_reports", False):
            return False  # Allow sales even if report submitted
        
        report = await self.db.sale_reports.find_one(
            {"salesman_id": salesman_id, "report_date": date},
            {"_id": 0, "id": 1}
        )
        return report is not None
    
    async def _get_salesman_remaining_crates(self, salesman_id: str, today_date: str) -> int:
        """Get the remaining crates for a salesman for today (only non-submitted records)"""
        # Get total crates loaded today (only non-submitted)
        load_pipeline = [
            {"$match": {
                "salesman_id": salesman_id, 
                "load_date": today_date,
                "$or": [
                    {"report_submitted": False},
                    {"report_submitted": {"$exists": False}}
                ]
            }},
            {"$group": {"_id": None, "total": {"$sum": "$initial_crates"}}}
        ]
        load_result = await self.db.initial_loads.aggregate(load_pipeline).to_list(1)
        total_loaded = load_result[0]["total"] if load_result else 0
        
        # Get total crates sold today (only non-submitted)
        sale_pipeline = [
            {"$match": {
                "salesman_id": salesman_id, 
                "sale_date": today_date,
                "$or": [
                    {"report_submitted": False},
                    {"report_submitted": {"$exists": False}}
                ]
            }},
            {"$group": {"_id": None, "total": {"$sum": "$crates"}}}
        ]
        sale_result = await self.db.sales.aggregate(sale_pipeline).to_list(1)
        total_sold = sale_result[0]["total"] if sale_result else 0
        
        return total_loaded - total_sold
    
    async def create_sale(self, salesman_id: str, request: SaleCreateRequest, image_url: str = None) -> SaleResponse:
        """Create a new sale and update shop's dues and tray balance"""
        today_date = self._get_today_date()
        
        # Check if sale report already submitted for today
        if await self._check_sale_report_submitted(salesman_id, today_date):
            raise BadRequestException("Cannot add sale. Sale report has already been submitted for today.")
        
        # Check if salesman has enough crates remaining
        remaining_crates = await self._get_salesman_remaining_crates(salesman_id, today_date)
        if remaining_crates < request.crates:
            raise BadRequestException(
                f"Not enough crates left for sale. Available: {remaining_crates}, Requested: {request.crates}"
            )
        
        # Verify shop exists and get current data
        shop = await self.db.shops.find_one({"id": request.shop_id}, {"_id": 0})
        if not shop:
            raise BadRequestException(f"Shop with id '{request.shop_id}' does not exist")
        
        # Get shop's current tray balance and dues
        previous_tray_balance = shop.get("tray_balance", 0)
        
        # Calculate new tray balance: (old balance + crates) - return_tray
        new_tray_balance = (previous_tray_balance + request.crates) - request.return_tray
        
        # Current dues after this transaction = pending_amount
        current_dues = request.pending_amount
        
        now = get_ist_now()
        sale_date = now.strftime("%Y-%m-%d")
        sale_time = now.strftime("%H:%M:%S")
        
        # Determine transaction type: Sale if crates > 0, else Collection
        transaction_type = "Sale" if request.crates > 0 else "Collection"
        
        sale = SaleModel(
            id=str(uuid.uuid4()),
            salesman_id=salesman_id,
            shop_id=request.shop_id,
            shop_name=shop.get("name", "Unknown"),
            crates=request.crates,
            price=request.price,
            order_amount=request.order_amount,
            shop_previous_dues=request.shop_previous_dues,
            total_amount=request.total_amount,
            collected_amount=request.collected_amount,
            pending_amount=request.pending_amount,
            payment_type=request.payment_type,
            return_tray=request.return_tray,
            previous_tray_balance=previous_tray_balance,
            current_tray_balance=new_tray_balance,
            current_dues=current_dues,
            transaction_type=transaction_type,
            image_url=image_url,
            sale_date=sale_date,
            sale_time=sale_time,
            created_at=now.isoformat(),
            report_submitted=False  # Flag to track if this sale is part of a submitted report
        )
        
        # Save the sale
        await self.repository.create(sale)

        # Customer push notifications are non-blocking and never affect the sale.
        try:
            from modules.customer.notifications import CustomerNotificationService
            asyncio.create_task(
                CustomerNotificationService.send_transaction_push(self.db, sale.model_dump())
            )
        except Exception as e:
            logger.error(f"Unable to schedule customer push notification: {str(e)}")
        
        # Update shop's tray balance and previous_dues
        await self.db.shops.update_one(
            {"id": request.shop_id},
            {
                "$set": {
                    "tray_balance": new_tray_balance,
                    "previous_dues": current_dues,
                    "updated_at": now.isoformat()
                }
            }
        )
        
        # Send notifications based on settings (non-blocking)
        shop_phone = shop.get("phone", "")
        if shop_phone:
            # Format datetime for notifications
            transaction_datetime = now.isoformat()
            order_date = now.strftime("%d %b %Y %I:%M %p")
            
            # Run notifications in background (don't block the response)
            asyncio.create_task(
                self._send_notifications(
                    phone=shop_phone,
                    crates=request.crates,
                    price=request.price,
                    order_amount=request.order_amount,
                    previous_dues=request.shop_previous_dues,
                    total_amount=request.total_amount,
                    collected_amount=request.collected_amount,
                    pending_amount=request.pending_amount,
                    payment_type=request.payment_type,
                    tray_balance=new_tray_balance,
                    transaction_datetime=transaction_datetime,
                    order_date=order_date
                )
            )
        
        return SaleResponse(**sale.model_dump())
    
    async def _send_notifications(
        self,
        phone: str,
        crates: int,
        price: float,
        order_amount: float,
        previous_dues: float,
        total_amount: float,
        collected_amount: float,
        pending_amount: float,
        payment_type: str,
        tray_balance: int,
        transaction_datetime: str,
        order_date: str
    ):
        """Send WhatsApp and/or SMS notifications based on settings"""
        try:
            # Get settings
            settings = await self.db.settings.find_one({"id": "global_settings"}, {"_id": 0})
            
            if not settings:
                logger.info("No settings found, skipping notifications")
                return
            
            whatsapp_enabled = settings.get("whatsapp_enabled", False)
            sms_enabled = settings.get("sms_enabled", False)
            
            if not whatsapp_enabled and not sms_enabled:
                logger.info("Both WhatsApp and SMS are disabled, skipping notifications")
                return
            
            # Send WhatsApp if enabled
            if whatsapp_enabled:
                whatsapp_token = settings.get("whatsapp_api_token")
                if whatsapp_token:
                    whatsapp_template = settings.get("whatsapp_template_id", "gowda_egg_wa_template")
                    phone_number_id = settings.get("whatsapp_phone_number_id", "1462320893620831")
                    image_url = settings.get("whatsapp_header_image_url", "https://litspark.solutions/litspark-logo.png")
                    
                    result = await NotificationService.send_whatsapp(
                        phone=phone,
                        crates=crates,
                        price=price,
                        order_amount=order_amount,
                        previous_dues=previous_dues,
                        total_amount=total_amount,
                        collected_amount=collected_amount,
                        pending_amount=pending_amount,
                        payment_type=payment_type,
                        tray_balance=tray_balance,
                        sale_datetime=transaction_datetime,
                        template_id=whatsapp_template,
                        api_token=whatsapp_token,
                        phone_number_id=phone_number_id,
                        image_url=image_url
                    )
                    logger.info(f"WhatsApp result: {result}")
                else:
                    logger.warning("WhatsApp enabled but no API token configured")
            
            # Send SMS if enabled
            if sms_enabled:
                msg91_auth_key = settings.get("msg91_auth_key")
                msg91_template_id = settings.get("msg91_template_id")
                
                if msg91_auth_key and msg91_template_id:
                    result = await NotificationService.send_sms(
                        phone=phone,
                        order_date=order_date,
                        crates=crates,
                        price=price,
                        order_amount=order_amount,
                        previous_dues=previous_dues,
                        total_amount=total_amount,
                        collected_amount=collected_amount,
                        pending_amount=pending_amount,
                        payment_type=payment_type,
                        tray_balance=tray_balance,
                        auth_key=msg91_auth_key,
                        template_id=msg91_template_id
                    )
                    logger.info(f"SMS result: {result}")
                else:
                    logger.warning("SMS enabled but MSG91 credentials not configured")
                    
        except Exception as e:
            logger.error(f"Error sending notifications: {str(e)}")
    
    async def get_salesman_sales_today(self, salesman_id: str) -> dict:
        """Get all sales for a salesman for today (only non-submitted)"""
        today_date = self._get_today_date()
        
        # Only get non-submitted sales
        sales = await self.repository.get_by_salesman_today(salesman_id, today_date, only_non_submitted=True)
        
        # Calculate totals
        total_crates = sum(s["crates"] for s in sales)
        total_collected = sum(s["collected_amount"] for s in sales)
        total_pending = sum(s["pending_amount"] for s in sales)
        total_return_tray = sum(s["return_tray"] for s in sales)
        
        # Get salesman name once
        salesman = await self.db.salesmen.find_one({"id": salesman_id}, {"_id": 0, "name": 1})
        salesman_name = salesman.get("name", "Unknown") if salesman else "Unknown"
        
        # Add transaction_type, shop_tray_balance, and salesman_name for each sale
        enriched_sales = []
        for s in sales:
            sale_data = dict(s)
            if "transaction_type" not in sale_data:
                sale_data["transaction_type"] = "Sale" if sale_data["crates"] > 0 else "Collection"
            
            # Add salesman_name
            sale_data["salesman_name"] = salesman_name
            
            # Fetch current shop tray balance
            shop = await self.db.shops.find_one({"id": sale_data["shop_id"]}, {"_id": 0, "tray_balance": 1})
            sale_data["shop_tray_balance"] = shop.get("tray_balance", 0) if shop else 0
            
            enriched_sales.append(SaleResponse(**sale_data).model_dump())
        
        return {
            "total": {
                "date": today_date,
                "sale_count": len(sales),
                "total_crates": total_crates,
                "total_collected": total_collected,
                "total_pending": total_pending,
                "total_return_tray": total_return_tray
            },
            "sales": enriched_sales
        }
    
    async def get_sale_report(self, salesman_id: str, report_date: Optional[str] = None) -> dict:
        """
        Get sale report for a salesman for a specific date.
        Returns: Total Initial Load, Total Sold, Remaining Crates, Return Trays,
                 Total Cash, Cheque, Online, Bill, and whether report is submitted.
        For today's date with allow_multiple_reports, only non-submitted records are included.
        """
        target_date = report_date or self._get_today_date()
        today_date = self._get_today_date()
        
        # Check if multiple reports are allowed
        settings = await self.db.settings.find_one({"id": "global_settings"}, {"_id": 0, "allow_multiple_reports": 1})
        allow_multiple_reports = settings.get("allow_multiple_reports", False) if settings else False
        
        # Check if sale report already submitted for the target date
        is_report_submitted = await self._check_sale_report_submitted(salesman_id, target_date)
        
        # For today with allow_multiple_reports, only count non-submitted records
        # For historical dates, count all records
        filter_non_submitted = allow_multiple_reports and target_date == today_date
        
        # Build the match query
        load_match = {"salesman_id": salesman_id, "load_date": target_date}
        sales_match = {"salesman_id": salesman_id, "sale_date": target_date}
        
        if filter_non_submitted:
            non_submitted_filter = {"$or": [{"report_submitted": False}, {"report_submitted": {"$exists": False}}]}
            load_match.update(non_submitted_filter)
            sales_match.update(non_submitted_filter)
        
        # Get total initial load for the date
        load_pipeline = [
            {"$match": load_match},
            {"$group": {"_id": None, "total": {"$sum": "$initial_crates"}}}
        ]
        load_result = await self.db.initial_loads.aggregate(load_pipeline).to_list(1)
        total_initial_load = load_result[0]["total"] if load_result else 0
        
        # Get sales data for the date with payment breakdown
        sales_pipeline = [
            {"$match": sales_match},
            {"$group": {
                "_id": None,
                "total_sold": {"$sum": "$crates"},
                "total_return_tray": {"$sum": "$return_tray"},
                "total_cash": {"$sum": {"$cond": [{"$eq": ["$payment_type", "Cash"]}, "$collected_amount", 0]}},
                "total_cheque": {"$sum": {"$cond": [{"$eq": ["$payment_type", "Cheque"]}, "$collected_amount", 0]}},
                "total_online": {"$sum": {"$cond": [{"$in": ["$payment_type", ["UPI", "Online"]]}, "$collected_amount", 0]}},
                "total_bill": {"$sum": {"$cond": [{"$eq": ["$payment_type", "Bill"]}, "$collected_amount", 0]}}
            }}
        ]
        sales_result = await self.db.sales.aggregate(sales_pipeline).to_list(1)
        
        if sales_result:
            total_sold = sales_result[0].get("total_sold", 0)
            total_return_tray = sales_result[0].get("total_return_tray", 0)
            total_cash = sales_result[0].get("total_cash", 0)
            total_cheque = sales_result[0].get("total_cheque", 0)
            total_online = sales_result[0].get("total_online", 0)
            total_bill = sales_result[0].get("total_bill", 0)
        else:
            total_sold = 0
            total_return_tray = 0
            total_cash = 0
            total_cheque = 0
            total_online = 0
            total_bill = 0
        
        remaining_crates = total_initial_load - total_sold
        
        # For allow_multiple_reports mode, is_report_submitted should be false if there are non-submitted records
        if allow_multiple_reports and target_date == today_date:
            is_report_submitted = False  # Always allow new submissions in multiple reports mode
        
        return {
            "date": target_date,
            "total_initial_load": total_initial_load,
            "total_sold": total_sold,
            "remaining_crates": remaining_crates,
            "return_trays": total_return_tray,
            "total_cash": total_cash,
            "total_cheque": total_cheque,
            "total_online": total_online,
            "total_bill": total_bill,
            "is_report_submitted": is_report_submitted
        }
    
    async def get_all_sales_admin(
        self,
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        salesman_id: Optional[str] = None,
        shop_id: Optional[str] = None,
        transaction_type: Optional[str] = None,
        payment_type: Optional[str] = None,
        route_id: Optional[str] = None,
        has_image: Optional[str] = None,
        page: int = 1,
        limit: int = 50
    ) -> dict:
        """Get all sales for admin with details and pagination"""
        skip = (page - 1) * limit
        
        # If route_id is provided, first get all salesman IDs for that route
        filtered_salesman_ids = None
        route_shop_ids = None
        if route_id and transaction_type in {"Payment", "Refund", "PaymentActivity"}:
            shops = self.db.shops.find({"route_id": route_id}, {"_id": 0, "id": 1})
            route_shop_ids = [shop["id"] async for shop in shops]
        elif route_id:
            salesmen_cursor = self.db.salesmen.find({"route_id": route_id}, {"id": 1, "_id": 0})
            salesmen_list = await salesmen_cursor.to_list(1000)
            filtered_salesman_ids = [s["id"] for s in salesmen_list]
            if not filtered_salesman_ids:
                # No salesmen found for this route, return empty result
                return {
                    "sales": [],
                    "total_records": 0,
                    "total_crates": 0,
                    "total_order_amount": 0,
                    "total_collected": 0,
                    "total_pending": 0,
                    "total_return_tray": 0,
                    "page": page,
                    "limit": limit,
                    "total_pages": 0
                }
        
        # Get total count first (for pagination info)
        total_count = await self.repository.get_count(
            from_date=from_date,
            to_date=to_date,
            salesman_id=salesman_id,
            shop_id=shop_id,
            transaction_type=transaction_type,
            payment_type=payment_type,
            has_image=has_image,
            route_shop_ids=route_shop_ids,
        )
        
        # Get paginated sales
        sales = await self.repository.get_all(
            skip=skip,
            limit=limit,
            from_date=from_date,
            to_date=to_date,
            salesman_id=salesman_id,
            shop_id=shop_id,
            transaction_type=transaction_type,
            payment_type=payment_type,
            has_image=has_image,
            route_shop_ids=route_shop_ids,
        )
        
        # Filter by route_id if provided (via salesman's route)
        if filtered_salesman_ids is not None:
            sales = [s for s in sales if s["salesman_id"] in filtered_salesman_ids]
            # Get count of filtered sales for proper totals
            total_count = len(sales)
        
        # Get totals for the ENTIRE filtered dataset (not just current page)
        totals = await self.repository.get_totals(
            from_date=from_date,
            to_date=to_date,
            salesman_id=salesman_id,
            shop_id=shop_id,
            transaction_type=transaction_type,
            payment_type=payment_type,
            has_image=has_image,
            route_shop_ids=route_shop_ids,
        )
        
        # Calculate total pages
        total_pages = (total_count + limit - 1) // limit if total_count > 0 else 0
        
        # Enrich with details
        legacy_refund_keys = [
            sale["id"].removeprefix("upi-refund-")
            for sale in sales
            if sale.get("source") == "ICICI_UPI_REFUND" and "refund_reason" not in sale
        ]
        refund_reasons = {}
        if legacy_refund_keys:
            refunds = self.db.recorded_payment_refunds.find(
                {"_id": {"$in": legacy_refund_keys}}, {"reason": 1}
            )
            refund_reasons = {refund["_id"]: refund.get("reason") async for refund in refunds}
        enriched_sales = []
        for sale in sales:
            salesman_id = sale.get("salesman_id")
            salesman = await self.db.salesmen.find_one({"id": salesman_id}, {"_id": 0}) if salesman_id else None
            shop = await self.db.shops.find_one({"id": sale["shop_id"]}, {"_id": 0})
            
            salesman_name = (salesman or {}).get("name", "Unknown") if salesman_id else None
            shop_name = shop.get("name", "Unknown") if shop else "Unknown"
            shop_phone = shop.get("phone", "") if shop else ""
            credit_threshold = shop.get("credit_threshold", 0.0) if shop else 0.0
            
            # Get route from shop (not salesman)
            route_name = ""
            if shop and shop.get("route_id"):
                route = await self.db.routes.find_one({"id": shop["route_id"]}, {"_id": 0})
                if route:
                    route_name = route.get("route_name", "")
            
            enriched_sales.append(SaleWithDetailsResponse(
                id=sale["id"],
                salesman_id=sale["salesman_id"],
                salesman_name=salesman_name,
                shop_id=sale["shop_id"],
                shop_name=shop_name,
                shop_phone=shop_phone,
                route_name=route_name,
                crates=sale["crates"],
                price=sale["price"],
                order_amount=sale["order_amount"],
                shop_previous_dues=sale["shop_previous_dues"],
                total_amount=sale["total_amount"],
                collected_amount=sale["collected_amount"],
                pending_amount=sale["pending_amount"],
                payment_type=sale["payment_type"],
                return_tray=sale["return_tray"],
                previous_tray_balance=sale.get("previous_tray_balance", 0),
                current_tray_balance=sale.get("current_tray_balance", 0),
                current_dues=sale.get("current_dues", sale["pending_amount"]),
                transaction_type="Refund" if sale.get("source") == "ICICI_UPI_REFUND" else sale.get(
                    "transaction_type", "Sale" if sale["crates"] > 0 else "Collection"
                ),
                image_url=sale.get("image_url"),
                sale_date=sale["sale_date"],
                sale_time=sale.get("sale_time", "00:00:00"),
                created_at=sale["created_at"],
                credit_threshold=credit_threshold,
                source=sale.get("source"),
                refunded_cents=sale.get("refunded_cents", 0),
                refund_mode=sale.get("refund_mode"),
                bank_reference=sale.get("bank_reference"),
                refund_reason=sale.get("refund_reason", refund_reasons.get(sale["id"].removeprefix("upi-refund-"))),
            ))
        
        return {
            "total_records": total_count,
            "total_crates": totals.get("total_crates", 0),
            "total_order_amount": totals.get("total_order_amount", 0),
            "total_collected": totals.get("total_collected", 0),
            "total_pending": totals.get("total_pending", 0),
            "total_return_tray": totals.get("total_return_tray", 0),
            "page": page,
            "limit": limit,
            "total_pages": total_pages,
            "sales": [s.model_dump() for s in enriched_sales]
        }

    async def update_sale(self, sale_id: str, request: SaleUpdateRequest, image_url: Optional[str] = None) -> SaleWithDetailsResponse:
        """Update a sale transaction (legacy method without cascade)"""
        # Get existing sale
        sale = await self.db.sales.find_one({"id": sale_id}, {"_id": 0})
        if not sale:
            raise NotFoundException(f"Sale with id '{sale_id}' not found")
        
        # Get shop details
        shop = await self.db.shops.find_one({"id": sale["shop_id"]}, {"_id": 0})
        if not shop:
            raise BadRequestException("Shop not found")
        
        if sale.get("transaction_type") in {"Payment", "Refund"}:
            raise BadRequestException("Bank-confirmed payments cannot be edited")

        # Calculate new values
        order_amount = request.crates * 30 * request.price
        shop_previous_dues = sale.get("shop_previous_dues", 0)
        total_amount = order_amount + shop_previous_dues
        pending_amount = total_amount - request.collected_amount
        
        # Get old values for adjustments
        old_pending = sale.get("pending_amount", 0)
        old_return_tray = sale.get("return_tray", 0)
        old_tray_balance = sale.get("current_tray_balance", 0)
        
        # Calculate new tray balance
        previous_tray_balance = sale.get("previous_tray_balance", 0)
        current_tray_balance = previous_tray_balance + request.crates - request.return_tray
        
        # Determine transaction type
        transaction_type = "Sale" if request.crates > 0 else "Collection"
        
        now = get_ist_now()
        
        # Prepare update data
        update_data = {
            "crates": request.crates,
            "price": request.price,
            "order_amount": order_amount,
            "total_amount": total_amount,
            "collected_amount": request.collected_amount,
            "pending_amount": pending_amount,
            "payment_type": request.payment_type,
            "return_tray": request.return_tray,
            "current_tray_balance": current_tray_balance,
            "current_dues": pending_amount,
            "transaction_type": transaction_type,
            "updated_at": now.isoformat()
        }
        
        # Update image if provided
        if image_url is not None:
            update_data["image_url"] = image_url
        
        # Update sale record
        await self.db.sales.update_one({"id": sale_id}, {"$set": update_data})
        
        # Update shop's previous_dues and tray_balance
        current_shop_dues = shop.get("previous_dues", 0)
        new_shop_dues = current_shop_dues - old_pending + pending_amount
        
        current_shop_tray = shop.get("tray_balance", 0)
        # Reverse old tray effect and apply new
        tray_diff = (request.crates - request.return_tray) - (sale.get("crates", 0) - old_return_tray)
        new_shop_tray = current_shop_tray + tray_diff
        
        await self.db.shops.update_one(
            {"id": sale["shop_id"]},
            {"$set": {"previous_dues": new_shop_dues, "tray_balance": new_shop_tray, "updated_at": now.isoformat()}}
        )
        
        # Get updated sale with details
        updated_sale = await self.db.sales.find_one({"id": sale_id}, {"_id": 0})
        
        # Get salesman details
        salesman = await self.db.salesmen.find_one({"id": updated_sale["salesman_id"]}, {"_id": 0})
        salesman_name = salesman.get("name", "Unknown") if salesman else "Unknown"
        
        # Get route from shop (not salesman)
        route_name = ""
        if shop and shop.get("route_id"):
            route = await self.db.routes.find_one({"id": shop["route_id"]}, {"_id": 0})
            if route:
                route_name = route.get("route_name", "")
        
        return SaleWithDetailsResponse(
            id=updated_sale["id"],
            salesman_id=updated_sale["salesman_id"],
            salesman_name=salesman_name,
            shop_id=updated_sale["shop_id"],
            shop_name=shop.get("name", "Unknown"),
            shop_phone=shop.get("phone", ""),
            route_name=route_name,
            crates=updated_sale["crates"],
            price=updated_sale["price"],
            order_amount=updated_sale["order_amount"],
            shop_previous_dues=updated_sale["shop_previous_dues"],
            total_amount=updated_sale["total_amount"],
            collected_amount=updated_sale["collected_amount"],
            pending_amount=updated_sale["pending_amount"],
            payment_type=updated_sale["payment_type"],
            return_tray=updated_sale["return_tray"],
            previous_tray_balance=updated_sale.get("previous_tray_balance", 0),
            current_tray_balance=updated_sale.get("current_tray_balance", 0),
            current_dues=updated_sale.get("current_dues", updated_sale["pending_amount"]),
            transaction_type=updated_sale.get("transaction_type", "Sale"),
            image_url=updated_sale.get("image_url"),
            sale_date=updated_sale["sale_date"],
            sale_time=updated_sale.get("sale_time", "00:00:00"),
            created_at=updated_sale["created_at"],
            credit_threshold=shop.get("credit_threshold", 0)
        )

    async def get_cascade_preview(
        self, 
        sale_id: str, 
        new_crates: int, 
        new_price: float, 
        new_collected: float, 
        new_return_tray: int
    ) -> dict:
        """
        Get a preview of how editing this transaction would affect subsequent transactions.
        Returns the edited transaction and all subsequent transactions with their new calculated values.
        """
        # Get the sale being edited
        sale = await self.db.sales.find_one({"id": sale_id}, {"_id": 0})
        if not sale:
            raise NotFoundException(f"Sale with id '{sale_id}' not found")
        if sale.get("transaction_type") in {"Payment", "Refund"}:
            raise BadRequestException("Bank-confirmed payments cannot be edited")
        
        shop_id = sale["shop_id"]
        sale_date = sale["sale_date"]
        sale_time = sale.get("sale_time", "00:00:00")
        
        # Get all transactions for this shop that happened AFTER this transaction
        # (same date but later time, OR later dates)
        subsequent_sales = await self.db.sales.find(
            {
                "shop_id": shop_id,
                "$or": [
                    {"sale_date": {"$gt": sale_date}},
                    {
                        "sale_date": sale_date,
                        "sale_time": {"$gt": sale_time}
                    }
                ]
            },
            {"_id": 0}
        ).sort([("sale_date", 1), ("sale_time", 1)]).to_list(100)
        
        # Calculate the NEW values for the edited transaction
        original_order_amount = sale.get("order_amount", 0)
        original_pending = sale.get("pending_amount", 0)
        original_tray_balance = sale.get("current_tray_balance", 0)
        
        shop_previous_dues = sale.get("shop_previous_dues", 0)
        previous_tray_balance = sale.get("previous_tray_balance", 0)
        
        new_order_amount = new_crates * 30 * new_price
        new_total_amount = new_order_amount + shop_previous_dues
        new_pending_amount = new_total_amount - new_collected
        new_current_tray = previous_tray_balance + new_crates - new_return_tray
        
        # Calculate the DIFFERENCE that will cascade
        pending_diff = new_pending_amount - original_pending
        tray_diff = new_current_tray - original_tray_balance
        
        # Build preview for edited transaction
        edited_preview = {
            "id": sale_id,
            "sale_date": sale_date,
            "sale_time": sale_time,
            "shop_name": sale.get("shop_name", ""),
            "is_edited": True,
            "original": {
                "crates": sale.get("crates", 0),
                "price": sale.get("price", 0),
                "order_amount": original_order_amount,
                "shop_previous_dues": shop_previous_dues,
                "total_amount": sale.get("total_amount", 0),
                "collected_amount": sale.get("collected_amount", 0),
                "pending_amount": original_pending,
                "previous_tray_balance": previous_tray_balance,
                "current_tray_balance": original_tray_balance,
                "return_tray": sale.get("return_tray", 0)
            },
            "new": {
                "crates": new_crates,
                "price": new_price,
                "order_amount": new_order_amount,
                "shop_previous_dues": shop_previous_dues,
                "total_amount": new_total_amount,
                "collected_amount": new_collected,
                "pending_amount": new_pending_amount,
                "previous_tray_balance": previous_tray_balance,
                "current_tray_balance": new_current_tray,
                "return_tray": new_return_tray
            }
        }
        
        # Build previews for subsequent transactions
        cascaded_previews = []
        running_pending_diff = pending_diff
        running_tray_diff = tray_diff
        
        for subsequent in subsequent_sales:
            sub_shop_previous_dues = subsequent.get("shop_previous_dues", 0)
            sub_order_amount = subsequent.get("order_amount", 0)
            sub_collected = subsequent.get("collected_amount", 0)
            sub_pending = subsequent.get("pending_amount", 0)
            sub_prev_tray = subsequent.get("previous_tray_balance", 0)
            sub_curr_tray = subsequent.get("current_tray_balance", 0)
            
            # New values with cascade applied
            new_sub_previous_dues = sub_shop_previous_dues + running_pending_diff
            new_sub_total = sub_order_amount + new_sub_previous_dues
            new_sub_pending = new_sub_total - sub_collected
            new_sub_prev_tray = sub_prev_tray + running_tray_diff
            new_sub_curr_tray = sub_curr_tray + running_tray_diff
            
            cascaded_previews.append({
                "id": subsequent["id"],
                "sale_date": subsequent["sale_date"],
                "sale_time": subsequent.get("sale_time", "00:00:00"),
                "shop_name": subsequent.get("shop_name", ""),
                "is_edited": False,
                "original": {
                    "shop_previous_dues": sub_shop_previous_dues,
                    "total_amount": subsequent.get("total_amount", 0),
                    "pending_amount": sub_pending,
                    "previous_tray_balance": sub_prev_tray,
                    "current_tray_balance": sub_curr_tray
                },
                "new": {
                    "shop_previous_dues": new_sub_previous_dues,
                    "total_amount": new_sub_total,
                    "pending_amount": new_sub_pending,
                    "previous_tray_balance": new_sub_prev_tray,
                    "current_tray_balance": new_sub_curr_tray
                }
            })
            
            # Update running diff for the next transaction
            # The pending diff compounds: new pending - old pending for this transaction
            running_pending_diff = new_sub_pending - sub_pending
            # Tray diff stays the same through the chain
        
        # Get shop info
        shop = await self.db.shops.find_one({"id": shop_id}, {"_id": 0})
        
        return {
            "edited_transaction": edited_preview,
            "affected_transactions": cascaded_previews,
            "affected_count": len(cascaded_previews),
            "shop_name": shop.get("name", "") if shop else "",
            "shop_id": shop_id,
            "summary": {
                "pending_change": pending_diff,
                "tray_change": tray_diff
            }
        }

    async def update_sale_with_cascade(
        self, 
        sale_id: str, 
        request: SaleUpdateRequest, 
        image_url: Optional[str] = None
    ) -> dict:
        """
        Update a sale transaction and cascade the changes to all subsequent transactions for the same shop.
        """
        # Get the sale being edited
        sale = await self.db.sales.find_one({"id": sale_id}, {"_id": 0})
        if not sale:
            raise NotFoundException(f"Sale with id '{sale_id}' not found")
        if sale.get("transaction_type") in {"Payment", "Refund"}:
            raise BadRequestException("Bank-confirmed payments cannot be edited")
        
        shop_id = sale["shop_id"]
        sale_date = sale["sale_date"]
        sale_time = sale.get("sale_time", "00:00:00")
        
        # Get shop details
        shop = await self.db.shops.find_one({"id": shop_id}, {"_id": 0})
        if not shop:
            raise BadRequestException("Shop not found")
        
        # Calculate original values
        original_pending = sale.get("pending_amount", 0)
        original_tray_balance = sale.get("current_tray_balance", 0)
        
        # Calculate new values for the edited transaction
        shop_previous_dues = sale.get("shop_previous_dues", 0)
        previous_tray_balance = sale.get("previous_tray_balance", 0)
        
        new_order_amount = request.crates * 30 * request.price
        new_total_amount = new_order_amount + shop_previous_dues
        new_pending_amount = new_total_amount - request.collected_amount
        new_current_tray = previous_tray_balance + request.crates - request.return_tray
        
        # Calculate the differences
        pending_diff = new_pending_amount - original_pending
        tray_diff = new_current_tray - original_tray_balance
        
        transaction_type = "Sale" if request.crates > 0 else "Collection"
        now = get_ist_now()
        
        # Update the edited transaction
        update_data = {
            "crates": request.crates,
            "price": request.price,
            "order_amount": new_order_amount,
            "total_amount": new_total_amount,
            "collected_amount": request.collected_amount,
            "pending_amount": new_pending_amount,
            "payment_type": request.payment_type,
            "return_tray": request.return_tray,
            "current_tray_balance": new_current_tray,
            "current_dues": new_pending_amount,
            "transaction_type": transaction_type,
            "updated_at": now.isoformat()
        }
        
        if image_url is not None:
            update_data["image_url"] = image_url
        
        await self.db.sales.update_one({"id": sale_id}, {"$set": update_data})
        
        # Get all subsequent transactions for this shop
        subsequent_sales = await self.db.sales.find(
            {
                "shop_id": shop_id,
                "$or": [
                    {"sale_date": {"$gt": sale_date}},
                    {
                        "sale_date": sale_date,
                        "sale_time": {"$gt": sale_time}
                    }
                ]
            },
            {"_id": 0}
        ).sort([("sale_date", 1), ("sale_time", 1)]).to_list(1000)
        
        # Cascade update all subsequent transactions
        updated_count = 0
        running_pending_diff = pending_diff
        
        for subsequent in subsequent_sales:
            sub_id = subsequent["id"]
            sub_shop_previous_dues = subsequent.get("shop_previous_dues", 0)
            sub_order_amount = subsequent.get("order_amount", 0)
            sub_collected = subsequent.get("collected_amount", 0)
            sub_pending = subsequent.get("pending_amount", 0)
            sub_prev_tray = subsequent.get("previous_tray_balance", 0)
            sub_curr_tray = subsequent.get("current_tray_balance", 0)
            
            # Calculate new values with cascade
            new_sub_previous_dues = sub_shop_previous_dues + running_pending_diff
            new_sub_total = sub_order_amount + new_sub_previous_dues
            new_sub_pending = new_sub_total - sub_collected
            new_sub_prev_tray = sub_prev_tray + tray_diff
            new_sub_curr_tray = sub_curr_tray + tray_diff
            
            # Update the subsequent transaction
            await self.db.sales.update_one(
                {"id": sub_id},
                {"$set": {
                    "shop_previous_dues": new_sub_previous_dues,
                    "total_amount": new_sub_total,
                    "pending_amount": new_sub_pending,
                    "current_dues": new_sub_pending,
                    "previous_tray_balance": new_sub_prev_tray,
                    "current_tray_balance": new_sub_curr_tray,
                    "updated_at": now.isoformat()
                }}
            )
            
            updated_count += 1
            
            # Update running diff for the next transaction
            running_pending_diff = new_sub_pending - sub_pending
        
        # Update shop's final dues and tray balance (from the last transaction or edited one)
        if subsequent_sales:
            # Get the last subsequent sale's new values
            last_sub = subsequent_sales[-1]
            final_pending = last_sub.get("shop_previous_dues", 0) + running_pending_diff
            # Actually, we need the pending_amount of the last transaction
            last_sub_updated = await self.db.sales.find_one({"id": last_sub["id"]}, {"_id": 0})
            final_pending = last_sub_updated.get("pending_amount", 0)
            final_tray = last_sub_updated.get("current_tray_balance", 0)
        else:
            # No subsequent transactions, use the edited transaction's values
            final_pending = new_pending_amount
            final_tray = new_current_tray
        
        await self.db.shops.update_one(
            {"id": shop_id},
            {"$set": {
                "previous_dues": final_pending,
                "tray_balance": final_tray,
                "updated_at": now.isoformat()
            }}
        )
        
        # Return summary
        return {
            "edited_sale_id": sale_id,
            "cascaded_transactions": updated_count,
            "shop_id": shop_id,
            "shop_name": shop.get("name", ""),
            "final_shop_dues": final_pending,
            "final_shop_tray": final_tray,
            "pending_change": pending_diff,
            "tray_change": tray_diff
        }
