import logging
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, status
from motor.motor_asyncio import AsyncIOMotorDatabase

from core.database import get_database
from core.timezone import get_ist_now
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
