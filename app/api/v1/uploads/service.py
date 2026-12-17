import os
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NoReturn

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

ALLOW_MIME = {"image/png", "image/jpg", "image/jpeg"}
ALLOWED_EXTENSIONS = {".png", ".jpg", ".jpeg"}
MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}
STATUS_ALIASES = {
    "pendiente": StatusEnum.PENDIENTE,
    "en_proceso": StatusEnum.EN_PROCESO,
    "en-proceso": StatusEnum.EN_PROCESO,
    "completado": StatusEnum.COMPLETADO,
    "descartado": StatusEnum.DESCARTADO,
}
DEFAULT_QUEUE_STATUSES = [StatusEnum.PENDIENTE, StatusEnum.EN_PROCESO]
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "10"))
BYTES_PER_MB = 1024 * 1024
READ_CHUNK_BYTES = BYTES_PER_MB
THUMB_LONG_SIDE = 88
THUMB_QUALITY = 70
LOCK_TTL = timedelta(minutes=10)
TERMINAL = (StatusEnum.COMPLETADO, StatusEnum.DESCARTADO)
FALLBACK_NAME = "sin_nombre"
OCTET_STREAM = "application/octet-stream"


@dataclass(frozen=True)
class _Cierre:
    foto_id: int
    user: dict
    new_status: StatusEnum
    message: str
    registro_id: int | None = None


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


def _lock_is_current(foto: SobreFoto, now: datetime) -> bool:
    expires = _lock_expires_at(foto)
    if expires is None:
        return False
    return now < expires


def _held_by(foto: SobreFoto, user_id: int, now: datetime) -> bool:
    return (
        foto.status == StatusEnum.EN_PROCESO
        and foto.locked_by_user_id == user_id
        and _lock_is_current(foto, now)
    )


def _held_by_someone_else(foto: SobreFoto, user_id: int, now: datetime) -> bool:
    return (
        foto.status == StatusEnum.EN_PROCESO
        and foto.locked_by_user_id not in (None, user_id)
        and _lock_is_current(foto, now)
    )


def _stored_file_exists(path: str | None) -> bool:
    return bool(path) and Path(path).is_file()


def _resolve_user_id(current_user: dict) -> int:
    user = FAKE_USERS.get(current_user.get("email"))
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Usuario no registrado",
        )
    return int(user["id"])


def _raise_foto_no_encontrada(foto_id: int) -> NoReturn:
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"No se encuentra la foto con id {foto_id}",
    )


def _raise_archivo_no_encontrado() -> NoReturn:
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="archivo no encontrado",
    )


def _raise_foto_bloqueada(user_id: int | None) -> NoReturn:
    if user_id is not None:
        detail = f"Foto bloqueada por el usuario {user_id}"
    else:
        detail = "Foto bloqueada"
    raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=detail)


def _raise_debe_bloquear() -> NoReturn:
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Debe bloquear de nuevo",
    )


def _raise_no_en_cola() -> NoReturn:
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="La foto ya no está en la cola",
    )


def _raise_no_bloqueada_por_ti() -> NoReturn:
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="La foto no está bloqueada por ti",
    )


def _media_type(path: str) -> str:
    return MEDIA_TYPES.get(Path(path).suffix.lower(), OCTET_STREAM)


def _stored_extension(filename: str, content_type: str | None) -> str:
    ext = Path(filename).suffix.lower()
    if ext in ALLOWED_EXTENSIONS:
        return ext
    if content_type == "image/png":
        return ".png"
    return ".jpg"


class SobreFotoService:
    def __init__(self, db: Session, upload_dir: Path):
        self.db = db
        self.upload_dir = Path(upload_dir)
        self.repo = SobreFotoRepository(db)

    async def save_uploaded_images(self, files: list[UploadFile], current_user: dict) -> ResponseUploads:
        user_id = _resolve_user_id(current_user)
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        items = [await self._ingest_one(file, user_id) for file in files]
        counts = Counter(item.result for item in items)
        created = counts["created"]
        skipped = counts["skipped"]
        errors = counts["error"]
        return ResponseUploads(
            message=(
                f"Se procesaron {len(items)} archivos: "
                f"{created} creados, {skipped} omitidos, {errors} con error"
            ),
            items=items,
        )

    async def _ingest_one(self, file: UploadFile, user_id: int) -> UploadItem:
        filename = file.filename or FALLBACK_NAME
        skipped = self._skip_duplicate_filename(filename)
        if skipped is not None:
            return skipped
        rejected = self._reject_unsupported_type(file, filename)
        if rejected is not None:
            return rejected
        invalid = await self._reject_unreadable_image(file, filename)
        if invalid is not None:
            return invalid

        dest, thumb = self._allocate_paths(filename, file.content_type)
        try:
            await self._copy_to_disk(file, dest)
            too_big = self._reject_if_too_large(dest, filename)
            if too_big is not None:
                return too_big
            thumb_error = self._create_thumbnail(dest, thumb, filename)
            if thumb_error is not None:
                return thumb_error
            return self._insert_foto(filename, dest, thumb, user_id)
        except Exception:
            self.db.rollback()
            _unlink(dest)
            _unlink(thumb)
            return UploadItem(
                filename=filename,
                result="error",
                detail="No se pudo guardar el archivo",
            )

    def _skip_duplicate_filename(self, filename: str) -> UploadItem | None:
        if self.repo.get_by_filename_en_cola(filename):
            self.db.rollback()
            return UploadItem(
                filename=filename,
                result="skipped",
                detail="Ya existe en la cola con el mismo nombre",
            )
        self.db.rollback()
        return None

    def _reject_unsupported_type(self, file: UploadFile, filename: str) -> UploadItem | None:
        if file.content_type in ALLOW_MIME:
            return None
        return UploadItem(
            filename=filename,
            result="error",
            detail="Solo se permiten imágenes PNG, JPG o JPEG",
        )

    async def _reject_unreadable_image(self, file: UploadFile, filename: str) -> UploadItem | None:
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
        return None

    def _allocate_paths(self, filename: str, content_type: str | None) -> tuple[Path, Path]:
        ext = _stored_extension(filename, content_type)
        dest = self.upload_dir / f"{uuid.uuid4().hex}{ext}"
        thumb = self.upload_dir / f"{dest.stem}_thumb.jpg"
        return dest, thumb

    async def _copy_to_disk(self, file: UploadFile, dest: Path) -> None:
        async with aiofiles.open(dest, "wb") as buffer:
            while chunk := await file.read(READ_CHUNK_BYTES):
                await buffer.write(chunk)

    def _reject_if_too_large(self, dest: Path, filename: str) -> UploadItem | None:
        if dest.stat().st_size <= MAX_UPLOAD_MB * BYTES_PER_MB:
            return None
        _unlink(dest)
        return UploadItem(
            filename=filename,
            result="error",
            detail=f"archivo demasiado grande (>{MAX_UPLOAD_MB} MB)",
        )

    def _create_thumbnail(self, dest: Path, thumb: Path, filename: str) -> UploadItem | None:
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
        return None

    def _insert_foto(self, filename: str, dest: Path, thumb: Path, user_id: int) -> UploadItem:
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

    def list_fotos(self, status_query: str) -> FotoQueueResponse:
        statuses = _parse_statuses(status_query)
        fotos = self.repo.list_by_status(statuses)
        return FotoQueueResponse(items=[_to_queue_item(foto) for foto in fotos])

    def get_thumb(self, foto_id: int) -> FileResponse:
        foto = self._require(foto_id)
        if foto.status not in LIVE_STATUSES or not _stored_file_exists(foto.thumb_path):
            _raise_archivo_no_encontrado()
        return FileResponse(str(foto.thumb_path), media_type="image/jpeg")

    def get_archivo(self, foto_id: int, current_user: dict) -> FileResponse:
        user_id = _resolve_user_id(current_user)
        foto = self._require(foto_id)
        now = _utcnow()
        if _held_by(foto, user_id, now):
            self._require_stored_file(foto.filepath)
            return self._archivo_response(foto)
        if _held_by_someone_else(foto, user_id, now):
            _raise_foto_bloqueada(foto.locked_by_user_id)
        if foto.status in TERMINAL or not _stored_file_exists(foto.filepath):
            _raise_archivo_no_encontrado()
        _raise_debe_bloquear()

    def lock_photo(self, foto_id: int, current_user: dict) -> LockPublic:
        user_id = _resolve_user_id(current_user)
        now = _utcnow()
        self._lock_row_on_mysql(foto_id)
        changed = self.repo.try_acquire_lock(foto_id, user_id, now, now - LOCK_TTL)
        self._commit_if_changed(changed, lambda: self._raise_after_failed_lock(foto_id))
        return _to_lock(self._require(foto_id))

    def desbloquear(self, foto_id: int, current_user: dict) -> FotoEstadoPublic:
        user_id = _resolve_user_id(current_user)
        now = _utcnow()
        self._lock_row_on_mysql(foto_id)
        changed = self.repo.clear_lock_if_owner(foto_id, user_id, now)
        self._commit_if_changed(changed, lambda: self._raise_unlock_failed(foto_id, user_id))
        foto = self._require(foto_id)
        return FotoEstadoPublic(id=foto.id, status=foto.status, message="Foto devuelta a la cola")

    def completar(self, foto_id: int, current_user: dict, registro_id: int | None) -> FotoEstadoPublic:
        cierre = _Cierre(
            foto_id=foto_id,
            user=current_user,
            new_status=StatusEnum.COMPLETADO,
            message="Foto completada",
            registro_id=registro_id,
        )
        return self._cerrar(cierre)

    def descartar(self, foto_id: int, current_user: dict) -> FotoEstadoPublic:
        cierre = _Cierre(
            foto_id=foto_id,
            user=current_user,
            new_status=StatusEnum.DESCARTADO,
            message="Foto descartada",
        )
        return self._cerrar(cierre)

    def heartbeat(self, foto_id: int, current_user: dict) -> LockPublic:
        user_id = _resolve_user_id(current_user)
        now = _utcnow()
        self._lock_row_on_mysql(foto_id)
        changed = self.repo.renew_lock_if_owner(foto_id, user_id, now, now - LOCK_TTL)
        self._commit_if_changed(changed, lambda: self._raise_not_owner_or_expired(foto_id, user_id))
        return _to_lock(self._require(foto_id))

    def _cerrar(self, cierre: _Cierre) -> FotoEstadoPublic:
        user_id = _resolve_user_id(cierre.user)
        foto = self._require(cierre.foto_id)
        paths = (foto.filepath, foto.thumb_path)
        self.db.rollback()

        now = _utcnow()
        self._lock_row_on_mysql(cierre.foto_id)
        changed = self.repo.mark_done_if_owner(
            cierre.foto_id,
            user_id,
            cierre.new_status,
            now,
            now - LOCK_TTL,
            cierre.registro_id,
        )
        self._commit_if_changed(
            changed,
            lambda: self._raise_not_owner_or_expired(cierre.foto_id, user_id),
        )
        for path in paths:
            _unlink(path)
        done = self._require(cierre.foto_id)
        return FotoEstadoPublic(id=done.id, status=done.status, message=cierre.message)

    def _commit_if_changed(self, changed: int, explain_failure: Callable[[], NoReturn]) -> None:
        if changed:
            self.db.commit()
            return
        self.db.rollback()
        explain_failure()

    def _lock_row_on_mysql(self, foto_id: int) -> None:
        bind = self.db.get_bind()
        if bind is None or bind.dialect.name == "sqlite":
            return
        foto = self.repo.get_by_id_for_update(foto_id)
        if foto is None:
            self.db.rollback()
            _raise_foto_no_encontrada(foto_id)
        if foto.status in TERMINAL:
            self.db.rollback()
            _raise_no_en_cola()

    def _require(self, foto_id: int) -> SobreFoto:
        foto = self.repo.get_by_id(foto_id)
        if foto is None:
            _raise_foto_no_encontrada(foto_id)
        return foto

    def _require_stored_file(self, path: str | None) -> None:
        if _stored_file_exists(path):
            return
        _raise_archivo_no_encontrado()

    def _archivo_response(self, foto: SobreFoto) -> FileResponse:
        return FileResponse(
            foto.filepath,
            media_type=_media_type(foto.filepath),
            filename=foto.filename,
        )

    def _raise_after_failed_lock(self, foto_id: int) -> NoReturn:
        foto = self._require(foto_id)
        if foto.status in TERMINAL:
            _raise_no_en_cola()
        _raise_foto_bloqueada(foto.locked_by_user_id)

    def _raise_unlock_failed(self, foto_id: int, user_id: int) -> NoReturn:
        foto = self._require(foto_id)
        if foto.locked_by_user_id not in (None, user_id):
            _raise_foto_bloqueada(foto.locked_by_user_id)
        _raise_no_bloqueada_por_ti()

    def _raise_not_owner_or_expired(self, foto_id: int, user_id: int) -> NoReturn:
        foto = self._require(foto_id)
        if foto.status in TERMINAL:
            _raise_no_en_cola()
        if _held_by_someone_else(foto, user_id, _utcnow()):
            _raise_foto_bloqueada(foto.locked_by_user_id)
        _raise_debe_bloquear()


def _parse_statuses(raw: str) -> list[StatusEnum]:
    parsed: list[StatusEnum] = []
    for part in raw.split(","):
        key = part.strip().lower()
        if not key:
            continue
        status_value = STATUS_ALIASES.get(key)
        if status_value is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"status desconocido: {part.strip()}",
            )
        parsed.append(status_value)
    return parsed or DEFAULT_QUEUE_STATUSES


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
    owner_id = foto.locked_by_user_id
    if locked_at is None or expires is None or owner_id is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="No se pudo confirmar el bloqueo",
        )
    return LockPublic(
        id=foto.id,
        status=foto.status,
        locked_by_user_id=owner_id,
        locked_at=locked_at,
        lock_expires_at=expires,
    )
