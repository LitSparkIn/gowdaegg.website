import asyncio
import logging
import time
import uuid
from decimal import Decimal, InvalidOperation

from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReturnDocument

from core.config import settings
from core.timezone import get_ist_now
from core.daily_close import payment_reporting_date
from modules.customer.notifications import CustomerNotificationService
from modules.icici_upi.client import ICICIUPIClient, ICICIUPIRequestError
from modules.settings.notification_service import NotificationService


logger = logging.getLogger(__name__)


class ICICIUPIPaymentNotFoundError(LookupError):
    pass


class ICICIUPIPaymentValidationError(ValueError):
    pass


class ICICIUPIPaymentService:
    STATUS_COOLDOWN_SECONDS = 10
    FAILURE_STATUSES = {"FAIL", "FAILED", "FAILURE", "REJECT", "REJECTED"}

    def __init__(self, db: AsyncIOMotorDatabase, client: ICICIUPIClient | None = None):
        self.db = db
        self.client = client or ICICIUPIClient()

    @staticmethod
    def _money(value) -> Decimal:
        try:
            return Decimal(str(value)).quantize(Decimal("0.01"))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ICICIUPIPaymentValidationError(
                "ICICI returned an invalid payment amount"
            ) from exc

    @classmethod
    def normalize_status(cls, payload: dict) -> str:
        value = str(
            payload.get("TxnStatus")
            or payload.get("status")
            or payload.get("Status")
            or "PENDING"
        ).upper()
        if value == "SUCCESS":
            return "SUCCESS"
        if value in cls.FAILURE_STATUSES:
            return "FAILED"
        return "PENDING"

    @staticmethod
    def _public_payment(payment: dict) -> dict:
        return {
            "payment_id": payment["id"],
            "merchant_transaction_id": payment["merchant_transaction_id"],
            "bill_number": payment.get("bill_number"),
            "ref_id": payment.get("ref_id"),
            "amount": f"{Decimal(str(payment['amount'])):.2f}",
            "status": payment.get("status", "PENDING"),
            "upi_uri": payment.get("upi_uri"),
            "bank_rrn": payment.get("bank_rrn"),
            "collection_id": payment.get("collection_id"),
            "status_message": payment.get("status_message"),
            "expires_at": payment.get("expires_at"),
            "created_at": payment.get("created_at"),
            "updated_at": payment.get("updated_at"),
        }

    async def create_qr_payment(
        self,
        shop: dict,
        amount: Decimal,
        bill_number: str | None,
        expiry_minutes: int,
    ) -> dict:
        now = get_ist_now()
        payment_id = str(uuid.uuid4())
        request_id = uuid.uuid4().hex
        merchant_transaction_id = uuid.uuid4().hex[:35]
        bill_number = bill_number or f"GE{uuid.uuid4().hex[:20].upper()}"
        payment = {
            "id": payment_id,
            "shop_id": shop["id"],
            "merchant_id": settings.ICICI_UPI_MERCHANT_ID,
            "terminal_id": settings.ICICI_UPI_TERMINAL_ID,
            "request_id": request_id,
            "merchant_transaction_id": merchant_transaction_id,
            "bill_number": bill_number,
            "amount": float(self._money(amount)),
            "status": "INITIATED",
            "source": "CUSTOMER_APP",
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
        }
        await self.db.upi_payments.insert_one(payment)

        try:
            result = await self.client.generate_qr(
                amount=amount,
                bill_number=bill_number,
                expiry_minutes=expiry_minutes,
                merchant_transaction_id=merchant_transaction_id,
                request_id=request_id,
            )
        except Exception as exc:
            await self.db.upi_payments.update_one(
                {"id": payment_id},
                {
                    "$set": {
                        "status": "QR_FAILED",
                        "status_message": str(exc),
                        "updated_at": get_ist_now().isoformat(),
                    }
                },
            )
            raise

        update = {
            "status": "PENDING",
            "ref_id": result["ref_id"],
            "upi_uri": result["upi_uri"],
            "expires_at": result["expires_at"],
            "updated_at": get_ist_now().isoformat(),
        }
        await self.db.upi_payments.update_one(
            {"id": payment_id}, {"$set": update}
        )
        payment.update(update)
        return self._public_payment(payment)

    async def get_customer_payment(
        self, payment_id: str, shop_id: str, refresh: bool = True
    ) -> dict:
        payment = await self.db.upi_payments.find_one(
            {
                "shop_id": shop_id,
                "$or": [{"id": payment_id}, {"merchant_transaction_id": payment_id}],
            },
            {"_id": 0},
        )
        if not payment:
            raise ICICIUPIPaymentNotFoundError("UPI payment was not found")

        if refresh and payment.get("status") == "PENDING":
            try:
                payment = await self.refresh_status(payment)
            except (ICICIUPIRequestError, ICICIUPIPaymentValidationError):
                logger.warning("ICICI status could not be verified for payment %s", payment["id"])
                payment = await self.db.upi_payments.find_one(
                    {"id": payment["id"]}, {"_id": 0}
                )
        if payment.get("status") == "SUCCESS" and not payment.get("collection_id"):
            await self._ensure_collection(payment)
            payment = await self.db.upi_payments.find_one(
                {"id": payment["id"]}, {"_id": 0}
            )
        return self._public_payment(payment)

    async def refresh_status(self, payment: dict, *, from_callback: bool = False) -> dict:
        payment_id = payment["id"]
        now = time.time()
        token = uuid.uuid4().hex
        timeout = settings.ICICI_UPI_TIMEOUT_SECONDS
        query = {
            "id": payment_id,
            "status": {"$in": ["PENDING", "FAILED"] if from_callback else ["PENDING"]},
            "$or": [
                {"status_check_lease_until": {"$exists": False}},
                {"status_check_lease_until": {"$lte": now}},
            ],
        }
        if not from_callback:
            query["$and"] = [{"$or": [
                {"next_status_check_at": {"$exists": False}},
                {"next_status_check_at": {"$lte": now}},
            ]}]
        claimed = await self.db.upi_payments.find_one_and_update(
            query,
            {"$set": {
                "status_check_token": token,
                "status_check_lease_until": now + timeout + 15,
            }},
            projection={"_id": 0},
            return_document=ReturnDocument.AFTER,
        )
        if not claimed:
            current = await self.db.upi_payments.find_one({"id": payment_id}, {"_id": 0})
            if from_callback and current["status"] in {"INITIATED", "PENDING", "FAILED"}:
                raise ICICIUPIRequestError("Payment status verification is already in progress or QR setup is incomplete")
            return current

        try:
            try:
                payload = await asyncio.wait_for(
                    self.client.get_transaction_status(claimed["merchant_transaction_id"]),
                    timeout=timeout,
                )
            except asyncio.TimeoutError as exc:
                raise ICICIUPIRequestError("ICICI status verification timed out") from exc
            return await self._apply_bank_status(claimed, payload)
        finally:
            await self.db.upi_payments.update_one(
                {"id": payment_id, "status_check_token": token},
                {
                    "$set": {"next_status_check_at": time.time() + self.STATUS_COOLDOWN_SECONDS},
                    "$unset": {"status_check_token": "", "status_check_lease_until": ""},
                },
            )

    async def process_callback(self, envelope: dict) -> dict:
        payload = self.client.decrypt_callback(envelope)
        merchant_transaction_id = str(
            payload.get("merchantTranId") or payload.get("merchantTransactionId") or ""
        )
        if not merchant_transaction_id:
            raise ICICIUPIPaymentValidationError(
                "ICICI callback has no merchant transaction ID"
            )

        payment = await self.db.upi_payments.find_one(
            {"merchant_transaction_id": merchant_transaction_id}, {"_id": 0}
        )
        if not payment:
            raise ICICIUPIPaymentNotFoundError("UPI payment was not found")

        self._validate_bank_payload(payment, payload)
        # Encryption alone does not authenticate the sender. Treat the callback
        # as a trigger and obtain every outcome directly from ICICI.
        if payment.get("status") == "SUCCESS":
            await self._ensure_collection(payment)
            return await self.db.upi_payments.find_one({"id": payment["id"]}, {"_id": 0})
        return await self.refresh_status(payment, from_callback=True)

    def _validate_bank_payload(self, payment: dict, payload: dict) -> None:
        merchant_id = str(payload.get("merchantId") or payload.get("merchantID") or "")
        terminal_id = str(payload.get("terminalId") or "")
        if merchant_id and merchant_id != settings.ICICI_UPI_MERCHANT_ID:
            raise ICICIUPIPaymentValidationError("ICICI merchant ID does not match")
        if terminal_id and terminal_id != settings.ICICI_UPI_TERMINAL_ID:
            raise ICICIUPIPaymentValidationError("ICICI terminal ID does not match")

        bank_amount = payload.get("PayerAmount")
        if bank_amount is None:
            bank_amount = payload.get("amount", payload.get("Amount"))
        if bank_amount is not None:
            try:
                amount_matches = Decimal(str(bank_amount)) == self._money(payment["amount"])
            except InvalidOperation:
                amount_matches = False
            if not amount_matches:
                raise ICICIUPIPaymentValidationError("ICICI payment amount does not match")

        merchant_ref = payload.get("merchantTranId") or payload.get("merchantTransactionId")
        qr_ref = payload.get("refId") or payload.get("refID") or payload.get("refid")
        if merchant_ref and str(merchant_ref) != payment["merchant_transaction_id"]:
            raise ICICIUPIPaymentValidationError("ICICI merchant transaction ID does not match")
        if qr_ref and payment.get("ref_id") and str(qr_ref) != str(payment["ref_id"]):
            raise ICICIUPIPaymentValidationError("ICICI QR reference does not match")
        if self.normalize_status(payload) == "SUCCESS":
            matched_reference = merchant_ref or (qr_ref and payment.get("ref_id"))
            if not matched_reference or bank_amount is None:
                raise ICICIUPIPaymentValidationError(
                    "ICICI success response is missing a matching reference or amount"
                )

    async def _apply_bank_status(self, payment: dict, payload: dict) -> dict:
        self._validate_bank_payload(payment, payload)

        status = self.normalize_status(payload)
        protected_statuses = ["SUCCESS", "QR_FAILED"]
        if status != "SUCCESS":
            protected_statuses.append("FAILED")
        now = get_ist_now().isoformat()
        update = {
            "status": status,
            "status_source": "STATUS_API",
            "status_message": payload.get("RespCodeDescription")
            or payload.get("respCodeDescription")
            or payload.get("message"),
            "bank_rrn": payload.get("BankRRN")
            or payload.get("OriginalBankRRN"),
            "bank_response_code": payload.get("ResponseCode")
            or payload.get("response"),
            "bank_payload": payload,
            "updated_at": now,
            "last_status_checked_at": now,
        }

        payment = await self.db.upi_payments.find_one_and_update(
            {"id": payment["id"], "status": {"$nin": protected_statuses}},
            {"$set": update},
            projection={"_id": 0},
            return_document=ReturnDocument.AFTER,
        ) or await self.db.upi_payments.find_one(
            {"merchant_transaction_id": payment["merchant_transaction_id"]}, {"_id": 0}
        )
        if payment["status"] == "SUCCESS":
            await self._ensure_collection(payment)
            payment = await self.db.upi_payments.find_one(
                {"id": payment["id"]}, {"_id": 0}
            )
        return payment

    async def _ensure_collection(self, payment: dict) -> None:
        if payment.get("collection_id"):
            if payment.get("bank_rrn"):
                await self.db.sales.update_one(
                    {"id": payment["collection_id"]},
                    {"$set": {"upi_bank_rrn": payment["bank_rrn"]}},
                )
            return

        shop = await self.db.shops.find_one({"id": payment["shop_id"]}, {"_id": 0})
        if not shop:
            raise ICICIUPIPaymentValidationError(
                "Customer shop no longer exists for this payment"
            )

        payment_id = payment["id"]
        collection_id = f"upi-{payment_id}"
        amount = float(self._money(payment["amount"]))
        previous_dues = float(shop.get("previous_dues", 0))
        current_dues = previous_dues - amount
        now = get_ist_now()
        sale = {
            "id": collection_id,
            "salesman_id": None,
            "shop_id": shop["id"],
            "shop_name": shop.get("name", "Unknown"),
            "crates": 0,
            "price": 0.0,
            "order_amount": 0.0,
            "shop_previous_dues": previous_dues,
            "total_amount": previous_dues,
            "collected_amount": amount,
            "pending_amount": current_dues,
            "payment_type": "Online",
            "return_tray": 0,
            "previous_tray_balance": int(shop.get("tray_balance", 0)),
            "current_tray_balance": int(shop.get("tray_balance", 0)),
            "current_dues": current_dues,
            "transaction_type": "Payment",
            "image_url": None,
            "sale_date": await payment_reporting_date(self.db, now),
            "upi_bank_completion_time": (payment.get("bank_payload") or {}).get("TxnCompletionDate"),
            "sale_time": now.strftime("%H:%M:%S"),
            "created_at": now.isoformat(),
            "report_submitted": False,
            "sale_report_id": None,
            "source": "ICICI_UPI",
            "upi_payment_id": payment_id,
            "upi_merchant_transaction_id": payment["merchant_transaction_id"],
            "upi_bank_rrn": payment.get("bank_rrn"),
        }
        await self.db.sales.update_one(
            {"_id": collection_id}, {"$setOnInsert": sale}, upsert=True
        )

        before = await self.db.shops.find_one_and_update(
            {
                "id": shop["id"],
                "processed_upi_payment_ids": {"$ne": payment_id},
            },
            {
                "$inc": {"previous_dues": -amount},
                "$addToSet": {"processed_upi_payment_ids": payment_id},
                "$set": {"updated_at": now.isoformat()},
            },
            projection={"_id": 0, "previous_dues": 1},
            return_document=ReturnDocument.BEFORE,
        )
        if before is not None:
            exact_previous_dues = float(before.get("previous_dues", 0))
            exact_current_dues = exact_previous_dues - amount
            await self.db.sales.update_one(
                {"_id": collection_id},
                {
                    "$set": {
                        "shop_previous_dues": exact_previous_dues,
                        "total_amount": exact_previous_dues,
                        "pending_amount": exact_current_dues,
                        "current_dues": exact_current_dues,
                    }
                },
            )

        await self.db.upi_payments.update_one(
            {"id": payment_id},
            {
                "$set": {
                    "collection_id": collection_id,
                    "collection_created_at": now.isoformat(),
                    "updated_at": now.isoformat(),
                }
            },
        )

        # Only the worker that applied the balance adjustment sends receipts.
        if before is not None:
            sale["pending_amount"] = exact_current_dues
            asyncio.create_task(self._send_payment_push(sale))
            if shop.get("phone"):
                asyncio.create_task(self._send_payment_whatsapp(
                    shop["phone"], sale, exact_previous_dues, exact_current_dues
                ))

    async def _send_payment_push(self, sale: dict) -> None:
        try:
            await CustomerNotificationService.send_transaction_push(self.db, sale)
        except Exception:
            logger.exception("Could not send push receipt for UPI payment %s", sale["upi_payment_id"])

    async def _send_payment_whatsapp(
        self, phone: str, sale: dict, previous_dues: float, current_dues: float
    ) -> None:
        try:
            config = await self.db.settings.find_one({"id": "global_settings"}, {"_id": 0})
            if not config or not config.get("whatsapp_enabled") or not config.get("whatsapp_api_token"):
                return

            await NotificationService.send_whatsapp(
                phone=phone,
                crates=0,
                price=0.0,
                order_amount=0.0,
                previous_dues=previous_dues,
                total_amount=previous_dues,
                collected_amount=sale["collected_amount"],
                pending_amount=current_dues,
                payment_type=sale["payment_type"],
                tray_balance=sale["current_tray_balance"],
                sale_datetime=sale["created_at"],
                template_id=config.get("whatsapp_template_id", "gowda_egg_wa_template"),
                api_token=config["whatsapp_api_token"],
                phone_number_id=config.get("whatsapp_phone_number_id", "1462320893620831"),
                image_url=config.get("whatsapp_header_image_url", "https://litspark.solutions/litspark-logo.png"),
            )
        except Exception:
            logger.exception("Could not send WhatsApp receipt for UPI payment %s", sale["upi_payment_id"])

