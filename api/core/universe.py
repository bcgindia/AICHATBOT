import os
from contextlib import contextmanager
from typing import Iterator

import uopy
from fastapi import HTTPException

from api.core import config


# Open a UniVerse session and ensure it is closed after each operation.
@contextmanager
def universe_session() -> Iterator[uopy._session.Session]:
    session = uopy.connect(
        host=os.environ["UNIVERSE_HOST"],
        user=os.environ["UNIVERSE_USER"],
        password=os.environ["UNIVERSE_PASSWORD"],
        account=os.environ.get("UNIVERSE_ACCOUNT", "").strip() or config.UNIVERSE_ACCOUNT,
    )
    try:
        yield session
    finally:
        session.close()


# Load supported field metadata from a UniVerse file dictionary.
def read_dictionary_fields(
    session: uopy._session.Session,
    universe_file: str,
) -> dict[str, dict[str, str | int]]:
    fields: dict[str, dict[str, str | int]] = {}
    with uopy.File(universe_file, dict_flag=1, session=session) as dictionary:
        record_ids = uopy.List(session=session).select(dictionary).read_list().list
        for field_name in record_ids:
            if str(field_name).startswith("@"):
                continue
            entry = dictionary.read(field_name).list
            if not entry:
                continue
            type_parts = str(entry[0]).strip().split(maxsplit=1)
            if not type_parts:
                continue
            field_type = type_parts[0].upper()
            if field_type not in {"D", "I", "V"}:
                continue
            try:
                attribute = int(entry[1])
            except (IndexError, TypeError, ValueError):
                attribute = 0
            description = str(entry[3]).strip() if len(entry) > 3 else ""
            fields[str(field_name).casefold()] = {
                "name": str(field_name),
                "type": field_type,
                "attribute": attribute,
                "description": description,
                "conversion_code": str(entry[2]).strip() if len(entry) > 2 else "",
                "expression": str(entry[1]).strip() if field_type in {"I", "V"} and len(entry) > 1 else "",
            }
    return fields


# Confirm that the requested UniVerse file exists before accessing it.
def require_file(session: uopy._session.Session, universe_file: str) -> str:
    file_name = universe_file.strip()
    if not file_name:
        raise HTTPException(status_code=404, detail="UniVerse file name is empty.")

    try:
        with uopy.File(file_name, session=session):
            pass
    except uopy.UOError as exc:
        if exc.code in {14002, 31000, 31001}:
            raise HTTPException(
                status_code=404,
                detail=f"UniVerse file '{file_name}' was not found in the configured account.",
            ) from exc
        raise
    return file_name
