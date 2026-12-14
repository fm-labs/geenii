from fastapi import APIRouter
from fastapi.params import Security

from geenii.server.agents_routes import router as agents_router
from geenii.server.apps_routes import router as apps_router
from geenii.server.ai_routes import router as ai_router
from geenii.server.public_routes import router as public_router
from geenii.server.chat_routes import router as chat_router
from geenii.server.daemon_routes import router as daemon_router
from geenii.server.flow_routes import router as flow_router
from geenii.server.mail_routes import router as mail_router
from geenii.server.mcp_routes import router as mcp_router
from geenii.server.pm_routes import router as pm_router
from geenii.server.projects_routes import router as projects_router
from geenii.server.scheduler_routes import router as scheduler_router
from geenii.server.security import dep_current_user
from geenii.server.settings_routes import router as settings_router
from geenii.server.skills_routes import router as skills_router
from geenii.server.supervisor_routes import router as supervisor_router
from geenii.server.stats_routes import router as stats_router
from geenii.server.tools_routes import router as tools_router
from geenii.server.ff import router as ff_router
from geenii.server.browser_ext import router as browser_ext_router

# from geeniid.server.routes.route_settings import router as settings_router
# from geeniid.server.routes.route_skills import router as skills_router
# from geeniid.server.routes.route_mcp_admin import router as mcp_router
# from geeniid.server.routes.route_scheduler import router as scheduler_router
# from geeniid.chat.chat_server_routes import router as chat_router
# from geenii.server.routes.route_ap import router as ap_router
# from geenii.server.routes.route_pubsub import router as pubsub_router
# from geenii.server.routes.route_ws import router as ws_router

# API Routes
API_ROUTE_PREFIX = "/api/v1"

app_router = APIRouter()
app_router.include_router(public_router, prefix=API_ROUTE_PREFIX)
app_router.include_router(daemon_router, prefix=API_ROUTE_PREFIX, dependencies=[Security(dep_current_user)])
app_router.include_router(scheduler_router, prefix=API_ROUTE_PREFIX, dependencies=[Security(dep_current_user)])
app_router.include_router(supervisor_router, prefix=API_ROUTE_PREFIX, dependencies=[Security(dep_current_user)])
app_router.include_router(apps_router, prefix=API_ROUTE_PREFIX, dependencies=[Security(dep_current_user)])
app_router.include_router(pm_router, prefix=API_ROUTE_PREFIX, dependencies=[Security(dep_current_user)])
app_router.include_router(agents_router, prefix=API_ROUTE_PREFIX, dependencies=[Security(dep_current_user)])
app_router.include_router(tools_router, prefix=API_ROUTE_PREFIX, dependencies=[Security(dep_current_user)])
app_router.include_router(ai_router, prefix=API_ROUTE_PREFIX, dependencies=[Security(dep_current_user)])
app_router.include_router(chat_router, prefix=API_ROUTE_PREFIX, dependencies=[Security(dep_current_user)])
app_router.include_router(mcp_router, prefix=API_ROUTE_PREFIX, dependencies=[Security(dep_current_user)])
app_router.include_router(skills_router, prefix=API_ROUTE_PREFIX, dependencies=[Security(dep_current_user)])
app_router.include_router(stats_router, prefix=API_ROUTE_PREFIX, dependencies=[Security(dep_current_user)])
app_router.include_router(projects_router, prefix=API_ROUTE_PREFIX, dependencies=[Security(dep_current_user)])
app_router.include_router(settings_router, prefix=API_ROUTE_PREFIX, dependencies=[Security(dep_current_user)])
app_router.include_router(flow_router, prefix=API_ROUTE_PREFIX, dependencies=[Security(dep_current_user)])
app_router.include_router(mail_router, prefix=API_ROUTE_PREFIX, dependencies=[Security(dep_current_user)])
# app_router.include_router(ff_router)
# app_router.include_router(browser_ext_router)
# app_router.include_router(chat_router, prefix=API_ROUTE_PREFIX, dependencies=[Security(dep_current_user)])
# app_router.include_router(scheduler_router, prefix=API_ROUTE_PREFIX, dependencies=[Security(dep_current_user)])
# app_router.include_router(settings_router, prefix=API_ROUTE_PREFIX, dependencies=[Security(dep_current_user)])
# app_router.include_router(ap_router)
# app_router.include_router(pubsub_router)
# app_router.include_router(ws_router)
