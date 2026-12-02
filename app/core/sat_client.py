import os
from typing import Any
from dotenv import load_dotenv
from fastapi import HTTPException, status
import httpx

load_dotenv()


def _obtener_sat_api_url() -> str:
    return os.getenv("SAT_API_URL", "http://127.0.0.1:8002").rstrip("/")


def solicitar_firma_externa(
    rfc: str,
    cadena_original: str,
    entidad: str,
    id_referencia: int,
) -> str:
    """
    Solicita un sello digital al microservicio externo simulado del SAT.
    Lanza HTTPException(502) si el servicio no responde o rechaza el RFC/solicitud.
    """
    url = f"{_obtener_sat_api_url()}/api/sat/firmar"
    payload: dict[str, Any] = {
        "rfc": rfc,
        "cadena_original": cadena_original,
        "entidad": entidad,
        "id_referencia": id_referencia,
    }

    try:
        response = httpx.post(url, json=payload, timeout=10.0)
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
