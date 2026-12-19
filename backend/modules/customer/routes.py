from fastapi import APIRouter, Depends, HTTPException, Query, status
from motor.motor_asyncio import AsyncIOMotorDatabase

from auth.security import get_current_user
from core.database import get_database
from core.response import success_response
from modules.customer.schemas import (
    CustomerLoginRequest,
    GenerateUPIQRRequest,
    LogoutRequest,
    RefreshRequest,
    SendOTPRequest,
)
from modules.customer.service import CustomerService
from modules.icici_upi.client import (
    ICICIUPIConfigurationError,
    ICICIUPIRequestError,
)
from modules.icici_upi.service import (
    ICICIUPIPaymentNotFoundError,
    ICICIUPIPaymentService,
    ICICIUPIPaymentValidationError,
)
from core.config import settings
from modules.settings.schemas import DEFAULT_MINIMUM_SUPPORTED_VERSION_CODE

router = APIRouter(prefix="/customer", tags=["Customer App"])


def get_customer_service(db: AsyncIOMotorDatabase = Depends(get_database)) -> CustomerService:
    return CustomerService(db)


def verify_customer(current_user: dict = Depends(get_current_user)) -> dict:
    if current_user.get("role") != "customer":
        raise HTTPException(status_code=403, detail="Access denied. Customer only.")
    return current_user


@router.post("/send-otp")
async def send_otp(request: SendOTPRequest, service: CustomerService = Depends(get_customer_service)):
    data = await service.send_otp(request.phone, request.mode)
    return success_response(data=data, message="OTP sent successfully")


@router.post("/login")
async def login(request: CustomerLoginRequest, service: CustomerService = Depends(get_customer_service)):
    data = await service.login(request.phone, request.otp, request.fcm_token)
    return success_response(data=data, message="Login successful")


@router.post("/refresh")
async def refresh(request: RefreshRequest, service: CustomerService = Depends(get_customer_service)):
    data = await service.refresh(request.refresh_token, request.fcm_token)
    return success_response(data=data, message="Session refreshed successfully")


@router.post("/logout")
async def logout(request: LogoutRequest, service: CustomerService = Depends(get_customer_service)):
    await service.logout(request.refresh_token)
    return success_response(message="Logged out successfully")


@router.get("/get-home")
async def get_home(
    service: CustomerService = Depends(get_customer_service),
    current_user: dict = Depends(verify_customer),
):
    shop = await service.get_shop_for_customer(current_user["sub"])
    customer = await service._customer_payload(shop)
    transactions = await service.get_transactions(shop["id"], collection=False, limit=5)
    app_settings = await service.db.settings.find_one(
        {"id": "global_settings"}, {"_id": 0, "minimum_supported_version_code": 1}
    )
    return success_response(
        data={
            "balance": shop.get("previous_dues", 0),
            "tray_balance": shop.get("tray_balance", 0),
            "shop": customer,
            "last_transactions": transactions,
            "minimum_supported_version_code": (app_settings or {}).get(
                "minimum_supported_version_code", DEFAULT_MINIMUM_SUPPORTED_VERSION_CODE
            ),
        },
        message="Customer home fetched successfully",
    )


@router.get("/transactions")
async def get_transactions(
    service: CustomerService = Depends(get_customer_service),
    current_user: dict = Depends(verify_customer),
):
    shop = await service.get_shop_for_customer(current_user["sub"])
    transactions = await service.get_transactions(shop["id"], collection=False)
    return success_response(
        data={"transactions": transactions, "count": len(transactions)},
        message="Transactions fetched successfully",
    )


@router.get("/payments")
async def get_payments(
    service: CustomerService = Depends(get_customer_service),
    current_user: dict = Depends(verify_customer),
):
    shop = await service.get_shop_for_customer(current_user["sub"])
    payments = await service.get_transactions(shop["id"], collection=True)
    return success_response(
        data={"payments": payments, "count": len(payments)},
        message="Payments fetched successfully",
    )


@router.get("/customer-payments")
async def get_customer_payments(
    service: CustomerService = Depends(get_customer_service),
    current_user: dict = Depends(verify_customer),
):
    shop = await service.get_shop_for_customer(current_user["sub"])
    payments = await service.get_customer_payments(shop["id"])
    return success_response(
        data={
            "payments": payments,
            "count": len(payments),
            "balance": shop.get("previous_dues", 0),
        },
        message="Customer-initiated payments fetched successfully",
    )


@router.get("/all-transactions")
async def get_all_transactions(
    page: int = Query(1, ge=1, description="Page number"),
    service: CustomerService = Depends(get_customer_service),
    current_user: dict = Depends(verify_customer),
):
    """Return the customer's sales, collections and payments, 15 records per page."""
    shop = await service.get_shop_for_customer(current_user["sub"])
    result = await service.get_all_transactions(shop["id"], page=page, limit=15)
    return success_response(
        data=result,
        message="Sales, collections and payments fetched successfully",
    )


@router.post("/payments/upi/qr")
async def generate_upi_qr(
    request: GenerateUPIQRRequest,
    service: CustomerService = Depends(get_customer_service),
    current_user: dict = Depends(verify_customer),
):
    """Generate a stateless ICICI UAT QR for the authenticated customer."""
    if not settings.ICICI_UPI_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="UPI payments are not enabled",
        )

    from datetime import timedelta
    from core.daily_close import CUTOFF, auto_close_enabled
    from core.timezone import get_ist_now

    # Confirm the token still belongs to an active shop before calling the bank.
    shop = await service.get_shop_for_customer(current_user["sub"])
    now = get_ist_now()
    if now.time() >= CUTOFF and await auto_close_enabled(service.db):
        resumes_at = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        raise HTTPException(status_code=503, detail={
            "code": "UPI_DAILY_RECONCILIATION",
            "message": "Payments resume at 12:00 AM IST while we close today's accounts.",
            "resumes_at": resumes_at.isoformat(),
        }, headers={"Retry-After": str(max(1, int((resumes_at - now).total_seconds())))})

    try:
        payment_service = ICICIUPIPaymentService(service.db)
        result = await payment_service.create_qr_payment(
            shop=shop,
            amount=request.amount,
            bill_number=request.bill_number,
            expiry_minutes=request.expiry_minutes,
        )
    except ICICIUPIConfigurationError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="UPI payment service is not configured",
        )
    except ICICIUPIRequestError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        )

    return success_response(data=result, message="UPI QR generated successfully")


@router.get("/payments/upi/{payment_id}/status")
async def get_upi_payment_status(
    payment_id: str,
    refresh: bool = Query(True, description="Refresh pending status with ICICI"),
    service: CustomerService = Depends(get_customer_service),
    current_user: dict = Depends(verify_customer),
):
    """Return the customer's payment status and reconcile pending payments."""
    shop = await service.get_shop_for_customer(current_user["sub"])
    try:
        payment_service = ICICIUPIPaymentService(service.db)
        result = await payment_service.get_customer_payment(
            payment_id=payment_id,
            shop_id=shop["id"],
            refresh=refresh,
        )
    except ICICIUPIPaymentNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ICICIUPIConfigurationError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="UPI payment service is not configured",
        )
    except (ICICIUPIRequestError, ICICIUPIPaymentValidationError) as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        )

    return success_response(data=result, message="UPI payment status fetched successfully")
