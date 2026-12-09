""" Modulo de re-exportación de servicios SRP del paquete bitacora_expediente.

    Contexto del modulo: 
    Centraliza las importaciones de los servicios relacionados con la administracion
    de bitacoras, evidencias y reportes de supervision, facilitando su acceso desde
    otros archivos del proyecto.

"""

from .bitacora_service import BitacoraService, EvidenciaService, TIPOS_PERMITIDOS_POR_ROL
from .supervision_service import ORDEN_ESTATUS_INCIDENTE, SupervisionCalidadService

# Define los elementos que estarian disponibles al importar este modulo de forma global.

__all__ = [
    "TIPOS_PERMITIDOS_POR_ROL",
    "ORDEN_ESTATUS_INCIDENTE",
    "BitacoraService",
    "EvidenciaService",
    "SupervisionCalidadService",
]
