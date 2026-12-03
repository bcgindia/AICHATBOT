import logging

import uopy
from fastapi import HTTPException
import os

from api.core.universe import universe_session

logger = logging.getLogger(__name__)

# Report backend health only when a UniVerse connection can be opened.
def health():
    try:
        with universe_session():
            account = os.environ.get("UNIVERSE_ACCOUNT", "").strip()
            return {"status": "ok", "account": account or "configured"}
    except uopy.UOError as exc:
        logger.exception("Unable to connect to the configured UniVerse account")
        raise HTTPException(status_code=503, detail="The configured UniVerse account is unavailable.") from exc
