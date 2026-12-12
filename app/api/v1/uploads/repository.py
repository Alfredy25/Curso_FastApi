from datetime import datetime

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

from app.models import SobreFoto
from app.models.sobres_fotos import LIVE_STATUSES, StatusEnum


class SobreFotoRepository:
    def __init__(self, db: Session):
        self.db = db

    def get_by_id(self, foto_id: int) -> SobreFoto | None:
        return self.db.get(SobreFoto, foto_id)

    def get_by_id_for_update(self, foto_id: int) -> SobreFoto | None:
        stmt = select(SobreFoto).where(SobreFoto.id == foto_id).with_for_update()
        return self.db.scalar(stmt)

    def get_by_filename_en_cola(self, filename: str) -> SobreFoto | None:
        stmt = select(SobreFoto).where(
            SobreFoto.filename == filename,
            SobreFoto.status.in_(LIVE_STATUSES),
        )
        return self.db.scalar(stmt)

    def list_by_status(self, statuses: list[StatusEnum]) -> list[SobreFoto]:
        stmt = (
            select(SobreFoto)
            .where(SobreFoto.status.in_(statuses))
            .order_by(SobreFoto.id)
        )
        return list(self.db.scalars(stmt).all())

    def create(
        self,
        filename: str,
        filepath: str,
        thumb_path: str,
        created_by: int,
        updated_by: int,
    ) -> SobreFoto:
        foto = SobreFoto(
            filename=filename,
            filepath=filepath,
            thumb_path=thumb_path,
            status=StatusEnum.PENDIENTE,
            locked_by_user_id=None,
            locked_at=None,
            created_by=created_by,
            updated_by=updated_by,
        )
        self.db.add(foto)
        self.db.flush()
        return foto

    def try_acquire_lock(self, foto_id: int, user_id: int, now: datetime, cutoff: datetime) -> int:
        stmt = (
            update(SobreFoto)
            .where(SobreFoto.id == foto_id)
            .where(
                or_(
                    SobreFoto.status == StatusEnum.PENDIENTE,
                    and_(
                        SobreFoto.status == StatusEnum.EN_PROCESO,
                        SobreFoto.locked_by_user_id == user_id,
                    ),
                    and_(
                        SobreFoto.status == StatusEnum.EN_PROCESO,
                        or_(
                            SobreFoto.locked_at.is_(None),
                            SobreFoto.locked_at < cutoff,
                        ),
                    ),
                )
            )
            .values(
                status=StatusEnum.EN_PROCESO,
                locked_by_user_id=user_id,
                locked_at=now,
                updated_by=user_id,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        result = self.db.execute(stmt)
        return result.rowcount or 0

    def clear_lock_if_owner(self, foto_id: int, user_id: int, now: datetime) -> int:
        stmt = (
            update(SobreFoto)
            .where(SobreFoto.id == foto_id)
            .where(SobreFoto.status == StatusEnum.EN_PROCESO)
            .where(SobreFoto.locked_by_user_id == user_id)
            .values(
                status=StatusEnum.PENDIENTE,
                locked_by_user_id=None,
                locked_at=None,
                updated_by=user_id,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        result = self.db.execute(stmt)
        return result.rowcount or 0

    def renew_lock_if_owner(self, foto_id: int, user_id: int, now: datetime, cutoff: datetime) -> int:
        stmt = (
            update(SobreFoto)
            .where(SobreFoto.id == foto_id)
            .where(SobreFoto.status == StatusEnum.EN_PROCESO)
            .where(SobreFoto.locked_by_user_id == user_id)
            .where(SobreFoto.locked_at.is_not(None))
            .where(SobreFoto.locked_at >= cutoff)
            .values(
                locked_at=now,
                updated_by=user_id,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )
        result = self.db.execute(stmt)
        return result.rowcount or 0

    def mark_done_if_owner(
        self,
        foto_id: int,
        user_id: int,
        new_status: StatusEnum,
        now: datetime,
        cutoff: datetime,
        registro_id: int | None,
    ) -> int:
        stmt = (
            update(SobreFoto)
            .where(SobreFoto.id == foto_id)
            .where(SobreFoto.status == StatusEnum.EN_PROCESO)
            .where(SobreFoto.locked_by_user_id == user_id)
            .where(SobreFoto.locked_at.is_not(None))
            .where(SobreFoto.locked_at >= cutoff)
            .values(
                status=new_status,
                completed_by=user_id,
                completed_at=now,
                updated_by=user_id,
                updated_at=now,
                registro_id=registro_id,
                filepath=None,
                thumb_path=None,
            )
            .execution_options(synchronize_session=False)
        )
        result = self.db.execute(stmt)
        return result.rowcount or 0
