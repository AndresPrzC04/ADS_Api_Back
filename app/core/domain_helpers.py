"""Utilidades compartidas de dominio para estatus, redondeo financiero y validaciones transversales.

Contexto del módulo:
    Centraliza reglas reutilizadas por múltiples módulos de negocio (principio DRY) para
    evitar duplicación en consultas a `Cat_Estatus`, redondeo monetario/porcentual, control
    de precisión decimal y validaciones de estado de obra y pruebas de calidad.

Acciones principales:
    - `redondear_2` y `validar_max_dos_decimales`: Control estricto de precisión numérica.
    - `obtener_estatus_por_clave` y `obtener_estatus_id`: Búsqueda segura en `Cat_Estatus`.
    - Validación de obra en ejecución y detección de ensayos de laboratorio rechazados.
"""

from decimal import Decimal, ROUND_HALF_UP
from typing import List, Optional
from fastapi import HTTPException, status
from sqlmodel import Session, select, col

from app.models_base import (
    CatEstatus,
    Obras,
    ObraConceptos,
    CatConceptosMaestro,
    CatTipoEnsayo,
    ControlCalidadPruebas,
)


def redondear_2(valor: Decimal) -> Decimal:
    """Redondea un importe o porcentaje Decimal a 2 decimales con ROUND_HALF_UP."""
    return valor.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def validar_max_dos_decimales(
    valor: Optional[Decimal],
    nombre_campo: str = "porcentaje de avance físico reportado",
) -> Optional[Decimal]:
    """Valida que un valor Decimal no tenga más de 2 decimales significativos."""
    if valor is None:
        return valor
    exp = valor.normalize().as_tuple().exponent
    if isinstance(exp, int) and exp < -2:
        raise ValueError(
            f"El {nombre_campo} permite máximo 2 decimales (ej. 12.50)."
        )
    return valor


def obtener_estatus_por_clave(
    session: Session,
    ambito: str,
    clave: str,
    *,
    obligatorio: bool = True,
    status_code_faltante: int = status.HTTP_500_INTERNAL_SERVER_ERROR,
    detalle_faltante: Optional[str] = None,
) -> Optional[CatEstatus]:
    """Obtiene un registro de Cat_Estatus por ámbito y clave, lanzando HTTPException si es obligatorio y falta."""
    ambito_norm = ambito.strip().upper()
    clave_norm = clave.strip().upper()
    estatus = session.exec(
        select(CatEstatus).where(
            CatEstatus.ambito == ambito_norm,
            CatEstatus.clave == clave_norm,
        )
    ).first()
    if not estatus and obligatorio:
        raise HTTPException(
            status_code=status_code_faltante,
            detail=detalle_faltante
            or f"Estatus ({ambito_norm}: {clave_norm}) no encontrado en Cat_Estatus.",
        )
    return estatus


def obtener_estatus_id(
    session: Session,
    ambito: str,
    clave: str,
    *,
    status_code_faltante: int = status.HTTP_500_INTERNAL_SERVER_ERROR,
    detalle_faltante: Optional[str] = None,
) -> int:
    """Retorna el id_estatus de Cat_Estatus para el ámbito y clave indicados."""
    estatus = obtener_estatus_por_clave(
        session=session,
        ambito=ambito,
        clave=clave,
        obligatorio=True,
        status_code_faltante=status_code_faltante,
        detalle_faltante=detalle_faltante,
    )
    if not estatus or estatus.id_estatus is None:
        raise HTTPException(
            status_code=status_code_faltante,
            detail=detalle_faltante
            or f"Estatus ({ambito}: {clave}) no encontrado en Cat_Estatus.",
        )
    return int(estatus.id_estatus)


def verificar_obra_en_ejecucion(
    session: Session,
    id_obra: int,
    mensaje_error: Optional[str] = None,
) -> Obras:
    """Verifica que la obra exista y se encuentre en estado EN_EJECUCION."""
    obra = session.get(Obras, id_obra)
    if not obra:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Obra no encontrada.",
        )
    est_obra = session.get(CatEstatus, obra.id_estatus)
    if not est_obra or est_obra.clave != "EN_EJECUCION":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=mensaje_error
            or "La obra debe encontrarse en estado EN_EJECUCION para realizar esta operación.",
        )
    return obra


def obtener_advertencias_calidad_obra(session: Session, id_obra: int) -> List[str]:
    """Lista advertencias informativas por ensayos de laboratorio dictaminados como RECHAZADO en la obra."""
    est_rech = obtener_estatus_por_clave(
        session, "CALIDAD", "RECHAZADO", obligatorio=False
    )
    if not est_rech:
        return []
    pruebas = list(
        session.exec(
            select(ControlCalidadPruebas)
            .join(
                ObraConceptos,
                col(ObraConceptos.id_obra_concepto)
                == col(ControlCalidadPruebas.id_obra_concepto),
            )
            .where(
                ObraConceptos.id_obra == id_obra,
                ControlCalidadPruebas.id_estatus_dictamen == est_rech.id_estatus,
            )
            .order_by(col(ControlCalidadPruebas.fecha_muestreo).desc())
        ).all()
    )
    advertencias: List[str] = []
    for prueba in pruebas:
        concepto = session.get(ObraConceptos, prueba.id_obra_concepto)
        maestro = (
            session.get(CatConceptosMaestro, concepto.id_concepto_maestro)
            if concepto
            else None
        )
        ensayo = session.get(CatTipoEnsayo, prueba.id_tipo_ensayo)
        clave_c = maestro.clave_concepto if maestro else f"ID {prueba.id_obra_concepto}"
        nom_ens = ensayo.nombre if ensayo else f"Ensayo ID {prueba.id_tipo_ensayo}"
        advertencias.append(
            f"RF-SUP-04: Prueba #{prueba.id_prueba} ({nom_ens}) en concepto {clave_c} "
            f"dictaminada como RECHAZADO (muestreo {prueba.fecha_muestreo.isoformat()}, valor: {prueba.valor_obtenido})."
        )
    return advertencias
