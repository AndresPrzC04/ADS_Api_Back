"""Servicio de tablero ejecutivo, alertas internas, reportes gerenciales y finiquito de obra.

Contexto del módulo:
    Implementa los indicadores directivos de avance físico/financiero (`RF-DIR-01`),
    monitoreo de actividades críticas (`RF-SUP-05`), alertas internas bajo demanda
    (`RNF-USA-03`), exportación binaria en PDF/Excel en memoria (`RF-DIR-03`) y el acta de
    recepción física y finiquito con firma SAT (`RF-RES-05`).

Clases contenidas:
    - `DirectivoFiniquitoService`: Dashboard ejecutivo, alertas, actividades críticas,
      exportación PDF/XLSX y cierre contractual por finiquito.
"""

from datetime import date, datetime, timezone
from decimal import Decimal
from io import BytesIO
from typing import Any, Dict, List, Literal, Optional, Tuple
from fastapi import HTTPException, status
from sqlmodel import Session, col, func, or_, select

from app.core.domain_helpers import obtener_estatus_por_clave, redondear_2
from app.core.security import revalidar_credenciales_y_firmar_sat
from app.models_base import (
    AvancesFisicos,
    BitacoraNotas,
    CatConceptosMaestro,
    CatEstatus,
    CatTipoEnsayo,
    CatTipoEstimacion,
    CatTipoNotaBitacora,
    Contratistas,
    Contratos,
    ControlCalidadPruebas,
    EstimacionDetalles,
    Estimaciones,
    EstimacionesPagadas,
    EvidenciaAdjunta,
    ObraConceptos,
    Obras,
    ObrasAsignaciones,
    RevisionEstimaciones,
    Usuarios,
)
from app.modules.usuarios_accesos.service import AuditoriaService
from . import models
from .obra_service import ObraContratoService


class DirectivoFiniquitoService:
    """Calcula avances físico-financieros, tablero ejecutivo, reportes gerenciales, alertas y finiquito."""

    @staticmethod
    def obtener_ultimo_avance_fisico(session: Session, id_obra: int) -> Decimal:
        """Retorna el último porcentaje de avance físico registrado para la obra."""
        ultimo = session.exec(
            select(AvancesFisicos)
            .where(AvancesFisicos.id_obra == id_obra)
            .order_by(col(AvancesFisicos.id_avance).desc())
        ).first()
        return ultimo.porcentaje_fisico if ultimo else Decimal("0.00")

    @staticmethod
    def calcular_avances_obra(
        session: Session, obra: Obras, fecha_corte: Optional[date] = None
    ) -> dict:
        """Calcula porcentajes físico programado, físico real, financiero autorizado/pagado y alertas."""
        corte = fecha_corte or date.today()
        contrato = session.exec(
            select(Contratos).where(Contratos.id_obra == obra.id_obra)
        ).first()
        monto_contrato = contrato.monto_contrato if contrato else obra.presupuesto_total

        pct_fisico_real = DirectivoFiniquitoService.obtener_ultimo_avance_fisico(
            session, obra.id_obra
        )

        conceptos_programados = list(
            session.exec(
                select(ObraConceptos).where(
                    ObraConceptos.id_obra == obra.id_obra,
                    col(ObraConceptos.fecha_fin_programada).is_not(None),
                    col(ObraConceptos.fecha_fin_programada) <= corte,
                )
            ).all()
        )
        suma_programada = sum(
            (c.cantidad_presupuestada * c.precio_unitario for c in conceptos_programados),
            Decimal("0.00"),
        )
        pct_fisico_programado = (
            redondear_2((suma_programada / obra.presupuesto_total) * Decimal("100.00"))
            if obra.presupuesto_total > 0
            else Decimal("0.00")
        )

        estimaciones_autorizadas = list(
            session.exec(
                select(Estimaciones)
                .join(CatEstatus, col(CatEstatus.id_estatus) == col(Estimaciones.id_estatus))
                .where(
                    Estimaciones.id_obra == obra.id_obra,
                    CatEstatus.ambito == "ESTIMACION",
                    col(CatEstatus.clave).in_(["APROBADA", "AUTORIZADA_PAGO", "LIQUIDADA"]),
                )
            ).all()
        )
        suma_autorizada = sum((e.monto_neto for e in estimaciones_autorizadas), Decimal("0.00"))
        pct_fin_autorizado = (
            redondear_2((suma_autorizada / obra.presupuesto_total) * Decimal("100.00"))
            if obra.presupuesto_total > 0
            else Decimal("0.00")
        )

        pagos = list(
            session.exec(
                select(EstimacionesPagadas)
                .join(
                    Estimaciones,
                    col(Estimaciones.id_estimacion) == col(EstimacionesPagadas.id_estimacion),
                )
                .where(Estimaciones.id_obra == obra.id_obra)
            ).all()
        )
        suma_pagada = sum((p.monto_pagado for p in pagos), Decimal("0.00"))
        pct_fin_pagado = (
            redondear_2((suma_pagada / obra.presupuesto_total) * Decimal("100.00"))
            if obra.presupuesto_total > 0
            else Decimal("0.00")
        )

        est_pend = obtener_estatus_por_clave(
            session, "REVISION", "PENDIENTE", obligatorio=False
        )
        alertas: List[str] = []
        if est_pend:
            revs_pendientes = list(
                session.exec(
                    select(RevisionEstimaciones)
                    .join(Estimaciones)
                    .where(
                        Estimaciones.id_obra == obra.id_obra,
                        RevisionEstimaciones.id_estatus_revision == est_pend.id_estatus,
                        col(RevisionEstimaciones.fecha_autorizacion).is_(None),
                    )
                ).all()
            )
            for rp in revs_pendientes:
                dias = (corte - rp.fecha_recepcion).days
                if dias >= 15:
                    alertas.append(
                        f"ALERTA CRÍTICA ROJA (RF-SUP-06): Revisión ID {rp.id_revision} lleva {dias} días naturales sin dictamen (Plazo legal: 15 días)."
                    )
                elif dias >= 10:
                    alertas.append(
                        f"ALERTA PREVENTIVA AMARILLA (RF-SUP-06): Revisión ID {rp.id_revision} lleva {dias} días naturales ({15 - dias} días restantes)."
                    )

        pct_fisico_real_cap = min(Decimal("100.00"), pct_fisico_real)
        pct_fisico_prog_cap = min(Decimal("100.00"), pct_fisico_programado)
        pct_fin_aut_cap = min(Decimal("100.00"), pct_fin_autorizado)
        pct_fin_pag_cap = min(Decimal("100.00"), pct_fin_pagado)

        return {
            "monto_contrato": monto_contrato,
            "pct_fisico_programado": pct_fisico_prog_cap,
            "pct_fisico_real": pct_fisico_real_cap,
            "pct_fin_autorizado": pct_fin_aut_cap,
            "pct_fin_pagado": pct_fin_pag_cap,
            "pct_fin_real": pct_fin_aut_cap,
            "alertas": alertas,
        }

    @staticmethod
    def registrar_corte_avance(
        session: Session,
        id_obra: int,
        porcentaje_fisico_nuevo: Optional[Decimal] = None,
        fecha_corte: Optional[date] = None,
        id_reporte: Optional[int] = None,
    ) -> AvancesFisicos:
        """Registra un nuevo corte en Avances_Fisicos validando monotonicidad y candado físico-financiero."""
        obra = ObraContratoService.obtener_obra(session, id_obra)
        corte = fecha_corte or date.today()
        metricas = DirectivoFiniquitoService.calcular_avances_obra(session, obra, corte)

        avance_anterior = metricas["pct_fisico_real"]
        pct_fisico_final = (
            redondear_2(porcentaje_fisico_nuevo)
            if porcentaje_fisico_nuevo is not None
            else avance_anterior
        )

        if pct_fisico_final < avance_anterior:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Inconsistencia de avance físico: El avance por registrar ({pct_fisico_final}%) "
                    f"no puede ser menor al último avance registrado previamente ({avance_anterior}%)."
                ),
            )
        if pct_fisico_final < Decimal("0.00") or pct_fisico_final > Decimal("100.00"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El porcentaje de avance físico debe estar entre 0.00% y 100.00%.",
            )

        if metricas["pct_fin_autorizado"] > pct_fisico_final:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Violación de control presupuestal: El avance financiero no puede superar al avance físico real ejecutado",
            )

        nuevo_corte = AvancesFisicos(
            id_obra=obra.id_obra,
            id_reporte=id_reporte,
            fecha_corte=corte,
            porcentaje_fisico=pct_fisico_final,
            porcentaje_financiero_real=metricas["pct_fin_autorizado"],
        )
        session.add(nuevo_corte)
        session.commit()
        session.refresh(nuevo_corte)
        return nuevo_corte

    @staticmethod
    def obtener_dashboard_ejecutivo(session: Session) -> List[models.DashboardObraItem]:
        """Consolida el tablero ejecutivo con métricas físico-financieras de todas las obras."""
        obras = list(session.exec(select(Obras)).all())
        tablero: List[models.DashboardObraItem] = []
        for obra in obras:
            est = session.get(CatEstatus, obra.id_estatus)
            m = DirectivoFiniquitoService.calcular_avances_obra(session, obra)
            tablero.append(
                models.DashboardObraItem(
                    id_obra=obra.id_obra,
                    nombre_obra=obra.nombre_obra,
                    estado_general=est.clave if est else "DESCONOCIDO",
                    presupuesto_total=obra.presupuesto_total,
                    monto_contrato=m["monto_contrato"],
                    fecha_inicio=obra.fecha_inicio,
                    fecha_fin=obra.fecha_fin,
                    avance_fisico_programado_pct=m["pct_fisico_programado"],
                    avance_fisico_real_pct=m["pct_fisico_real"],
                    avance_financiero_autorizado_pct=m["pct_fin_autorizado"],
                    avance_financiero_pagado_pct=m["pct_fin_pagado"],
                    avance_financiero_real_pct=m["pct_fin_autorizado"],
                    cumple_candado_fisico_financiero=(
                        m["pct_fin_autorizado"] <= m["pct_fisico_real"]
                    ),
                    alertas_plazo_revision=m["alertas"],
                )
            )
        return tablero

    @staticmethod
    def _construir_datos_reporte_financiero(
        session: Session, id_obra: int
    ) -> Tuple[models.ReporteGerencialFinanciero, Dict[str, Any], List[Dict[str, Any]]]:
        obra = ObraContratoService.obtener_obra(session, id_obra)
        contrato = session.exec(select(Contratos).where(Contratos.id_obra == id_obra)).first()
        contratista = session.get(Contratistas, contrato.id_contratista) if contrato else None

        estimaciones = list(
            session.exec(
                select(Estimaciones)
                .where(Estimaciones.id_obra == id_obra)
                .order_by(
                    col(Estimaciones.id_tipo_estimacion).asc(),
                    col(Estimaciones.numero_estimacion).asc(),
                )
            ).all()
        )
        monto_bruto = sum((e.monto_bruto for e in estimaciones), Decimal("0.00"))
        amortizacion = sum((e.monto_amortizacion for e in estimaciones), Decimal("0.00"))

        est_aprob = obtener_estatus_por_clave(
            session, "REVISION", "APROBADA", obligatorio=False
        )
        monto_neto_aut = Decimal("0.00")
        if est_aprob:
            revs = list(
                session.exec(
                    select(RevisionEstimaciones)
                    .join(Estimaciones)
                    .where(
                        Estimaciones.id_obra == id_obra,
                        RevisionEstimaciones.id_estatus_revision == est_aprob.id_estatus,
                    )
                ).all()
            )
            monto_neto_aut = sum((r.monto_autorizado_neto for r in revs), Decimal("0.00"))

        pagos = list(
            session.exec(
                select(EstimacionesPagadas)
                .join(
                    Estimaciones,
                    col(Estimaciones.id_estimacion) == col(EstimacionesPagadas.id_estimacion),
                )
                .where(Estimaciones.id_obra == id_obra)
            ).all()
        )
        pagos_por_est: Dict[int, EstimacionesPagadas] = {p.id_estimacion: p for p in pagos}
        monto_liquidado = sum((p.monto_pagado for p in pagos), Decimal("0.00"))

        presupuesto_base = contrato.monto_contrato if contrato else obra.presupuesto_total
        saldo_pendiente = max(Decimal("0.00"), presupuesto_base - monto_liquidado)
        metricas = DirectivoFiniquitoService.calcular_avances_obra(session, obra)

        resumen = models.ReporteGerencialFinanciero(
            id_obra=obra.id_obra,
            nombre_obra=obra.nombre_obra,
            numero_contrato=contrato.numero_contrato if contrato else None,
            contratista=contratista.razon_social if contratista else None,
            presupuesto_total_contratado=presupuesto_base,
            monto_bruto_estimado=monto_bruto,
            amortizacion_anticipo_descontada=amortizacion,
            monto_neto_autorizado=monto_neto_aut,
            monto_efectivamente_liquidado=monto_liquidado,
            saldo_pendiente_por_ejercer=saldo_pendiente,
            avance_fisico_real_pct=metricas["pct_fisico_real"],
            avance_financiero_real_pct=metricas["pct_fin_real"],
            fecha_generacion=date.today(),
        )

        desglose: List[Dict[str, Any]] = []
        for est in estimaciones:
            cat_tipo = session.get(CatTipoEstimacion, est.id_tipo_estimacion)
            cat_estatus = session.get(CatEstatus, est.id_estatus)
            pago = pagos_por_est.get(est.id_estimacion)
            desglose.append({
                "numero_estimacion": est.numero_estimacion,
                "tipo": cat_tipo.clave if cat_tipo else "N/A",
                "estatus": cat_estatus.clave if cat_estatus else "N/A",
                "periodo_inicio": est.periodo_inicio,
                "periodo_fin": est.periodo_fin,
                "fecha_presentacion": est.fecha_presentacion,
                "monto_bruto": est.monto_bruto,
                "monto_amortizacion": est.monto_amortizacion,
                "iva": est.iva,
                "retencion_atraso": est.retencion_atraso,
                "retencion_sfp": est.retencion_sfp,
                "monto_neto": est.monto_neto,
                "folio_pago": pago.folio_estimacion if pago else None,
                "fecha_pago": pago.fecha_pago if pago else None,
                "monto_pagado": pago.monto_pagado if pago else None,
            })

        return resumen, metricas, desglose

    @staticmethod
    def exportar_reporte_financiero(
        session: Session, id_obra: int, usuario: Usuarios, ip_origen: str
    ) -> models.ReporteGerencialFinanciero:
        """Genera el reporte financiero gerencial JSON de una obra y registra auditoría."""
        resumen, _, _ = DirectivoFiniquitoService._construir_datos_reporte_financiero(
            session, id_obra
        )

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=usuario.id_usuario,
            id_obra=resumen.id_obra,
            tipo_accion="CONSULTA_REPORTE",
            accion_ejecutada=f"EXPORTACION_REPORTE_GERENCIAL_OBRA_{resumen.id_obra}_{int(date.today().strftime('%Y%m%d'))}",
            descripcion=f"Exportación de reporte gerencial financiero de obra ID {resumen.id_obra}",
            ip_origen=ip_origen,
        )

        return resumen

    @staticmethod
    def _generar_reporte_financiero_xlsx(
        resumen: models.ReporteGerencialFinanciero,
        metricas: Dict[str, Any],
        desglose: List[Dict[str, Any]],
    ) -> BytesIO:
        import openpyxl
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter

        wb = openpyxl.Workbook()
        ws = wb.active
        assert ws is not None
        ws.title = "Resumen Financiero"

        fill_navy = PatternFill(start_color="1F3864", end_color="1F3864", fill_type="solid")
        fill_sub = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")
        fill_zebra = PatternFill(start_color="F5F7FA", end_color="F5F7FA", fill_type="solid")
        font_title = Font(name="Calibri", size=14, bold=True, color="FFFFFF")
        font_sec = Font(name="Calibri", size=11, bold=True, color="1F3864")
        font_hdr = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
        font_bold = Font(name="Calibri", size=10, bold=True)
        font_reg = Font(name="Calibri", size=10)
        borde_fino = Side(style="thin", color="BFBFBF")
        border_cell = Border(left=borde_fino, right=borde_fino, top=borde_fino, bottom=borde_fino)

        ws.merge_cells("A1:N1")
        ws["A1"] = "REPORTE FINANCIERO GERENCIAL DE OBRA PÚBLICA"
        ws["A1"].font = font_title
        ws["A1"].fill = fill_navy
        ws["A1"].alignment = Alignment(horizontal="center", vertical="center")
        ws.row_dimensions[1].height = 28

        meta_rows: List[Tuple[str, str]] = [
            ("Obra:", f"[{resumen.id_obra}] {resumen.nombre_obra}"),
            ("Número de Contrato:", resumen.numero_contrato or "SIN CONTRATO"),
            ("Contratista:", resumen.contratista or "N/A"),
            ("Fecha de Generación:", resumen.fecha_generacion.isoformat()),
        ]
        for idx, (lbl, val) in enumerate(meta_rows, start=3):
            ws.cell(row=idx, column=1, value=lbl).font = font_bold
            ws.merge_cells(start_row=idx, start_column=2, end_row=idx, end_column=6)
            ws.cell(row=idx, column=2, value=val).font = font_reg

        fila_sec1 = 8
        ws.merge_cells(start_row=fila_sec1, start_column=1, end_row=fila_sec1, end_column=4)
        sec1 = ws.cell(row=fila_sec1, column=1, value="RESUMEN FINANCIERO CONSOLIDADO")
        sec1.font = font_sec
        sec1.fill = fill_sub

        ws.cell(row=fila_sec1 + 1, column=1, value="Indicador").font = font_hdr
        ws.cell(row=fila_sec1 + 1, column=1).fill = fill_navy
        ws.merge_cells(start_row=fila_sec1 + 1, start_column=1, end_row=fila_sec1 + 1, end_column=2)
        ws.cell(row=fila_sec1 + 1, column=3, value="Valor").font = font_hdr
        ws.cell(row=fila_sec1 + 1, column=3).fill = fill_navy
        ws.cell(row=fila_sec1 + 1, column=3).alignment = Alignment(horizontal="right")
        ws.merge_cells(start_row=fila_sec1 + 1, start_column=3, end_row=fila_sec1 + 1, end_column=4)

        kpis: List[Tuple[str, float, str]] = [
            ("Presupuesto Total Contratado", float(resumen.presupuesto_total_contratado), "$#,##0.00"),
            ("Monto Bruto Estimado", float(resumen.monto_bruto_estimado), "$#,##0.00"),
            ("Amortización de Anticipo Descontada", float(resumen.amortizacion_anticipo_descontada), "$#,##0.00"),
            ("Monto Neto Autorizado", float(resumen.monto_neto_autorizado), "$#,##0.00"),
            ("Monto Efectivamente Liquidado", float(resumen.monto_efectivamente_liquidado), "$#,##0.00"),
            ("Saldo Pendiente por Ejercer", float(resumen.saldo_pendiente_por_ejercer), "$#,##0.00"),
            ("Avance Físico Programado (%)", float(metricas.get("pct_fisico_programado", Decimal("0.00"))) / 100.0, "0.00%"),
            ("Avance Físico Real (%)", float(resumen.avance_fisico_real_pct) / 100.0, "0.00%"),
            ("Avance Financiero Autorizado (%)", float(metricas.get("pct_fin_autorizado", resumen.avance_financiero_real_pct)) / 100.0, "0.00%"),
            ("Avance Financiero Pagado (%)", float(metricas.get("pct_fin_pagado", Decimal("0.00"))) / 100.0, "0.00%"),
        ]

        fila_kpi = fila_sec1 + 2
        for i, (etiqueta, valor_num, num_fmt) in enumerate(kpis):
            r = fila_kpi + i
            ws.merge_cells(start_row=r, start_column=1, end_row=r, end_column=2)
            ws.merge_cells(start_row=r, start_column=3, end_row=r, end_column=4)
            c_lbl = ws.cell(row=r, column=1, value=etiqueta)
            c_val = ws.cell(row=r, column=3, value=valor_num)
            c_lbl.font = font_bold if i in {0, 4, 5} else font_reg
            c_val.font = font_bold if i in {0, 4, 5} else font_reg
            c_val.number_format = num_fmt
            c_val.alignment = Alignment(horizontal="right")
            for col_i in range(1, 5):
                cel = ws.cell(row=r, column=col_i)
                cel.border = border_cell
                if i % 2 == 1:
                    cel.fill = fill_zebra

        fila_sec2 = fila_kpi + len(kpis) + 2
        ws.merge_cells(start_row=fila_sec2, start_column=1, end_row=fila_sec2, end_column=14)
        sec2 = ws.cell(row=fila_sec2, column=1, value="DESGLOSE DE ESTIMACIONES Y PAGOS DE LA OBRA")
        sec2.font = font_sec
        sec2.fill = fill_sub

        encabezados = [
            "# Est.",
            "Tipo",
            "Estatus",
            "Periodo",
            "Presentación",
            "Monto Bruto",
            "Amortización",
            "IVA",
            "Ret. Atraso",
            "Ret. SFP",
            "Monto Neto",
            "Folio Pago",
            "Fecha Pago",
            "Monto Pagado",
        ]
        fila_hdr2 = fila_sec2 + 1
        for col_idx, titulo in enumerate(encabezados, start=1):
            cel = ws.cell(row=fila_hdr2, column=col_idx, value=titulo)
            cel.font = font_hdr
            cel.fill = fill_navy
            cel.border = border_cell
            cel.alignment = Alignment(horizontal="center", vertical="center")

        fila_datos = fila_hdr2 + 1
        if not desglose:
            ws.merge_cells(start_row=fila_datos, start_column=1, end_row=fila_datos, end_column=14)
            c_vacio = ws.cell(
                row=fila_datos, column=1, value="No existen estimaciones registradas para esta obra."
            )
            c_vacio.font = font_reg
            c_vacio.alignment = Alignment(horizontal="center")
        else:
            for idx_row, item in enumerate(desglose):
                r = fila_datos + idx_row
                valores: List[Any] = [
                    item["numero_estimacion"],
                    item["tipo"],
                    item["estatus"],
                    f"{item['periodo_inicio'].isoformat()} a {item['periodo_fin'].isoformat()}",
                    item["fecha_presentacion"].isoformat(),
                    float(item["monto_bruto"]),
                    float(item["monto_amortizacion"]),
                    float(item["iva"]),
                    float(item["retencion_atraso"]),
                    float(item["retencion_sfp"]),
                    float(item["monto_neto"]),
                    item["folio_pago"] or "-",
                    item["fecha_pago"].isoformat() if item["fecha_pago"] else "-",
                    float(item["monto_pagado"]) if item["monto_pagado"] is not None else 0.0,
                ]
                for col_idx, val in enumerate(valores, start=1):
                    cel = ws.cell(row=r, column=col_idx, value=val)
                    cel.font = font_reg
                    cel.border = border_cell
                    if idx_row % 2 == 1:
                        cel.fill = fill_zebra
                    if col_idx in {6, 7, 8, 9, 10, 11, 14}:
                        cel.number_format = "$#,##0.00"
                        cel.alignment = Alignment(horizontal="right")
                    elif col_idx in {1, 5, 13}:
                        cel.alignment = Alignment(horizontal="center")

        anchos = [10, 22, 18, 25, 14, 16, 15, 14, 14, 14, 16, 18, 14, 16]
        for idx_col, ancho in enumerate(anchos, start=1):
            ws.column_dimensions[get_column_letter(idx_col)].width = ancho

        buffer = BytesIO()
        wb.save(buffer)
        buffer.seek(0)
        return buffer

    @staticmethod
    def _generar_reporte_financiero_pdf(
        resumen: models.ReporteGerencialFinanciero,
        metricas: Dict[str, Any],
        desglose: List[Dict[str, Any]],
    ) -> BytesIO:
        from xml.sax.saxutils import escape
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import letter
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.lib.units import inch
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

        buffer = BytesIO()
        doc = SimpleDocTemplate(
            buffer,
            pagesize=letter,
            rightMargin=0.6 * inch,
            leftMargin=0.6 * inch,
            topMargin=0.6 * inch,
            bottomMargin=0.6 * inch,
            title=f"Reporte Financiero Gerencial - Obra {resumen.id_obra}",
        )

        styles = getSampleStyleSheet()
        style_title = ParagraphStyle(
            "TituloReporte",
            parent=styles["Heading1"],
            fontSize=14,
            leading=18,
            textColor=colors.HexColor("#1F3864"),
            spaceAfter=6,
        )
        style_sec = ParagraphStyle(
            "SeccionReporte",
            parent=styles["Heading2"],
            fontSize=11,
            leading=14,
            textColor=colors.HexColor("#1F3864"),
            spaceBefore=12,
            spaceAfter=6,
        )
        style_normal = styles["Normal"]
        style_small = ParagraphStyle(
            "PieReporte",
            parent=styles["Normal"],
            fontSize=8,
            textColor=colors.HexColor("#555555"),
        )

        def _fmt_money(monto: Decimal) -> str:
            return f"${monto:,.2f}"

        story: List[Any] = []
        story.append(Paragraph("REPORTE FINANCIERO GERENCIAL DE OBRA PÚBLICA", style_title))
        story.append(
            Paragraph(
                f"<b>Obra:</b> [{resumen.id_obra}] {escape(resumen.nombre_obra)}<br/>"
                f"<b>Contrato:</b> {escape(resumen.numero_contrato or 'SIN CONTRATO')}<br/>"
                f"<b>Contratista:</b> {escape(resumen.contratista or 'N/A')}<br/>"
                f"<b>Fecha de Generación:</b> {resumen.fecha_generacion.isoformat()}",
                style_normal,
            )
        )
        story.append(Spacer(1, 0.18 * inch))

        story.append(Paragraph("1. Indicadores Financieros Consolidados", style_sec))
        data_kpi: List[List[str]] = [
            ["Indicador", "Valor"],
            ["Presupuesto Total Contratado", _fmt_money(resumen.presupuesto_total_contratado)],
            ["Monto Bruto Estimado", _fmt_money(resumen.monto_bruto_estimado)],
            ["Amortización de Anticipo Descontada", _fmt_money(resumen.amortizacion_anticipo_descontada)],
            ["Monto Neto Autorizado", _fmt_money(resumen.monto_neto_autorizado)],
            ["Monto Efectivamente Liquidado", _fmt_money(resumen.monto_efectivamente_liquidado)],
            ["Saldo Pendiente por Ejercer", _fmt_money(resumen.saldo_pendiente_por_ejercer)],
            ["Avance Físico Programado (%)", f"{metricas.get('pct_fisico_programado', Decimal('0.00')):.2f}%"],
            ["Avance Físico Real (%)", f"{resumen.avance_fisico_real_pct:.2f}%"],
            ["Avance Financiero Autorizado (%)", f"{metricas.get('pct_fin_autorizado', resumen.avance_financiero_real_pct):.2f}%"],
            ["Avance Financiero Pagado (%)", f"{metricas.get('pct_fin_pagado', Decimal('0.00')):.2f}%"],
        ]
        tabla_kpi = Table(data_kpi, colWidths=[4.5 * inch, 2.5 * inch])
        tabla_kpi.setStyle(
            TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F3864")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("ALIGN", (1, 0), (1, -1), "RIGHT"),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F5F7FA")]),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#BFBFBF")),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ])
        )
        story.append(tabla_kpi)
        story.append(Spacer(1, 0.2 * inch))

        story.append(Paragraph("2. Estimaciones Liquidadas", style_sec))
        liquidadas = [item for item in desglose if item["monto_pagado"] is not None]
        data_liq: List[List[str]] = [
            ["# Est.", "Tipo", "Periodo", "Folio Pago", "Fecha Pago", "Monto Pagado"]
        ]
        if not liquidadas:
            data_liq.append(
                ["-", "Sin estimaciones liquidadas a la fecha de corte", "-", "-", "-", "$0.00"]
            )
        else:
            total_pagado = Decimal("0.00")
            for item in liquidadas:
                monto_pag: Decimal = item["monto_pagado"]
                total_pagado += monto_pag
                data_liq.append([
                    str(item["numero_estimacion"]),
                    str(item["tipo"]),
                    f"{item['periodo_inicio'].isoformat()} a {item['periodo_fin'].isoformat()}",
                    str(item["folio_pago"] or "-"),
                    item["fecha_pago"].isoformat() if item["fecha_pago"] else "-",
                    _fmt_money(monto_pag),
                ])
            data_liq.append(["", "", "", "", "TOTAL LIQUIDADO", _fmt_money(total_pagado)])

        tabla_liq = Table(
            data_liq,
            colWidths=[0.6 * inch, 1.3 * inch, 1.75 * inch, 1.15 * inch, 0.95 * inch, 1.25 * inch],
        )
        estilo_liq: List[Any] = [
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1F3864")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("ALIGN", (0, 0), (0, -1), "CENTER"),
            ("ALIGN", (4, 0), (4, -1), "CENTER"),
            ("ALIGN", (5, 0), (5, -1), "RIGHT"),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F5F7FA")]),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#BFBFBF")),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]
        if liquidadas:
            estilo_liq.append(("FONTNAME", (0, -1), (-1, -1), "Helvetica-Bold"))
            estilo_liq.append(("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#D9E1F2")))
        tabla_liq.setStyle(TableStyle(estilo_liq))
        story.append(tabla_liq)

        story.append(Spacer(1, 0.2 * inch))
        story.append(
            Paragraph(
                f"Documento generado el {resumen.fecha_generacion.isoformat()} "
                f"({datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}) — Sistema Administrador de Obras Públicas.",
                style_small,
            )
        )

        doc.build(story)
        buffer.seek(0)
        return buffer

    @staticmethod
    def exportar_reporte_financiero_archivo(
        session: Session,
        id_obra: int,
        formato: Literal["xlsx", "pdf"],
        usuario: Usuarios,
        ip_origen: str,
    ) -> Tuple[BytesIO, str, str]:
        """Genera el reporte financiero gerencial en Excel o PDF y registra la descarga en auditoría."""
        resumen, metricas, desglose = DirectivoFiniquitoService._construir_datos_reporte_financiero(
            session, id_obra
        )

        if formato == "xlsx":
            buffer = DirectivoFiniquitoService._generar_reporte_financiero_xlsx(
                resumen, metricas, desglose
            )
            media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            nombre_archivo = f"reporte_financiero_obra_{id_obra}.xlsx"
        else:
            buffer = DirectivoFiniquitoService._generar_reporte_financiero_pdf(
                resumen, metricas, desglose
            )
            media_type = "application/pdf"
            nombre_archivo = f"reporte_financiero_obra_{id_obra}.pdf"

        fecha_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=usuario.id_usuario,
            id_obra=resumen.id_obra,
            tipo_accion="CONSULTA_REPORTE",
            accion_ejecutada=f"DESCARGA_REPORTE_FINANCIERO_{formato.upper()}_OBRA_{resumen.id_obra}",
            descripcion=(
                f"Descarga de reporte financiero gerencial ({formato.upper()}) de obra ID {resumen.id_obra} "
                f"por usuario ID {usuario.id_usuario} el {fecha_utc} desde IP {ip_origen}"
            ),
            ip_origen=ip_origen,
        )

        return buffer, media_type, nombre_archivo

    @staticmethod
    def obtener_actividades_criticas(
        session: Session, id_obra: int
    ) -> List[models.ActividadCriticaItem]:
        """Monitorea fechas programadas y atrasos de conceptos de una obra (RF-SUP-05)."""
        ObraContratoService.obtener_obra(session, id_obra)
        hoy = date.today()

        conceptos = list(
            session.exec(
                select(ObraConceptos)
                .where(ObraConceptos.id_obra == id_obra)
                .order_by(
                    col(ObraConceptos.fecha_fin_programada).asc(),
                    col(ObraConceptos.id_obra_concepto).asc(),
                )
            ).all()
        )

        detalles_aprobados = list(
            session.exec(
                select(EstimacionDetalles)
                .join(
                    Estimaciones,
                    col(Estimaciones.id_estimacion) == col(EstimacionDetalles.id_estimacion),
                )
                .join(CatEstatus, col(CatEstatus.id_estatus) == col(Estimaciones.id_estatus))
                .where(
                    Estimaciones.id_obra == id_obra,
                    CatEstatus.ambito == "ESTIMACION",
                    col(CatEstatus.clave).in_(["APROBADA", "AUTORIZADA_PAGO", "LIQUIDADA"]),
                )
            ).all()
        )

        aprobado_por_concepto: Dict[int, Decimal] = {}
        for det in detalles_aprobados:
            aprobado_por_concepto[det.id_obra_concepto] = (
                aprobado_por_concepto.get(det.id_obra_concepto, Decimal("0.00"))
                + det.cantidad_estimada
            )

        resultado: List[models.ActividadCriticaItem] = []
        for c in conceptos:
            maestro = session.get(CatConceptosMaestro, c.id_concepto_maestro)
            cant_aprob = redondear_2(
                aprobado_por_concepto.get(c.id_obra_concepto, Decimal("0.00"))
            )
            pct_ejecutado = (
                redondear_2((cant_aprob / c.cantidad_presupuestada) * Decimal("100.00"))
                if c.cantidad_presupuestada > Decimal("0.00")
                else Decimal("0.00")
            )
            vencida = (
                c.fecha_fin_programada is not None
                and c.fecha_fin_programada < hoy
                and cant_aprob < c.cantidad_presupuestada
            )
            dias_atraso = (
                (hoy - c.fecha_fin_programada).days
                if vencida and c.fecha_fin_programada is not None
                else 0
            )
            resultado.append(
                models.ActividadCriticaItem(
                    id_obra_concepto=c.id_obra_concepto,
                    clave_concepto=maestro.clave_concepto if maestro else "",
                    descripcion=maestro.descripcion if maestro else "",
                    fecha_inicio_programada=c.fecha_inicio_programada,
                    fecha_fin_programada=c.fecha_fin_programada,
                    cantidad_presupuestada=c.cantidad_presupuestada,
                    cantidad_aprobada=cant_aprob,
                    porcentaje_ejecutado=pct_ejecutado,
                    vencida_con_atraso=vencida,
                    dias_atraso=dias_atraso,
                )
            )
        return resultado

    @staticmethod
    def obtener_alertas_internas(
        session: Session, current_user: Usuarios
    ) -> List[models.AlertaInternaPublic]:
        """Consolida alertas operativas bajo demanda según rol y asignaciones del usuario (RNF-USA-03)."""
        rol_nombre = current_user.rol.nombre.upper() if current_user.rol else ""
        hoy = date.today()

        if rol_nombre in {"ADMINISTRADOR", "DIRECTIVO"}:
            obras_visibles = list(
                session.exec(select(Obras).order_by(col(Obras.id_obra).asc())).all()
            )
        else:
            obras_visibles = list(
                session.exec(
                    select(Obras)
                    .join(ObrasAsignaciones, col(ObrasAsignaciones.id_obra) == col(Obras.id_obra))
                    .where(
                        ObrasAsignaciones.id_usuario == current_user.id_usuario,
                        col(ObrasAsignaciones.fecha_inicio_asignacion) <= hoy,
                        or_(
                            col(ObrasAsignaciones.fecha_fin_asignacion).is_(None),
                            col(ObrasAsignaciones.fecha_fin_asignacion) >= hoy,
                        ),
                    )
                    .distinct()
                    .order_by(col(Obras.id_obra).asc())
                ).all()
            )

        if not obras_visibles:
            return []

        est_vacante = obtener_estatus_por_clave(
            session, "OBRA", "ALERTA_VACANTE_OPERATIVA", obligatorio=False
        )
        est_rev_pend = obtener_estatus_por_clave(
            session, "REVISION", "PENDIENTE", obligatorio=False
        )
        est_est_rech = obtener_estatus_por_clave(
            session, "ESTIMACION", "RECHAZADA", obligatorio=False
        )
        est_cal_rech = obtener_estatus_por_clave(
            session, "CALIDAD", "RECHAZADO", obligatorio=False
        )

        alertas: List[models.AlertaInternaPublic] = []

        for obra in obras_visibles:
            if (
                rol_nombre in {"ADMINISTRADOR", "DIRECTIVO"}
                and est_vacante is not None
                and obra.id_estatus == est_vacante.id_estatus
            ):
                alertas.append(
                    models.AlertaInternaPublic(
                        tipo="VACANTE_OPERATIVA",
                        severidad="ROJA",
                        id_obra=obra.id_obra,
                        nombre_obra=obra.nombre_obra,
                        mensaje=(
                            f"La obra '{obra.nombre_obra}' se encuentra en ALERTA_VACANTE_OPERATIVA "
                            "por falta de cobertura en un rol operativo obligatorio."
                        ),
                        referencia_id=obra.id_obra,
                    )
                )

            if rol_nombre in {"SUPERVISOR", "RESIDENTE", "DIRECTIVO"} and est_rev_pend is not None:
                revs_pend = list(
                    session.exec(
                        select(RevisionEstimaciones)
                        .join(
                            Estimaciones,
                            col(Estimaciones.id_estimacion)
                            == col(RevisionEstimaciones.id_estimacion),
                        )
                        .where(
                            Estimaciones.id_obra == obra.id_obra,
                            RevisionEstimaciones.id_estatus_revision == est_rev_pend.id_estatus,
                            col(RevisionEstimaciones.fecha_autorizacion).is_(None),
                        )
                        .order_by(col(RevisionEstimaciones.fecha_recepcion).asc())
                    ).all()
                )
                for rp in revs_pend:
                    dias = (hoy - rp.fecha_recepcion).days
                    if dias >= 15 and rol_nombre in {"SUPERVISOR", "RESIDENTE", "DIRECTIVO"}:
                        alertas.append(
                            models.AlertaInternaPublic(
                                tipo="PLAZO_REVISION_ESTIMACION",
                                severidad="ROJA",
                                id_obra=obra.id_obra,
                                nombre_obra=obra.nombre_obra,
                                mensaje=(
                                    f"RF-SUP-06: Revisión ID {rp.id_revision} (Estimación ID {rp.id_estimacion}) "
                                    f"lleva {dias} días naturales sin dictamen (límite legal: 15 días)."
                                ),
                                referencia_id=rp.id_revision,
                            )
                        )
                    elif 10 <= dias <= 14 and rol_nombre in {"SUPERVISOR", "RESIDENTE"}:
                        alertas.append(
                            models.AlertaInternaPublic(
                                tipo="PLAZO_REVISION_ESTIMACION",
                                severidad="AMARILLA",
                                id_obra=obra.id_obra,
                                nombre_obra=obra.nombre_obra,
                                mensaje=(
                                    f"RF-SUP-06: Revisión ID {rp.id_revision} (Estimación ID {rp.id_estimacion}) "
                                    f"lleva {dias} días naturales ({15 - dias} días restantes para el límite legal)."
                                ),
                                referencia_id=rp.id_revision,
                            )
                        )

            if rol_nombre == "SUPERINTENDENTE" and est_est_rech is not None:
                est_rechazadas = list(
                    session.exec(
                        select(Estimaciones)
                        .where(
                            Estimaciones.id_obra == obra.id_obra,
                            Estimaciones.id_estatus == est_est_rech.id_estatus,
                        )
                        .order_by(col(Estimaciones.numero_estimacion).asc())
                    ).all()
                )
                for est_r in est_rechazadas:
                    alertas.append(
                        models.AlertaInternaPublic(
                            tipo="ESTIMACION_RECHAZADA",
                            severidad="AMARILLA",
                            id_obra=obra.id_obra,
                            nombre_obra=obra.nombre_obra,
                            mensaje=(
                                f"Estimación #{est_r.numero_estimacion} (v{est_r.version_subsanacion}) "
                                "se encuentra RECHAZADA y requiere corrección y reenvío a revisión."
                            ),
                            referencia_id=est_r.id_estimacion,
                        )
                    )

            if rol_nombre in {"SUPERVISOR", "RESIDENTE"} and est_cal_rech is not None:
                pruebas_rech = list(
                    session.exec(
                        select(ControlCalidadPruebas)
                        .join(
                            ObraConceptos,
                            col(ObraConceptos.id_obra_concepto)
                            == col(ControlCalidadPruebas.id_obra_concepto),
                        )
                        .where(
                            ObraConceptos.id_obra == obra.id_obra,
                            ControlCalidadPruebas.id_estatus_dictamen == est_cal_rech.id_estatus,
                        )
                        .order_by(col(ControlCalidadPruebas.fecha_muestreo).desc())
                    ).all()
                )
                for pr in pruebas_rech:
                    concepto = session.get(ObraConceptos, pr.id_obra_concepto)
                    maestro = (
                        session.get(CatConceptosMaestro, concepto.id_concepto_maestro)
                        if concepto
                        else None
                    )
                    ensayo = session.get(CatTipoEnsayo, pr.id_tipo_ensayo)
                    clave_c = maestro.clave_concepto if maestro else f"ID {pr.id_obra_concepto}"
                    nom_ens = ensayo.nombre if ensayo else f"Ensayo ID {pr.id_tipo_ensayo}"
                    alertas.append(
                        models.AlertaInternaPublic(
                            tipo="CALIDAD_ENSAYO_RECHAZADO",
                            severidad="AMARILLA",
                            id_obra=obra.id_obra,
                            nombre_obra=obra.nombre_obra,
                            mensaje=(
                                f"RF-SUP-04: Prueba #{pr.id_prueba} ({nom_ens}) en concepto {clave_c} "
                                f"dictaminada como RECHAZADO (muestreo {pr.fecha_muestreo.isoformat()}, valor: {pr.valor_obtenido})."
                            ),
                            referencia_id=pr.id_prueba,
                        )
                    )

        alertas.sort(key=lambda a: (0 if a.severidad == "ROJA" else 1, a.id_obra, a.tipo))
        return alertas

    @staticmethod
    def generar_recepcion_y_finiquito(
        session: Session,
        id_obra: int,
        solicitud: models.FiniquitoSolicitud,
        residente: Usuarios,
        ip_origen: str,
    ) -> models.ActaFiniquitoResumen:
        """Emite el acta de recepción física y finiquito validando precondiciones legales (RF-RES-05)."""
        obra = ObraContratoService.obtener_obra(session, id_obra)
        contrato = session.exec(select(Contratos).where(Contratos.id_obra == id_obra)).first()
        if not contrato:
            raise HTTPException(
                status_code=400, detail="La obra no cuenta con un contrato registrado."
            )

        sello = revalidar_credenciales_y_firmar_sat(
            correo_confirmacion=solicitud.correo_confirmacion,
            password_confirmacion=solicitud.password_confirmacion,
            usuario=residente,
            entidad="FINIQUITO_OBRA",
            id_referencia=id_obra,
            cadena_original=f"FINIQUITO-OBRA:{id_obra}-CONTRATO:{contrato.numero_contrato}",
        )

        tipo_aviso = session.exec(
            select(CatTipoNotaBitacora).where(CatTipoNotaBitacora.clave == "AVISO_TERMINACION")
        ).first()
        nota_aviso = None
        if tipo_aviso:
            nota_aviso = session.exec(
                select(BitacoraNotas).where(
                    BitacoraNotas.id_obra == id_obra,
                    BitacoraNotas.id_tipo_nota == tipo_aviso.id_tipo_nota,
                    col(BitacoraNotas.firmada).is_(True),
                )
            ).first()
        if not nota_aviso:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="RF-RES-05: Precondición incumplida. No existe nota de AVISO_TERMINACION firmada en bitácora.",
            )

        num_fotos = session.exec(
            select(func.count(col(EvidenciaAdjunta.id_evidencia))).where(
                EvidenciaAdjunta.id_nota == nota_aviso.id_nota
            )
        ).one()
        if num_fotos < 6:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"RF-RES-05 / RN-SUPT-05.2: El Aviso de Terminación requiere mínimo 6 fotografías (actuales: {num_fotos}).",
            )

        estimaciones = list(
            session.exec(select(Estimaciones).where(Estimaciones.id_obra == id_obra)).all()
        )
        monto_ord = Decimal("0.00")
        monto_adic = Decimal("0.00")
        monto_ext = Decimal("0.00")
        total_amortizado = Decimal("0.00")
        saldo_liquidado = Decimal("0.00")

        for est in estimaciones:
            pago = session.get(EstimacionesPagadas, est.id_estimacion)
            if not pago:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"RF-RES-05: Precondición incumplida. La estimación #{est.numero_estimacion} "
                        "no se encuentra LIQUIDADA en Estimaciones_Pagadas."
                    ),
                )
            tipo_est = session.get(CatTipoEstimacion, est.id_tipo_estimacion)
            clave_t = tipo_est.clave if tipo_est else "ORDINARIA"
            if clave_t == "ORDINARIA":
                monto_ord += est.monto_bruto
            elif clave_t == "CANTIDADES_ADICIONALES":
                monto_adic += est.monto_bruto
            elif clave_t == "EXTRAORDINARIA":
                monto_ext += est.monto_bruto

            total_amortizado += est.monto_amortizacion
            saldo_liquidado += pago.monto_pagado

        est_obra_fin = obtener_estatus_por_clave(
            session, "OBRA", "FINIQUITADA", obligatorio=False
        )
        est_cont_fin = obtener_estatus_por_clave(
            session, "CONTRATO", "FINIQUITADO", obligatorio=False
        )
        if est_obra_fin:
            obra.id_estatus = est_obra_fin.id_estatus
            session.add(obra)
        if est_cont_fin:
            contrato.id_estatus = est_cont_fin.id_estatus
            session.add(contrato)

        session.commit()

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=residente.id_usuario,
            id_obra=obra.id_obra,
            tipo_accion="AUTORIZACION",
            accion_ejecutada=f"EMISION_FINIQUITO_OBRA_{obra.id_obra}",
            descripcion=f"Recepción física y finiquito de contrato {contrato.numero_contrato}",
            ip_origen=ip_origen,
        )

        return models.ActaFiniquitoResumen(
            id_obra=obra.id_obra,
            nombre_obra=obra.nombre_obra,
            numero_contrato=contrato.numero_contrato,
            estado_obra="FINIQUITADA",
            estado_contrato="FINIQUITADO",
            monto_original_contratado=contrato.monto_contrato,
            monto_ejercido_ordinario=monto_ord,
            monto_ejercido_adicionales=monto_adic,
            monto_ejercido_extraordinarios=monto_ext,
            monto_total_ejercido=(monto_ord + monto_adic + monto_ext),
            total_anticipo_amortizado=total_amortizado,
            saldo_final_liquidado=saldo_liquidado,
            sello_digital_residente=sello,
        )
