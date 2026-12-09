"""Servicio de dictamen técnico del Supervisor, plazos de 15 días y autorización de pago.

Contexto del módulo:
    Gestiona el flujo de revisión de estimaciones (`RF-SUP-01`, `RF-SUP-06`, `RF-RES-03`):
    dictamen `APROBADA`/`RECHAZADA` con firma electrónica SAT, candado estricto `HTTP 409`
    cuando el avance financiero excede el físico real, alertas de plazo (10-14 y 15+ días)
    y autorización de pago por parte del Residente.

Clases contenidas:
    - `RevisionEstimacionService`: `dictaminar_estimacion`, `autorizar_pago_residente`,
      `consultar_por_estimacion` y `consultar_alertas_plazo_15_dias`.
"""

from datetime import date
from decimal import Decimal
from typing import List
from fastapi import HTTPException, status
from sqlmodel import Session, col, select

from app.core.domain_helpers import (
    obtener_advertencias_calidad_obra,
    obtener_estatus_id,
    redondear_2,
)
from app.core.security import revalidar_credenciales_y_firmar_sat
from app.models_base import (
    CatEstatus,
    Contratos,
    Estimaciones,
    Obras,
    RevisionEstimaciones,
    Usuarios,
)
from app.modules.obras_contratos.service import DirectivoFiniquitoService
from app.modules.usuarios_accesos.service import AuditoriaService
from . import models
from .estimacion_service import EstimacionService


class RevisionEstimacionService:
    """Gestiona revisión técnica, candado físico-financiero, alertas de 15 días y autorización de pago."""

    @staticmethod
    def obtener_advertencias_calidad(session: Session, id_obra: int) -> List[str]:
        """Lista advertencias informativas por ensayos de laboratorio dictaminados como RECHAZADO."""
        return obtener_advertencias_calidad_obra(session, id_obra)

    @staticmethod
    def _obra_tiene_ensayo_rechazado(session: Session, id_obra: int) -> bool:
        """Indica si la obra presenta alguna advertencia por ensayos de laboratorio rechazados."""
        return len(obtener_advertencias_calidad_obra(session, id_obra)) > 0

    @staticmethod
    def dictaminar_estimacion(
        session: Session,
        id_estimacion: int,
        dictamen_in: models.DictamenRevisionInput,
        supervisor: Usuarios,
        ip_origen: str,
    ) -> models.RevisionEstimacionPublic:
        """Emite dictamen APROBADA o RECHAZADA con firma SAT del Supervisor y validación del candado presupuestal."""
        estimacion = EstimacionService.obtener_por_id(session, id_estimacion)
        cat_est = session.get(CatEstatus, estimacion.id_estatus)
        if not cat_est or cat_est.clave != "EN_REVISION":
            raise HTTPException(
                status_code=400,
                detail="La estimación debe estar en estado EN_REVISION para emitir dictamen.",
            )

        # La firma vincula el dictamen con el identificador y la versión revisada.
        sello = revalidar_credenciales_y_firmar_sat(
            correo_confirmacion=dictamen_in.correo_confirmacion,
            password_confirmacion=dictamen_in.password_confirmacion,
            usuario=supervisor,
            entidad="REVISION_ESTIMACION",
            id_referencia=id_estimacion,
            cadena_original=(
                f"REVISION-EST:{id_estimacion}-V{estimacion.version_subsanacion}-"
                f"DICTAMEN:{dictamen_in.estatus_dictamen}"
            ),
        )

        revision = session.exec(
            select(RevisionEstimaciones).where(
                RevisionEstimaciones.id_estimacion == id_estimacion,
                RevisionEstimaciones.version_revisada == estimacion.version_subsanacion,
            )
        ).first()
        if not revision:
            id_pend = obtener_estatus_id(session, "REVISION", "PENDIENTE")
            revision = RevisionEstimaciones(
                id_estimacion=id_estimacion,
                id_supervisor=supervisor.id_usuario,
                id_estatus_revision=id_pend,
                version_revisada=estimacion.version_subsanacion,
                fecha_recepcion=estimacion.fecha_presentacion,
            )

        # El rechazo requiere una observación detallada y deja el monto autorizado en cero.
        if dictamen_in.estatus_dictamen == "RECHAZADA":
            if (
                not dictamen_in.observaciones_rechazo
                or not dictamen_in.observaciones_rechazo.strip()
            ):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="RN-SUP-02.3: Es obligatorio capturar el motivo detallado en 'observaciones_rechazo'.",
                )
            revision.id_supervisor = supervisor.id_usuario
            revision.id_estatus_revision = obtener_estatus_id(session, "REVISION", "RECHAZADA")
            revision.fecha_autorizacion = date.today()
            revision.observaciones_rechazo = dictamen_in.observaciones_rechazo
            revision.monto_autorizado_neto = Decimal("0.00")
            revision.sello_firma_supervisor = sello

            estimacion.id_estatus = obtener_estatus_id(session, "ESTIMACION", "RECHAZADA")
            session.add(revision)
            session.add(estimacion)
            session.commit()
            session.refresh(revision)

            AuditoriaService.registrar_evento(
                session=session,
                id_usuario=supervisor.id_usuario,
                id_obra=estimacion.id_obra,
                tipo_accion="RECHAZO",
                accion_ejecutada=f"RECHAZO_ESTIMACION_{id_estimacion}_V{estimacion.version_subsanacion}",
                descripcion=f"Rechazo técnico de estimación #{estimacion.numero_estimacion}: {dictamen_in.observaciones_rechazo}",
                ip_origen=ip_origen,
            )
            advertencias_cal = obtener_advertencias_calidad_obra(session, estimacion.id_obra)
            advertencia_resumen = (
                "ADVERTENCIA (RN-SUP-03.3): La obra cuenta con pruebas de laboratorio dictaminadas como RECHAZADO."
                if advertencias_cal
                else None
            )
            session.refresh(revision)
            return models.RevisionEstimacionPublic(
                **revision.model_dump(),
                clave_estatus_revision="RECHAZADA",
                advertencia_calidad=advertencia_resumen,
                advertencias_calidad=advertencias_cal,
            )

        monto_aut_neto = (
            redondear_2(dictamen_in.monto_autorizado_neto)
            if dictamen_in.monto_autorizado_neto is not None
            else estimacion.monto_neto
        )
        if monto_aut_neto > estimacion.monto_neto:
            raise HTTPException(
                status_code=400,
                detail="El monto autorizado neto no puede ser mayor al monto neto solicitado en la estimación.",
            )

        obra = session.get(Obras, estimacion.id_obra)
        if not obra:
            raise HTTPException(status_code=404, detail="Obra no encontrada.")

        pct_fisico_real = DirectivoFiniquitoService.obtener_ultimo_avance_fisico(
            session, obra.id_obra
        )
        id_rev_aprob = obtener_estatus_id(session, "REVISION", "APROBADA")
        revs_aprob_previas = list(
            session.exec(
                select(RevisionEstimaciones)
                .join(Estimaciones)
                .where(
                    Estimaciones.id_obra == obra.id_obra,
                    RevisionEstimaciones.id_estatus_revision == id_rev_aprob,
                    col(RevisionEstimaciones.id_estimacion) != id_estimacion,
                )
            ).all()
        )
        # Sumar los montos netos previamente aprobados (sin contar esta estimación) y el nuevo monto.
        acumulado_financiero = (
            sum((r.monto_autorizado_neto for r in revs_aprob_previas), Decimal("0.00"))
            + monto_aut_neto
        )
        nuevo_pct_fin = redondear_2(
            (acumulado_financiero / obra.presupuesto_total) * Decimal("100.00")
        )

        # Candado físico-financiero: impedir autorizar un porcentaje financiero superior al físico.
        if nuevo_pct_fin > pct_fisico_real:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Violación de control presupuestal: El avance financiero no puede superar al avance físico real ejecutado",
            )

        revision.id_supervisor = supervisor.id_usuario
        revision.id_estatus_revision = id_rev_aprob
        revision.fecha_autorizacion = date.today()
        revision.monto_autorizado_neto = monto_aut_neto
        revision.sello_firma_supervisor = sello

        estimacion.id_estatus = obtener_estatus_id(session, "ESTIMACION", "APROBADA")
        estimacion.monto_neto = monto_aut_neto

        session.add(revision)
        session.add(estimacion)
        session.commit()
        session.refresh(revision)

        DirectivoFiniquitoService.registrar_corte_avance(
            session=session,
            id_obra=obra.id_obra,
            porcentaje_fisico_nuevo=pct_fisico_real,
            fecha_corte=date.today(),
        )

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=supervisor.id_usuario,
            id_obra=estimacion.id_obra,
            tipo_accion="FIRMA",
            accion_ejecutada=f"APROBACION_ESTIMACION_{id_estimacion}_V{estimacion.version_subsanacion}",
            descripcion=f"Aprobación técnica de estimación #{estimacion.numero_estimacion} por ${monto_aut_neto:,.2f}",
            ip_origen=ip_origen,
        )

        advertencias_cal = obtener_advertencias_calidad_obra(session, obra.id_obra)
        advertencia = (
            "ADVERTENCIA (RN-SUP-03.3): La obra cuenta con pruebas de laboratorio dictaminadas como RECHAZADO."
            if advertencias_cal
            else None
        )

        session.refresh(revision)
        return models.RevisionEstimacionPublic(
            **revision.model_dump(),
            clave_estatus_revision="APROBADA",
            advertencia_calidad=advertencia,
            advertencias_calidad=advertencias_cal,
        )

    @staticmethod
    def consultar_por_estimacion(
        session: Session, id_estimacion: int
    ) -> List[models.RevisionEstimacionPublic]:
        """Consulta el historial de revisiones y advertencias de calidad de una estimación."""
        est_obj = session.get(Estimaciones, id_estimacion)
        advertencias_cal = (
            obtener_advertencias_calidad_obra(session, est_obj.id_obra) if est_obj else []
        )
        advertencia_resumen = (
            "ADVERTENCIA (RN-SUP-03.3): La obra cuenta con pruebas de laboratorio dictaminadas como RECHAZADO."
            if advertencias_cal
            else None
        )
        revs = list(
            session.exec(
                select(RevisionEstimaciones)
                .where(RevisionEstimaciones.id_estimacion == id_estimacion)
                .order_by(col(RevisionEstimaciones.version_revisada).asc())
            ).all()
        )
        resultado: List[models.RevisionEstimacionPublic] = []
        for r in revs:
            est = session.get(CatEstatus, r.id_estatus_revision)
            resultado.append(
                models.RevisionEstimacionPublic(
                    **r.model_dump(),
                    clave_estatus_revision=est.clave if est else None,
                    advertencia_calidad=advertencia_resumen,
                    advertencias_calidad=advertencias_cal,
                )
            )
        return resultado

    @staticmethod
    def consultar_alertas_plazo_15_dias(
        session: Session, id_obra: int
    ) -> List[models.AlertaPlazoRevisionPublic]:
        """Evalúa revisiones pendientes frente al plazo legal de 15 días naturales (RF-SUP-06)."""
        hoy = date.today()
        id_pend = obtener_estatus_id(session, "REVISION", "PENDIENTE")
        pendientes = list(
            session.exec(
                select(RevisionEstimaciones)
                .join(Estimaciones)
                .where(
                    Estimaciones.id_obra == id_obra,
                    RevisionEstimaciones.id_estatus_revision == id_pend,
                    col(RevisionEstimaciones.fecha_autorizacion).is_(None),
                )
            ).all()
        )

        alertas: List[models.AlertaPlazoRevisionPublic] = []
        for r in pendientes:
            est = session.get(Estimaciones, r.id_estimacion)
            dias = (hoy - r.fecha_recepcion).days
            # Semáforo: verde antes de 10 días, amarillo desde 10 y rojo desde 15 días.
            restantes = 15 - dias
            if dias >= 15:
                nivel = "CRITICA_VENCIDA (ROJA)"
                msg = f"Plazo legal de 15 días naturales VENCIDO ({dias} días transcurridos sin dictamen)."
            elif dias >= 10:
                nivel = "PREVENTIVA (AMARILLA)"
                msg = f"Alerta preventiva: Restan {restantes} días naturales para vencer el plazo legal de 15 días."
            else:
                nivel = "EN_PLAZO (VERDE)"
                msg = f"En plazo legal ({dias} días transcurridos, {restantes} restantes)."

            alertas.append(
                models.AlertaPlazoRevisionPublic(
                    id_revision=r.id_revision,
                    id_estimacion=r.id_estimacion,
                    id_obra=id_obra,
                    numero_estimacion=est.numero_estimacion if est else 0,
                    version_revisada=r.version_revisada,
                    fecha_recepcion=r.fecha_recepcion,
                    dias_transcurridos=dias,
                    dias_restantes_plazo_15=restantes,
                    nivel_alerta=nivel,
                    mensaje=msg,
                )
            )
        return alertas

    @staticmethod
    def autorizar_pago_residente(
        session: Session,
        id_estimacion: int,
        aut_in: models.AutorizacionPagoInput,
        residente: Usuarios,
        ip_origen: str,
    ) -> models.EstimacionPublic:
        """Autoriza a pago una estimación aprobada validando firma SAT, techo contractual y candado físico."""
        estimacion = EstimacionService.obtener_por_id(session, id_estimacion)
        cat_est = session.get(CatEstatus, estimacion.id_estatus)
        if not cat_est or cat_est.clave != "APROBADA":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="RF-RES-03: La estimación debe contar con dictamen APROBADA por el Supervisor antes de autorizar su pago.",
            )

        revalidar_credenciales_y_firmar_sat(
            correo_confirmacion=aut_in.correo_confirmacion,
            password_confirmacion=aut_in.password_confirmacion,
            usuario=residente,
            entidad="AUTORIZACION_PAGO_ESTIMACION",
            id_referencia=id_estimacion,
            cadena_original=(
                f"AUTORIZACION-PAGO-EST:{id_estimacion}-OBRA:{estimacion.id_obra}-"
                f"NETO:{estimacion.monto_neto}"
            ),
        )

        obra = session.get(Obras, estimacion.id_obra)
        if not obra:
            raise HTTPException(status_code=404, detail="Obra no encontrada.")
        contrato = session.exec(
            select(Contratos).where(Contratos.id_obra == obra.id_obra)
        ).first()
        techo = contrato.monto_contrato if contrato else obra.presupuesto_total

        id_rev_aprob = obtener_estatus_id(session, "REVISION", "APROBADA")
        revs_aprob = list(
            session.exec(
                select(RevisionEstimaciones)
                .join(Estimaciones)
                .where(
                    Estimaciones.id_obra == obra.id_obra,
                    RevisionEstimaciones.id_estatus_revision == id_rev_aprob,
                )
            ).all()
        )
        # Comprobar que los montos aprobados no superen el techo del contrato o presupuesto.
        acumulado_neto = sum((r.monto_autorizado_neto for r in revs_aprob), Decimal("0.00"))
        if acumulado_neto > techo:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"RN-RES-03.1: El monto autorizado acumulado (${acumulado_neto:,.2f}) excede el techo contractual (${techo:,.2f}).",
            )

        metricas = DirectivoFiniquitoService.calcular_avances_obra(session, obra)
        if metricas["pct_fin_real"] > metricas["pct_fisico_real"]:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Violación de control presupuestal: El avance financiero no puede superar al avance físico real ejecutado",
            )

        estimacion.id_estatus = obtener_estatus_id(session, "ESTIMACION", "AUTORIZADA_PAGO")
        session.add(estimacion)
        session.commit()
        session.refresh(estimacion)

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=residente.id_usuario,
            id_obra=estimacion.id_obra,
            tipo_accion="AUTORIZACION",
            accion_ejecutada=f"AUTORIZACION_PAGO_ESTIMACION_{id_estimacion}",
            descripcion=f"Autorización de pago por Residente para estimación #{estimacion.numero_estimacion}",
            ip_origen=ip_origen,
        )
        return EstimacionService._enriquecer_estimacion(session, estimacion)
