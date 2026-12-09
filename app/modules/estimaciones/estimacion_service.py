"""Servicio de creación, subsanación, cálculo de carátula y envío a revisión de estimaciones.

Contexto del módulo:
    Implementa el núcleo operativo de `RF-SUPT-03`, `RF-SUPT-06` y `RF-SUPT-07`: gestión
    de borradores por tipo de estimación, validación de no traslape de periodos y saldos
    acumulados por concepto, cálculo de IVA/SFP/amortización/retención opcional, respaldo
    de reporte diario firmado y verificación del candado presupuestal físico >= financiero.

Clases contenidas:
    - `EstimacionService`: Ciclo de vida de borradores, subsanaciones, carátula oficial,
      envío a revisión y delegación de exportación a Excel.
"""

from datetime import date, datetime, time, timezone
from decimal import Decimal
from io import BytesIO
from typing import List, Optional, Tuple
from fastapi import HTTPException, status
from sqlmodel import Session, col, func, or_, select

from app.core.domain_helpers import (
    obtener_advertencias_calidad_obra,
    obtener_estatus_id,
    redondear_2,
    verificar_obra_en_ejecucion,
)
from app.models_base import (
    BitacoraNotas,
    CatConceptosMaestro,
    CatEstatus,
    CatTipoConcepto,
    CatTipoEstimacion,
    CatTipoNotaBitacora,
    CatTipoPoliza,
    CatUnidadesMedida,
    Contratistas,
    ContratoAnticipos,
    Contratos,
    EstimacionDetalles,
    Estimaciones,
    EstimacionesPagadas,
    FacturacionEstimacion,
    ObraConceptos,
    Obras,
    ObrasAsignaciones,
    Polizas,
    ReporteDiarioSupervision,
    RevisionEstimaciones,
    RolUsuario,
    Usuarios,
)
from app.modules.obras_contratos.service import DirectivoFiniquitoService
from app.modules.usuarios_accesos.service import AuditoriaService
from . import models
from .exportacion_service import ExportacionEstimacionService

TASA_IVA = Decimal("0.16")
TASA_RETENCION_SFP = Decimal("0.005")


class EstimacionService:
    """Administra creación, subsanación, carátula y envío a revisión de estimaciones (RF-SUPT-03, RF-SUPT-07)."""

    @staticmethod
    def _obtener_estatus_id(session: Session, ambito: str, clave: str) -> int:
        """Resuelve el identificador de un estatus a partir del ámbito y la clave del catálogo institucional."""
        return obtener_estatus_id(
            session,
            ambito,
            clave,
            detalle_faltante=f"Estatus institucional ({ambito}: {clave}) no encontrado en Cat_Estatus.",
        )

    @staticmethod
    def _calcular_totales_financieros(
        monto_bruto: Decimal,
        monto_amortizacion: Decimal,
        retencion_atraso: Decimal,
    ) -> Tuple[Decimal, Decimal, Decimal, Decimal, Decimal, Decimal]:
        """Calcula los importes de una estimación con redondeo a dos decimales.

        El IVA se calcula sobre bruto menos amortización; la retención SFP
        se aplica sobre el bruto. Rechaza amortizaciones superiores al bruto
        y resultados netos negativos mediante HTTP 400.

        Returns:
            Tupla (bruto, amortización, IVA, retención por atraso,
            retención SFP, neto), en ese orden.
        """
        bruto = redondear_2(monto_bruto)
        amort = redondear_2(monto_amortizacion)
        ret_atraso = redondear_2(retencion_atraso)

        if amort > bruto:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El monto de amortización no puede ser mayor al monto bruto de la estimación.",
            )

        # Base del IVA: importe después de amortizar; base de SFP: importe bruto.
        iva = redondear_2((bruto - amort) * TASA_IVA)
        ret_sfp = redondear_2(bruto * TASA_RETENCION_SFP)
        neto = redondear_2(bruto - amort + iva - ret_atraso - ret_sfp)
        if neto < Decimal("0.00"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Las deducciones y retenciones exceden el importe total de la estimación.",
            )
        return bruto, amort, iva, ret_atraso, ret_sfp, neto

    @staticmethod
    def _validar_y_calcular_detalles(
        session: Session,
        id_obra: int,
        detalles_in: List[models.EstimacionDetalleCreate],
        id_tipo_estimacion: Optional[int] = None,
        clave_tipo_estimacion: Optional[str] = None,
        id_estimacion_excluir: Optional[int] = None,
    ) -> Decimal:
        """Valida conceptos, cantidades autorizadas y correspondencia con el tipo de estimación.

        Excluye estimaciones rechazadas y, al editar, el identificador indicado
        en id_estimacion_excluir para evitar contabilizar dos veces el detalle.
        Comprueba los topes por tipo y el tope acumulado del concepto.

        Returns:
            Importe bruto calculado con las cantidades y precios unitarios registrados.

        Raises:
            HTTPException: 400 por duplicados, tipo incompatible o exceso de
                volumen; 404 si el concepto no pertenece a la obra.
        """
        id_rech = EstimacionService._obtener_estatus_id(session, "ESTIMACION", "RECHAZADA")
        clave_est = (clave_tipo_estimacion or "").strip().upper()
        vistos: set[int] = set()
        monto_bruto_calc = Decimal("0.00")

        for item in detalles_in:
            if item.id_obra_concepto in vistos:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"El concepto de obra ID {item.id_obra_concepto} está duplicado en el detalle.",
                )
            vistos.add(item.id_obra_concepto)

            oc = session.get(ObraConceptos, item.id_obra_concepto)
            if not oc or oc.id_obra != id_obra:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Concepto de obra ID {item.id_obra_concepto} no encontrado en la obra.",
                )

            # RN-SUPT-03.8: Correspondencia estricta entre tipo de estimación y tipo de concepto
            tipo_conc = session.get(CatTipoConcepto, oc.id_tipo_concepto)
            clave_conc = (
                tipo_conc.clave.strip().upper()
                if tipo_conc
                else ("EXTRAORDINARIO" if oc.dictamen_apu_url else "ORDINARIO")
            )
            es_extraordinario = clave_conc == "EXTRAORDINARIO" or bool(oc.dictamen_apu_url)
            maestro = session.get(CatConceptosMaestro, oc.id_concepto_maestro)
            etiqueta_conc = maestro.clave_concepto if maestro else f"ID {oc.id_obra_concepto}"

            if clave_est in {"ORDINARIA", "ORDINARIO"}:
                if es_extraordinario:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=(
                            f"RN-SUPT-03.8: Una estimación ORDINARIA solo puede incluir conceptos ordinarios "
                            f"(concepto '{etiqueta_conc}' es EXTRAORDINARIO)."
                        ),
                    )
            elif clave_est == "CANTIDADES_ADICIONALES":
                if es_extraordinario:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=(
                            f"RN-SUPT-03.8: Una estimación de CANTIDADES_ADICIONALES no puede incluir "
                            f"conceptos extraordinarios ('{etiqueta_conc}')."
                        ),
                    )
                if oc.cantidad_adicional_autorizada <= Decimal("0.00") and clave_conc != "ADICIONAL":
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=(
                            f"RN-SUPT-03.8: El concepto '{etiqueta_conc}' no cuenta con cantidades "
                            "adicionales autorizadas por el Residente para estimarse como CANTIDADES_ADICIONALES."
                        ),
                    )
            elif clave_est in {"EXTRAORDINARIA", "EXTRAORDINARIO"}:
                if not es_extraordinario:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=(
                            f"RN-SUPT-03.8: Una estimación EXTRAORDINARIA solo puede incluir conceptos "
                            f"extraordinarios autorizados con APU (concepto '{etiqueta_conc}' es ORDINARIO)."
                        ),
                    )

            # Los conceptos de estimaciones rechazadas no consumen el volumen autorizado.
            stmt_prev = (
                select(EstimacionDetalles)
                .join(Estimaciones)
                .where(
                    EstimacionDetalles.id_obra_concepto == oc.id_obra_concepto,
                    Estimaciones.id_obra == id_obra,
                    col(Estimaciones.id_estatus) != id_rech,
                )
            )
            if id_estimacion_excluir is not None:
                stmt_prev = stmt_prev.where(
                    col(Estimaciones.id_estimacion) != id_estimacion_excluir
                )

            previos = list(session.exec(stmt_prev).all())
            acumulado_anterior = sum(
                (p.cantidad_estimada for p in previos), Decimal("0.00")
            )
            # El límite global combina el volumen presupuestado y los adicionales autorizados.
            tope_cantidad = oc.cantidad_presupuestada + oc.cantidad_adicional_autorizada

            if id_tipo_estimacion is not None and clave_est in {
                "ORDINARIA",
                "ORDINARIO",
                "CANTIDADES_ADICIONALES",
            }:
                stmt_prev_tipo = stmt_prev.where(
                    Estimaciones.id_tipo_estimacion == id_tipo_estimacion
                )
                previos_tipo = list(session.exec(stmt_prev_tipo).all())
                acum_tipo = sum(
                    (p.cantidad_estimada for p in previos_tipo), Decimal("0.00")
                )
                if clave_est in {"ORDINARIA", "ORDINARIO"}:
                    if (acum_tipo + item.cantidad_estimada) > oc.cantidad_presupuestada:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=(
                                f"RN-SUPT-03.8: Volumen ordinario excedido para '{etiqueta_conc}': "
                                f"acumulado ordinario ({acum_tipo}) + estimado ({item.cantidad_estimada}) "
                                f"supera la cantidad presupuestada ordinaria ({oc.cantidad_presupuestada})."
                            ),
                        )
                elif clave_est == "CANTIDADES_ADICIONALES" and oc.cantidad_adicional_autorizada > Decimal("0.00"):
                    if (acum_tipo + item.cantidad_estimada) > oc.cantidad_adicional_autorizada:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=(
                                f"RN-SUPT-03.8: Volumen adicional excedido para '{etiqueta_conc}': "
                                f"acumulado adicional ({acum_tipo}) + estimado ({item.cantidad_estimada}) "
                                f"supera la cantidad adicional autorizada ({oc.cantidad_adicional_autorizada})."
                            ),
                        )

            if (acumulado_anterior + item.cantidad_estimada) > tope_cantidad:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Volumen excedido para concepto de obra ID {oc.id_obra_concepto}: "
                        f"acumulado anterior ({acumulado_anterior}) + cantidad estimada ({item.cantidad_estimada}) "
                        f"supera el tope autorizado ({tope_cantidad})."
                    ),
                )

            # El precio proviene del catálogo de obra, no de un valor enviado por el cliente.
            monto_bruto_calc += redondear_2(item.cantidad_estimada * oc.precio_unitario)

        return redondear_2(monto_bruto_calc)

    @staticmethod
    def _obtener_contexto_anticipo_ejercicio(
        session: Session,
        id_obra: int,
        ejercicio_fiscal: int,
        id_estimacion_excluir: Optional[int] = None,
        solo_anteriores_a: Optional[Estimaciones] = None,
    ) -> Tuple[Decimal, Decimal, Decimal, Decimal]:
        """Determina el anticipo disponible y la amortización acumulada.

        Si existe un anticipo del ejercicio fiscal, toma su monto y porcentaje
        configurado. En caso contrario usa el anticipo contractual y el 10 %.
        Puede excluir la estimación actual y limitar la consulta a las anteriores.

        Returns:
            Tupla (monto del anticipo, porcentaje por defecto,
            amortización acumulada anterior, saldo pendiente de amortizar).
        """
        contrato = session.exec(
            select(Contratos).where(Contratos.id_obra == id_obra)
        ).first()

        anticipo_anual = None
        if contrato:
            anticipo_anual = session.exec(
                select(ContratoAnticipos).where(
                    ContratoAnticipos.id_contrato == contrato.id_contrato,
                    ContratoAnticipos.ejercicio_fiscal == ejercicio_fiscal,
                )
            ).first()

        if anticipo_anual:
            monto_ant_ej = redondear_2(anticipo_anual.monto_anticipo)
            pct_default = anticipo_anual.porcentaje_amortizacion_default
            filtrar_por_anio = True
        else:
            monto_ant_ej = redondear_2(contrato.monto_anticipo) if contrato else Decimal("0.00")
            pct_default = Decimal("0.1000")
            filtrar_por_anio = False

        id_rech = EstimacionService._obtener_estatus_id(session, "ESTIMACION", "RECHAZADA")
        stmt = select(Estimaciones).where(
            Estimaciones.id_obra == id_obra,
            col(Estimaciones.id_estatus) != id_rech,
        )
        if id_estimacion_excluir is not None:
            stmt = stmt.where(col(Estimaciones.id_estimacion) != id_estimacion_excluir)

        otras = list(session.exec(stmt).all())
        if solo_anteriores_a is not None:
            otras = [
                e for e in otras
                if (
                    (
                        e.id_tipo_estimacion == solo_anteriores_a.id_tipo_estimacion
                        and e.numero_estimacion < solo_anteriores_a.numero_estimacion
                    )
                    or (
                        e.id_tipo_estimacion != solo_anteriores_a.id_tipo_estimacion
                        and e.id_estimacion < solo_anteriores_a.id_estimacion
                    )
                )
            ]
        # Solo se restringe el acumulado a un ejercicio cuando existe un anticipo anual.
        if filtrar_por_anio:
            otras = [e for e in otras if e.periodo_inicio.year == ejercicio_fiscal]

        amort_acum_anterior = redondear_2(
            sum((e.monto_amortizacion for e in otras), Decimal("0.00"))
        )
        saldo_por_amortizar = redondear_2(
            max(Decimal("0.00"), monto_ant_ej - amort_acum_anterior)
        )
        return monto_ant_ej, pct_default, amort_acum_anterior, saldo_por_amortizar

    @staticmethod
    def _enriquecer_estimacion(session: Session, est: Estimaciones) -> models.EstimacionPublic:
        """Convierte la cabecera persistida en el esquema de respuesta de la API.

        Resuelve claves de catálogos, datos de la última revisión y fecha de
        modificación a partir de presentación, dictamen y pago. Incluye el
        motivo de rechazo cuando corresponde y las advertencias de calidad.
        """
        cat_est = session.get(CatEstatus, est.id_estatus)
        cat_tipo = session.get(CatTipoEstimacion, est.id_tipo_estimacion)
        clave_estatus = cat_est.clave if cat_est else None

        ultima_revision = session.exec(
            select(RevisionEstimaciones)
            .where(RevisionEstimaciones.id_estimacion == est.id_estimacion)
            .order_by(
                col(RevisionEstimaciones.version_revisada).desc(),
                col(RevisionEstimaciones.id_revision).desc(),
            )
        ).first()

        ultimo_motivo_rechazo: Optional[str] = None
        if clave_estatus == "RECHAZADA" and ultima_revision is not None:
            ultimo_motivo_rechazo = ultima_revision.observaciones_rechazo

        pago = session.get(EstimacionesPagadas, est.id_estimacion)

        fechas_candidatas: List[datetime] = []
        if est.fecha_presentacion is not None:
            fechas_candidatas.append(
                datetime.combine(est.fecha_presentacion, time.min, tzinfo=timezone.utc)
            )
        if ultima_revision is not None:
            fecha_rev = ultima_revision.fecha_autorizacion or ultima_revision.fecha_recepcion
            if fecha_rev is not None:
                fechas_candidatas.append(
                    datetime.combine(fecha_rev, time.min, tzinfo=timezone.utc)
                )
        if pago is not None and pago.fecha_pago is not None:
            fechas_candidatas.append(
                datetime.combine(pago.fecha_pago, time.min, tzinfo=timezone.utc)
            )

        fecha_ultima_modificacion: Optional[datetime] = (
            max(fechas_candidatas) if fechas_candidatas else None
        )
        advertencias_calidad = obtener_advertencias_calidad_obra(session, est.id_obra)

        return models.EstimacionPublic(
            id_estimacion=est.id_estimacion,
            id_obra=est.id_obra,
            id_superintendente=est.id_superintendente,
            id_tipo_estimacion=est.id_tipo_estimacion,
            clave_tipo_estimacion=cat_tipo.clave if cat_tipo else None,
            id_estatus=est.id_estatus,
            clave_estatus=clave_estatus,
            numero_estimacion=est.numero_estimacion,
            version_subsanacion=est.version_subsanacion,
            periodo_inicio=est.periodo_inicio,
            periodo_fin=est.periodo_fin,
            fecha_presentacion=est.fecha_presentacion,
            monto_bruto=est.monto_bruto,
            monto_amortizacion=est.monto_amortizacion,
            iva=est.iva,
            retencion_atraso=est.retencion_atraso,
            retencion_sfp=est.retencion_sfp,
            monto_neto=est.monto_neto,
            ultimo_motivo_rechazo=ultimo_motivo_rechazo,
            fecha_ultima_modificacion=fecha_ultima_modificacion,
            advertencias_calidad=advertencias_calidad,
        )

    @staticmethod
    def crear_borrador(
        session: Session,
        estimacion_in: models.EstimacionCreate,
        superintendente: Usuarios,
        ip_origen: str,
    ) -> models.EstimacionPublic:
        """Crea un borrador de estimación validando estado EN_EJECUCION, apertura, catálogo y secuencialidad."""
        obra = verificar_obra_en_ejecucion(
            session,
            estimacion_in.id_obra,
            mensaje_error=(
                "RN-ADM-04.3 / RF-SUPT-03: No se pueden registrar estimaciones mientras la obra "
                "no se encuentre en estado EN_EJECUCION."
            ),
        )

        tipo_apertura = session.exec(
            select(CatTipoNotaBitacora).where(CatTipoNotaBitacora.clave == "APERTURA")
        ).first()
        nota_apertura = None
        if tipo_apertura:
            nota_apertura = session.exec(
                select(BitacoraNotas).where(
                    BitacoraNotas.id_obra == obra.id_obra,
                    BitacoraNotas.id_tipo_nota == tipo_apertura.id_tipo_nota,
                    col(BitacoraNotas.firmada).is_(True),
                )
            ).first()
        if not nota_apertura:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="RF-SUPT-03: Precondición incumplida. La obra requiere Nota de Apertura firmada por el Residente.",
            )

        tiene_catalogo = session.exec(
            select(ObraConceptos).where(ObraConceptos.id_obra == obra.id_obra)
        ).first()
        if not tiene_catalogo:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="RF-SUPT-03: La obra debe contar con su Catálogo de Conceptos cargado.",
            )

        if estimacion_in.periodo_fin < estimacion_in.periodo_inicio:
            raise HTTPException(
                status_code=400,
                detail="La fecha fin del periodo no puede ser menor a la de inicio.",
            )

        tipo_est = session.get(CatTipoEstimacion, estimacion_in.id_tipo_estimacion)
        if not tipo_est or not tipo_est.activo:
            raise HTTPException(
                status_code=404, detail="Tipo de estimación no encontrado o inactivo."
            )

        # Cuando se envían conceptos, el importe se calcula a partir del detalle.
        if estimacion_in.detalles:
            monto_bruto_base = EstimacionService._validar_y_calcular_detalles(
                session=session,
                id_obra=obra.id_obra,
                detalles_in=estimacion_in.detalles,
                id_tipo_estimacion=tipo_est.id_tipo_estimacion,
                clave_tipo_estimacion=tipo_est.clave,
            )
        elif estimacion_in.monto_bruto is not None:
            monto_bruto_base = estimacion_in.monto_bruto
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Debe enviar 'detalles' por concepto o capturar 'monto_bruto' mayor a 0.",
            )

        ejercicio_fiscal = estimacion_in.periodo_inicio.year
        monto_ant_ej, pct_amort_default, _, saldo_por_amortizar = (
            EstimacionService._obtener_contexto_anticipo_ejercicio(
                session=session,
                id_obra=obra.id_obra,
                ejercicio_fiscal=ejercicio_fiscal,
            )
        )

        # Si no se captura amortización, se determina automáticamente según el anticipo disponible.
        if estimacion_in.monto_amortizacion is None:
            amort_sugerida = redondear_2(monto_bruto_base * pct_amort_default)
            monto_amort_input = min(amort_sugerida, saldo_por_amortizar, monto_bruto_base)
        else:
            monto_amort_input = redondear_2(estimacion_in.monto_amortizacion)
            if monto_amort_input > Decimal("0.00") and monto_amort_input > saldo_por_amortizar:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"El monto de amortización (${monto_amort_input:,.2f}) excede el saldo por amortizar "
                        f"del anticipo para el ejercicio {ejercicio_fiscal} (${saldo_por_amortizar:,.2f} de ${monto_ant_ej:,.2f})."
                    ),
                )

        bruto, amort, iva_calc, ret_atraso, ret_sfp, neto_calc = (
            EstimacionService._calcular_totales_financieros(
                monto_bruto=monto_bruto_base,
                monto_amortizacion=monto_amort_input,
                retencion_atraso=estimacion_in.retencion_atraso,
            )
        )

        duplicado_num = session.exec(
            select(Estimaciones).where(
                Estimaciones.id_obra == obra.id_obra,
                Estimaciones.id_tipo_estimacion == estimacion_in.id_tipo_estimacion,
                Estimaciones.numero_estimacion == estimacion_in.numero_estimacion,
            )
        ).first()
        if duplicado_num:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"RN-SUPT-03.7: Ya existe la estimación #{estimacion_in.numero_estimacion} "
                    f"de tipo '{tipo_est.clave}' en esta obra."
                ),
            )

        ultimo_num_tipo = (
            session.exec(
                select(func.max(col(Estimaciones.numero_estimacion))).where(
                    Estimaciones.id_obra == obra.id_obra,
                    Estimaciones.id_tipo_estimacion == estimacion_in.id_tipo_estimacion,
                )
            ).one()
            or 0
        )
        # El consecutivo se controla de forma independiente por obra y tipo de estimación.
        esperado_num = int(ultimo_num_tipo) + 1
        if estimacion_in.numero_estimacion != esperado_num:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"RN-SUPT-03.7: La numeración para estimaciones de tipo '{tipo_est.clave}' debe ser "
                    f"secuencial (1..n). Número esperado: {esperado_num}, recibido: {estimacion_in.numero_estimacion}."
                ),
            )

        # La validación de traslape de periodos se aplica a estimaciones ordinarias.
        if tipo_est.clave == "ORDINARIA":
            ordinarias_previas = list(
                session.exec(
                    select(Estimaciones).where(
                        Estimaciones.id_obra == obra.id_obra,
                        Estimaciones.id_tipo_estimacion == tipo_est.id_tipo_estimacion,
                    )
                ).all()
            )
            for prev in ordinarias_previas:
                if (
                    estimacion_in.periodo_inicio <= prev.periodo_fin
                    and estimacion_in.periodo_fin >= prev.periodo_inicio
                ):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=(
                            f"RN-SUPT-03.7: El periodo ({estimacion_in.periodo_inicio} a {estimacion_in.periodo_fin}) "
                            f"se traslapa con la estimación ordinaria #{prev.numero_estimacion} "
                            f"({prev.periodo_inicio} a {prev.periodo_fin})."
                        ),
                    )

        id_borrador = EstimacionService._obtener_estatus_id(session, "ESTIMACION", "BORRADOR")

        nueva = Estimaciones(
            id_obra=obra.id_obra,
            id_superintendente=superintendente.id_usuario,
            id_tipo_estimacion=estimacion_in.id_tipo_estimacion,
            id_estatus=id_borrador,
            numero_estimacion=estimacion_in.numero_estimacion,
            version_subsanacion=1,
            periodo_inicio=estimacion_in.periodo_inicio,
            periodo_fin=estimacion_in.periodo_fin,
            fecha_presentacion=date.today(),
            monto_bruto=bruto,
            monto_amortizacion=amort,
            iva=iva_calc,
            retencion_atraso=ret_atraso,
            retencion_sfp=ret_sfp,
            monto_neto=neto_calc,
        )
        session.add(nueva)
        session.flush()

        for det in estimacion_in.detalles:
            session.add(
                EstimacionDetalles(
                    id_estimacion=nueva.id_estimacion,
                    id_obra_concepto=det.id_obra_concepto,
                    cantidad_estimada=redondear_2(det.cantidad_estimada),
                )
            )

        session.commit()
        session.refresh(nueva)

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=superintendente.id_usuario,
            id_obra=obra.id_obra,
            tipo_accion="CREACION",
            accion_ejecutada=f"CREACION_ESTIMACION_{nueva.id_estimacion}",
            descripcion=f"Borrador de estimación #{nueva.numero_estimacion} ({tipo_est.clave})",
            ip_origen=ip_origen,
        )
        return EstimacionService._enriquecer_estimacion(session, nueva)

    @staticmethod
    def corregir_borrador_o_rechazada(
        session: Session, id_estimacion: int, est_in: models.EstimacionUpdate
    ) -> models.EstimacionPublic:
        """Permite al Superintendente ajustar fechas, montos y detalles en BORRADOR o RECHAZADA (RF-SUPT-07)."""
        est = EstimacionService.obtener_por_id(session, id_estimacion)
        cat_est = session.get(CatEstatus, est.id_estatus)
        if not cat_est or cat_est.clave not in {"BORRADOR", "RECHAZADA", "OBSERVADA"}:
            raise HTTPException(
                status_code=400,
                detail="RNF-SEG-02: Solo se pueden corregir estimaciones en estado BORRADOR o RECHAZADA.",
            )

        # En una actualización parcial, conservar los datos que no se enviaron.
        nuevo_inicio = (
            est_in.periodo_inicio if est_in.periodo_inicio is not None else est.periodo_inicio
        )
        nuevo_fin = (
            est_in.periodo_fin if est_in.periodo_fin is not None else est.periodo_fin
        )
        if est_in.periodo_inicio is not None or est_in.periodo_fin is not None:
            if nuevo_fin < nuevo_inicio:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="La fecha fin del periodo no puede ser menor a la fecha de inicio.",
                )

            obra = session.get(Obras, est.id_obra)
            if obra and (nuevo_inicio < obra.fecha_inicio or nuevo_fin > obra.fecha_fin):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"El periodo ({nuevo_inicio} a {nuevo_fin}) debe estar dentro del rango "
                        f"contractual de la obra ({obra.fecha_inicio} a {obra.fecha_fin})."
                    ),
                )

            tipo_est = session.get(CatTipoEstimacion, est.id_tipo_estimacion)
            if tipo_est and tipo_est.clave == "ORDINARIA":
                otras_ordinarias = list(
                    session.exec(
                        select(Estimaciones).where(
                            Estimaciones.id_obra == est.id_obra,
                            Estimaciones.id_tipo_estimacion == est.id_tipo_estimacion,
                            col(Estimaciones.id_estimacion) != est.id_estimacion,
                        )
                    ).all()
                )
                for prev in otras_ordinarias:
                    if nuevo_inicio <= prev.periodo_fin and nuevo_fin >= prev.periodo_inicio:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=(
                                f"RN-SUPT-03.7: El periodo ({nuevo_inicio} a {nuevo_fin}) se traslapa "
                                f"con la estimación ordinaria #{prev.numero_estimacion} "
                                f"({prev.periodo_inicio} a {prev.periodo_fin})."
                            ),
                        )

            est.periodo_inicio = nuevo_inicio
            est.periodo_fin = nuevo_fin

        nuevo_bruto = est.monto_bruto
        # Si se recibe un detalle, recalcularlo excluyendo los registros de la estimación actual.
        if est_in.detalles is not None:
            if est_in.detalles:
                tipo_est_corr = session.get(CatTipoEstimacion, est.id_tipo_estimacion)
                nuevo_bruto = EstimacionService._validar_y_calcular_detalles(
                    session=session,
                    id_obra=est.id_obra,
                    detalles_in=est_in.detalles,
                    id_tipo_estimacion=est.id_tipo_estimacion,
                    clave_tipo_estimacion=tipo_est_corr.clave if tipo_est_corr else None,
                    id_estimacion_excluir=est.id_estimacion,
                )
            elif est_in.monto_bruto is not None:
                nuevo_bruto = est_in.monto_bruto

            prev_detalles = list(
                session.exec(
                    select(EstimacionDetalles).where(
                        EstimacionDetalles.id_estimacion == est.id_estimacion
                    )
                ).all()
            )
            for d_prev in prev_detalles:
                session.delete(d_prev)
            session.flush()
            for det in est_in.detalles:
                session.add(
                    EstimacionDetalles(
                        id_estimacion=est.id_estimacion,
                        id_obra_concepto=det.id_obra_concepto,
                        cantidad_estimada=redondear_2(det.cantidad_estimada),
                    )
                )
        elif est_in.monto_bruto is not None:
            nuevo_bruto = est_in.monto_bruto

        nueva_amort = (
            redondear_2(est_in.monto_amortizacion)
            if est_in.monto_amortizacion is not None
            else est.monto_amortizacion
        )
        if est_in.monto_amortizacion is not None and nueva_amort > Decimal("0.00"):
            ejercicio_est = nuevo_inicio.year
            monto_ant_ej, _, _, saldo_por_amortizar = (
                EstimacionService._obtener_contexto_anticipo_ejercicio(
                    session=session,
                    id_obra=est.id_obra,
                    ejercicio_fiscal=ejercicio_est,
                    id_estimacion_excluir=est.id_estimacion,
                )
            )
            if nueva_amort > saldo_por_amortizar:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"El monto de amortización (${nueva_amort:,.2f}) excede el saldo por amortizar "
                        f"del anticipo para el ejercicio {ejercicio_est} (${saldo_por_amortizar:,.2f} de ${monto_ant_ej:,.2f})."
                    ),
                )

        nueva_ret_atraso = (
            est_in.retencion_atraso
            if est_in.retencion_atraso is not None
            else est.retencion_atraso
        )

        bruto, amort, iva_calc, ret_atraso, ret_sfp, neto_calc = (
            EstimacionService._calcular_totales_financieros(
                monto_bruto=nuevo_bruto,
                monto_amortizacion=nueva_amort,
                retencion_atraso=nueva_ret_atraso,
            )
        )
        est.monto_bruto = bruto
        est.monto_amortizacion = amort
        est.iva = iva_calc
        est.retencion_atraso = ret_atraso
        est.retencion_sfp = ret_sfp
        est.monto_neto = neto_calc

        session.add(est)
        session.commit()
        session.refresh(est)
        return EstimacionService._enriquecer_estimacion(session, est)

    @staticmethod
    def obtener_por_id(session: Session, id_estimacion: int) -> Estimaciones:
        """Obtiene una estimación por ID o lanza HTTP 404."""
        est = session.get(Estimaciones, id_estimacion)
        if not est:
            raise HTTPException(status_code=404, detail="Estimación no encontrada.")
        return est

    @staticmethod
    def obtener_detalle_public(
        session: Session, id_estimacion: int
    ) -> models.EstimacionPublicDetalle:
        """Retorna la estimación enriquecida junto con detalles, revisiones, CFDI y pago."""
        from .revision_service import RevisionEstimacionService

        est = EstimacionService.obtener_por_id(session, id_estimacion)
        base = EstimacionService._enriquecer_estimacion(session, est)
        detalles = list(
            session.exec(
                select(EstimacionDetalles)
                .where(EstimacionDetalles.id_estimacion == id_estimacion)
                .order_by(col(EstimacionDetalles.id_estimacion_detalle).asc())
            ).all()
        )
        revisiones = RevisionEstimacionService.consultar_por_estimacion(session, id_estimacion)
        factura = session.exec(
            select(FacturacionEstimacion).where(
                FacturacionEstimacion.id_estimacion == id_estimacion
            )
        ).first()
        pago = session.get(EstimacionesPagadas, id_estimacion)

        return models.EstimacionPublicDetalle(
            **base.model_dump(),
            detalles=[models.EstimacionDetallePublic(**d.model_dump()) for d in detalles],
            revisiones=revisiones,
            facturacion=models.FacturacionEstimacionPublic(**factura.model_dump())
            if factura
            else None,
            pago=models.EstimacionPagadaPublic(**pago.model_dump()) if pago else None,
        )

    @staticmethod
    def obtener_caratula(
        session: Session, id_estimacion: int
    ) -> models.EstimacionCaratulaPublic:
        """Calcula en vivo la carátula financiera y acumulados históricos de una estimación."""
        est = EstimacionService.obtener_por_id(session, id_estimacion)
        obra = session.get(Obras, est.id_obra)
        if not obra:
            raise HTTPException(status_code=404, detail="Obra no encontrada.")

        contrato = session.exec(
            select(Contratos).where(Contratos.id_obra == est.id_obra)
        ).first()
        contratista = (
            session.get(Contratistas, contrato.id_contratista) if contrato else None
        )

        numero_fianza_cumplimiento: Optional[str] = None
        fecha_emision_fianza_cumplimiento: Optional[date] = None
        numero_fianza_anticipo: Optional[str] = None
        fecha_emision_fianza_anticipo: Optional[date] = None
        if contrato:
            tipo_pol_cump = session.exec(
                select(CatTipoPoliza).where(CatTipoPoliza.clave == "CUMPLIMIENTO")
            ).first()
            if tipo_pol_cump:
                poliza_cump = session.exec(
                    select(Polizas).where(
                        Polizas.id_contrato == contrato.id_contrato,
                        Polizas.id_tipo_poliza == tipo_pol_cump.id_tipo_poliza,
                    )
                ).first()
                if poliza_cump:
                    numero_fianza_cumplimiento = poliza_cump.numero_poliza
                    fecha_emision_fianza_cumplimiento = poliza_cump.fecha_emision

            tipo_pol_ant = session.exec(
                select(CatTipoPoliza).where(CatTipoPoliza.clave == "ANTICIPO")
            ).first()
            if tipo_pol_ant:
                poliza_ant = session.exec(
                    select(Polizas).where(
                        Polizas.id_contrato == contrato.id_contrato,
                        Polizas.id_tipo_poliza == tipo_pol_ant.id_tipo_poliza,
                    )
                ).first()
                if poliza_ant:
                    numero_fianza_anticipo = poliza_ant.numero_poliza
                    fecha_emision_fianza_anticipo = poliza_ant.fecha_emision

        monto_contrato = contrato.monto_contrato if contrato else obra.presupuesto_total
        monto_anticipo = contrato.monto_anticipo if contrato else Decimal("0.00")

        ejercicio_fiscal = est.periodo_inicio.year
        monto_anticipo_ejercicio, pct_amort_default, amortizacion_acumulada_anterior, _ = (
            EstimacionService._obtener_contexto_anticipo_ejercicio(
                session=session,
                id_obra=est.id_obra,
                ejercicio_fiscal=ejercicio_fiscal,
                id_estimacion_excluir=est.id_estimacion,
                solo_anteriores_a=est,
            )
        )

        tipo_est = session.get(CatTipoEstimacion, est.id_tipo_estimacion)
        tipo_estimacion_str = tipo_est.clave if tipo_est else "ORDINARIA"

        id_rech = EstimacionService._obtener_estatus_id(session, "ESTIMACION", "RECHAZADA")
        otras_obra = list(
            session.exec(
                select(Estimaciones).where(
                    Estimaciones.id_obra == est.id_obra,
                    col(Estimaciones.id_estimacion) != est.id_estimacion,
                    col(Estimaciones.id_estatus) != id_rech,
                )
            ).all()
        )
        # Para la carátula, el historial se ordena por consecutivo del mismo tipo o por ID de otros tipos.
        estimaciones_anteriores = [
            e for e in otras_obra
            if (
                (
                    e.id_tipo_estimacion == est.id_tipo_estimacion
                    and e.numero_estimacion < est.numero_estimacion
                )
                or (
                    e.id_tipo_estimacion != est.id_tipo_estimacion
                    and e.id_estimacion < est.id_estimacion
                )
            )
        ]

        importe_estimado = redondear_2(est.monto_bruto)
        acumulado_anterior = redondear_2(
            sum((e.monto_bruto for e in estimaciones_anteriores), Decimal("0.00"))
        )
        acumulado_actual = redondear_2(acumulado_anterior + importe_estimado)
        # El saldo contractual mostrado en la carátula no puede ser negativo.
        saldo_por_estimar = redondear_2(
            max(Decimal("0.00"), monto_contrato - acumulado_actual)
        )

        amortizacion_actual = redondear_2(est.monto_amortizacion)
        amortizacion_acumulada_actual = redondear_2(
            amortizacion_acumulada_anterior + amortizacion_actual
        )
        saldo_por_amortizar = redondear_2(
            max(Decimal("0.00"), monto_anticipo_ejercicio - amortizacion_acumulada_actual)
        )

        ids_est_anteriores = [e.id_estimacion for e in estimaciones_anteriores]
        detalles_est = list(
            session.exec(
                select(EstimacionDetalles)
                .where(EstimacionDetalles.id_estimacion == est.id_estimacion)
                .order_by(col(EstimacionDetalles.id_estimacion_detalle).asc())
            ).all()
        )

        detalles_caratula: List[models.EstimacionCaratulaDetallePublic] = []
        for det in detalles_est:
            oc = session.get(ObraConceptos, det.id_obra_concepto)
            maestro = (
                session.get(CatConceptosMaestro, oc.id_concepto_maestro) if oc else None
            )
            unidad_obj = (
                session.get(CatUnidadesMedida, maestro.id_unidad) if maestro else None
            )

            if ids_est_anteriores:
                det_prevs = list(
                    session.exec(
                        select(EstimacionDetalles).where(
                            EstimacionDetalles.id_obra_concepto == det.id_obra_concepto,
                            col(EstimacionDetalles.id_estimacion).in_(ids_est_anteriores),
                        )
                    ).all()
                )
                det_acum_ant = redondear_2(
                    sum((dp.cantidad_estimada for dp in det_prevs), Decimal("0.00"))
                )
            else:
                det_acum_ant = Decimal("0.00")

            det_cant = redondear_2(det.cantidad_estimada)
            det_acum_act = redondear_2(det_acum_ant + det_cant)
            tope_cant = (
                (oc.cantidad_presupuestada + oc.cantidad_adicional_autorizada)
                if oc
                else Decimal("0.00")
            )
            det_saldo = redondear_2(max(Decimal("0.00"), tope_cant - det_acum_act))
            pu = redondear_2(oc.precio_unitario) if oc else Decimal("0.00")
            det_importe = redondear_2(det_cant * pu)

            detalles_caratula.append(
                models.EstimacionCaratulaDetallePublic(
                    id_obra_concepto=det.id_obra_concepto,
                    clave_concepto=maestro.clave_concepto if maestro else "",
                    descripcion=maestro.descripcion if maestro else "",
                    unidad=unidad_obj.clave if unidad_obj else "",
                    acumulado_anterior=det_acum_ant,
                    cantidad_estimada=det_cant,
                    acumulado_actual=det_acum_act,
                    saldo=det_saldo,
                    precio_unitario=pu,
                    importe=det_importe,
                )
            )

        return models.EstimacionCaratulaPublic(
            nombre_obra=obra.nombre_obra,
            lugar_obra=obra.lugar_obra,
            numero_contrato=contrato.numero_contrato if contrato else None,
            fecha_contrato=contrato.fecha_contrato if contrato else None,
            numero_adendum=contrato.numero_adendum if contrato else None,
            fecha_adendum=contrato.fecha_adendum if contrato else None,
            razon_social_contratista=contratista.razon_social if contratista else None,
            rfc_contratista=contratista.rfc if contratista else None,
            registro_iva=contratista.registro_iva if contratista else None,
            registro_cmic=contratista.registro_cmic if contratista else None,
            registro_padron=contratista.registro_padron if contratista else None,
            numero_fianza_cumplimiento=numero_fianza_cumplimiento,
            fecha_emision_fianza_cumplimiento=fecha_emision_fianza_cumplimiento,
            numero_fianza_anticipo=numero_fianza_anticipo,
            fecha_emision_fianza_anticipo=fecha_emision_fianza_anticipo,
            monto_contrato=redondear_2(monto_contrato),
            monto_anticipo=redondear_2(monto_anticipo),
            ejercicio_fiscal=ejercicio_fiscal,
            monto_anticipo_ejercicio=redondear_2(monto_anticipo_ejercicio),
            porcentaje_amortizacion_default=pct_amort_default,
            periodo_inicio=est.periodo_inicio,
            periodo_fin=est.periodo_fin,
            fecha_presentacion=est.fecha_presentacion,
            numero_estimacion=est.numero_estimacion,
            tipo_estimacion=tipo_estimacion_str,
            importe_estimado=importe_estimado,
            acumulado_anterior=acumulado_anterior,
            acumulado_actual=acumulado_actual,
            saldo_por_estimar=saldo_por_estimar,
            amortizacion_actual=amortizacion_actual,
            amortizacion_acumulada_anterior=amortizacion_acumulada_anterior,
            amortizacion_acumulada_actual=amortizacion_acumulada_actual,
            saldo_por_amortizar=saldo_por_amortizar,
            iva=redondear_2(est.iva),
            retencion_atraso=redondear_2(est.retencion_atraso),
            retencion_sfp=redondear_2(est.retencion_sfp),
            total_neto=redondear_2(est.monto_neto),
            detalles=detalles_caratula,
        )

    @staticmethod
    def exportar_excel_estimacion(
        session: Session, id_estimacion: int
    ) -> Tuple[BytesIO, str]:
        """Exporta la carátula y portada de una estimación en formato Excel (.xlsx)."""
        caratula = EstimacionService.obtener_caratula(session, id_estimacion)
        return ExportacionEstimacionService.generar_xlsx_caratula(caratula)

    @staticmethod
    def consultar_por_obra(
        session: Session,
        id_obra: int,
        id_tipo_estimacion: Optional[int] = None,
    ) -> List[models.EstimacionPublic]:
        """Lista las estimaciones de una obra con filtro opcional por tipo."""
        stmt = select(Estimaciones).where(Estimaciones.id_obra == id_obra)
        if id_tipo_estimacion is not None:
            stmt = stmt.where(Estimaciones.id_tipo_estimacion == id_tipo_estimacion)
        lista = list(
            session.exec(
                stmt.order_by(
                    col(Estimaciones.id_tipo_estimacion).asc(),
                    col(Estimaciones.numero_estimacion).asc(),
                )
            ).all()
        )
        return [EstimacionService._enriquecer_estimacion(session, e) for e in lista]

    @staticmethod
    def eliminar_borrador(session: Session, id_estimacion: int) -> dict:
        """Elimina físicamente una estimación únicamente mientras se encuentre en estado BORRADOR."""
        est = EstimacionService.obtener_por_id(session, id_estimacion)
        cat_est = session.get(CatEstatus, est.id_estatus)
        if not cat_est or cat_est.clave != "BORRADOR":
            raise HTTPException(
                status_code=400,
                detail="RNF-SEG-02: Solo se pueden eliminar estimaciones en estado BORRADOR.",
            )
        detalles_prev = list(
            session.exec(
                select(EstimacionDetalles).where(
                    EstimacionDetalles.id_estimacion == est.id_estimacion
                )
            ).all()
        )
        for d in detalles_prev:
            session.delete(d)
        session.flush()
        session.delete(est)
        session.commit()
        return {"detalle": f"Estimación {id_estimacion} en borrador eliminada correctamente."}

    @staticmethod
    def enviar_a_revision(
        session: Session, id_estimacion: int, superintendente: Usuarios, ip_origen: str
    ) -> models.EstimacionPublic:
        """Envía una estimación a revisión técnica validando reporte firmado, avance físico y plazo de 15 días."""
        est = EstimacionService.obtener_por_id(session, id_estimacion)
        obra = verificar_obra_en_ejecucion(
            session,
            est.id_obra,
            mensaje_error="La obra debe encontrarse en estado EN_EJECUCION para enviar estimaciones a revisión.",
        )

        cat_est = session.get(CatEstatus, est.id_estatus)
        clave_actual = cat_est.clave if cat_est else ""
        if clave_actual not in {"BORRADOR", "RECHAZADA", "OBSERVADA"}:
            raise HTTPException(
                status_code=400,
                detail=f"La estimación en estado '{clave_actual}' no puede enviarse a revisión.",
            )

        # El envío requiere respaldo de un reporte de supervisión firmado dentro del periodo.
        id_rep_firmado = EstimacionService._obtener_estatus_id(session, "REPORTE", "FIRMADO")
        reporte_respaldo = session.exec(
            select(ReporteDiarioSupervision).where(
                ReporteDiarioSupervision.id_obra == est.id_obra,
                ReporteDiarioSupervision.id_estatus_reporte == id_rep_firmado,
                col(ReporteDiarioSupervision.fecha_reporte) >= est.periodo_inicio,
                col(ReporteDiarioSupervision.fecha_reporte) <= est.periodo_fin,
            )
        ).first()
        if not reporte_respaldo:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"RN-SUPT-03.8: Para enviar a revisión debe existir al menos un Reporte de Supervisión "
                    f"FIRMADO dentro del periodo ({est.periodo_inicio} a {est.periodo_fin})."
                ),
            )

        pct_fisico_vigente = DirectivoFiniquitoService.obtener_ultimo_avance_fisico(
            session, obra.id_obra
        )
        # Convertir el porcentaje físico vigente en un importe comparable con los montos brutos.
        importe_fisico_equivalente = redondear_2(
            (pct_fisico_vigente / Decimal("100.00")) * obra.presupuesto_total
        )

        otras_estimaciones = list(
            session.exec(
                select(Estimaciones).where(
                    Estimaciones.id_obra == obra.id_obra,
                    col(Estimaciones.id_estimacion) != est.id_estimacion,
                )
            ).all()
        )
        id_rech = EstimacionService._obtener_estatus_id(session, "ESTIMACION", "RECHAZADA")
        bruto_previo = sum(
            (e.monto_bruto for e in otras_estimaciones if e.id_estatus != id_rech),
            Decimal("0.00"),
        )
        if (bruto_previo + est.monto_bruto) > importe_fisico_equivalente:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"RN-SUPT-03.9: El importe bruto acumulado (${bruto_previo + est.monto_bruto:,.2f}) "
                    f"excede el monto equivalente al avance físico real firmado ({pct_fisico_vigente}% = ${importe_fisico_equivalente:,.2f})."
                ),
            )

        # Un reenvío tras observaciones o rechazo abre una nueva versión de subsanación.
        if clave_actual in {"RECHAZADA", "OBSERVADA"}:
            est.version_subsanacion += 1

        bruto, amort, iva_calc, ret_atraso, ret_sfp, neto_calc = (
            EstimacionService._calcular_totales_financieros(
                monto_bruto=est.monto_bruto,
                monto_amortizacion=est.monto_amortizacion,
                retencion_atraso=est.retencion_atraso,
            )
        )
        est.monto_bruto = bruto
        est.monto_amortizacion = amort
        est.iva = iva_calc
        est.retencion_atraso = ret_atraso
        est.retencion_sfp = ret_sfp
        est.monto_neto = neto_calc
        est.id_estatus = EstimacionService._obtener_estatus_id(
            session, "ESTIMACION", "EN_REVISION"
        )
        est.fecha_presentacion = date.today()
        session.add(est)

        hoy = date.today()
        asig_sup = session.exec(
            select(ObrasAsignaciones)
            .join(Usuarios)
            .join(RolUsuario)
            .where(
                ObrasAsignaciones.id_obra == est.id_obra,
                RolUsuario.nombre == "SUPERVISOR",
                col(ObrasAsignaciones.fecha_inicio_asignacion) <= hoy,
                or_(
                    col(ObrasAsignaciones.fecha_fin_asignacion).is_(None),
                    col(ObrasAsignaciones.fecha_fin_asignacion) >= hoy,
                ),
            )
        ).first()
        id_sup_obra = asig_sup.id_usuario if asig_sup else superintendente.id_usuario
        id_est_pend = EstimacionService._obtener_estatus_id(session, "REVISION", "PENDIENTE")

        # Evitar duplicar la revisión pendiente de una misma versión.
        rev_existente = session.exec(
            select(RevisionEstimaciones).where(
                RevisionEstimaciones.id_estimacion == est.id_estimacion,
                RevisionEstimaciones.version_revisada == est.version_subsanacion,
            )
        ).first()
        if not rev_existente:
            nueva_rev = RevisionEstimaciones(
                id_estimacion=est.id_estimacion,
                id_supervisor=id_sup_obra,
                id_estatus_revision=id_est_pend,
                version_revisada=est.version_subsanacion,
                fecha_recepcion=hoy,
                fecha_autorizacion=None,
                monto_autorizado_neto=Decimal("0.00"),
            )
            session.add(nueva_rev)

        session.commit()
        session.refresh(est)

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=superintendente.id_usuario,
            id_obra=est.id_obra,
            tipo_accion="ENVIO_REVISION",
            accion_ejecutada=f"ENVIO_ESTIMACION_{est.id_estimacion}_V{est.version_subsanacion}",
            descripcion=f"Envío a revisión de estimación #{est.numero_estimacion} versión {est.version_subsanacion}",
            ip_origen=ip_origen,
        )
        return EstimacionService._enriquecer_estimacion(session, est)
