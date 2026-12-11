from contextlib import asynccontextmanager
import asyncio
from fastapi import FastAPI, APIRouter
from fastapi.staticfiles import StaticFiles
from starlette.middleware.cors import CORSMiddleware
import logging
import os

from core.config import settings
from core.database import database

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Ensure uploads directory exists
UPLOAD_DIR = "/app/backend/uploads"
os.makedirs(UPLOAD_DIR, exist_ok=True)

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager for startup and shutdown events"""
    # Startup
    logger.info("Starting up application...")
    await database.connect()
    logger.info("Database connected successfully")

    # Move existing deployments from the previous WhatsApp sender IDs to the
    # current sender. Custom IDs are deliberately left unchanged.
    await database.get_db().settings.update_many(
        {
            "whatsapp_phone_number_id": {
                "$in": ["937349779458170", "109780805521902"]
            }
        },
        {"$set": {"whatsapp_phone_number_id": "1462320893620831"}},
    )
    
    from modules.daily_summary.auto_submit import run_auto_submit
    auto_submit = asyncio.create_task(run_auto_submit(database.get_db()))
    try:
        yield
    finally:
        auto_submit.cancel()
        await asyncio.gather(auto_submit, return_exceptions=True)
        await database.disconnect()

# Create the main app
app = FastAPI(
    title=settings.APP_NAME,
    lifespan=lifespan
)

# Create a router with the /api prefix
api_router = APIRouter(prefix="/api")

# Health check endpoint
@api_router.get("/", tags=["Health"])
async def root():
    """API health check endpoint"""
    return {"message": "Gowda Egg Distributors API", "status": "healthy"}

# Import and include routers
from auth.routes import router as auth_router
from modules.route.routes import router as route_router
from modules.shop.routes import router as shop_router
from modules.salesman.routes import router as salesman_router
from modules.supplier.routes import router as supplier_router
from modules.expense.routes import router as expense_router
from modules.salesman_api.routes import router as salesman_api_router
from modules.initial_load.routes import router as initial_load_router
from modules.initial_load.routes import admin_router as initial_load_admin_router
from modules.sales.routes import router as sales_router
from modules.sales.routes import admin_router as sales_admin_router
from modules.purchase.routes import router as purchase_router
from modules.sale_report.routes import router as sale_report_router
from modules.sale_report.routes import admin_router as sale_report_admin_router
from modules.daily_summary.routes import router as daily_summary_router
from modules.dashboard.routes import router as dashboard_router
from modules.settings.routes import router as settings_router
from modules.public.routes import router as public_router
from modules.admin.routes import router as admin_data_router
from modules.admin_users.routes import router as admin_users_router
from modules.transportation_expense.routes import router as transportation_expense_router
from modules.salary_setup.routes import router as salary_setup_router
from modules.salary_expense.routes import router as salary_expense_router
from modules.attendance.routes import router as attendance_router
from modules.cash_summary.routes import router as cash_summary_router
from modules.profit_expense.routes import router as profit_expense_router
from modules.customer.routes import router as customer_router
from modules.icici_upi.routes import router as icici_upi_router

api_router.include_router(auth_router)
api_router.include_router(route_router)
api_router.include_router(shop_router)
api_router.include_router(salesman_router)
api_router.include_router(supplier_router)
api_router.include_router(expense_router)
api_router.include_router(salesman_api_router)
api_router.include_router(initial_load_router)
api_router.include_router(initial_load_admin_router)
api_router.include_router(sales_router)
api_router.include_router(sales_admin_router)
api_router.include_router(purchase_router)
api_router.include_router(sale_report_router)
api_router.include_router(sale_report_admin_router)
api_router.include_router(daily_summary_router)
api_router.include_router(dashboard_router)
api_router.include_router(settings_router)
api_router.include_router(public_router)
api_router.include_router(admin_data_router)
api_router.include_router(admin_users_router)
api_router.include_router(transportation_expense_router)
api_router.include_router(salary_setup_router)
api_router.include_router(salary_expense_router)
api_router.include_router(attendance_router)
api_router.include_router(cash_summary_router)
api_router.include_router(profit_expense_router)
api_router.include_router(customer_router)
api_router.include_router(icici_upi_router)

# Include the main api router
app.include_router(api_router)

# Mount static files for uploads
app.mount("/api/uploads", StaticFiles(directory=UPLOAD_DIR), name="uploads")

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=settings.CORS_ORIGINS,
    allow_methods=["*"],
    allow_headers=["*"],
)
