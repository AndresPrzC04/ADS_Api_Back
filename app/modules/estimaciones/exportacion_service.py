"""Servicio de exportación en memoria de estimaciones a libros Excel (`.xlsx`) con fórmulas.

Contexto del módulo:
    Genera en el servidor mediante `openpyxl` el archivo oficial descargable de cada
    estimación (`RF-SUPT-03`) estructurado en dos hojas (`Caratula de estimacion` y
    `Hoja Portada`) con fórmulas dinámicas de subtotales, amortización, IVA, retenciones y neto.

Clases contenidas:
    - `ExportacionEstimacionService`: Expone `generar_xlsx_caratula`.
"""

from datetime import date
from io import BytesIO
from typing import Optional, Tuple

from . import models


class ExportacionEstimacionService:
    """Genera libros Excel (.xlsx) con fórmulas para la carátula y portada de estimaciones."""

    @staticmethod
    def generar_xlsx_caratula(
        caratula: models.EstimacionCaratulaPublic,
    ) -> Tuple[BytesIO, str]:
        """Construye un archivo .xlsx en memoria con las hojas 'Caratula de estimacion' y 'Hoja Portada'."""
        import openpyxl
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter

        wb = openpyxl.Workbook()
        ws = wb.active
        assert ws is not None
        ws.title = "Caratula de estimacion"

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
            """Representa una fecha en formato ISO o N/A si no está disponible."""
            return f.isoformat() if f else "N/A"

        ws.merge_cells("A1:J1")
        ws["A1"] = "CARÁTULA DE ESTIMACIÓN DE OBRA PÚBLICA"
        ws["A1"].font = font_titulo
        ws["A1"].fill = fill_titulo
        ws["A1"].alignment = Alignment(horizontal="center", vertical="center")
        ws.row_dimensions[1].height = 26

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

        ws.merge_cells("A13:E13")
        ws["A13"] = "ESTADO FINANCIERO DEL CONTRATO Y ANTICIPO"
        ws["A13"].font = font_seccion
        ws["A13"].fill = fill_seccion

        ws.merge_cells("G13:J13")
        ws["G13"] = "LIQUIDACIÓN DE LA ESTIMACIÓN"
        ws["G13"].font = font_seccion
        ws["G13"].fill = fill_seccion

        fila_header_det = 24
        fila_inicio_det = 25
        fila_fin_det = fila_inicio_det + len(caratula.detalles) - 1

        # Con conceptos, calcular el bruto sumando sus importes; sin conceptos, usar el bruto de la carátula.
        formula_importe_est = (
            f"=SUM(I{fila_inicio_det}:I{fila_fin_det})"
            if caratula.detalles
            else float(caratula.importe_estimado)
        )

        # Bloque contractual: acumulados, saldo por estimar y saldo del anticipo del ejercicio.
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

        # Bloque de cálculo: amortización, IVA, retenciones y alcance líquido.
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

        # La segunda hoja presenta el resumen de la estimación.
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

        # Guardar en memoria para devolver el archivo sin escribirlo en disco.
        buffer = BytesIO()
        wb.save(buffer)
        buffer.seek(0)
        nombre_archivo = (
            f"estimacion_{caratula.tipo_estimacion.lower()}_{caratula.numero_estimacion}.xlsx"
        )
        return buffer, nombre_archivo
