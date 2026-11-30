# Registers the backend health-check endpoint.
from fastapi import APIRouter

from api.services.health import health

router = APIRouter()
router.add_api_route("/health", health, methods=["GET"])
