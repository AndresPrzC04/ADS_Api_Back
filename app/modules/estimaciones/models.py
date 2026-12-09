"""Esquemas Pydantic/SQLModel de entrada y salida para el módulo `estimaciones`.

Contexto del módulo:
    Define los contratos de datos para creación/subsanación de estimaciones y sus detalles
    por concepto, carátula calculada, dictamen de revisión técnica, alertas de plazo de
    15 días naturales, autorización de pago, facturación CFDI y registro de pago liquidado.

Grupos de clases contenidas:
    - Revisión y autorización: `DictamenRevisionInput`, `RevisionEstimacionPublic`,
      `AlertaPlazoRevisionPublic`, `AutorizacionPagoInput`.
    - Facturación y pagos: `FacturacionEstimacionCreate/Public`, `EstimacionPagadaCreate/Public`.
    - Estimaciones y carátula: `EstimacionDetalleCreate/Public`, `EstimacionCreate/Update/Public`,
      `EstimacionPublicDetalle`, `EstimacionCaratulaDetallePublic`, `EstimacionCaratulaPublic`.
"""

from datetime import date, datetime
from decimal import Decimal
from typing import List, Literal, Optional
from sqlmodel import Field, SQLModel


# =====================================================================
# 1. ESQUEMAS DE REVISIÓN TÉCNICA Y PLAZOS DE 15 DÍAS (RF-SUP-02, RF-SUP-06)
# =====================================================================
class DictamenRevisionInput(SQLModel):
    """Solicitud del Supervisor para aprobar o rechazar una versión con confirmación de credenciales. El servicio exige motivo si se rechaza y comprueba el monto autorizado."""
    estatus_dictamen: Literal["APROBADA", "RECHAZADA"]
    correo_confirmacion: str
    password_confirmacion: str = Field(min_length=1)
    monto_autorizado_neto: Optional[Decimal] = Field(default=None, ge=0)
    observaciones_rechazo: Optional[str] = None


class RevisionEstimacionPublic(SQLModel):
    """Respuesta con el dictamen de una versión, fechas, monto autorizado, sello y advertencias de calidad."""
    id_revision: int
    id_estimacion: int
    id_supervisor: int
    id_estatus_revision: int
    clave_estatus_revision: Optional[str] = None
    version_revisada: int
    fecha_recepcion: date
    fecha_autorizacion: Optional[date] = None
    observaciones_rechazo: Optional[str] = None
    monto_autorizado_neto: Decimal
    sello_firma_supervisor: Optional[str] = None
    advertencia_calidad: Optional[str] = None
    advertencias_calidad: List[str] = Field(default_factory=list)


class AlertaPlazoRevisionPublic(SQLModel):
    """Respuesta de seguimiento de una revisión pendiente: días transcurridos, restantes y nivel de alerta."""
    id_revision: int
    id_estimacion: int
    id_obra: int
    numero_estimacion: int
    version_revisada: int
    fecha_recepcion: date
    dias_transcurridos: int
    dias_restantes_plazo_15: int
    nivel_alerta: str
    mensaje: str


# =====================================================================
# 2. ESQUEMAS DE FACTURACIÓN CFDI Y PAGO LIQUIDADO (RF-SUPT-06, RF-RES-03)
# =====================================================================
class AutorizacionPagoInput(SQLModel):
    """Credenciales de confirmación del Residente para firmar la autorización de pago."""
    correo_confirmacion: str
    password_confirmacion: str = Field(min_length=1)


class FacturacionEstimacionCreate(SQLModel):
    """Datos para vincular un CFDI a la estimación: folio fiscal, importe positivo y rutas PDF/XML."""
    id_estimacion: int
    folio_fiscal: str = Field(max_length=100)
    monto_factura: Decimal = Field(gt=0)
    ruta_pdf: str = Field(max_length=255)
    ruta_xml: str = Field(max_length=255)


class FacturacionEstimacionPublic(SQLModel):
    """Datos de la factura registrada, incluida su fecha de carga y las rutas de sus archivos."""
    id_factura: int
    id_estimacion: int
    folio_fiscal: str
    monto_factura: Decimal
    ruta_pdf: str
    ruta_xml: str
    fecha_carga: datetime


class EstimacionPagadaCreate(SQLModel):
    """Solicitud de registro manual de liquidación: folio, monto positivo y fecha de pago."""
    id_estimacion: int
    folio_estimacion: str = Field(max_length=100)
    monto_pagado: Decimal = Field(gt=0)
    fecha_pago: date = Field(default_factory=date.today)


class EstimacionPagadaPublic(SQLModel):
    """Resultado del registro de pago, con estatus, folio, monto y fecha."""
    id_estimacion: int
    id_estatus_pago: int
    folio_estimacion: str
    monto_pagado: Decimal
    fecha_pago: date


# =====================================================================
# 3. ESQUEMAS DE ESTIMACIÓN (CABECERA, DETALLES, SUBSANACIÓN Y CARÁTULA) (RF-SUPT-03, RF-SUPT-07)
# =====================================================================
class EstimacionDetalleCreate(SQLModel):
    """Concepto de obra y cantidad positiva a estimar. El precio unitario se obtiene del catálogo en el servicio."""
    id_obra_concepto: int
    cantidad_estimada: Decimal = Field(gt=0)


class EstimacionDetallePublic(SQLModel):
    """Detalle persistido de un concepto y la cantidad incluida en la estimación."""
    id_estimacion_detalle: int
    id_estimacion: int
    id_obra_concepto: int
    cantidad_estimada: Decimal


class EstimacionCreate(SQLModel):
    """Datos para crear un borrador: obra, tipo, consecutivo, periodo, montos y conceptos. El servicio calcula los totales y aplica las reglas de negocio."""
    id_obra: int
    id_tipo_estimacion: int
    numero_estimacion: int = Field(gt=0)
    periodo_inicio: date
    periodo_fin: date
    monto_bruto: Optional[Decimal] = Field(default=None, gt=0)
    monto_amortizacion: Optional[Decimal] = Field(default=None, ge=0)
    retencion_atraso: Decimal = Field(default=Decimal("0.00"), ge=0)
    detalles: List[EstimacionDetalleCreate] = Field(default_factory=list)


class EstimacionUpdate(SQLModel):
    """Permite subsanar fechas, montos y detalles cuando la estimación está en BORRADOR o RECHAZADA (RF-SUPT-07)."""
    periodo_inicio: Optional[date] = None
    periodo_fin: Optional[date] = None
    monto_bruto: Optional[Decimal] = Field(default=None, gt=0)
    monto_amortizacion: Optional[Decimal] = Field(default=None, ge=0)
    retencion_atraso: Optional[Decimal] = Field(default=None, ge=0)
    detalles: Optional[List[EstimacionDetalleCreate]] = None


class EstimacionPublic(SQLModel):
    """Cabecera de una estimación con montos, versión de subsanación, claves de catálogo y datos de seguimiento."""
    id_estimacion: int
    id_obra: int
    id_superintendente: int
    id_tipo_estimacion: int
    clave_tipo_estimacion: Optional[str] = None
    id_estatus: int
    clave_estatus: Optional[str] = None
    numero_estimacion: int
    version_subsanacion: int
    periodo_inicio: date
    periodo_fin: date
    fecha_presentacion: date
    monto_bruto: Decimal
    monto_amortizacion: Decimal
    iva: Decimal = Decimal("0.00")
    retencion_atraso: Decimal = Decimal("0.00")
    retencion_sfp: Decimal = Decimal("0.00")
    monto_neto: Decimal
    ultimo_motivo_rechazo: Optional[str] = None
    fecha_ultima_modificacion: Optional[datetime] = None
    advertencias_calidad: List[str] = Field(default_factory=list)


class EstimacionPublicDetalle(EstimacionPublic):
    """Amplía la cabecera con conceptos, historial de revisiones, factura y pago, cuando existen."""
    detalles: List[EstimacionDetallePublic] = Field(default_factory=list)
    revisiones: List[RevisionEstimacionPublic] = Field(default_factory=list)
    facturacion: Optional[FacturacionEstimacionPublic] = None
    pago: Optional[EstimacionPagadaPublic] = None


class EstimacionCaratulaDetallePublic(SQLModel):
    """Renglón de la carátula con cantidades acumuladas, saldo, precio unitario e importe del concepto."""
    id_obra_concepto: int
    clave_concepto: str
    descripcion: str
    unidad: str
    acumulado_anterior: Decimal
    cantidad_estimada: Decimal
    acumulado_actual: Decimal
    saldo: Decimal
    precio_unitario: Decimal
    importe: Decimal


class EstimacionCaratulaPublic(SQLModel):
    """Carátula calculada que reúne datos de obra, contrato, contratista, anticipo fiscal, totales y desglose de conceptos."""
    # Datos de la obra
    nombre_obra: str
    lugar_obra: Optional[str] = None
    # Datos del contrato y contratista
    numero_contrato: Optional[str] = None
    fecha_contrato: Optional[date] = None
    numero_adendum: Optional[str] = None
    fecha_adendum: Optional[date] = None
    razon_social_contratista: Optional[str] = None
    rfc_contratista: Optional[str] = None
    registro_iva: Optional[str] = None
    registro_cmic: Optional[str] = None
    registro_padron: Optional[str] = None
    # Fianzas
    numero_fianza_cumplimiento: Optional[str] = None
    fecha_emision_fianza_cumplimiento: Optional[date] = None
    numero_fianza_anticipo: Optional[str] = None
    fecha_emision_fianza_anticipo: Optional[date] = None
    # Montos contractuales y bloque de anticipo del ejercicio fiscal
    monto_contrato: Decimal
    monto_anticipo: Decimal
    ejercicio_fiscal: int
    monto_anticipo_ejercicio: Decimal
    porcentaje_amortizacion_default: Decimal
    # Totales de la estimación
    periodo_inicio: date
    periodo_fin: date
    fecha_presentacion: date
    numero_estimacion: int
    tipo_estimacion: str
    importe_estimado: Decimal
    acumulado_anterior: Decimal
    acumulado_actual: Decimal
    saldo_por_estimar: Decimal
    amortizacion_actual: Decimal
    amortizacion_acumulada_anterior: Decimal
    amortizacion_acumulada_actual: Decimal
    saldo_por_amortizar: Decimal
    iva: Decimal
    retencion_atraso: Decimal
    retencion_sfp: Decimal
    total_neto: Decimal
    # Desglose por concepto
    detalles: List[EstimacionCaratulaDetallePublic] = Field(default_factory=list)
