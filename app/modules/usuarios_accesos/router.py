"""Router FastAPI del módulo de Usuarios, Accesos, Catálogos Maestros y Auditoría.

Contexto del módulo:
    Expone bajo `/api/v1/usuarios-accesos` los endpoints de autenticación OAuth2/JWT,
    perfil del usuario, administración del diccionario de correos autorizados, CRUD y
    suspensión lógica de usuarios, asignaciones/relevos operativos, mantenimiento de
    catálogos institucionales y consulta paginada de auditoría.

Documentación OpenAPI:
    Cada ruta declara explícitamente sus posibles códigos de fallo HTTP (`400`, `401`,
    `403`, `404`, `409`, `422`) mediante `respuestas_error` para Swagger UI y ReDoc.
"""

from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlmodel import Session, col, select
from app.core.database import get_session
from app.core.dependencies import (
    get_current_user,
    solo_admin,
    solo_directivo_o_admin,
    verificar_participacion_en_obra,
)
from app.core.openapi_responses import respuestas_error
from app.core.security import create_access_token, verify_password
from app.models_base import (
    CatEstatus,
    CatTipoConcepto,
    CatTipoEnsayo,
    CatTipoEstimacion,
    CatTipoNotaBitacora,
    CatTipoPoliza,
    CatUnidadesMedida,
    RolUsuario,
    Usuarios,
)
from . import models, service

router = APIRouter(
    prefix="/usuarios-accesos",
    tags=["01. Administración: Usuarios, Diccionario de Correos, Asignaciones, Catálogos y Auditoría"]
)

# =====================================================================================
# --- 1. Autenticación OAuth2 / JWT (RNF-SEG-05: 20 minutos) ---
# Emisión del token de acceso y consulta del perfil propio. La vigencia del JWT se
# configura en `.env` y su validación ocurre en `get_current_user` (app.core.dependencies).
# =====================================================================================
@router.post(
    "/login",
    response_model=models.TokenResponse,
    responses=respuestas_error(
        401,
        403,
        422,
        descripciones={
            401: "Correo electrónico o contraseña incorrectos.",
            403: "Cuenta de usuario suspendida o inhabilitada.",
        },
    ),
)
def login_oauth2(
    request: Request,
    form_data: OAuth2PasswordRequestForm = Depends(),
    session: Session = Depends(get_session)
):
    """Autentica al usuario con correo y contraseña, emite un JWT y registra el ingreso en auditoría."""
    # Endpoint público (sin token). Recibe el formulario estándar OAuth2, donde el campo
    # `username` contiene el correo del usuario.

    # --- Bloque 1: Búsqueda del usuario por correo normalizado ---
    # Se normaliza a minúsculas porque el correo es único e irrepetible (RN-ADM-01.1).
    usuario = session.exec(
        select(Usuarios).where(Usuarios.correo == form_data.username.strip().lower())
    ).first()
    #--- Bloque 2: Verificación de credenciales ---
    # Se compara la contraseña contra el hash bcrypt (RN-ADM-01.2). El mensaje es el mismo
    # si falla el correo o la contraseña para no revelar qué cuentas existen.
    if not usuario or not verify_password(form_data.password, usuario.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Correo electrónico o contraseña incorrectos.",
            headers={"WWW-Authenticate": "Bearer"},
        )
  # --- Bloque 3: Bloqueo de cuentas suspendidas (RN-ADM-01.4, RNF-SEG-05) ---
    if not usuario.activo:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="RN-ADM-01.4: La cuenta de usuario se encuentra suspendida o inhabilitada."
        )
    # --- Bloque 4: Emisión del JWT ---
    # El token lleva el id (`sub`), el correo y el rol único del usuario (RN-ADM-02.1), que
    # las dependencias de seguridad usan para autorizar cada endpoint.
    nombre_rol = usuario.rol.nombre.upper() if usuario.rol else "SIN_ROL"
    access_token = create_access_token(
        data={
            "sub": str(usuario.id_usuario),
            "correo": usuario.correo,
            "rol": nombre_rol
        }
    )

    ip_cliente = request.client.host if request.client else "127.0.0.1"
    service.AuditoriaService.registrar_evento(
        session=session,
        id_usuario=usuario.id_usuario,
        tipo_accion="SEGURIDAD",
        accion_ejecutada="LOGIN_SISTEMA",
        descripcion="Inicio de sesión exitoso mediante OAuth2/JWT",
        ip_origen=ip_cliente
    )

    return models.TokenResponse(
        access_token=access_token,
        id_usuario=usuario.id_usuario,
        nombre_completo=usuario.nombre_completo,
        correo=usuario.correo,
        rol=nombre_rol
    )


@router.get(
    "/mi-perfil",
    response_model=models.UsuarioPublic,
    responses=respuestas_error(401, 403),
)
def obtener_mi_perfil(current_user: Usuarios = Depends(get_current_user)):
    """Devuelve el perfil del usuario autenticado correspondiente al token Bearer actual."""
    return current_user


# =====================================================================================
# --- 2. Diccionario de Correos y Dominios Autorizados (RN-ADM-01.8 a RN-ADM-01.11) ---
# Lista blanca de correos y dominios institucionales y de contratistas que se consulta
# al crear o editar usuarios (RNF-SEG-06). Uso exclusivo del Administrador.
# =====================================================================================
@router.post(
    "/catalogos/correos-autorizados",
    response_model=models.CorreoAutorizadoPublic,
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 404, 409, 422),
)
def registrar_correo_o_dominio_autorizado(
    request: Request,
    entrada_in: models.CorreoAutorizadoCreate,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    """Registra un dominio o correo electrónico en el diccionario de accesos autorizados."""
    # Se toma la IP del cliente para la auditoría y se delega la validación (tipo, unicidad,
    # contratista activo) a `DiccionarioCorreoService.registrar_entrada`.
    ip = request.client.host if request.client else "127.0.0.1"
    return service.DiccionarioCorreoService.registrar_entrada(session, entrada_in, admin, ip)


@router.get(
    "/catalogos/correos-autorizados",
    response_model=List[models.CorreoAutorizadoPublic],
    responses=respuestas_error(401, 403),
)
def listar_correos_autorizados(
    id_contratista: Optional[int] = None,
    solo_activos: bool = True,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    """Lista dominios y correos autorizados con filtrado opcional por contratista y vigencia."""
    return service.DiccionarioCorreoService.listar_entradas(
        session, id_contratista=id_contratista, solo_activos=solo_activos
    )


@router.patch(
    "/catalogos/correos-autorizados/{id_correo_autorizado}/desactivar",
    response_model=models.CorreoAutorizadoPublic,
    responses=respuestas_error(401, 403, 404),
)
def desactivar_correo_autorizado(
    id_correo_autorizado: int,
    request: Request,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    """Aplica baja lógica a una entrada del diccionario de correos autorizados."""
    ip = request.client.host if request.client else "127.0.0.1"
    return service.DiccionarioCorreoService.desactivar_entrada(session, id_correo_autorizado, admin, ip)



# =====================================================================================
# --- 3. Gestión de Identidad y Ciclo de Vida (RF-ADM-01 y RF-ADM-02) ---
# Alta, consulta, modificación y suspensión lógica de cuentas. Las reglas de negocio
# (RFC, quórum de administradores, bloqueo de cambio de rol) viven en `UsuarioService`.
# =====================================================================================
@router.get(
    "/roles",
    response_model=List[models.RolUsuarioPublic],
    responses=respuestas_error(401, 403),
)
def listar_roles(
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    """Consulta el catálogo de roles activos del sistema."""
    return list(session.exec(select(RolUsuario).where(col(RolUsuario.activo).is_(True))).all())


@router.post(
    "/usuarios",
    response_model=models.UsuarioPublic,
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 404, 409, 422),
)
def crear_usuario(
    request: Request,
    usuario_in: models.UsuarioCreate,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    """Crea una nueva cuenta de usuario validando dominio autorizado, rol único y RFC."""
    ip = request.client.host if request.client else "127.0.0.1"
    return service.UsuarioService.crear(session, usuario_in, admin, ip)


@router.get(
    "/usuarios",
    response_model=List[models.UsuarioPublic],
    responses=respuestas_error(401, 403),
)
def listar_usuarios(
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    """Lista todas las cuentas de usuario registradas ordenadas por identificador."""
    return list(session.exec(select(Usuarios).order_by(col(Usuarios.id_usuario).asc())).all())


@router.patch(
    "/usuarios/{id_usuario}",
    response_model=models.UsuarioPublic,
    responses=respuestas_error(400, 401, 403, 404, 409, 422),
)
def modificar_usuario(
    id_usuario: int,
    request: Request,
    usuario_in: models.UsuarioUpdate,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    """Actualiza datos de perfil, rol (si no posee historial) o restablece la contraseña de un usuario."""
    # PATCH parcial: solo se actualizan los campos enviados. El cambio de rol se bloquea si
    # el usuario tiene asignaciones o firmas históricas (RN-ADM-02.2).
    ip = request.client.host if request.client else "127.0.0.1"
    return service.UsuarioService.modificar(session, id_usuario, usuario_in, admin, ip)


@router.patch(
    "/usuarios/{id_usuario}/suspender",
    responses=respuestas_error(
        400,
        401,
        403,
        404,
        descripciones={
            400: "Bloqueado por regla de quórum mínimo de administradores o intento de auto-suspensión.",
        },
    ),
)
def suspender_usuario(
    id_usuario: int,
    request: Request,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    """Suspende lógicamente una cuenta, cierra sus asignaciones activas y dispara alerta de vacante si aplica."""
    ip = request.client.host if request.client else "127.0.0.1"
    return service.UsuarioService.suspender(session, id_usuario, admin, ip)



# =====================================================================================
# --- 4. Asignación de Proyectos y Relevos Operativos (RF-ADM-03) ---
# Vinculación de la tríada Residente / Supervisor / Superintendente a cada obra, con
# vacantes y relevos que preservan el historial de responsables (LOPSRM, art. 53).
# =====================================================================================
@router.post(
    "/asignaciones",
    response_model=models.ObraAsignacionPublic,
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 404, 409, 422),
)
def vincular_usuario_a_obra(
    request: Request,
    asig_in: models.ObraAsignacionCreate,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    """Asigna un actor operativo a una obra y evalúa su activación automática a EN_EJECUCION."""
    ip = request.client.host if request.client else "127.0.0.1"
    return service.AsignacionObraService.asignar_usuario_a_obra(session, asig_in, admin, ip)


@router.patch(
    "/asignaciones/{id_asignacion}/desvincular",
    responses=respuestas_error(400, 401, 403, 404),
)
def desvincular_usuario_de_obra(
    id_asignacion: int,
    request: Request,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    """Cierra una asignación operativa vigente preservando el historial y genera alerta de vacante."""
    ip = request.client.host if request.client else "127.0.0.1"
    return service.AsignacionObraService.desvincular_usuario_de_obra(session, id_asignacion, admin, ip)


@router.post(
    "/relevos",
    responses=respuestas_error(400, 401, 403, 404, 409, 422),
)
def ejecutar_relevo_en_obra(
    request: Request,
    relevo_in: models.RelevoOperativoCreate,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    """Ejecuta el relevo operativo atómico entre un titular saliente y su suplente del mismo rol."""
    ip = request.client.host if request.client else "127.0.0.1"
    return service.AsignacionObraService.ejecutar_relevo_operativo(session, relevo_in, admin, ip)


@router.get(
    "/obras/{id_obra}/asignaciones",
    response_model=List[models.ObraAsignacionPublic],
    responses=respuestas_error(401, 403, 404),
)
def listar_asignaciones_por_obra(
    id_obra: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
):
    """Consulta el historial de asignaciones operativas asociadas a una obra específica."""
    verificar_participacion_en_obra(id_obra, session, current_user)
    return service.AsignacionObraService.listar_asignaciones_por_obra(session, id_obra)



# =====================================================================================
# --- 5. Catálogos Maestros Institucionales en 3NF (RF-ADM-05 y RN-ADM-05.1) ---
# Tablas paramétricas que usan los demás módulos (catálogo de conceptos, estimaciones,
# pólizas, bitácora y control de calidad). Patrón común en cada catálogo:
#     - GET  -> lista solo registros activos (lectura para cualquier cliente).
#     - POST -> alta por el Administrador, con la clave normalizada a mayúsculas.
#     - PATCH /desactivar -> baja lógica (`activo = False`) para no romper las llaves
#       foráneas de registros históricos que ya usan ese valor.
# =====================================================================================
@router.get(
    "/catalogos/unidades-medida",
    response_model=List[models.UnidadMedidaPublic],
    responses=respuestas_error(500),
)
def listar_unidades_medida(session: Session = Depends(get_session)):
    """Lista las unidades de medida activas del catálogo maestro."""
    return list(session.exec(select(CatUnidadesMedida).where(col(CatUnidadesMedida.activo).is_(True))).all())


@router.post(
    "/catalogos/unidades-medida",
    response_model=models.UnidadMedidaPublic,
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 409, 422),
)
def crear_unidad_medida(
    unidad_in: models.UnidadMedidaCreate,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    """Registra una nueva unidad de medida en el catálogo institucional."""
    nueva = CatUnidadesMedida(clave=unidad_in.clave.upper(), nombre=unidad_in.nombre, activo=True)
    session.add(nueva)
    session.commit()
    session.refresh(nueva)
    return nueva


@router.patch(
    "/catalogos/unidades-medida/{id_unidad}/desactivar",
    response_model=models.UnidadMedidaPublic,
    responses=respuestas_error(401, 403, 404),
)
def desactivar_unidad_medida(
    id_unidad: int,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    """Aplica baja lógica a una unidad de medida preservando integridad referencial."""
    unidad = session.get(CatUnidadesMedida, id_unidad)
    if not unidad:
        raise HTTPException(status_code=404, detail="Unidad de medida no encontrada.")
    unidad.activo = False
    session.add(unidad)
    session.commit()
    session.refresh(unidad)
    return unidad


@router.get(
    "/catalogos/tipos-concepto",
    response_model=List[models.TipoConceptoPublic],
    responses=respuestas_error(500),
)
def listar_tipos_concepto(session: Session = Depends(get_session)):
    """Lista los tipos de concepto activos (Ordinario, Extraordinario, etc.)."""
    return list(session.exec(select(CatTipoConcepto).where(col(CatTipoConcepto.activo).is_(True))).all())


@router.post(
    "/catalogos/tipos-concepto",
    response_model=models.TipoConceptoPublic,
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 409, 422),
)
def crear_tipo_concepto(
    tipo_in: models.TipoConceptoCreate,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    """Registra un nuevo tipo de concepto en el catálogo institucional."""
    nuevo = CatTipoConcepto(
        clave=tipo_in.clave.upper(),
        nombre=tipo_in.nombre,
        requiere_apu=tipo_in.requiere_apu,
        activo=True
    )
    session.add(nuevo)
    session.commit()
    session.refresh(nuevo)
    return nuevo


@router.patch(
    "/catalogos/tipos-concepto/{id_tipo_concepto}/desactivar",
    response_model=models.TipoConceptoPublic,
    responses=respuestas_error(401, 403, 404),
)
def desactivar_tipo_concepto(
    id_tipo_concepto: int,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    """Aplica baja lógica a un tipo de concepto del catálogo maestro."""
    item = session.get(CatTipoConcepto, id_tipo_concepto)
    if not item:
        raise HTTPException(status_code=404, detail="Tipo de concepto no encontrado.")
    item.activo = False
    session.add(item)
    session.commit()
    session.refresh(item)
    return item


@router.get(
    "/catalogos/tipos-estimacion",
    response_model=List[models.TipoEstimacionPublic],
    responses=respuestas_error(500),
)
def listar_tipos_estimacion(session: Session = Depends(get_session)):
    """Lista los tipos de estimación activos del sistema."""
    return list(session.exec(select(CatTipoEstimacion).where(col(CatTipoEstimacion.activo).is_(True))).all())


@router.post(
    "/catalogos/tipos-estimacion",
    response_model=models.TipoEstimacionPublic,
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 409, 422),
)
def crear_tipo_estimacion(
    tipo_in: models.TipoEstimacionCreate,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    """Registra un nuevo tipo de estimación en el catálogo institucional."""
    nuevo = CatTipoEstimacion(
        clave=tipo_in.clave.upper(),
        nombre=tipo_in.nombre,
        descripcion=tipo_in.descripcion,
        activo=True
    )
    session.add(nuevo)
    session.commit()
    session.refresh(nuevo)
    return nuevo


@router.patch(
    "/catalogos/tipos-estimacion/{id_tipo_estimacion}/desactivar",
    response_model=models.TipoEstimacionPublic,
    responses=respuestas_error(401, 403, 404),
)
def desactivar_tipo_estimacion(
    id_tipo_estimacion: int,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    """Aplica baja lógica a un tipo de estimación."""
    item = session.get(CatTipoEstimacion, id_tipo_estimacion)
    if not item:
        raise HTTPException(status_code=404, detail="Tipo de estimación no encontrado.")
    item.activo = False
    session.add(item)
    session.commit()
    session.refresh(item)
    return item


@router.get(
    "/catalogos/tipos-poliza",
    response_model=List[models.TipoPolizaPublic],
    responses=respuestas_error(500),
)
def listar_tipos_poliza(session: Session = Depends(get_session)):
    """Lista los tipos de póliza de fianza activos."""
    return list(session.exec(select(CatTipoPoliza).where(col(CatTipoPoliza.activo).is_(True))).all())


@router.post(
    "/catalogos/tipos-poliza",
    response_model=models.TipoPolizaPublic,
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 409, 422),
)
def crear_tipo_poliza(
    tipo_in: models.TipoPolizaCreate,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    """Registra un nuevo tipo de póliza en el catálogo institucional."""
    nuevo = CatTipoPoliza(clave=tipo_in.clave.upper(), nombre=tipo_in.nombre, activo=True)
    session.add(nuevo)
    session.commit()
    session.refresh(nuevo)
    return nuevo


@router.patch(
    "/catalogos/tipos-poliza/{id_tipo_poliza}/desactivar",
    response_model=models.TipoPolizaPublic,
    responses=respuestas_error(401, 403, 404),
)
def desactivar_tipo_poliza(
    id_tipo_poliza: int,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    """Aplica baja lógica a un tipo de póliza."""
    item = session.get(CatTipoPoliza, id_tipo_poliza)
    if not item:
        raise HTTPException(status_code=404, detail="Tipo de póliza no encontrado.")
    item.activo = False
    session.add(item)
    session.commit()
    session.refresh(item)
    return item


@router.get(
    "/catalogos/estatus",
    response_model=List[models.EstatusPublic],
    responses=respuestas_error(500),
)
def listar_estatus_institucionales(
    ambito: Optional[str] = None,
    session: Session = Depends(get_session)
):
    """Lista los estatus activos del catálogo maestro, filtrables opcionalmente por ámbito."""
    # Validación de existencia y baja lógica (RN-ADM-05.1). Desactivar un estatus que usan
    # los flujos automáticos (p. ej. EN_EJECUCION) impide que esas transiciones ocurran.
    stmt = select(CatEstatus).where(col(CatEstatus.activo).is_(True))
    if ambito:
        stmt = stmt.where(CatEstatus.ambito == ambito.upper())
    return list(session.exec(stmt).all())


@router.post(
    "/catalogos/estatus",
    response_model=models.EstatusPublic,
    status_code=status.HTTP_201_CREATED,
    responses=respuestas_error(400, 401, 403, 409, 422),
)
def crear_estatus_institucional(
    est_in: models.EstatusCreate,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    """Registra un nuevo estatus institucional dentro de un ámbito específico."""
    nuevo = CatEstatus(
        ambito=est_in.ambito.upper(),
        clave=est_in.clave.upper(),
        nombre=est_in.nombre,
        activo=True
    )
    session.add(nuevo)
    session.commit()
    session.refresh(nuevo)
    return nuevo


@router.patch(
    "/catalogos/estatus/{id_estatus}/desactivar",
    response_model=models.EstatusPublic,
    responses=respuestas_error(401, 403, 404),
)
def desactivar_estatus_institucional(
    id_estatus: int,
    session: Session = Depends(get_session),
    admin: Usuarios = Depends(solo_admin)
):
    """Aplica baja lógica a un estatus del catálogo institucional."""
    item = session.get(CatEstatus, id_estatus)
    if not item:
        raise HTTPException(status_code=404, detail="Estatus no encontrado.")
    item.activo = False
    session.add(item)
    session.commit()
    session.refresh(item)
    return item


@router.get(
    "/catalogos/tipos-nota-bitacora",
    response_model=List[models.TipoNotaBitacoraPublic],
    responses=respuestas_error(500),
)
def listar_tipos_nota_bitacora(session: Session = Depends(get_session)):
    """Lista los tipos de nota permitidos para la bitácora electrónica de obra."""
    return list(session.exec(select(CatTipoNotaBitacora).where(col(CatTipoNotaBitacora.activo).is_(True))).all())


@router.get(
    "/catalogos/tipos-ensayo",
    response_model=List[models.TipoEnsayoPublic],
    responses=respuestas_error(500),
)
def listar_tipos_ensayo(session: Session = Depends(get_session)):
    """Lista los tipos de ensayo de laboratorio configurados para control de calidad."""
    return list(session.exec(select(CatTipoEnsayo).where(col(CatTipoEnsayo.activo).is_(True))).all())



# =====================================================================================
# --- 6. Consulta de Auditoría (RNF-SEG-03) ---
# Lectura paginada de `Auditoria_Logs`. Disponible para Administrador y Directivo
# (matriz de permisos: "Tablero ejecutivo, Reportes PDF/Excel y Auditoría").
# =====================================================================================
@router.get(
    "/auditoria",
    response_model=List[models.AuditoriaLogPublic],
    responses=respuestas_error(401, 403, 422),
)
def consultar_bitacora_auditoria(
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=20, ge=1, le=100),
    session: Session = Depends(get_session),
    autorizado: Usuarios = Depends(solo_directivo_o_admin)
):
    """Consulta de forma paginada la bitácora inmutable de eventos de auditoría del sistema."""
    return service.AuditoriaService.consultar_bitacora_auditoria(
        session, skip=skip, limit=limit
    )
