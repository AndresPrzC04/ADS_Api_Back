"""Servicio de administracion de reportes de supervision, seguimiento de incidentes y control
   calidad de las obras.

Contexto del módulo:
    Gestiona la informacion de los reportes diarios de supervisión, incluyendo su creacion,
    actualizacion, envio y firma electronica.
    Tambien controla el seguimiento de incidentes y el registro de resultados de pruebas de
    laboratorio.
    Aplica validaciones sobre el avance fisico reportado, los estados de los registros, las
    evidencias adjuntas y los dictamenes de calidad para mantener la informacion consistente.

Clases contenidas:
    - `SupervisionCalidadService`: Gestión de reportes diarios, estatus de incidentes y
      registro/consulta de ensayos de control de calidad.
"""

from datetime import datetime, timezone
from decimal import Decimal
from typing import List
from fastapi import HTTPException, status
from sqlmodel import Session, col, func, select

from app.core.domain_helpers import (
    obtener_advertencias_calidad_obra,
    obtener_estatus_id,
    obtener_estatus_por_clave,
    verificar_obra_en_ejecucion,
)
from app.core.security import (
    revalidar_credenciales_y_firmar_sat,
    validar_formato_y_tamano_archivo,
)
from app.models_base import (
    AvancesFisicos,
    CatEstatus,
    CatTipoEnsayo,
    ControlCalidadPruebas,
    EvidenciaAdjunta,
    ObraConceptos,
    ReporteDiarioSupervision,
    ReporteIncidentes,
    Usuarios,
)
from app.modules.obras_contratos.service import DirectivoFiniquitoService
from app.modules.usuarios_accesos.service import AuditoriaService
from . import models

ORDEN_ESTATUS_INCIDENTE = {
    "CREADO": 0,
    "EMITIDO": 1,
    "ATENDIDO": 2,
}


class SupervisionCalidadService:
    """Gestiona reportes diarios de supervisión, incidentes y pruebas de control de calidad (RF-SUP-03, RF-SUP-04)."""

    @staticmethod
    def _obtener_estatus_reporte_id(session: Session, clave: str) -> int:
        return obtener_estatus_id(
            session,
            "REPORTE",
            clave,
            detalle_faltante=f"Estatus de reporte (REPORTE: {clave}) no encontrado en Cat_Estatus.",
        )

    @staticmethod
    def _obtener_estatus_incidente_id(session: Session, clave: str) -> int:
        clave_norm = clave.strip().upper()
        return obtener_estatus_id(
            session,
            "INCIDENTE",
            clave_norm,
            detalle_faltante=f"Estatus de incidente (INCIDENTE: {clave_norm}) no encontrado en Cat_Estatus.",
        )

    @staticmethod
    def _obtener_ultimo_avance_financiero(session: Session, id_obra: int) -> Decimal:
        ultimo = session.exec(
            select(AvancesFisicos)
            .where(AvancesFisicos.id_obra == id_obra)
            .order_by(col(AvancesFisicos.id_avance).desc())
        ).first()
        return ultimo.porcentaje_financiero_real if ultimo else Decimal("0.00")

    @staticmethod
    def _enriquecer_incidente(
        session: Session, inc: ReporteIncidentes
    ) -> models.ReporteIncidentePublic:
        est = session.get(CatEstatus, inc.id_estatus_incidente)
        return models.ReporteIncidentePublic(
            id_incidente=inc.id_incidente,
            id_reporte=inc.id_reporte,
            id_estatus_incidente=inc.id_estatus_incidente,
            clave_estatus=est.clave if est else "CREADO",
            suceso=inc.suceso,
            accion_solucion=inc.accion_solucion,
        )

    @staticmethod
    def _sincronizar_incidentes(
        session: Session,
        id_reporte: int,
        incidentes_in: List[models.ReporteIncidenteInput],
    ) -> None:
        existentes = list(
            session.exec(
                select(ReporteIncidentes).where(ReporteIncidentes.id_reporte == id_reporte)
            ).all()
        )
        for inc_prev in existentes:
            session.delete(inc_prev)
        session.flush()

        for item in incidentes_in:
            suceso_norm = item.suceso.strip()
            if not suceso_norm:
                continue
            id_est_inc = SupervisionCalidadService._obtener_estatus_incidente_id(
                session, item.clave_estatus
            )
            nuevo_inc = ReporteIncidentes(
                id_reporte=id_reporte,
                id_estatus_incidente=id_est_inc,
                suceso=suceso_norm,
                accion_solucion=item.accion_solucion.strip() if item.accion_solucion else None,
            )
            session.add(nuevo_inc)

    @staticmethod
    def _enriquecer_reporte(
        session: Session,
        reporte: ReporteDiarioSupervision,
        advertencia_calidad: str | None = None,
    ) -> models.ReporteDiarioSupervisionPublic:
        est = session.get(CatEstatus, reporte.id_estatus_reporte)
        clave_est = est.clave if est else "BORRADOR"
        evidencias = list(
            session.exec(
                select(EvidenciaAdjunta).where(EvidenciaAdjunta.id_reporte == reporte.id_reporte)
            ).all()
        )
        incidentes = list(
            session.exec(
                select(ReporteIncidentes)
                .where(ReporteIncidentes.id_reporte == reporte.id_reporte)
                .order_by(col(ReporteIncidentes.id_incidente).asc())
            ).all()
        )
        pct_financiero_actual = SupervisionCalidadService._obtener_ultimo_avance_financiero(
            session, reporte.id_obra
        )
        advertencias_calidad = obtener_advertencias_calidad_obra(session, reporte.id_obra)
        adv_unica = advertencia_calidad
        if adv_unica is None and advertencias_calidad:
            adv_unica = (
                "ADVERTENCIA (RN-SUP-03.3): Esta obra cuenta con ensayos de laboratorio dictaminados como RECHAZADO."
            )
        return models.ReporteDiarioSupervisionPublic(
            id_reporte=reporte.id_reporte,
            id_obra=reporte.id_obra,
            id_supervisor=reporte.id_supervisor,
            fecha_reporte=reporte.fecha_reporte,
            id_estatus_reporte=reporte.id_estatus_reporte,
            estatus_reporte=clave_est,
            actividades_realizadas=reporte.actividades_realizadas,
            clima=reporte.clima,
            horas_lluvia=reporte.horas_lluvia,
            maquinaria_cantidad=reporte.maquinaria_cantidad,
            equipo_cantidad=reporte.equipo_cantidad,
            personal_cantidad=reporte.personal_cantidad,
            porcentaje_avance_reportado=reporte.porcentaje_avance_reportado,
            porcentaje_financiero_actual=pct_financiero_actual,
            firmado=(clave_est == "FIRMADO"),
            sello_digital=reporte.sello_digital,
            fecha_envio=reporte.fecha_envio,
            fecha_firma=reporte.fecha_firma,
            incidentes=[
                SupervisionCalidadService._enriquecer_incidente(session, inc)
                for inc in incidentes
            ],
            evidencias=[models.EvidenciaAdjuntaPublic(**e.model_dump()) for e in evidencias],
            advertencia_calidad=adv_unica,
            advertencias_calidad=advertencias_calidad,
        )

    @staticmethod
    def _validar_progresividad_avance(
        session: Session, id_obra: int, porcentaje_nuevo: Decimal
    ) -> None:
        ultimo_avance = DirectivoFiniquitoService.obtener_ultimo_avance_fisico(session, id_obra)
        if porcentaje_nuevo < ultimo_avance:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Inconsistencia de avance físico: El avance por registrar ({porcentaje_nuevo}%) "
                    f"no puede ser menor al último avance registrado previamente ({ultimo_avance}%)."
                ),
            )
        if porcentaje_nuevo < Decimal("0.00") or porcentaje_nuevo > Decimal("100.00"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El porcentaje de avance físico debe encontrarse en el rango de 0.00% a 100.00%.",
            )

    @staticmethod
    def obtener_advertencias_calidad(session: Session, id_obra: int) -> List[str]:
        """Lista advertencias informativas por ensayos de laboratorio dictaminados como RECHAZADO."""
        return obtener_advertencias_calidad_obra(session, id_obra)

    @staticmethod
    def _obra_tiene_ensayos_rechazados(session: Session, id_obra: int) -> bool:
        return len(obtener_advertencias_calidad_obra(session, id_obra)) > 0

    @staticmethod
    def crear_reporte_borrador(
        session: Session,
        reporte_in: models.ReporteDiarioSupervisionCreate,
        supervisor: Usuarios,
    ) -> models.ReporteDiarioSupervisionPublic:
        """Crea un reporte diario de supervisión en estado BORRADOR (RF-SUP-03)."""
        obra = verificar_obra_en_ejecucion(
            session,
            reporte_in.id_obra,
            mensaje_error="RF-SUP-03: La obra debe estar EN_EJECUCION para crear reportes diarios.",
        )

        existente = session.exec(
            select(ReporteDiarioSupervision).where(
                ReporteDiarioSupervision.id_obra == reporte_in.id_obra,
                ReporteDiarioSupervision.fecha_reporte == reporte_in.fecha_reporte,
            )
        ).first()
        if existente:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"RN-SUP-03.2: Ya existe un reporte de supervisión para la obra en la fecha {reporte_in.fecha_reporte}.",
            )

        if reporte_in.porcentaje_avance_reportado is not None:
            SupervisionCalidadService._validar_progresividad_avance(
                session, obra.id_obra, reporte_in.porcentaje_avance_reportado
            )

        id_est_borrador = SupervisionCalidadService._obtener_estatus_reporte_id(
            session, "BORRADOR"
        )
        nuevo = ReporteDiarioSupervision(
            id_obra=reporte_in.id_obra,
            id_supervisor=supervisor.id_usuario,
            id_estatus_reporte=id_est_borrador,
            fecha_reporte=reporte_in.fecha_reporte,
            actividades_realizadas=reporte_in.actividades_realizadas,
            clima=reporte_in.clima,
            horas_lluvia=(
                reporte_in.horas_lluvia
                if reporte_in.horas_lluvia is not None
                else Decimal("0.00")
            ),
            maquinaria_cantidad=reporte_in.maquinaria_cantidad or 0,
            equipo_cantidad=reporte_in.equipo_cantidad or 0,
            personal_cantidad=reporte_in.personal_cantidad or 0,
            porcentaje_avance_reportado=reporte_in.porcentaje_avance_reportado,
            sello_digital=None,
        )
        session.add(nuevo)
        session.flush()
        if reporte_in.incidentes:
            SupervisionCalidadService._sincronizar_incidentes(
                session, nuevo.id_reporte, reporte_in.incidentes
            )
        session.commit()
        session.refresh(nuevo)
        return SupervisionCalidadService._enriquecer_reporte(session, nuevo)

    @staticmethod
    def actualizar_reporte(
        session: Session,
        id_reporte: int,
        reporte_in: models.ReporteDiarioSupervisionUpdate,
    ) -> models.ReporteDiarioSupervisionPublic:
        """Modifica un reporte diario en BORRADOR o ENVIADO mientras aún no esté firmado."""
        reporte = session.get(ReporteDiarioSupervision, id_reporte)
        if not reporte:
            raise HTTPException(status_code=404, detail="Reporte de supervisión no encontrado.")

        est_actual = session.get(CatEstatus, reporte.id_estatus_reporte)
        if est_actual and est_actual.clave == "FIRMADO":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="RN-SUP-03.4 / RNF-SEG-02: El reporte ya fue firmado electrónicamente y es inmutable.",
            )

        if reporte_in.porcentaje_avance_reportado is not None:
            SupervisionCalidadService._validar_progresividad_avance(
                session, reporte.id_obra, reporte_in.porcentaje_avance_reportado
            )

        datos = reporte_in.model_dump(exclude_unset=True)
        datos.pop("incidentes", None)
        no_nulos_default = {
            "horas_lluvia": Decimal("0.00"),
            "maquinaria_cantidad": 0,
            "equipo_cantidad": 0,
            "personal_cantidad": 0,
        }
        for campo, valor in datos.items():
            if campo in no_nulos_default and valor is None:
                valor = no_nulos_default[campo]
            setattr(reporte, campo, valor)

        session.add(reporte)
        if reporte_in.incidentes is not None:
            SupervisionCalidadService._sincronizar_incidentes(
                session, reporte.id_reporte, reporte_in.incidentes
            )
        session.commit()
        session.refresh(reporte)
        return SupervisionCalidadService._enriquecer_reporte(session, reporte)

    @staticmethod
    def _validar_minimo_evidencias_reporte(session: Session, id_reporte: int) -> None:
        total_fotos = session.exec(
            select(func.count(col(EvidenciaAdjunta.id_evidencia))).where(
                EvidenciaAdjunta.id_reporte == id_reporte
            )
        ).one()
        if total_fotos < 5:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "El reporte diario de supervisión requiere mínimo 5 fotografías en Evidencia_Adjunta "
                    f"antes de enviarse o firmarse (actuales: {total_fotos})."
                ),
            )

    @staticmethod
    def enviar_reporte(
        session: Session, id_reporte: int
    ) -> models.ReporteDiarioSupervisionPublic:
        """Valida campos obligatorios y 5 fotografías mínimas para transitar el reporte a ENVIADO."""
        reporte = session.get(ReporteDiarioSupervision, id_reporte)
        if not reporte:
            raise HTTPException(status_code=404, detail="Reporte de supervisión no encontrado.")

        est_actual = session.get(CatEstatus, reporte.id_estatus_reporte)
        if est_actual and est_actual.clave == "FIRMADO":
            raise HTTPException(status_code=400, detail="Este reporte ya fue firmado y cerrado.")

        faltantes = []
        if not reporte.actividades_realizadas or not reporte.actividades_realizadas.strip():
            faltantes.append("actividades_realizadas")
        if not reporte.clima or not reporte.clima.strip():
            faltantes.append("clima")
        if reporte.porcentaje_avance_reportado is None:
            faltantes.append("porcentaje_avance_reportado")
        if reporte.personal_cantidad is None or reporte.personal_cantidad <= 0:
            faltantes.append("personal_cantidad")

        if faltantes:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"RN-SUP-03.4: Para enviar el reporte debe completar los campos obligatorios: {', '.join(faltantes)}.",
            )

        SupervisionCalidadService._validar_minimo_evidencias_reporte(session, reporte.id_reporte)

        if reporte.porcentaje_avance_reportado is not None:
            SupervisionCalidadService._validar_progresividad_avance(
                session, reporte.id_obra, reporte.porcentaje_avance_reportado
            )

        reporte.id_estatus_reporte = SupervisionCalidadService._obtener_estatus_reporte_id(
            session, "ENVIADO"
        )
        reporte.fecha_envio = datetime.now(timezone.utc)
        session.add(reporte)
        session.commit()
        session.refresh(reporte)
        return SupervisionCalidadService._enriquecer_reporte(session, reporte)

    @staticmethod
    def actualizar_estatus_incidente(
        session: Session,
        id_incidente: int,
        estatus_in: models.ReporteIncidenteEstatusUpdate,
    ) -> models.ReporteIncidentePublic:
        """Avanza el semáforo de un incidente de reporte (CREADO -> EMITIDO -> ATENDIDO)."""
        inc = session.get(ReporteIncidentes, id_incidente)
        if not inc:
            raise HTTPException(status_code=404, detail="Incidente de reporte no encontrado.")

        est_actual = session.get(CatEstatus, inc.id_estatus_incidente)
        clave_actual = est_actual.clave if est_actual else "CREADO"
        nueva_clave = estatus_in.clave_estatus.upper()

        orden_actual = ORDEN_ESTATUS_INCIDENTE.get(clave_actual, 0)
        orden_nuevo = ORDEN_ESTATUS_INCIDENTE.get(nueva_clave, 0)
        if orden_nuevo < orden_actual:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Transición de estatus inválida para el incidente: no se puede retroceder "
                    f"de '{clave_actual}' a '{nueva_clave}' (flujo: CREADO -> EMITIDO -> ATENDIDO)."
                ),
            )

        inc.id_estatus_incidente = SupervisionCalidadService._obtener_estatus_incidente_id(
            session, nueva_clave
        )
        if estatus_in.accion_solucion is not None:
            inc.accion_solucion = estatus_in.accion_solucion.strip() or None

        session.add(inc)
        session.commit()
        session.refresh(inc)
        return SupervisionCalidadService._enriquecer_incidente(session, inc)

    @staticmethod
    def firmar_reporte(
        session: Session,
        id_reporte: int,
        firma_in: models.ReporteDiarioFirmaInput,
        supervisor: Usuarios,
        ip_origen: str,
    ) -> models.ReporteDiarioSupervisionPublic:
        """Firma electrónicamente un reporte ENVIADO y registra el corte oficial en Avances_Fisicos."""
        reporte = session.get(ReporteDiarioSupervision, id_reporte)
        if not reporte:
            raise HTTPException(status_code=404, detail="Reporte de supervisión no encontrado.")

        est_actual = session.get(CatEstatus, reporte.id_estatus_reporte)
        clave_actual = est_actual.clave if est_actual else ""
        if clave_actual == "FIRMADO":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="RNF-SEG-02: Este reporte ya cuenta con firma electrónica y es inmutable.",
            )

        if clave_actual != "ENVIADO":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="RN-SUP-03.4: Debe completar y enviar el reporte (estado ENVIADO) antes de poder firmarlo.",
            )

        if reporte.porcentaje_avance_reportado is None:
            raise HTTPException(
                status_code=400,
                detail="El reporte debe incluir 'porcentaje_avance_reportado' antes de firmarse.",
            )

        SupervisionCalidadService._validar_minimo_evidencias_reporte(session, reporte.id_reporte)

   # Comprobar que el avance fisico reportado cumpla con las condiciones de progresivdad
   # antes de realizar la firma.
        SupervisionCalidadService._validar_progresividad_avance(
            session, reporte.id_obra, reporte.porcentaje_avance_reportado
        )

   # Confirma nuevamente las credenciales del supervisor y solicita la generacion de la firma 
   # electronica mediante SAT.
        sello = revalidar_credenciales_y_firmar_sat(
            correo_confirmacion=firma_in.correo_confirmacion,
            password_confirmacion=firma_in.password_confirmacion,
            usuario=supervisor,
            entidad="REPORTE_DIARIO",
            id_referencia=reporte.id_reporte,
            cadena_original=f"REPORTE-SUP:{reporte.id_reporte}-OBRA:{reporte.id_obra}-FECHA:{reporte.fecha_reporte}",
        )

   # Actualiza el estado del reporte a FIRMADO y almacena la informacion correspondiente a su firma electronica.
        reporte.id_estatus_reporte = SupervisionCalidadService._obtener_estatus_reporte_id(
            session, "FIRMADO"
        )
        reporte.sello_digital = sello
        reporte.fecha_firma = datetime.now(timezone.utc)
        session.add(reporte)
        session.commit()
        session.refresh(reporte)

   # Registra el corte de avance fisico correspondiente al reporte firmado para mantener actualizado el seguimiento de la obra.

        DirectivoFiniquitoService.registrar_corte_avance(
            session=session,
            id_obra=reporte.id_obra,
            porcentaje_fisico_nuevo=reporte.porcentaje_avance_reportado,
            fecha_corte=reporte.fecha_reporte,
            id_reporte=reporte.id_reporte,
        )

   # Registra la operacion de firma en el historial de auditoria para conservar evidencia de la accion realizada
        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=supervisor.id_usuario,
            id_obra=reporte.id_obra,
            tipo_accion="FIRMA",
            accion_ejecutada=f"FIRMA_REPORTE_SUPERVISION_{reporte.id_reporte}",
            descripcion=f"Firma de reporte de supervisión del {reporte.fecha_reporte} con avance {reporte.porcentaje_avance_reportado}%",
            ip_origen=ip_origen,
        )

        advertencia = None
        if SupervisionCalidadService._obra_tiene_ensayos_rechazados(session, reporte.id_obra):
            advertencia = (
                "ADVERTENCIA (RN-SUP-03.3): Esta obra cuenta con ensayos de laboratorio dictaminados como RECHAZADO."
            )

        return SupervisionCalidadService._enriquecer_reporte(
            session, reporte, advertencia_calidad=advertencia
        )

    @staticmethod
    def consultar_reportes_diarios(
        session: Session, id_obra: int, skip: int = 0, limit: int = 20
    ) -> List[models.ReporteDiarioSupervisionPublic]:
        """Consulta paginada de reportes diarios de supervisión de una obra."""
        limit_seguro = min(max(1, limit), 100)
       # Obtiene los reportes correspondientes a la obra, ordenandolos por fecha de registro de forma descendente.
        reportes = list(
            session.exec(
                select(ReporteDiarioSupervision)
                .where(ReporteDiarioSupervision.id_obra == id_obra)
                .order_by(col(ReporteDiarioSupervision.fecha_reporte).desc())
                .offset(max(0, skip))
                .limit(limit_seguro)
            ).all()
        )
        return [SupervisionCalidadService._enriquecer_reporte(session, r) for r in reportes]

    @staticmethod
    def registrar_prueba_calidad(
        session: Session, prueba_in: models.ControlCalidadPruebaCreate
    ) -> models.ControlCalidadPruebaPublic:
        """Registra un resultado de prueba de laboratorio asociado a un concepto de obra (RF-SUP-04)."""
        concepto = session.get(ObraConceptos, prueba_in.id_obra_concepto)
        if not concepto:
            raise HTTPException(status_code=404, detail="Concepto de obra no encontrado.")
   # Verifica que el tipo de ensayo exista y se encuentre activo para permitir su utilizacion en el registro.

        tipo_ensayo = session.get(CatTipoEnsayo, prueba_in.id_tipo_ensayo)
        if not tipo_ensayo or not tipo_ensayo.activo:
            raise HTTPException(
                status_code=404, detail="Tipo de ensayo de laboratorio no válido."
            )
# Verifica que el reporte del laboratorio tenga un formato y tamaño permitidos antes de guardar la informacion.
        validar_formato_y_tamano_archivo(
            prueba_in.url_reporte_laboratorio, (".pdf", ".jpg", ".jpeg", ".png")
        )
# Obtiene el estado correspondiente al dictamen de calidad para relacionarlo con el nuevo registro.
        est_dictamen = obtener_estatus_por_clave(
            session,
            "CALIDAD",
            prueba_in.clave_dictamen.upper(),
            obligatorio=True,
            status_code_faltante=status.HTTP_400_BAD_REQUEST,
            detalle_faltante="Estatus de dictamen de calidad no válido.",
        )
        assert est_dictamen is not None

        nueva = ControlCalidadPruebas(
            id_obra_concepto=prueba_in.id_obra_concepto,
            id_tipo_ensayo=prueba_in.id_tipo_ensayo,
            id_estatus_dictamen=est_dictamen.id_estatus,
            fecha_muestreo=prueba_in.fecha_muestreo,
            valor_obtenido=prueba_in.valor_obtenido,
            url_reporte_laboratorio=prueba_in.url_reporte_laboratorio,
        )
# Guarda el resultado de la prueba en la base de datos y actualiza el registro para devolver la informacion completa.
        session.add(nueva)
        session.commit()
        session.refresh(nueva)

        return models.ControlCalidadPruebaPublic(
            **nueva.model_dump(),
            clave_dictamen=est_dictamen.clave,
        )

    @staticmethod
    def consultar_pruebas_obra(
        session: Session, id_obra: int
    ) -> List[models.ControlCalidadPruebaPublic]:
        """Lista las pruebas de laboratorio registradas para los conceptos de una obra."""
        pruebas = list(
            session.exec(
                select(ControlCalidadPruebas)
                .join(ObraConceptos)
                .where(ObraConceptos.id_obra == id_obra)
            ).all()
        )
        resultado: List[models.ControlCalidadPruebaPublic] = []
# Completa cada resultado con la clave de su dictamen para facilitar la identificacion del estado de calidad.
        for p in pruebas:
            est = session.get(CatEstatus, p.id_estatus_dictamen)
            resultado.append(
                models.ControlCalidadPruebaPublic(
                    **p.model_dump(),
                    clave_dictamen=est.clave if est else None,
                )
            )
        return resultado
