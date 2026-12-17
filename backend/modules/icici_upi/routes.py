import logging
from datetime import date, timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from motor.motor_asyncio import AsyncIOMotorDatabase

from pydantic import BaseModel, Field
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError
from core.database import get_database
from core.timezone import get_ist_now
from core.daily_close import payment_reporting_date
from modules.sales.routes import verify_superadmin
from modules.icici_upi.client import (
    ICICICallbackDecryptionError,
    ICICIUPIConfigurationError,
    ICICIUPIRequestError,
)
from modules.icici_upi.service import (
    ICICIUPIPaymentNotFoundError,
    ICICIUPIPaymentService,
    ICICIUPIPaymentValidationError,
)


logger = logging.getLogger(__name__)
router = APIRouter(prefix="/payments/icici", tags=["ICICI UPI"])


class RecordedRefund(BaseModel):
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    refund_date: date
    bank_reference: str = Field(pattern=r"^[A-Za-z0-9-]{6,64}$")
    reason: str = Field(min_length=1, max_length=500)


@router.post("/record-refund/{sale_id}")
async def record_refund(
    sale_id: str,
    request: RecordedRefund,
    db: AsyncIOMotorDatabase = Depends(get_database),
    admin: dict = Depends(verify_superadmin),
):
    now = get_ist_now()
    original = await db.sales.find_one({
        "id": sale_id, "transaction_type": "Payment", "source": "ICICI_UPI",
        "collected_amount": {"$gt": 0},
    })
    if not original:
        raise HTTPException(404, "Original payment not found")
    if not await db.shops.find_one({"id": original["shop_id"]}, {"_id": 1}):
        raise HTTPException(409, "Customer shop could not be found")
    reason = request.reason.strip()
    if not reason or request.refund_date > now.date():
        raise HTTPException(422, "Provide a reason and a refund date that is not in the future")
    cents = int(request.amount * 100)
    limit = int(Decimal(str(original["collected_amount"])) * 100)
    if cents > limit:
        raise HTTPException(409, "Refund exceeds the original payment")
    reference = request.bank_reference.upper()
    refund = {
        "payment_id": sale_id, "amount_cents": cents,
        "refund_date": request.refund_date.isoformat(), "reason": reason,
        "recorded_by": admin["sub"], "recorded_at": now.isoformat(),
        "sale_date": await payment_reporting_date(db, now),
    }
    try:
        await db.recorded_payment_refunds.update_one(
            {"_id": reference}, {"$setOnInsert": refund}, upsert=True
        )
    except DuplicateKeyError:
        pass
    saved = await db.recorded_payment_refunds.find_one({"_id": reference})
    if any(saved[key] != refund[key] for key in ("payment_id", "amount_cents", "refund_date", "reason")):
        raise HTTPException(409, "This bank reference is already used for a different refund")

    reserved = await db.sales.update_one(
        {"_id": original["_id"], "refund_references": {"$ne": reference},
         "$expr": {"$lte": [{"$ifNull": ["$refunded_cents", 0]}, limit - cents]}},
        {"$inc": {"refunded_cents": cents}, "$addToSet": {"refund_references": reference}},
    )
    if not reserved.modified_count and not await db.sales.find_one(
        {"_id": original["_id"], "refund_references": reference}, {"_id": 1}
    ):
        raise HTTPException(409, "Refund exceeds the remaining refundable amount")

    amount = cents / 100
    # Store the prior balance atomically with the adjustment so retries can
    # finish writing the ledger entry without applying the balance twice.
    marker = f"recorded_refunds.{reference}"
    shop = await db.shops.find_one_and_update(
        {"id": original["shop_id"], marker: {"$exists": False}},
        [{"$set": {
            marker: {"$ifNull": ["$previous_dues", 0]},
            "previous_dues": {"$add": [{"$ifNull": ["$previous_dues", 0]}, amount]},
        }}],
        return_document=ReturnDocument.AFTER,
    ) or await db.shops.find_one({"id": original["shop_id"]})
    if not shop:
        raise HTTPException(409, "Customer shop could not be found")
    previous = shop["recorded_refunds"][reference]
    balance = round(previous + amount, 2)
    refund_id = f"upi-refund-{reference}"
    entry = {
        "id": refund_id, "shop_id": original["shop_id"], "shop_name": original["shop_name"],
        "salesman_id": None, "transaction_type": "Payment", "payment_type": "Online",
        "source": "ICICI_UPI_REFUND", "refund_of_payment_id": sale_id,
        "bank_reference": reference, "refund_date": saved["refund_date"],
        "crates": 0, "price": 0, "order_amount": 0, "return_tray": 0,
        "shop_previous_dues": previous, "total_amount": previous, "collected_amount": -amount,
        "current_dues": balance, "pending_amount": balance,
        "previous_tray_balance": shop.get("tray_balance", 0),
        "current_tray_balance": shop.get("tray_balance", 0),
        "sale_date": saved["sale_date"], "sale_time": saved["recorded_at"][11:19],
        "created_at": saved["recorded_at"], "report_submitted": False,
    }
    await db.sales.update_one({"_id": refund_id}, {"$setOnInsert": entry}, upsert=True)
    return {"refund_id": refund_id}


def _recent_pending_query():
    return {
        "status": "PENDING",
        "created_at": {"$gte": (get_ist_now() - timedelta(hours=48)).isoformat()},
    }


@router.get("/pending")
async def list_pending_payments(
    db: AsyncIOMotorDatabase = Depends(get_database),
    _admin: dict = Depends(verify_superadmin),
):
    attempts = await db.upi_payments.aggregate([
        {"$match": _recent_pending_query()},
        {"$sort": {"created_at": -1}},
        {"$lookup": {"from": "shops", "localField": "shop_id", "foreignField": "id", "as": "shop"}},
        {"$project": {
            "_id": 0,
            "id": 1,
            "shop_name": {"$arrayElemAt": ["$shop.name", 0]},
            "shop_id": 1,
            "amount": 1,
            "merchant_transaction_id": 1,
            "created_at": 1,
            "expires_at": 1,
            "last_status_checked_at": 1,
        }},
    ]).to_list(length=None)
    return {"attempts": attempts}


@router.post("/pending/{payment_id}/recheck")
async def recheck_pending_payment(
    payment_id: str,
    db: AsyncIOMotorDatabase = Depends(get_database),
    _admin: dict = Depends(verify_superadmin),
):
    payment = await db.upi_payments.find_one(
        {"id": payment_id, **_recent_pending_query()}, {"_id": 0}
    )
    if not payment:
        raise HTTPException(status_code=404, detail="Recent pending payment not found")
    try:
        result = await ICICIUPIPaymentService(db).get_customer_payment(
            payment_id, payment["shop_id"]
        )
    except ICICIUPIConfigurationError:
        raise HTTPException(status_code=503, detail="UPI payment service is not configured")
    return {"status": result["status"]}


@router.post("/callback")
async def icici_payment_callback(
    request: Request,
    db: AsyncIOMotorDatabase = Depends(get_database),
):
    """Receive ICICI's encrypted final payment notification."""
    try:
        envelope = await request.json()
        if not isinstance(envelope, dict):
            raise ValueError("Callback body must be a JSON object")
        payment_service = ICICIUPIPaymentService(db)
        payment = await payment_service.process_callback(envelope)
    except (ValueError, ICICIUPIPaymentValidationError) as exc:
        logger.warning("Rejected invalid ICICI callback: %s", exc)
        raise HTTPException(status_code=400, detail=str(exc))
    except ICICIUPIPaymentNotFoundError as exc:
        logger.warning("ICICI callback references an unknown payment")
        raise HTTPException(status_code=404, detail=str(exc))
    except ICICIUPIConfigurationError:
        logger.exception("ICICI callback configuration is invalid")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="UPI payment service is not configured",
        )
    except ICICICallbackDecryptionError as exc:
        logger.warning("Unable to decrypt ICICI callback: %s", exc)
        raise HTTPException(status_code=400, detail=str(exc))
    except ICICIUPIRequestError as exc:
        logger.warning("Unable to verify ICICI callback status: %s", exc)
        raise HTTPException(status_code=502, detail=str(exc))

    return {
        "success": True,
        "merchantTranId": payment["merchant_transaction_id"],
        "status": payment["status"],
    }
