from datetime import datetime
from pathlib import Path

from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker

from app.models.sobres_fotos import SobreFoto

_REQUIRED = (
    "thumb_path",
    "locked_at",
    "completed_by",
    "completed_at",
    "registro_id",
    "filename_en_cola",
)


def ensure_sobres_fotos_schema(engine: Engine) -> None:
    """Alinea sobres_fotos con el modelo.

    create_all no altera una tabla que ya existe. Si el esquema es el anterior
    (sin miniatura ni caducidad del lock), se reconstruye la tabla conservando las filas.
    """
    if not inspect(engine).has_table("sobres_fotos"):
        return
    if engine.dialect.name != "sqlite":
        columns = {col["name"] for col in inspect(engine).get_columns("sobres_fotos")}
        if any(name not in columns for name in _REQUIRED):
            raise RuntimeError(
                "sobres_fotos tiene un esquema viejo. Aplica una migración antes de arrancar."
            )
        return

    with engine.connect() as conn:
        if _schema_actual(conn):
            return
        rows = conn.execute(
            text(
                "SELECT id, filename, filepath, status, locked_by_user_id, "
                "created_at, updated_at, created_by, updated_by "
                "FROM sobres_fotos ORDER BY id"
            )
        ).mappings().all()
        payload = _dedupe_live_filenames([_coerce_row(dict(row)) for row in rows])
        conn.commit()
        conn.execute(text("ALTER TABLE sobres_fotos RENAME TO sobres_fotos_old"))
        conn.commit()
        try:
            SobreFoto.__table__.create(conn)
            conn.commit()
            if payload:
                conn.execute(SobreFoto.__table__.insert(), payload)
                conn.commit()
            conn.execute(text("DROP TABLE sobres_fotos_old"))
            conn.commit()
        except Exception:
            _restore_previous_table(conn)
            raise

    _backfill_thumbs(engine)


def _coerce_row(row: dict) -> dict:
    for key in ("created_at", "updated_at", "locked_at", "completed_at"):
        if key in row:
            row[key] = _parse_datetime(row[key])
    return row


def _dedupe_live_filenames(rows: list[dict]) -> list[dict]:
    """El esquema nuevo no admite dos filas vivas con el mismo filename.

    Si el esquema viejo ya tenía duplicados, la fila más antigua conserva el nombre
    y las siguientes reciben el id como sufijo para no perderlas.
    """
    seen: set[str] = set()
    live = {"PENDIENTE", "EN_PROCESO"}
    for row in rows:
        status = row["status"].value if hasattr(row["status"], "value") else row["status"]
        if status not in live:
            continue
        name = row["filename"]
        if name not in seen:
            seen.add(name)
            continue
        path = Path(name)
        renamed = f"{path.stem}__{row['id']}{path.suffix}"
        row["filename"] = renamed
        seen.add(renamed)
    return rows


def _restore_previous_table(conn) -> None:
    conn.rollback()
    names = {
        row[0]
        for row in conn.execute(
            text(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'table' AND name IN ('sobres_fotos', 'sobres_fotos_old')"
            )
        ).all()
    }
    if "sobres_fotos_old" not in names:
        return
    if "sobres_fotos" in names:
        conn.execute(text("DROP TABLE sobres_fotos"))
    conn.execute(text("ALTER TABLE sobres_fotos_old RENAME TO sobres_fotos"))
    conn.commit()


def _parse_datetime(value):
    if value is None or isinstance(value, datetime):
        return value
    if isinstance(value, str):
        return datetime.fromisoformat(value)
    return value


def _schema_actual(conn) -> bool:
    columns = {
        row[1]: {"notnull": row[3]}
        for row in conn.execute(text("PRAGMA table_info(sobres_fotos)")).all()
    }
    if any(name not in columns for name in _REQUIRED):
        return False
    if columns["filepath"]["notnull"] or columns["thumb_path"]["notnull"]:
        return False
    return True


def _backfill_thumbs(engine: Engine) -> None:
    from app.api.v1.uploads.service import write_thumbnail

    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    with Session() as db:
        fotos = db.query(SobreFoto).filter(
            SobreFoto.thumb_path.is_(None),
            SobreFoto.filepath.is_not(None),
        ).all()
        for foto in fotos:
            src = Path(foto.filepath)
            if not src.is_file():
                continue
            dest = src.with_name(f"{src.stem}_thumb.jpg")
            try:
                write_thumbnail(src, dest)
            except OSError:
                continue
            foto.thumb_path = str(dest)
        db.commit()
