import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiofiles
from fastapi import HTTPException, UploadFile, status
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.responses import FileResponse

from app.api.v1.auth.router import FAKE_USERS
from app.api.v1.uploads.repository import SobreFotoRepository
from app.api.v1.uploads.schemas import (
    FotoEstadoPublic,
    FotoQueueItem,
    FotoQueueResponse,
    LockPublic,
    ResponseUploads,
    UploadItem,
)
from app.models.sobres_fotos import LIVE_STATUSES, StatusEnum, SobreFoto

MEDIA_DIR = "app/media/"
ALLOW_MIME = {"image/png", "image/jpg", "image/jpeg"}
MAX_MB = int(os.getenv("MAX_UPLOAD_MB", "10"))
CHUNKS = 1024 * 1024
THUMB_LONG_SIDE = 88
THUMB_QUALITY = 70
LOCK_TTL = timedelta(minutes=10)
TERMINAL = (StatusEnum.COMPLETADO, StatusEnum.DESCARTADO)


def write_thumbnail(src: Path, dest: Path) -> None:
    with Image.open(src) as image:
        image = ImageOps.exif_transpose(image)
        if image.mode != "RGB":
            image = image.convert("RGB")
        image.thumbnail((THUMB_LONG_SIDE, THUMB_LONG_SIDE), Image.Resampling.LANCZOS)
        dest.parent.mkdir(parents=True, exist_ok=True)
        image.save(dest, format="JPEG", quality=THUMB_QUALITY, optimize=True)


def _unlink(path: str | Path | None) -> None:
    if not path:
        return
    try:
        os.remove(path)
    except FileNotFoundError:
        return


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _lock_expires_at(foto: SobreFoto) -> datetime | None:
    locked_at = _aware(foto.locked_at)
    if locked_at is None:
        return None
    return locked_at + LOCK_TTL


def _lock_expired(foto: SobreFoto, now: datetime) -> bool:
    expires = _lock_expires_at(foto)
    if expires is None:
        return True
    return now >= expires


def resolve_fake_user_id(current_user: dict) -> int:
    user = FAKE_USERS.get(current_user.get("email"))
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Usuario no registrado",
        )
    return int(user["id"])


def not_found(foto_id: int) -> None:
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"No se encuentra la foto con id {foto_id}",
    )


def file_not_found() -> None:
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="archivo no encontrado",
    )


def foto_bloqueada(user_id: int | None) -> None:
    if user_id is None:
        detail = "Foto bloqueada"
    else:
        detail = f"Foto bloqueada por el usuario {user_id}"
    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


def debe_bloquear() -> None:
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Debe bloquear de nuevo",
    )


def no_en_cola() -> None:
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="La foto ya no está en la cola",
    )


def _media_type(path: str) -> str:
    ext = Path(path).suffix.lower()
    if ext == ".png":
        return "image/png"
    if ext in {".jpg", ".jpeg"}:
        return "image/jpeg"
    return "application/octet-stream"


class SobreFotoService:
    def __init__(self, db: Session, upload_dir: Path):
        self.db = db
        self.upload_dir = Path(upload_dir)
        self.repo = SobreFotoRepository(db)

    async def saved_uploaded_images(self, files: list[UploadFile], user: dict) -> ResponseUploads:
        user_id = resolve_fake_user_id(user)
        if not self.upload_dir.exists():
            self.upload_dir.mkdir(parents=True, exist_ok=True)
        items: list[UploadItem] = []
        for file in files:
            items.append(await self._ingest_one(file, user_id))
        created = sum(1 for item in items if item.result == "created")
        skipped = sum(1 for item in items if item.result == "skipped")
        errors = sum(1 for item in items if item.result == "error")
        return ResponseUploads(
            message=(
                f"Se procesaron {len(items)} archivos: "
                f"{created} creados, {skipped} omitidos, {errors} con error"
            ),
            items=items,
        )

    async def _ingest_one(self, file: UploadFile, user_id: int) -> UploadItem:
        filename = file.filename or "sin_nombre"
        if self.repo.get_by_filename_en_cola(filename):
            self.db.rollback()
            return UploadItem(filename=filename, result="skipped",
                              detail="Ya existe en la cola con el mismo nombre")
        self.db.rollback()

        if file.content_type not in ALLOW_MIME:
            return UploadItem(
                filename=filename,
                result="error",
                detail="Solo se permiten imágenes PNG, JPG o JPEG",
            )

        try:
            image = Image.open(file.file)
            image.verify()
            await file.seek(0)
        except (UnidentifiedImageError, OSError):
            return UploadItem(
                filename=filename,
                result="error",
                detail="El archivo no es una imagen válida",
            )

        ext = Path(filename).suffix.lower()
        if ext not in {".png", ".jpg", ".jpeg"}:
            ext = ".png" if file.content_type == "image/png" else ".jpg"
        stored_name = f"{uuid.uuid4().hex}{ext}"
        dest = self.upload_dir / stored_name
        thumb = self.upload_dir / f"{dest.stem}_thumb.jpg"

        try:
            async with aiofiles.open(dest, "wb") as buffer:
                while chunk := await file.read(CHUNKS):
                    await buffer.write(chunk)

            size = dest.stat().st_size
            if size > MAX_MB * 1024 * 1024:
                _unlink(dest)
                return UploadItem(
                    filename=filename,
                    result="error",
                    detail=f"archivo demasiado grande (>{MAX_MB} MB)",
                )

            try:
                write_thumbnail(dest, thumb)
            except (UnidentifiedImageError, OSError):
                _unlink(dest)
                _unlink(thumb)
                return UploadItem(
                    filename=filename,
                    result="error",
                    detail="No se pudo generar la miniatura",
                )

            try:
                foto = self.repo.create(
                    filename=filename,
                    filepath=str(dest),
                    thumb_path=str(thumb),
                    created_by=user_id,
                    updated_by=user_id,
                )
                self.db.commit()
            except IntegrityError:
                self.db.rollback()
                _unlink(dest)
                _unlink(thumb)
                return UploadItem(
                    filename=filename,
                    result="skipped",
                    detail="Ya existe en la cola con el mismo nombre",
                )

            return UploadItem(filename=filename, result="created", id=foto.id)
        except Exception:
            self.db.rollback()
            _unlink(dest)
            _unlink(thumb)
            return UploadItem(
                filename=filename,
                result="error",
                detail="No se pudo guardar el archivo",
            )

    def list_fotos(self, status_query: str) -> FotoQueueResponse:
        statuses = _parse_statuses(status_query)
        fotos = self.repo.list_by_status(statuses)
        return FotoQueueResponse(items=[_to_queue_item(foto) for foto in fotos])

    def get_thumb(self, foto_id: int) -> FileResponse:
        foto = self.repo.get_by_id(foto_id)
        if foto is None:
            not_found(foto_id)
        if foto.status not in LIVE_STATUSES or not foto.thumb_path or not Path(str(foto.thumb_path)).is_file():
            file_not_found()
        return FileResponse(str(foto.thumb_path), media_type="image/jpeg")

    def get_archivo(self, foto_id: int, current_user: dict) -> FileResponse:
        user_id = resolve_fake_user_id(current_user)
        foto = self.repo.get_by_id(foto_id)
        if foto is None:
            not_found(foto_id)
        now = _utcnow()
        owner_alive = (
            foto.status == StatusEnum.EN_PROCESO
            and foto.locked_by_user_id == user_id
            and not _lock_expired(foto, now)
        )
        if not owner_alive:
            other_alive = (
                foto.status == StatusEnum.EN_PROCESO
                and foto.locked_by_user_id not in (None, user_id)
                and not _lock_expired(foto, now)
            )
            if other_alive:
                foto_bloqueada(foto.locked_by_user_id)
            if foto.status in TERMINAL or not foto.filepath or not Path(foto.filepath).is_file():
                file_not_found()
            debe_bloquear()
        if not foto.filepath or not Path(foto.filepath).is_file():
            file_not_found()
        return FileResponse(foto.filepath, media_type=_media_type(foto.filepath), filename=foto.filename)

    def bloquear(self, foto_id: int, current_user: dict) -> LockPublic:
        user_id = resolve_fake_user_id(current_user)
        now = _utcnow()
        cutoff = now - LOCK_TTL
        self._lock_row_on_mysql(foto_id)
        changed = self.repo.try_acquire_lock(foto_id, user_id, now, cutoff)
        if not changed:
            self.db.rollback()
            self._raise_after_failed_lock(foto_id)
        self.db.commit()
        foto = self._require(foto_id)
        return _to_lock(foto)

    def desbloquear(self, foto_id: int, current_user: dict) -> FotoEstadoPublic:
        user_id = resolve_fake_user_id(current_user)
        now = _utcnow()
        self._lock_row_on_mysql(foto_id)
        changed = self.repo.clear_lock_if_owner(foto_id, user_id, now)
        if not changed:
            self.db.rollback()
            foto = self.repo.get_by_id(foto_id)
            if foto is None:
                not_found(foto_id)
            if foto.locked_by_user_id not in (None, user_id):
                foto_bloqueada(foto.locked_by_user_id)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="La foto no está bloqueada por ti",
            )
        self.db.commit()
        foto = self._require(foto_id)
        return FotoEstadoPublic(id=foto.id, status=foto.status, message="Foto devuelta a la cola")

    def completar(self, foto_id: int, current_user: dict, registro_id: int | None) -> FotoEstadoPublic:
        return self._cerrar(foto_id, current_user, StatusEnum.COMPLETADO, registro_id, "Foto completada")

    def descartar(self, foto_id: int, current_user: dict) -> FotoEstadoPublic:
        return self._cerrar(foto_id, current_user, StatusEnum.DESCARTADO, None, "Foto descartada")

    def heartbeat(self, foto_id: int, current_user: dict) -> LockPublic:
        user_id = resolve_fake_user_id(current_user)
        now = _utcnow()
        cutoff = now - LOCK_TTL
        self._lock_row_on_mysql(foto_id)
        changed = self.repo.renew_lock_if_owner(foto_id, user_id, now, cutoff)
        if not changed:
            self.db.rollback()
            self._raise_not_owner_or_expired(foto_id, user_id)
        self.db.commit()
        return _to_lock(self._require(foto_id))

    def _cerrar(
            self, foto_id: int, current_user: dict, new_status: StatusEnum,
            registro_id: int | None, message: str,
    ) -> FotoEstadoPublic:
        user_id = resolve_fake_user_id(current_user)
        foto = self.repo.get_by_id(foto_id)
        if foto is None:
            not_found(foto_id)
        paths = (foto.filepath, foto.thumb_path)
        self.db.rollback()

        now = _utcnow()
        cutoff = now - LOCK_TTL
        self._lock_row_on_mysql(foto_id)
        changed = self.repo.mark_done_if_owner(
            foto_id, user_id, new_status, now, cutoff, registro_id
        )
        if not changed:
            self.db.rollback()
            self._raise_not_owner_or_expired(foto_id, user_id)
        self.db.commit()
        for path in paths:
            _unlink(path)
        done = self._require(foto_id)
        return FotoEstadoPublic(id=done.id, status=done.status, message=message)

    def _lock_row_on_mysql(self, foto_id: int) -> None:
        bind = self.db.get_bind()
        if bind is None or bind.dialect.name == "sqlite":
            return
        foto = self.repo.get_by_id_for_update(foto_id)
        if foto is None:
            self.db.rollback()
            not_found(foto_id)
        if foto.status in TERMINAL:
            self.db.rollback()
            no_en_cola()

    def _require(self, foto_id: int) -> SobreFoto:
        foto = self.repo.get_by_id(foto_id)
        if foto is None:
            not_found(foto_id)
        return foto

    def _raise_after_failed_lock(self, foto_id: int) -> None:
        foto = self.repo.get_by_id(foto_id)
        if foto is None:
            not_found(foto_id)
        if foto.status in TERMINAL:
            no_en_cola()
        foto_bloqueada(foto.locked_by_user_id)

    def _raise_not_owner_or_expired(self, foto_id: int, user_id: int) -> None:
        foto = self.repo.get_by_id(foto_id)
        if foto is None:
            not_found(foto_id)
        if foto.status in TERMINAL:
            no_en_cola()
        now = _utcnow()
        if (
            foto.status == StatusEnum.EN_PROCESO
            and foto.locked_by_user_id not in (None, user_id)
            and not _lock_expired(foto, now)
        ):
            foto_bloqueada(foto.locked_by_user_id)
        debe_bloquear()


def _parse_statuses(raw: str) -> list[StatusEnum]:
    aliases = {
        "pendiente": StatusEnum.PENDIENTE,
        "en_proceso": StatusEnum.EN_PROCESO,
        "en-proceso": StatusEnum.EN_PROCESO,
        "completado": StatusEnum.COMPLETADO,
        "descartado": StatusEnum.DESCARTADO,
    }
    parsed: list[StatusEnum] = []
    for part in raw.split(","):
        key = part.strip().lower()
        if not key:
            continue
        if key not in aliases:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"status desconocido: {part.strip()}",
            )
        parsed.append(aliases[key])
    return parsed or [StatusEnum.PENDIENTE, StatusEnum.EN_PROCESO]


def _to_queue_item(foto: SobreFoto) -> FotoQueueItem:
    return FotoQueueItem(
        id=foto.id,
        filename=foto.filename,
        status=foto.status,
        locked_by_user_id=foto.locked_by_user_id,
        locked_at=_aware(foto.locked_at),
        lock_expires_at=_lock_expires_at(foto),
        uploaded_at=_aware(foto.created_at),
        thumb_url=f"/api/fotos/{foto.id}/thumb",
    )


def _to_lock(foto: SobreFoto) -> LockPublic:
    expires = _lock_expires_at(foto)
    locked_at = _aware(foto.locked_at)
    if locked_at is None or expires is None or foto.locked_by_user_id is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="No se pudo confirmar el bloqueo",
        )
    return LockPublic(
        id=foto.id,
        status=foto.status,
        locked_by_user_id=foto.locked_by_user_id,
        locked_at=locked_at,
        lock_expires_at=expires,
    )
