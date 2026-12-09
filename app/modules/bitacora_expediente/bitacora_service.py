"""Servicios de administración de bitácora electrónica y evidencias adjuntas.

Contexto del módulo:
    Gestiona las notas de bitácora de las obras, incluyendo su creación, edición, 
    firma electrónica y consulta. También controla los archivos fotograficos y
    que se relacionan con cada nota o reporte, respetando las restricciones de modificación
    y firma establecidas.

Clases contenidas:
    - `BitacoraService`: Administra las notas de bitacora, sus firmas electronicas,
       consultas y cambios de estado.
    - `EvidenciaService`: Valida, agrega y elimina evidencias adjuntas, verificando que el 
       registro relacionado permita realizar la operación.
"""

from typing import List, Optional
from fastapi import HTTPException, status
from sqlmodel import Session, col, func, select

from app.core.domain_helpers import (
    obtener_advertencias_calidad_obra,
    obtener_estatus_por_clave,
)
from app.core.security import (
    revalidar_credenciales_y_firmar_sat,
    validar_formato_y_tamano_archivo,
)
from app.models_base import (
    BitacoraNotas,
    BitacoraNotasFirmas,
    CatEstatus,
    CatTipoNotaBitacora,
    Contratos,
    EvidenciaAdjunta,
    ObraConceptos,
    Obras,
    ReporteDiarioSupervision,
    RolUsuario,
    Usuarios,
)
from app.modules.usuarios_accesos.service import AuditoriaService
from . import models

TIPOS_PERMITIDOS_POR_ROL = {
    "RESIDENTE": {
        "APERTURA",
        "ORDEN_TRABAJO",
        "AUTORIZACION_ADICIONALES",
        "SUSPENSION_TEMPORAL",
        "REANUDACION",
        "CIERRE",
    },
    "SUPERINTENDENTE": {
        "SOLICITUD",
        "INCIDENTE_OPERATIVO",
        "RESPUESTA",
        "AVISO_TERMINACION",
    },
    "SUPERVISOR": {
        "SEGUIMIENTO",
        "INCIDENCIA_CAMPO",
        "ACUERDO_JUNTA",
        "DICTAMEN_CALIDAD",
        "SOLICITUD",
        "INCIDENTE_OPERATIVO",
        "RESPUESTA",
        "ORDEN_TRABAJO",
        "AUTORIZACION_ADICIONALES",
    },
}


class BitacoraService:
    """Gestiona la bitácora electrónica inmutable, multifirma SAT y transiciones de obra."""

    @staticmethod
    def _verificar_bitacora_no_cerrada(session: Session, id_obra: int) -> None:
        obra = session.get(Obras, id_obra)
        if obra:
            est_obra = session.get(CatEstatus, obra.id_estatus)
            if est_obra and est_obra.clave in {"FINIQUITADA", "CERRADA"}:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="La bitácora del contrato se encuentra cerrada y congelada",
                )

        tipo_cierre = session.exec(
            select(CatTipoNotaBitacora).where(CatTipoNotaBitacora.clave == "CIERRE")
        ).first()
        if tipo_cierre:
            notas_cierre = list(
                session.exec(
                    select(BitacoraNotas).where(
                        BitacoraNotas.id_obra == id_obra,
                        BitacoraNotas.id_tipo_nota == tipo_cierre.id_tipo_nota,
                        col(BitacoraNotas.firmada).is_(True),
                    )
                ).all()
            )
            for nota_c in notas_cierre:
                firmas_c = list(
                    session.exec(
                        select(BitacoraNotasFirmas).where(
                            BitacoraNotasFirmas.id_nota == nota_c.id_nota
                        )
                    ).all()
                )
                if not firmas_c:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="La bitácora del contrato se encuentra cerrada y congelada",
                    )
                for fc in firmas_c:
                    usr_f = session.get(Usuarios, fc.id_usuario)
                    rol_f = session.get(RolUsuario, usr_f.id_rol_usuario) if usr_f else None
                    if rol_f and rol_f.nombre.upper() == "RESIDENTE":
                        raise HTTPException(
                            status_code=status.HTTP_403_FORBIDDEN,
                            detail="La bitácora del contrato se encuentra cerrada y congelada",
                        )

    @staticmethod
    def _enriquecer_nota(session: Session, nota: BitacoraNotas) -> models.BitacoraNotaPublic:
        tipo = session.get(CatTipoNotaBitacora, nota.id_tipo_nota)
        evidencias = list(
            session.exec(
                select(EvidenciaAdjunta).where(EvidenciaAdjunta.id_nota == nota.id_nota)
            ).all()
        )
        firmas = list(
            session.exec(
                select(BitacoraNotasFirmas, Usuarios, RolUsuario)
                .outerjoin(
                    Usuarios, col(Usuarios.id_usuario) == col(BitacoraNotasFirmas.id_usuario)
                )
                .outerjoin(
                    RolUsuario, col(RolUsuario.id_rol_usuario) == col(Usuarios.id_rol_usuario)
                )
                .where(BitacoraNotasFirmas.id_nota == nota.id_nota)
                .order_by(col(BitacoraNotasFirmas.id_firma).asc())
            ).all()
        )
        return models.BitacoraNotaPublic(
            id_nota=nota.id_nota,
            id_obra=nota.id_obra,
            id_usuario=nota.id_usuario,
            id_tipo_nota=nota.id_tipo_nota,
            clave_tipo_nota=tipo.clave if tipo else None,
            consecutivo_nota=nota.consecutivo_nota,
            asunto=nota.asunto,
            descripcion=nota.descripcion,
            fecha_registro=nota.fecha_registro,
            firmada=nota.firmada,
            sello_digital=nota.sello_digital,
            firmas=[
                models.BitacoraNotaFirmaPublic(
                    id_firma=f.id_firma,
                    id_usuario=f.id_usuario,
                    nombre_usuario=usr.nombre_completo if usr else None,
                    rol_usuario=rol.nombre if rol else None,
                    fecha_firma=f.fecha_firma,
                    sello_digital=f.sello_digital,
                )
                for f, usr, rol in firmas
            ],
            evidencias=[models.EvidenciaAdjuntaPublic(**e.model_dump()) for e in evidencias],
            advertencias_calidad=obtener_advertencias_calidad_obra(session, nota.id_obra),
        )

    @staticmethod
    def crear_nota(
        session: Session,
        nota_in: models.BitacoraNotaCreate,
        usuario: Usuarios,
        ip_origen: str,
    ) -> models.BitacoraNotaPublic:
        """Registra una nueva nota consecutiva en la bitácora validando rol, apertura y unicidad."""
        obra = session.get(Obras, nota_in.id_obra)
        if not obra:
            raise HTTPException(status_code=404, detail="La obra especificada no existe.")

        BitacoraService._verificar_bitacora_no_cerrada(session, obra.id_obra)

        est_obra = session.get(CatEstatus, obra.id_estatus)
        clave_est_obra = est_obra.clave if est_obra else ""
        if clave_est_obra in {"EN_CONFIGURACION", "ALERTA_VACANTE_OPERATIVA"}:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"RN-ADM-04.3: No se permite abrir ni operar la bitácora mientras la obra "
                    f"se encuentre en estado '{clave_est_obra}'."
                ),
            )

        rol_nombre = usuario.rol.nombre.upper() if usuario.rol else ""
        clave_tipo = nota_in.clave_tipo_nota.strip().upper()

        permitidos = TIPOS_PERMITIDOS_POR_ROL.get(rol_nombre, set())
        if clave_tipo not in permitidos:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"El rol '{rol_nombre}' no tiene autorización para emitir notas de tipo '{clave_tipo}'. "
                    f"Tipos permitidos: {sorted(permitidos)}"
                ),
            )

        tipo_cat = session.exec(
            select(CatTipoNotaBitacora).where(
                CatTipoNotaBitacora.clave == clave_tipo,
                col(CatTipoNotaBitacora.activo).is_(True),
            )
        ).first()
        if not tipo_cat:
            raise HTTPException(
                status_code=404,
                detail=f"El tipo de nota '{clave_tipo}' no existe en el catálogo.",
            )

        if clave_tipo in {"APERTURA", "CIERRE"}:
            nota_unica_existente = session.exec(
                select(BitacoraNotas).where(
                    BitacoraNotas.id_obra == obra.id_obra,
                    BitacoraNotas.id_tipo_nota == tipo_cat.id_tipo_nota,
                )
            ).first()
            if nota_unica_existente:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"La obra ya cuenta con una nota de tipo '{clave_tipo}' en bitácora "
                        "(máximo una nota de este tipo por obra)."
                    ),
                )

        ultimo_consecutivo = (
            session.exec(
                select(func.max(col(BitacoraNotas.consecutivo_nota))).where(
                    BitacoraNotas.id_obra == obra.id_obra
                )
            ).one()
            or 0
        )

        if ultimo_consecutivo == 0:
            if clave_tipo != "APERTURA" or rol_nombre != "RESIDENTE":
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        "RN-RES-01.1: Ningún actor puede crear notas si la obra no cuenta con la "
                        "nota consecutiva #1 de tipo 'APERTURA' emitida por el Residente."
                    ),
                )
        else:
            nota_uno = session.exec(
                select(BitacoraNotas).where(
                    BitacoraNotas.id_obra == obra.id_obra,
                    BitacoraNotas.consecutivo_nota == 1,
                )
            ).first()
            if not nota_uno or not nota_uno.firmada:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="RN-RES-01.1: La Nota #1 de APERTURA debe estar firmada electrónicamente por el Residente.",
                )

        if (
            nota_in.id_obra_concepto_adicional is not None
            and nota_in.cantidad_adicional_autorizada is not None
        ):
            if rol_nombre != "RESIDENTE":
                raise HTTPException(
                    status_code=403,
                    detail="RN-RES-02.1: Solo el Residente puede autorizar cantidades adicionales en catálogo.",
                )
            conc = session.get(ObraConceptos, nota_in.id_obra_concepto_adicional)
            if not conc or conc.id_obra != obra.id_obra:
                raise HTTPException(
                    status_code=404,
                    detail="Concepto de obra para cantidad adicional no encontrado.",
                )
            conc.cantidad_adicional_autorizada += nota_in.cantidad_adicional_autorizada
            session.add(conc)

        nueva_nota = BitacoraNotas(
            id_obra=obra.id_obra,
            id_usuario=usuario.id_usuario,
            id_tipo_nota=tipo_cat.id_tipo_nota,
            consecutivo_nota=int(ultimo_consecutivo) + 1,
            asunto=nota_in.asunto,
            descripcion=nota_in.descripcion,
            firmada=False,
            sello_digital=None,
        )
        session.add(nueva_nota)
        session.commit()
        session.refresh(nueva_nota)

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=usuario.id_usuario,
            id_obra=obra.id_obra,
            tipo_accion="CREACION",
            accion_ejecutada=f"CREACION_NOTA_BITACORA_{nueva_nota.id_nota}",
            descripcion=f"Creación de nota #{nueva_nota.consecutivo_nota} ({clave_tipo})",
            ip_origen=ip_origen,
        )
        return BitacoraService._enriquecer_nota(session, nueva_nota)

    @staticmethod
    def editar_nota(
        session: Session,
        id_nota: int,
        nota_in: models.BitacoraNotaUpdate,
        usuario: Usuarios,
        ip_origen: str,
    ) -> models.BitacoraNotaPublic:
        """Edita asunto y descripción de una nota únicamente por su autor antes de recibir firmas."""
        nota = session.get(BitacoraNotas, id_nota)
        if not nota:
            raise HTTPException(status_code=404, detail="Nota de bitácora no encontrada.")

        BitacoraService._verificar_bitacora_no_cerrada(session, nota.id_obra)

        if nota.id_usuario != usuario.id_usuario:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Solo el autor de la nota puede modificarla antes de recibir firmas.",
            )

        total_firmas = session.exec(
            select(func.count(col(BitacoraNotasFirmas.id_firma))).where(
                BitacoraNotasFirmas.id_nota == nota.id_nota
            )
        ).one()
        if total_firmas > 0 or nota.firmada:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="RNF-SEG-02: La nota ya cuenta con firma electrónica registrada y es inmutable.",
            )

        if nota_in.asunto is not None:
            asunto_limpio = nota_in.asunto.strip()
            if not asunto_limpio:
                raise HTTPException(
                    status_code=400, detail="El asunto de la nota no puede estar vacío."
                )
            nota.asunto = asunto_limpio
        if nota_in.descripcion is not None:
            desc_limpia = nota_in.descripcion.strip()
            if not desc_limpia:
                raise HTTPException(
                    status_code=400, detail="La descripción de la nota no puede estar vacía."
                )
            nota.descripcion = desc_limpia

        session.add(nota)
        session.commit()
        session.refresh(nota)

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=usuario.id_usuario,
            id_obra=nota.id_obra,
            tipo_accion="MODIFICACION",
            accion_ejecutada=f"EDICION_NOTA_BITACORA_{nota.id_nota}",
            descripcion=f"Edición previa a firma de nota #{nota.consecutivo_nota}",
            ip_origen=ip_origen,
        )
        return BitacoraService._enriquecer_nota(session, nota)

    @staticmethod
    def firmar_nota(
        session: Session,
        id_nota: int,
        firma_in: models.BitacoraNotaFirmaInput,
        usuario: Usuarios,
        ip_origen: str,
    ) -> models.BitacoraNotaPublic:
        """Estampa firma electrónica SAT multifirma en una nota de bitácora (RF-BIT-02)."""
        nota = session.get(BitacoraNotas, id_nota)
        if not nota:
            raise HTTPException(status_code=404, detail="Nota de bitácora no encontrada.")

        BitacoraService._verificar_bitacora_no_cerrada(session, nota.id_obra)

        rol_obj = session.get(RolUsuario, usuario.id_rol_usuario)
        rol_nombre = rol_obj.nombre.upper() if rol_obj else ""
        if rol_nombre not in {"RESIDENTE", "SUPERVISOR", "SUPERINTENDENTE"}:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Solo perfiles operativos asignados (RESIDENTE, SUPERVISOR, SUPERINTENDENTE) pueden firmar notas.",
            )

        firma_previa_usuario = session.exec(
            select(BitacoraNotasFirmas).where(
                BitacoraNotasFirmas.id_nota == nota.id_nota,
                BitacoraNotasFirmas.id_usuario == usuario.id_usuario,
            )
        ).first()
        if firma_previa_usuario:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="RF-BIT-02: Este usuario ya estampó su firma electrónica en esta nota de bitácora.",
            )

        tipo_cat = session.get(CatTipoNotaBitacora, nota.id_tipo_nota)
        clave_tipo = tipo_cat.clave if tipo_cat else ""

        firmas_existentes = list(
            session.exec(
                select(BitacoraNotasFirmas).where(BitacoraNotasFirmas.id_nota == nota.id_nota)
            ).all()
        )

        if len(firmas_existentes) == 0 and clave_tipo == "AVISO_TERMINACION":
            min_requeridas = max(6, tipo_cat.min_imagenes if tipo_cat else 0)
            total_fotos = session.exec(
                select(func.count(col(EvidenciaAdjunta.id_evidencia))).where(
                    EvidenciaAdjunta.id_nota == nota.id_nota
                )
            ).one()
            if total_fotos < min_requeridas:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"RN-SUPT-05.2: La nota de '{clave_tipo}' requiere mínimo {min_requeridas} "
                        f"fotografías válidas adjuntas antes de estampar la primera firma (actuales: {total_fotos})."
                    ),
                )

        sello = revalidar_credenciales_y_firmar_sat(
            correo_confirmacion=firma_in.correo_confirmacion,
            password_confirmacion=firma_in.password_confirmacion,
            usuario=usuario,
            entidad="BITACORA_NOTA",
            id_referencia=nota.id_nota,
            cadena_original=(
                f"BITACORA-OBRA:{nota.id_obra}-NOTA:{nota.consecutivo_nota}-"
                f"TIPO:{clave_tipo}-USR:{usuario.id_usuario}"
            ),
        )
        residente_ya_firmo = False
        for fe in firmas_existentes:
            usr_e = session.get(Usuarios, fe.id_usuario)
            rol_e = session.get(RolUsuario, usr_e.id_rol_usuario) if usr_e else None
            if rol_e and rol_e.nombre.upper() == "RESIDENTE":
                residente_ya_firmo = True
                break

        nueva_firma = BitacoraNotasFirmas(
            id_nota=nota.id_nota,
            id_usuario=usuario.id_usuario,
            sello_digital=sello,
        )
        session.add(nueva_firma)

        if len(firmas_existentes) == 0:
            nota.firmada = True
            nota.sello_digital = sello
            session.add(nota)

        obra = session.get(Obras, nota.id_obra)

        if rol_nombre == "RESIDENTE" and not residente_ya_firmo and obra:
            if clave_tipo == "SUSPENSION_TEMPORAL":
                est_susp = obtener_estatus_por_clave(
                    session, "OBRA", "SUSPENDIDA", obligatorio=False
                )
                if est_susp:
                    obra.id_estatus = est_susp.id_estatus
                    session.add(obra)

            elif clave_tipo == "REANUDACION":
                est_eje = obtener_estatus_por_clave(
                    session, "OBRA", "EN_EJECUCION", obligatorio=False
                )
                if est_eje:
                    obra.id_estatus = est_eje.id_estatus
                    session.add(obra)

    # Actualiza el estado de la obra y del contrato cuando se registra una nota de tipo CIERRE.

            elif clave_tipo == "CIERRE":
                est_cerrada = obtener_estatus_por_clave(
                    session, "OBRA", "FINIQUITADA", obligatorio=False
                )
                if est_cerrada:
                    obra.id_estatus = est_cerrada.id_estatus
                    session.add(obra)
                contrato = session.exec(
                    select(Contratos).where(Contratos.id_obra == obra.id_obra)
                ).first()
                est_cont_fin = obtener_estatus_por_clave(
                    session, "CONTRATO", "FINIQUITADO", obligatorio=False
                )
                if contrato and est_cont_fin:
                    contrato.id_estatus = est_cont_fin.id_estatus
                    session.add(contrato)

        session.commit()
        session.refresh(nota)

# Registra la firma electronica en el historial de auditoria para mantener un seguimiento de las
# acciones realizadas.

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=usuario.id_usuario,
            id_obra=nota.id_obra,
            tipo_accion="FIRMA",
            accion_ejecutada=f"FIRMA_NOTA_BITACORA_{nota.id_nota}_USR_{usuario.id_usuario}",
            descripcion=f"Firma electrónica SAT de {rol_nombre} en nota #{nota.consecutivo_nota} ({clave_tipo})",
            ip_origen=ip_origen,
        )
        return BitacoraService._enriquecer_nota(session, nota)

    @staticmethod
    def consultar_paginado(
        session: Session, id_obra: int, skip: int = 0, limit: int = 20
    ) -> List[models.BitacoraNotaPublic]:
        """Consulta las notas de bitácora de una obra ordenadas por consecutivo con paginación."""
        limit_seguro = min(max(1, limit), 100)
        notas = list(
            session.exec(
                select(BitacoraNotas)
                .where(BitacoraNotas.id_obra == id_obra)
                .order_by(col(BitacoraNotas.consecutivo_nota).asc())
                .offset(max(0, skip))
                .limit(limit_seguro)
            ).all()
        )
        return [BitacoraService._enriquecer_nota(session, n) for n in notas]


class EvidenciaService:
    """Administra la evidencia fotográfica y documental adjunta a notas de bitácora o reportes diarios."""

    @staticmethod
    def validar_destino_evidencia(
        session: Session, id_nota: Optional[int], id_reporte: Optional[int]
    ) -> int:
        """Valida relación XOR, existencia, bitácora abierta e inmutabilidad; retorna el id_obra destino."""
        tiene_nota = id_nota is not None
        tiene_reporte = id_reporte is not None
        if tiene_nota == tiene_reporte:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Debe vincular la evidencia exactamente a una nota de bitácora (id_nota) o a un reporte de supervisión (id_reporte), no a ambos.",
            )

# Comprueba que la nota exista, que su bitacora siga abierta y que todavia permita agregar evidencias.
        if id_nota is not None:
            nota = session.get(BitacoraNotas, id_nota)
            if not nota:
                raise HTTPException(status_code=404, detail="Nota de bitácora no encontrada.")
            BitacoraService._verificar_bitacora_no_cerrada(session, nota.id_obra)
            total_firmas = session.exec(
                select(func.count(col(BitacoraNotasFirmas.id_firma))).where(
                    BitacoraNotasFirmas.id_nota == nota.id_nota
                )
            ).one()
            if nota.firmada or total_firmas > 0:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="RN-SUPT-05.3 / RNF-SEG-02: No se pueden agregar evidencias a una nota de bitácora ya firmada.",
                )
            return nota.id_obra

#Comprueba que el reporte exista y que no se encuentre firmado antes de permitir agregar una evidencia.
        assert id_reporte is not None
        reporte = session.get(ReporteDiarioSupervision, id_reporte)
        if not reporte:
            raise HTTPException(status_code=404, detail="Reporte de supervisión no encontrado.")
        BitacoraService._verificar_bitacora_no_cerrada(session, reporte.id_obra)
        est_rep = session.get(CatEstatus, reporte.id_estatus_reporte)
        if est_rep and est_rep.clave == "FIRMADO":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="RN-SUP-03.4 / RNF-SEG-02: No se pueden agregar evidencias a un reporte de supervisión ya firmado.",
            )
        return reporte.id_obra

    @staticmethod
    def agregar_evidencia(
        session: Session, ev_in: models.EvidenciaAdjuntaCreate
    ) -> EvidenciaAdjunta:
        """Adjunta una evidencia válida a una nota de bitácora o reporte de supervisión."""
        validar_formato_y_tamano_archivo(ev_in.ruta_archivo, (".pdf", ".jpg", ".jpeg", ".png"))
        EvidenciaService.validar_destino_evidencia(session, ev_in.id_nota, ev_in.id_reporte)

        nueva_ev = EvidenciaAdjunta(
            id_nota=ev_in.id_nota,
            id_reporte=ev_in.id_reporte,
            ruta_archivo=ev_in.ruta_archivo,
            descripcion_pie_foto=ev_in.descripcion_pie_foto,
        )
        session.add(nueva_ev)
        session.commit()
        session.refresh(nueva_ev)
        return nueva_ev

    @staticmethod
    def eliminar_evidencia(session: Session, id_evidencia: int) -> dict:
        """Elimina una evidencia siempre que su nota no esté firmada o el reporte siga en BORRADOR."""
        ev = session.get(EvidenciaAdjunta, id_evidencia)
        if not ev:
            raise HTTPException(status_code=404, detail="Evidencia adjunta no encontrada.")

        if ev.id_nota is not None:
            nota = session.get(BitacoraNotas, ev.id_nota)
            if nota:
                BitacoraService._verificar_bitacora_no_cerrada(session, nota.id_obra)
                total_firmas = session.exec(
                    select(func.count(col(BitacoraNotasFirmas.id_firma))).where(
                        BitacoraNotasFirmas.id_nota == nota.id_nota
                    )
                ).one()
                if nota.firmada or total_firmas > 0:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="RN-SUPT-05.3 / RNF-SEG-02: Prohibido eliminar evidencias de una nota de bitácora ya firmada.",
                    )

# Para las evidencias de reportes, verifica que el registro no este enviado ni firmado antes de permitir su eliminacion.
        elif ev.id_reporte is not None:
            reporte = session.get(ReporteDiarioSupervision, ev.id_reporte)
            if reporte:
                BitacoraService._verificar_bitacora_no_cerrada(session, reporte.id_obra)
            est_rep = session.get(CatEstatus, reporte.id_estatus_reporte) if reporte else None
            if est_rep and est_rep.clave in {"ENVIADO", "FIRMADO"}:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=(
                        "RN-SUP-03.4 / RNF-SEG-02: Solo se pueden eliminar fotografías de un reporte diario "
                        f"en estado BORRADOR (estatus actual: {est_rep.clave})."
                    ),
                )
# Elimina el registro de evidencia una vez que se cumplen las condiciones necesarias para realizar la operacion.
        session.delete(ev)
        session.commit()
        return {"detalle": f"Evidencia {id_evidencia} eliminada correctamente."}
