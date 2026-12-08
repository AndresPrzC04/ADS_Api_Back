"""Router FastAPI del módulo de Obras, Contratos, Catálogo, Expediente, Directivo y Finiquito.

Contexto del módulo:
    Expone bajo `/api/v1/obras-contratos` los endpoints para padrón de contratistas, alta y
    consulta filtrada de obras, expediente documental y repositorio previo, contratos/pólizas/
    anticipos, catálogo maestro y por obra (JSON y Excel `.xlsx`), conceptos extraordinarios
    con APU y firma SAT, tablero directivo, reportes PDF/Excel y acta de finiquito.

Documentación OpenAPI:
    Cada operación declara explícitamente sus posibles códigos de fallo HTTP (`400`, `401`,
    `403`, `404`, `409`, `422`, `502`) mediante `respuestas_error`.
"""

from datetime import date
from decimal import Decimal
from typing import List, Literal, Optional
from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile, status
from fastapi.responses import FileResponse, StreamingResponse
from sqlmodel import Session, col, select
from app.core.database import get_session
from app.core.dependencies import (
    RequerirRoles,
    get_current_user,
    solo_admin,
    solo_directivo_o_admin,
    solo_residente,
    roles_contratos_polizas,
    verificar_participacion_en_obra,
)
from app.core.openapi_responses import respuestas_error
from app.core.storage import (
    EXTENSIONES_EVIDENCIAS,
    EXTENSIONES_PDF,
    eliminar_archivo_silencioso,
    guardar_archivo_local,
)
from app.models_base import (
    AvancesFisicos,
    Contratos,
    ObraConceptos,
    Polizas,
    Usuarios,
)
from . import models, service

router = APIRouter(
    prefix="/obras-contratos",
    tags=["02. Obras, Contratos, Catálogo de Conceptos, Dashboard Directivo y Finiquito"]
)


# --- 1. Padrón de Empresas Contratistas (3NF) ---
@router.post(
    "/empresas",
    response_model=models.ContratistaPublic,
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 409, 422),
)
def crear_empresa_contratista(
    empresa_in: models.ContratistaCreate,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    """Registra una nueva empresa contratista en el padrón validando RFC único."""
    return service.ContratistaService.crear(session, empresa_in)


@router.get(
    "/empresas",
    response_model=List[models.ContratistaPublic],
    responses=respuestas_error(401, 403),
)
def listar_empresas_contratistas(
    skip: int = 0,
    limit: int = 100,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
    """Lista las empresas contratistas registradas con soporte de paginación."""
    return service.ContratistaService.consultar(session, skip=skip, limit=limit)


@router.patch(
    "/empresas/{id_contratista}/desactivar",
    response_model=models.ContratistaPublic,
    responses=respuestas_error(401, 403, 404),
)
def desactivar_empresa_contratista(
    id_contratista: int,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    """Aplica baja lógica a una empresa contratista del padrón."""
    return service.ContratistaService.desactivar(session, id_contratista)


# --- 2. Obras Públicas (RF-ADM-04) ---
@router.post(
    "/obras",
    response_model=models.ObraPublic,
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 422),
)
def crear_obra_publica(
    request: Request,
    obra_in: models.ObraCreate,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    """Da de alta una obra pública en estado inicial EN_CONFIGURACION y registra auditoría."""
    ip = request.client.host if request.client else "127.0.0.1"
    return service.ObraContratoService.crear_obra(session, obra_in, admin, ip)


@router.get(
    "/obras",
    response_model=List[models.ObraPublic],
    responses=respuestas_error(401, 403),
)
def listar_obras(
    skip: int = 0,
    limit: int = 100,
    q: Optional[str] = Query(default=None),
    estatus: Optional[str] = Query(default=None),
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
    """Lista obras visibles según el rol autenticado con búsqueda textual (`q`) y filtro por estatus."""
    return service.ObraContratoService.listar_obras_segun_rol(
        session, current_user, skip=skip, limit=limit, q=q, estatus=estatus
    )


@router.get(
    "/obras/alertas-internas",
    response_model=List[models.AlertaInternaPublic],
    responses=respuestas_error(401, 403),
)
def obtener_alertas_internas_consolidadas(
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user),
):
    """Calcula bajo demanda las alertas operativas vigentes (vacantes, plazos, rechazos y calidad)."""
    return service.DirectivoFiniquitoService.obtener_alertas_internas(session, current_user)


@router.get(
    "/obras/{id_obra}",
    response_model=models.ObraPublic,
    responses=respuestas_error(401, 403, 404),
)
def obtener_detalle_obra(
    id_obra: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
    """Devuelve el detalle enriquecido de una obra pública verificando asignación del usuario."""
    verificar_participacion_en_obra(id_obra, session, current_user)
    obra = service.ObraContratoService.obtener_obra(session, id_obra)
    return service.ObraContratoService._enriquecer_obra_public(session, obra)


@router.get(
    "/obras/{id_obra}/actividades-criticas",
    response_model=List[models.ActividadCriticaItem],
    responses=respuestas_error(401, 403, 404),
)
def consultar_actividades_criticas_obra(
    id_obra: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user),
):
    """Identifica conceptos vencidos o en riesgo respecto al programa temporal de la obra."""
    verificar_participacion_en_obra(id_obra, session, current_user)
    return service.DirectivoFiniquitoService.obtener_actividades_criticas(session, id_obra)


@router.get(
    "/obras/{id_obra}/documentos",
    response_model=List[models.DocumentoObraPublic],
    responses=respuestas_error(401, 403, 404),
)
def listar_documentos_obra(
    id_obra: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user),
):
    """Consolida el inventario de documentos descargables asociados al expediente de la obra."""
    verificar_participacion_en_obra(id_obra, session, current_user)
    return service.DocumentosObraService.listar_documentos_obra(session, id_obra)


@router.get(
    "/obras/{id_obra}/documentos/descargar",
    responses=respuestas_error(400, 401, 403, 404, 422),
)
def descargar_documento_obra(
    id_obra: int,
    request: Request,
    categoria: str = Query(...),
    id_documento: int = Query(..., ge=1),
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user),
):
    """Descarga un archivo del expediente documental vía FileResponse y registra el evento en auditoría."""
    verificar_participacion_en_obra(id_obra, session, current_user)
    ip = request.client.host if request.client else "127.0.0.1"
    archivo_path = service.DocumentosObraService.resolver_y_auditar_descarga(
        session=session,
        id_obra=id_obra,
        categoria=categoria,
        id_documento=id_documento,
        usuario=current_user,
        ip_origen=ip,
    )
    return FileResponse(path=archivo_path, filename=archivo_path.name)


# --- 2b. Repositorio de Documentos Previos al Inicio de Obra (Modo Flexible) ---
@router.get(
    "/catalogos/tipos-documento-previo",
    response_model=List[models.TipoDocumentoPrevioPublic],
    responses=respuestas_error(401, 403),
)
def listar_tipos_documento_previo(
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user),
):
    """Lista el catálogo de tipos de documento previo organizados en los 3 bloques normativos."""
    return service.DocumentosObraService.listar_tipos_documento_previo(session)


@router.get(
    "/obras/{id_obra}/documentos-previos",
    response_model=models.ObraDocumentosPreviosRespuesta,
    responses=respuestas_error(401, 403, 404),
)
def listar_documentos_previos_obra(
    id_obra: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user),
):
    """Consulta el checklist y archivos cargados en el repositorio previo al inicio de la obra."""
    verificar_participacion_en_obra(id_obra, session, current_user)
    return service.DocumentosObraService.listar_documentos_previos_obra(session, id_obra)


@router.post(
    "/obras/{id_obra}/documentos-previos/upload",
    response_model=models.ObraDocumentoPrevioPublic,
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 404, 422),
)
def subir_documento_previo_obra(
    id_obra: int,
    request: Request,
    id_tipo_doc: int = Form(...),
    observaciones: Optional[str] = Form(default=None),
    archivo: UploadFile = File(...),
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(roles_contratos_polizas),
):
    """Carga un archivo (<= 25 MB) al repositorio previo al inicio con limpieza compensatoria en error."""
    verificar_participacion_en_obra(id_obra, session, current_user)
    service.ObraContratoService.obtener_obra(session, id_obra)
    service.DocumentosObraService.validar_tipo_documento_previo(session, id_tipo_doc)

    ruta_rel, nombre_orig = guardar_archivo_local(
        file=archivo,
        subcarpeta=f"obra_{id_obra}/previos",
        extensiones_permitidas=EXTENSIONES_EVIDENCIAS,
        max_mb=25,
    )
    ip = request.client.host if request.client else "127.0.0.1"
    try:
        return service.DocumentosObraService.registrar_documento_previo(
            session=session,
            id_obra=id_obra,
            id_tipo_doc=id_tipo_doc,
            nombre_original=nombre_orig,
            ruta_archivo=ruta_rel,
            observaciones=observaciones,
            usuario=current_user,
            ip_origen=ip,
        )
    except Exception:
        eliminar_archivo_silencioso(ruta_rel)
        raise


@router.delete(
    "/obras/{id_obra}/documentos-previos/{id_doc_previo}",
    responses=respuestas_error(401, 403, 404),
)
def eliminar_documento_previo_obra(
    id_obra: int,
    id_doc_previo: int,
    request: Request,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(roles_contratos_polizas),
):
    """Desactiva lógicamente un documento previo cargado en el repositorio de la obra."""
    verificar_participacion_en_obra(id_obra, session, current_user)
    ip = request.client.host if request.client else "127.0.0.1"
    return service.DocumentosObraService.desactivar_documento_previo(
        session=session,
        id_obra=id_obra,
        id_doc_previo=id_doc_previo,
        usuario=current_user,
        ip_origen=ip,
    )


@router.patch(
    "/obras/{id_obra}",
    response_model=models.ObraPublic,
    responses=respuestas_error(400, 401, 403, 404, 422),
)
def actualizar_obra(
    id_obra: int,
    request: Request,
    obra_in: models.ObraUpdate,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    """Modifica los datos de una obra respetando el congelamiento posterior a la Nota #1 de Apertura."""
    ip = request.client.host if request.client else "127.0.0.1"
    return service.ObraContratoService.actualizar_obra(session, id_obra, obra_in, admin, ip)


# --- 3. Contratos y Pólizas de Fianza (RF-ADM-04, RF-DIR-03) ---
@router.post(
    "/contratos",
    response_model=models.ContratoPublic,
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 404, 409, 422),
)
def registrar_contrato(
    request: Request,
    contrato_in: models.ContratoCreate,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(roles_contratos_polizas)
):
    """Registra el contrato principal de una obra (Administrador o Residente asignado) y evalúa activación."""
    verificar_participacion_en_obra(contrato_in.id_obra, session, current_user)
    ip = request.client.host if request.client else "127.0.0.1"
    return service.ObraContratoService.registrar_contrato(session, contrato_in, current_user, ip)


@router.get(
    "/obras/{id_obra}/contratos",
    response_model=List[models.ContratoPublic],
    responses=respuestas_error(401, 403, 404),
)
def consultar_contratos_obra(
    id_obra: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
    """Consulta los contratos registrados para una obra pública."""
    verificar_participacion_en_obra(id_obra, session, current_user)
    return list(session.exec(select(Contratos).where(Contratos.id_obra == id_obra)).all())


@router.patch(
    "/contratos/{id_contrato}",
    response_model=models.ContratoPublic,
    responses=respuestas_error(400, 401, 403, 404, 409, 422),
)
def actualizar_contrato_en_configuracion(
    id_contrato: int,
    contrato_in: models.ContratoUpdate,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(roles_contratos_polizas)
):
    """Actualiza parámetros contractuales mientras la línea base no haya sido congelada por Nota #1."""
    contrato = session.get(Contratos, id_contrato)
    if contrato:
        verificar_participacion_en_obra(contrato.id_obra, session, current_user)
    return service.ObraContratoService.actualizar_contrato(session, id_contrato, contrato_in, current_user)


@router.post(
    "/polizas",
    response_model=models.PolizaPublic,
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 404, 409, 422),
)
def registrar_poliza(
    request: Request,
    poliza_in: models.PolizaCreate,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(roles_contratos_polizas)
):
    """Registra una póliza de fianza vinculada a un contrato y evalúa la activación automática de obra."""
    contrato = session.get(Contratos, poliza_in.id_contrato)
    if contrato:
        verificar_participacion_en_obra(contrato.id_obra, session, current_user)
    ip = request.client.host if request.client else "127.0.0.1"
    return service.ObraContratoService.registrar_poliza(session, poliza_in, current_user, ip)


@router.patch(
    "/polizas/{id_poliza}",
    response_model=models.PolizaPublic,
    responses=respuestas_error(400, 401, 403, 404, 422),
)
def actualizar_poliza_renovada(
    id_poliza: int,
    poliza_in: models.PolizaUpdate,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(roles_contratos_polizas)
):
    """Actualiza vigencia o documento de una póliza renovada."""
    poliza = session.get(Polizas, id_poliza)
    if poliza:
        contrato = session.get(Contratos, poliza.id_contrato)
        if contrato:
            verificar_participacion_en_obra(contrato.id_obra, session, current_user)
    return service.ObraContratoService.actualizar_poliza_renovada(session, id_poliza, poliza_in, current_user)


@router.get(
    "/contratos/{id_contrato}/polizas",
    response_model=List[models.PolizaPublic],
    responses=respuestas_error(401, 403, 404),
)
def listar_polizas_contrato(
    id_contrato: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
    """Lista todas las pólizas de fianza asociadas a un contrato."""
    contrato = session.get(Contratos, id_contrato)
    if contrato:
        verificar_participacion_en_obra(contrato.id_obra, session, current_user)
    return list(session.exec(select(Polizas).where(Polizas.id_contrato == id_contrato)).all())


@router.post(
    "/contratos/{id_contrato}/anticipos",
    response_model=models.ContratoAnticipoPublic,
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 404, 409, 422),
)
def registrar_anticipo_contrato(
    id_contrato: int,
    request: Request,
    anticipo_in: models.ContratoAnticipoCreate,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(roles_contratos_polizas)
):
    """Registra el desglose de anticipo por ejercicio fiscal y porcentaje de amortización del contrato."""
    contrato = session.get(Contratos, id_contrato)
    if contrato:
        verificar_participacion_en_obra(contrato.id_obra, session, current_user)
    ip = request.client.host if request.client else "127.0.0.1"
    return service.ObraContratoService.registrar_anticipo(
        session, id_contrato, anticipo_in, current_user, ip
    )


@router.get(
    "/contratos/{id_contrato}/anticipos",
    response_model=List[models.ContratoAnticipoPublic],
    responses=respuestas_error(401, 403, 404),
)
def listar_anticipos_contrato(
    id_contrato: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
    """Consulta los anticipos por ejercicio fiscal registrados en un contrato."""
    contrato = session.get(Contratos, id_contrato)
    if contrato:
        verificar_participacion_en_obra(contrato.id_obra, session, current_user)
    return service.ObraContratoService.listar_anticipos(session, id_contrato)


# --- 4. Catálogo Maestro General y Conceptos de Obra (JSON, Excel .xlsx, Subtotales y APU) ---
@router.get(
    "/catalogo-maestro",
    response_model=List[models.ConceptoMaestroPublic],
    responses=respuestas_error(401, 403),
)
def listar_catalogo_maestro(
    q: Optional[str] = Query(default=None, description="Búsqueda por clave_concepto o descripción."),
    partida: Optional[str] = Query(default=None, description="Filtro opcional por nombre de partida."),
    skip: int = 0,
    limit: int = 200,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
    """Consulta el catálogo maestro general de conceptos con búsqueda textual y filtro por partida."""
    return service.CatalogoConceptosService.listar_catalogo_maestro(
        session=session,
        q=q,
        partida=partida,
        skip=skip,
        limit=limit,
    )


@router.post(
    "/catalogo-maestro",
    response_model=models.ConceptoMaestroPublic,
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 409, 422),
)
def crear_concepto_catalogo_maestro(
    concepto_in: models.ConceptoMaestroCreate,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(RequerirRoles(["ADMINISTRADOR", "RESIDENTE"]))
):
    """Registra un concepto en el catálogo maestro general normalizando partida y subpartida."""
    return service.CatalogoConceptosService.crear_concepto_maestro(session, concepto_in)


@router.post(
    "/catalogo-maestro/importar-excel",
    response_model=List[models.ConceptoMaestroPublic],
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 422),
)
async def importar_catalogo_maestro_excel(
    archivo: UploadFile = File(...),
    hoja: Optional[str] = Query(
        default=None,
        description="Nombre opcional de la hoja del libro/tabulador Excel."
    ),
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(RequerirRoles(["ADMINISTRADOR", "RESIDENTE"]))
):
    """Importa masivamente conceptos al catálogo maestro desde un archivo Excel (.xlsx)."""
    contenido = await archivo.read()
    nombre = archivo.filename or "catalogo_maestro.xlsx"
    return service.CatalogoConceptosService.importar_catalogo_maestro_desde_excel(
        session=session,
        contenido_archivo=contenido,
        nombre_archivo=nombre,
        nombre_hoja=hoja,
    )


@router.post(
    "/obras/{id_obra}/catalogo",
    response_model=List[models.ConceptoCatalogoPublic],
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 404, 409, 422),
)
def cargar_catalogo_obra(
    id_obra: int,
    conceptos_in: List[models.ConceptoCatalogoCreate],
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(RequerirRoles(["SUPERINTENDENTE", "ADMINISTRADOR"]))
):
    """Carga conceptos ordinarios al catálogo de una obra validando tope contractual y pre-apertura."""
    verificar_participacion_en_obra(id_obra, session, current_user)
    return service.CatalogoConceptosService.cargar_conceptos_ordinarios(
        session, conceptos_in, id_obra_path=id_obra
    )


@router.post(
    "/conceptos/importar-linea-base",
    response_model=List[models.ConceptoCatalogoPublic],
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 404, 409, 422),
)
def importar_conceptos_linea_base(
    conceptos_in: List[models.ConceptoCatalogoCreate],
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(RequerirRoles(["SUPERINTENDENTE", "ADMINISTRADOR"]))
):
    """Carga un lote JSON de conceptos ordinarios de línea base antes de la apertura de bitácora."""
    if conceptos_in and conceptos_in[0].id_obra is not None:
        verificar_participacion_en_obra(conceptos_in[0].id_obra, session, current_user)
    return service.CatalogoConceptosService.cargar_conceptos_ordinarios(session, conceptos_in)


@router.post(
    "/obras/{id_obra}/catalogo/importar-excel",
    response_model=models.ImportacionExcelObraPublic,
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 404, 422),
)
@router.post(
    "/obras/{id_obra}/conceptos/importar-excel",
    response_model=models.ImportacionExcelObraPublic,
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 404, 422),
)
async def importar_conceptos_desde_excel(
    id_obra: int,
    archivo: UploadFile = File(...),
    hoja: Optional[str] = Query(
        default=None,
        description="Nombre de la hoja del presupuesto en el Excel (ej. M0448, M0470, M0690)."
    ),
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(RequerirRoles(["SUPERINTENDENTE", "ADMINISTRADOR"]))
):
    """Importa el catálogo de conceptos de una obra desde Excel (.xlsx) mediante upsert inteligente."""
    verificar_participacion_en_obra(id_obra, session, current_user)
    contenido = await archivo.read()
    nombre = archivo.filename or "catalogo.xlsx"
    return service.CatalogoConceptosService.importar_desde_excel(
        session=session,
        id_obra=id_obra,
        contenido_archivo=contenido,
        nombre_archivo=nombre,
        nombre_hoja=hoja
    )


@router.get(
    "/obras/{id_obra}/conceptos",
    response_model=List[models.ConceptoCatalogoPublic],
    responses=respuestas_error(401, 403, 404),
)
def listar_conceptos_obra(
    id_obra: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
    """Lista todos los conceptos presupuestados de una obra enriquecidos con unidad y partida."""
    verificar_participacion_en_obra(id_obra, session, current_user)
    conceptos = list(
        session.exec(
            select(ObraConceptos)
            .where(ObraConceptos.id_obra == id_obra)
            .order_by(col(ObraConceptos.id_obra_concepto).asc())
        ).all()
    )
    return [service.CatalogoConceptosService.enriquecer_concepto(session, c) for c in conceptos]


@router.get(
    "/obras/{id_obra}/conceptos/resumen-partidas",
    response_model=models.ResumenPresupuestoObraPublic,
    responses=respuestas_error(401, 403, 404),
)
def obtener_resumen_presupuesto_por_partidas(
    id_obra: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
    """Agrupa el presupuesto de conceptos por partida y subpartida devolviendo subtotales y total."""
    verificar_participacion_en_obra(id_obra, session, current_user)
    return service.CatalogoConceptosService.obtener_resumen_por_partidas(session, id_obra)


@router.patch(
    "/conceptos/{id_obra_concepto}",
    response_model=models.ConceptoCatalogoPublic,
    responses=respuestas_error(400, 401, 403, 404, 422),
)
def editar_concepto_antes_de_congelamiento(
    id_obra_concepto: int,
    concepto_in: models.ConceptoCatalogoUpdate,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(RequerirRoles(["SUPERINTENDENTE", "ADMINISTRADOR"]))
):
    """Edita cantidad, precio unitario o fechas programadas de un concepto antes de la Nota #1."""
    conc = session.get(ObraConceptos, id_obra_concepto)
    if conc:
        verificar_participacion_en_obra(conc.id_obra, session, current_user)
    return service.CatalogoConceptosService.editar_concepto_ordinario(session, id_obra_concepto, concepto_in)


@router.delete(
    "/conceptos/{id_obra_concepto}",
    responses=respuestas_error(
        400,
        401,
        403,
        404,
        409,
        descripciones={
            400: "Línea base congelada tras la firma de la Nota #1 de Apertura.",
            403: "Rol no autorizado, falta de asignación a la obra o concepto extraordinario con APU.",
            409: "Conflicto: el concepto ya tiene estimaciones o pruebas de laboratorio vinculadas.",
        },
    ),
)
def eliminar_concepto_antes_de_congelamiento(
    id_obra_concepto: int,
    request: Request,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(RequerirRoles(["SUPERINTENDENTE", "ADMINISTRADOR"])),
):
    """Elimina un concepto ordinario del catálogo de la obra antes de la Nota #1 sin tocar el catálogo maestro."""
    conc = session.get(ObraConceptos, id_obra_concepto)
    if conc:
        verificar_participacion_en_obra(conc.id_obra, session, current_user)
    ip = request.client.host if request.client else "127.0.0.1"
    return service.CatalogoConceptosService.eliminar_concepto_ordinario(
        session, id_obra_concepto, current_user, ip
    )


@router.post(
    "/conceptos/extraordinarios",
    response_model=models.ConceptoCatalogoPublic,
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 404, 409, 422, 502),
)
def inyectar_concepto_extraordinario(
    request: Request,
    inyeccion_in: models.ConceptoExtraordinarioInyeccion,
    session: Session = Depends(get_session),
    residente: Usuarios = Depends(solo_residente)
):
    """Inyecta un concepto extraordinario con referencia de dictamen APU y firma electrónica SAT."""
    verificar_participacion_en_obra(inyeccion_in.id_obra, session, residente)
    ip = request.client.host if request.client else "127.0.0.1"
    return service.CatalogoConceptosService.crear_concepto_extraordinario(
        session, inyeccion_in, residente, ip
    )


@router.post(
    "/conceptos/extraordinarios/upload",
    response_model=models.ConceptoCatalogoPublic,
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 404, 409, 422, 502),
)
def inyectar_concepto_extraordinario_con_archivo(
    request: Request,
    id_obra: int = Form(...),
    id_unidad: int = Form(...),
    clave_concepto: str = Form(...),
    descripcion: str = Form(...),
    cantidad_presupuestada: Decimal = Form(...),
    precio_unitario: Decimal = Form(...),
    correo_confirmacion: str = Form(...),
    password_confirmacion: str = Form(...),
    archivo_dictamen: UploadFile = File(...),
    partida: str = Form(default="EXTRAORDINARIOS"),
    subpartida: str = Form(default="EXTRAORDINARIOS"),
    fecha_inicio_programada: Optional[date] = Form(default=None),
    fecha_fin_programada: Optional[date] = Form(default=None),
    session: Session = Depends(get_session),
    residente: Usuarios = Depends(solo_residente),
):
    """Sube el PDF del dictamen APU (<= 25 MB), sella vía SAT e inyecta el concepto extraordinario."""
    verificar_participacion_en_obra(id_obra, session, residente)
    ip = request.client.host if request.client else "127.0.0.1"
    ruta_pdf, _ = guardar_archivo_local(
        file=archivo_dictamen,
        subcarpeta=f"apu/obra_{id_obra}",
        extensiones_permitidas=EXTENSIONES_PDF,
    )
    try:
        inyeccion_in = models.ConceptoExtraordinarioInyeccion(
            id_obra=id_obra,
            id_unidad=id_unidad,
            partida=partida,
            subpartida=subpartida,
            clave_concepto=clave_concepto,
            descripcion=descripcion,
            cantidad_presupuestada=cantidad_presupuestada,
            precio_unitario=precio_unitario,
            fecha_inicio_programada=fecha_inicio_programada,
            fecha_fin_programada=fecha_fin_programada,
            dictamen_apu_url=ruta_pdf,
            correo_confirmacion=correo_confirmacion,
            password_confirmacion=password_confirmacion,
        )
        return service.CatalogoConceptosService.crear_concepto_extraordinario(
            session, inyeccion_in, residente, ip
        )
    except Exception:
        eliminar_archivo_silencioso(ruta_pdf)
        raise


# --- 5. Historial de Avances Físicos, Dashboard Directivo, Reportes y Finiquito ---
@router.get(
    "/obras/{id_obra}/avances-fisicos",
    response_model=List[models.AvanceFisicoPublic],
    responses=respuestas_error(401, 403, 404),
)
def consultar_historial_avances_obra(
    id_obra: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
    """Consulta el historial cronológico descendente de cortes oficiales en Avances_Fisicos."""
    verificar_participacion_en_obra(id_obra, session, current_user)
    return list(
        session.exec(
            select(AvancesFisicos)
            .where(AvancesFisicos.id_obra == id_obra)
            .order_by(col(AvancesFisicos.id_avance).desc())
        ).all()
    )


@router.get(
    "/directivo/dashboard",
    response_model=List[models.DashboardObraItem],
    responses=respuestas_error(401, 403),
)
def obtener_dashboard_directivo(
    session: Session = Depends(get_session),
    directivo: Usuarios = Depends(solo_directivo_o_admin)
):
    """Calcula el tablero ejecutivo global con avance programado, físico real, autorizado y pagado."""
    return service.DirectivoFiniquitoService.obtener_dashboard_ejecutivo(session)


@router.get(
    "/directivo/obras/{id_obra}/reporte-financiero",
    response_model=models.ReporteGerencialFinanciero,
    responses=respuestas_error(401, 403, 404),
)
def exportar_reporte_financiero_obra(
    id_obra: int,
    request: Request,
    session: Session = Depends(get_session),
    directivo: Usuarios = Depends(solo_directivo_o_admin)
):
    """Genera el resumen financiero gerencial en JSON de una obra y audita la consulta."""
    ip = request.client.host if request.client else "127.0.0.1"
    return service.DirectivoFiniquitoService.exportar_reporte_financiero(session, id_obra, directivo, ip)


@router.get(
    "/directivo/obras/{id_obra}/reporte-financiero/exportar",
    responses=respuestas_error(400, 401, 403, 404, 422),
)
def exportar_archivo_reporte_financiero_obra(
    id_obra: int,
    request: Request,
    formato: Literal["xlsx", "pdf"] = Query(default="pdf"),
    session: Session = Depends(get_session),
    directivo: Usuarios = Depends(solo_directivo_o_admin),
):
    """Exporta en memoria el reporte financiero gerencial en formato PDF o Excel (.xlsx)."""
    ip = request.client.host if request.client else "127.0.0.1"
    buffer, media_type, nombre_archivo = (
        service.DirectivoFiniquitoService.exportar_reporte_financiero_archivo(
            session=session,
            id_obra=id_obra,
            formato=formato,
            usuario=directivo,
            ip_origen=ip,
        )
    )
    return StreamingResponse(
        buffer,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{nombre_archivo}"'
        },
    )


@router.post(
    "/obras/{id_obra}/finiquito",
    response_model=models.ActaFiniquitoResumen,
    responses=respuestas_error(
        400,
        401,
        403,
        404,
        422,
        502,
        descripciones={
            400: "Falta AVISO_TERMINACION firmado con >= 6 fotografías o existen estimaciones pendientes sin liquidar.",
        },
    ),
)
def emitir_recepcion_fisica_y_finiquito(
    id_obra: int,
    request: Request,
    solicitud: models.FiniquitoSolicitud,
    session: Session = Depends(get_session),
    residente: Usuarios = Depends(solo_residente)
):
    """Emite el acta de recepción física y finiquito con firma SAT y cierra la obra y contrato."""
    verificar_participacion_en_obra(id_obra, session, residente)
    ip = request.client.host if request.client else "127.0.0.1"
    return service.DirectivoFiniquitoService.generar_recepcion_y_finiquito(
        session, id_obra, solicitud, residente, ip
    )
