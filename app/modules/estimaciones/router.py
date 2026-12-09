"""Router FastAPI del módulo de Estimaciones, Revisión Técnica, CFDI y Pagos.

Contexto del módulo:
    Expone bajo `/api/v1/estimaciones` el ciclo financiero completo: creación y subsanación
    de borradores por el Superintendente, carátula calculada y exportación Excel (`.xlsx`)
    desde backend, envío a revisión, dictamen del Supervisor con candado presupuestal
    `HTTP 409` y firma SAT, alertas de plazo de 15 días, autorización de pago del Residente,
    carga de comprobantes CFDI (`.pdf` + `.xml`) y registro manual de pago liquidado.

Documentación OpenAPI:
    Cada ruta declara explícitamente sus posibles códigos de error HTTP (`400`, `401`,
    `403`, `404`, `409`, `422`, `502`) mediante `respuestas_error`.
"""

from decimal import Decimal
from typing import List, Optional
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlmodel import Session, select
from app.core.database import get_session
from app.core.dependencies import (
    RequerirRoles,
    get_current_user,
    solo_residente,
    solo_superintendente,
    solo_supervisor,
    verificar_participacion_en_obra,
)
from app.core.openapi_responses import respuestas_error
from app.core.storage import (
    EXTENSIONES_PDF,
    EXTENSIONES_XML,
    eliminar_archivo_silencioso,
    guardar_archivo_local,
)
from app.models_base import FacturacionEstimacion, Usuarios
from . import models, service

# Las rutas se agrupan bajo el prefijo /estimaciones y aparecen juntas en Swagger.
router = APIRouter(
    prefix="/estimaciones",
    tags=["03. Estimaciones, Revisión Técnica, CFDI y Pagos"]
)


# --- 1. Estimaciones (RF-SUPT-03, RF-SUPT-07) ---
@router.post(
    "/",
    response_model=models.EstimacionPublic,
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 404, 409, 422),
)
def crear_borrador_estimacion(
    request: Request,
    estimacion_in: models.EstimacionCreate,
    session: Session = Depends(get_session),
    superintendente: Usuarios = Depends(solo_superintendente)
):
    """Crea una estimación en estado BORRADOR validando periodos sin traslape y saldos por concepto."""
    verificar_participacion_en_obra(estimacion_in.id_obra, session, superintendente)
    ip = request.client.host if request.client else "127.0.0.1"
    return service.EstimacionService.crear_borrador(session, estimacion_in, superintendente, ip)


@router.patch(
    "/{id_estimacion}/corregir",
    response_model=models.EstimacionPublic,
    responses=respuestas_error(400, 401, 403, 404, 409, 422),
)
def corregir_estimacion_borrador_o_rechazada(
    id_estimacion: int,
    est_in: models.EstimacionUpdate,
    session: Session = Depends(get_session),
    superintendente: Usuarios = Depends(solo_superintendente)
):
    """Edita conceptos, fechas, amortización o retención en una estimación BORRADOR o RECHAZADA."""
    est = service.EstimacionService.obtener_por_id(session, id_estimacion)
    verificar_participacion_en_obra(est.id_obra, session, superintendente)
    return service.EstimacionService.corregir_borrador_o_rechazada(session, id_estimacion, est_in)


@router.get(
    "/obra/{id_obra}",
    response_model=List[models.EstimacionPublic],
    responses=respuestas_error(401, 403, 404),
)
def consultar_estimaciones_obra(
    id_obra: int,
    id_tipo_estimacion: Optional[int] = Query(
        default=None,
        description="Filtro opcional por tipo de estimación (ORDINARIA, CANTIDADES_ADICIONALES, EXTRAORDINARIA)."
    ),
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
    """Lista las estimaciones de una obra filtrables por tipo, incluyendo motivo de rechazo cuando aplica."""
    verificar_participacion_en_obra(id_obra, session, current_user)
    return service.EstimacionService.consultar_por_obra(
        session, id_obra, id_tipo_estimacion=id_tipo_estimacion
    )


@router.get(
    "/{id_estimacion}/caratula",
    response_model=models.EstimacionCaratulaPublic,
    responses=respuestas_error(401, 403, 404),
)
def obtener_caratula_estimacion(
    id_estimacion: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
    """Calcula y devuelve la carátula financiera completa de una estimación con acumulado por concepto."""
    est = service.EstimacionService.obtener_por_id(session, id_estimacion)
    verificar_participacion_en_obra(est.id_obra, session, current_user)
    return service.EstimacionService.obtener_caratula(session, id_estimacion)


@router.get(
    "/{id_estimacion}/exportar-excel",
    responses=respuestas_error(401, 403, 404),
)
def exportar_excel_estimacion(
    id_estimacion: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
    """Genera y descarga el libro Excel (.xlsx) oficial de la estimación desde el servidor."""
    est = service.EstimacionService.obtener_por_id(session, id_estimacion)
    verificar_participacion_en_obra(est.id_obra, session, current_user)
    buffer, nombre_archivo = service.EstimacionService.exportar_excel_estimacion(
        session, id_estimacion
    )
    return StreamingResponse(
        buffer,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{nombre_archivo}"'},
    )


@router.get(
    "/{id_estimacion}",
    response_model=models.EstimacionPublicDetalle,
    responses=respuestas_error(401, 403, 404),
)
def obtener_detalle_estimacion(
    id_estimacion: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
    """Devuelve la estimación junto con el desglose de cantidades por concepto."""
    est = service.EstimacionService.obtener_por_id(session, id_estimacion)
    verificar_participacion_en_obra(est.id_obra, session, current_user)
    return service.EstimacionService.obtener_detalle_public(session, id_estimacion)


@router.delete(
    "/{id_estimacion}/borrador",
    responses=respuestas_error(400, 401, 403, 404),
)
def eliminar_borrador_estimacion(
    id_estimacion: int,
    session: Session = Depends(get_session),
    superintendente: Usuarios = Depends(solo_superintendente)
):
    """Elimina una estimación únicamente si permanece en estado BORRADOR sin envíos previos."""
    est = service.EstimacionService.obtener_por_id(session, id_estimacion)
    verificar_participacion_en_obra(est.id_obra, session, superintendente)
    return service.EstimacionService.eliminar_borrador(session, id_estimacion)


@router.patch(
    "/{id_estimacion}/enviar-revision",
    response_model=models.EstimacionPublic,
    responses=respuestas_error(
        400,
        401,
        403,
        404,
        409,
        descripciones={
            400: "Falta reporte diario FIRMADO en el periodo o estatus inválido para envío.",
            409: "Conflicto: el avance financiero acumulado excede el avance físico real registrado.",
        },
    ),
)
def enviar_estimacion_a_revision(
    id_estimacion: int,
    request: Request,
    session: Session = Depends(get_session),
    superintendente: Usuarios = Depends(solo_superintendente)
):
    """Transita la estimación a EN_REVISION validando reporte diario firmado y candado físico >= financiero."""
    est = service.EstimacionService.obtener_por_id(session, id_estimacion)
    verificar_participacion_en_obra(est.id_obra, session, superintendente)
    ip = request.client.host if request.client else "127.0.0.1"
    return service.EstimacionService.enviar_a_revision(session, id_estimacion, superintendente, ip)


# --- 2. Revisión Técnica del Supervisor y Plazos de 15 Días (RF-SUP-02, RF-SUP-06) ---
@router.post(
    "/{id_estimacion}/dictaminar",
    response_model=models.RevisionEstimacionPublic,
    responses=respuestas_error(
        400,
        401,
        403,
        404,
        409,
        422,
        502,
        descripciones={
            409: "Violación del candado presupuestal (Avance Financiero Autorizado > Avance Físico Real).",
            502: "Servicio externo de firma electrónica (SAT) no disponible o rechazó el sellado.",
        },
    ),
)
def dictaminar_estimacion_supervisor(
    id_estimacion: int,
    request: Request,
    dictamen_in: models.DictamenRevisionInput,
    session: Session = Depends(get_session),
    supervisor: Usuarios = Depends(solo_supervisor)
):
    """Emite el dictamen APROBADA o RECHAZADA con firma SAT verificando candado presupuestal HTTP 409."""
    est = service.EstimacionService.obtener_por_id(session, id_estimacion)
    verificar_participacion_en_obra(est.id_obra, session, supervisor)
    ip = request.client.host if request.client else "127.0.0.1"
    return service.RevisionEstimacionService.dictaminar_estimacion(
        session, id_estimacion, dictamen_in, supervisor, ip
    )


@router.get(
    "/{id_estimacion}/revisiones",
    response_model=List[models.RevisionEstimacionPublic],
    responses=respuestas_error(401, 403, 404),
)
def consultar_historial_revisiones_estimacion(
    id_estimacion: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
    """Consulta el historial inmutable de dictámenes y subsanaciones de una estimación."""
    est = service.EstimacionService.obtener_por_id(session, id_estimacion)
    verificar_participacion_en_obra(est.id_obra, session, current_user)
    return service.RevisionEstimacionService.consultar_por_estimacion(session, id_estimacion)


@router.get(
    "/obra/{id_obra}/alertas-plazo-15-dias",
    response_model=List[models.AlertaPlazoRevisionPublic],
    responses=respuestas_error(401, 403, 404),
)
def consultar_alertas_plazo_revision(
    id_obra: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(RequerirRoles(["SUPERVISOR", "RESIDENTE", "DIRECTIVO", "ADMINISTRADOR"]))
):
    """Calcula las alertas de revisión por plazo normativo (días 10-14 Amarilla, 15+ Roja)."""
    verificar_participacion_en_obra(id_obra, session, current_user)
    return service.RevisionEstimacionService.consultar_alertas_plazo_15_dias(session, id_obra)


# --- 3. Autorización de Pago del Residente, CFDI y Liquidación (RF-RES-03, RF-SUPT-06) ---
@router.patch(
    "/{id_estimacion}/autorizar-pago",
    response_model=models.EstimacionPublic,
    responses=respuestas_error(
        400,
        401,
        403,
        404,
        409,
        422,
        502,
        descripciones={
            409: "Violación del candado presupuestal Físico >= Financiero al autorizar pago.",
            502: "Servicio externo de firma electrónica (SAT) no disponible o rechazó el sellado.",
        },
    ),
)
def autorizar_pago_estimacion(
    id_estimacion: int,
    request: Request,
    aut_in: models.AutorizacionPagoInput,
    session: Session = Depends(get_session),
    residente: Usuarios = Depends(solo_residente)
):
    """Autoriza para pago una estimación APROBADA mediante firma SAT, habilitando carga de CFDI."""
    est = service.EstimacionService.obtener_por_id(session, id_estimacion)
    verificar_participacion_en_obra(est.id_obra, session, residente)
    ip = request.client.host if request.client else "127.0.0.1"
    return service.RevisionEstimacionService.autorizar_pago_residente(
        session, id_estimacion, aut_in, residente, ip
    )


@router.post(
    "/facturacion",
    response_model=models.FacturacionEstimacionPublic,
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 404, 409, 422),
)
def adjuntar_factura_cfdi(
    factura_in: models.FacturacionEstimacionCreate,
    session: Session = Depends(get_session),
    superintendente: Usuarios = Depends(solo_superintendente)
):
    """Registra los metadatos del CFDI validando UUID único y cuadre exacto contra el monto autorizado."""
    est = service.EstimacionService.obtener_por_id(session, factura_in.id_estimacion)
    verificar_participacion_en_obra(est.id_obra, session, superintendente)
    return service.FacturacionPagoService.adjuntar_cfdi(session, factura_in)


@router.post(
    "/facturacion/upload",
    response_model=models.FacturacionEstimacionPublic,
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 404, 409, 422),
)
def subir_factura_cfdi(
    id_estimacion: int = Form(...),
    folio_fiscal_uuid: str = Form(...),
    monto_factura: Decimal = Form(...),
    archivo_pdf: UploadFile = File(...),
    archivo_xml: UploadFile = File(...),
    session: Session = Depends(get_session),
    superintendente: Usuarios = Depends(solo_superintendente),
):
    """Carga los archivos físicos PDF y XML del CFDI (<= 25 MB c/u) y valida cuadre exacto y UUID único."""
    est = service.EstimacionService.obtener_por_id(session, id_estimacion)
    verificar_participacion_en_obra(est.id_obra, session, superintendente)
    if monto_factura <= Decimal("0.00"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El monto de la factura debe ser mayor a cero.",
        )

    # Separar los archivos fiscales por obra después de comprobar la participación del usuario.
    subcarpeta = f"cfdi/obra_{est.id_obra}"
    ruta_pdf, _ = guardar_archivo_local(
        file=archivo_pdf,
        subcarpeta=subcarpeta,
        extensiones_permitidas=EXTENSIONES_PDF,
    )
    ruta_xml = ""
    try:
        ruta_xml, _ = guardar_archivo_local(
            file=archivo_xml,
            subcarpeta=subcarpeta,
            extensiones_permitidas=EXTENSIONES_XML,
        )
        factura_in = models.FacturacionEstimacionCreate(
            id_estimacion=id_estimacion,
            folio_fiscal=folio_fiscal_uuid.strip(),
            monto_factura=monto_factura,
            ruta_pdf=ruta_pdf,
            ruta_xml=ruta_xml,
        )
        return service.FacturacionPagoService.adjuntar_cfdi(session, factura_in)
    # Si falla la carga XML o el registro del CFDI, eliminar los archivos guardados antes de propagar el error.
    except Exception:
        eliminar_archivo_silencioso(ruta_pdf)
        if ruta_xml:
            eliminar_archivo_silencioso(ruta_xml)
        raise


@router.get(
    "/{id_estimacion}/facturacion",
    response_model=models.FacturacionEstimacionPublic,
    responses=respuestas_error(401, 403, 404),
)
def consultar_factura_estimacion(
    id_estimacion: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
    """Consulta el comprobante fiscal CFDI vinculado a una estimación."""
    est = service.EstimacionService.obtener_por_id(session, id_estimacion)
    verificar_participacion_en_obra(est.id_obra, session, current_user)
    factura = session.exec(
        select(FacturacionEstimacion).where(FacturacionEstimacion.id_estimacion == id_estimacion)
    ).first()
    if not factura:
        raise HTTPException(status_code=404, detail="No se encontró comprobante fiscal CFDI para esta estimación.")
    return factura


@router.post(
    "/pagos",
    response_model=models.EstimacionPagadaPublic,
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 404, 409, 422),
)
def registrar_pago_liquidado(
    request: Request,
    pago_in: models.EstimacionPagadaCreate,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(RequerirRoles(["RESIDENTE", "ADMINISTRADOR"]))
):
    """Registra el pago manual único por el monto exacto autorizado (requiere CFDI) y cambia a LIQUIDADA."""
    est = service.EstimacionService.obtener_por_id(session, pago_in.id_estimacion)
    verificar_participacion_en_obra(est.id_obra, session, current_user)
    ip = request.client.host if request.client else "127.0.0.1"
    return service.FacturacionPagoService.registrar_liquidacion_pago(
        session, pago_in, current_user, ip
    )
