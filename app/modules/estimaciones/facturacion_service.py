"""Servicio de facturación CFDI y registro manual de liquidación de pagos.

Contexto del módulo:
    Controla las etapas finales del ciclo financiero de estimaciones (`RF-SUPT-05`,
    `RF-RES-06`): vinculación de comprobantes fiscales `.pdf`/`.xml` con UUID único y
    cuadre numérico exacto contra el neto autorizado, y liquidación en pago único manual.

Clases contenidas:
    - `FacturacionPagoService`: Expone `adjuntar_cfdi` y `registrar_liquidacion_pago`.
"""

from fastapi import HTTPException, status
from sqlmodel import Session, select

from app.core.domain_helpers import obtener_estatus_id, redondear_2
from app.core.security import validar_formato_y_tamano_archivo
from app.models_base import (
    CatEstatus,
    EstimacionesPagadas,
    FacturacionEstimacion,
    RevisionEstimaciones,
    Usuarios,
)
from app.modules.obras_contratos.service import DirectivoFiniquitoService
from app.modules.usuarios_accesos.service import AuditoriaService
from . import models
from .estimacion_service import EstimacionService


class FacturacionPagoService:
    """Gestiona la carga de facturas CFDI (PDF/XML) y el registro de liquidación de pagos."""

    @staticmethod
    def adjuntar_cfdi(
        session: Session, factura_in: models.FacturacionEstimacionCreate
    ) -> FacturacionEstimacion:
        """Adjunta factura CFDI (PDF y XML) a una estimación autorizada para pago (RF-SUPT-06)."""
        estimacion = EstimacionService.obtener_por_id(session, factura_in.id_estimacion)
        cat_est = session.get(CatEstatus, estimacion.id_estatus)
        if not cat_est or cat_est.clave != "AUTORIZADA_PAGO":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="RF-SUPT-06: Solo se pueden adjuntar archivos fiscales (CFDI) cuando la estimación tiene estatus AUTORIZADA_PAGO.",
            )

        validar_formato_y_tamano_archivo(factura_in.ruta_pdf, (".pdf",))
        validar_formato_y_tamano_archivo(factura_in.ruta_xml, (".xml",))

        # Una estimación no puede registrar más de un CFDI.
        existente_est = session.exec(
            select(FacturacionEstimacion).where(
                FacturacionEstimacion.id_estimacion == factura_in.id_estimacion
            )
        ).first()
        if existente_est:
            raise HTTPException(
                status_code=400, detail="Esta estimación ya cuenta con CFDI registrado."
            )

        # El folio fiscal tampoco puede reutilizarse en otra estimación.
        existente_uuid = session.exec(
            select(FacturacionEstimacion).where(
                FacturacionEstimacion.folio_fiscal == factura_in.folio_fiscal
            )
        ).first()
        if existente_uuid:
            raise HTTPException(
                status_code=400, detail="RN-SUPT-06.1: El folio fiscal (UUID) ya está registrado."
            )

        # Tomar como referencia la revisión de la versión actual; si no existe, usar el neto de la cabecera.
        rev_aprobada = session.exec(
            select(RevisionEstimaciones).where(
                RevisionEstimaciones.id_estimacion == estimacion.id_estimacion,
                RevisionEstimaciones.version_revisada == estimacion.version_subsanacion,
            )
        ).first()
        monto_esperado = (
            rev_aprobada.monto_autorizado_neto if rev_aprobada else estimacion.monto_neto
        )

        # Validar la igualdad al centavo entre el importe fiscal y el neto autorizado.
        if redondear_2(factura_in.monto_factura) != redondear_2(monto_esperado):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"RN-SUPT-06.2: El monto de la factura (${factura_in.monto_factura:,.2f}) debe coincidir "
                    f"exactamente con el monto autorizado neto (${monto_esperado:,.2f})."
                ),
            )

        nueva_factura = FacturacionEstimacion(
            id_estimacion=factura_in.id_estimacion,
            folio_fiscal=factura_in.folio_fiscal,
            monto_factura=factura_in.monto_factura,
            ruta_pdf=factura_in.ruta_pdf,
            ruta_xml=factura_in.ruta_xml,
        )
        session.add(nueva_factura)
        session.commit()
        session.refresh(nueva_factura)
        return nueva_factura

    @staticmethod
    def registrar_liquidacion_pago(
        session: Session,
        pago_in: models.EstimacionPagadaCreate,
        usuario: Usuarios,
        ip_origen: str,
    ) -> EstimacionesPagadas:
        """Registra el pago liquidado de una estimación facturada y actualiza avances financieros."""
        estimacion = EstimacionService.obtener_por_id(session, pago_in.id_estimacion)
        factura = session.exec(
            select(FacturacionEstimacion).where(
                FacturacionEstimacion.id_estimacion == pago_in.id_estimacion
            )
        ).first()
        if not factura:
            raise HTTPException(
                status_code=400,
                detail="No se puede liquidar una estimación que aún no cuenta con su factura CFDI (PDF y XML).",
            )

        # Este registro de liquidación exige el importe completo de la factura, no un pago parcial.
        if redondear_2(pago_in.monto_pagado) != redondear_2(factura.monto_factura):
            raise HTTPException(
                status_code=400,
                detail=f"El monto pagado (${pago_in.monto_pagado:,.2f}) debe coincidir con la factura (${factura.monto_factura:,.2f}).",
            )

        id_est_liq_pago = obtener_estatus_id(session, "PAGO", "LIQUIDADA")
        id_est_liq_est = obtener_estatus_id(session, "ESTIMACION", "LIQUIDADA")

        nuevo_pago = EstimacionesPagadas(
            id_estimacion=pago_in.id_estimacion,
            id_estatus_pago=id_est_liq_pago,
            folio_estimacion=pago_in.folio_estimacion,
            monto_pagado=pago_in.monto_pagado,
            fecha_pago=pago_in.fecha_pago,
        )
        estimacion.id_estatus = id_est_liq_est

        session.add(nuevo_pago)
        session.add(estimacion)
        session.commit()
        session.refresh(nuevo_pago)

        # Tras registrar la liquidación, actualizar el corte de avance de la obra.
        DirectivoFiniquitoService.registrar_corte_avance(
            session=session,
            id_obra=estimacion.id_obra,
            porcentaje_fisico_nuevo=None,
            fecha_corte=pago_in.fecha_pago,
        )

        # Registrar el evento de pago con usuario, obra, folio e IP de origen.
        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=usuario.id_usuario,
            id_obra=estimacion.id_obra,
            tipo_accion="PAGO",
            accion_ejecutada=f"LIQUIDACION_ESTIMACION_{estimacion.id_estimacion}",
            descripcion=f"Liquidación de estimación #{estimacion.numero_estimacion} con folio {pago_in.folio_estimacion}",
            ip_origen=ip_origen,
        )
        return nuevo_pago
