from fastapi import APIRouter

from app.api.v1.route_modules.admin import router as admin_router
from app.api.v1.route_modules.agent import router as agent_router
from app.api.v1.route_modules.auth import router as auth_router
from app.api.v1.route_modules.health import router as health_router
from app.api.v1.route_modules.proxy import router as proxy_router
from app.api.v1.route_modules.stats import router as stats_router


router = APIRouter()

router.include_router(proxy_router)
router.include_router(auth_router)
router.include_router(agent_router)
router.include_router(stats_router)
router.include_router(health_router)
router.include_router(admin_router)
