from datetime import date, datetime, time, timezone
from decimal import Decimal, ROUND_HALF_UP
from io import BytesIO
from typing import List, Optional, Tuple
from fastapi import HTTPException, status
from sqlmodel import Session, col, func, or_, select
from app.core.security import (
    revalidar_credenciales_y_firmar_sat,
    validar_formato_y_tamano_archivo,
)
from app.models_base import (
    BitacoraNotas,
    CatConceptosMaestro,
    CatEstatus,
    CatTipoEnsayo,
    CatTipoEstimacion,
    CatTipoNotaBitacora,
    CatTipoPoliza,
    CatUnidadesMedida,
    Contratistas,
    ContratoAnticipos,
    Contratos,
    ControlCalidadPruebas,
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

TASA_IVA = Decimal("0.16")
TASA_RETENCION_SFP = Decimal("0.005")


def _redondear_2(valor: Decimal) -> Decimal:
    return valor.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


# ==========================================
# 1. SERVICIO: GESTIÓN DE ESTIMACIONES Y SUBSANACIÓN (RF-SUPT-03, RF-SUPT-07)
# ==========================================
class EstimacionService:
    @staticmethod
    def _obtener_estatus_id(session: Session, ambito: str, clave: str) -> int:
        est = session.exec(
            select(CatEstatus).where(CatEstatus.ambito == ambito, CatEstatus.clave == clave)
        ).first()
        if not est:
            raise HTTPException(
                status_code=500,
                detail=f"Estatus institucional ({ambito}: {clave}) no encontrado en Cat_Estatus."
            )
        return est.id_estatus

    @staticmethod
    def _calcular_totales_financieros(
        monto_bruto: Decimal,
        monto_amortizacion: Decimal,
        retencion_atraso: Decimal,
    ) -> Tuple[Decimal, Decimal, Decimal, Decimal, Decimal, Decimal]:
        bruto = _redondear_2(monto_bruto)
        amort = _redondear_2(monto_amortizacion)
        ret_atraso = _redondear_2(retencion_atraso)

        if amort > bruto:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El monto de amortización no puede ser mayor al monto bruto de la estimación."
            )

        iva = ((bruto - amort) * TASA_IVA).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        ret_sfp = (bruto * TASA_RETENCION_SFP).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        neto = (bruto - amort + iva - ret_atraso - ret_sfp).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        if neto < Decimal("0.00"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Las deducciones y retenciones exceden el importe total de la estimación."
            )
        return bruto, amort, iva, ret_atraso, ret_sfp, neto

    @staticmethod
    def _validar_y_calcular_detalles(
        session: Session,
        id_obra: int,
        detalles_in: List[models.EstimacionDetalleCreate],
        id_estimacion_excluir: Optional[int] = None,
    ) -> Decimal:
        id_rech = EstimacionService._obtener_estatus_id(session, "ESTIMACION", "RECHAZADA")
        vistos: set[int] = set()
        monto_bruto_calc = Decimal("0.00")

        for item in detalles_in:
            if item.id_obra_concepto in vistos:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"El concepto de obra ID {item.id_obra_concepto} está duplicado en el detalle."
                )
            vistos.add(item.id_obra_concepto)

            oc = session.get(ObraConceptos, item.id_obra_concepto)
            if not oc or oc.id_obra != id_obra:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Concepto de obra ID {item.id_obra_concepto} no encontrado en la obra."
                )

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
            tope_cantidad = oc.cantidad_presupuestada + oc.cantidad_adicional_autorizada

            if (acumulado_anterior + item.cantidad_estimada) > tope_cantidad:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Volumen excedido para concepto de obra ID {oc.id_obra_concepto}: "
                        f"acumulado anterior ({acumulado_anterior}) + cantidad estimada ({item.cantidad_estimada}) "
                        f"supera el tope autorizado ({tope_cantidad})."
                    )
                )

            monto_bruto_calc += _redondear_2(item.cantidad_estimada * oc.precio_unitario)

        return _redondear_2(monto_bruto_calc)

    @staticmethod
    def _obtener_contexto_anticipo_ejercicio(
        session: Session,
        id_obra: int,
        ejercicio_fiscal: int,
        id_estimacion_excluir: Optional[int] = None,
        solo_anteriores_a: Optional[Estimaciones] = None,
    ) -> Tuple[Decimal, Decimal, Decimal, Decimal]:
        """
        Obtiene (monto_anticipo_ejercicio, porcentaje_amortizacion_default,
        amortizacion_acumulada_anterior, saldo_por_amortizar) para el ejercicio fiscal.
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
            monto_ant_ej = _redondear_2(anticipo_anual.monto_anticipo)
            pct_default = anticipo_anual.porcentaje_amortizacion_default
            filtrar_por_anio = True
        else:
            monto_ant_ej = _redondear_2(contrato.monto_anticipo) if contrato else Decimal("0.00")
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
        if filtrar_por_anio:
            otras = [e for e in otras if e.periodo_inicio.year == ejercicio_fiscal]

        amort_acum_anterior = _redondear_2(
            sum((e.monto_amortizacion for e in otras), Decimal("0.00"))
        )
        saldo_por_amortizar = _redondear_2(
            max(Decimal("0.00"), monto_ant_ej - amort_acum_anterior)
        )
        return monto_ant_ej, pct_default, amort_acum_anterior, saldo_por_amortizar

    @staticmethod
    def _enriquecer_estimacion(session: Session, est: Estimaciones) -> models.EstimacionPublic:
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
        advertencias_calidad = RevisionEstimacionService.obtener_advertencias_calidad(
            session, est.id_obra
        )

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
        ip_origen: str
    ) -> models.EstimacionPublic:
        obra = session.get(Obras, estimacion_in.id_obra)
        if not obra:
            raise HTTPException(status_code=404, detail="La obra especificada no existe.")

        est_obra = session.get(CatEstatus, obra.id_estatus)
        if not est_obra or est_obra.clave != "EN_EJECUCION":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"RN-ADM-04.3 / RF-SUPT-03: No se pueden registrar estimaciones mientras la obra "
                    f"se encuentre en estado '{est_obra.clave if est_obra else 'DESCONOCIDO'}'. Debe estar EN_EJECUCION."
                )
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
                    col(BitacoraNotas.firmada).is_(True)
                )
            ).first()
        if not nota_apertura:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="RF-SUPT-03: Precondición incumplida. La obra requiere Nota de Apertura firmada por el Residente."
            )

        tiene_catalogo = session.exec(
            select(ObraConceptos).where(ObraConceptos.id_obra == obra.id_obra)
        ).first()
        if not tiene_catalogo:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="RF-SUPT-03: La obra debe contar con su Catálogo de Conceptos cargado."
            )

        if estimacion_in.periodo_fin < estimacion_in.periodo_inicio:
            raise HTTPException(status_code=400, detail="La fecha fin del periodo no puede ser menor a la de inicio.")

        if estimacion_in.detalles:
            monto_bruto_base = EstimacionService._validar_y_calcular_detalles(
                session=session,
                id_obra=obra.id_obra,
                detalles_in=estimacion_in.detalles,
            )
        elif estimacion_in.monto_bruto is not None:
            monto_bruto_base = estimacion_in.monto_bruto
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Debe enviar 'detalles' por concepto o capturar 'monto_bruto' mayor a 0."
            )

        ejercicio_fiscal = estimacion_in.periodo_inicio.year
        monto_ant_ej, pct_amort_default, _, saldo_por_amortizar = (
            EstimacionService._obtener_contexto_anticipo_ejercicio(
                session=session,
                id_obra=obra.id_obra,
                ejercicio_fiscal=ejercicio_fiscal,
            )
        )

        if estimacion_in.monto_amortizacion is None:
            amort_sugerida = _redondear_2(monto_bruto_base * pct_amort_default)
            monto_amort_input = min(amort_sugerida, saldo_por_amortizar, monto_bruto_base)
        else:
            monto_amort_input = _redondear_2(estimacion_in.monto_amortizacion)
            if monto_amort_input > Decimal("0.00") and monto_amort_input > saldo_por_amortizar:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"El monto de amortización (${monto_amort_input:,.2f}) excede el saldo por amortizar "
                        f"del anticipo para el ejercicio {ejercicio_fiscal} (${saldo_por_amortizar:,.2f} de ${monto_ant_ej:,.2f})."
                    )
                )

        bruto, amort, iva_calc, ret_atraso, ret_sfp, neto_calc = (
            EstimacionService._calcular_totales_financieros(
                monto_bruto=monto_bruto_base,
                monto_amortizacion=monto_amort_input,
                retencion_atraso=estimacion_in.retencion_atraso,
            )
        )

        tipo_est = session.get(CatTipoEstimacion, estimacion_in.id_tipo_estimacion)
        if not tipo_est or not tipo_est.activo:
            raise HTTPException(status_code=404, detail="Tipo de estimación no encontrado o inactivo.")

        # RN-SUPT-03.7: Numeración secuencial 1..n independiente por (id_obra, id_tipo_estimacion)
        duplicado_num = session.exec(
            select(Estimaciones).where(
                Estimaciones.id_obra == obra.id_obra,
                Estimaciones.id_tipo_estimacion == estimacion_in.id_tipo_estimacion,
                Estimaciones.numero_estimacion == estimacion_in.numero_estimacion
            )
        ).first()
        if duplicado_num:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"RN-SUPT-03.7: Ya existe la estimación #{estimacion_in.numero_estimacion} "
                    f"de tipo '{tipo_est.clave}' en esta obra."
                )
            )

        ultimo_num_tipo = session.exec(
            select(func.max(col(Estimaciones.numero_estimacion))).where(
                Estimaciones.id_obra == obra.id_obra,
                Estimaciones.id_tipo_estimacion == estimacion_in.id_tipo_estimacion,
            )
        ).one() or 0
        esperado_num = int(ultimo_num_tipo) + 1
        if estimacion_in.numero_estimacion != esperado_num:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"RN-SUPT-03.7: La numeración para estimaciones de tipo '{tipo_est.clave}' debe ser "
                    f"secuencial (1..n). Número esperado: {esperado_num}, recibido: {estimacion_in.numero_estimacion}."
                )
            )

        if tipo_est.clave == "ORDINARIA":
            ordinarias_previas = list(
                session.exec(
                    select(Estimaciones).where(
                        Estimaciones.id_obra == obra.id_obra,
                        Estimaciones.id_tipo_estimacion == tipo_est.id_tipo_estimacion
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
                        )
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
            monto_neto=neto_calc
        )
        session.add(nueva)
        session.flush()

        for det in estimacion_in.detalles:
            session.add(
                EstimacionDetalles(
                    id_estimacion=nueva.id_estimacion,
                    id_obra_concepto=det.id_obra_concepto,
                    cantidad_estimada=_redondear_2(det.cantidad_estimada),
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
            ip_origen=ip_origen
        )
        return EstimacionService._enriquecer_estimacion(session, nueva)

    @staticmethod
    def corregir_borrador_o_rechazada(
        session: Session, id_estimacion: int, est_in: models.EstimacionUpdate
    ) -> models.EstimacionPublic:
        """RF-SUPT-07: Permite al Superintendente ajustar fechas, montos y detalles en BORRADOR o tras un RECHAZO."""
        est = EstimacionService.obtener_por_id(session, id_estimacion)
        cat_est = session.get(CatEstatus, est.id_estatus)
        if not cat_est or cat_est.clave not in {"BORRADOR", "RECHAZADA", "OBSERVADA"}:
            raise HTTPException(
                status_code=400,
                detail="RNF-SEG-02: Solo se pueden corregir estimaciones en estado BORRADOR o RECHAZADA."
            )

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
                    detail="La fecha fin del periodo no puede ser menor a la fecha de inicio."
                )

            obra = session.get(Obras, est.id_obra)
            if obra and (nuevo_inicio < obra.fecha_inicio or nuevo_fin > obra.fecha_fin):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"El periodo ({nuevo_inicio} a {nuevo_fin}) debe estar dentro del rango "
                        f"contractual de la obra ({obra.fecha_inicio} a {obra.fecha_fin})."
                    )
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
                            )
                        )

            est.periodo_inicio = nuevo_inicio
            est.periodo_fin = nuevo_fin

        nuevo_bruto = est.monto_bruto
        if est_in.detalles is not None:
            if est_in.detalles:
                nuevo_bruto = EstimacionService._validar_y_calcular_detalles(
                    session=session,
                    id_obra=est.id_obra,
                    detalles_in=est_in.detalles,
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
                        cantidad_estimada=_redondear_2(det.cantidad_estimada),
                    )
                )
        elif est_in.monto_bruto is not None:
            nuevo_bruto = est_in.monto_bruto

        nueva_amort = (
            _redondear_2(est_in.monto_amortizacion)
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
                    )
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
        est = session.get(Estimaciones, id_estimacion)
        if not est:
            raise HTTPException(status_code=404, detail="Estimación no encontrada.")
        return est

    @staticmethod
    def obtener_detalle_public(session: Session, id_estimacion: int) -> models.EstimacionPublicDetalle:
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
            select(FacturacionEstimacion).where(FacturacionEstimacion.id_estimacion == id_estimacion)
        ).first()
        pago = session.get(EstimacionesPagadas, id_estimacion)

        return models.EstimacionPublicDetalle(
            **base.model_dump(),
            detalles=[models.EstimacionDetallePublic(**d.model_dump()) for d in detalles],
            revisiones=revisiones,
            facturacion=models.FacturacionEstimacionPublic(**factura.model_dump()) if factura else None,
            pago=models.EstimacionPagadaPublic(**pago.model_dump()) if pago else None
        )

    @staticmethod
    def obtener_caratula(
        session: Session, id_estimacion: int
    ) -> models.EstimacionCaratulaPublic:
        """Calcula en vivo la carátula completa de la estimación por consulta + cálculo (sin duplicar datos en BD)."""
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

        importe_estimado = _redondear_2(est.monto_bruto)
        acumulado_anterior = _redondear_2(
            sum((e.monto_bruto for e in estimaciones_anteriores), Decimal("0.00"))
        )
        acumulado_actual = _redondear_2(acumulado_anterior + importe_estimado)
        saldo_por_estimar = _redondear_2(max(Decimal("0.00"), monto_contrato - acumulado_actual))

        amortizacion_actual = _redondear_2(est.monto_amortizacion)
        amortizacion_acumulada_actual = _redondear_2(
            amortizacion_acumulada_anterior + amortizacion_actual
        )
        saldo_por_amortizar = _redondear_2(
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
                det_acum_ant = _redondear_2(
                    sum((dp.cantidad_estimada for dp in det_prevs), Decimal("0.00"))
                )
            else:
                det_acum_ant = Decimal("0.00")

            det_cant = _redondear_2(det.cantidad_estimada)
            det_acum_act = _redondear_2(det_acum_ant + det_cant)
            tope_cant = (
                (oc.cantidad_presupuestada + oc.cantidad_adicional_autorizada)
                if oc
                else Decimal("0.00")
            )
            det_saldo = _redondear_2(max(Decimal("0.00"), tope_cant - det_acum_act))
            pu = _redondear_2(oc.precio_unitario) if oc else Decimal("0.00")
            det_importe = _redondear_2(det_cant * pu)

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
            monto_contrato=_redondear_2(monto_contrato),
            monto_anticipo=_redondear_2(monto_anticipo),
            ejercicio_fiscal=ejercicio_fiscal,
            monto_anticipo_ejercicio=_redondear_2(monto_anticipo_ejercicio),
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
            iva=_redondear_2(est.iva),
            retencion_atraso=_redondear_2(est.retencion_atraso),
            retencion_sfp=_redondear_2(est.retencion_sfp),
            total_neto=_redondear_2(est.monto_neto),
            detalles=detalles_caratula,
        )

    @staticmethod
    def exportar_excel_estimacion(
        session: Session, id_estimacion: int
    ) -> Tuple[BytesIO, str]:
        """Genera un archivo .xlsx con las 2 hojas ('Caratula de estimacion' y 'Hoja Portada') y fórmulas de Excel."""
        import openpyxl
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter

        caratula = EstimacionService.obtener_caratula(session, id_estimacion)

        wb = openpyxl.Workbook()
        ws = wb.active
        assert ws is not None
        ws.title = "Caratula de estimacion"

        # Estilos base
        font_titulo = Font(name="Calibri", size=14, bold=True, color="FFFFFF")
        font_seccion = Font(name="Calibri", size=11, bold=True, color="1F4E78")
        font_label = Font(name="Calibri", size=10, bold=True)
        font_normal = Font(name="Calibri", size=10)
        font_header = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
        fill_titulo = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
        fill_seccion = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")
        fill_total = PatternFill(start_color="E2EFDA", end_color="E2EFDA", fill_type="solid")
        thin = Side(style="thin", color="BFBFBF")
        border_all = Border(left=thin, right=thin, top=thin, bottom=thin)
        fmt_moneda = "$#,##0.00"
        fmt_num = "#,##0.00"

        def _fmt_fecha(f: Optional[date]) -> str:
            return f.isoformat() if f else "N/A"

        # --- HOJA 1: Caratula de estimacion ---
        ws.merge_cells("A1:J1")
        ws["A1"] = "CARÁTULA DE ESTIMACIÓN DE OBRA PÚBLICA"
        ws["A1"].font = font_titulo
        ws["A1"].fill = fill_titulo
        ws["A1"].alignment = Alignment(horizontal="center", vertical="center")
        ws.row_dimensions[1].height = 26

        # Encabezado de obra, contratista, contrato y fianzas (Filas 3..11)
        encabezado_izq = [
            (3, "Obra:", caratula.nombre_obra),
            (4, "Lugar de la obra:", caratula.lugar_obra or "N/A"),
            (5, "Contratista:", caratula.razon_social_contratista or "N/A"),
            (6, "RFC:", caratula.rfc_contratista or "N/A"),
            (7, "Registro IVA:", caratula.registro_iva or "N/A"),
            (8, "Registro CMIC:", caratula.registro_cmic or "N/A"),
            (9, "Registro Padrón:", caratula.registro_padron or "N/A"),
            (10, "Ejercicio Fiscal Anticipo:", str(caratula.ejercicio_fiscal)),
            (11, "Monto Anticipo Ejercicio:", float(caratula.monto_anticipo_ejercicio)),
        ]
        for fila, lbl, val in encabezado_izq:
            ws[f"A{fila}"] = lbl
            ws[f"A{fila}"].font = font_label
            ws.merge_cells(f"B{fila}:E{fila}")
            ws[f"B{fila}"] = val
            ws[f"B{fila}"].font = font_normal
            if fila == 11:
                ws[f"B{fila}"].number_format = fmt_moneda

        encabezado_der = [
            (3, "No. Contrato:", caratula.numero_contrato or "N/A"),
            (4, "Fecha Contrato:", _fmt_fecha(caratula.fecha_contrato)),
            (5, "No. Adendum:", caratula.numero_adendum or "N/A"),
            (6, "Fecha Adendum:", _fmt_fecha(caratula.fecha_adendum)),
            (
                7,
                "Fianza Cumplimiento:",
                f"{caratula.numero_fianza_cumplimiento or 'N/A'} (Emisión: {_fmt_fecha(caratula.fecha_emision_fianza_cumplimiento)})",
            ),
            (
                8,
                "Fianza Anticipo:",
                f"{caratula.numero_fianza_anticipo or 'N/A'} (Emisión: {_fmt_fecha(caratula.fecha_emision_fianza_anticipo)})",
            ),
            (9, "Estimación No. / Tipo:", f"#{caratula.numero_estimacion} - {caratula.tipo_estimacion}"),
            (10, "Periodo:", f"{caratula.periodo_inicio.isoformat()} al {caratula.periodo_fin.isoformat()}"),
            (11, "Fecha Presentación:", caratula.fecha_presentacion.isoformat()),
        ]
        for fila, lbl, val in encabezado_der:
            ws.merge_cells(f"G{fila}:H{fila}")
            ws[f"G{fila}"] = lbl
            ws[f"G{fila}"].font = font_label
            ws.merge_cells(f"I{fila}:J{fila}")
            ws[f"I{fila}"] = val
            ws[f"I{fila}"].font = font_normal

        # Bloque de control de contrato (A13:E21) y resumen financiero (G13:J21)
        ws.merge_cells("A13:E13")
        ws["A13"] = "ESTADO FINANCIERO DEL CONTRATO Y ANTICIPO"
        ws["A13"].font = font_seccion
        ws["A13"].fill = fill_seccion

        ws.merge_cells("G13:J13")
        ws["G13"] = "LIQUIDACIÓN DE LA ESTIMACIÓN"
        ws["G13"].font = font_seccion
        ws["G13"].fill = fill_seccion

        # Detalle de conceptos (inicia en fila 24 -> renglones 25..last_detail_row)
        fila_header_det = 24
        fila_inicio_det = 25
        fila_fin_det = fila_inicio_det + len(caratula.detalles) - 1

        formula_importe_est = (
            f"=SUM(I{fila_inicio_det}:I{fila_fin_det})"
            if caratula.detalles
            else float(caratula.importe_estimado)
        )

        # Bloque izquierdo: filas 14..21
        filas_izq = [
            (14, "Importe del contrato", float(caratula.monto_contrato), False),
            (15, "Acumulado anterior", float(caratula.acumulado_anterior), False),
            (16, "Importe de esta estimación", formula_importe_est, False),
            (17, "Acumulado actual", "=E15+E16", True),
            (18, "Saldo por estimar", "=E14-E17", False),
            (19, "Amortización acumulada anterior", float(caratula.amortizacion_acumulada_anterior), False),
            (20, "Amortización acumulada actual", "=E19+J15", False),
            (21, "Saldo por amortizar (ejercicio)", "=B11-E20", True),
        ]
        for fila, lbl, val, resaltar in filas_izq:
            ws.merge_cells(f"A{fila}:D{fila}")
            ws[f"A{fila}"] = lbl
            ws[f"A{fila}"].font = font_label if resaltar else font_normal
            ws[f"E{fila}"] = val
            ws[f"E{fila}"].font = font_label if resaltar else font_normal
            ws[f"E{fila}"].number_format = fmt_moneda
            ws[f"E{fila}"].border = border_all
            if resaltar:
                ws[f"A{fila}"].fill = fill_total
                ws[f"E{fila}"].fill = fill_total

        # Bloque derecho: filas 14..21 con fórmulas exactas (=J16*0.16, =J14*0.005)
        filas_der = [
            (14, "Importe de esta estimación", "=E16", False),
            (15, "Amortización de anticipo", float(caratula.amortizacion_actual), False),
            (16, "Subtotal", "=J14-J15", False),
            (17, "I.V.A. (16%)", "=J16*0.16", False),
            (18, "Subtotal con I.V.A.", "=J16+J17", False),
            (19, "Retención por atraso", float(caratula.retencion_atraso), False),
            (20, "Retención S.F.P. (0.5%)", "=J14*0.005", False),
            (21, "Alcance líquido / Total neto", "=J18-J19-J20", True),
        ]
        for fila, lbl, val, resaltar in filas_der:
            ws.merge_cells(f"G{fila}:I{fila}")
            ws[f"G{fila}"] = lbl
            ws[f"G{fila}"].font = font_label if resaltar else font_normal
            ws[f"J{fila}"] = val
            ws[f"J{fila}"].font = font_label if resaltar else font_normal
            ws[f"J{fila}"].number_format = fmt_moneda
            ws[f"J{fila}"].border = border_all
            if resaltar:
                ws[f"G{fila}"].fill = fill_total
                ws[f"J{fila}"].fill = fill_total

        # Tabla de conceptos estimados
        ws.merge_cells("A23:I23")
        ws["A23"] = "DESGLOSE DE CONCEPTOS ESTIMADOS"
        ws["A23"].font = font_seccion
        ws["A23"].fill = fill_seccion

        headers_det = [
            "Clave",
            "Descripción",
            "Unidad",
            "Acum. Anterior",
            "Cant. Estimada",
            "Acum. Actual",
            "Saldo",
            "Precio Unitario",
            "Importe",
        ]
        for idx, h in enumerate(headers_det, start=1):
            celda = ws.cell(fila_header_det, idx, h)
            celda.font = font_header
            celda.fill = fill_titulo
            celda.alignment = Alignment(horizontal="center", vertical="center")
            celda.border = border_all

        for offset, det in enumerate(caratula.detalles):
            r = fila_inicio_det + offset
            ws.cell(r, 1, det.clave_concepto).border = border_all
            ws.cell(r, 2, det.descripcion).border = border_all
            c_uni = ws.cell(r, 3, det.unidad)
            c_uni.alignment = Alignment(horizontal="center")
            c_uni.border = border_all

            c_ant = ws.cell(r, 4, float(det.acumulado_anterior))
            c_ant.number_format = fmt_num
            c_ant.border = border_all

            c_est = ws.cell(r, 5, float(det.cantidad_estimada))
            c_est.number_format = fmt_num
            c_est.border = border_all

            c_act = ws.cell(r, 6, f"=D{r}+E{r}")
            c_act.number_format = fmt_num
            c_act.border = border_all

            c_sal = ws.cell(r, 7, float(det.saldo))
            c_sal.number_format = fmt_num
            c_sal.border = border_all

            c_pu = ws.cell(r, 8, float(det.precio_unitario))
            c_pu.number_format = fmt_moneda
            c_pu.border = border_all

            c_imp = ws.cell(r, 9, f"=E{r}*H{r}")
            c_imp.number_format = fmt_moneda
            c_imp.border = border_all

        if caratula.detalles:
            fila_tot_det = fila_fin_det + 1
            ws.merge_cells(f"A{fila_tot_det}:H{fila_tot_det}")
            ws[f"A{fila_tot_det}"] = "TOTAL IMPORTE ESTIMADO"
            ws[f"A{fila_tot_det}"].font = font_label
            ws[f"A{fila_tot_det}"].alignment = Alignment(horizontal="right")
            ws[f"A{fila_tot_det}"].fill = fill_total
            c_tot = ws.cell(fila_tot_det, 9, f"=SUM(I{fila_inicio_det}:I{fila_fin_det})")
            c_tot.font = font_label
            c_tot.number_format = fmt_moneda
            c_tot.fill = fill_total
            c_tot.border = border_all

        anchos_car = [18, 42, 10, 16, 16, 16, 16, 16, 18, 18]
        for i, ancho in enumerate(anchos_car, start=1):
            ws.column_dimensions[get_column_letter(i)].width = ancho

        # --- HOJA 2: Hoja Portada ---
        ws_p = wb.create_sheet(title="Hoja Portada")
        ws_p.merge_cells("A1:F1")
        ws_p["A1"] = "PORTADA DE ESTIMACIÓN DE OBRA PÚBLICA"
        ws_p["A1"].font = font_titulo
        ws_p["A1"].fill = fill_titulo
        ws_p["A1"].alignment = Alignment(horizontal="center", vertical="center")
        ws_p.row_dimensions[1].height = 28

        portada_filas = [
            (3, "OBRA:", caratula.nombre_obra, None),
            (4, "LUGAR DE LA OBRA:", caratula.lugar_obra or "N/A", None),
            (5, "CONTRATISTA:", caratula.razon_social_contratista or "N/A", None),
            (6, "R.F.C.:", caratula.rfc_contratista or "N/A", None),
            (7, "REGISTRO I.V.A.:", caratula.registro_iva or "N/A", None),
            (8, "REGISTRO C.M.I.C.:", caratula.registro_cmic or "N/A", None),
            (9, "REGISTRO PADRÓN:", caratula.registro_padron or "N/A", None),
            (10, "NO. DE CONTRATO:", caratula.numero_contrato or "N/A", None),
            (11, "FECHA DE CONTRATO:", _fmt_fecha(caratula.fecha_contrato), None),
            (12, "NO. / FECHA DE ADENDUM:", f"{caratula.numero_adendum or 'N/A'} / {_fmt_fecha(caratula.fecha_adendum)}", None),
            (13, "FIANZA CUMPLIMIENTO:", f"{caratula.numero_fianza_cumplimiento or 'N/A'} ({_fmt_fecha(caratula.fecha_emision_fianza_cumplimiento)})", None),
            (14, "FIANZA ANTICIPO:", f"{caratula.numero_fianza_anticipo or 'N/A'} ({_fmt_fecha(caratula.fecha_emision_fianza_anticipo)})", None),
            (15, "ESTIMACIÓN NO. / TIPO:", f"#{caratula.numero_estimacion} ({caratula.tipo_estimacion})", None),
            (16, "PERIODO DE EJECUCIÓN:", f"{caratula.periodo_inicio.isoformat()} al {caratula.periodo_fin.isoformat()}", None),
            (17, "FECHA DE PRESENTACIÓN:", caratula.fecha_presentacion.isoformat(), None),
            (19, "MONTO CONTRATADO:", "='Caratula de estimacion'!E14", fmt_moneda),
            (20, "IMPORTE DE ESTA ESTIMACIÓN:", "='Caratula de estimacion'!E16", fmt_moneda),
            (21, "ACUMULADO ACTUAL:", "='Caratula de estimacion'!E17", fmt_moneda),
            (22, "SALDO POR ESTIMAR:", "='Caratula de estimacion'!E18", fmt_moneda),
            (23, "AMORTIZACIÓN DE ANTICIPO:", "='Caratula de estimacion'!J15", fmt_moneda),
            (24, "I.V.A. (16%):", "='Caratula de estimacion'!J17", fmt_moneda),
            (25, "RETENCIÓN POR ATRASO:", "='Caratula de estimacion'!J19", fmt_moneda),
            (26, "RETENCIÓN S.F.P. (0.5%):", "='Caratula de estimacion'!J20", fmt_moneda),
            (27, "TOTAL NETO A PAGAR:", "='Caratula de estimacion'!J21", fmt_moneda),
        ]
        for fila, lbl, val, num_fmt in portada_filas:
            ws_p.merge_cells(f"A{fila}:B{fila}")
            ws_p[f"A{fila}"] = lbl
            ws_p[f"A{fila}"].font = font_label
            ws_p.merge_cells(f"C{fila}:F{fila}")
            ws_p[f"C{fila}"] = val
            ws_p[f"C{fila}"].font = font_label if fila == 27 else font_normal
            if num_fmt:
                ws_p[f"C{fila}"].number_format = num_fmt
            if fila == 27:
                ws_p[f"A{fila}"].fill = fill_total
                ws_p[f"C{fila}"].fill = fill_total
            ws_p[f"C{fila}"].border = border_all

        ws_p["A31"] = "ELABORÓ (SUPERINTENDENTE)"
        ws_p["A31"].font = font_label
        ws_p["C31"] = "REVISÓ (SUPERVISOR)"
        ws_p["C31"].font = font_label
        ws_p["E31"] = "AUTORIZÓ (RESIDENTE)"
        ws_p["E31"].font = font_label

        anchos_por = [18, 16, 20, 18, 20, 18]
        for i, ancho in enumerate(anchos_por, start=1):
            ws_p.column_dimensions[get_column_letter(i)].width = ancho

        buffer = BytesIO()
        wb.save(buffer)
        buffer.seek(0)
        nombre_archivo = f"estimacion_{caratula.tipo_estimacion.lower()}_{caratula.numero_estimacion}.xlsx"
        return buffer, nombre_archivo

    @staticmethod
    def consultar_por_obra(
        session: Session,
        id_obra: int,
        id_tipo_estimacion: Optional[int] = None,
    ) -> List[models.EstimacionPublic]:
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
        est = EstimacionService.obtener_por_id(session, id_estimacion)
        cat_est = session.get(CatEstatus, est.id_estatus)
        if not cat_est or cat_est.clave != "BORRADOR":
            raise HTTPException(
                status_code=400,
                detail="RNF-SEG-02: Solo se pueden eliminar estimaciones en estado BORRADOR."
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
        """
        RN-SUPT-03.8, RN-SUPT-03.9, RN-SUPT-07.2 y RN-SUP-06.1:
        - Verifica que exista al menos un Reporte de Supervisión FIRMADO dentro del periodo de la estimación.
        - Verifica que el acumulado bruto no rebase el importe equivalente al avance físico real firmado.
        - Si proviene de RECHAZADA, incrementa version_subsanacion y crea un nuevo registro en Revision_Estimaciones.
        """
        est = EstimacionService.obtener_por_id(session, id_estimacion)
        obra = session.get(Obras, est.id_obra)
        if not obra:
            raise HTTPException(status_code=404, detail="Obra no encontrada.")

        est_obra = session.get(CatEstatus, obra.id_estatus)
        if est_obra and est_obra.clave != "EN_EJECUCION":
            raise HTTPException(
                status_code=400,
                detail=f"La obra se encuentra en estado '{est_obra.clave}'; no se pueden enviar estimaciones a revisión."
            )

        cat_est = session.get(CatEstatus, est.id_estatus)
        clave_actual = cat_est.clave if cat_est else ""
        if clave_actual not in {"BORRADOR", "RECHAZADA", "OBSERVADA"}:
            raise HTTPException(
                status_code=400,
                detail=f"La estimación en estado '{clave_actual}' no puede enviarse a revisión."
            )

        # RN-SUPT-03.8: Debe existir al menos un Reporte de Supervisión FIRMADO dentro del periodo (3NF)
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
                )
            )

        # RN-SUPT-03.9: El importe bruto acumulado no puede rebasar el equivalente al avance físico vigente
        pct_fisico_vigente = DirectivoFiniquitoService.obtener_ultimo_avance_fisico(session, obra.id_obra)
        importe_fisico_equivalente = _redondear_2(
            (pct_fisico_vigente / Decimal("100.00")) * obra.presupuesto_total
        )

        otras_estimaciones = list(
            session.exec(
                select(Estimaciones).where(
                    Estimaciones.id_obra == obra.id_obra,
                    col(Estimaciones.id_estimacion) != est.id_estimacion
                )
            ).all()
        )
        # Sumar estimaciones activas (no rechazadas)
        id_rech = EstimacionService._obtener_estatus_id(session, "ESTIMACION", "RECHAZADA")
        bruto_previo = sum(
            (e.monto_bruto for e in otras_estimaciones if e.id_estatus != id_rech),
            Decimal("0.00")
        )
        if (bruto_previo + est.monto_bruto) > importe_fisico_equivalente:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"RN-SUPT-03.9: El importe bruto acumulado (${bruto_previo + est.monto_bruto:,.2f}) "
                    f"excede el monto equivalente al avance físico real firmado ({pct_fisico_vigente}% = ${importe_fisico_equivalente:,.2f})."
                )
            )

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
        est.id_estatus = EstimacionService._obtener_estatus_id(session, "ESTIMACION", "EN_REVISION")
        est.fecha_presentacion = date.today()
        session.add(est)

        # RN-SUP-06.1: Estampar fecha_recepcion en Revision_Estimaciones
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

        rev_existente = session.exec(
            select(RevisionEstimaciones).where(
                RevisionEstimaciones.id_estimacion == est.id_estimacion,
                RevisionEstimaciones.version_revisada == est.version_subsanacion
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
                monto_autorizado_neto=Decimal("0.00")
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
            ip_origen=ip_origen
        )
        return EstimacionService._enriquecer_estimacion(session, est)


# ==========================================
# 2. SERVICIO: REVISIÓN TÉCNICA, CANDADO FINANCIERO Y AUTORIZACIÓN DE PAGO (RF-SUP-02, RF-SUP-06, RF-RES-03)
# ==========================================
class RevisionEstimacionService:
    @staticmethod
    def obtener_advertencias_calidad(session: Session, id_obra: int) -> List[str]:
        """RF-SUP-04 / RNF-USA-03: Lista advertencias informativas por ensayos de laboratorio RECHAZADO."""
        est_rech = session.exec(
            select(CatEstatus).where(CatEstatus.ambito == "CALIDAD", CatEstatus.clave == "RECHAZADO")
        ).first()
        if not est_rech:
            return []
        pruebas = list(
            session.exec(
                select(ControlCalidadPruebas)
                .join(ObraConceptos, col(ObraConceptos.id_obra_concepto) == col(ControlCalidadPruebas.id_obra_concepto))
                .where(
                    ObraConceptos.id_obra == id_obra,
                    ControlCalidadPruebas.id_estatus_dictamen == est_rech.id_estatus,
                )
                .order_by(col(ControlCalidadPruebas.fecha_muestreo).desc())
            ).all()
        )
        advertencias: List[str] = []
        for p in pruebas:
            concepto = session.get(ObraConceptos, p.id_obra_concepto)
            maestro = (
                session.get(CatConceptosMaestro, concepto.id_concepto_maestro)
                if concepto else None
            )
            ensayo = session.get(CatTipoEnsayo, p.id_tipo_ensayo)
            clave_c = maestro.clave_concepto if maestro else f"ID {p.id_obra_concepto}"
            nom_ens = ensayo.nombre if ensayo else f"Ensayo ID {p.id_tipo_ensayo}"
            advertencias.append(
                f"RF-SUP-04: Prueba #{p.id_prueba} ({nom_ens}) en concepto {clave_c} "
                f"dictaminada como RECHAZADO (muestreo {p.fecha_muestreo.isoformat()}, valor: {p.valor_obtenido})."
            )
        return advertencias

    @staticmethod
    def _obra_tiene_ensayo_rechazado(session: Session, id_obra: int) -> bool:
        return len(RevisionEstimacionService.obtener_advertencias_calidad(session, id_obra)) > 0

    @staticmethod
    def dictaminar_estimacion(
        session: Session,
        id_estimacion: int,
        dictamen_in: models.DictamenRevisionInput,
        supervisor: Usuarios,
        ip_origen: str
    ) -> models.RevisionEstimacionPublic:
        """
        RF-SUP-02 (Sin Generadores ni Retenciones RF-SUP-05):
        - Exige firma electrónica del Supervisor.
        - Si APROBADA: verifica candado Avance Financiero Real <= Avance Físico Real (Avances_Fisicos)
          y registra un nuevo corte actualizado en Avances_Fisicos.
        - Si RECHAZADA: exige observaciones_rechazo y desbloquea la estimación para subsanación (RF-SUPT-07).
        """
        estimacion = EstimacionService.obtener_por_id(session, id_estimacion)
        cat_est = session.get(CatEstatus, estimacion.id_estatus)
        if not cat_est or cat_est.clave != "EN_REVISION":
            raise HTTPException(
                status_code=400,
                detail="La estimación debe estar en estado EN_REVISION para emitir dictamen."
            )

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
                RevisionEstimaciones.version_revisada == estimacion.version_subsanacion
            )
        ).first()
        if not revision:
            id_pend = EstimacionService._obtener_estatus_id(session, "REVISION", "PENDIENTE")
            revision = RevisionEstimaciones(
                id_estimacion=id_estimacion,
                id_supervisor=supervisor.id_usuario,
                id_estatus_revision=id_pend,
                version_revisada=estimacion.version_subsanacion,
                fecha_recepcion=estimacion.fecha_presentacion
            )

        if dictamen_in.estatus_dictamen == "RECHAZADA":
            if not dictamen_in.observaciones_rechazo or not dictamen_in.observaciones_rechazo.strip():
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="RN-SUP-02.3: Es obligatorio capturar el motivo detallado en 'observaciones_rechazo'."
                )
            revision.id_supervisor = supervisor.id_usuario
            revision.id_estatus_revision = EstimacionService._obtener_estatus_id(session, "REVISION", "RECHAZADA")
            revision.fecha_autorizacion = date.today()
            revision.observaciones_rechazo = dictamen_in.observaciones_rechazo
            revision.monto_autorizado_neto = Decimal("0.00")
            revision.sello_firma_supervisor = sello

            estimacion.id_estatus = EstimacionService._obtener_estatus_id(session, "ESTIMACION", "RECHAZADA")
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
                ip_origen=ip_origen
            )
            advertencias_cal = RevisionEstimacionService.obtener_advertencias_calidad(
                session, estimacion.id_obra
            )
            advertencia_resumen = (
                "ADVERTENCIA (RN-SUP-03.3): La obra cuenta con pruebas de laboratorio dictaminadas como RECHAZADO."
                if advertencias_cal else None
            )
            session.refresh(revision)
            return models.RevisionEstimacionPublic(
                **revision.model_dump(),
                clave_estatus_revision="RECHAZADA",
                advertencia_calidad=advertencia_resumen,
                advertencias_calidad=advertencias_cal,
            )

        # Caso APROBADA
        monto_aut_neto = (
            _redondear_2(dictamen_in.monto_autorizado_neto)
            if dictamen_in.monto_autorizado_neto is not None
            else estimacion.monto_neto
        )
        if monto_aut_neto > estimacion.monto_neto:
            raise HTTPException(
                status_code=400,
                detail="El monto autorizado neto no puede ser mayor al monto neto solicitado en la estimación."
            )

        obra = session.get(Obras, estimacion.id_obra)
        if not obra:
            raise HTTPException(status_code=404, detail="Obra no encontrada.")

        # RN-DIR-01.6 y RN-SUP-02.2: Candado Avance Financiero Real <= Avance Físico Real
        pct_fisico_real = DirectivoFiniquitoService.obtener_ultimo_avance_fisico(session, obra.id_obra)
        id_rev_aprob = EstimacionService._obtener_estatus_id(session, "REVISION", "APROBADA")
        revs_aprob_previas = list(
            session.exec(
                select(RevisionEstimaciones)
                .join(Estimaciones)
                .where(
                    Estimaciones.id_obra == obra.id_obra,
                    RevisionEstimaciones.id_estatus_revision == id_rev_aprob,
                    col(RevisionEstimaciones.id_estimacion) != id_estimacion
                )
            ).all()
        )
        acumulado_financiero = sum((r.monto_autorizado_neto for r in revs_aprob_previas), Decimal("0.00")) + monto_aut_neto
        nuevo_pct_fin = _redondear_2((acumulado_financiero / obra.presupuesto_total) * Decimal("100.00"))

        if nuevo_pct_fin > pct_fisico_real:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Violación de control presupuestal: El avance financiero no puede superar al avance físico real ejecutado"
            )

        revision.id_supervisor = supervisor.id_usuario
        revision.id_estatus_revision = id_rev_aprob
        revision.fecha_autorizacion = date.today()
        revision.monto_autorizado_neto = monto_aut_neto
        revision.sello_firma_supervisor = sello

        estimacion.id_estatus = EstimacionService._obtener_estatus_id(session, "ESTIMACION", "APROBADA")
        estimacion.monto_neto = monto_aut_neto

        session.add(revision)
        session.add(estimacion)
        session.commit()
        session.refresh(revision)

        # Actualizar corte en Avances_Fisicos manteniendo el porcentaje_fisico vigente
        DirectivoFiniquitoService.registrar_corte_avance(
            session=session,
            id_obra=obra.id_obra,
            porcentaje_fisico_nuevo=pct_fisico_real,
            fecha_corte=date.today()
        )

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=supervisor.id_usuario,
            id_obra=estimacion.id_obra,
            tipo_accion="FIRMA",
            accion_ejecutada=f"APROBACION_ESTIMACION_{id_estimacion}_V{estimacion.version_subsanacion}",
            descripcion=f"Aprobación técnica de estimación #{estimacion.numero_estimacion} por ${monto_aut_neto:,.2f}",
            ip_origen=ip_origen
        )

        advertencias_cal = RevisionEstimacionService.obtener_advertencias_calidad(session, obra.id_obra)
        advertencia = (
            "ADVERTENCIA (RN-SUP-03.3): La obra cuenta con pruebas de laboratorio dictaminadas como RECHAZADO."
            if advertencias_cal else None
        )

        session.refresh(revision)
        return models.RevisionEstimacionPublic(
            **revision.model_dump(),
            clave_estatus_revision="APROBADA",
            advertencia_calidad=advertencia,
            advertencias_calidad=advertencias_cal,
        )

    @staticmethod
    def consultar_por_estimacion(session: Session, id_estimacion: int) -> List[models.RevisionEstimacionPublic]:
        est_obj = session.get(Estimaciones, id_estimacion)
        advertencias_cal = (
            RevisionEstimacionService.obtener_advertencias_calidad(session, est_obj.id_obra)
            if est_obj else []
        )
        advertencia_resumen = (
            "ADVERTENCIA (RN-SUP-03.3): La obra cuenta con pruebas de laboratorio dictaminadas como RECHAZADO."
            if advertencias_cal else None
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
        hoy = date.today()
        id_pend = EstimacionService._obtener_estatus_id(session, "REVISION", "PENDIENTE")
        pendientes = list(
            session.exec(
                select(RevisionEstimaciones)
                .join(Estimaciones)
                .where(
                    Estimaciones.id_obra == id_obra,
                    RevisionEstimaciones.id_estatus_revision == id_pend,
                    col(RevisionEstimaciones.fecha_autorizacion).is_(None)
                )
            ).all()
        )

        alertas: List[models.AlertaPlazoRevisionPublic] = []
        for r in pendientes:
            est = session.get(Estimaciones, r.id_estimacion)
            dias = (hoy - r.fecha_recepcion).days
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
                    mensaje=msg
                )
            )
        return alertas

    @staticmethod
    def autorizar_pago_residente(
        session: Session,
        id_estimacion: int,
        aut_in: models.AutorizacionPagoInput,
        residente: Usuarios,
        ip_origen: str
    ) -> models.EstimacionPublic:
        estimacion = EstimacionService.obtener_por_id(session, id_estimacion)
        cat_est = session.get(CatEstatus, estimacion.id_estatus)
        if not cat_est or cat_est.clave != "APROBADA":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="RF-RES-03: La estimación debe contar con dictamen APROBADA por el Supervisor antes de autorizar su pago."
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
        contrato = session.exec(select(Contratos).where(Contratos.id_obra == obra.id_obra)).first()
        techo = contrato.monto_contrato if contrato else obra.presupuesto_total

        id_rev_aprob = EstimacionService._obtener_estatus_id(session, "REVISION", "APROBADA")
        revs_aprob = list(
            session.exec(
                select(RevisionEstimaciones)
                .join(Estimaciones)
                .where(
                    Estimaciones.id_obra == obra.id_obra,
                    RevisionEstimaciones.id_estatus_revision == id_rev_aprob
                )
            ).all()
        )
        acumulado_neto = sum((r.monto_autorizado_neto for r in revs_aprob), Decimal("0.00"))
        if acumulado_neto > techo:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"RN-RES-03.1: El monto autorizado acumulado (${acumulado_neto:,.2f}) excede el techo contractual (${techo:,.2f})."
            )

        metricas = DirectivoFiniquitoService.calcular_avances_obra(session, obra)
        if metricas["pct_fin_real"] > metricas["pct_fisico_real"]:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Violación de control presupuestal: El avance financiero no puede superar al avance físico real ejecutado"
            )

        estimacion.id_estatus = EstimacionService._obtener_estatus_id(session, "ESTIMACION", "AUTORIZADA_PAGO")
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
            ip_origen=ip_origen
        )
        return EstimacionService._enriquecer_estimacion(session, estimacion)


# ==========================================
# 3. SERVICIO: FACTURACIÓN CFDI Y LIQUIDACIÓN (RF-SUPT-06 y Estimaciones_Pagadas)
# ==========================================
class FacturacionPagoService:
    @staticmethod
    def adjuntar_cfdi(
        session: Session, factura_in: models.FacturacionEstimacionCreate
    ) -> FacturacionEstimacion:
        estimacion = EstimacionService.obtener_por_id(session, factura_in.id_estimacion)
        cat_est = session.get(CatEstatus, estimacion.id_estatus)
        if not cat_est or cat_est.clave != "AUTORIZADA_PAGO":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="RF-SUPT-06: Solo se pueden adjuntar archivos fiscales (CFDI) cuando la estimación tiene estatus AUTORIZADA_PAGO."
            )

        validar_formato_y_tamano_archivo(factura_in.ruta_pdf, (".pdf",))
        validar_formato_y_tamano_archivo(factura_in.ruta_xml, (".xml",))

        existente_est = session.exec(
            select(FacturacionEstimacion).where(FacturacionEstimacion.id_estimacion == factura_in.id_estimacion)
        ).first()
        if existente_est:
            raise HTTPException(status_code=400, detail="Esta estimación ya cuenta con CFDI registrado.")

        existente_uuid = session.exec(
            select(FacturacionEstimacion).where(FacturacionEstimacion.folio_fiscal == factura_in.folio_fiscal)
        ).first()
        if existente_uuid:
            raise HTTPException(status_code=400, detail="RN-SUPT-06.1: El folio fiscal (UUID) ya está registrado.")

        rev_aprobada = session.exec(
            select(RevisionEstimaciones)
            .where(
                RevisionEstimaciones.id_estimacion == estimacion.id_estimacion,
                RevisionEstimaciones.version_revisada == estimacion.version_subsanacion
            )
        ).first()
        monto_esperado = rev_aprobada.monto_autorizado_neto if rev_aprobada else estimacion.monto_neto

        if _redondear_2(factura_in.monto_factura) != _redondear_2(monto_esperado):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"RN-SUPT-06.2: El monto de la factura (${factura_in.monto_factura:,.2f}) debe coincidir "
                    f"exactamente con el monto autorizado neto (${monto_esperado:,.2f})."
                )
            )

        nueva_factura = FacturacionEstimacion(
            id_estimacion=factura_in.id_estimacion,
            folio_fiscal=factura_in.folio_fiscal,
            monto_factura=factura_in.monto_factura,
            ruta_pdf=factura_in.ruta_pdf,
            ruta_xml=factura_in.ruta_xml
        )
        session.add(nueva_factura)
        session.commit()
        session.refresh(nueva_factura)
        return nueva_factura

    @staticmethod
    def registrar_liquidacion_pago(
        session: Session, pago_in: models.EstimacionPagadaCreate, usuario: Usuarios, ip_origen: str
    ) -> EstimacionesPagadas:
        estimacion = EstimacionService.obtener_por_id(session, pago_in.id_estimacion)
        factura = session.exec(
            select(FacturacionEstimacion).where(FacturacionEstimacion.id_estimacion == pago_in.id_estimacion)
        ).first()
        if not factura:
            raise HTTPException(
                status_code=400,
                detail="No se puede liquidar una estimación que aún no cuenta con su factura CFDI (PDF y XML)."
            )

        if _redondear_2(pago_in.monto_pagado) != _redondear_2(factura.monto_factura):
            raise HTTPException(
                status_code=400,
                detail=f"El monto pagado (${pago_in.monto_pagado:,.2f}) debe coincidir con la factura (${factura.monto_factura:,.2f})."
            )

        id_est_liq_pago = EstimacionService._obtener_estatus_id(session, "PAGO", "LIQUIDADA")
        id_est_liq_est = EstimacionService._obtener_estatus_id(session, "ESTIMACION", "LIQUIDADA")

        nuevo_pago = EstimacionesPagadas(
            id_estimacion=pago_in.id_estimacion,
            id_estatus_pago=id_est_liq_pago,
            folio_estimacion=pago_in.folio_estimacion,
            monto_pagado=pago_in.monto_pagado,
            fecha_pago=pago_in.fecha_pago
        )
        estimacion.id_estatus = id_est_liq_est

        session.add(nuevo_pago)
        session.add(estimacion)
        session.commit()
        session.refresh(nuevo_pago)

        # Actualizar corte de avance financiero manteniendo el avance físico vigente
        DirectivoFiniquitoService.registrar_corte_avance(
            session=session,
            id_obra=estimacion.id_obra,
            porcentaje_fisico_nuevo=None,
            fecha_corte=pago_in.fecha_pago
        )

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=usuario.id_usuario,
            id_obra=estimacion.id_obra,
            tipo_accion="PAGO",
            accion_ejecutada=f"LIQUIDACION_ESTIMACION_{estimacion.id_estimacion}",
            descripcion=f"Liquidación de estimación #{estimacion.numero_estimacion} con folio {pago_in.folio_estimacion}",
            ip_origen=ip_origen
        )
        return nuevo_pago
