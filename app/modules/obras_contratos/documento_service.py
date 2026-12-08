"""Servicio del expediente documental consolidado y repositorio previo al inicio de obra.

Contexto del módulo:
    Centraliza el inventario de archivos vinculados a una obra (`RF-ADM-07`), su descarga
    autenticada y auditada desde `uploads/`, y la gestión flexible del repositorio previo al
    inicio en 3 bloques (`RF-ADM-08`: Planeación, Contratación e Inicio Operativo).

Clases contenidas:
    - `DocumentosObraService`: Lista documentos consolidados, resuelve descargas seguras y
      administra el checklist de documentos previos (`Obra_Documentos_Previos`).
"""

from datetime import datetime, time, timezone
from decimal import Decimal
from pathlib import Path
from typing import Dict, List, Literal, Optional
from fastapi import HTTPException, status
from sqlmodel import Session, col, select

from app.core.domain_helpers import redondear_2
from app.core.storage import resolver_archivo_local
from app.models_base import (
    BitacoraNotas,
    CatConceptosMaestro,
    CatEstatus,
    CatTipoDocumentoPrevio,
    CatTipoEnsayo,
    CatTipoPoliza,
    Contratos,
    ControlCalidadPruebas,
    Estimaciones,
    EvidenciaAdjunta,
    FacturacionEstimacion,
    ObraConceptos,
    ObraDocumentosPrevios,
    Polizas,
    ReporteDiarioSupervision,
    Usuarios,
)
from app.modules.usuarios_accesos.service import AuditoriaService
from . import models
from .obra_service import ObraContratoService


class DocumentosObraService:
    """Gestiona el expediente documental unificado por obra y el repositorio de documentos previos (RF-ADM-07)."""

    @staticmethod
    def _build_download_url(id_obra: int, categoria: str, id_documento: int) -> str:
        return (
            f"/api/v1/obras-contratos/obras/{id_obra}/documentos/descargar"
            f"?categoria={categoria}&id_documento={id_documento}"
        )

    @staticmethod
    def listar_documentos_obra(
        session: Session, id_obra: int
    ) -> List[models.DocumentoObraPublic]:
        """Consolida todos los documentos descargables pertenecientes a una obra."""
        ObraContratoService.obtener_obra(session, id_obra)
        documentos: List[models.DocumentoObraPublic] = []

        contrato = session.exec(select(Contratos).where(Contratos.id_obra == id_obra)).first()
        if contrato and contrato.archivo_contrato:
            fecha_c = (
                datetime.combine(contrato.fecha_contrato, time.min, tzinfo=timezone.utc)
                if contrato.fecha_contrato
                else None
            )
            documentos.append(
                models.DocumentoObraPublic(
                    id_documento=contrato.id_contrato,
                    categoria="CONTRATO",
                    nombre_archivo=Path(contrato.archivo_contrato).name,
                    tipo_documento=f"Contrato {contrato.numero_contrato}",
                    fecha_carga=fecha_c,
                    usuario_registro=None,
                    download_url=DocumentosObraService._build_download_url(
                        id_obra, "CONTRATO", contrato.id_contrato
                    ),
                )
            )

        if contrato:
            polizas = list(
                session.exec(
                    select(Polizas)
                    .where(Polizas.id_contrato == contrato.id_contrato)
                    .order_by(col(Polizas.id_poliza).asc())
                ).all()
            )
            for pol in polizas:
                if not pol.archivo_poliza:
                    continue
                tipo_pol = session.get(CatTipoPoliza, pol.id_tipo_poliza)
                clave_pol = tipo_pol.clave if tipo_pol else "FIANZA"
                fecha_p = (
                    datetime.combine(pol.fecha_emision, time.min, tzinfo=timezone.utc)
                    if pol.fecha_emision
                    else None
                )
                documentos.append(
                    models.DocumentoObraPublic(
                        id_documento=pol.id_poliza,
                        categoria="POLIZA",
                        nombre_archivo=Path(pol.archivo_poliza).name,
                        tipo_documento=f"Póliza {clave_pol} ({pol.numero_poliza})",
                        fecha_carga=fecha_p,
                        usuario_registro=None,
                        download_url=DocumentosObraService._build_download_url(
                            id_obra, "POLIZA", pol.id_poliza
                        ),
                    )
                )

        facturas = list(
            session.exec(
                select(FacturacionEstimacion, Estimaciones)
                .join(
                    Estimaciones,
                    col(Estimaciones.id_estimacion) == col(FacturacionEstimacion.id_estimacion),
                )
                .where(Estimaciones.id_obra == id_obra)
                .order_by(col(FacturacionEstimacion.id_factura).asc())
            ).all()
        )
        for fact, est in facturas:
            supt = session.get(Usuarios, est.id_superintendente)
            autor = supt.nombre_completo if supt else None
            if fact.ruta_pdf:
                documentos.append(
                    models.DocumentoObraPublic(
                        id_documento=fact.id_factura,
                        categoria="FACTURA_PDF",
                        nombre_archivo=Path(fact.ruta_pdf).name,
                        tipo_documento=f"CFDI PDF - Est. #{est.numero_estimacion} ({fact.folio_fiscal})",
                        fecha_carga=fact.fecha_carga,
                        usuario_registro=autor,
                        download_url=DocumentosObraService._build_download_url(
                            id_obra, "FACTURA_PDF", fact.id_factura
                        ),
                    )
                )
            if fact.ruta_xml:
                documentos.append(
                    models.DocumentoObraPublic(
                        id_documento=fact.id_factura,
                        categoria="FACTURA_XML",
                        nombre_archivo=Path(fact.ruta_xml).name,
                        tipo_documento=f"CFDI XML - Est. #{est.numero_estimacion} ({fact.folio_fiscal})",
                        fecha_carga=fact.fecha_carga,
                        usuario_registro=autor,
                        download_url=DocumentosObraService._build_download_url(
                            id_obra, "FACTURA_XML", fact.id_factura
                        ),
                    )
                )

        pruebas = list(
            session.exec(
                select(ControlCalidadPruebas, ObraConceptos)
                .join(
                    ObraConceptos,
                    col(ObraConceptos.id_obra_concepto)
                    == col(ControlCalidadPruebas.id_obra_concepto),
                )
                .where(ObraConceptos.id_obra == id_obra)
                .order_by(col(ControlCalidadPruebas.id_prueba).asc())
            ).all()
        )
        for pr, conc in pruebas:
            if not pr.url_reporte_laboratorio:
                continue
            ensayo = session.get(CatTipoEnsayo, pr.id_tipo_ensayo)
            maestro = session.get(CatConceptosMaestro, conc.id_concepto_maestro)
            nom_ens = ensayo.nombre if ensayo else "Laboratorio"
            clave_c = maestro.clave_concepto if maestro else f"ID {conc.id_obra_concepto}"
            documentos.append(
                models.DocumentoObraPublic(
                    id_documento=pr.id_prueba,
                    categoria="PRUEBA_CALIDAD",
                    nombre_archivo=Path(pr.url_reporte_laboratorio).name,
                    tipo_documento=f"Prueba de Laboratorio - {nom_ens} ({clave_c})",
                    fecha_carga=datetime.combine(pr.fecha_muestreo, time.min, tzinfo=timezone.utc),
                    usuario_registro=None,
                    download_url=DocumentosObraService._build_download_url(
                        id_obra, "PRUEBA_CALIDAD", pr.id_prueba
                    ),
                )
            )

        conceptos_apu = list(
            session.exec(
                select(ObraConceptos)
                .where(
                    ObraConceptos.id_obra == id_obra,
                    col(ObraConceptos.dictamen_apu_url).is_not(None),
                )
                .order_by(col(ObraConceptos.id_obra_concepto).asc())
            ).all()
        )
        for conc in conceptos_apu:
            if not conc.dictamen_apu_url:
                continue
            maestro = session.get(CatConceptosMaestro, conc.id_concepto_maestro)
            clave_c = maestro.clave_concepto if maestro else f"ID {conc.id_obra_concepto}"
            documentos.append(
                models.DocumentoObraPublic(
                    id_documento=conc.id_obra_concepto,
                    categoria="DICTAMEN_APU",
                    nombre_archivo=Path(conc.dictamen_apu_url).name,
                    tipo_documento=f"Dictamen APU Extraordinario ({clave_c})",
                    fecha_carga=None,
                    usuario_registro=None,
                    download_url=DocumentosObraService._build_download_url(
                        id_obra, "DICTAMEN_APU", conc.id_obra_concepto
                    ),
                )
            )

        ev_notas = list(
            session.exec(
                select(EvidenciaAdjunta, BitacoraNotas)
                .join(BitacoraNotas, col(BitacoraNotas.id_nota) == col(EvidenciaAdjunta.id_nota))
                .where(BitacoraNotas.id_obra == id_obra)
                .order_by(col(EvidenciaAdjunta.id_evidencia).asc())
            ).all()
        )
        for ev, nota in ev_notas:
            usr = session.get(Usuarios, nota.id_usuario)
            documentos.append(
                models.DocumentoObraPublic(
                    id_documento=ev.id_evidencia,
                    categoria="EVIDENCIA",
                    nombre_archivo=Path(ev.ruta_archivo).name,
                    tipo_documento=f"Evidencia Bitácora Nota #{nota.consecutivo_nota}",
                    fecha_carga=ev.fecha_carga,
                    usuario_registro=usr.nombre_completo if usr else None,
                    download_url=DocumentosObraService._build_download_url(
                        id_obra, "EVIDENCIA", ev.id_evidencia
                    ),
                )
            )

        ev_reportes = list(
            session.exec(
                select(EvidenciaAdjunta, ReporteDiarioSupervision)
                .join(
                    ReporteDiarioSupervision,
                    col(ReporteDiarioSupervision.id_reporte) == col(EvidenciaAdjunta.id_reporte),
                )
                .where(ReporteDiarioSupervision.id_obra == id_obra)
                .order_by(col(EvidenciaAdjunta.id_evidencia).asc())
            ).all()
        )
        for ev, rep in ev_reportes:
            sup = session.get(Usuarios, rep.id_supervisor)
            documentos.append(
                models.DocumentoObraPublic(
                    id_documento=ev.id_evidencia,
                    categoria="EVIDENCIA",
                    nombre_archivo=Path(ev.ruta_archivo).name,
                    tipo_documento=f"Evidencia Reporte Diario {rep.fecha_reporte.isoformat()}",
                    fecha_carga=ev.fecha_carga,
                    usuario_registro=sup.nombre_completo if sup else None,
                    download_url=DocumentosObraService._build_download_url(
                        id_obra, "EVIDENCIA", ev.id_evidencia
                    ),
                )
            )

        docs_previos = list(
            session.exec(
                select(ObraDocumentosPrevios)
                .where(
                    ObraDocumentosPrevios.id_obra == id_obra,
                    col(ObraDocumentosPrevios.activo).is_(True),
                )
                .order_by(col(ObraDocumentosPrevios.id_doc_previo).asc())
            ).all()
        )
        for dp in docs_previos:
            tipo_dp = session.get(CatTipoDocumentoPrevio, dp.id_tipo_doc)
            usr_dp = session.get(Usuarios, dp.id_usuario_carga)
            etiqueta_tipo = (
                f"{tipo_dp.nombre} ({tipo_dp.bloque})"
                if tipo_dp
                else f"Tipo ID {dp.id_tipo_doc}"
            )
            documentos.append(
                models.DocumentoObraPublic(
                    id_documento=dp.id_doc_previo,
                    categoria="DOCUMENTO_PREVIO",
                    nombre_archivo=dp.nombre_original,
                    tipo_documento=f"Documento Previo - {etiqueta_tipo}",
                    fecha_carga=dp.fecha_carga,
                    usuario_registro=usr_dp.nombre_completo if usr_dp else None,
                    download_url=DocumentosObraService._build_download_url(
                        id_obra, "DOCUMENTO_PREVIO", dp.id_doc_previo
                    ),
                )
            )

        return documentos

    @staticmethod
    def listar_tipos_documento_previo(
        session: Session,
    ) -> List[models.TipoDocumentoPrevioPublic]:
        """Retorna el catálogo activo de tipos de documento previo al inicio de obra."""
        tipos = list(
            session.exec(
                select(CatTipoDocumentoPrevio)
                .where(col(CatTipoDocumentoPrevio.activo).is_(True))
                .order_by(col(CatTipoDocumentoPrevio.id_tipo_doc).asc())
            ).all()
        )
        resultado: List[models.TipoDocumentoPrevioPublic] = []
        for t in tipos:
            bloque_val: Literal["PLANEACION", "CONTRATACION", "INICIO_OPERATIVO"] = (
                "PLANEACION"
                if t.bloque == "PLANEACION"
                else ("CONTRATACION" if t.bloque == "CONTRATACION" else "INICIO_OPERATIVO")
            )
            resultado.append(
                models.TipoDocumentoPrevioPublic(
                    id_tipo_doc=t.id_tipo_doc,
                    clave=t.clave,
                    nombre=t.nombre,
                    bloque=bloque_val,
                    obligatorio_recomendado=t.obligatorio_recomendado,
                    activo=t.activo,
                )
            )
        return resultado

    @staticmethod
    def validar_tipo_documento_previo(
        session: Session, id_tipo_doc: int
    ) -> CatTipoDocumentoPrevio:
        """Valida que el tipo de documento previo exista y esté activo."""
        tipo = session.get(CatTipoDocumentoPrevio, id_tipo_doc)
        if not tipo or not tipo.activo:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Tipo de documento previo ID {id_tipo_doc} no encontrado o inactivo.",
            )
        return tipo

    @staticmethod
    def _enriquecer_doc_previo(
        session: Session, doc: ObraDocumentosPrevios
    ) -> models.ObraDocumentoPrevioPublic:
        tipo = session.get(CatTipoDocumentoPrevio, doc.id_tipo_doc)
        usr = session.get(Usuarios, doc.id_usuario_carga)
        return models.ObraDocumentoPrevioPublic(
            id_doc_previo=doc.id_doc_previo,
            id_obra=doc.id_obra,
            id_tipo_doc=doc.id_tipo_doc,
            clave_tipo_doc=tipo.clave if tipo else "DESCONOCIDO",
            nombre_tipo_doc=tipo.nombre if tipo else f"Tipo ID {doc.id_tipo_doc}",
            bloque=tipo.bloque if tipo else "INICIO_OPERATIVO",
            obligatorio_recomendado=tipo.obligatorio_recomendado if tipo else False,
            id_usuario_carga=doc.id_usuario_carga,
            usuario_carga=usr.nombre_completo if usr else None,
            nombre_original=doc.nombre_original,
            observaciones=doc.observaciones,
            fecha_carga=doc.fecha_carga,
            activo=doc.activo,
            download_url=DocumentosObraService._build_download_url(
                doc.id_obra, "DOCUMENTO_PREVIO", doc.id_doc_previo
            ),
        )

    @staticmethod
    def listar_documentos_previos_obra(
        session: Session, id_obra: int
    ) -> models.ObraDocumentosPreviosRespuesta:
        """Lista los documentos previos activos de la obra junto con el resumen de checklist."""
        ObraContratoService.obtener_obra(session, id_obra)

        tipos_activos = list(
            session.exec(
                select(CatTipoDocumentoPrevio)
                .where(col(CatTipoDocumentoPrevio.activo).is_(True))
                .order_by(col(CatTipoDocumentoPrevio.id_tipo_doc).asc())
            ).all()
        )
        docs_activos = list(
            session.exec(
                select(ObraDocumentosPrevios)
                .where(
                    ObraDocumentosPrevios.id_obra == id_obra,
                    col(ObraDocumentosPrevios.activo).is_(True),
                )
                .order_by(col(ObraDocumentosPrevios.fecha_carga).desc())
            ).all()
        )

        conteo_por_tipo: Dict[int, int] = {}
        for d in docs_activos:
            conteo_por_tipo[d.id_tipo_doc] = conteo_por_tipo.get(d.id_tipo_doc, 0) + 1

        detalle_checklist: List[models.ChecklistTipoDocumentoPrevioItem] = []
        tipos_faltantes: List[str] = []
        total_rec = 0
        rec_cargados = 0

        for t in tipos_activos:
            cant = conteo_por_tipo.get(t.id_tipo_doc, 0)
            cargado = cant > 0
            if t.obligatorio_recomendado:
                total_rec += 1
                if cargado:
                    rec_cargados += 1
                else:
                    tipos_faltantes.append(t.clave)
            detalle_checklist.append(
                models.ChecklistTipoDocumentoPrevioItem(
                    id_tipo_doc=t.id_tipo_doc,
                    clave=t.clave,
                    nombre=t.nombre,
                    bloque=t.bloque,
                    obligatorio_recomendado=t.obligatorio_recomendado,
                    cargado=cargado,
                    cantidad_archivos=cant,
                )
            )

        rec_faltantes = max(0, total_rec - rec_cargados)
        pct_completitud = (
            redondear_2((Decimal(rec_cargados) / Decimal(total_rec)) * Decimal("100.00"))
            if total_rec > 0
            else Decimal("100.00")
        )

        return models.ObraDocumentosPreviosRespuesta(
            id_obra=id_obra,
            resumen_checklist=models.ChecklistDocumentosPreviosResumen(
                total_recomendados=total_rec,
                recomendados_cargados=rec_cargados,
                recomendados_faltantes=rec_faltantes,
                porcentaje_completitud=pct_completitud,
                tipos_faltantes=tipos_faltantes,
                detalle_checklist=detalle_checklist,
            ),
            documentos=[
                DocumentosObraService._enriquecer_doc_previo(session, d)
                for d in docs_activos
            ],
        )

    @staticmethod
    def registrar_documento_previo(
        session: Session,
        id_obra: int,
        id_tipo_doc: int,
        nombre_original: str,
        ruta_archivo: str,
        observaciones: Optional[str],
        usuario: Usuarios,
        ip_origen: str,
    ) -> models.ObraDocumentoPrevioPublic:
        """Registra un documento previo al inicio de obra y genera evento de auditoría."""
        ObraContratoService.obtener_obra(session, id_obra)
        tipo = DocumentosObraService.validar_tipo_documento_previo(session, id_tipo_doc)

        obs_limpia = observaciones.strip() if observaciones and observaciones.strip() else None
        nuevo = ObraDocumentosPrevios(
            id_obra=id_obra,
            id_tipo_doc=tipo.id_tipo_doc,
            id_usuario_carga=usuario.id_usuario,
            nombre_original=nombre_original,
            ruta_archivo=ruta_archivo,
            observaciones=obs_limpia,
            activo=True,
        )
        session.add(nuevo)
        session.commit()
        session.refresh(nuevo)

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=usuario.id_usuario,
            id_obra=id_obra,
            tipo_accion="CARGA_DOCUMENTO",
            accion_ejecutada=f"ALTA_DOC_PREVIO_{nuevo.id_doc_previo}",
            descripcion=(
                f"Carga de documento previo '{tipo.clave}' ({nombre_original}) en obra ID {id_obra}"
            ),
            ip_origen=ip_origen,
        )
        return DocumentosObraService._enriquecer_doc_previo(session, nuevo)

    @staticmethod
    def desactivar_documento_previo(
        session: Session,
        id_obra: int,
        id_doc_previo: int,
        usuario: Usuarios,
        ip_origen: str,
    ) -> dict:
        """Aplica baja lógica a un documento previo siempre que la obra no esté FINIQUITADA."""
        obra = ObraContratoService.obtener_obra(session, id_obra)
        est_obra = session.get(CatEstatus, obra.id_estatus)
        if est_obra and est_obra.clave == "FINIQUITADA":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No se pueden dar de baja documentos previos cuando la obra se encuentra FINIQUITADA.",
            )

        doc = session.get(ObraDocumentosPrevios, id_doc_previo)
        if not doc or doc.id_obra != id_obra:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Documento previo no encontrado para la obra especificada.",
            )
        if not doc.activo:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El documento previo ya se encuentra dado de baja.",
            )

        doc.activo = False
        session.add(doc)
        session.commit()

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=usuario.id_usuario,
            id_obra=id_obra,
            tipo_accion="ELIMINACION_LOGICA",
            accion_ejecutada=f"BAJA_DOC_PREVIO_{doc.id_doc_previo}",
            descripcion=(
                f"Baja lógica de documento previo ID {doc.id_doc_previo} ({doc.nombre_original}) en obra ID {id_obra}"
            ),
            ip_origen=ip_origen,
        )
        return {
            "detalle": f"Documento previo ID {id_doc_previo} dado de baja correctamente.",
            "id_doc_previo": id_doc_previo,
            "activo": False,
        }

    @staticmethod
    def resolver_y_auditar_descarga(
        session: Session,
        id_obra: int,
        categoria: str,
        id_documento: int,
        usuario: Usuarios,
        ip_origen: str,
    ) -> Path:
        """Resuelve de forma segura la ruta física de un documento de la obra y registra auditoría."""
        ObraContratoService.obtener_obra(session, id_obra)
        cat_norm = categoria.strip().upper()
        ruta_relativa: Optional[str] = None

        if cat_norm == "CONTRATO":
            contrato = session.get(Contratos, id_documento)
            if contrato and contrato.id_obra == id_obra:
                ruta_relativa = contrato.archivo_contrato
        elif cat_norm == "POLIZA":
            pol = session.get(Polizas, id_documento)
            if pol:
                contrato = session.get(Contratos, pol.id_contrato)
                if contrato and contrato.id_obra == id_obra:
                    ruta_relativa = pol.archivo_poliza
        elif cat_norm in {"FACTURA_PDF", "FACTURA", "FACTURA_XML"}:
            fact = session.get(FacturacionEstimacion, id_documento)
            if fact:
                est = session.get(Estimaciones, fact.id_estimacion)
                if est and est.id_obra == id_obra:
                    ruta_relativa = fact.ruta_xml if cat_norm == "FACTURA_XML" else fact.ruta_pdf
        elif cat_norm == "PRUEBA_CALIDAD":
            pr = session.get(ControlCalidadPruebas, id_documento)
            if pr:
                conc = session.get(ObraConceptos, pr.id_obra_concepto)
                if conc and conc.id_obra == id_obra:
                    ruta_relativa = pr.url_reporte_laboratorio
        elif cat_norm == "DICTAMEN_APU":
            conc = session.get(ObraConceptos, id_documento)
            if conc and conc.id_obra == id_obra:
                ruta_relativa = conc.dictamen_apu_url
        elif cat_norm == "EVIDENCIA":
            ev = session.get(EvidenciaAdjunta, id_documento)
            if ev:
                pertenece = False
                if ev.id_nota is not None:
                    nota = session.get(BitacoraNotas, ev.id_nota)
                    pertenece = nota is not None and nota.id_obra == id_obra
                elif ev.id_reporte is not None:
                    rep = session.get(ReporteDiarioSupervision, ev.id_reporte)
                    pertenece = rep is not None and rep.id_obra == id_obra
                if pertenece:
                    ruta_relativa = ev.ruta_archivo
        elif cat_norm == "DOCUMENTO_PREVIO":
            dp = session.get(ObraDocumentosPrevios, id_documento)
            if dp and dp.id_obra == id_obra and dp.activo:
                ruta_relativa = dp.ruta_archivo
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Categoría de documento inválida '{categoria}'. Valores válidos: "
                    "CONTRATO, POLIZA, FACTURA_PDF, FACTURA_XML, PRUEBA_CALIDAD, DICTAMEN_APU, EVIDENCIA, DOCUMENTO_PREVIO."
                ),
            )

        if not ruta_relativa:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="El documento solicitado no existe o no pertenece a la obra especificada.",
            )

        archivo_path = resolver_archivo_local(ruta_relativa)

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=usuario.id_usuario,
            id_obra=id_obra,
            tipo_accion="CONSULTA_DOCUMENTO",
            accion_ejecutada=f"DESCARGA_DOC_{cat_norm}_{id_documento}",
            descripcion=(
                f"Descarga de documento {cat_norm} ID {id_documento} ({archivo_path.name}) "
                f"de obra ID {id_obra}"
            ),
            ip_origen=ip_origen,
        )

        return archivo_path
