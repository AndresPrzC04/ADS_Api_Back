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
@router.post("/empresas", response_model=models.ContratistaPublic, status_code=status.HTTP_201_CREATED)
def crear_empresa_contratista(
    empresa_in: models.ContratistaCreate,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    return service.ContratistaService.crear(session, empresa_in)


@router.get("/empresas", response_model=List[models.ContratistaPublic])
def listar_empresas_contratistas(
    skip: int = 0,
    limit: int = 100,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
    return service.ContratistaService.consultar(session, skip=skip, limit=limit)


@router.patch("/empresas/{id_contratista}/desactivar", response_model=models.ContratistaPublic)
def desactivar_empresa_contratista(
    id_contratista: int,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    return service.ContratistaService.desactivar(session, id_contratista)


# --- 2. Obras Públicas (RF-ADM-04) ---
@router.post("/obras", response_model=models.ObraPublic, status_code=status.HTTP_201_CREATED)
def crear_obra_publica(
    request: Request,
    obra_in: models.ObraCreate,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    ip = request.client.host if request.client else "127.0.0.1"
    return service.ObraContratoService.crear_obra(session, obra_in, admin, ip)


@router.get("/obras", response_model=List[models.ObraPublic])
def listar_obras(
    skip: int = 0,
    limit: int = 100,
    q: Optional[str] = Query(default=None),
    estatus: Optional[str] = Query(default=None),
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
    return service.ObraContratoService.listar_obras_segun_rol(
        session, current_user, skip=skip, limit=limit, q=q, estatus=estatus
    )


@router.get("/obras/alertas-internas", response_model=List[models.AlertaInternaPublic])
def obtener_alertas_internas_consolidadas(
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user),
):
    return service.DirectivoFiniquitoService.obtener_alertas_internas(session, current_user)


@router.get("/obras/{id_obra}", response_model=models.ObraPublic)
def obtener_detalle_obra(
    id_obra: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
    verificar_participacion_en_obra(id_obra, session, current_user)
    obra = service.ObraContratoService.obtener_obra(session, id_obra)
    return service.ObraContratoService._enriquecer_obra_public(session, obra)


@router.get("/obras/{id_obra}/actividades-criticas", response_model=List[models.ActividadCriticaItem])
def consultar_actividades_criticas_obra(
    id_obra: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user),
):
    verificar_participacion_en_obra(id_obra, session, current_user)
    return service.DirectivoFiniquitoService.obtener_actividades_criticas(session, id_obra)


@router.get("/obras/{id_obra}/documentos", response_model=List[models.DocumentoObraPublic])
def listar_documentos_obra(
    id_obra: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user),
):
    verificar_participacion_en_obra(id_obra, session, current_user)
    return service.DocumentosObraService.listar_documentos_obra(session, id_obra)


@router.get("/obras/{id_obra}/documentos/descargar")
def descargar_documento_obra(
    id_obra: int,
    request: Request,
    categoria: str = Query(...),
    id_documento: int = Query(..., ge=1),
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user),
):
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
)
def listar_tipos_documento_previo(
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user),
):
    return service.DocumentosObraService.listar_tipos_documento_previo(session)


@router.get(
    "/obras/{id_obra}/documentos-previos",
    response_model=models.ObraDocumentosPreviosRespuesta,
)
def listar_documentos_previos_obra(
    id_obra: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user),
):
    verificar_participacion_en_obra(id_obra, session, current_user)
    return service.DocumentosObraService.listar_documentos_previos_obra(session, id_obra)


@router.post(
    "/obras/{id_obra}/documentos-previos/upload",
    response_model=models.ObraDocumentoPrevioPublic,
    status_code=status.HTTP_201_CREATED,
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
    verificar_participacion_en_obra(id_obra, session, current_user)
    service.ObraContratoService.obtener_obra(session, id_obra)
    service.DocumentosObraService.validar_tipo_documento_previo(session, id_tipo_doc)

    ruta_rel, nombre_orig = guardar_archivo_local(
        file=archivo,
        subcarpeta=f"obra_{id_obra}/previos",
        extensiones_permitidas=EXTENSIONES_EVIDENCIAS,
        max_mb=10,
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


@router.delete("/obras/{id_obra}/documentos-previos/{id_doc_previo}")
def eliminar_documento_previo_obra(
    id_obra: int,
    id_doc_previo: int,
    request: Request,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(roles_contratos_polizas),
):
    verificar_participacion_en_obra(id_obra, session, current_user)
    ip = request.client.host if request.client else "127.0.0.1"
    return service.DocumentosObraService.desactivar_documento_previo(
        session=session,
        id_obra=id_obra,
        id_doc_previo=id_doc_previo,
        usuario=current_user,
        ip_origen=ip,
    )


@router.patch("/obras/{id_obra}", response_model=models.ObraPublic)
def actualizar_obra(
    id_obra: int,
    request: Request,
    obra_in: models.ObraUpdate,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    ip = request.client.host if request.client else "127.0.0.1"
    return service.ObraContratoService.actualizar_obra(session, id_obra, obra_in, admin, ip)


# --- 3. Contratos y Pólizas de Fianza (RF-ADM-04, RF-DIR-03) ---
@router.post("/contratos", response_model=models.ContratoPublic, status_code=status.HTTP_201_CREATED)
def registrar_contrato(
    request: Request,
    contrato_in: models.ContratoCreate,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(roles_contratos_polizas)
):
    verificar_participacion_en_obra(contrato_in.id_obra, session, current_user)
    ip = request.client.host if request.client else "127.0.0.1"
    return service.ObraContratoService.registrar_contrato(session, contrato_in, current_user, ip)


@router.get("/obras/{id_obra}/contratos", response_model=List[models.ContratoPublic])
def consultar_contratos_obra(
    id_obra: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
    verificar_participacion_en_obra(id_obra, session, current_user)
    return list(session.exec(select(Contratos).where(Contratos.id_obra == id_obra)).all())


@router.patch("/contratos/{id_contrato}", response_model=models.ContratoPublic)
def actualizar_contrato_en_configuracion(
    id_contrato: int,
    contrato_in: models.ContratoUpdate,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(roles_contratos_polizas)
):
    contrato = session.get(Contratos, id_contrato)
    if contrato:
        verificar_participacion_en_obra(contrato.id_obra, session, current_user)
    return service.ObraContratoService.actualizar_contrato(session, id_contrato, contrato_in, current_user)


@router.post("/polizas", response_model=models.PolizaPublic, status_code=status.HTTP_201_CREATED)
def registrar_poliza(
    request: Request,
    poliza_in: models.PolizaCreate,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(roles_contratos_polizas)
):
    contrato = session.get(Contratos, poliza_in.id_contrato)
    if contrato:
        verificar_participacion_en_obra(contrato.id_obra, session, current_user)
    ip = request.client.host if request.client else "127.0.0.1"
    return service.ObraContratoService.registrar_poliza(session, poliza_in, current_user, ip)


@router.patch("/polizas/{id_poliza}", response_model=models.PolizaPublic)
def actualizar_poliza_renovada(
    id_poliza: int,
    poliza_in: models.PolizaUpdate,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(roles_contratos_polizas)
):
    poliza = session.get(Polizas, id_poliza)
    if poliza:
        contrato = session.get(Contratos, poliza.id_contrato)
        if contrato:
            verificar_participacion_en_obra(contrato.id_obra, session, current_user)
    return service.ObraContratoService.actualizar_poliza_renovada(session, id_poliza, poliza_in, current_user)


@router.get("/contratos/{id_contrato}/polizas", response_model=List[models.PolizaPublic])
def listar_polizas_contrato(
    id_contrato: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
    contrato = session.get(Contratos, id_contrato)
    if contrato:
        verificar_participacion_en_obra(contrato.id_obra, session, current_user)
    return list(session.exec(select(Polizas).where(Polizas.id_contrato == id_contrato)).all())


@router.post(
    "/contratos/{id_contrato}/anticipos",
    response_model=models.ContratoAnticipoPublic,
    status_code=status.HTTP_201_CREATED
)
def registrar_anticipo_contrato(
    id_contrato: int,
    request: Request,
    anticipo_in: models.ContratoAnticipoCreate,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(roles_contratos_polizas)
):
    contrato = session.get(Contratos, id_contrato)
    if contrato:
        verificar_participacion_en_obra(contrato.id_obra, session, current_user)
    ip = request.client.host if request.client else "127.0.0.1"
    return service.ObraContratoService.registrar_anticipo(
        session, id_contrato, anticipo_in, current_user, ip
    )


@router.get(
    "/contratos/{id_contrato}/anticipos",
    response_model=List[models.ContratoAnticipoPublic]
)
def listar_anticipos_contrato(
    id_contrato: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
    contrato = session.get(Contratos, id_contrato)
    if contrato:
        verificar_participacion_en_obra(contrato.id_obra, session, current_user)
    return service.ObraContratoService.listar_anticipos(session, id_contrato)


# --- 4. Catálogo Maestro General y Conceptos de Obra (JSON, Excel .xlsx, Subtotales y APU) ---
@router.get("/catalogo-maestro", response_model=List[models.ConceptoMaestroPublic])
def listar_catalogo_maestro(
    q: Optional[str] = Query(default=None, description="Búsqueda por clave_concepto o descripción."),
    partida: Optional[str] = Query(default=None, description="Filtro opcional por nombre de partida."),
    skip: int = 0,
    limit: int = 200,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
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
    status_code=status.HTTP_201_CREATED
)
def crear_concepto_catalogo_maestro(
    concepto_in: models.ConceptoMaestroCreate,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(RequerirRoles(["ADMINISTRADOR", "RESIDENTE"]))
):
    return service.CatalogoConceptosService.crear_concepto_maestro(session, concepto_in)


@router.post(
    "/catalogo-maestro/importar-excel",
    response_model=List[models.ConceptoMaestroPublic],
    status_code=status.HTTP_201_CREATED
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
    status_code=status.HTTP_201_CREATED
)
def cargar_catalogo_obra(
    id_obra: int,
    conceptos_in: List[models.ConceptoCatalogoCreate],
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(RequerirRoles(["SUPERINTENDENTE", "ADMINISTRADOR"]))
):
    verificar_participacion_en_obra(id_obra, session, current_user)
    return service.CatalogoConceptosService.cargar_conceptos_ordinarios(
        session, conceptos_in, id_obra_path=id_obra
    )


@router.post(
    "/conceptos/importar-linea-base",
    response_model=List[models.ConceptoCatalogoPublic],
    status_code=status.HTTP_201_CREATED
)
def importar_conceptos_linea_base(
    conceptos_in: List[models.ConceptoCatalogoCreate],
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(RequerirRoles(["SUPERINTENDENTE", "ADMINISTRADOR"]))
):
    if conceptos_in and conceptos_in[0].id_obra is not None:
        verificar_participacion_en_obra(conceptos_in[0].id_obra, session, current_user)
    return service.CatalogoConceptosService.cargar_conceptos_ordinarios(session, conceptos_in)


@router.post(
    "/obras/{id_obra}/catalogo/importar-excel",
    response_model=models.ImportacionExcelObraPublic,
    status_code=status.HTTP_201_CREATED
)
@router.post(
    "/obras/{id_obra}/conceptos/importar-excel",
    response_model=models.ImportacionExcelObraPublic,
    status_code=status.HTTP_201_CREATED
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


@router.get("/obras/{id_obra}/conceptos", response_model=List[models.ConceptoCatalogoPublic])
def listar_conceptos_obra(
    id_obra: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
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
    response_model=models.ResumenPresupuestoObraPublic
)
def obtener_resumen_presupuesto_por_partidas(
    id_obra: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
    verificar_participacion_en_obra(id_obra, session, current_user)
    return service.CatalogoConceptosService.obtener_resumen_por_partidas(session, id_obra)


@router.patch("/conceptos/{id_obra_concepto}", response_model=models.ConceptoCatalogoPublic)
def editar_concepto_antes_de_congelamiento(
    id_obra_concepto: int,
    concepto_in: models.ConceptoCatalogoUpdate,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(RequerirRoles(["SUPERINTENDENTE", "ADMINISTRADOR"]))
):
    conc = session.get(ObraConceptos, id_obra_concepto)
    if conc:
        verificar_participacion_en_obra(conc.id_obra, session, current_user)
    return service.CatalogoConceptosService.editar_concepto_ordinario(session, id_obra_concepto, concepto_in)


@router.post(
    "/conceptos/extraordinarios",
    response_model=models.ConceptoCatalogoPublic,
    status_code=status.HTTP_201_CREATED
)
def inyectar_concepto_extraordinario(
    request: Request,
    inyeccion_in: models.ConceptoExtraordinarioInyeccion,
    session: Session = Depends(get_session),
    residente: Usuarios = Depends(solo_residente)
):
    verificar_participacion_en_obra(inyeccion_in.id_obra, session, residente)
    ip = request.client.host if request.client else "127.0.0.1"
    return service.CatalogoConceptosService.crear_concepto_extraordinario(
        session, inyeccion_in, residente, ip
    )


@router.post(
    "/conceptos/extraordinarios/upload",
    response_model=models.ConceptoCatalogoPublic,
    status_code=status.HTTP_201_CREATED,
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
@router.get("/obras/{id_obra}/avances-fisicos", response_model=List[models.AvanceFisicoPublic])
def consultar_historial_avances_obra(
    id_obra: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
    verificar_participacion_en_obra(id_obra, session, current_user)
    return list(
        session.exec(
            select(AvancesFisicos)
            .where(AvancesFisicos.id_obra == id_obra)
            .order_by(col(AvancesFisicos.id_avance).desc())
        ).all()
    )


@router.get("/directivo/dashboard", response_model=List[models.DashboardObraItem])
def obtener_dashboard_directivo(
    session: Session = Depends(get_session),
    directivo: Usuarios = Depends(solo_directivo_o_admin)
):
    return service.DirectivoFiniquitoService.obtener_dashboard_ejecutivo(session)


@router.get("/directivo/obras/{id_obra}/reporte-financiero", response_model=models.ReporteGerencialFinanciero)
def exportar_reporte_financiero_obra(
    id_obra: int,
    request: Request,
    session: Session = Depends(get_session),
    directivo: Usuarios = Depends(solo_directivo_o_admin)
):
    ip = request.client.host if request.client else "127.0.0.1"
    return service.DirectivoFiniquitoService.exportar_reporte_financiero(session, id_obra, directivo, ip)


@router.get("/directivo/obras/{id_obra}/reporte-financiero/exportar")
def exportar_archivo_reporte_financiero_obra(
    id_obra: int,
    request: Request,
    formato: Literal["xlsx", "pdf"] = Query(default="pdf"),
    session: Session = Depends(get_session),
    directivo: Usuarios = Depends(solo_directivo_o_admin),
):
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


@router.post("/obras/{id_obra}/finiquito", response_model=models.ActaFiniquitoResumen)
def emitir_recepcion_fisica_y_finiquito(
    id_obra: int,
    request: Request,
    solicitud: models.FiniquitoSolicitud,
    session: Session = Depends(get_session),
    residente: Usuarios = Depends(solo_residente)
):
    verificar_participacion_en_obra(id_obra, session, residente)
    ip = request.client.host if request.client else "127.0.0.1"
    return service.DirectivoFiniquitoService.generar_recepcion_y_finiquito(
        session, id_obra, solicitud, residente, ip
    )
