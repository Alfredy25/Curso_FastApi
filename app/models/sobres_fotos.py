from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy import Integer, String, Text, Enum as SQLEnum
from app.core.db import Base
from app.models.auditable import AuditableMixin
from enum import Enum


class StatusEnum(str, Enum):
    PENDIENTE = "PENDIENTE"
    EN_PROCESO = "EN_PROCESO"
    COMPLETADO = "COMPLETADO"

class SobresFotos(AuditableMixin, Base):
    __tablename__ = "sobres_fotos"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, index=True)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    filepath: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(SQLEnum(StatusEnum, name="status_enum"), nullable=False)
    locked_by_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

