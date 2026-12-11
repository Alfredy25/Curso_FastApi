from fastapi import APIRouter, File, UploadFile, HTTPException, status
import os
import shutil
import uuid
from pathlib import Path
from PIL import Image, UnidentifiedImageError
from sqlalchemy.orm import Session
from starlette.responses import FileResponse
from typing import List

from app.api.v1.auth.router import FAKE_USERS
from app.api.v1.uploads.schemas import PicPublic, ResponseUploads
from app.models.sobres_fotos import StatusEnum, SobresFotos

MEDIA_DIR = "app/media/"
ALLOW_MIME = ["image/png", "image/jpg", "image/jpeg"]
MAX_MB = int(os.getenv("MAX_UPLOAD_MB", "10"))
CHUNKS = 1024 * 1024

def bad_request():
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Solo se permiten imágenes PNG, JPG o JPEG"
    )

def not_acceptable():
    raise HTTPException(
        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
        detail=f"archivo demasiado grande (>{MAX_MB} MB)"
    )

def image_not_valid():
    raise HTTPException(
            status_code=400,
            detail="El archivo no es una imagen válida"
    )

def ensure_media_dir() -> None:
    os.makedirs(MEDIA_DIR, exist_ok=True)


def saved_uploaded_images(
        files: List[UploadFile],
        user: dict,
        db: Session,
) -> ResponseUploads:
    results = []
    user_id = FAKE_USERS.get(user["email"])
    for file in files:
        if file.content_type not in ALLOW_MIME:
            raise bad_request()

        try:
            image = Image.open(file.file)
            image.verify()
            file.file.seek(0)
        except UnidentifiedImageError:
            raise bad_request()

        filename = file.filename
        ext = Path(file.filename).suffix
        unic_file_name = f"{uuid.uuid4().hex}{ext}"
        filepath = os.path.join(MEDIA_DIR, unic_file_name)

        with open(filepath, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer, length=CHUNKS)

        size = os.path.getsize(filepath)
        if size > MAX_MB * 1024 * 1024:
            os.remove(filepath)
            raise image_not_valid()

        sobre_orm = SobresFotos(
            filename=filename,
            filepath=filepath,
            status=StatusEnum.PENDIENTE,
            created_by= user_id.get("id"),
            updated_by= user_id.get("id")
        )

        db.add(sobre_orm)
        db.commit()
        db.refresh(sobre_orm)

        results.append(
            PicPublic.model_validate(sobre_orm, from_attributes=True)
        )
    return ResponseUploads(
        message=f"Se procesaron {len(results)} fotos correctamente",
        detalles=results,
    )


async def get_foto(foto_id: str):
    file_path = os.path.join(MEDIA_DIR, foto_id)
    if not file_path:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="archivo no encontrado"
        )
    return FileResponse(file_path, media_type="image/jpg")
