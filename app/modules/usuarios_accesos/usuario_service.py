"""Servicio de gestión de identidad, ciclo de vida y suspensión de usuarios (`RF-ADM-01`, `RF-ADM-02`).

Contexto del módulo:
    Centraliza las reglas de negocio sobre cuentas de usuario: unicidad de correo y RFC,
    validación contra el diccionario de correos autorizados, hashing con bcrypt (12 rondas),
    bloqueo de cambio de rol con historial, quórum mínimo de administradores y baja lógica.

Clases contenidas:
    - `UsuarioService`: Expone `crear`, `modificar` y `suspender` usuarios con auditoría.
"""

from datetime import date
import re
from typing import Optional
from fastapi import HTTPException, status
from sqlmodel import Session, col, func, or_, select

from app.core.domain_helpers import obtener_estatus_por_clave
from app.core.security import get_password_hash
from app.models_base import (
    BitacoraNotas,
    BitacoraNotasFirmas,
    CatEstatus,
    Estimaciones,
    Obras,
    ObrasAsignaciones,
    RevisionEstimaciones,
    RolUsuario,
    Usuarios,
)
from . import models
from .auditoria_service import AuditoriaService, DiccionarioCorreoService

# Roles con facultades firmantes: necesitan RFC porque firman notas de bitácora,
# dictámenes y autorizaciones a través del simulador SAT (RN-ADM-01.12, RF-BIT-02).
ROLES_RFC_OBLIGATORIO = {"RESIDENTE", "SUPERVISOR", "SUPERINTENDENTE"}
RFC_PATRON = re.compile(r"^[A-Z0-9]{12,13}$")


class UsuarioService:
    """Gestiona altas, modificaciones, quórum de administradores y suspensión lógica de usuarios."""

    @staticmethod
    def _contar_admins_activos(session: Session) -> int:
            # Cuenta los usuarios activos con rol ADMINISTRADOR.
        #
        # Se usa para la regla de quórum (RN-ADM-01.5): si el resultado es 1, ese último
        # Administrador no puede ser suspendido ni cambiar de rol, para que el sistema
        # nunca quede sin alguien que lo administre (RF-SYS-02).
        #
        # Returns:
        #     Número de Administradores activos.
        return session.exec(
            select(func.count(col(Usuarios.id_usuario)))
            .join(RolUsuario)
            .where(RolUsuario.nombre == "ADMINISTRADOR", col(Usuarios.activo).is_(True))
        ).one()

    @staticmethod
    def _normalizar_y_validar_rfc(
        session: Session,
        rfc_raw: Optional[str],
        nombre_rol: str,
        id_usuario_excluir: Optional[int] = None,
    ) -> Optional[str]:
         # Normaliza el RFC y valida obligatoriedad, formato y unicidad (RN-ADM-01.12).
        #
        # Args:
        #     session: Sesión activa de base de datos.
        #     rfc_raw: RFC tal como llegó en la petición (puede ser None o cadena vacía).
        #     nombre_rol: Rol que tendrá el usuario; define si el RFC es obligatorio.
        #     id_usuario_excluir: En una edición, id del propio usuario para que su RFC
        #         actual no se detecte como duplicado.
        #
        # Returns:
        #     El RFC en mayúsculas y sin espacios, o None si no aplica.
        #
        # Raises:
        #     HTTPException 400: Si falta en un rol firmante, no cumple el formato o ya existe.

        # --- Bloque 1: Normalización ---
        # Se quitan espacios y se pasa a mayúsculas; una cadena vacía se trata como "sin RFC".
        
        rfc_norm: Optional[str] = None
        if rfc_raw is not None:
            limpio = rfc_raw.strip().upper()
            rfc_norm = limpio if limpio else None

        rol_upper = nombre_rol.strip().upper()
        if rol_upper in ROLES_RFC_OBLIGATORIO and not rfc_norm:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"RF-ADM-01: El RFC es obligatorio para usuarios con rol {rol_upper} "
                    "(requerido para firma electrónica SAT)."
                ),
            )

        if rfc_norm is not None:
            if not RFC_PATRON.fullmatch(rfc_norm):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="RF-ADM-01: El RFC debe contener entre 12 y 13 caracteres alfanuméricos.",
                )
            stmt_rfc = select(Usuarios).where(Usuarios.rfc == rfc_norm)
            if id_usuario_excluir is not None:
                stmt_rfc = stmt_rfc.where(col(Usuarios.id_usuario) != id_usuario_excluir)
            duplicado_rfc = session.exec(stmt_rfc).first()
            if duplicado_rfc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"RF-ADM-01: El RFC '{rfc_norm}' ya se encuentra registrado en otro usuario.",
                )

        return rfc_norm

    @staticmethod
    def _usuario_tiene_historial_o_asignacion(session: Session, id_usuario: int) -> bool:
        tiene_asignacion = session.exec(
            select(ObrasAsignaciones).where(ObrasAsignaciones.id_usuario == id_usuario)
        ).first()
        tiene_bitacora = session.exec(
            select(BitacoraNotas).where(BitacoraNotas.id_usuario == id_usuario)
        ).first()
        tiene_firma_bitacora = session.exec(
            select(BitacoraNotasFirmas).where(BitacoraNotasFirmas.id_usuario == id_usuario)
        ).first()
        tiene_estimacion = session.exec(
            select(Estimaciones).where(Estimaciones.id_superintendente == id_usuario)
        ).first()
        tiene_revision = session.exec(
            select(RevisionEstimaciones).where(RevisionEstimaciones.id_supervisor == id_usuario)
        ).first()
        return any([
            tiene_asignacion,
            tiene_bitacora,
            tiene_firma_bitacora,
            tiene_estimacion,
            tiene_revision,
        ])

    @staticmethod
    def crear(
        session: Session,
        usuario_in: models.UsuarioCreate,
        admin_actual: Usuarios,
        ip_origen: str,
    ) -> Usuarios:
        """Registra un usuario validando correo autorizado, RFC único y cifrado bcrypt."""
        correo_str = str(usuario_in.correo).strip().lower()

        correo_existente = session.exec(
            select(Usuarios).where(Usuarios.correo == correo_str)
        ).first()
        if correo_existente:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="RN-ADM-01.1: El correo electrónico ya se encuentra registrado en la plataforma.",
            )

        rol = session.get(RolUsuario, usuario_in.id_rol_usuario)
        if not rol or not rol.activo:
            raise HTTPException(
                status_code=404, detail="El rol especificado no existe o está inactivo."
            )

        DiccionarioCorreoService.validar_correo_para_rol(session, correo_str, rol.nombre)

        rfc_norm = UsuarioService._normalizar_y_validar_rfc(
            session=session,
            rfc_raw=usuario_in.rfc,
            nombre_rol=rol.nombre,
        )

        firma_hash = (
            get_password_hash(usuario_in.firma_electronica)
            if usuario_in.firma_electronica
            else None
        )

        nuevo_usuario = Usuarios(
            id_rol_usuario=usuario_in.id_rol_usuario,
            nombre_completo=usuario_in.nombre_completo,
            correo=correo_str,
            rfc=rfc_norm,
            password_hash=get_password_hash(usuario_in.password),
            firma_electronica=firma_hash,
            activo=True,
        )
        session.add(nuevo_usuario)
        session.commit()
        session.refresh(nuevo_usuario)

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=admin_actual.id_usuario,
            tipo_accion="CREACION",
            accion_ejecutada="ALTA_USUARIO",
            descripcion=f"Alta de usuario {nuevo_usuario.correo} con rol {rol.nombre}",
            ip_origen=ip_origen,
        )
        return nuevo_usuario

    @staticmethod
    def modificar(
        session: Session,
        id_usuario: int,
        usuario_in: models.UsuarioUpdate,
        admin_actual: Usuarios,
        ip_origen: str,
    ) -> Usuarios:
        """Actualiza datos, rol, RFC o contraseña de un usuario respetando reglas de inmutabilidad histórica."""
        usuario = session.get(Usuarios, id_usuario)
        if not usuario:
            raise HTTPException(status_code=404, detail="Usuario no encontrado.")

        rol_objetivo = usuario.rol
        if (
            usuario_in.id_rol_usuario is not None
            and usuario_in.id_rol_usuario != usuario.id_rol_usuario
        ):
            if usuario.id_usuario == admin_actual.id_usuario:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="RN-ADM-01.6: Un Administrador no puede cambiar su propio rol.",
                )

            if usuario.rol and usuario.rol.nombre.upper() == "ADMINISTRADOR":
                if UsuarioService._contar_admins_activos(session) <= 1:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="RN-ADM-01.5: No se puede cambiar el rol del último Administrador activo.",
                    )

            if UsuarioService._usuario_tiene_historial_o_asignacion(session, id_usuario):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        "RN-ADM-02.2: Bloqueado. El usuario ya cuenta con asignaciones o firmas históricas "
                        "en Bitácora/Estimaciones. Suspenda esta cuenta y cree una nueva para el nuevo rol."
                    ),
                )
            nuevo_rol = session.get(RolUsuario, usuario_in.id_rol_usuario)
            if not nuevo_rol or not nuevo_rol.activo:
                raise HTTPException(
                    status_code=404,
                    detail="El nuevo rol especificado no existe o está inactivo.",
                )
            rol_objetivo = nuevo_rol
            usuario.id_rol_usuario = usuario_in.id_rol_usuario

        if usuario_in.correo:
            correo_nuevo = str(usuario_in.correo).strip().lower()
            if correo_nuevo != usuario.correo:
                duplicado = session.exec(
                    select(Usuarios).where(Usuarios.correo == correo_nuevo)
                ).first()
                if duplicado:
                    raise HTTPException(
                        status_code=400, detail="RN-ADM-01.1: El correo ya está en uso."
                    )
                if rol_objetivo:
                    DiccionarioCorreoService.validar_correo_para_rol(
                        session, correo_nuevo, rol_objetivo.nombre
                    )
                usuario.correo = correo_nuevo

        rfc_candidato = (
            usuario_in.rfc if "rfc" in usuario_in.model_fields_set else usuario.rfc
        )
        nombre_rol_objetivo = rol_objetivo.nombre if rol_objetivo else ""
        usuario.rfc = UsuarioService._normalizar_y_validar_rfc(
            session=session,
            rfc_raw=rfc_candidato,
            nombre_rol=nombre_rol_objetivo,
            id_usuario_excluir=usuario.id_usuario,
        )

        cambio_password = False
        if usuario_in.nombre_completo:
            usuario.nombre_completo = usuario_in.nombre_completo
        if usuario_in.password:
            usuario.password_hash = get_password_hash(usuario_in.password)
            cambio_password = True
        if usuario_in.firma_electronica:
            usuario.firma_electronica = get_password_hash(usuario_in.firma_electronica)

        session.add(usuario)
        session.commit()
        session.refresh(usuario)

        detalle_mod = (
            f"Restablecimiento de contraseña y modificación de datos del usuario ID {id_usuario}"
            if cambio_password
            else f"Modificación de datos del usuario ID {id_usuario}"
        )
        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=admin_actual.id_usuario,
            tipo_accion="MODIFICACION",
            accion_ejecutada="ACTUALIZACION_USUARIO",
            descripcion=detalle_mod,
            ip_origen=ip_origen,
        )
        return usuario

    @staticmethod
    def suspender(
        session: Session, id_usuario: int, admin_actual: Usuarios, ip_origen: str
    ) -> dict:
        """Suspende lógicamente un usuario, cierra asignaciones activas y alerta vacantes en obras."""
        if id_usuario == admin_actual.id_usuario:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="RN-ADM-01.6: Un Administrador autenticado no puede suspender su propia cuenta.",
            )

        usuario = session.get(Usuarios, id_usuario)
        if not usuario:
            raise HTTPException(status_code=404, detail="Usuario no encontrado.")

        if not usuario.activo:
            raise HTTPException(status_code=400, detail="El usuario ya se encuentra inactivo.")

        if usuario.rol and usuario.rol.nombre.upper() == "ADMINISTRADOR":
            if UsuarioService._contar_admins_activos(session) <= 1:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="RN-ADM-01.5: El sistema requiere mínimo 1 Administrador activo. Dé de alta un suplente primero.",
                )

        usuario.activo = False
        session.add(usuario)

        hoy = date.today()
        asignaciones_activas = list(
            session.exec(
                select(ObrasAsignaciones).where(
                    ObrasAsignaciones.id_usuario == id_usuario,
                    or_(
                        col(ObrasAsignaciones.fecha_fin_asignacion).is_(None),
                        col(ObrasAsignaciones.fecha_fin_asignacion) >= hoy,
                    ),
                )
            ).all()
        )

        estatus_vacante = obtener_estatus_por_clave(
            session, "OBRA", "ALERTA_VACANTE_OPERATIVA", obligatorio=False
        )

        obras_afectadas = []
        for asig in asignaciones_activas:
            asig.fecha_fin_asignacion = hoy
            session.add(asig)
            obra = session.get(Obras, asig.id_obra)
            if obra and estatus_vacante:
                est_actual = session.get(CatEstatus, obra.id_estatus)
                if not est_actual or est_actual.clave not in {"FINIQUITADA", "CERRADA"}:
                    obra.id_estatus = estatus_vacante.id_estatus
                    session.add(obra)
                    obras_afectadas.append(obra.id_obra)

        session.commit()

        rol_afectado = usuario.rol.nombre if usuario.rol else "SIN_ROL"
        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=admin_actual.id_usuario,
            tipo_accion="SEGURIDAD",
            accion_ejecutada="SUSPENSION_USUARIO",
            descripcion=f"Suspensión lógica de usuario {usuario.correo}. Obras en vacante: {obras_afectadas}",
            ip_origen=ip_origen,
        )

        return {
            "mensaje": f"Usuario '{usuario.nombre_completo}' suspendido lógicamente (RN-ADM-01.3).",
            "rol_afectado": rol_afectado,
            "obras_en_alerta_vacante_operativa": obras_afectadas,
            "alerta_vacante": (
                f"Requiere suplente de: {rol_afectado} en obras {obras_afectadas}"
                if obras_afectadas
                else "El usuario no tenía obras activas asignadas."
            ),
        }
