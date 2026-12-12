from datetime import datetime
from enum import Enum

from sqlalchemy import Computed, DateTime, Integer, String, Text
from sqlalchemy import Enum as SQLEnum
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.models.auditable import AuditableMixin

class StatusEnum(str, Enum):
    PENDIENTE = "PENDIENTE"
    EN_PROCESO = "EN_PROCESO"
    COMPLETADO = "COMPLETADO"
    DESCARTADO = "DESCARTADO"


LIVE_STATUSES = (StatusEnum.PENDIENTE, StatusEnum.EN_PROCESO)


class SobreFoto(AuditableMixin, Base):
    __tablename__ = "sobres_fotos"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    filepath: Mapped[str | None] = mapped_column(Text, nullable=True)
    thumb_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[StatusEnum] = mapped_column(
        SQLEnum(StatusEnum, name="status_enum", native_enum=False, length=20),
        nullable=False,
    )
    locked_by_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_by: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    registro_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Un mismo filename solo puede estar una vez en la cola viva.
    # Al pasar a COMPLETADO o DESCARTADO el valor queda NULL y el nombre se puede volver a subir.
    filename_en_cola: Mapped[str | None] = mapped_column(
        String(255),
        Computed(
            "CASE WHEN status IN ('PENDIENTE', 'EN_PROCESO') THEN filename ELSE NULL END",
            persisted=True,
        ),
        unique=True,
    )
