"""Fachada de re-exportación de servicios SRP del módulo usuarios_accesos."""

from .asignacion_service import AsignacionObraService
from .auditoria_service import AuditoriaService, DiccionarioCorreoService
from .usuario_service import RFC_PATRON, ROLES_RFC_OBLIGATORIO, UsuarioService

__all__ = [
    "ROLES_RFC_OBLIGATORIO",
    "RFC_PATRON",
    "AuditoriaService",
    "DiccionarioCorreoService",
    "UsuarioService",
    "AsignacionObraService",
]
