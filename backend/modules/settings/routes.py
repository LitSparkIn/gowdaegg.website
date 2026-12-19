import json

from fastapi import APIRouter, Depends, HTTPException
from motor.motor_asyncio import AsyncIOMotorDatabase

from core.database import get_database
from core.response import success_response
from core.timezone import get_ist_now
from auth.security import get_current_user
from modules.settings.schemas import DEFAULT_MINIMUM_SUPPORTED_VERSION_CODE, SettingsUpdateRequest, SettingsResponse

router = APIRouter(prefix="/settings", tags=["Settings"])

def verify_admin(current_user: dict = Depends(get_current_user)) -> dict:
    """Verify that the current user is an admin"""
    if current_user.get("role") not in ["superadmin", "admin"]:
        raise HTTPException(status_code=403, detail="Access denied. Admin only.")
    return current_user

@router.get("")
async def get_settings(
    db: AsyncIOMotorDatabase = Depends(get_database),
    current_user: dict = Depends(verify_admin)
):
    """
    Get current settings.
    """
    settings = await db.settings.find_one({"id": "global_settings"}, {"_id": 0})
    
    if not settings:
        # Create default settings if not exists
        default_settings = {
            "id": "global_settings",
            "whatsapp_enabled": False,
            "sms_enabled": False,
            "whatsapp_api_token": None,
            "whatsapp_phone_number_id": "1462320893620831",
            "whatsapp_template_id": "gowda_egg_wa_template",
            "customer_login_otp_template": None,
            "whatsapp_header_image_url": "https://litspark.solutions/litspark-logo.png",
            "msg91_auth_key": None,
            "msg91_template_id": None,
            "customer_login_otp_flow_id": None,
            "firebase_enabled": False,
            "firebase_service_account_json": None,
            "todays_egg_rate": 0.0,
            "allow_multiple_reports": False,
            "updated_at": get_ist_now().isoformat()
        }
        await db.settings.insert_one(default_settings)
        settings = default_settings
    
    # Prepare response without exposing tokens
    response = SettingsResponse(
        id=settings["id"],
        whatsapp_enabled=settings.get("whatsapp_enabled", False),
        sms_enabled=settings.get("sms_enabled", False),
        whatsapp_phone_number_id=settings.get("whatsapp_phone_number_id", "1462320893620831"),
        whatsapp_template_id=settings.get("whatsapp_template_id", "gowda_egg_wa_template"),
        customer_login_otp_template=settings.get("customer_login_otp_template"),
        whatsapp_header_image_url=settings.get("whatsapp_header_image_url", "https://litspark.solutions/litspark-logo.png"),
        whatsapp_api_token_set=bool(settings.get("whatsapp_api_token")),
        msg91_auth_key_set=bool(settings.get("msg91_auth_key")),
        msg91_template_id=settings.get("msg91_template_id"),
        customer_login_otp_flow_id=settings.get("customer_login_otp_flow_id"),
        firebase_enabled=settings.get("firebase_enabled", False),
        daily_summary_auto_submit_enabled=settings.get("daily_summary_auto_submit_enabled", False),
        firebase_service_account_json_set=bool(settings.get("firebase_service_account_json")),
        todays_egg_rate=settings.get("todays_egg_rate", 0.0),
        allow_multiple_reports=settings.get("allow_multiple_reports", False),
        minimum_supported_version_code=settings.get("minimum_supported_version_code", DEFAULT_MINIMUM_SUPPORTED_VERSION_CODE),
        updated_at=settings.get("updated_at", "")
    )
    
    return success_response(
        data=response.model_dump(),
        message="Settings fetched successfully"
    )

@router.put("")
async def update_settings(
    request: SettingsUpdateRequest,
    db: AsyncIOMotorDatabase = Depends(get_database),
    current_user: dict = Depends(verify_admin)
):
    """
    Update settings.
    """
    # Get current settings
    settings = await db.settings.find_one({"id": "global_settings"}, {"_id": 0})
    
    if not settings:
        # Create default settings if not exists
        settings = {
            "id": "global_settings",
            "whatsapp_enabled": False,
            "sms_enabled": False,
            "whatsapp_api_token": None,
            "whatsapp_phone_number_id": "1462320893620831",
            "whatsapp_template_id": "gowda_egg_wa_template",
            "customer_login_otp_template": None,
            "whatsapp_header_image_url": "https://litspark.solutions/litspark-logo.png",
            "msg91_auth_key": None,
            "msg91_template_id": None,
            "customer_login_otp_flow_id": None,
            "firebase_enabled": False,
            "firebase_service_account_json": None,
            "todays_egg_rate": 0.0,
            "allow_multiple_reports": False,
            "updated_at": get_ist_now().isoformat()
        }
        await db.settings.insert_one(settings)
    
    # Build update dict with only provided fields
    update_data = {}
    if request.whatsapp_enabled is not None:
        update_data["whatsapp_enabled"] = request.whatsapp_enabled
    if request.sms_enabled is not None:
        update_data["sms_enabled"] = request.sms_enabled
    if request.whatsapp_api_token is not None:
        update_data["whatsapp_api_token"] = request.whatsapp_api_token
    if request.whatsapp_phone_number_id is not None:
        update_data["whatsapp_phone_number_id"] = request.whatsapp_phone_number_id
    if request.whatsapp_template_id is not None:
        update_data["whatsapp_template_id"] = request.whatsapp_template_id
    if request.customer_login_otp_template is not None:
        update_data["customer_login_otp_template"] = request.customer_login_otp_template
    if request.whatsapp_header_image_url is not None:
        update_data["whatsapp_header_image_url"] = request.whatsapp_header_image_url
    if request.msg91_auth_key is not None:
        update_data["msg91_auth_key"] = request.msg91_auth_key
    if request.msg91_template_id is not None:
        update_data["msg91_template_id"] = request.msg91_template_id
    if request.customer_login_otp_flow_id is not None:
        update_data["customer_login_otp_flow_id"] = request.customer_login_otp_flow_id
    if request.firebase_enabled is not None:
        update_data["firebase_enabled"] = request.firebase_enabled
    if request.daily_summary_auto_submit_enabled is not None:
        update_data["daily_summary_auto_submit_enabled"] = request.daily_summary_auto_submit_enabled
    if request.firebase_service_account_json is not None:
        try:
            service_account = json.loads(request.firebase_service_account_json)
        except json.JSONDecodeError:
            raise HTTPException(status_code=400, detail="Firebase service account must be valid JSON")
        required_fields = {"project_id", "private_key", "client_email", "token_uri"}
        if not isinstance(service_account, dict) or not required_fields.issubset(service_account):
            raise HTTPException(status_code=400, detail="Firebase service account JSON is missing required fields")
        update_data["firebase_service_account_json"] = request.firebase_service_account_json
    if request.todays_egg_rate is not None:
        update_data["todays_egg_rate"] = request.todays_egg_rate
    if request.allow_multiple_reports is not None:
        update_data["allow_multiple_reports"] = request.allow_multiple_reports
    if request.minimum_supported_version_code is not None:
        update_data["minimum_supported_version_code"] = request.minimum_supported_version_code
    
    if update_data:
        update_data["updated_at"] = get_ist_now().isoformat()
        await db.settings.update_one(
            {"id": "global_settings"},
            {"$set": update_data}
        )
    
    # Fetch updated settings
    updated_settings = await db.settings.find_one({"id": "global_settings"}, {"_id": 0})
    
    response = SettingsResponse(
        id=updated_settings["id"],
        whatsapp_enabled=updated_settings.get("whatsapp_enabled", False),
        sms_enabled=updated_settings.get("sms_enabled", False),
        whatsapp_phone_number_id=updated_settings.get("whatsapp_phone_number_id", "1462320893620831"),
        whatsapp_template_id=updated_settings.get("whatsapp_template_id", "gowda_egg_wa_template"),
        customer_login_otp_template=updated_settings.get("customer_login_otp_template"),
        whatsapp_header_image_url=updated_settings.get("whatsapp_header_image_url", "https://litspark.solutions/litspark-logo.png"),
        whatsapp_api_token_set=bool(updated_settings.get("whatsapp_api_token")),
        msg91_auth_key_set=bool(updated_settings.get("msg91_auth_key")),
        msg91_template_id=updated_settings.get("msg91_template_id"),
        customer_login_otp_flow_id=updated_settings.get("customer_login_otp_flow_id"),
        firebase_enabled=updated_settings.get("firebase_enabled", False),
        daily_summary_auto_submit_enabled=updated_settings.get("daily_summary_auto_submit_enabled", False),
        firebase_service_account_json_set=bool(updated_settings.get("firebase_service_account_json")),
        todays_egg_rate=updated_settings.get("todays_egg_rate", 0.0),
        allow_multiple_reports=updated_settings.get("allow_multiple_reports", False),
        minimum_supported_version_code=updated_settings.get("minimum_supported_version_code", DEFAULT_MINIMUM_SUPPORTED_VERSION_CODE),
        updated_at=updated_settings.get("updated_at", "")
    )
    
    return success_response(
        data=response.model_dump(),
        message="Settings updated successfully"
    )
