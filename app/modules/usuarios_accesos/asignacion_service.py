"""Servicio de asignación operativa de personal a obras, vacantes y relevos (`RF-ADM-03`).

Contexto del módulo:
    Controla la vinculación entre usuarios operativos (Residente, Supervisor y Superintendente)
    y proyectos, garantizando cardinalidad única por rol activo en cada obra, activación
    automática a `EN_EJECUCION` al completarse la tríada y transición a
    `ALERTA_VACANTE_OPERATIVA` ante desvinculaciones.

Clases contenidas:
    - `AsignacionObraService`: Expone `evaluar_activacion_obra`, `asignar_usuario_a_obra`,
      `desvincular_usuario_de_obra`, `ejecutar_relevo_operativo` y `listar_asignaciones_por_obra`.
"""

from datetime import date
from typing import List
from fastapi import HTTPException, status
from sqlmodel import Session, col, or_, select

from app.core.domain_helpers import obtener_estatus_por_clave
from app.models_base import (
    CatEstatus,
    Contratos,
    Obras,
    ObrasAsignaciones,
    Polizas,
    RolUsuario,
    Usuarios,
)
from . import models
from .auditoria_service import AuditoriaService
# ============================================================
# SERVICIO DE ASIGNACIONES OPERATIVAS
# ============================================================
# Centraliza las operaciones relacionadas con la asignación de personal
# operativo a las obras, incluyendo validaciones, relevos, desvinculaciones
# y evaluación de las condiciones necesarias para iniciar una obra.
class AsignacionObraService:
    """Gestiona asignaciones operativas, evaluación de activación de obra y relevos (RF-ADM-03)."""
 # ========================================================
    # EVALUACIÓN DE ACTIVACIÓN DE UNA OBRA
    # ========================================================
    # Comprueba si una obra cuenta con los requisitos operativos y
    # administrativos necesarios para pasar al estado EN_EJECUCION.
    # Verifica la existencia de la tríada operativa, el contrato y la póliza.
    # Si la obra no existe o se encuentra en un estado final o suspendido,
    # conserva la condición correspondiente sin intentar activarla.
    @staticmethod
    def evaluar_activacion_obra(session: Session, id_obra: int) -> str:
        """Evalúa si la obra cumple tríada operativa, contrato y póliza para transitar a EN_EJECUCION."""
        obra = session.get(Obras, id_obra)
        if not obra:
            return "NO_ENCONTRADA"

        est_actual = session.get(CatEstatus, obra.id_estatus)
        if est_actual and est_actual.clave in {"SUSPENDIDA", "FINIQUITADA", "CERRADA"}:
            return est_actual.clave

        hoy = date.today()
        asignaciones = list(
            session.exec(
                select(ObrasAsignaciones).where(
                    ObrasAsignaciones.id_obra == id_obra,
                    col(ObrasAsignaciones.fecha_inicio_asignacion) <= hoy,
                    or_(
                        col(ObrasAsignaciones.fecha_fin_asignacion).is_(None),
                        col(ObrasAsignaciones.fecha_fin_asignacion) >= hoy,
                    ),
                )
            ).all()
        )
        # Recorre las asignaciones vigentes y obtiene los roles de los usuarios.
        # Solo considera usuarios existentes, activos y con un rol definido.
        # Los roles encontrados se almacenan en un conjunto para evitar duplicados.
        roles_presentes = set()
        for a in asignaciones:
            usr = session.get(Usuarios, a.id_usuario)
            if usr and usr.activo and usr.rol:
                roles_presentes.add(usr.rol.nombre.upper())

        tiene_triada = {"RESIDENTE", "SUPERVISOR", "SUPERINTENDENTE"}.issubset(roles_presentes)
        contrato = session.exec(select(Contratos).where(Contratos.id_obra == id_obra)).first()
        tiene_poliza = False
        if contrato:
            poliza = session.exec(
                select(Polizas).where(Polizas.id_contrato == contrato.id_contrato)
            ).first()
            tiene_poliza = poliza is not None
        # Si se cumplen todos los requisitos, obtiene el catálogo de estado
        # EN_EJECUCION, actualiza el estado de la obra y guarda los cambios.
        # Si no se cumplen, conserva y devuelve el estado que ya tenía la obra.
        if tiene_triada and contrato and tiene_poliza:
            est_eje = obtener_estatus_por_clave(
                session, "OBRA", "EN_EJECUCION", obligatorio=False
            )
            if est_eje:
                obra.id_estatus = est_eje.id_estatus
                session.add(obra)
                session.commit()
                return "EN_EJECUCION"
        return est_actual.clave if est_actual else "EN_CONFIGURACION"
    # ========================================================
    # ENRIQUECIMIENTO DE LOS DATOS DE UNA ASIGNACIÓN
    # ========================================================
    # Convierte el registro de asignación almacenado en la base de datos
    # en el modelo público de respuesta.
    # Recupera los datos del usuario y su rol para complementar la información.
    # Calcula si la asignación está activa considerando el estado del usuario
    # y la fecha de finalización de su participación en la obra.
    @staticmethod
    def _enriquecer_asignacion(
        session: Session, asig: ObrasAsignaciones
    ) -> models.ObraAsignacionPublic:
        hoy = date.today()
        usuario = session.get(Usuarios, asig.id_usuario)
        rol = session.get(RolUsuario, usuario.id_rol_usuario) if usuario else None
        vigente_por_fecha = (
            asig.fecha_fin_asignacion is None or asig.fecha_fin_asignacion > hoy
        )
        activa = bool(usuario and usuario.activo and vigente_por_fecha)
        return models.ObraAsignacionPublic(
            id_asignacion=asig.id_asignacion,
            id_obra=asig.id_obra,
            id_usuario=asig.id_usuario,
            fecha_inicio_asignacion=asig.fecha_inicio_asignacion,
            fecha_fin_asignacion=asig.fecha_fin_asignacion,
            activa=activa,
            nombre_usuario=usuario.nombre_completo if usuario else None,
            rol_nombre=rol.nombre if rol else None,
        )
    # ========================================================
    # ASIGNACIÓN DE UN USUARIO A UNA OBRA
    # ========================================================
    # Registra la incorporación de un usuario operativo a una obra.
    # Verifica que la obra exista, que el usuario esté activo y que
    # pertenezca a uno de los roles operativos permitidos.
    # Comprueba que no exista otro usuario activo del mismo rol en la obra,
    # evitando duplicidad de responsables operativos.
    # Finalmente, registra la asignación, evalúa la activación de la obra,
    # genera el evento de auditoría y devuelve los datos enriquecidos.
    @staticmethod
    def asignar_usuario_a_obra(
        session: Session,
        asig_in: models.ObraAsignacionCreate,
        admin_actual: Usuarios,
        ip_origen: str,
    ) -> models.ObraAsignacionPublic:
        """Asigna un usuario operativo activo a una obra validando unicidad por rol."""
        obra = session.get(Obras, asig_in.id_obra)
        if not obra:
            raise HTTPException(status_code=404, detail="La obra especificada no existe.")

        usuario = session.get(Usuarios, asig_in.id_usuario)
        if not usuario or not usuario.activo:
            raise HTTPException(
                status_code=400, detail="El usuario no existe o se encuentra inactivo."
            )

        rol_nombre = usuario.rol.nombre.upper() if usuario.rol else ""
        if rol_nombre not in ["RESIDENTE", "SUPERVISOR", "SUPERINTENDENTE"]:
            raise HTTPException(
                status_code=400,
                detail="RF-ADM-03: Solo se pueden vincular usuarios operativos (Residente, Supervisor, Superintendente).",
            )

        hoy = date.today()
        asignaciones_vigentes = list(
            session.exec(
                select(ObrasAsignaciones).where(
                    ObrasAsignaciones.id_obra == asig_in.id_obra,
                    col(ObrasAsignaciones.fecha_inicio_asignacion) <= hoy,
                    or_(
                        col(ObrasAsignaciones.fecha_fin_asignacion).is_(None),
                        col(ObrasAsignaciones.fecha_fin_asignacion) >= hoy,
                    ),
                )
            ).all()
        )
        # Recorre las asignaciones encontradas y compara los roles.
        # Si ya existe un usuario activo con el mismo rol, impide la asignación
        # e indica que debe utilizarse el procedimiento de relevo operativo.
        for a in asignaciones_vigentes:
            u_actual = session.get(Usuarios, a.id_usuario)
            if (
                u_actual
                and u_actual.activo
                and u_actual.rol
                and u_actual.rol.nombre.upper() == rol_nombre
            ):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"RN-ADM-03.2: La obra ya cuenta con un {rol_nombre} activo ({u_actual.nombre_completo}). "
                        "Utilice el endpoint de relevo operativo para sustituirlo."
                    ),
                )

        fecha_fin = asig_in.fecha_fin_asignacion or obra.fecha_fin
        if fecha_fin < asig_in.fecha_inicio_asignacion:
            raise HTTPException(
                status_code=400,
                detail="La fecha de fin de asignación no puede ser anterior a la fecha de inicio.",
            )

        nueva_asig = ObrasAsignaciones(
            id_obra=asig_in.id_obra,
            id_usuario=asig_in.id_usuario,
            fecha_inicio_asignacion=asig_in.fecha_inicio_asignacion,
            fecha_fin_asignacion=fecha_fin,
        )
        session.add(nueva_asig)
        session.commit()
        session.refresh(nueva_asig)

        AsignacionObraService.evaluar_activacion_obra(session, asig_in.id_obra)

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=admin_actual.id_usuario,
            id_obra=asig_in.id_obra,
            tipo_accion="ASIGNACION",
            accion_ejecutada="VINCULACION_PERSONAL_OBRA",
            descripcion=f"Asignación de {rol_nombre} (ID {usuario.id_usuario}) a Obra {obra.id_obra}",
            ip_origen=ip_origen,
        )
        return AsignacionObraService._enriquecer_asignacion(session, nueva_asig)
    # ========================================================
    # CONSULTA DEL HISTORIAL DE ASIGNACIONES DE UNA OBRA
    # ========================================================
    # Recupera todas las asignaciones registradas para una obra,
    # ordenándolas desde el registro más reciente hasta el más antiguo.
    # Enriquece cada registro con el nombre, rol y estado de actividad
    # del usuario para generar la respuesta pública.
    @staticmethod
    def listar_asignaciones_por_obra(
        session: Session, id_obra: int
    ) -> List[models.ObraAsignacionPublic]:
        """Lista el historial de asignaciones de una obra indicando estado activo, nombre y rol."""
        asignaciones = list(
            session.exec(
                select(ObrasAsignaciones)
                .where(ObrasAsignaciones.id_obra == id_obra)
                .order_by(col(ObrasAsignaciones.id_asignacion).desc())
            ).all()
        )
        return [
            AsignacionObraService._enriquecer_asignacion(session, a) for a in asignaciones
        ]
    # ========================================================
    # DESVINCULACIÓN DE UN USUARIO DE UNA OBRA
    # ========================================================
    # Finaliza la participación de un usuario operativo en una obra.
    # Recupera la asignación, la obra y los datos del usuario involucrado.
    # Actualiza la fecha de finalización de la asignación y cambia el estado
    # de la obra a ALERTA_VACANTE_OPERATIVA cuando se encuentra el catálogo.
    # Finalmente, guarda los cambios, registra la baja en auditoría y devuelve
    # un mensaje con la alerta del rol que requiere un suplente.
    @staticmethod
    def desvincular_usuario_de_obra(
        session: Session, id_asignacion: int, admin_actual: Usuarios, ip_origen: str
    ) -> dict:
        """Desvincula un usuario operativo de la obra y marca ALERTA_VACANTE_OPERATIVA."""
        asig = session.get(ObrasAsignaciones, id_asignacion)
        if not asig:
            raise HTTPException(status_code=404, detail="Asignación no encontrada.")

        obra = session.get(Obras, asig.id_obra)
        usuario = session.get(Usuarios, asig.id_usuario)
        rol_nombre = usuario.rol.nombre.upper() if usuario and usuario.rol else "OPERATIVO"

        hoy = date.today()
        asig.fecha_fin_asignacion = (
            hoy if hoy >= asig.fecha_inicio_asignacion else asig.fecha_inicio_asignacion
        )
        session.add(asig)

        est_vacante = obtener_estatus_por_clave(
            session, "OBRA", "ALERTA_VACANTE_OPERATIVA", obligatorio=False
        )
        if obra and est_vacante:
            obra.id_estatus = est_vacante.id_estatus
            session.add(obra)

        session.commit()

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=admin_actual.id_usuario,
            id_obra=asig.id_obra,
            tipo_accion="VACANTE",
            accion_ejecutada="DESVINCULACION_PERSONAL_OBRA",
            descripcion=f"Baja en obra {asig.id_obra} de {rol_nombre} ({usuario.correo if usuario else ''})",
            ip_origen=ip_origen,
        )

        return {
            "mensaje": "Usuario desvinculado de la obra (RN-ADM-03.4).",
            "id_obra": asig.id_obra,
            "estado_obra": "ALERTA_VACANTE_OPERATIVA",
            "alerta_sistema": f"Requiere suplente de: {rol_nombre}",
        }
    # ========================================================
    # EJECUCIÓN DE RELEVO OPERATIVO
    # ========================================================
    # Sustituye a un integrante del equipo operativo por otro usuario activo
    # que tenga exactamente el mismo rol.
    # Finaliza la asignación del usuario saliente y registra una nueva
    # asignación para el usuario entrante, conservando el historial.
    # Después evalúa nuevamente las condiciones de activación de la obra,
    # registra el movimiento en auditoría y devuelve los datos del relevo.
    @staticmethod
    def ejecutar_relevo_operativo(
        session: Session,
        relevo_in: models.RelevoOperativoCreate,
        admin_actual: Usuarios,
        ip_origen: str,
    ) -> dict:
        """Ejecuta el relevo histórico de un perfil operativo por otro usuario activo del mismo rol."""
        obra = session.get(Obras, relevo_in.id_obra)
        if not obra:
            raise HTTPException(status_code=404, detail="Obra no encontrada.")

        u_saliente = session.get(Usuarios, relevo_in.id_usuario_saliente)
        u_entrante = session.get(Usuarios, relevo_in.id_usuario_entrante)
        if not u_saliente or not u_entrante or not u_entrante.activo:
            raise HTTPException(
                status_code=400,
                detail="Verifique que ambos usuarios existan y el entrante esté activo.",
            )

        if u_saliente.id_rol_usuario != u_entrante.id_rol_usuario:
            raise HTTPException(
                status_code=400,
                detail="El usuario entrante debe poseer exactamente el mismo rol que el usuario saliente.",
            )

        asig_saliente = session.exec(
            select(ObrasAsignaciones)
            .where(
                ObrasAsignaciones.id_obra == relevo_in.id_obra,
                ObrasAsignaciones.id_usuario == relevo_in.id_usuario_saliente,
            )
            .order_by(col(ObrasAsignaciones.id_asignacion).desc())
        ).first()

        if not asig_saliente:
            raise HTTPException(
                status_code=404,
                detail="No se encontró asignación del usuario saliente en esta obra.",
            )

        asig_saliente.fecha_fin_asignacion = max(
            relevo_in.fecha_relevo, asig_saliente.fecha_inicio_asignacion
        )
        session.add(asig_saliente)

        nueva_asig = ObrasAsignaciones(
            id_obra=obra.id_obra,
            id_usuario=u_entrante.id_usuario,
            fecha_inicio_asignacion=relevo_in.fecha_relevo,
            fecha_fin_asignacion=max(obra.fecha_fin, relevo_in.fecha_relevo),
        )
        session.add(nueva_asig)
        session.commit()
        session.refresh(nueva_asig)

        estado_obra = AsignacionObraService.evaluar_activacion_obra(session, obra.id_obra)

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=admin_actual.id_usuario,
            id_obra=obra.id_obra,
            tipo_accion="RELEVO",
            accion_ejecutada="RELEVO_PERSONAL_OPERATIVO",
            descripcion=(
                f"Relevo en Obra {obra.id_obra}: Sale {u_saliente.correo} -> Entra {u_entrante.correo}"
            ),
            ip_origen=ip_origen,
        )

        return {
            "mensaje": "Relevo operativo ejecutado exitosamente (RN-ADM-03.5 a RN-ADM-03.7).",
            "id_obra": obra.id_obra,
            "usuario_saliente": u_saliente.nombre_completo,
            "usuario_entrante": u_entrante.nombre_completo,
            "fecha_corte_historico": relevo_in.fecha_relevo,
            "estado_actual_obra": estado_obra,
        }
