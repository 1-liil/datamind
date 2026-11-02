from fastapi import APIRouter

from app.api.routes import items, knowledge, login, private, users, utils
from app.core.config import settings
from app.api.routes import datasets

api_router = APIRouter()
api_router.include_router(login.router)
api_router.include_router(users.router)
api_router.include_router(utils.router)
api_router.include_router(items.router)
api_router.include_router(knowledge.router)
api_router.include_router(datasets.router)

if settings.FASTAPI_ENV == "development":
    api_router.include_router(private.router)
