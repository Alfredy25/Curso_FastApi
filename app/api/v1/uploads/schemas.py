from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field

from app.models.sobres_fotos import StatusEnum


class UploadItem(BaseModel):
    filename: str
    result: Literal["created", "skipped", "error"]
    id: Optional[int] = None
    detail: Optional[str] = None


class ResponseUploads(BaseModel):
    message: str
    items: list[UploadItem]


class FotoQueueItem(BaseModel):
    id: int
    filename: str
    status: StatusEnum
    locked_by_user_id: Optional[int] = None
    locked_at: Optional[datetime] = None
    lock_expires_at: Optional[datetime] = None
    uploaded_at: datetime
    thumb_url: str


class FotoQueueResponse(BaseModel):
    items: list[FotoQueueItem]


class LockPublic(BaseModel):
    id: int
    status: StatusEnum
    locked_by_user_id: int
    locked_at: datetime
    lock_expires_at: datetime


class FotoEstadoPublic(BaseModel):
    id: int
    status: StatusEnum
    message: str


class CompletarIn(BaseModel):
    registro_id: Optional[int] = Field(default=None)
