"""Dependencias transversales de autenticación JWT, control de acceso RBAC y aislamiento por obra.

Contexto del módulo:
    Provee los inyectores FastAPI reutilizados por todos los routers para autenticar la
    sesión Bearer, aplicar el bloqueo inmediato a cuentas suspendidas, restringir el rol
    `DIRECTIVO` a solo lectura, verificar roles autorizados y validar asignaciones vigentes
    en `Obras_Asignaciones`.

Clases y dependencias contenidas:
    - `RequerirRoles`: Dependencia invocable que restringe un endpoint a una lista de roles.
    - `get_current_user`: Valida el JWT y retorna el usuario autenticado activo.
    - `verificar_participacion_en_obra`: Garantiza aislamiento operativo por obra asignada.
    - Instancias preconfiguradas: `solo_admin`, `solo_directivo_o_admin`, `solo_residente`,
      `solo_supervisor`, `solo_superintendente`, `roles_operativos_obra` y
      `roles_contratos_polizas`.
"""

from datetime import date
from typing import Any, List
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from sqlmodel import Session, select
from app.core.database import get_session
from app.core.security import decode_access_token
from app.models_base import ObrasAsignaciones, Usuarios

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/usuarios-accesos/login")


def get_current_user(
    request: Request,
    token: str = Depends(oauth2_scheme),
    session: Session = Depends(get_session)
) -> Usuarios:
    """Decodifica el JWT Bearer, verifica cuenta activa y bloquea escrituras del rol DIRECTIVO."""
    payload = decode_access_token(token)
    sub_raw: Any = payload.get("sub")
    if sub_raw is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Credenciales de token inválidas.",
            headers={"WWW-Authenticate": "Bearer"},
        )
     # Convierte el identificador del token a número entero.

    try:
        id_usuario = int(str(sub_raw))
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Identificador de usuario en token inválido.",
            headers={"WWW-Authenticate": "Bearer"},
        )
     # Busca al usuario en la base de datos.

    usuario = session.get(Usuarios, id_usuario)
    if not usuario:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="El usuario asociado al token no existe.",
        )

    # RN-ADM-01.4: Bloqueo inmediato de sesión si el usuario pasa a estado inactivo
    if not usuario.activo:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Su cuenta de usuario se encuentra suspendida o inhabilitada.",
        )

    # RN-DIR-03.1: El rol DIRECTIVO solo tiene autorización para peticiones GET
    nombre_rol = usuario.rol.nombre.upper() if usuario.rol else ""
    if nombre_rol == "DIRECTIVO" and request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="El rol DIRECTIVO tiene acceso exclusivo de solo lectura (GET)."
        )

    return usuario
class RequerirRoles:
    """Dependencia invocable de autorización RBAC que valida si el usuario posee un rol permitido."""

    def __init__(self, roles_permitidos: List[str]):
        """Inicializa el validador normalizando los nombres de roles permitidos a mayúsculas."""
        self.roles_permitidos = [r.upper() for r in roles_permitidos]

    def __call__(self, current_user: Usuarios = Depends(get_current_user)) -> Usuarios:
        """Verifica que el usuario autenticado tenga uno de los roles configurados o lanza HTTP 403."""
        nombre_rol = current_user.rol.nombre.upper() if current_user.rol else ""
        if nombre_rol not in self.roles_permitidos:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Acceso denegado para el rol '{nombre_rol}'. Roles permitidos: {self.roles_permitidos}"
            )
        return current_user
# Define las restricciones de acceso para cada grupo de roles.

solo_admin = RequerirRoles(["ADMINISTRADOR"])
solo_directivo_o_admin = RequerirRoles(["ADMINISTRADOR", "DIRECTIVO"])
solo_residente = RequerirRoles(["RESIDENTE"])
solo_supervisor = RequerirRoles(["SUPERVISOR"])
solo_superintendente = RequerirRoles(["SUPERINTENDENTE"])
roles_operativos_obra = RequerirRoles(["RESIDENTE", "SUPERVISOR", "SUPERINTENDENTE"])
roles_contratos_polizas = RequerirRoles(["ADMINISTRADOR", "RESIDENTE"])

# Verifica que el usuario tenga autorización para acceder a una obra.
def verificar_participacion_en_obra(
    id_obra: int,
    session: Session = Depends(get_session),
    current_user: Usuarios = Depends(get_current_user)
) -> Usuarios:
    """
    RN-ADM-03.1: Administrador y Directivo tienen visibilidad global.
    Residente, Supervisor y Superintendente requieren asignación vigente en Obras_asignaciones.
    """
    nombre_rol = current_user.rol.nombre.upper() if current_user.rol else ""
    if nombre_rol in ["ADMINISTRADOR", "DIRECTIVO"]:
        return current_user
    # Obtiene la fecha actual y consulta las asignaciones del usuario en la obra.
    hoy = date.today()
    asignaciones = list(
        session.exec(
            select(ObrasAsignaciones).where(
                ObrasAsignaciones.id_obra == id_obra,
                ObrasAsignaciones.id_usuario == current_user.id_usuario
            )
        ).all()
    )
# Identifica si existe una asignación que esté vigente actualmente.
    asignacion_vigente = next(
        (
            a for a in asignaciones
            if a.fecha_inicio_asignacion <= hoy
            and (a.fecha_fin_asignacion is None or a.fecha_fin_asignacion >= hoy)
        ),
        None
    )

    if not asignacion_vigente:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"No tiene una asignación operativa vigente en la obra con ID {id_obra}."
        )
    return current_user
