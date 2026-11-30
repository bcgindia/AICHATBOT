import logging

import uopy
from fastapi import HTTPException

from api.core.universe import universe_session

logger = logging.getLogger(__name__)

# Report backend health only when a UniVerse connection can be opened.
def health():
    try:
        with universe_session():
            return {"status": "ok", "account": "DEMO"}
    except uopy.UOError as exc:
        logger.exception("Unable to connect to the UniVerse DEMO account")
        raise HTTPException(status_code=503, detail="UniVerse DEMO account is unavailable.") from exc
