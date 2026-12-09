"""Servicios de auditoría inmutable y diccionario de correos/dominios autorizados.

Contexto del módulo:
    Implementa la persistencia y consulta paginada de eventos de auditoría (`RNF-SEG-03`)
    junto con el control de dominios y correos permitidos para altas y ediciones de usuarios
    (`RN-ADM-01.8` a `RN-ADM-01.11`, `RNF-SEG-06`).

Clases contenidas:
    - `AuditoriaService`: Registra eventos en `Auditoria_Logs` y consulta el historial paginado.
    - `DiccionarioCorreoService`: Administra entradas autorizadas, valida correos e inactiva
      dominios de contratistas sin contratos vigentes.
"""

from datetime import datetime, timezone
from typing import List, Optional
from fastapi import HTTPException, status
from sqlmodel import Session, col, or_, select

from app.core.domain_helpers import obtener_estatus_por_clave
from app.models_base import (
    AuditoriaLogs,
    CatCorreosAutorizados,
    Contratistas,
    Contratos,
    TipoAccion,
    Usuarios,
)
from . import models


class AuditoriaService:
   
    @staticmethod
    def registrar_evento(
        session: Session,
        id_usuario: int,
        tipo_accion: str,
        accion_ejecutada: str,
        descripcion: str,
        id_obra: Optional[int] = None,
        ip_origen: str = "127.0.0.1",
    ) -> AuditoriaLogs:
        """Registra un evento de auditoría resolviendo o creando su catálogo en Tipo_Accion."""
        # --- Bloque 1: Resolución de la acción en el catálogo Tipo_Accion ---
        # Si la clave de acción ya existe se reutiliza; si no, se da de alta al vuelo para
        # que ningún evento quede sin nombre legible (RNF-SEG-03).
        accion = session.exec(
            select(TipoAccion).where(TipoAccion.accion_ejecutada == accion_ejecutada)
        ).first()
        if not accion:
            accion = TipoAccion(
                tipo_accion=tipo_accion,
                accion_ejecutada=accion_ejecutada,
                descripcion=descripcion,
                activo=True,
            )
            session.add(accion)
            session.commit()
            session.refresh(accion)
        # --- Bloque 2: Inserción del evento con timestamp UTC ---
        # Se usa UTC para que el registro sea comparable sin importar la zona del servidor.
        # El evento es instantáneo, por lo que inicio y cierre comparten la misma marca.

        ahora = datetime.now(timezone.utc)
        nuevo_log = AuditoriaLogs(
            id_obra=id_obra,
            id_usuario=id_usuario,
            id_accion=accion.id_accion,
            ip_origen=ip_origen,
            fecha_inicio=ahora,
            fecha_cierre=ahora,
        )
        session.add(nuevo_log)
        session.commit()
        session.refresh(nuevo_log)
        return nuevo_log

    @staticmethod
    def consultar_bitacora_auditoria(
        session: Session, skip: int = 0, limit: int = 20
    ) -> List[models.AuditoriaLogPublic]:
        """Consulta paginada de registros de auditoría enriquecidos con el nombre legible de la acción."""
        # Se une Auditoria_Logs con Tipo_Accion para obtener el nombre de la acción en una
        # sola consulta, y se pagina en el servidor con offset/limit.
        filas = list(
            session.exec(
                select(AuditoriaLogs, TipoAccion)
                .join(TipoAccion, col(TipoAccion.id_accion) == col(AuditoriaLogs.id_accion))
                .order_by(col(AuditoriaLogs.fecha_inicio).desc())
                .offset(skip)
                .limit(limit)
            ).all()
        )
        # --- Transformación al esquema público ---
        # Si la acción no tiene clave específica se muestra su categoría general.
        return [
            models.AuditoriaLogPublic(
                id_log=log.id_log,
                id_obra=log.id_obra,
                id_usuario=log.id_usuario,
                id_accion=log.id_accion,
                accion_nombre=tipo.accion_ejecutada or tipo.tipo_accion,
                ip_origen=log.ip_origen,
                fecha_inicio=log.fecha_inicio,
                fecha_cierre=log.fecha_cierre,
            )
            for log, tipo in filas
        ]


class DiccionarioCorreoService:
    
    # Administra el diccionario de correos y dominios autorizados institucionales y de contratistas.
    #
    # Cada entrada de `Cat_Correos_Autorizados` es de tipo `CORREO` (una dirección completa) o
    # `DOMINIO` (p. ej. `gob.mx`). Las entradas sin `id_contratista` son institucionales y
    # habilitan a Administrador, Directivo, Residente y Supervisor; las que tienen
    # `id_contratista` pertenecen a una empresa contratista y habilitan al Superintendente.

    @staticmethod
    def registrar_entrada(
        session: Session,
        entrada_in: models.CorreoAutorizadoCreate,
        admin: Usuarios,
        ip_origen: str,
    ) -> CatCorreosAutorizados:
        """Agrega un correo o dominio autorizado y registra evento en auditoría."""
        valor_norm = entrada_in.valor.strip().lower().lstrip("@")
        if entrada_in.tipo_registro == "CORREO" and "@" not in valor_norm:
            raise HTTPException(
                status_code=400,
                detail="Si tipo_registro es 'CORREO', el valor debe ser una dirección de correo válida.",
            )
        if entrada_in.tipo_registro == "DOMINIO" and "@" in valor_norm:
            raise HTTPException(
                status_code=400,
                detail="Si tipo_registro es 'DOMINIO', indique únicamente el dominio (ej. 'gob.mx' o 'constructora.com').",
            )

        if entrada_in.id_contratista is not None:
            contratista = session.get(Contratistas, entrada_in.id_contratista)
            if not contratista or not contratista.activo:
                raise HTTPException(
                    status_code=404, detail="Empresa contratista no encontrada o inactiva."
                )

        existente = session.exec(
            select(CatCorreosAutorizados).where(CatCorreosAutorizados.valor == valor_norm)
        ).first()
        if existente:
            raise HTTPException(
                status_code=400,
                detail=f"El registro '{valor_norm}' ya existe en el diccionario de correos autorizados.",
            )

        nuevo = CatCorreosAutorizados(
            id_contratista=entrada_in.id_contratista,
            tipo_registro=entrada_in.tipo_registro,
            valor=valor_norm,
            activo=True,
        )
        session.add(nuevo)
        session.commit()
        session.refresh(nuevo)

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=admin.id_usuario,
            tipo_accion="SEGURIDAD",
            accion_ejecutada=f"ALTA_CORREO_AUTORIZADO_{nuevo.id_correo_autorizado}",
            descripcion=f"Registro en diccionario de correos: {valor_norm} ({entrada_in.tipo_registro})",
            ip_origen=ip_origen,
        )
        return nuevo

    @staticmethod
    def listar_entradas(
        session: Session, id_contratista: Optional[int] = None, solo_activos: bool = True
    ) -> List[CatCorreosAutorizados]:
               # Lista las entradas del diccionario de correos y dominios autorizados.
        #
        # Args:
        #     session: Sesión activa de base de datos.
        #     id_contratista: Si se indica, filtra las entradas de esa empresa contratista.
        #     solo_activos: Si es `True` (default), excluye las entradas dadas de baja.
        #
        # Returns:
        #     Lista de entradas que cumplen los filtros.
        # La consulta se arma de forma incremental: cada filtro solo se agrega si aplica.
        stmt = select(CatCorreosAutorizados)
        if solo_activos:
            stmt = stmt.where(col(CatCorreosAutorizados.activo).is_(True))
        if id_contratista is not None:
            stmt = stmt.where(CatCorreosAutorizados.id_contratista == id_contratista)
        return list(session.exec(stmt).all())

    @staticmethod
    def desactivar_entrada(
        session: Session, id_correo_autorizado: int, admin: Usuarios, ip_origen: str
    ) -> CatCorreosAutorizados:
        """Aplica baja lógica a una entrada del diccionario de correos autorizados."""
        entrada = session.get(CatCorreosAutorizados, id_correo_autorizado)
        if not entrada:
            raise HTTPException(
                status_code=404, detail="Entrada del diccionario de correos no encontrada."
            )
        entrada.activo = False
        session.add(entrada)
        session.commit()
        session.refresh(entrada)

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=admin.id_usuario,
            tipo_accion="SEGURIDAD",
            accion_ejecutada=f"BAJA_CORREO_AUTORIZADO_{id_correo_autorizado}",
            descripcion=f"Baja lógica de registro en diccionario de correos: {entrada.valor}",
            ip_origen=ip_origen,
        )
        return entrada

    @staticmethod
    def validar_correo_para_rol(session: Session, correo: str, nombre_rol: str) -> None:
        """Valida que un correo pertenezca a un dominio/correo autorizado según el rol del usuario."""
        correo_norm = correo.strip().lower()
        dominio = correo_norm.split("@")[-1] if "@" in correo_norm else ""
        rol_upper = nombre_rol.upper()

        if rol_upper == "SUPERINTENDENTE":
            coincidencias = list(
                session.exec(
                    select(CatCorreosAutorizados).where(
                        col(CatCorreosAutorizados.activo).is_(True),
                        col(CatCorreosAutorizados.id_contratista).is_not(None),
                        or_(
                            CatCorreosAutorizados.valor == correo_norm,
                            CatCorreosAutorizados.valor == dominio,
                        ),
                    )
                ).all()
            )
            if not coincidencias:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="El correo proporcionado no pertenece al diccionario de correos autorizados de ninguna empresa contratista registrada",
                )

            est_vigente = obtener_estatus_por_clave(
                session, "CONTRATO", "VIGENTE", obligatorio=False
            )
            tiene_contrato_activo = False
            for c in coincidencias:
                if c.id_contratista is not None and est_vigente:
                    contrato_activo = session.exec(
                        select(Contratos).where(
                            Contratos.id_contratista == c.id_contratista,
                            Contratos.id_estatus == est_vigente.id_estatus,
                        )
                    ).first()
                    if contrato_activo:
                        tiene_contrato_activo = True
                        break

            if not tiene_contrato_activo:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        "RN-ADM-01.11: La empresa contratista asociada a este correo no cuenta con un contrato "
                        "activo/vigente; no se pueden dar de alta nuevas cuentas operativas."
                    ),
                )
        else:
            coincidencia_inst = session.exec(
                select(CatCorreosAutorizados).where(
                    col(CatCorreosAutorizados.activo).is_(True),
                    col(CatCorreosAutorizados.id_contratista).is_(None),
                    or_(
                        CatCorreosAutorizados.valor == correo_norm,
                        CatCorreosAutorizados.valor == dominio,
                    ),
                )
            ).first()
            if not coincidencia_inst:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"RN-ADM-01.8: El correo '{correo_norm}' no pertenece a ningún dominio o correo "
                        f"institucional autorizado para el rol {rol_upper}."
                    ),
                )
