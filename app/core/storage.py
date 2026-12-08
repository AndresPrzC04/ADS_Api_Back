"""Gestor seguro de almacenamiento local de archivos y evidencias (`./uploads/`).

Contexto del módulo:
    Administra el guardado, validación de lotes y resolución segura de rutas físicas en el
    servidor local, aplicando límites de 25 MB por archivo, 6 archivos y 150 MB por lote,
    nombres aleatorios UUID, bloqueo de ejecutables y prevención de path traversal.

Acciones principales:
    - `guardar_archivo_local` y `guardar_lote_archivos_local`: Validación y escritura segura.
    - `resolver_ruta_archivo_segura`: Verificación de pertenencia al directorio `UPLOADS_DIR`.
    - `eliminar_archivo_silencioso`: Limpieza compensatoria ante fallos transaccionales.
"""

import os
import re
import uuid
from pathlib import Path
from typing import Iterable, List, Set, Tuple
from dotenv import load_dotenv
from fastapi import HTTPException, UploadFile, status
from app.core.security import EXTENSIONES_PROHIBIDAS

load_dotenv()

UPLOADS_DIR_DEFAULT = "./uploads"
MAX_ARCHIVOS_POR_SOLICITUD = 6
MAX_MB_POR_LOTE = 150
MAX_MB_POR_ARCHIVO_DEFAULT = 25

EXTENSIONES_EVIDENCIAS: Set[str] = {".pdf", ".jpg", ".jpeg", ".png"}
EXTENSIONES_PDF: Set[str] = {".pdf"}
EXTENSIONES_XML: Set[str] = {".xml"}
EXTENSIONES_CATALOGO: Set[str] = {".xlsx"}

_PATRON_SEGMENTO_SEGURO = re.compile(r"^[A-Za-z0-9_-]+$")


def obtener_uploads_dir() -> Path:
    """Retorna el directorio base resuelto configurado por UPLOADS_DIR (por defecto ./uploads)."""
    ruta_env = os.getenv("UPLOADS_DIR", UPLOADS_DIR_DEFAULT).strip() or UPLOADS_DIR_DEFAULT
    return Path(ruta_env).resolve()


def _sanitizar_subcarpeta(subcarpeta: str) -> Path:
    crudo = subcarpeta.replace("\\", "/").strip("/")
    if not crudo:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Subcarpeta de almacenamiento inválida.",
        )
    segmentos = crudo.split("/")
    for seg in segmentos:
        if not seg or seg in {".", ".."} or not _PATRON_SEGMENTO_SEGURO.match(seg):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Subcarpeta de almacenamiento contiene caracteres o segmentos no permitidos.",
            )
    return Path(*segmentos)


def _normalizar_extensiones(extensiones: Iterable[str]) -> Set[str]:
    resultado: Set[str] = set()
    for ext in extensiones:
        limpia = ext.strip().lower()
        if not limpia:
            continue
        if not limpia.startswith("."):
            limpia = f".{limpia}"
        resultado.add(limpia)
    return resultado


def eliminar_archivo_silencioso(ruta_relativa: str) -> None:
    """Elimina un archivo recién guardado si ocurre un error posterior en la transacción."""
    try:
        archivo = resolver_archivo_local(ruta_relativa)
        if archivo.is_file():
            archivo.unlink()
    except Exception:
        pass


def guardar_archivo_local(
    file: UploadFile,
    subcarpeta: str,
    extensiones_permitidas: Set[str],
    max_mb: int = MAX_MB_POR_ARCHIVO_DEFAULT,
) -> Tuple[str, str]:
    """
    RNF-REN-01 / RNF-USA-05: Valida extensión y tamaño real de un UploadFile,
    lo almacena con nombre seguro (uuid4 + extensión limpia) bajo UPLOADS_DIR/{subcarpeta}/
    previniendo path traversal, y retorna (ruta_relativa_posix, nombre_original).
    """
    nombre_original = Path(file.filename or "").name.strip()
    if not nombre_original:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El archivo enviado no contiene un nombre de archivo válido.",
        )

    _, ext_raw = os.path.splitext(nombre_original)
    ext = ext_raw.lower()

    if not ext or ext in EXTENSIONES_PROHIBIDAS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Archivo '{nombre_original}' rechazado por seguridad. "
                f"La extensión '{ext or '(sin extensión)'}' está prohibida."
            ),
        )

    permitidas = _normalizar_extensiones(extensiones_permitidas)
    if ext not in permitidas:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Formato '{ext}' no permitido para '{nombre_original}'. "
                f"Formatos aceptados: {sorted(permitidas)}"
            ),
        )

    subpath = _sanitizar_subcarpeta(subcarpeta)
    max_bytes = max_mb * 1024 * 1024

    file.file.seek(0)
    contenido = file.file.read(max_bytes + 1)
    if not contenido:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"El archivo '{nombre_original}' está vacío.",
        )
    if len(contenido) > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"El archivo '{nombre_original}' excede el límite permitido de {max_mb} MB.",
        )

    base_dir = obtener_uploads_dir()
    destino_dir = (base_dir / subpath).resolve()
    if destino_dir != base_dir and base_dir not in destino_dir.parents:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Ruta de almacenamiento fuera del directorio autorizado.",
        )
    destino_dir.mkdir(parents=True, exist_ok=True)

    nombre_seguro = f"{uuid.uuid4().hex}{ext}"
    destino_archivo = (destino_dir / nombre_seguro).resolve()
    if base_dir not in destino_archivo.parents:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Nombre de archivo resultante fuera del directorio autorizado.",
        )

    destino_archivo.write_bytes(contenido)
    ruta_relativa = destino_archivo.relative_to(base_dir).as_posix()
    return ruta_relativa, nombre_original


def guardar_lote_archivos_locales(
    files: List[UploadFile],
    subcarpeta: str,
    extensiones_permitidas: Set[str],
    max_archivos: int = MAX_ARCHIVOS_POR_SOLICITUD,
    max_mb_archivo: int = MAX_MB_POR_ARCHIVO_DEFAULT,
    max_mb_lote: int = MAX_MB_POR_LOTE,
) -> List[Tuple[str, str]]:
    """
    Valida y guarda un lote de archivos (hasta 6 archivos por solicitud, máximo 60 MB en conjunto).
    Si algún archivo del lote falla, elimina los archivos ya escritos de esa solicitud.
    """
    if not files:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Debe adjuntar al menos un archivo.",
        )
    if len(files) > max_archivos:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Se permite un máximo de {max_archivos} archivos por solicitud.",
        )

    max_bytes_lote = max_mb_lote * 1024 * 1024
    acumulado_bytes = 0
    guardados: List[Tuple[str, str]] = []

    try:
        for f in files:
            ruta_rel, nombre_orig = guardar_archivo_local(
                file=f,
                subcarpeta=subcarpeta,
                extensiones_permitidas=extensiones_permitidas,
                max_mb=max_mb_archivo,
            )
            tamano = resolver_archivo_local(ruta_rel).stat().st_size
            acumulado_bytes += tamano
            guardados.append((ruta_rel, nombre_orig))
            if acumulado_bytes > max_bytes_lote:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"El lote de archivos excede el límite máximo total de {max_mb_lote} MB.",
                )
    except Exception:
        for ruta_prev, _ in guardados:
            eliminar_archivo_silencioso(ruta_prev)
        raise

    return guardados


def resolver_archivo_local(ruta_relativa: str) -> Path:
    """
    Resuelve una ruta relativa dentro de UPLOADS_DIR validando que no exista path traversal.
    Lanza HTTP 400 si se intenta salir de UPLOADS_DIR y HTTP 404 si el archivo no existe.
    """
    if not ruta_relativa or "\x00" in ruta_relativa:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Documento no encontrado en almacenamiento local.",
        )

    limpia = ruta_relativa.replace("\\", "/").strip()
    if limpia.startswith("/") or re.match(r"^[A-Za-z]:", limpia):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Ruta de archivo inválida (se requieren rutas relativas).",
        )
    if limpia.startswith("./"):
        limpia = limpia[2:]
    if limpia.startswith("uploads/"):
        limpia = limpia[len("uploads/"):]

    base_dir = obtener_uploads_dir()
    candidato = (base_dir / limpia).resolve()

    if candidato == base_dir or base_dir not in candidato.parents:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Acceso denegado: ruta de archivo fuera del directorio permitido.",
        )

    if not candidato.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="El archivo físico solicitado no existe en el servidor.",
        )

    return candidato
