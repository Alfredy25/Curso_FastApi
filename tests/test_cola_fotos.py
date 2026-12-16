import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from app.api.v1.auth.router import router as auth_router
from app.api.v1.uploads.router import fotos_router, get_service, router as upload_router
from app.api.v1.uploads.service import SobreFotoService
from app.core.db import Base, get_db
from app.core.sobres_schema import ensure_sobres_fotos_schema
from app.models.sobres_fotos import SobreFoto, StatusEnum


def _png(width: int = 200, height: int = 40) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (width, height), "red").save(buffer, format="PNG")
    return buffer.getvalue()


class ColaFotosTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.media = root / "media"
        self.media.mkdir()
        self.engine = create_engine(
            f"sqlite:///{root / 't.db'}",
            connect_args={"check_same_thread": False, "timeout": 5},
            poolclass=NullPool,
        )
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine, autoflush=False, autocommit=False)

        app = FastAPI()

        def override_db():
            db = self.Session()
            try:
                yield db
            finally:
                db.close()

        def override_service(db=Depends(get_db)):
            return SobreFotoService(db=db, upload_dir=self.media)

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[get_service] = override_service
        app.include_router(auth_router, prefix="/api/v1")
        app.include_router(upload_router)
        app.include_router(fotos_router)
        self.client = TestClient(app)
        self.ricardo = self._login("ricardo@example.com", "secret123")
        self.alumno = self._login("alumno@example.com", "123456")

    def tearDown(self):
        self.engine.dispose()
        self.tmp.cleanup()

    def _login(self, email: str, password: str) -> dict:
        response = self.client.post(
            "/api/v1/auth/login",
            data={"username": email, "password": password},
        )
        self.assertEqual(response.status_code, 200, response.text)
        token = response.json()["access_token"]
        return {"Authorization": f"Bearer {token}"}

    def _upload(self, name: str = "sobre.png", content: bytes | None = None, mime: str = "image/png"):
        payload = _png() if content is None else content
        return self.client.post(
            "/upload/uploadfiles/",
            files=[("files", (name, payload, mime))],
            headers=self.ricardo,
        )

    def _row(self, foto_id: int):
        db = self.Session()
        try:
            foto = db.get(SobreFoto, foto_id)
            self.assertIsNotNone(foto)
            return {
                "status": foto.status,
                "locked_by_user_id": foto.locked_by_user_id,
                "filepath": foto.filepath,
                "thumb_path": foto.thumb_path,
                "registro_id": foto.registro_id,
                "locked_at": foto.locked_at,
            }
        finally:
            db.close()

    def test_upload_genera_thumb_y_lista_sin_filepath(self):
        response = self._upload("cola.png")
        self.assertEqual(response.status_code, 200, response.text)
        item = response.json()["items"][0]
        self.assertEqual(item["result"], "created")
        foto_id = item["id"]

        listed = self.client.get("/api/fotos", headers=self.ricardo)
        self.assertEqual(listed.status_code, 200, listed.text)
        body = listed.json()["items"]
        self.assertEqual(len(body), 1)
        self.assertEqual(body[0]["id"], foto_id)
        self.assertEqual(body[0]["status"], "PENDIENTE")
        self.assertEqual(body[0]["thumb_url"], f"/api/fotos/{foto_id}/thumb")
        self.assertNotIn("filepath", body[0])
        self.assertNotIn("thumb_path", body[0])

        thumb = self.client.get(f"/api/fotos/{foto_id}/thumb", headers=self.alumno)
        self.assertEqual(thumb.status_code, 200, thumb.text)
        self.assertEqual(thumb.headers["content-type"], "image/jpeg")
        with Image.open(BytesIO(thumb.content)) as image:
            self.assertEqual(image.format, "JPEG")
            self.assertEqual(max(image.size), 88)

        row = self._row(foto_id)
        self.assertEqual(row["status"], StatusEnum.PENDIENTE)
        self.assertIsNone(row["locked_by_user_id"])

    def test_lote_no_aborta_por_un_archivo_malo_y_el_duplicado_se_omite(self):
        response = self.client.post(
            "/upload/uploadfiles/",
            files=[
                ("files", ("ok.png", _png(), "image/png")),
                ("files", ("malo.png", b"no-es-imagen", "image/png")),
                ("files", ("ok.png", _png(), "image/png")),
            ],
            headers=self.ricardo,
        )
        self.assertEqual(response.status_code, 200, response.text)
        results = [item["result"] for item in response.json()["items"]]
        self.assertEqual(results, ["created", "error", "skipped"])

        again = self._upload("ok.png")
        self.assertEqual(again.json()["items"][0]["result"], "skipped")
        listed = self.client.get("/api/fotos", headers=self.ricardo)
        self.assertEqual(len(listed.json()["items"]), 1)

    def test_segundo_usuario_recibe_409_y_el_archivo_exige_el_lock(self):
        foto_id = self._upload().json()["items"][0]["id"]
        denied = self.client.get(f"/api/fotos/{foto_id}/archivo", headers=self.ricardo)
        self.assertEqual(denied.status_code, 409)

        first = self.client.post(f"/api/fotos/{foto_id}/bloquear", headers=self.ricardo)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertIn("lock_expires_at", first.json())

        second = self.client.post(f"/api/fotos/{foto_id}/bloquear", headers=self.alumno)
        self.assertEqual(second.status_code, 409)

        other_file = self.client.get(f"/api/fotos/{foto_id}/archivo", headers=self.alumno)
        self.assertEqual(other_file.status_code, 409)

        own_file = self.client.get(f"/api/fotos/{foto_id}/archivo", headers=self.ricardo)
        self.assertEqual(own_file.status_code, 200, own_file.text)
        self.assertEqual(own_file.headers["content-type"], "image/png")

        beat = self.client.post(f"/api/fotos/{foto_id}/heartbeat", headers=self.ricardo)
        self.assertEqual(beat.status_code, 200, beat.text)
        other_beat = self.client.post(f"/api/fotos/{foto_id}/heartbeat", headers=self.alumno)
        self.assertEqual(other_beat.status_code, 409)

        thumb = self.client.get(f"/api/fotos/{foto_id}/thumb", headers=self.alumno)
        self.assertEqual(thumb.status_code, 200)
        row = self._row(foto_id)
        self.assertEqual(row["status"], StatusEnum.EN_PROCESO)
        self.assertEqual(row["locked_by_user_id"], 1)

    def test_dos_bloqueos_a_la_vez_solo_uno_gana(self):
        foto_id = self._upload("carrera.png").json()["items"][0]["id"]
        barrier = threading.Barrier(2)
        codes = []
        codes_lock = threading.Lock()

        def attempt(email: str):
            db = self.Session()
            try:
                barrier.wait(timeout=5)
                SobreFotoService(db, self.media).bloquear(foto_id, {"email": email, "username": "x"})
                code = 200
            except HTTPException as exc:
                code = exc.status_code
            finally:
                db.close()
            with codes_lock:
                codes.append(code)

        threads = [
            threading.Thread(target=attempt, args=("ricardo@example.com",)),
            threading.Thread(target=attempt, args=("alumno@example.com",)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)

        self.assertCountEqual(codes, [200, 409])

    def test_lock_vencido_lo_puede_tomar_otro_usuario(self):
        foto_id = self._upload("vence.png").json()["items"][0]["id"]
        self.assertEqual(
            self.client.post(f"/api/fotos/{foto_id}/bloquear", headers=self.ricardo).status_code,
            200,
        )
        db = self.Session()
        try:
            foto = db.get(SobreFoto, foto_id)
            foto.locked_at = datetime.now(timezone.utc) - timedelta(minutes=10)
            db.commit()
        finally:
            db.close()

        stale = self.client.get(f"/api/fotos/{foto_id}/archivo", headers=self.ricardo)
        self.assertEqual(stale.status_code, 409)
        taken = self.client.post(f"/api/fotos/{foto_id}/bloquear", headers=self.alumno)
        self.assertEqual(taken.status_code, 200, taken.text)
        self.assertEqual(self._row(foto_id)["locked_by_user_id"], 2)

    def test_completar_borra_archivos_y_sale_de_la_lista(self):
        foto_id = self._upload("cerrar.png").json()["items"][0]["id"]
        self.client.post(f"/api/fotos/{foto_id}/bloquear", headers=self.ricardo)
        paths = self._row(foto_id)
        self.assertTrue(Path(paths["filepath"]).is_file())
        self.assertTrue(Path(paths["thumb_path"]).is_file())

        done = self.client.post(
            f"/api/fotos/{foto_id}/completar",
            json={"registro_id": 42},
            headers=self.ricardo,
        )
        self.assertEqual(done.status_code, 200, done.text)
        self.assertEqual(done.json()["status"], "COMPLETADO")

        row = self._row(foto_id)
        self.assertEqual(row["status"], StatusEnum.COMPLETADO)
        self.assertEqual(row["registro_id"], 42)
        self.assertIsNone(row["filepath"])
        self.assertIsNone(row["thumb_path"])
        self.assertFalse(Path(paths["filepath"]).exists())
        self.assertFalse(Path(paths["thumb_path"]).exists())

        listed = self.client.get("/api/fotos", headers=self.ricardo)
        self.assertEqual(listed.json()["items"], [])
        self.assertEqual(self.client.get(f"/api/fotos/{foto_id}/thumb", headers=self.ricardo).status_code, 404)
        self.assertEqual(self.client.get(f"/api/fotos/{foto_id}/archivo", headers=self.ricardo).status_code, 404)

        again = self._upload("cerrar.png")
        self.assertEqual(again.json()["items"][0]["result"], "created")

    def test_desbloquear_conserva_los_archivos(self):
        foto_id = self._upload("soltar.png").json()["items"][0]["id"]
        self.client.post(f"/api/fotos/{foto_id}/bloquear", headers=self.ricardo)
        released = self.client.post(f"/api/fotos/{foto_id}/desbloquear", headers=self.ricardo)
        self.assertEqual(released.status_code, 200, released.text)
        row = self._row(foto_id)
        self.assertEqual(row["status"], StatusEnum.PENDIENTE)
        self.assertIsNone(row["locked_by_user_id"])
        self.assertTrue(Path(row["filepath"]).is_file())
        self.assertTrue(Path(row["thumb_path"]).is_file())

    def test_descartar_tampoco_vuelve_en_el_listado(self):
        foto_id = self._upload("tirar.png").json()["items"][0]["id"]
        self.client.post(f"/api/fotos/{foto_id}/bloquear", headers=self.ricardo)
        response = self.client.post(f"/api/fotos/{foto_id}/descartar", headers=self.ricardo)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "DESCARTADO")
        self.assertEqual(self.client.get("/api/fotos", headers=self.ricardo).json()["items"], [])


class SchemaMigrationTests(unittest.TestCase):
    def test_reconstruye_la_tabla_vieja_y_no_la_vuelve_a_borrar(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        media = root / "media"
        media.mkdir()
        image_path = media / "vieja.png"
        image_path.write_bytes(_png())

        engine = create_engine(f"sqlite:///{root / 'old.db'}")
        self.addCleanup(engine.dispose)
        with engine.begin() as conn:
            conn.execute(text(
                """
                CREATE TABLE sobres_fotos (
                    id INTEGER NOT NULL PRIMARY KEY,
                    filename VARCHAR(255) NOT NULL,
                    filepath TEXT NOT NULL,
                    status VARCHAR(10) NOT NULL,
                    locked_by_user_id INTEGER,
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
                    updated_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
                    created_by INTEGER,
                    updated_by INTEGER
                )
                """
            ))
            conn.execute(
                text(
                    "INSERT INTO sobres_fotos "
                    "(filename, filepath, status, created_by, updated_by) "
                    "VALUES (:filename, :filepath, 'PENDIENTE', 1, 1)"
                ),
                [
                    {"filename": "vieja.png", "filepath": str(image_path)},
                    {"filename": "vieja.png", "filepath": str(image_path)},
                ],
            )

        ensure_sobres_fotos_schema(engine)
        Session = sessionmaker(bind=engine)
        with Session() as db:
            fotos = db.query(SobreFoto).order_by(SobreFoto.id).all()
            self.assertEqual(len(fotos), 2)
            self.assertEqual(fotos[0].filename, "vieja.png")
            self.assertEqual(fotos[1].filename, f"vieja__{fotos[1].id}.png")
            self.assertEqual(fotos[0].status, StatusEnum.PENDIENTE)
            self.assertTrue(fotos[0].thumb_path)
            self.assertTrue(Path(fotos[0].thumb_path).is_file())
            foto_id = fotos[0].id

        ensure_sobres_fotos_schema(engine)
        with Session() as db:
            again = db.get(SobreFoto, foto_id)
            self.assertEqual(again.filename, "vieja.png")
            self.assertEqual(db.query(SobreFoto).count(), 2)
            self.assertTrue(Path(again.thumb_path).is_file())


if __name__ == "__main__":
    unittest.main()
