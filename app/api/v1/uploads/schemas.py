from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field
from app.models.sobres_fotos import StatusEnum

class ResponseUploads(BaseModel):
    message: str
    detalles: List[PicPublic]

class PicPublic(BaseModel):
    id: int
    filename: str
    filepath: str
    status: StatusEnum
    locked_by_user_id: Optional[int] = Field(default=None)
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)
