import importlib.util
import os
import re
import shutil
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import httpx
import openpyxl
from fastapi.testclient import TestClient
from sqlalchemy.orm import configure_mappers
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.core.database import get_session
from app.core.security import create_access_token, get_password_hash
from app.core.seed import seed_catalogos_base
from app.main import CORS_LAN_ORIGIN_REGEX, CORS_ORIGINS, app
from app.models_base import (
    AuditoriaLogs,
    AvancesFisicos,
    BitacoraNotas,
    BitacoraNotasFirmas,
    CatCorreosAutorizados,
    CatEstatus,
    CatTipoEnsayo,
    CatTipoEstimacion,
    CatTipoNotaBitacora,
    CatTipoPoliza,
    CatUnidadesMedida,
    Contratistas,
    Contratos,
    ControlCalidadPruebas,
    EstimacionDetalles,
    Estimaciones,
    ObraConceptos,
    Obras,
    ObrasAsignaciones,
    Polizas,
    ReporteDiarioSupervision,
    RevisionEstimaciones,
    RolUsuario,
    TipoAccion,
    Usuarios,
)


def _get_est(session: Session, ambito: str, clave: str) -> int:
    obj = session.exec(
        select(CatEstatus).where(CatEstatus.ambito == ambito, CatEstatus.clave == clave)
    ).first()
    assert obj is not None, f"Estatus faltante: {ambito}:{clave}"
    return obj.id_estatus


def _auth_header(usuario: Usuarios) -> dict[str, str]:
    token = create_access_token({"sub": str(usuario.id_usuario), "correo": usuario.correo})
    return {"Authorization": f"Bearer {token}"}


class TestAuditoriaV5(unittest.TestCase):
    """Suite integral de auditoría técnica ADS v5.0 (T-01..T-06 y T-14)."""

    def setUp(self) -> None:
        self.tmp_uploads = Path(tempfile.mkdtemp(prefix="obras_auditoria_v5_"))
        self._prev_uploads_dir = os.environ.get("UPLOADS_DIR")
        os.environ["UPLOADS_DIR"] = str(self.tmp_uploads)

        self.engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        SQLModel.metadata.create_all(self.engine)
        self.session = Session(self.engine)
        seed_catalogos_base(self.session)

        def _override_session():
            yield self.session

        app.dependency_overrides[get_session] = _override_session
        self.client = TestClient(app)

        self.roles: dict[str, int] = {
            r.nombre.upper(): r.id_rol_usuario
            for r in self.session.exec(select(RolUsuario)).all()
        }
        self.admin = self.session.exec(
            select(Usuarios).where(Usuarios.correo == "admin@obraspublicas.gob.mx")
        ).first()
        self.directivo = self.session.exec(
            select(Usuarios).where(Usuarios.correo == "directivo@obraspublicas.gob.mx")
        ).first()
        self.residente = self.session.exec(
            select(Usuarios).where(Usuarios.correo == "residente@obraspublicas.gob.mx")
        ).first()
        self.supervisor = self.session.exec(
            select(Usuarios).where(Usuarios.correo == "supervisor@obraspublicas.gob.mx")
        ).first()
        self.superintendente = self.session.exec(
            select(Usuarios).where(Usuarios.correo == "superintendente@obraspublicas.gob.mx")
        ).first()
        assert self.admin and self.directivo and self.residente and self.supervisor and self.superintendente

    def tearDown(self) -> None:
        app.dependency_overrides.clear()
        self.session.close()
        self.engine.dispose()
        if self._prev_uploads_dir is None:
            os.environ.pop("UPLOADS_DIR", None)
        else:
            os.environ["UPLOADS_DIR"] = self._prev_uploads_dir
        shutil.rmtree(self.tmp_uploads, ignore_errors=True)

    def _crear_obra_operativa_base(
        self,
        nombre: str = "Obra Auditoría Base",
        presupuesto: Decimal = Decimal("1000000.00"),
        estatus_clave: str = "EN_EJECUCION",
        con_contrato: bool = True,
        numero_contrato: str = "CONT-AUD-2026-01",
        fecha_fin: date | None = None,
    ) -> tuple[Obras, Contratos | None]:
        hoy = date.today()
        obra = Obras(
            id_estatus=_get_est(self.session, "OBRA", estatus_clave),
            nombre_obra=nombre,
            descripcion="Obra creada para auditoría v5.0",
            presupuesto_total=presupuesto,
            fecha_inicio=hoy - timedelta(days=30),
            fecha_fin=fecha_fin or (hoy + timedelta(days=150)),
        )
        self.session.add(obra)
        self.session.commit()
        self.session.refresh(obra)

        contrato = None
        if con_contrato:
            contratista = self.session.exec(select(Contratistas)).first()
            if not contratista:
                contratista = Contratistas(
                    rfc="CAUD010101AA1",
                    razon_social="Constructora Auditoría S.A. de C.V.",
                    activo=True,
                )
                self.session.add(contratista)
                self.session.commit()
                self.session.refresh(contratista)

            (self.tmp_uploads / "contratos").mkdir(parents=True, exist_ok=True)
            ruta_c = f"contratos/contrato_{obra.id_obra}.pdf"
            (self.tmp_uploads / ruta_c).write_bytes(b"%PDF-1.4 CONTRATO AUD")

            contrato = Contratos(
                id_obra=obra.id_obra,
                id_contratista=contratista.id_contratista,
                id_estatus=_get_est(self.session, "CONTRATO", "VIGENTE"),
                numero_contrato=numero_contrato,
                fecha_contrato=hoy - timedelta(days=25),
                monto_contrato=presupuesto,
                monto_anticipo=Decimal("0.00"),
                archivo_contrato=ruta_c,
            )
            self.session.add(contrato)
            self.session.commit()
            self.session.refresh(contrato)

        for usr in (self.residente, self.supervisor, self.superintendente):
            assert usr is not None
            self.session.add(
                ObrasAsignaciones(
                    id_obra=obra.id_obra,
                    id_usuario=usr.id_usuario,
                    fecha_inicio_asignacion=hoy - timedelta(days=30),
                )
            )
        self.session.commit()
        return obra, contrato

    def _cargar_concepto_y_apertura(
        self,
        obra: Obras,
        cantidad: Decimal = Decimal("100.00"),
        precio: Decimal = Decimal("10000.00"),
        fecha_inicio_prog: date | None = None,
        fecha_fin_prog: date | None = None,
        clave: str = "AUD-001",
    ) -> ObraConceptos:
        unidad = self.session.exec(select(CatUnidadesMedida)).first()
        assert unidad is not None
        r_cat = self.client.post(
            f"/api/v1/obras-contratos/obras/{obra.id_obra}/catalogo",
            json=[
                {
                    "id_unidad": unidad.id_unidad,
                    "clave_concepto": clave,
                    "descripcion": f"Concepto {clave}",
                    "cantidad_presupuestada": str(cantidad),
                    "precio_unitario": str(precio),
                    "fecha_inicio_programada": fecha_inicio_prog.isoformat() if fecha_inicio_prog else None,
                    "fecha_fin_programada": fecha_fin_prog.isoformat() if fecha_fin_prog else None,
                }
            ],
            headers=_auth_header(self.admin),
        )
        self.assertEqual(r_cat.status_code, 201, r_cat.text)
        id_oc = r_cat.json()[0]["id_obra_concepto"]

        # Nota #1 Apertura firmada por Residente
        r_nota = self.client.post(
            "/api/v1/bitacora-expediente/notas",
            json={
                "id_obra": obra.id_obra,
                "clave_tipo_nota": "APERTURA",
                "asunto": "Apertura formal",
                "descripcion": "Inicio de trabajos",
            },
            headers=_auth_header(self.residente),
        )
        self.assertEqual(r_nota.status_code, 201, r_nota.text)
        id_nota = r_nota.json()["id_nota"]

        with patch("app.core.security.solicitar_firma_externa", return_value="SELLO-SAT-APERTURA"):
            r_firma = self.client.patch(
                f"/api/v1/bitacora-expediente/notas/{id_nota}/firmar",
                json={
                    "correo_confirmacion": self.residente.correo,
                    "password_confirmacion": "Residente1234!",
                },
                headers=_auth_header(self.residente),
            )
        self.assertEqual(r_firma.status_code, 200, r_firma.text)
        conc = self.session.get(ObraConceptos, id_oc)
        assert conc is not None
        return conc

    # =========================================================================
    # 1. ESQUEMA, SEED, SEGURIDAD, SAT Y CORS (T-01, T-02, T-14)
    # =========================================================================
    def test_01_esquema_sql_orm_seed_y_bcrypt_12_rondas(self) -> None:
        configure_mappers()
        orm_tables = set(SQLModel.metadata.tables.keys())
        sql_text = (ROOT_DIR / "Obras_db.sql").read_text(encoding="utf-8")
        sql_tables = {
            m.lower()
            for m in re.findall(r"CREATE TABLE IF NOT EXISTS\s+([A-Za-z0-9_]+)", sql_text)
        }
        self.assertEqual(orm_tables, sql_tables, f"Diferencias ORM vs SQL: {orm_tables ^ sql_tables}")
        self.assertIn("rfc", Usuarios.model_fields)
        self.assertIn("bitacora_notas_firmas", orm_tables)
        self.assertIn("rfc VARCHAR(13) UNIQUE", sql_text)
        self.assertIn("CREATE TABLE IF NOT EXISTS Bitacora_Notas_Firmas", sql_text)

        # Bcrypt 12 rondas en seed y helper
        self.assertTrue(self.admin.password_hash.startswith("$2b$12$"))
        self.assertTrue(get_password_hash("Prueba123!").startswith("$2b$12$"))

        # Usuarios semilla firmantes tienen RFC válido y único
        rfcs = [self.residente.rfc, self.supervisor.rfc, self.superintendente.rfc]
        self.assertTrue(all(r is not None and 12 <= len(r) <= 13 for r in rfcs))
        self.assertEqual(len(set(rfcs)), 3)

    def test_02_sin_llamadas_activas_a_firma_legada_en_modulos(self) -> None:
        hallazgos: list[str] = []
        for py_file in (ROOT_DIR / "app").rglob("*.py"):
            contenido = py_file.read_text(encoding="utf-8")
            if "validar_firma_electronica_y_generar_sello" in contenido:
                hallazgos.append(str(py_file))
        self.assertEqual(hallazgos, [], f"Referencias residuales al helper legado: {hallazgos}")

    def test_03_cors_red_local_y_scripts_backup(self) -> None:
        self.assertIn("http://localhost:5173", CORS_ORIGINS)
        self.assertIn("http://127.0.0.1:5173", CORS_ORIGINS)
        self.assertNotIn("*", CORS_ORIGINS)
        self.assertTrue(bool(CORS_LAN_ORIGIN_REGEX))

        for origen_lan in (
            "http://localhost:5173",
            "http://192.168.1.90:5173",
            "http://10.10.0.5:5173",
            "http://172.16.5.8:5173",
        ):
            r = self.client.options(
                "/",
                headers={"Origin": origen_lan, "Access-Control-Request-Method": "GET"},
            )
            self.assertEqual(r.headers.get("access-control-allow-origin"), origen_lan)
            self.assertEqual(r.headers.get("access-control-allow-credentials"), "true")

        r_bad = self.client.options(
            "/",
            headers={"Origin": "http://atacante.com:5173", "Access-Control-Request-Method": "GET"},
        )
        self.assertIsNone(r_bad.headers.get("access-control-allow-origin"))

        self.assertTrue((ROOT_DIR / "scripts" / "backup_db.sh").is_file())
        self.assertTrue((ROOT_DIR / "scripts" / "backup_db.ps1").is_file())
        gitignore = (ROOT_DIR / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("backups/", gitignore)
        self.assertIn("uploads/", gitignore)

    def test_04_sat_mock_api_importable_y_funcional(self) -> None:
        # Verifica desacoplamiento total: sat_client.py consume sat_mock_api SOLO por HTTP vía SAT_API_URL
        from fastapi import HTTPException
        from app.core.sat_client import solicitar_firma_externa

        sat_client_src = (ROOT_DIR / "app" / "core" / "sat_client.py").read_text(encoding="utf-8")
        self.assertNotIn("import sat_mock_api", sat_client_src)
        self.assertNotIn("from sat_mock_api", sat_client_src)
        self.assertIn("SAT_API_URL", sat_client_src)

        captured: dict[str, object] = {}

        class _FakeResp:
            def __init__(self, status_code: int, body: dict):
                self.status_code = status_code
                self._body = body
                self.text = str(body)

            def json(self) -> dict:
                return self._body

        def _fake_post_ok(url: str, json: dict, timeout: float):
            captured["url"] = url
            captured["json"] = json
            captured["timeout"] = timeout
            return _FakeResp(200, {"valido": True, "sello_digital": "A" * 64})

        with patch.dict(os.environ, {"SAT_API_URL": "http://127.0.0.1:8002"}):
            with patch("app.core.sat_client.httpx.post", side_effect=_fake_post_ok):
                sello = solicitar_firma_externa(
                    rfc="RESI850101AB1",
                    cadena_original="CADENA-TEST",
                    entidad="BITACORA_NOTA",
                    id_referencia=42,
                )
        self.assertEqual(sello, "A" * 64)
        self.assertEqual(captured["url"], "http://127.0.0.1:8002/api/sat/firmar")
        self.assertEqual(
            captured["json"],
            {
                "rfc": "RESI850101AB1",
                "cadena_original": "CADENA-TEST",
                "entidad": "BITACORA_NOTA",
                "id_referencia": 42,
            },
        )

        # Error HTTP del servicio externo -> HTTP 502
        with patch(
            "app.core.sat_client.httpx.post",
            return_value=_FakeResp(422, {"detail": "RFC inválido"}),
        ):
            with self.assertRaises(HTTPException) as ctx:
                solicitar_firma_externa("MAL", "CADENA", "NOTA", 1)
            self.assertEqual(ctx.exception.status_code, 502)

        # Servicio caído (ConnectError) -> HTTP 502
        with patch("app.core.sat_client.httpx.post", side_effect=httpx.ConnectError("connection refused")):
            with self.assertRaises(HTTPException) as ctx2:
                solicitar_firma_externa("RESI850101AB1", "CADENA", "NOTA", 1)
            self.assertEqual(ctx2.exception.status_code, 502)

    def test_04b_sat_mock_api_contrato_sellado_en_carpeta_actual(self) -> None:
        sat_path = ROOT_DIR / "sat_mock_api" / "main.py"
        if not sat_path.is_file():
            sat_path = ROOT_DIR.parent / "sat_mock_api" / "main.py"
        if not sat_path.is_file():
            self.skipTest("sat_mock_api corre como repositorio/servicio externo fuera de esta carpeta.")
        spec = importlib.util.spec_from_file_location("sat_mock_sibling", sat_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sat_c = TestClient(mod.app)
        self.assertEqual(sat_c.get("/health").status_code, 200)
        r_ok = sat_c.post(
            "/api/sat/firmar",
            json={"rfc": "RESI850101AB1", "cadena_original": "TEST", "entidad": "NOTA", "id_referencia": 1},
        )
        self.assertEqual(r_ok.status_code, 200)
        self.assertTrue(r_ok.json()["valido"])
        self.assertEqual(len(r_ok.json()["sello_digital"]), 64)
        r_bad = sat_c.post(
            "/api/sat/firmar",
            json={"rfc": "CORTO", "cadena_original": "TEST", "entidad": "NOTA", "id_referencia": 1},
        )
        self.assertEqual(r_bad.status_code, 422)

    # =========================================================================
    # 2. AUTH, USUARIOS, QUÓRUM, DICCIONARIO DE CORREOS Y RFC (T-01)
    # =========================================================================
    def test_05_auth_jwt_y_bloqueo_inmediato_tras_suspender(self) -> None:
        r_login = self.client.post(
            "/api/v1/usuarios-accesos/login",
            data={"username": self.supervisor.correo, "password": "Supervisor1234!"},
        )
        self.assertEqual(r_login.status_code, 200, r_login.text)
        token = r_login.json()["access_token"]
        hdr_sup = {"Authorization": f"Bearer {token}"}

        self.assertEqual(self.client.get("/api/v1/usuarios-accesos/mi-perfil", headers=hdr_sup).status_code, 200)

        # Suspender usuario -> bloqueo inmediato con mismo JWT (RN-ADM-01.4)
        r_susp = self.client.patch(
            f"/api/v1/usuarios-accesos/usuarios/{self.supervisor.id_usuario}/suspender",
            headers=_auth_header(self.admin),
        )
        self.assertEqual(r_susp.status_code, 200, r_susp.text)

        r_perfil_post = self.client.get("/api/v1/usuarios-accesos/mi-perfil", headers=hdr_sup)
        self.assertEqual(r_perfil_post.status_code, 403, r_perfil_post.text)

        r_relogin = self.client.post(
            "/api/v1/usuarios-accesos/login",
            data={"username": self.supervisor.correo, "password": "Supervisor1234!"},
        )
        self.assertEqual(r_relogin.status_code, 403)

    def test_06_quorum_admin_diccionario_correos_y_rfc_obligatorio(self) -> None:
        # 1. Último admin no puede suspenderse ni cambiar su propio rol (RN-ADM-01.5 / RN-ADM-01.6)
        r_self_susp = self.client.patch(
            f"/api/v1/usuarios-accesos/usuarios/{self.admin.id_usuario}/suspender",
            headers=_auth_header(self.admin),
        )
        self.assertEqual(r_self_susp.status_code, 400)

        # 2. Correo fuera de diccionario institucional -> 400 (RN-ADM-01.8)
        r_dom_bad = self.client.post(
            "/api/v1/usuarios-accesos/usuarios",
            json={
                "id_rol_usuario": self.roles["RESIDENTE"],
                "nombre_completo": "Residente Externo",
                "correo": "externo@gmail.com",
                "rfc": "REXT900101AA1",
                "password": "Password123!",
            },
            headers=_auth_header(self.admin),
        )
        self.assertEqual(r_dom_bad.status_code, 400)

        # 3. Firmante sin RFC -> 400 (RF-ADM-01)
        r_no_rfc = self.client.post(
            "/api/v1/usuarios-accesos/usuarios",
            json={
                "id_rol_usuario": self.roles["RESIDENTE"],
                "nombre_completo": "Residente Sin RFC",
                "correo": "res.sinrfc@obraspublicas.gob.mx",
                "password": "Password123!",
            },
            headers=_auth_header(self.admin),
        )
        self.assertEqual(r_no_rfc.status_code, 400)

        # 4. Alta de 2o Administrador (RFC opcional) y verificación de quórum al suspender el 1o y luego intentar dejar 0 admins
        r_adm2 = self.client.post(
            "/api/v1/usuarios-accesos/usuarios",
            json={
                "id_rol_usuario": self.roles["ADMINISTRADOR"],
                "nombre_completo": "Admin Suplente",
                "correo": "admin2@obraspublicas.gob.mx",
                "password": "Password123!",
            },
            headers=_auth_header(self.admin),
        )
        self.assertEqual(r_adm2.status_code, 201, r_adm2.text)
        id_adm2 = r_adm2.json()["id_usuario"]
        adm2_obj = self.session.get(Usuarios, id_adm2)
        assert adm2_obj is not None

        # Admin 2 suspende a Admin 1 (quedan 1 activo -> permitido)
        r_susp_adm1 = self.client.patch(
            f"/api/v1/usuarios-accesos/usuarios/{self.admin.id_usuario}/suspender",
            headers=_auth_header(adm2_obj),
        )
        self.assertEqual(r_susp_adm1.status_code, 200)

        # Admin 2 (único activo) no puede suspenderse -> 400
        r_susp_ultimo = self.client.patch(
            f"/api/v1/usuarios-accesos/usuarios/{adm2_obj.id_usuario}/suspender",
            headers=_auth_header(adm2_obj),
        )
        self.assertEqual(r_susp_ultimo.status_code, 400)

    # =========================================================================
    # 3. OBRAS: BÚSQUEDA Y FILTROS (T-03 / RF-ADM-06)
    # =========================================================================
    def test_07_obras_filtros_q_y_estatus(self) -> None:
        o1, _ = self._crear_obra_operativa_base(
            nombre="Puente Vehicular Sur", estatus_clave="EN_EJECUCION", numero_contrato="OP-2026-100"
        )
        o2, _ = self._crear_obra_operativa_base(
            nombre="Drenaje Pluvial Norte", estatus_clave="SUSPENDIDA", numero_contrato="OP-2026-200"
        )
        o3, _ = self._crear_obra_operativa_base(
            nombre="Clínica Rural Sin Contrato", estatus_clave="EN_CONFIGURACION", con_contrato=False
        )

        r1 = self.client.get("/api/v1/obras-contratos/obras", params={"q": "puente"}, headers=_auth_header(self.admin))
        self.assertEqual(r1.status_code, 200)
        self.assertEqual([x["id_obra"] for x in r1.json()], [o1.id_obra])

        r2 = self.client.get("/api/v1/obras-contratos/obras", params={"q": "op-2026-200"}, headers=_auth_header(self.admin))
        self.assertEqual([x["id_obra"] for x in r2.json()], [o2.id_obra])

        r3 = self.client.get("/api/v1/obras-contratos/obras", params={"q": "clínica"}, headers=_auth_header(self.admin))
        self.assertEqual([x["id_obra"] for x in r3.json()], [o3.id_obra])

        r4 = self.client.get("/api/v1/obras-contratos/obras", params={"estatus": "SUSPENDIDA"}, headers=_auth_header(self.admin))
        self.assertEqual([x["id_obra"] for x in r4.json()], [o2.id_obra])

    # =========================================================================
    # 4. BITÁCORA: APERTURA, EDICIÓN, MULTIFIRMA, 502 SAT, SUSPENSIÓN/REANUDACIÓN
    # =========================================================================
    def test_08_bitacora_apertura_edicion_multifirma_doble_firma_y_502_sat(self) -> None:
        obra, _ = self._crear_obra_operativa_base()

        # Nota #1 Apertura (0 firmas)
        r_crea = self.client.post(
            "/api/v1/bitacora-expediente/notas",
            json={
                "id_obra": obra.id_obra,
                "clave_tipo_nota": "APERTURA",
                "asunto": "Apertura borrador",
                "descripcion": "Texto inicial",
            },
            headers=_auth_header(self.residente),
        )
        self.assertEqual(r_crea.status_code, 201, r_crea.text)
        id_nota = r_crea.json()["id_nota"]
        self.assertEqual(r_crea.json()["consecutivo_nota"], 1)

        # PATCH con 0 firmas permitido al autor (RF-BIT-01)
        r_edit_ok = self.client.patch(
            f"/api/v1/bitacora-expediente/notas/{id_nota}",
            json={"asunto": "Apertura corregida", "descripcion": "Texto definitivo"},
            headers=_auth_header(self.residente),
        )
        self.assertEqual(r_edit_ok.status_code, 200, r_edit_ok.text)
        self.assertEqual(r_edit_ok.json()["asunto"], "Apertura corregida")

        # PATCH por no autor -> 403
        r_edit_other = self.client.patch(
            f"/api/v1/bitacora-expediente/notas/{id_nota}",
            json={"asunto": "Intento ajeno"},
            headers=_auth_header(self.supervisor),
        )
        self.assertEqual(r_edit_other.status_code, 403)

        # Falla de sat_mock_api -> HTTP 502 (RF-BIT-02)
        with patch("app.core.sat_client.httpx.post", side_effect=httpx.ConnectError("SAT down")):
            r_502 = self.client.patch(
                f"/api/v1/bitacora-expediente/notas/{id_nota}/firmar",
                json={"correo_confirmacion": self.residente.correo, "password_confirmacion": "Residente1234!"},
                headers=_auth_header(self.residente),
            )
        self.assertEqual(r_502.status_code, 502, r_502.text)

        # 1a firma (Residente)
        with patch("app.core.security.solicitar_firma_externa", return_value="SELLO-RES-001"):
            r_f1 = self.client.patch(
                f"/api/v1/bitacora-expediente/notas/{id_nota}/firmar",
                json={"correo_confirmacion": self.residente.correo, "password_confirmacion": "Residente1234!"},
                headers=_auth_header(self.residente),
            )
        self.assertEqual(r_f1.status_code, 200, r_f1.text)
        self.assertEqual(len(r_f1.json()["firmas"]), 1)

        # PATCH bloqueado con HTTP 403 tras 1a firma (RF-BIT-01)
        r_edit_blocked = self.client.patch(
            f"/api/v1/bitacora-expediente/notas/{id_nota}",
            json={"asunto": "No debe cambiar"},
            headers=_auth_header(self.residente),
        )
        self.assertEqual(r_edit_blocked.status_code, 403)

        # Doble firma del mismo usuario -> HTTP 409 (RF-BIT-02)
        with patch("app.core.security.solicitar_firma_externa", return_value="SELLO-RES-DUP"):
            r_dup = self.client.patch(
                f"/api/v1/bitacora-expediente/notas/{id_nota}/firmar",
                json={"correo_confirmacion": self.residente.correo, "password_confirmacion": "Residente1234!"},
                headers=_auth_header(self.residente),
            )
        self.assertEqual(r_dup.status_code, 409, r_dup.text)

        # 2a firma de rol distinto (Supervisor) -> HTTP 200 con 2 firmas
        with patch("app.core.security.solicitar_firma_externa", return_value="SELLO-SUP-002"):
            r_f2 = self.client.patch(
                f"/api/v1/bitacora-expediente/notas/{id_nota}/firmar",
                json={"correo_confirmacion": self.supervisor.correo, "password_confirmacion": "Supervisor1234!"},
                headers=_auth_header(self.supervisor),
            )
        self.assertEqual(r_f2.status_code, 200, r_f2.text)
        self.assertEqual(len(r_f2.json()["firmas"]), 2)

    def test_09_bitacora_suspension_y_reanudacion_sin_recalendarizar(self) -> None:
        fecha_fin_inicial = date(2026, 12, 31)
        obra, _ = self._crear_obra_operativa_base(fecha_fin=fecha_fin_inicial)
        self._cargar_concepto_y_apertura(obra)

        # Suspensión temporal retrodatada 7 días
        r_s = self.client.post(
            "/api/v1/bitacora-expediente/notas",
            json={
                "id_obra": obra.id_obra,
                "clave_tipo_nota": "SUSPENSION_TEMPORAL",
                "asunto": "Suspensión por clima",
                "descripcion": "Lluvias intensas",
            },
            headers=_auth_header(self.residente),
        )
        self.assertEqual(r_s.status_code, 201)
        id_ns = r_s.json()["id_nota"]
        nota_s_db = self.session.get(BitacoraNotas, id_ns)
        assert nota_s_db is not None
        nota_s_db.fecha_registro = datetime.now(timezone.utc) - timedelta(days=7)
        self.session.add(nota_s_db)
        self.session.commit()

        with patch("app.core.security.solicitar_firma_externa", return_value="SELLO-SUSP"):
            r_fs = self.client.patch(
                f"/api/v1/bitacora-expediente/notas/{id_ns}/firmar",
                json={"correo_confirmacion": self.residente.correo, "password_confirmacion": "Residente1234!"},
                headers=_auth_header(self.residente),
            )
        self.assertEqual(r_fs.status_code, 200)
        self.session.refresh(obra)
        self.assertEqual(obra.id_estatus, _get_est(self.session, "OBRA", "SUSPENDIDA"))

        # Reanudación -> regresa a EN_EJECUCION sin modificar fecha_fin (RF-SYS-01)
        r_r = self.client.post(
            "/api/v1/bitacora-expediente/notas",
            json={
                "id_obra": obra.id_obra,
                "clave_tipo_nota": "REANUDACION",
                "asunto": "Reanudación",
                "descripcion": "Se reanudan trabajos",
            },
            headers=_auth_header(self.residente),
        )
        self.assertEqual(r_r.status_code, 201)
        with patch("app.core.security.solicitar_firma_externa", return_value="SELLO-REAN"):
            r_fr = self.client.patch(
                f"/api/v1/bitacora-expediente/notas/{r_r.json()['id_nota']}/firmar",
                json={"correo_confirmacion": self.residente.correo, "password_confirmacion": "Residente1234!"},
                headers=_auth_header(self.residente),
            )
        self.assertEqual(r_fr.status_code, 200)
        self.session.refresh(obra)
        self.assertEqual(obra.id_estatus, _get_est(self.session, "OBRA", "EN_EJECUCION"))
        self.assertEqual(obra.fecha_fin, fecha_fin_inicial)

    def _adjuntar_fotos_reporte(self, id_reporte: int, cantidad: int = 5) -> None:
        archivos = [
            ("archivos", (f"rep_foto_{i}.jpg", f"\xff\xd8\xff\xe0FOTO{i}".encode("latin1"), "image/jpeg"))
            for i in range(1, cantidad + 1)
        ]
        r = self.client.post(
            "/api/v1/bitacora-expediente/evidencias/upload",
            data={"id_reporte": str(id_reporte), "descripcion_pie_foto": "Evidencia reporte"},
            files=archivos,
            headers=_auth_header(self.supervisor),
        )
        self.assertEqual(r.status_code, 201, r.text)

    def _adjuntar_fotos_nota(self, id_nota: int, usuario: Usuarios, cantidad: int = 5) -> None:
        archivos = [
            ("archivos", (f"nota_foto_{i}.jpg", f"\xff\xd8\xff\xe0NOTA{i}".encode("latin1"), "image/jpeg"))
            for i in range(1, cantidad + 1)
        ]
        r = self.client.post(
            "/api/v1/bitacora-expediente/evidencias/upload",
            data={"id_nota": str(id_nota), "descripcion_pie_foto": "Evidencia nota"},
            files=archivos,
            headers=_auth_header(usuario),
        )
        self.assertEqual(r.status_code, 201, r.text)

    # =========================================================================
    # 5. SUPERVISIÓN: REPORTE DIARIO Y BLOQUEO DE RETROCESO (RF-SUP-03)
    # =========================================================================
    def test_10_supervision_reporte_diario_y_bloqueo_retroceso_avances(self) -> None:
        obra, _ = self._crear_obra_operativa_base()
        self._cargar_concepto_y_apertura(obra)
        hoy = date.today()

        # BORRADOR permitido con 0 fotos
        r_borr = self.client.post(
            "/api/v1/bitacora-expediente/reportes-diarios",
            json={
                "id_obra": obra.id_obra,
                "fecha_reporte": hoy.isoformat(),
                "actividades_realizadas": "Cimentación bloque A",
                "clima": "SOLEADO",
                "horas_lluvia": "0.00",
                "maquinaria_cantidad": 2,
                "equipo_cantidad": 4,
                "personal_cantidad": 15,
                "porcentaje_avance_reportado": "40.00",
            },
            headers=_auth_header(self.supervisor),
        )
        self.assertEqual(r_borr.status_code, 201, r_borr.text)
        id_rep = r_borr.json()["id_reporte"]
        self.assertEqual(r_borr.json()["estatus_reporte"], "BORRADOR")

        # Enviar con < 5 fotos -> HTTP 400
        r_env_sin_fotos = self.client.patch(
            f"/api/v1/bitacora-expediente/reportes-diarios/{id_rep}/enviar",
            headers=_auth_header(self.supervisor),
        )
        self.assertEqual(r_env_sin_fotos.status_code, 400, r_env_sin_fotos.text)

        # Adjuntar 5 fotos -> enviar y firmar OK
        self._adjuntar_fotos_reporte(id_rep, cantidad=5)

        r_env = self.client.patch(
            f"/api/v1/bitacora-expediente/reportes-diarios/{id_rep}/enviar",
            headers=_auth_header(self.supervisor),
        )
        self.assertEqual(r_env.status_code, 200, r_env.text)
        self.assertEqual(r_env.json()["estatus_reporte"], "ENVIADO")

        with patch("app.core.security.solicitar_firma_externa", return_value="SELLO-REP-01"):
            r_fir = self.client.patch(
                f"/api/v1/bitacora-expediente/reportes-diarios/{id_rep}/firmar",
                json={"correo_confirmacion": self.supervisor.correo, "password_confirmacion": "Supervisor1234!"},
                headers=_auth_header(self.supervisor),
            )
        self.assertEqual(r_fir.status_code, 200, r_fir.text)
        self.assertEqual(r_fir.json()["estatus_reporte"], "FIRMADO")

        # Bloqueo de retroceso en Avances_Fisicos (30% < 40%)
        r_retro = self.client.post(
            "/api/v1/bitacora-expediente/reportes-diarios",
            json={
                "id_obra": obra.id_obra,
                "fecha_reporte": (hoy + timedelta(days=1)).isoformat(),
                "actividades_realizadas": "Retroceso inválido",
                "porcentaje_avance_reportado": "30.00",
            },
            headers=_auth_header(self.supervisor),
        )
        self.assertEqual(r_retro.status_code, 400, r_retro.text)

    # =========================================================================
    # 6. ESTIMACIONES: CICLO COMPLETO, CANDADO FÍSICO>=FINANCIERO, RECHAZO Y EXCEL
    # =========================================================================
    def test_11_estimaciones_ciclo_completo_rechazo_y_exportar_excel(self) -> None:
        obra, _ = self._crear_obra_operativa_base(presupuesto=Decimal("1000000.00"))
        conc = self._cargar_concepto_y_apertura(obra, cantidad=Decimal("100.00"), precio=Decimal("10000.00"))
        hoy = date.today()

        # Reporte firmado dentro del periodo con 60% físico (con 5 fotos)
        r_rep = self.client.post(
            "/api/v1/bitacora-expediente/reportes-diarios",
            json={
                "id_obra": obra.id_obra,
                "fecha_reporte": (hoy - timedelta(days=2)).isoformat(),
                "actividades_realizadas": "Avance 60%",
                "clima": "SOLEADO",
                "personal_cantidad": 20,
                "porcentaje_avance_reportado": "60.00",
            },
            headers=_auth_header(self.supervisor),
        )
        id_rep = r_rep.json()["id_reporte"]
        self._adjuntar_fotos_reporte(id_rep, cantidad=5)
        self.assertEqual(
            self.client.patch(
                f"/api/v1/bitacora-expediente/reportes-diarios/{id_rep}/enviar",
                headers=_auth_header(self.supervisor),
            ).status_code,
            200,
        )
        with patch("app.core.security.solicitar_firma_externa", return_value="SELLO-REP-60"):
            self.assertEqual(
                self.client.patch(
                    f"/api/v1/bitacora-expediente/reportes-diarios/{id_rep}/firmar",
                    json={"correo_confirmacion": self.supervisor.correo, "password_confirmacion": "Supervisor1234!"},
                    headers=_auth_header(self.supervisor),
                ).status_code,
                200,
            )

        tipo_ord = self.session.exec(select(CatTipoEstimacion).where(CatTipoEstimacion.clave == "ORDINARIA")).first()
        assert tipo_ord is not None

        # BORRADOR (20 unidades * 10,000 = 200,000 bruto)
        r_est = self.client.post(
            "/api/v1/estimaciones/",
            json={
                "id_obra": obra.id_obra,
                "id_tipo_estimacion": tipo_ord.id_tipo_estimacion,
                "numero_estimacion": 1,
                "periodo_inicio": (hoy - timedelta(days=10)).isoformat(),
                "periodo_fin": hoy.isoformat(),
                "detalles": [{"id_obra_concepto": conc.id_obra_concepto, "cantidad_estimada": "20.00"}],
            },
            headers=_auth_header(self.superintendente),
        )
        self.assertEqual(r_est.status_code, 201, r_est.text)
        id_est = r_est.json()["id_estimacion"]
        self.assertEqual(r_est.json()["clave_estatus"], "BORRADOR")

        # EN_REVISION
        r_env = self.client.patch(
            f"/api/v1/estimaciones/{id_est}/enviar-revision",
            headers=_auth_header(self.superintendente),
        )
        self.assertEqual(r_env.status_code, 200, r_env.text)
        self.assertEqual(r_env.json()["clave_estatus"], "EN_REVISION")

        # Dictamen RECHAZADA -> verificar ultimo_motivo_rechazo en GET /estimaciones/obra/{id_obra} (RF-SUPT-07)
        with patch("app.core.security.solicitar_firma_externa", return_value="SELLO-RECH"):
            r_rech = self.client.post(
                f"/api/v1/estimaciones/{id_est}/dictaminar",
                json={
                    "estatus_dictamen": "RECHAZADA",
                    "correo_confirmacion": self.supervisor.correo,
                    "password_confirmacion": "Supervisor1234!",
                    "observaciones_rechazo": "Faltan generadores de volumen",
                },
                headers=_auth_header(self.supervisor),
            )
        self.assertEqual(r_rech.status_code, 200, r_rech.text)

        r_list_rech = self.client.get(
            f"/api/v1/estimaciones/obra/{obra.id_obra}", headers=_auth_header(self.superintendente)
        )
        self.assertEqual(r_list_rech.status_code, 200)
        self.assertEqual(r_list_rech.json()[0]["ultimo_motivo_rechazo"], "Faltan generadores de volumen")

        # Subsanación y reenvío -> APROBADA
        r_corr = self.client.patch(
            f"/api/v1/estimaciones/{id_est}/corregir",
            json={"detalles": [{"id_obra_concepto": conc.id_obra_concepto, "cantidad_estimada": "20.00"}]},
            headers=_auth_header(self.superintendente),
        )
        self.assertEqual(r_corr.status_code, 200, r_corr.text)
        monto_neto = r_corr.json()["monto_neto"]

        r_env2 = self.client.patch(
            f"/api/v1/estimaciones/{id_est}/enviar-revision",
            headers=_auth_header(self.superintendente),
        )
        self.assertEqual(r_env2.status_code, 200, r_env2.text)

        with patch("app.core.security.solicitar_firma_externa", return_value="SELLO-APROB"):
            r_aprob = self.client.post(
                f"/api/v1/estimaciones/{id_est}/dictaminar",
                json={
                    "estatus_dictamen": "APROBADA",
                    "correo_confirmacion": self.supervisor.correo,
                    "password_confirmacion": "Supervisor1234!",
                    "monto_autorizado_neto": str(monto_neto),
                },
                headers=_auth_header(self.supervisor),
            )
        self.assertEqual(r_aprob.status_code, 200, r_aprob.text)

        # AUTORIZADA_PAGO (Residente)
        with patch("app.core.security.solicitar_firma_externa", return_value="SELLO-AUT-PAGO"):
            r_aut = self.client.patch(
                f"/api/v1/estimaciones/{id_est}/autorizar-pago",
                json={"correo_confirmacion": self.residente.correo, "password_confirmacion": "Residente1234!"},
                headers=_auth_header(self.residente),
            )
        self.assertEqual(r_aut.status_code, 200, r_aut.text)
        self.assertEqual(r_aut.json()["clave_estatus"], "AUTORIZADA_PAGO")

        # Factura CFDI (upload físico PDF + XML)
        r_cfdi = self.client.post(
            "/api/v1/estimaciones/facturacion/upload",
            data={
                "id_estimacion": str(id_est),
                "folio_fiscal_uuid": "UUID-AUD-5555",
                "monto_factura": str(monto_neto),
            },
            files={
                "archivo_pdf": ("cfdi.pdf", b"%PDF-1.4 CFDI", "application/pdf"),
                "archivo_xml": ("cfdi.xml", b"<cfdi:Comprobante/>", "application/xml"),
            },
            headers=_auth_header(self.superintendente),
        )
        self.assertEqual(r_cfdi.status_code, 201, r_cfdi.text)

        # POST /pagos -> LIQUIDADA (RF-RES-06)
        r_pago = self.client.post(
            "/api/v1/estimaciones/pagos",
            json={
                "id_estimacion": id_est,
                "folio_estimacion": "TES-AUD-001",
                "monto_pagado": str(monto_neto),
                "fecha_pago": hoy.isoformat(),
            },
            headers=_auth_header(self.residente),
        )
        self.assertEqual(r_pago.status_code, 201, r_pago.text)

        r_est_final = self.client.get(f"/api/v1/estimaciones/{id_est}", headers=_auth_header(self.residente))
        self.assertEqual(r_est_final.json()["clave_estatus"], "LIQUIDADA")
        self.assertIsNone(r_est_final.json()["ultimo_motivo_rechazo"])

        # Descarga .xlsx de la estimación (RF-SUPT-03)
        r_xlsx = self.client.get(
            f"/api/v1/estimaciones/{id_est}/exportar-excel",
            headers=_auth_header(self.residente),
        )
        self.assertEqual(r_xlsx.status_code, 200, r_xlsx.text)
        wb = openpyxl.load_workbook(BytesIO(r_xlsx.content))
        self.assertGreaterEqual(len(wb.sheetnames), 2)

    def test_12_estimaciones_candado_fisico_financiero_http_409(self) -> None:
        obra, _ = self._crear_obra_operativa_base(presupuesto=Decimal("1000000.00"))
        conc = self._cargar_concepto_y_apertura(obra, cantidad=Decimal("100.00"), precio=Decimal("10000.00"))
        hoy = date.today()

        # Avance físico firmado = 20% (con 5 fotos)
        r_rep = self.client.post(
            "/api/v1/bitacora-expediente/reportes-diarios",
            json={
                "id_obra": obra.id_obra,
                "fecha_reporte": (hoy - timedelta(days=1)).isoformat(),
                "actividades_realizadas": "Avance 20%",
                "clima": "SOLEADO",
                "personal_cantidad": 10,
                "porcentaje_avance_reportado": "20.00",
            },
            headers=_auth_header(self.supervisor),
        )
        id_rep = r_rep.json()["id_reporte"]
        self._adjuntar_fotos_reporte(id_rep, cantidad=5)
        self.assertEqual(
            self.client.patch(
                f"/api/v1/bitacora-expediente/reportes-diarios/{id_rep}/enviar",
                headers=_auth_header(self.supervisor),
            ).status_code,
            200,
        )
        with patch("app.core.security.solicitar_firma_externa", return_value="SELLO-REP-20"):
            self.assertEqual(
                self.client.patch(
                    f"/api/v1/bitacora-expediente/reportes-diarios/{id_rep}/firmar",
                    json={"correo_confirmacion": self.supervisor.correo, "password_confirmacion": "Supervisor1234!"},
                    headers=_auth_header(self.supervisor),
                ).status_code,
                200,
            )

        tipo_ord = self.session.exec(select(CatTipoEstimacion).where(CatTipoEstimacion.clave == "ORDINARIA")).first()
        assert tipo_ord is not None

        # Crear estimación por 190,000 bruto (<= 200,000 físico permitido al enviar), pero neto con IVA 16% = 219,450 (21.95% > 20%)
        r_est = self.client.post(
            "/api/v1/estimaciones/",
            json={
                "id_obra": obra.id_obra,
                "id_tipo_estimacion": tipo_ord.id_tipo_estimacion,
                "numero_estimacion": 1,
                "periodo_inicio": (hoy - timedelta(days=5)).isoformat(),
                "periodo_fin": hoy.isoformat(),
                "detalles": [{"id_obra_concepto": conc.id_obra_concepto, "cantidad_estimada": "19.00"}],
            },
            headers=_auth_header(self.superintendente),
        )
        self.assertEqual(r_est.status_code, 201, r_est.text)
        id_est = r_est.json()["id_estimacion"]

        r_env = self.client.patch(
            f"/api/v1/estimaciones/{id_est}/enviar-revision",
            headers=_auth_header(self.superintendente),
        )
        self.assertEqual(r_env.status_code, 200, r_env.text)

        # Al dictaminar APROBADA, el candado físico (20%) >= financiero (21.95%) debe bloquear con HTTP 409
        with patch("app.core.security.solicitar_firma_externa", return_value="SELLO-CANDADO"):
            r_candado = self.client.post(
                f"/api/v1/estimaciones/{id_est}/dictaminar",
                json={
                    "estatus_dictamen": "APROBADA",
                    "correo_confirmacion": self.supervisor.correo,
                    "password_confirmacion": "Supervisor1234!",
                },
                headers=_auth_header(self.supervisor),
            )
        self.assertEqual(
            r_candado.status_code,
            409,
            f"El candado físico>=financiero devolvió HTTP {r_candado.status_code} en lugar de 409: {r_candado.text}",
        )

    # =========================================================================
    # 7. REPORTES PDF/XLSX, ACTIVIDADES CRÍTICAS, ALERTAS Y DOCUMENTOS (T-04..T-06)
    # =========================================================================
    def test_13_reporte_financiero_directivo_pdf_y_xlsx(self) -> None:
        obra, _ = self._crear_obra_operativa_base()

        r_pdf = self.client.get(
            f"/api/v1/obras-contratos/directivo/obras/{obra.id_obra}/reporte-financiero/exportar",
            params={"formato": "pdf"},
            headers=_auth_header(self.directivo),
        )
        self.assertEqual(r_pdf.status_code, 200, r_pdf.text)
        self.assertTrue(r_pdf.content.startswith(b"%PDF-"))
        self.assertIn(f'filename="reporte_financiero_obra_{obra.id_obra}.pdf"', r_pdf.headers["content-disposition"])

        r_xlsx = self.client.get(
            f"/api/v1/obras-contratos/directivo/obras/{obra.id_obra}/reporte-financiero/exportar",
            params={"formato": "xlsx"},
            headers=_auth_header(self.directivo),
        )
        self.assertEqual(r_xlsx.status_code, 200, r_xlsx.text)
        wb = openpyxl.load_workbook(BytesIO(r_xlsx.content))
        self.assertIn("Resumen Financiero", wb.sheetnames)

    def test_14_actividades_criticas_y_alertas_internas_por_rol(self) -> None:
        hoy = date.today()
        obra, _ = self._crear_obra_operativa_base()
        conc = self._cargar_concepto_y_apertura(
            obra,
            cantidad=Decimal("100.00"),
            precio=Decimal("1000.00"),
            fecha_inicio_prog=hoy - timedelta(days=20),
            fecha_fin_prog=hoy - timedelta(days=4),
            clave="CRIT-01",
        )

        # Actividades críticas (RF-SUP-05)
        r_crit = self.client.get(
            f"/api/v1/obras-contratos/obras/{obra.id_obra}/actividades-criticas",
            headers=_auth_header(self.supervisor),
        )
        self.assertEqual(r_crit.status_code, 200, r_crit.text)
        self.assertTrue(r_crit.json()[0]["vencida_con_atraso"])
        self.assertEqual(r_crit.json()[0]["dias_atraso"], 4)

        # Obra en vacante operativa + prueba de laboratorio RECHAZADO -> verificar alertas por rol (RNF-USA-03)
        obra_vac, _ = self._crear_obra_operativa_base(
            nombre="Obra Vacante", estatus_clave="ALERTA_VACANTE_OPERATIVA", con_contrato=False
        )
        ensayo = self.session.exec(select(CatTipoEnsayo)).first()
        assert ensayo is not None
        self.session.add(
            ControlCalidadPruebas(
                id_obra_concepto=conc.id_obra_concepto,
                id_tipo_ensayo=ensayo.id_tipo_ensayo,
                id_estatus_dictamen=_get_est(self.session, "CALIDAD", "RECHAZADO"),
                fecha_muestreo=hoy,
                valor_obtenido="Rechazado",
                url_reporte_laboratorio="calidad/test.pdf",
            )
        )
        self.session.commit()

        r_al_adm = self.client.get("/api/v1/obras-contratos/obras/alertas-internas", headers=_auth_header(self.admin))
        self.assertEqual(r_al_adm.status_code, 200)
        self.assertTrue(any(a["tipo"] == "VACANTE_OPERATIVA" and a["id_obra"] == obra_vac.id_obra for a in r_al_adm.json()))

        r_al_sup = self.client.get("/api/v1/obras-contratos/obras/alertas-internas", headers=_auth_header(self.supervisor))
        self.assertEqual(r_al_sup.status_code, 200)
        self.assertTrue(any(a["tipo"] == "CALIDAD_ENSAYO_RECHAZADO" and a["id_obra"] == obra.id_obra for a in r_al_sup.json()))
        self.assertFalse(any(a["tipo"] == "VACANTE_OPERATIVA" for a in r_al_sup.json()))

    def test_15_documentos_upload_descarga_y_bloqueo_exe_js(self) -> None:
        obra, _ = self._crear_obra_operativa_base()
        # Crear nota borrador (0 firmas) para adjuntar evidencias
        r_nota = self.client.post(
            "/api/v1/bitacora-expediente/notas",
            json={
                "id_obra": obra.id_obra,
                "clave_tipo_nota": "APERTURA",
                "asunto": "Nota evidencias",
                "descripcion": "Pruebas upload",
            },
            headers=_auth_header(self.residente),
        )
        self.assertEqual(r_nota.status_code, 201)
        id_nota = r_nota.json()["id_nota"]

        # Bloqueo .exe y .js (RNF-USA-05)
        for bad_name in ("virus.exe", "script.js"):
            r_bad = self.client.post(
                "/api/v1/bitacora-expediente/evidencias/upload",
                data={"id_nota": str(id_nota)},
                files=[("archivos", (bad_name, b"MALICIOUS", "application/octet-stream"))],
                headers=_auth_header(self.residente),
            )
            self.assertEqual(r_bad.status_code, 400, f"Debió rechazar {bad_name}: {r_bad.status_code}")

        # Upload válido de evidencia PDF
        r_ok = self.client.post(
            "/api/v1/bitacora-expediente/evidencias/upload",
            data={"id_nota": str(id_nota), "descripcion_pie_foto": "Plano aprobado"},
            files=[("archivos", ("plano.pdf", b"%PDF-1.4 PLANO-T06", "application/pdf"))],
            headers=_auth_header(self.residente),
        )
        self.assertEqual(r_ok.status_code, 201, r_ok.text)

        # Listado consolidado y descarga FileResponse (RF-ADM-07)
        r_docs = self.client.get(
            f"/api/v1/obras-contratos/obras/{obra.id_obra}/documentos",
            headers=_auth_header(self.directivo),
        )
        self.assertEqual(r_docs.status_code, 200, r_docs.text)
        docs = r_docs.json()
        cats = {d["categoria"] for d in docs}
        self.assertIn("CONTRATO", cats)
        self.assertIn("EVIDENCIA", cats)

        ev_doc = next(d for d in docs if d["categoria"] == "EVIDENCIA")
        r_dl = self.client.get(ev_doc["download_url"], headers=_auth_header(self.directivo))
        self.assertEqual(r_dl.status_code, 200)
        self.assertEqual(r_dl.content, b"%PDF-1.4 PLANO-T06")

    def test_16_residente_contratos_polizas_anticipos_y_aislamiento_obra(self) -> None:
        hoy = date.today()
        obra, _ = self._crear_obra_operativa_base(
            nombre="Obra Residente Contratos",
            estatus_clave="EN_CONFIGURACION",
            con_contrato=False,
        )
        # Crear segundo residente NO asignado a la obra
        res_ajeno = Usuarios(
            id_rol_usuario=self.roles["RESIDENTE"],
            nombre_completo="Residente Ajeno",
            correo="res.ajeno@obraspublicas.gob.mx",
            rfc="RESA880101ZZ9",
            password_hash=get_password_hash("ResAjeno1234!"),
            activo=True,
        )
        contratista = Contratistas(
            rfc="CRES010101AA1",
            razon_social="Constructora Residente SA",
            activo=True,
        )
        self.session.add_all([res_ajeno, contratista])
        self.session.commit()
        self.session.refresh(res_ajeno)
        self.session.refresh(contratista)

        tipo_pol = self.session.exec(select(CatTipoPoliza)).first()
        assert tipo_pol is not None

        # 1. Residente ajeno NO puede registrar contrato (403)
        r_forb_c = self.client.post(
            "/api/v1/obras-contratos/contratos",
            json={
                "id_obra": obra.id_obra,
                "id_contratista": contratista.id_contratista,
                "numero_contrato": "CONT-AJENO-01",
                "monto_contrato": "500000.00",
                "monto_anticipo": "50000.00",
            },
            headers=_auth_header(res_ajeno),
        )
        self.assertEqual(r_forb_c.status_code, 403, r_forb_c.text)

        # 2. Residente asignado SÍ puede registrar y actualizar contrato, pólizas y anticipos
        r_c = self.client.post(
            "/api/v1/obras-contratos/contratos",
            json={
                "id_obra": obra.id_obra,
                "id_contratista": contratista.id_contratista,
                "numero_contrato": "CONT-RES-01",
                "monto_contrato": "500000.00",
                "monto_anticipo": "50000.00",
            },
            headers=_auth_header(self.residente),
        )
        self.assertEqual(r_c.status_code, 201, r_c.text)
        id_contrato = r_c.json()["id_contrato"]

        r_c_upd_forb = self.client.patch(
            f"/api/v1/obras-contratos/contratos/{id_contrato}",
            json={"monto_contrato": "550000.00"},
            headers=_auth_header(res_ajeno),
        )
        self.assertEqual(r_c_upd_forb.status_code, 403)

        r_c_upd = self.client.patch(
            f"/api/v1/obras-contratos/contratos/{id_contrato}",
            json={"monto_contrato": "550000.00"},
            headers=_auth_header(self.residente),
        )
        self.assertEqual(r_c_upd.status_code, 200, r_c_upd.text)

        # Póliza: ajeno -> 403, asignado -> 201 y PATCH 200
        r_p_forb = self.client.post(
            "/api/v1/obras-contratos/polizas",
            json={
                "id_contrato": id_contrato,
                "id_tipo_poliza": tipo_pol.id_tipo_poliza,
                "numero_poliza": "POL-RES-01",
                "fecha_vencimiento": (hoy + timedelta(days=180)).isoformat(),
                "archivo_poliza": "polizas/pol1.pdf",
            },
            headers=_auth_header(res_ajeno),
        )
        self.assertEqual(r_p_forb.status_code, 403)

        r_p = self.client.post(
            "/api/v1/obras-contratos/polizas",
            json={
                "id_contrato": id_contrato,
                "id_tipo_poliza": tipo_pol.id_tipo_poliza,
                "numero_poliza": "POL-RES-01",
                "fecha_vencimiento": (hoy + timedelta(days=180)).isoformat(),
                "archivo_poliza": "polizas/pol1.pdf",
            },
            headers=_auth_header(self.residente),
        )
        self.assertEqual(r_p.status_code, 201, r_p.text)
        id_poliza = r_p.json()["id_poliza"]

        self.assertEqual(
            self.client.patch(
                f"/api/v1/obras-contratos/polizas/{id_poliza}",
                json={"fecha_vencimiento": (hoy + timedelta(days=240)).isoformat()},
                headers=_auth_header(res_ajeno),
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/v1/obras-contratos/polizas/{id_poliza}",
                json={"fecha_vencimiento": (hoy + timedelta(days=240)).isoformat()},
                headers=_auth_header(self.residente),
            ).status_code,
            200,
        )

        # Anticipo: ajeno -> 403, asignado -> 201
        self.assertEqual(
            self.client.post(
                f"/api/v1/obras-contratos/contratos/{id_contrato}/anticipos",
                json={
                    "ejercicio_fiscal": hoy.year,
                    "monto_anticipo": "50000.00",
                    "porcentaje_amortizacion_default": "0.1000",
                },
                headers=_auth_header(res_ajeno),
            ).status_code,
            403,
        )
        r_ant = self.client.post(
            f"/api/v1/obras-contratos/contratos/{id_contrato}/anticipos",
            json={
                "ejercicio_fiscal": hoy.year,
                "monto_anticipo": "50000.00",
                "porcentaje_amortizacion_default": "0.1000",
            },
            headers=_auth_header(self.residente),
        )
        self.assertEqual(r_ant.status_code, 201, r_ant.text)

        # 3. RN-ADM-04.5: Tras Nota #1 Apertura firmada, PATCH /contratos/{id} queda congelado (HTTP 400)
        self._cargar_concepto_y_apertura(obra, cantidad=Decimal("10.00"), precio=Decimal("1000.00"), clave="RES-C01")
        r_congelado = self.client.patch(
            f"/api/v1/obras-contratos/contratos/{id_contrato}",
            json={"monto_contrato": "560000.00"},
            headers=_auth_header(self.residente),
        )
        self.assertEqual(r_congelado.status_code, 400, r_congelado.text)

    def test_17_documentos_previos_repositorio_expediente_y_baja_logica(self) -> None:
        obra, _ = self._crear_obra_operativa_base(
            nombre="Obra Docs Previos",
            estatus_clave="EN_CONFIGURACION",
            con_contrato=False,
        )
        res_ajeno = Usuarios(
            id_rol_usuario=self.roles["RESIDENTE"],
            nombre_completo="Residente Ajeno Previos",
            correo="res.ajeno.prev@obraspublicas.gob.mx",
            rfc="RESP890101ZZ8",
            password_hash=get_password_hash("ResAjeno1234!"),
            activo=True,
        )
        self.session.add(res_ajeno)
        self.session.commit()
        self.session.refresh(res_ajeno)

        # 1. Listado del catálogo base (10 tipos precargados en seed.py, 9 obligatorios recomendados)
        r_cat = self.client.get(
            "/api/v1/obras-contratos/catalogos/tipos-documento-previo",
            headers=_auth_header(self.residente),
        )
        self.assertEqual(r_cat.status_code, 200, r_cat.text)
        tipos = r_cat.json()
        self.assertEqual(len(tipos), 10)
        tipo_presup = next(t for t in tipos if t["clave"] == "AUTORIZACION_PRESUPUESTAL")
        tipo_inmueble = next(t for t in tipos if t["clave"] == "ENTREGA_INMUEBLE")

        # 2. Bloqueo de .exe (HTTP 400) y bloqueo a residente ajeno (HTTP 403)
        r_exe = self.client.post(
            f"/api/v1/obras-contratos/obras/{obra.id_obra}/documentos-previos/upload",
            data={"id_tipo_doc": str(tipo_presup["id_tipo_doc"]), "observaciones": "Malicioso"},
            files={"archivo": ("script.exe", b"MZ...", "application/octet-stream")},
            headers=_auth_header(self.admin),
        )
        self.assertEqual(r_exe.status_code, 400, r_exe.text)

        r_forb = self.client.post(
            f"/api/v1/obras-contratos/obras/{obra.id_obra}/documentos-previos/upload",
            data={"id_tipo_doc": str(tipo_presup["id_tipo_doc"])},
            files={"archivo": ("oficio.pdf", b"%PDF-1.4 AJENO", "application/pdf")},
            headers=_auth_header(res_ajeno),
        )
        self.assertEqual(r_forb.status_code, 403, r_forb.text)

        # 3. Subida PDF por Administrador y por Residente asignado
        r_up_adm = self.client.post(
            f"/api/v1/obras-contratos/obras/{obra.id_obra}/documentos-previos/upload",
            data={"id_tipo_doc": str(tipo_presup["id_tipo_doc"]), "observaciones": "Oficio 2026"},
            files={"archivo": ("autorizacion_presupuestal.pdf", b"%PDF-1.4 OFICIO-PRESUP", "application/pdf")},
            headers=_auth_header(self.admin),
        )
        self.assertEqual(r_up_adm.status_code, 201, r_up_adm.text)
        doc_adm = r_up_adm.json()
        self.assertEqual(doc_adm["clave_tipo_doc"], "AUTORIZACION_PRESUPUESTAL")

        r_up_res = self.client.post(
            f"/api/v1/obras-contratos/obras/{obra.id_obra}/documentos-previos/upload",
            data={"id_tipo_doc": str(tipo_inmueble["id_tipo_doc"]), "observaciones": "Acta firmada"},
            files={"archivo": ("entrega_inmueble.pdf", b"%PDF-1.4 ACTA-INMUEBLE", "application/pdf")},
            headers=_auth_header(self.residente),
        )
        self.assertEqual(r_up_res.status_code, 201, r_up_res.text)
        doc_res = r_up_res.json()

        # 4. Checklist informativo: 2 de 9 recomendados cargados (sin bloquear Nota #1 Apertura)
        r_prev = self.client.get(
            f"/api/v1/obras-contratos/obras/{obra.id_obra}/documentos-previos",
            headers=_auth_header(self.directivo),
        )
        self.assertEqual(r_prev.status_code, 200, r_prev.text)
        resumen = r_prev.json()["resumen_checklist"]
        self.assertEqual(resumen["total_recomendados"], 9)
        self.assertEqual(resumen["recomendados_cargados"], 2)
        self.assertEqual(resumen["recomendados_faltantes"], 7)
        self.assertEqual(len(r_prev.json()["documentos"]), 2)

        # 5. Integración con expediente RF-ADM-07 (GET /documentos + /documentos/descargar FileResponse)
        r_docs = self.client.get(
            f"/api/v1/obras-contratos/obras/{obra.id_obra}/documentos",
            headers=_auth_header(self.directivo),
        )
        self.assertEqual(r_docs.status_code, 200, r_docs.text)
        docs_prev = [d for d in r_docs.json() if d["categoria"] == "DOCUMENTO_PREVIO"]
        self.assertEqual(len(docs_prev), 2)

        doc_dl = next(d for d in docs_prev if d["id_documento"] == doc_adm["id_doc_previo"])
        r_dl = self.client.get(doc_dl["download_url"], headers=_auth_header(self.directivo))
        self.assertEqual(r_dl.status_code, 200)
        self.assertEqual(r_dl.content, b"%PDF-1.4 OFICIO-PRESUP")

        # 6. Baja lógica (DELETE) y exclusión de listados/descargas; bloqueada si obra FINIQUITADA
        r_del = self.client.delete(
            f"/api/v1/obras-contratos/obras/{obra.id_obra}/documentos-previos/{doc_res['id_doc_previo']}",
            headers=_auth_header(self.residente),
        )
        self.assertEqual(r_del.status_code, 200, r_del.text)
        r_prev2 = self.client.get(
            f"/api/v1/obras-contratos/obras/{obra.id_obra}/documentos-previos",
            headers=_auth_header(self.directivo),
        )
        self.assertEqual(len(r_prev2.json()["documentos"]), 1)
        self.assertEqual(r_prev2.json()["resumen_checklist"]["recomendados_cargados"], 1)

        # Obra FINIQUITADA bloquea baja lógica
        obra.id_estatus = _get_est(self.session, "OBRA", "FINIQUITADA")
        self.session.add(obra)
        self.session.commit()
        r_del_fin = self.client.delete(
            f"/api/v1/obras-contratos/obras/{obra.id_obra}/documentos-previos/{doc_adm['id_doc_previo']}",
            headers=_auth_header(self.admin),
        )
        self.assertEqual(r_del_fin.status_code, 400, r_del_fin.text)

    def test_18_asignaciones_activas_y_auditoria_accion_nombre(self) -> None:
        obra, _ = self._crear_obra_operativa_base(nombre="Obra Asignaciones y Auditoría")

        # 1. Listar asignaciones de obra: incluye activa=True, nombre_usuario y rol_nombre
        r_asigs = self.client.get(
            f"/api/v1/usuarios-accesos/obras/{obra.id_obra}/asignaciones",
            headers=_auth_header(self.admin),
        )
        self.assertEqual(r_asigs.status_code, 200, r_asigs.text)
        asigs = r_asigs.json()
        self.assertEqual(len(asigs), 3)
        for a in asigs:
            self.assertTrue(a["activa"])
            self.assertTrue(bool(a["nombre_usuario"]))
            self.assertIn(a["rol_nombre"], {"RESIDENTE", "SUPERVISOR", "SUPERINTENDENTE"})

        # Desvincular supervisor (fecha_fin_asignacion = hoy -> activa debe ser False)
        asig_sup = next(a for a in asigs if a["id_usuario"] == self.supervisor.id_usuario)
        r_desv = self.client.patch(
            f"/api/v1/usuarios-accesos/asignaciones/{asig_sup['id_asignacion']}/desvincular",
            headers=_auth_header(self.admin),
        )
        self.assertEqual(r_desv.status_code, 200, r_desv.text)

        r_asigs_post = self.client.get(
            f"/api/v1/usuarios-accesos/obras/{obra.id_obra}/asignaciones",
            headers=_auth_header(self.admin),
        )
        self.assertEqual(r_asigs_post.status_code, 200)
        asig_sup_post = next(
            a for a in r_asigs_post.json() if a["id_asignacion"] == asig_sup["id_asignacion"]
        )
        self.assertFalse(asig_sup_post["activa"])

        # 2. Auditoría incluye accion_nombre legible desde TipoAccion
        r_aud = self.client.get(
            "/api/v1/usuarios-accesos/auditoria",
            headers=_auth_header(self.admin),
        )
        self.assertEqual(r_aud.status_code, 200, r_aud.text)
        logs = r_aud.json()
        self.assertGreater(len(logs), 0)
        self.assertTrue(all(bool(l.get("accion_nombre")) for l in logs))
        self.assertIn("DESVINCULACION_PERSONAL_OBRA", {l["accion_nombre"] for l in logs})

    def test_19_finiquito_firmantes_fotos_notas_y_refresco_jwt(self) -> None:
        from app.core.security import decode_access_token

        obra, _ = self._crear_obra_operativa_base(nombre="Obra Finiquito y Pulido")
        self._cargar_concepto_y_apertura(obra, cantidad=Decimal("10.00"), precio=Decimal("1000.00"), clave="FIN-01")

        # 1. Nota general SEGUIMIENTO ya no exige mínimo 5 fotos (0 mínimas) y expone nombre_usuario / rol_usuario
        r_seg = self.client.post(
            "/api/v1/bitacora-expediente/notas",
            json={
                "id_obra": obra.id_obra,
                "clave_tipo_nota": "SEGUIMIENTO",
                "asunto": "Seguimiento semanal",
                "descripcion": "Verificación de frentes de trabajo",
            },
            headers=_auth_header(self.supervisor),
        )
        self.assertEqual(r_seg.status_code, 201, r_seg.text)
        id_seg = r_seg.json()["id_nota"]

        with patch("app.core.security.solicitar_firma_externa", return_value="SELLO-SEG-OK"):
            r_seg_ok = self.client.patch(
                f"/api/v1/bitacora-expediente/notas/{id_seg}/firmar",
                json={"correo_confirmacion": self.supervisor.correo, "password_confirmacion": "Supervisor1234!"},
                headers=_auth_header(self.supervisor),
            )
        self.assertEqual(r_seg_ok.status_code, 200, r_seg_ok.text)
        firma_info = r_seg_ok.json()["firmas"][0]
        self.assertEqual(firma_info["nombre_usuario"], self.supervisor.nombre_completo)
        self.assertEqual(firma_info["rol_usuario"], "SUPERVISOR")

        # 2. AVISO_TERMINACION exige 6 fotos + POST /obras/{id}/finiquito
        r_av = self.client.post(
            "/api/v1/bitacora-expediente/notas",
            json={
                "id_obra": obra.id_obra,
                "clave_tipo_nota": "AVISO_TERMINACION",
                "asunto": "Aviso de terminación",
                "descripcion": "Trabajos concluidos al 100%",
            },
            headers=_auth_header(self.superintendente),
        )
        self.assertEqual(r_av.status_code, 201, r_av.text)
        id_av = r_av.json()["id_nota"]

        # Con 5 fotos debe fallar (requiere 6)
        self._adjuntar_fotos_nota(id_av, self.superintendente, cantidad=5)
        with patch("app.core.security.solicitar_firma_externa", return_value="SELLO-AV-5"):
            r_av_5 = self.client.patch(
                f"/api/v1/bitacora-expediente/notas/{id_av}/firmar",
                json={"correo_confirmacion": self.superintendente.correo, "password_confirmacion": "Superint1234!"},
                headers=_auth_header(self.superintendente),
            )
        self.assertEqual(r_av_5.status_code, 400, r_av_5.text)

        # Adjuntar 6a foto -> firma exitosa
        self._adjuntar_fotos_nota(id_av, self.superintendente, cantidad=1)
        with patch("app.core.security.solicitar_firma_externa", return_value="SELLO-AV-6"):
            r_av_6 = self.client.patch(
                f"/api/v1/bitacora-expediente/notas/{id_av}/firmar",
                json={"correo_confirmacion": self.superintendente.correo, "password_confirmacion": "Superint1234!"},
                headers=_auth_header(self.superintendente),
            )
        self.assertEqual(r_av_6.status_code, 200, r_av_6.text)

        # Ejecutar POST /api/v1/obras-contratos/obras/{id_obra}/finiquito
        with patch("app.core.security.solicitar_firma_externa", return_value="SELLO-FINIQUITO-OK"):
            r_fin = self.client.post(
                f"/api/v1/obras-contratos/obras/{obra.id_obra}/finiquito",
                json={
                    "correo_confirmacion": self.residente.correo,
                    "password_confirmacion": "Residente1234!",
                    "observaciones_finiquito": "Recepción sin pendientes",
                },
                headers=_auth_header(self.residente),
            )
        self.assertEqual(r_fin.status_code, 200, r_fin.text)
        fin_data = r_fin.json()
        self.assertEqual(fin_data["estado_obra"], "FINIQUITADA")
        self.assertEqual(fin_data["estado_contrato"], "FINIQUITADO")
        self.assertEqual(fin_data["sello_digital_residente"], "SELLO-FINIQUITO-OK")

        # 3. Renovación condicionada JWT + CORS expose_headers
        # 3a) Token fresco (18 min restantes > umbral 10 min) en POST -> NO refresca
        tok_fresco = create_access_token(
            {"sub": str(self.admin.id_usuario), "correo": self.admin.correo},
            expires_delta=timedelta(minutes=18),
        )
        r_no_ref = self.client.post(
            "/api/v1/usuarios-accesos/catalogos/unidades-medida",
            json={"clave": "U_FRESCO", "nombre": "Unidad Fresco"},
            headers={"Authorization": f"Bearer {tok_fresco}", "Origin": "http://localhost:5173"},
        )
        self.assertEqual(r_no_ref.status_code, 201, r_no_ref.text)
        self.assertNotIn("x-refreshed-token", {k.lower() for k in r_no_ref.headers.keys()})

        # 3b) Token próximo a vencer (4 min restantes < umbral 10 min) en GET -> NO refresca
        tok_corto = create_access_token(
            {"sub": str(self.admin.id_usuario), "correo": self.admin.correo},
            expires_delta=timedelta(minutes=4),
        )
        r_get_corto = self.client.get(
            "/api/v1/usuarios-accesos/mi-perfil",
            headers={"Authorization": f"Bearer {tok_corto}", "Origin": "http://localhost:5173"},
        )
        self.assertEqual(r_get_corto.status_code, 200)
        self.assertNotIn("x-refreshed-token", {k.lower() for k in r_get_corto.headers.keys()})

        # 3c) Token próximo a vencer (4 min restantes) en POST 2xx -> SÍ envía X-Refreshed-Token y CORS expose_headers
        r_ref = self.client.post(
            "/api/v1/usuarios-accesos/catalogos/unidades-medida",
            json={"clave": "U_REFRESH", "nombre": "Unidad Refresh"},
            headers={"Authorization": f"Bearer {tok_corto}", "Origin": "http://localhost:5173"},
        )
        self.assertEqual(r_ref.status_code, 201, r_ref.text)
        nuevo_tok = r_ref.headers.get("X-Refreshed-Token")
        self.assertIsNotNone(nuevo_tok, f"Falta header X-Refreshed-Token: {dict(r_ref.headers)}")
        assert nuevo_tok is not None
        self.assertGreater(decode_access_token(nuevo_tok)["exp"], decode_access_token(tok_corto)["exp"])

        expose = r_ref.headers.get("access-control-expose-headers", "")
        self.assertIn("X-Refreshed-Token", expose)
        self.assertIn("Content-Disposition", expose)

    def test_20_revision_academica_fechas_decimales_bitacora_25mb_y_permisos(self) -> None:
        from app.core.security import validar_formato_y_tamano_archivo
        from app.core.storage import MAX_MB_POR_ARCHIVO_DEFAULT
        from fastapi import HTTPException

        hoy = date.today()
        obra, _ = self._crear_obra_operativa_base(
            nombre="Obra Revisión Académica",
            presupuesto=Decimal("1000000.00"),
            fecha_fin=hoy + timedelta(days=120),
        )
        conc = self._cargar_concepto_y_apertura(
            obra, cantidad=Decimal("100.00"), precio=Decimal("10000.00"), clave="ACAD-01"
        )

        # 1. Edición de fechas en estimación BORRADOR/RECHAZADA + validación traslape + retencion_atraso
        tipo_ord = self.session.exec(select(CatTipoEstimacion).where(CatTipoEstimacion.clave == "ORDINARIA")).first()
        assert tipo_ord is not None
        r_e1 = self.client.post(
            "/api/v1/estimaciones/",
            json={
                "id_obra": obra.id_obra,
                "id_tipo_estimacion": tipo_ord.id_tipo_estimacion,
                "numero_estimacion": 1,
                "periodo_inicio": (hoy - timedelta(days=20)).isoformat(),
                "periodo_fin": (hoy - timedelta(days=11)).isoformat(),
                "detalles": [{"id_obra_concepto": conc.id_obra_concepto, "cantidad_estimada": "10.00"}],
            },
            headers=_auth_header(self.superintendente),
        )
        self.assertEqual(r_e1.status_code, 201, r_e1.text)
        r_e2 = self.client.post(
            "/api/v1/estimaciones/",
            json={
                "id_obra": obra.id_obra,
                "id_tipo_estimacion": tipo_ord.id_tipo_estimacion,
                "numero_estimacion": 2,
                "periodo_inicio": (hoy - timedelta(days=10)).isoformat(),
                "periodo_fin": (hoy - timedelta(days=1)).isoformat(),
                "retencion_atraso": "500.00",
                "detalles": [{"id_obra_concepto": conc.id_obra_concepto, "cantidad_estimada": "10.00"}],
            },
            headers=_auth_header(self.superintendente),
        )
        self.assertEqual(r_e2.status_code, 201, r_e2.text)
        id_e2 = r_e2.json()["id_estimacion"]

        # Traslape con Est #1 -> 400
        r_traslape = self.client.patch(
            f"/api/v1/estimaciones/{id_e2}/corregir",
            json={"periodo_inicio": (hoy - timedelta(days=15)).isoformat()},
            headers=_auth_header(self.superintendente),
        )
        self.assertEqual(r_traslape.status_code, 400, r_traslape.text)

        # Fuera de rango contractual -> 400
        r_fuera = self.client.patch(
            f"/api/v1/estimaciones/{id_e2}/corregir",
            json={"periodo_fin": (obra.fecha_fin + timedelta(days=5)).isoformat()},
            headers=_auth_header(self.superintendente),
        )
        self.assertEqual(r_fuera.status_code, 400, r_fuera.text)

        # Fechas válidas + retencion_atraso actualizada -> 200 y reflejada en carátula
        r_fechas_ok = self.client.patch(
            f"/api/v1/estimaciones/{id_e2}/corregir",
            json={
                "periodo_inicio": (hoy - timedelta(days=9)).isoformat(),
                "periodo_fin": hoy.isoformat(),
                "retencion_atraso": "1000.00",
            },
            headers=_auth_header(self.superintendente),
        )
        self.assertEqual(r_fechas_ok.status_code, 200, r_fechas_ok.text)
        self.assertEqual(r_fechas_ok.json()["periodo_inicio"], (hoy - timedelta(days=9)).isoformat())
        self.assertEqual(Decimal(str(r_fechas_ok.json()["retencion_atraso"])), Decimal("1000.00"))
        r_car = self.client.get(f"/api/v1/estimaciones/{id_e2}/caratula", headers=_auth_header(self.superintendente))
        self.assertEqual(r_car.status_code, 200)
        self.assertEqual(Decimal(str(r_car.json()["retencion_atraso"])), Decimal("1000.00"))

        # 2. Precisión decimal estricta (máx. 2 decimales) en Reporte Diario (create y update)
        r_dec_bad = self.client.post(
            "/api/v1/bitacora-expediente/reportes-diarios",
            json={
                "id_obra": obra.id_obra,
                "fecha_reporte": hoy.isoformat(),
                "porcentaje_avance_reportado": 1.999999999999999,
            },
            headers=_auth_header(self.supervisor),
        )
        self.assertIn(r_dec_bad.status_code, {400, 422}, r_dec_bad.text)

        r_rep_ok = self.client.post(
            "/api/v1/bitacora-expediente/reportes-diarios",
            json={
                "id_obra": obra.id_obra,
                "fecha_reporte": hoy.isoformat(),
                "actividades_realizadas": "Avance preciso",
                "clima": "SOLEADO",
                "personal_cantidad": 8,
                "porcentaje_avance_reportado": "12.50",
            },
            headers=_auth_header(self.supervisor),
        )
        self.assertEqual(r_rep_ok.status_code, 201, r_rep_ok.text)
        id_rep = r_rep_ok.json()["id_reporte"]

        r_upd_bad = self.client.patch(
            f"/api/v1/bitacora-expediente/reportes-diarios/{id_rep}",
            json={"porcentaje_avance_reportado": "15.123"},
            headers=_auth_header(self.supervisor),
        )
        self.assertIn(r_upd_bad.status_code, {400, 422}, r_upd_bad.text)

        # 3a. DELETE evidencias permitido en BORRADOR y bloqueado (403) cuando reporte está ENVIADO
        self._adjuntar_fotos_reporte(id_rep, cantidad=6)
        r_evs = self.client.get(
            f"/api/v1/bitacora-expediente/reportes-diarios/{id_rep}/evidencias",
            headers=_auth_header(self.supervisor),
        )
        evs = r_evs.json()
        self.assertEqual(len(evs), 6)
        r_del_borr = self.client.delete(
            f"/api/v1/bitacora-expediente/evidencias/{evs[0]['id_evidencia']}",
            headers=_auth_header(self.supervisor),
        )
        self.assertEqual(r_del_borr.status_code, 200, r_del_borr.text)

        r_env_rep = self.client.patch(
            f"/api/v1/bitacora-expediente/reportes-diarios/{id_rep}/enviar",
            headers=_auth_header(self.supervisor),
        )
        self.assertEqual(r_env_rep.status_code, 200, r_env_rep.text)
        r_del_env = self.client.delete(
            f"/api/v1/bitacora-expediente/evidencias/{evs[1]['id_evidencia']}",
            headers=_auth_header(self.supervisor),
        )
        self.assertEqual(r_del_env.status_code, 403, r_del_env.text)

        # 3b. Máximo una APERTURA (409) y máximo un CIERRE (409), y SUPERVISOR ampliado
        r_dup_ap = self.client.post(
            "/api/v1/bitacora-expediente/notas",
            json={"id_obra": obra.id_obra, "clave_tipo_nota": "APERTURA", "asunto": "Dup", "descripcion": "Dup"},
            headers=_auth_header(self.residente),
        )
        self.assertEqual(r_dup_ap.status_code, 409, r_dup_ap.text)

        r_c1 = self.client.post(
            "/api/v1/bitacora-expediente/notas",
            json={"id_obra": obra.id_obra, "clave_tipo_nota": "CIERRE", "asunto": "Cierre 1", "descripcion": "Borrador"},
            headers=_auth_header(self.residente),
        )
        self.assertEqual(r_c1.status_code, 201, r_c1.text)
        r_c2 = self.client.post(
            "/api/v1/bitacora-expediente/notas",
            json={"id_obra": obra.id_obra, "clave_tipo_nota": "CIERRE", "asunto": "Cierre 2", "descripcion": "Dup"},
            headers=_auth_header(self.residente),
        )
        self.assertEqual(r_c2.status_code, 409, r_c2.text)

        # Supervisor puede emitir SOLICITUD y ORDEN_TRABAJO, pero NO APERTURA/CIERRE/AVISO_TERMINACION
        r_sup_sol = self.client.post(
            "/api/v1/bitacora-expediente/notas",
            json={"id_obra": obra.id_obra, "clave_tipo_nota": "SOLICITUD", "asunto": "Solicitud Sup", "descripcion": "Ok"},
            headers=_auth_header(self.supervisor),
        )
        self.assertEqual(r_sup_sol.status_code, 201, r_sup_sol.text)
        r_sup_av = self.client.post(
            "/api/v1/bitacora-expediente/notas",
            json={"id_obra": obra.id_obra, "clave_tipo_nota": "AVISO_TERMINACION", "asunto": "No", "descripcion": "No"},
            headers=_auth_header(self.supervisor),
        )
        self.assertEqual(r_sup_av.status_code, 403)

        # 4. Límite de archivo 25 MB
        self.assertEqual(MAX_MB_POR_ARCHIVO_DEFAULT, 25)
        validar_formato_y_tamano_archivo("plano.pdf", (".pdf",), tamano_bytes=20 * 1024 * 1024)
        with self.assertRaises(HTTPException) as ctx_26:
            validar_formato_y_tamano_archivo("plano.pdf", (".pdf",), tamano_bytes=26 * 1024 * 1024)
        self.assertEqual(ctx_26.exception.status_code, 400)

        # 5. RESIDENTE bloqueado (403) al importar Excel de catálogo de obra
        r_res_xls = self.client.post(
            f"/api/v1/obras-contratos/obras/{obra.id_obra}/catalogo/importar-excel",
            files={"archivo": ("cat.xlsx", b"PK\x03\x04DUMMY", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            headers=_auth_header(self.residente),
        )
        self.assertEqual(r_res_xls.status_code, 403, r_res_xls.text)

        # 6. Restablecimiento de contraseña por Administrador + login + Auditoria_Logs
        r_pwd = self.client.patch(
            f"/api/v1/usuarios-accesos/usuarios/{self.supervisor.id_usuario}",
            json={"password": "NuevaClave2026!"},
            headers=_auth_header(self.admin),
        )
        self.assertEqual(r_pwd.status_code, 200, r_pwd.text)
        self.session.refresh(self.supervisor)
        self.assertTrue(self.supervisor.password_hash.startswith("$2b$12$"))

        r_login_new = self.client.post(
            "/api/v1/usuarios-accesos/login",
            data={"username": self.supervisor.correo, "password": "NuevaClave2026!"},
        )
        self.assertEqual(r_login_new.status_code, 200, r_login_new.text)
        aud_upd = self.session.exec(
            select(AuditoriaLogs, TipoAccion)
            .join(TipoAccion)
            .where(TipoAccion.accion_ejecutada == "ACTUALIZACION_USUARIO")
        ).first()
        self.assertIsNotNone(aud_upd)

    def test_21_catalogo_tipo_ordinario_y_eliminacion_concepto_rn_supt_01_6(self) -> None:
        """Verifica clave_tipo_concepto=ORDINARIO y eliminación controlada de conceptos antes de Nota #1."""
        from app.models_base import CatConceptosMaestro

        hoy = date.today()
        obra, _ = self._crear_obra_operativa_base(
            nombre="Obra Eliminación Conceptos",
            presupuesto=Decimal("500000.00"),
            fecha_fin=hoy + timedelta(days=90),
        )
        unidad = self.session.exec(select(CatUnidadesMedida)).first()
        assert unidad is not None

        # 1. Cargar 2 conceptos ordinarios antes de apertura -> deben devolver clave_tipo_concepto == ORDINARIO
        r_load = self.client.post(
            f"/api/v1/obras-contratos/obras/{obra.id_obra}/catalogo",
            json=[
                {
                    "id_unidad": unidad.id_unidad,
                    "partida": "PRELIMINARES",
                    "subpartida": "TRAZO",
                    "clave_concepto": "DEL-ORD-01",
                    "descripcion": "Trazo y nivelación a eliminar",
                    "cantidad_presupuestada": "10.00",
                    "precio_unitario": "1000.00",
                    "fecha_inicio_programada": hoy.isoformat(),
                    "fecha_fin_programada": (hoy + timedelta(days=15)).isoformat(),
                },
                {
                    "id_unidad": unidad.id_unidad,
                    "partida": "PRELIMINARES",
                    "subpartida": "TRAZO",
                    "clave_concepto": "DEL-ORD-02",
                    "descripcion": "Concepto que permanece tras apertura",
                    "cantidad_presupuestada": "20.00",
                    "precio_unitario": "1000.00",
                    "fecha_inicio_programada": hoy.isoformat(),
                    "fecha_fin_programada": (hoy + timedelta(days=30)).isoformat(),
                },
            ],
            headers=_auth_header(self.superintendente),
        )
        self.assertEqual(r_load.status_code, 201, r_load.text)
        cargados = r_load.json()
        self.assertEqual(len(cargados), 2)
        for c in cargados:
            self.assertEqual(c["clave_tipo_concepto"], "ORDINARIO")

        id_c1 = cargados[0]["id_obra_concepto"]
        id_c1_maestro = cargados[0]["id_concepto_maestro"]
        id_c2 = cargados[1]["id_obra_concepto"]

        # 2. Supervisor o Directivo NO pueden eliminar -> HTTP 403
        r_forb_sup = self.client.delete(
            f"/api/v1/obras-contratos/conceptos/{id_c1}",
            headers=_auth_header(self.supervisor),
        )
        self.assertEqual(r_forb_sup.status_code, 403, r_forb_sup.text)

        # 3. Superintendente asignado SÍ puede eliminar antes de Nota #1 -> HTTP 200
        r_del_ok = self.client.delete(
            f"/api/v1/obras-contratos/conceptos/{id_c1}",
            headers=_auth_header(self.superintendente),
        )
        self.assertEqual(r_del_ok.status_code, 200, r_del_ok.text)
        self.assertEqual(r_del_ok.json()["clave_concepto"], "DEL-ORD-01")
        # Cat_Conceptos_Maestro permanece intacto
        self.assertIsNotNone(self.session.get(CatConceptosMaestro, id_c1_maestro))
        # Evento auditado en Auditoria_Logs
        aud_del = self.session.exec(
            select(AuditoriaLogs, TipoAccion)
            .join(TipoAccion)
            .where(TipoAccion.accion_ejecutada == "ELIMINACION_CONCEPTO_OBRA")
        ).first()
        self.assertIsNotNone(aud_del)

        # 4. Tras firmar Nota #1 de APERTURA -> línea base congelada bloquea borrado con HTTP 400
        r_ap = self.client.post(
            "/api/v1/bitacora-expediente/notas",
            json={"id_obra": obra.id_obra, "clave_tipo_nota": "APERTURA", "asunto": "Apertura", "descripcion": "Inicio"},
            headers=_auth_header(self.residente),
        )
        self.assertEqual(r_ap.status_code, 201, r_ap.text)
        id_nota_ap = r_ap.json()["id_nota"]
        with patch("app.core.security.solicitar_firma_externa", return_value="SELLO-SAT-AP-DEL"):
            r_firm = self.client.patch(
                f"/api/v1/bitacora-expediente/notas/{id_nota_ap}/firmar",
                json={"correo_confirmacion": self.residente.correo, "password_confirmacion": "Residente1234!"},
                headers=_auth_header(self.residente),
            )
            self.assertEqual(r_firm.status_code, 200, r_firm.text)

        r_del_frozen = self.client.delete(
            f"/api/v1/obras-contratos/conceptos/{id_c2}",
            headers=_auth_header(self.superintendente),
        )
        self.assertEqual(r_del_frozen.status_code, 400, r_del_frozen.text)

    def test_22_estimaciones_correspondencia_estricta_por_tipo_concepto(self) -> None:
        """RN-SUPT-03.8: Ordinaria->Ordinarios, Adicionales->Adicionales, Extraordinaria->Extraordinarios."""
        hoy = date.today()
        obra, _ = self._crear_obra_operativa_base(
            nombre="Obra Correspondencia Estimaciones",
            presupuesto=Decimal("1000000.00"),
            fecha_fin=hoy + timedelta(days=90),
        )
        conc_ord = self._cargar_concepto_y_apertura(
            obra, cantidad=Decimal("10.00"), precio=Decimal("1000.00"), clave="CORR-ORD-01"
        )
        # Habilitar un concepto ordinario con cantidad adicional autorizada (5.00)
        conc_ord_db = self.session.get(ObraConceptos, conc_ord.id_obra_concepto)
        assert conc_ord_db is not None
        conc_ord_db.cantidad_adicional_autorizada = Decimal("5.00")
        self.session.add(conc_ord_db)
        self.session.commit()

        # Inyectar un concepto extraordinario con APU y firma SAT
        unidad = self.session.exec(select(CatUnidadesMedida)).first()
        assert unidad is not None
        with patch("app.core.security.solicitar_firma_externa", return_value="SELLO-SAT-EXT-22"):
            r_ext = self.client.post(
                "/api/v1/obras-contratos/conceptos/extraordinarios",
                json={
                    "id_obra": obra.id_obra,
                    "id_unidad": unidad.id_unidad,
                    "clave_concepto": "CORR-EXT-01",
                    "descripcion": "Concepto Extraordinario APU",
                    "cantidad_presupuestada": "8.00",
                    "precio_unitario": "2000.00",
                    "dictamen_apu_url": "apu/test_22.pdf",
                    "correo_confirmacion": self.residente.correo,
                    "password_confirmacion": "Residente1234!",
                },
                headers=_auth_header(self.residente),
            )
            self.assertEqual(r_ext.status_code, 201, r_ext.text)
        id_conc_ext = r_ext.json()["id_obra_concepto"]

        t_ord = self.session.exec(select(CatTipoEstimacion).where(CatTipoEstimacion.clave == "ORDINARIA")).first()
        t_adic = self.session.exec(select(CatTipoEstimacion).where(CatTipoEstimacion.clave == "CANTIDADES_ADICIONALES")).first()
        t_ext = self.session.exec(select(CatTipoEstimacion).where(CatTipoEstimacion.clave == "EXTRAORDINARIA")).first()
        assert t_ord and t_adic and t_ext

        # 1. ORDINARIA con concepto EXTRAORDINARIO -> 400
        r1 = self.client.post(
            "/api/v1/estimaciones/",
            json={
                "id_obra": obra.id_obra,
                "id_tipo_estimacion": t_ord.id_tipo_estimacion,
                "numero_estimacion": 1,
                "periodo_inicio": hoy.isoformat(),
                "periodo_fin": (hoy + timedelta(days=5)).isoformat(),
                "detalles": [{"id_obra_concepto": id_conc_ext, "cantidad_estimada": "1.00"}],
            },
            headers=_auth_header(self.superintendente),
        )
        self.assertEqual(r1.status_code, 400, r1.text)

        # 2. ORDINARIA excediendo cantidad_presupuestada (11 > 10, aunque haya 5 adicionales) -> 400
        r2 = self.client.post(
            "/api/v1/estimaciones/",
            json={
                "id_obra": obra.id_obra,
                "id_tipo_estimacion": t_ord.id_tipo_estimacion,
                "numero_estimacion": 1,
                "periodo_inicio": hoy.isoformat(),
                "periodo_fin": (hoy + timedelta(days=5)).isoformat(),
                "detalles": [{"id_obra_concepto": conc_ord.id_obra_concepto, "cantidad_estimada": "11.00"}],
            },
            headers=_auth_header(self.superintendente),
        )
        self.assertEqual(r2.status_code, 400, r2.text)

        # 3. ORDINARIA con concepto ORDINARIO dentro del tope (10.00) -> 201
        r3 = self.client.post(
            "/api/v1/estimaciones/",
            json={
                "id_obra": obra.id_obra,
                "id_tipo_estimacion": t_ord.id_tipo_estimacion,
                "numero_estimacion": 1,
                "periodo_inicio": hoy.isoformat(),
                "periodo_fin": (hoy + timedelta(days=5)).isoformat(),
                "detalles": [{"id_obra_concepto": conc_ord.id_obra_concepto, "cantidad_estimada": "10.00"}],
            },
            headers=_auth_header(self.superintendente),
        )
        self.assertEqual(r3.status_code, 201, r3.text)

        # 4. CANTIDADES_ADICIONALES con concepto EXTRAORDINARIO -> 400
        r4 = self.client.post(
            "/api/v1/estimaciones/",
            json={
                "id_obra": obra.id_obra,
                "id_tipo_estimacion": t_adic.id_tipo_estimacion,
                "numero_estimacion": 1,
                "periodo_inicio": hoy.isoformat(),
                "periodo_fin": (hoy + timedelta(days=5)).isoformat(),
                "detalles": [{"id_obra_concepto": id_conc_ext, "cantidad_estimada": "1.00"}],
            },
            headers=_auth_header(self.superintendente),
        )
        self.assertEqual(r4.status_code, 400, r4.text)

        # 5. CANTIDADES_ADICIONALES dentro del volumen adicional autorizado (5.00) -> 201
        r5 = self.client.post(
            "/api/v1/estimaciones/",
            json={
                "id_obra": obra.id_obra,
                "id_tipo_estimacion": t_adic.id_tipo_estimacion,
                "numero_estimacion": 1,
                "periodo_inicio": hoy.isoformat(),
                "periodo_fin": (hoy + timedelta(days=5)).isoformat(),
                "detalles": [{"id_obra_concepto": conc_ord.id_obra_concepto, "cantidad_estimada": "5.00"}],
            },
            headers=_auth_header(self.superintendente),
        )
        self.assertEqual(r5.status_code, 201, r5.text)

        # 6. EXTRAORDINARIA con concepto ORDINARIO -> 400
        r6 = self.client.post(
            "/api/v1/estimaciones/",
            json={
                "id_obra": obra.id_obra,
                "id_tipo_estimacion": t_ext.id_tipo_estimacion,
                "numero_estimacion": 1,
                "periodo_inicio": hoy.isoformat(),
                "periodo_fin": (hoy + timedelta(days=5)).isoformat(),
                "detalles": [{"id_obra_concepto": conc_ord.id_obra_concepto, "cantidad_estimada": "1.00"}],
            },
            headers=_auth_header(self.superintendente),
        )
        self.assertEqual(r6.status_code, 400, r6.text)

        # 7. EXTRAORDINARIA con concepto EXTRAORDINARIO -> 201
        r7 = self.client.post(
            "/api/v1/estimaciones/",
            json={
                "id_obra": obra.id_obra,
                "id_tipo_estimacion": t_ext.id_tipo_estimacion,
                "numero_estimacion": 1,
                "periodo_inicio": hoy.isoformat(),
                "periodo_fin": (hoy + timedelta(days=5)).isoformat(),
                "detalles": [{"id_obra_concepto": id_conc_ext, "cantidad_estimada": "4.00"}],
            },
            headers=_auth_header(self.superintendente),
        )
        self.assertEqual(r7.status_code, 201, r7.text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
