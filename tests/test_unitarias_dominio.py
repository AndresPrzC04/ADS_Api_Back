"""Suite de pruebas unitarias puras de dominio, seguridad, almacenamiento y contratos (PU-01 a PU-12).

Contexto del módulo:
    Valida de forma aislada (sin levantar servidor HTTP ni base de datos) las funciones
    críticas de negocio y utilidades transversales de `ADS_Api_Back`: redondeo y precisión
    decimal, criptografía bcrypt (12 rondas), ciclo de vida y renovación condicionada de JWT,
    bloqueo de archivos ejecutables y tope 25 MB, sanitización anti path-traversal, contrato
    abstracto `FirmaExternaProvider` / `SatHttpClient`, catálogo `ErrorResponse` y cálculo
    financiero de carátulas de estimación.

Ejecución:
    python -m unittest tests/test_unitarias_dominio.py -v
"""

import os
import sys
import unittest
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
from fastapi import HTTPException

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

os.environ.setdefault("DATABASE_URL", "sqlite://")
os.environ.setdefault("SECRET_KEY", "test-secret-key-unitarias-ads-2026-minimo-32-chars")

from app.core.domain_helpers import redondear_2, validar_max_dos_decimales
from app.core.openapi_responses import ErrorResponse, respuestas_error
from app.core.sat_client import FirmaExternaProvider, SatHttpClient, solicitar_firma_externa
from app.core.security import (
    create_access_token,
    decode_access_token,
    get_password_hash,
    refrescar_token_si_corresponde,
    validar_formato_y_tamano_archivo,
    verify_password,
)
from app.core.storage import _sanitizar_subcarpeta
from app.modules.estimaciones.estimacion_service import EstimacionService


class TestPruebasUnitariasDominio(unittest.TestCase):
    """Casos de prueba unitarios puros (PU-01 a PU-12) alineados al Protocolo Formal de Pruebas."""

    def test_pu01_redondeo_financiero_half_up(self) -> None:
        """PU-01: Verifica redondeo a 2 decimales con ROUND_HALF_UP en montos y porcentajes."""
        self.assertEqual(redondear_2(Decimal("1234.565")), Decimal("1234.57"))
        self.assertEqual(redondear_2(Decimal("1234.564")), Decimal("1234.56"))
        self.assertEqual(redondear_2(Decimal("0")), Decimal("0.00"))

    def test_pu02_precision_maxima_dos_decimales(self) -> None:
        """PU-02: Acepta hasta 2 decimales y rechaza 3+ decimales sin redondeo silencioso (RN-SUP-03.5)."""
        self.assertEqual(validar_max_dos_decimales(Decimal("12.50")), Decimal("12.50"))
        self.assertEqual(validar_max_dos_decimales(Decimal("100")), Decimal("100"))
        self.assertIsNone(validar_max_dos_decimales(None))
        with self.assertRaises(ValueError):
            validar_max_dos_decimales(Decimal("12.505"))

    def test_pu03_bcrypt_12_rondas_y_verificacion(self) -> None:
        """PU-03: Verifica hashing bcrypt con factor de costo >= 12 y sal única (RNF-SEG-01)."""
        hash1 = get_password_hash("ClaveSegura2026!")
        hash2 = get_password_hash("ClaveSegura2026!")
        self.assertNotEqual(hash1, hash2)
        self.assertTrue(hash1.startswith("$2b$12$") or hash1.startswith("$2a$12$"))
        self.assertTrue(verify_password("ClaveSegura2026!", hash1))
        self.assertFalse(verify_password("ClaveIncorrecta", hash1))
        self.assertFalse(verify_password("", hash1))

    def test_pu04_jwt_emision_decodificacion_y_expiracion(self) -> None:
        """PU-04: Emite, decodifica y rechaza con HTTP 401 tokens JWT expirados (RNF-SEG-05)."""
        token = create_access_token({"sub": "42", "rol": "RESIDENTE"}, expires_delta=timedelta(minutes=20))
        payload = decode_access_token(token)
        self.assertEqual(payload["sub"], "42")
        self.assertEqual(payload["rol"], "RESIDENTE")

        token_exp = create_access_token({"sub": "42"}, expires_delta=timedelta(seconds=-5))
        with self.assertRaises(HTTPException) as ctx:
            decode_access_token(token_exp)
        self.assertEqual(ctx.exception.status_code, 401)

    def test_pu05_jwt_renovacion_condicionada_por_umbral(self) -> None:
        """PU-05: Renueva JWT solo cuando restan < 10 minutos; omite renovación si aún es fresco."""
        tok_fresco = create_access_token({"sub": "7", "rol": "SUPERVISOR"}, expires_delta=timedelta(minutes=18))
        self.assertIsNone(refrescar_token_si_corresponde(tok_fresco))

        tok_por_vencer = create_access_token({"sub": "7", "rol": "SUPERVISOR"}, expires_delta=timedelta(minutes=4))
        renovado = refrescar_token_si_corresponde(tok_por_vencer)
        self.assertIsNotNone(renovado)
        assert renovado is not None
        self.assertGreater(decode_access_token(renovado)["exp"], decode_access_token(tok_por_vencer)["exp"])

    def test_pu06_validacion_archivos_bloqueo_ejecutables_y_tope_25mb(self) -> None:
        """PU-06: Bloquea ejecutables/scripts (.exe, .js, .ps1) y archivos > 25 MB (RNF-REN-01, RNF-USA-05)."""
        validar_formato_y_tamano_archivo("evidencia_01.jpg", (".jpg", ".png", ".pdf"), tamano_bytes=5 * 1024 * 1024)
        for mal in ("payload.exe", "script.js", "drop.ps1", "shell.bat"):
            with self.assertRaises(HTTPException) as ctx:
                validar_formato_y_tamano_archivo(mal, (".pdf", ".jpg"))
            self.assertEqual(ctx.exception.status_code, 400)

        with self.assertRaises(HTTPException) as ctx_sz:
            validar_formato_y_tamano_archivo("plano.pdf", (".pdf",), tamano_bytes=26 * 1024 * 1024, max_mb=25)
        self.assertEqual(ctx_sz.exception.status_code, 400)

    def test_pu07_sanitizacion_subcarpetas_anti_path_traversal(self) -> None:
        """PU-07: Rechaza secuencias de path traversal (../) y caracteres inválidos en subcarpetas."""
        ruta_ok = _sanitizar_subcarpeta("obra_12/previos")
        self.assertEqual(ruta_ok.as_posix(), "obra_12/previos")

        for invalida in ("../etc/passwd", "obra_1/../../secret", "", "carpeta con espacios"):
            with self.assertRaises(HTTPException) as ctx:
                _sanitizar_subcarpeta(invalida)
            self.assertEqual(ctx.exception.status_code, 400)

    def test_pu08_protocolo_firma_externa_y_sat_client_ok(self) -> None:
        """PU-08: Comprueba cumplimiento de FirmaExternaProvider y respuesta HTTP 200 de SatHttpClient."""
        cliente = SatHttpClient(base_url="http://sat-local:8002")
        self.assertIsInstance(cliente, FirmaExternaProvider)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"valido": True, "sello_digital": "SHA256-SELLO-UNIT-OK"}
        with patch("app.core.sat_client.httpx.post", return_value=mock_resp) as mock_post:
            sello = solicitar_firma_externa(
                rfc="RESI850101ABC",
                cadena_original="NOTA:1|OBRA:1",
                entidad="BITACORA_NOTA",
                id_referencia=1,
                provider=cliente,
            )
            self.assertEqual(sello, "SHA256-SELLO-UNIT-OK")
            mock_post.assert_called_once()

    def test_pu09_sat_client_manejo_errores_http_502(self) -> None:
        """PU-09: Convierte caídas de red o rechazos del SAT en HTTP 502 Bad Gateway (RN-BIT-02.2)."""
        cliente = SatHttpClient(base_url="http://sat-caido:8002")
        with patch("app.core.sat_client.httpx.post", side_effect=httpx.ConnectError("Connection refused")):
            with self.assertRaises(HTTPException) as ctx:
                cliente.solicitar_firma("RESI850101ABC", "CADENA", "ESTIMACION", 5)
            self.assertEqual(ctx.exception.status_code, 502)

        resp_422 = MagicMock()
        resp_422.status_code = 422
        resp_422.json.return_value = {"detail": "RFC inválido"}
        resp_422.text = "RFC inválido"
        with patch("app.core.sat_client.httpx.post", return_value=resp_422):
            with self.assertRaises(HTTPException) as ctx_422:
                cliente.solicitar_firma("MALO", "CADENA", "ESTIMACION", 5)
            self.assertEqual(ctx_422.exception.status_code, 502)

    def test_pu10_calculo_financiero_caratula_estimacion(self) -> None:
        """PU-10: Valida fórmula oficial IVA=(bruto-amort)*16%, SFP=bruto*0.5% y Neto (RN-SUPT-03.7)."""
        bruto, amort, iva, ret_atraso, ret_sfp, neto = EstimacionService._calcular_totales_financieros(
            monto_bruto=Decimal("100000.00"),
            monto_amortizacion=Decimal("10000.00"),
            retencion_atraso=Decimal("1500.00"),
        )
        self.assertEqual(bruto, Decimal("100000.00"))
        self.assertEqual(amort, Decimal("10000.00"))
        self.assertEqual(iva, Decimal("14400.00"))
        self.assertEqual(ret_sfp, Decimal("500.00"))
        self.assertEqual(ret_atraso, Decimal("1500.00"))
        self.assertEqual(neto, Decimal("102400.00"))

    def test_pu11_calculo_financiero_rechaza_amortizacion_o_deducciones_excesivas(self) -> None:
        """PU-11: Rechaza HTTP 400 cuando amortización > bruto o las deducciones producen neto negativo."""
        with self.assertRaises(HTTPException) as ctx_am:
            EstimacionService._calcular_totales_financieros(
                monto_bruto=Decimal("10000.00"),
                monto_amortizacion=Decimal("15000.00"),
                retencion_atraso=Decimal("0.00"),
            )
        self.assertEqual(ctx_am.exception.status_code, 400)

        with self.assertRaises(HTTPException) as ctx_neg:
            EstimacionService._calcular_totales_financieros(
                monto_bruto=Decimal("10000.00"),
                monto_amortizacion=Decimal("9000.00"),
                retencion_atraso=Decimal("5000.00"),
            )
        self.assertEqual(ctx_neg.exception.status_code, 400)

    def test_pu12_catalogo_openapi_error_response(self) -> None:
        """PU-12: Valida construcción de respuestas OpenAPI de error con modelo ErrorResponse."""
        mapa = respuestas_error(400, 401, 409, descripciones={409: "Candado presupuestal"})
        self.assertEqual(set(mapa.keys()), {400, 401, 409})
        self.assertIs(mapa[400]["model"], ErrorResponse)
        self.assertEqual(mapa[409]["description"], "Candado presupuestal")


if __name__ == "__main__":
    unittest.main(verbosity=2)
