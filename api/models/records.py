# Request schemas for direct record lookup and natural-language lookup requests.
from pydantic import BaseModel, Field


class RecordLookupRequest(BaseModel):
    universe_file: str = Field(min_length=1, max_length=128)
    record_id: str = Field(min_length=1, max_length=255)
    fields: list[str] = Field(min_length=1, max_length=30)


class RecordAskRequest(BaseModel):
    universe_file: str = Field(min_length=1, max_length=128)
    request: str = Field(min_length=1, max_length=4000)
    fields: list[str] = Field(min_length=1, max_length=30)
