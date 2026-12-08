"""Cliente y contrato abstracto de integración con el servicio externo de firma electrónica (SAT).

Contexto del módulo:
    Desacopla la lógica de negocio del proveedor HTTP de sellado digital siguiendo los
    principios OCP y DIP (Inversión de Dependencias), permitiendo intercambiar el simulador
    local (`sat_mock_api`) por un proveedor real de e.firma sin modificar los servicios.

Clases y funciones contenidas:
    - `FirmaExternaProvider` (`Protocol`): Interfaz abstracta que define el contrato de
      sellado digital (`solicitar_firma`).
    - `SatHttpClient`: Implementación concreta vía `httpx` contra `POST /api/sat/firmar`.
    - `solicitar_firma_externa`: Fachada que delega en el proveedor por defecto o inyectado.
"""

import os
from typing import Any, Optional, Protocol, runtime_checkable
from dotenv import load_dotenv
from fastapi import HTTPException, status
import httpx

load_dotenv()


def _obtener_sat_api_url() -> str:
    """Obtiene la URL base del microservicio externo de firma electrónica (SAT)."""
    return os.getenv("SAT_API_URL", "http://127.0.0.1:8002").rstrip("/")


@runtime_checkable
class FirmaExternaProvider(Protocol):
    """Contrato abstracto (DIP/OCP) para proveedores externos de firma electrónica.

    Cualquier implementación concreta debe exponer `solicitar_firma` recibiendo el RFC del
    firmante, la cadena original y la referencia de la entidad, devolviendo el sello digital
    SHA-256 o lanzando `HTTPException(502)` ante fallos de disponibilidad o rechazo.
    """

    def solicitar_firma(
        self,
        rfc: str,
        cadena_original: str,
        entidad: str,
        id_referencia: int,
    ) -> str:
        """Método abstracto: solicita y retorna un sello digital válido para la cadena original.

        Args:
            rfc: RFC válido (12 o 13 caracteres) del usuario firmante.
            cadena_original: Cadena canónica que representa el contenido inmutable a sellar.
            entidad: Nombre de la entidad firmada (ej. `BITACORA_NOTA`, `ESTIMACION`, `FINIQUITO`).
            id_referencia: Identificador numérico del registro firmado.

        Returns:
            Cadena hexadecimal correspondiente al sello digital emitido por el proveedor.
        """
        ...


class SatHttpClient:
    """Implementación HTTP de FirmaExternaProvider contra el microservicio externo SAT_API_URL."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        timeout: float = 10.0,
    ) -> None:
        self._base_url = base_url.rstrip("/") if base_url else None
        self._timeout = timeout

    def _resolver_url(self) -> str:
        base = self._base_url if self._base_url is not None else _obtener_sat_api_url()
        return f"{base}/api/sat/firmar"

    def solicitar_firma(
        self,
        rfc: str,
        cadena_original: str,
        entidad: str,
        id_referencia: int,
    ) -> str:
        """Envía la solicitud de sellado al endpoint HTTP del servicio externo SAT."""
        url = self._resolver_url()
        payload: dict[str, Any] = {
            "rfc": rfc,
            "cadena_original": cadena_original,
            "entidad": entidad,
            "id_referencia": id_referencia,
        }

        try:
            response = httpx.post(url, json=payload, timeout=self._timeout)
        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Servicio externo de firma electrónica (SAT) no disponible: {exc}",
            ) from exc

        if response.status_code != status.HTTP_200_OK:
            detalle = response.text
            try:
                body_err = response.json()
                if isinstance(body_err, dict) and "detail" in body_err:
                    detalle = str(body_err["detail"])
            except ValueError:
                pass
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=(
                    f"El servicio externo de firma electrónica (SAT) rechazó la solicitud "
                    f"(HTTP {response.status_code}): {detalle}"
                ),
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Respuesta no válida del servicio externo de firma electrónica (SAT).",
            ) from exc

        sello = data.get("sello_digital") if isinstance(data, dict) else None
        valido = data.get("valido") if isinstance(data, dict) else False
        if not valido or not isinstance(sello, str) or not sello.strip():
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="El servicio externo de firma electrónica (SAT) no devolvió un sello digital válido.",
            )

        return sello


_default_provider: FirmaExternaProvider = SatHttpClient()


def solicitar_firma_externa(
    rfc: str,
    cadena_original: str,
    entidad: str,
    id_referencia: int,
    provider: Optional[FirmaExternaProvider] = None,
) -> str:
    """Fachada compatible hacia atrás para solicitar un sello digital al proveedor externo."""
    cliente = provider or _default_provider
    return cliente.solicitar_firma(
        rfc=rfc,
        cadena_original=cadena_original,
        entidad=entidad,
        id_referencia=id_referencia,
    )
