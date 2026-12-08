"""Servicio de catálogo maestro, conceptos de obra, importación Excel y precios extraordinarios.

Contexto del módulo:
    Administra la relación 3NF entre `Cat_Partidas`, `Cat_Subpartidas`, `Cat_Conceptos_Maestro`
    y `Obra_Conceptos` (`RF-SUPT-01`, `RF-SUPT-02`, `RF-RES-04`), incluyendo importación
    masiva desde `.xlsx`, cálculo de subtotales por partida, congelamiento post-apertura e
    inyección de conceptos extraordinarios con dictamen APU y firma SAT.

Clases contenidas:
    - `CatalogoConceptosService`: Operaciones CRUD, importación Excel, resumen presupuestal
      e inyección de conceptos extraordinarios.
"""

from collections import OrderedDict
from decimal import Decimal, InvalidOperation
from io import BytesIO
from typing import Dict, List, Optional
from fastapi import HTTPException, status
from sqlmodel import Session, col, or_, select

from app.core.domain_helpers import redondear_2
from app.core.security import (
    revalidar_credenciales_y_firmar_sat,
    validar_formato_y_tamano_archivo,
)
from app.models_base import (
    CatConceptosMaestro,
    CatPartidas,
    CatSubpartidas,
    CatTipoConcepto,
    CatUnidadesMedida,
    Contratos,
    ControlCalidadPruebas,
    EstimacionDetalles,
    ObraConceptos,
    Usuarios,
)
from app.modules.usuarios_accesos.service import AuditoriaService
from . import models
from .obra_service import ObraContratoService


MAPA_UNIDADES_EXCEL: Dict[str, str] = {
    "M²": "M2",
    "M2": "M2",
    "M³": "M3",
    "M3": "M3",
    "ML": "ML",
    "M": "ML",
    "KG": "KG",
    "TON": "TON",
    "PZA": "PZA",
    "PZ": "PZA",
    "PIEZA": "PZA",
    "LOTE": "LOTE",
}


class CatalogoConceptosService:
    """Gestiona el catálogo maestro, conceptos por obra, importación Excel y conceptos extraordinarios APU."""

    @staticmethod
    def _resolver_o_crear_subpartida(
        session: Session, nombre_partida: str, nombre_subpartida: str
    ) -> int:
        p_norm = (nombre_partida or "GENERAL").strip() or "GENERAL"
        s_norm = (nombre_subpartida or "GENERAL").strip() or "GENERAL"

        partida = session.exec(select(CatPartidas).where(CatPartidas.nombre == p_norm)).first()
        if not partida:
            partida = CatPartidas(nombre=p_norm, activo=True)
            session.add(partida)
            session.flush()

        subpartida = session.exec(
            select(CatSubpartidas).where(
                CatSubpartidas.id_partida == partida.id_partida,
                CatSubpartidas.nombre == s_norm,
            )
        ).first()
        if not subpartida:
            subpartida = CatSubpartidas(
                id_partida=partida.id_partida,
                nombre=s_norm,
                activo=True,
            )
            session.add(subpartida)
            session.flush()
        return subpartida.id_subpartida

    @staticmethod
    def _resolver_o_crear_unidad(session: Session, unidad_raw: str) -> CatUnidadesMedida:
        raw_norm = (unidad_raw or "").strip().upper()
        clave_unidad = MAPA_UNIDADES_EXCEL.get(raw_norm, raw_norm)[:20]
        if not clave_unidad:
            clave_unidad = "PZA"

        unidad = session.exec(
            select(CatUnidadesMedida).where(CatUnidadesMedida.clave == clave_unidad)
        ).first()
        if not unidad:
            unidad = CatUnidadesMedida(
                clave=clave_unidad,
                nombre=clave_unidad,
                activo=True,
            )
            session.add(unidad)
            session.flush()
        elif not unidad.activo:
            unidad.activo = True
            session.add(unidad)
            session.flush()
        return unidad

    @staticmethod
    def _upsert_concepto_maestro(
        session: Session,
        id_subpartida: int,
        id_unidad: int,
        clave_concepto: str,
        descripcion: str,
        precio_referencia: Optional[Decimal] = None,
    ) -> CatConceptosMaestro:
        clave_norm = clave_concepto.strip().upper()
        desc_norm = descripcion.strip()
        precio_val = (
            redondear_2(precio_referencia)
            if (precio_referencia is not None and precio_referencia > Decimal("0.00"))
            else None
        )

        maestro = session.exec(
            select(CatConceptosMaestro).where(CatConceptosMaestro.clave_concepto == clave_norm)
        ).first()
        if maestro:
            maestro.id_subpartida = id_subpartida
            maestro.id_unidad = id_unidad
            if desc_norm:
                maestro.descripcion = desc_norm
            if precio_val is not None:
                maestro.precio_referencia = precio_val
            maestro.activo = True
            session.add(maestro)
            session.flush()
            return maestro

        maestro = CatConceptosMaestro(
            id_subpartida=id_subpartida,
            id_unidad=id_unidad,
            clave_concepto=clave_norm,
            descripcion=desc_norm,
            precio_referencia=precio_val,
            activo=True,
        )
        session.add(maestro)
        session.flush()
        return maestro

    @staticmethod
    def enriquecer_concepto_maestro(
        session: Session, m: CatConceptosMaestro
    ) -> models.ConceptoMaestroPublic:
        """Proyecta un concepto del catálogo maestro con sus etiquetas de partida, subpartida y unidad."""
        sub = session.get(CatSubpartidas, m.id_subpartida)
        part = session.get(CatPartidas, sub.id_partida) if sub else None
        uni = session.get(CatUnidadesMedida, m.id_unidad)
        return models.ConceptoMaestroPublic(
            id_concepto_maestro=m.id_concepto_maestro,
            id_subpartida=m.id_subpartida,
            partida=part.nombre if part else "GENERAL",
            subpartida=sub.nombre if sub else "GENERAL",
            id_unidad=m.id_unidad,
            unidad=uni.clave if uni else "",
            clave_concepto=m.clave_concepto,
            descripcion=m.descripcion,
            precio_referencia=m.precio_referencia,
            activo=m.activo,
        )

    @staticmethod
    def listar_catalogo_maestro(
        session: Session,
        q: Optional[str] = None,
        partida: Optional[str] = None,
        skip: int = 0,
        limit: int = 200,
    ) -> List[models.ConceptoMaestroPublic]:
        """Consulta el catálogo maestro general con filtros de búsqueda y partida."""
        stmt = select(CatConceptosMaestro).where(col(CatConceptosMaestro.activo).is_(True))

        if partida and partida.strip():
            patron_partida = f"%{partida.strip()}%"
            stmt = (
                stmt.join(CatSubpartidas)
                .join(CatPartidas)
                .where(col(CatPartidas.nombre).ilike(patron_partida))
            )

        if q and q.strip():
            patron_q = f"%{q.strip()}%"
            stmt = stmt.where(
                or_(
                    col(CatConceptosMaestro.clave_concepto).ilike(patron_q),
                    col(CatConceptosMaestro.descripcion).ilike(patron_q),
                )
            )

        limit_seguro = min(max(1, limit), 1000)
        maestros = list(
            session.exec(
                stmt.order_by(col(CatConceptosMaestro.id_concepto_maestro).asc())
                .offset(max(0, skip))
                .limit(limit_seguro)
            ).all()
        )
        return [CatalogoConceptosService.enriquecer_concepto_maestro(session, m) for m in maestros]

    @staticmethod
    def crear_concepto_maestro(
        session: Session, concepto_in: models.ConceptoMaestroCreate
    ) -> models.ConceptoMaestroPublic:
        """Crea un concepto nuevo en el Catálogo Maestro General."""
        clave_norm = concepto_in.clave_concepto.strip().upper()
        existente = session.exec(
            select(CatConceptosMaestro).where(CatConceptosMaestro.clave_concepto == clave_norm)
        ).first()
        if existente:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"La clave '{clave_norm}' ya existe en el Catálogo Maestro General.",
            )

        unidad = session.get(CatUnidadesMedida, concepto_in.id_unidad)
        if not unidad or not unidad.activo:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Unidad de medida ID {concepto_in.id_unidad} no válida o inactiva.",
            )

        id_sub = CatalogoConceptosService._resolver_o_crear_subpartida(
            session, concepto_in.partida, concepto_in.subpartida
        )
        nuevo = CatConceptosMaestro(
            id_subpartida=id_sub,
            id_unidad=concepto_in.id_unidad,
            clave_concepto=clave_norm,
            descripcion=concepto_in.descripcion.strip(),
            precio_referencia=(
                redondear_2(concepto_in.precio_referencia)
                if concepto_in.precio_referencia is not None
                else None
            ),
            activo=True,
        )
        session.add(nuevo)
        session.commit()
        session.refresh(nuevo)
        return CatalogoConceptosService.enriquecer_concepto_maestro(session, nuevo)

    @staticmethod
    def importar_catalogo_maestro_desde_excel(
        session: Session,
        contenido_archivo: bytes,
        nombre_archivo: str,
        nombre_hoja: Optional[str] = None,
    ) -> List[models.ConceptoMaestroPublic]:
        """Importa un tabulador Excel (.xlsx) al Catálogo Maestro General haciendo upsert por clave."""
        validar_formato_y_tamano_archivo(
            nombre_o_ruta=nombre_archivo,
            extensiones_validas=(".xlsx",),
            tamano_bytes=len(contenido_archivo),
            max_mb=25,
        )

        import openpyxl

        try:
            wb = openpyxl.load_workbook(BytesIO(contenido_archivo), data_only=True)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"No se pudo leer el archivo Excel (.xlsx): {exc}",
            )

        if nombre_hoja:
            if nombre_hoja not in wb.sheetnames:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"La hoja '{nombre_hoja}' no existe en el libro. Hojas disponibles: {wb.sheetnames}",
                )
            ws = wb[nombre_hoja]
        else:
            ws = wb.active
            if ws is None:
                raise HTTPException(
                    status_code=400, detail="El archivo Excel no contiene hojas activas."
                )

        fila_encabezado = None
        indices: Dict[str, int] = {}
        for row_idx in range(1, min(30, ws.max_row + 1)):
            celdas = [
                str(ws.cell(row_idx, c).value or "").strip().lower()
                for c in range(1, ws.max_column + 1)
            ]
            if "clave" in celdas and "unidad" in celdas and any("descrip" in c for c in celdas):
                fila_encabezado = row_idx
                for col_idx, texto in enumerate(celdas, start=1):
                    if texto == "partida":
                        indices["partida"] = col_idx
                    elif texto == "subpartida":
                        indices["subpartida"] = col_idx
                    elif texto == "clave":
                        indices["clave"] = col_idx
                    elif "descrip" in texto:
                        indices["descripcion"] = col_idx
                    elif texto == "unidad":
                        indices["unidad"] = col_idx
                    elif (
                        "costo directo unitario" in texto
                        or "precio unitario" in texto
                        or "precio referencia" in texto
                        or "precio de referencia" in texto
                        or "costo unitario" in texto
                        or texto == "p.u."
                    ) and "letra" not in texto:
                        indices["precio_referencia"] = col_idx
                break

        requeridas = {"clave", "descripcion", "unidad"}
        if fila_encabezado is None or not requeridas.issubset(indices.keys()):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Formato de Excel no reconocido para el Catálogo Maestro. La hoja debe contener "
                    "al menos las columnas: Clave, Descripción y Unidad (opcionales: Partida, Subpartida, Precio)."
                ),
            )

        procesados: "OrderedDict[int, CatConceptosMaestro]" = OrderedDict()
        for row_idx in range(fila_encabezado + 1, ws.max_row + 1):
            clave_val = ws.cell(row_idx, indices["clave"]).value
            if clave_val is None or not str(clave_val).strip():
                if procesados:
                    break
                continue

            partida_val = (
                str(ws.cell(row_idx, indices["partida"]).value or "GENERAL").strip()
                if "partida" in indices
                else "GENERAL"
            )
            subpartida_val = (
                str(ws.cell(row_idx, indices["subpartida"]).value or "GENERAL").strip()
                if "subpartida" in indices
                else "GENERAL"
            )
            desc_val = str(ws.cell(row_idx, indices["descripcion"]).value or "").strip()
            if not desc_val:
                continue

            unidad_raw = str(ws.cell(row_idx, indices["unidad"]).value or "").strip()
            unidad_obj = CatalogoConceptosService._resolver_o_crear_unidad(session, unidad_raw)

            precio_ref: Optional[Decimal] = None
            if "precio_referencia" in indices:
                raw_precio = ws.cell(row_idx, indices["precio_referencia"]).value
                if raw_precio is not None and str(raw_precio).strip() != "":
                    try:
                        precio_dec = redondear_2(Decimal(str(raw_precio)))
                        if precio_dec > Decimal("0.00"):
                            precio_ref = precio_dec
                    except (InvalidOperation, TypeError):
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Fila {row_idx}: Precio de referencia inválido para clave '{clave_val}'.",
                        )

            id_sub = CatalogoConceptosService._resolver_o_crear_subpartida(
                session, partida_val, subpartida_val
            )
            maestro = CatalogoConceptosService._upsert_concepto_maestro(
                session=session,
                id_subpartida=id_sub,
                id_unidad=unidad_obj.id_unidad,
                clave_concepto=str(clave_val),
                descripcion=desc_val,
                precio_referencia=precio_ref,
            )
            procesados[maestro.id_concepto_maestro] = maestro

        if not procesados:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No se encontraron renglones de conceptos válidos en la hoja seleccionada.",
            )

        session.commit()
        resultado: List[models.ConceptoMaestroPublic] = []
        for m in procesados.values():
            session.refresh(m)
            resultado.append(CatalogoConceptosService.enriquecer_concepto_maestro(session, m))
        return resultado

    @staticmethod
    def enriquecer_concepto(session: Session, c: ObraConceptos) -> models.ConceptoCatalogoPublic:
        """Proyecta un concepto de obra enriquecido con datos del catálogo maestro."""
        maestro = session.get(CatConceptosMaestro, c.id_concepto_maestro)
        sub = session.get(CatSubpartidas, maestro.id_subpartida) if maestro else None
        part = session.get(CatPartidas, sub.id_partida) if sub else None
        tipo_c = session.get(CatTipoConcepto, c.id_tipo_concepto)
        return models.ConceptoCatalogoPublic(
            id_obra_concepto=c.id_obra_concepto,
            id_concepto_maestro=c.id_concepto_maestro,
            id_obra=c.id_obra,
            id_tipo_concepto=c.id_tipo_concepto,
            clave_tipo_concepto=tipo_c.clave if tipo_c else None,
            id_unidad=maestro.id_unidad if maestro else 0,
            id_subpartida=maestro.id_subpartida if maestro else 0,
            partida=part.nombre if part else "GENERAL",
            subpartida=sub.nombre if sub else "GENERAL",
            clave_concepto=maestro.clave_concepto if maestro else "",
            descripcion=maestro.descripcion if maestro else "",
            precio_referencia=maestro.precio_referencia if maestro else None,
            cantidad_presupuestada=c.cantidad_presupuestada,
            cantidad_adicional_autorizada=c.cantidad_adicional_autorizada,
            precio_unitario=c.precio_unitario,
            fecha_inicio_programada=c.fecha_inicio_programada,
            fecha_fin_programada=c.fecha_fin_programada,
            dictamen_apu_url=c.dictamen_apu_url,
            autorizado_por_residente=c.autorizado_por_residente,
        )

    @staticmethod
    def cargar_conceptos_ordinarios(
        session: Session,
        conceptos_in: List[models.ConceptoCatalogoCreate],
        id_obra_path: Optional[int] = None,
    ) -> List[models.ConceptoCatalogoPublic]:
        """Carga en lote conceptos ordinarios de una obra validando línea base y tope presupuestal."""
        if not conceptos_in:
            raise HTTPException(
                status_code=400, detail="Debe enviar al menos un concepto para cargar."
            )

        id_obra = id_obra_path if id_obra_path is not None else conceptos_in[0].id_obra
        if id_obra is None:
            raise HTTPException(
                status_code=400, detail="Debe especificar el id_obra de los conceptos."
            )

        obra = ObraContratoService.obtener_obra(session, id_obra)

        if ObraContratoService.linea_base_congelada(session, id_obra):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "RN-SUPT-01.3: Línea base congelada. No se pueden agregar conceptos ordinarios "
                    "una vez firmada la apertura o iniciadas las estimaciones."
                ),
            )

        contrato = session.exec(select(Contratos).where(Contratos.id_obra == id_obra)).first()
        tope_financiero = (
            min(obra.presupuesto_total, contrato.monto_contrato)
            if contrato
            else obra.presupuesto_total
        )

        existentes = list(
            session.exec(
                select(ObraConceptos).where(ObraConceptos.id_obra == id_obra)
            ).all()
        )
        importe_actual = sum(
            (c.cantidad_presupuestada * c.precio_unitario for c in existentes),
            Decimal("0.00"),
        )
        ids_maestro_existentes: set[int] = {c.id_concepto_maestro for c in existentes}
        claves_existentes: set[str] = set()
        for c in existentes:
            maestro_ex = session.get(CatConceptosMaestro, c.id_concepto_maestro)
            if maestro_ex:
                claves_existentes.add(maestro_ex.clave_concepto.upper())

        importe_nuevo = Decimal("0.00")
        ids_maestro_lote: set[int] = set()
        claves_lote: set[str] = set()
        for item in conceptos_in:
            if item.id_obra is not None and item.id_obra != id_obra:
                raise HTTPException(
                    status_code=400,
                    detail="Todos los conceptos del lote deben pertenecer a la misma obra.",
                )

            if item.id_concepto_maestro is not None:
                maestro_ref = session.get(CatConceptosMaestro, item.id_concepto_maestro)
                if not maestro_ref or not maestro_ref.activo:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=f"Concepto maestro ID {item.id_concepto_maestro} no encontrado o inactivo.",
                    )
                clave_ref = maestro_ref.clave_concepto.upper()
                if (
                    maestro_ref.id_concepto_maestro in ids_maestro_existentes
                    or maestro_ref.id_concepto_maestro in ids_maestro_lote
                    or clave_ref in claves_existentes
                    or clave_ref in claves_lote
                ):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"RN-SUPT-01.2: El concepto maestro '{clave_ref}' ya existe en esta obra.",
                    )
                ids_maestro_lote.add(maestro_ref.id_concepto_maestro)
                claves_lote.add(clave_ref)
            else:
                if not item.clave_concepto or not item.clave_concepto.strip():
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Debe proporcionar 'id_concepto_maestro' o 'clave_concepto' para cada renglón.",
                    )
                if not item.descripcion or not item.descripcion.strip():
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Debe proporcionar 'descripcion' para la clave '{item.clave_concepto}'.",
                    )
                if item.id_unidad is None:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Debe proporcionar 'id_unidad' para la clave '{item.clave_concepto}'.",
                    )
                clave_norm = item.clave_concepto.strip().upper()
                if clave_norm in claves_existentes or clave_norm in claves_lote:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"RN-SUPT-01.2: La clave de concepto '{clave_norm}' ya existe en esta obra.",
                    )
                claves_lote.add(clave_norm)
                unidad = session.get(CatUnidadesMedida, item.id_unidad)
                if not unidad or not unidad.activo:
                    raise HTTPException(
                        status_code=404, detail=f"Unidad de medida ID {item.id_unidad} no válida."
                    )

            importe_nuevo += item.cantidad_presupuestada * item.precio_unitario

        if (importe_actual + importe_nuevo) > tope_financiero:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"RN-SUPT-01.1: La sumatoria del catálogo (${importe_actual + importe_nuevo:,.2f}) "
                    f"excede el tope contractual/presupuestal (${tope_financiero:,.2f})."
                ),
            )

        tipo_ord = session.exec(
            select(CatTipoConcepto).where(CatTipoConcepto.clave == "ORDINARIO")
        ).first()

        creados: List[ObraConceptos] = []
        for item in conceptos_in:
            if item.id_concepto_maestro is not None:
                id_maestro_final = item.id_concepto_maestro
            else:
                assert item.clave_concepto is not None
                assert item.descripcion is not None
                assert item.id_unidad is not None
                id_sub = CatalogoConceptosService._resolver_o_crear_subpartida(
                    session, item.partida, item.subpartida
                )
                maestro = CatalogoConceptosService._upsert_concepto_maestro(
                    session=session,
                    id_subpartida=id_sub,
                    id_unidad=item.id_unidad,
                    clave_concepto=item.clave_concepto,
                    descripcion=item.descripcion,
                    precio_referencia=item.precio_unitario,
                )
                id_maestro_final = maestro.id_concepto_maestro

            nuevo = ObraConceptos(
                id_obra=id_obra,
                id_concepto_maestro=id_maestro_final,
                id_tipo_concepto=tipo_ord.id_tipo_concepto if tipo_ord else 1,
                cantidad_presupuestada=item.cantidad_presupuestada,
                cantidad_adicional_autorizada=Decimal("0.00"),
                precio_unitario=item.precio_unitario,
                fecha_inicio_programada=item.fecha_inicio_programada,
                fecha_fin_programada=item.fecha_fin_programada,
                dictamen_apu_url=None,
                autorizado_por_residente=True,
            )
            session.add(nuevo)
            creados.append(nuevo)

        session.commit()
        for c in creados:
            session.refresh(c)
        return [CatalogoConceptosService.enriquecer_concepto(session, c) for c in creados]

    @staticmethod
    def importar_desde_excel(
        session: Session,
        id_obra: int,
        contenido_archivo: bytes,
        nombre_archivo: str,
        nombre_hoja: Optional[str] = None,
    ) -> models.ImportacionExcelObraPublic:
        """Importa el catálogo presupuestal de una obra desde un archivo Excel (.xlsx)."""
        validar_formato_y_tamano_archivo(
            nombre_o_ruta=nombre_archivo,
            extensiones_validas=(".xlsx",),
            tamano_bytes=len(contenido_archivo),
            max_mb=25,
        )

        import openpyxl

        try:
            wb = openpyxl.load_workbook(BytesIO(contenido_archivo), data_only=True)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"No se pudo leer el archivo Excel (.xlsx): {exc}",
            )

        if nombre_hoja:
            if nombre_hoja not in wb.sheetnames:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"La hoja '{nombre_hoja}' no existe en el libro. Hojas disponibles: {wb.sheetnames}",
                )
            ws = wb[nombre_hoja]
        else:
            ws = wb.active
            if ws is None:
                raise HTTPException(
                    status_code=400, detail="El archivo Excel no contiene hojas activas."
                )

        fila_encabezado = None
        indices: Dict[str, int] = {}
        for row_idx in range(1, min(30, ws.max_row + 1)):
            celdas = [
                str(ws.cell(row_idx, c).value or "").strip().lower()
                for c in range(1, ws.max_column + 1)
            ]
            if "clave" in celdas and "cantidad" in celdas and "unidad" in celdas:
                fila_encabezado = row_idx
                for col_idx, texto in enumerate(celdas, start=1):
                    if texto == "partida":
                        indices["partida"] = col_idx
                    elif texto == "subpartida":
                        indices["subpartida"] = col_idx
                    elif texto == "clave":
                        indices["clave"] = col_idx
                    elif "descrip" in texto:
                        indices["descripcion"] = col_idx
                    elif texto == "unidad":
                        indices["unidad"] = col_idx
                    elif texto == "cantidad":
                        indices["cantidad"] = col_idx
                    elif (
                        "costo directo unitario" in texto or "precio unitario" in texto
                    ) and "letra" not in texto:
                        indices["precio_unitario"] = col_idx
                break

        requeridas = {"clave", "descripcion", "unidad", "cantidad", "precio_unitario"}
        if fila_encabezado is None or not requeridas.issubset(indices.keys()):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Formato de Excel no reconocido. La hoja debe contener encabezados con: "
                    "Partida, Subpartida, Clave, Descripción resumida, Unidad, Cantidad y Costo directo unitario."
                ),
            )

        conceptos_parseados: List[models.ConceptoCatalogoCreate] = []
        for row_idx in range(fila_encabezado + 1, ws.max_row + 1):
            clave_val = ws.cell(row_idx, indices["clave"]).value
            if clave_val is None or not str(clave_val).strip():
                if conceptos_parseados:
                    break
                continue

            partida_val = (
                str(ws.cell(row_idx, indices["partida"]).value or "GENERAL").strip()
                if "partida" in indices
                else "GENERAL"
            )
            subpartida_val = (
                str(ws.cell(row_idx, indices["subpartida"]).value or "GENERAL").strip()
                if "subpartida" in indices
                else "GENERAL"
            )
            desc_val = str(ws.cell(row_idx, indices["descripcion"]).value or "").strip()
            unidad_raw = str(ws.cell(row_idx, indices["unidad"]).value or "").strip()
            unidad_obj = CatalogoConceptosService._resolver_o_crear_unidad(session, unidad_raw)

            try:
                cant_dec = Decimal(str(ws.cell(row_idx, indices["cantidad"]).value))
                pu_dec = redondear_2(
                    Decimal(str(ws.cell(row_idx, indices["precio_unitario"]).value))
                )
            except (InvalidOperation, TypeError):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Fila {row_idx}: Cantidad o Costo directo unitario inválido para clave '{clave_val}'.",
                )

            conceptos_parseados.append(
                models.ConceptoCatalogoCreate(
                    id_obra=id_obra,
                    id_unidad=unidad_obj.id_unidad,
                    partida=partida_val,
                    subpartida=subpartida_val,
                    clave_concepto=str(clave_val).strip().upper(),
                    descripcion=desc_val,
                    cantidad_presupuestada=cant_dec,
                    precio_unitario=pu_dec,
                )
            )

        if not conceptos_parseados:
            raise HTTPException(
                status_code=400,
                detail="No se encontraron renglones de conceptos válidos en la hoja seleccionada.",
            )

        claves_excel = {
            c.clave_concepto.strip().upper()
            for c in conceptos_parseados
            if c.clave_concepto
        }
        claves_existentes_maestro = (
            {
                m.clave_concepto.upper()
                for m in session.exec(
                    select(CatConceptosMaestro).where(
                        col(CatConceptosMaestro.clave_concepto).in_(claves_excel)
                    )
                ).all()
            }
            if claves_excel
            else set()
        )
        reutilizados_maestro = sum(1 for cl in claves_excel if cl in claves_existentes_maestro)
        nuevos_en_maestro = len(claves_excel) - reutilizados_maestro

        creados = CatalogoConceptosService.cargar_conceptos_ordinarios(
            session, conceptos_parseados, id_obra_path=id_obra
        )
        return models.ImportacionExcelObraPublic(
            reutilizados_maestro=reutilizados_maestro,
            nuevos_en_maestro=nuevos_en_maestro,
            vinculados_a_obra=len(creados),
            conceptos=creados,
        )

    @staticmethod
    def obtener_resumen_por_partidas(
        session: Session, id_obra: int
    ) -> models.ResumenPresupuestoObraPublic:
        """Genera el desglose jerárquico del presupuesto agrupado por partida y subpartida."""
        obra = ObraContratoService.obtener_obra(session, id_obra)
        conceptos = list(
            session.exec(
                select(ObraConceptos)
                .where(ObraConceptos.id_obra == id_obra)
                .order_by(col(ObraConceptos.id_obra_concepto).asc())
            ).all()
        )

        agrupado: "OrderedDict[str, OrderedDict[str, List[Decimal]]]" = OrderedDict()
        total_calc = Decimal("0.00")

        for c in conceptos:
            maestro = session.get(CatConceptosMaestro, c.id_concepto_maestro)
            sub = session.get(CatSubpartidas, maestro.id_subpartida) if maestro else None
            part = session.get(CatPartidas, sub.id_partida) if sub else None
            nombre_part = part.nombre if part else "GENERAL"
            nombre_sub = sub.nombre if sub else "GENERAL"
            importe = redondear_2(c.cantidad_presupuestada * c.precio_unitario)
            total_calc += importe
            if nombre_part not in agrupado:
                agrupado[nombre_part] = OrderedDict()
            if nombre_sub not in agrupado[nombre_part]:
                agrupado[nombre_part][nombre_sub] = []
            agrupado[nombre_part][nombre_sub].append(importe)

        partidas_resumen: List[models.SubtotalPartidaPublic] = []
        for nombre_partida, sub_dict in agrupado.items():
            sub_items: List[models.SubtotalSubpartidaPublic] = []
            subtotal_partida = Decimal("0.00")
            count_partida = 0
            for nombre_sub, importes in sub_dict.items():
                sub_total = sum(importes, Decimal("0.00"))
                subtotal_partida += sub_total
                count_partida += len(importes)
                sub_items.append(
                    models.SubtotalSubpartidaPublic(
                        subpartida=nombre_sub,
                        cantidad_conceptos=len(importes),
                        importe_subtotal=redondear_2(sub_total),
                    )
                )
            partidas_resumen.append(
                models.SubtotalPartidaPublic(
                    partida=nombre_partida,
                    cantidad_conceptos=count_partida,
                    importe_subtotal=redondear_2(subtotal_partida),
                    subpartidas=sub_items,
                )
            )

        contrato = session.exec(select(Contratos).where(Contratos.id_obra == id_obra)).first()
        tope = (
            min(obra.presupuesto_total, contrato.monto_contrato)
            if contrato
            else obra.presupuesto_total
        )

        return models.ResumenPresupuestoObraPublic(
            id_obra=obra.id_obra,
            nombre_obra=obra.nombre_obra,
            total_conceptos=len(conceptos),
            total_presupuesto_calculado=redondear_2(total_calc),
            presupuesto_tope_obra=tope,
            saldo_disponible_catalogo=max(Decimal("0.00"), redondear_2(tope - total_calc)),
            partidas=partidas_resumen,
        )

    @staticmethod
    def editar_concepto_ordinario(
        session: Session, id_obra_concepto: int, concepto_in: models.ConceptoCatalogoUpdate
    ) -> models.ConceptoCatalogoPublic:
        """Edita un concepto ordinario mientras la línea base contractual no esté congelada."""
        concepto = session.get(ObraConceptos, id_obra_concepto)
        if not concepto:
            raise HTTPException(status_code=404, detail="Concepto no encontrado.")

        if ObraContratoService.linea_base_congelada(session, concepto.id_obra):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="RN-SUPT-01.3: Los precios unitarios y volúmenes originales están bloqueados e inmutables.",
            )

        maestro = session.get(CatConceptosMaestro, concepto.id_concepto_maestro)
        if not maestro:
            raise HTTPException(status_code=404, detail="Concepto maestro asociado no encontrado.")

        datos = concepto_in.model_dump(exclude_unset=True)
        nueva_part = datos.pop("partida", None)
        nueva_sub = datos.pop("subpartida", None)
        if nueva_part is not None or nueva_sub is not None:
            sub_actual = session.get(CatSubpartidas, maestro.id_subpartida)
            part_actual = (
                session.get(CatPartidas, sub_actual.id_partida) if sub_actual else None
            )
            p_final = nueva_part or (part_actual.nombre if part_actual else "GENERAL")
            s_final = nueva_sub or (sub_actual.nombre if sub_actual else "GENERAL")
            maestro.id_subpartida = CatalogoConceptosService._resolver_o_crear_subpartida(
                session, p_final, s_final
            )

        if "id_unidad" in datos:
            maestro.id_unidad = datos.pop("id_unidad")
        if "clave_concepto" in datos:
            clave_norm = str(datos.pop("clave_concepto")).strip().upper()
            if clave_norm != maestro.clave_concepto:
                duplicada = session.exec(
                    select(CatConceptosMaestro).where(
                        CatConceptosMaestro.clave_concepto == clave_norm
                    )
                ).first()
                if duplicada:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"La clave '{clave_norm}' ya existe en el catálogo maestro.",
                    )
                maestro.clave_concepto = clave_norm
        if "descripcion" in datos:
            maestro.descripcion = str(datos.pop("descripcion")).strip()

        for campo, valor in datos.items():
            setattr(concepto, campo, valor)

        obra = ObraContratoService.obtener_obra(session, concepto.id_obra)
        contrato = session.exec(
            select(Contratos).where(Contratos.id_obra == concepto.id_obra)
        ).first()
        tope = (
            min(obra.presupuesto_total, contrato.monto_contrato)
            if contrato
            else obra.presupuesto_total
        )

        todos = list(
            session.exec(
                select(ObraConceptos).where(ObraConceptos.id_obra == concepto.id_obra)
            ).all()
        )
        suma_total = sum(
            (
                (concepto.cantidad_presupuestada * concepto.precio_unitario)
                if c.id_obra_concepto == id_obra_concepto
                else (c.cantidad_presupuestada * c.precio_unitario)
                for c in todos
            ),
            Decimal("0.00"),
        )
        if suma_total > tope:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"RN-SUPT-01.1: La modificación rebasa el tope presupuestal (${tope:,.2f}).",
            )

        session.add(maestro)
        session.add(concepto)
        session.commit()
        session.refresh(concepto)
        return CatalogoConceptosService.enriquecer_concepto(session, concepto)

    @staticmethod
    def eliminar_concepto_ordinario(
        session: Session,
        id_obra_concepto: int,
        usuario: Usuarios,
        ip_origen: str,
    ) -> dict:
        """Elimina un concepto ordinario de Obra_Conceptos antes de apertura y sin dependencias (RN-SUPT-01.6)."""
        concepto = session.get(ObraConceptos, id_obra_concepto)
        if not concepto:
            raise HTTPException(status_code=404, detail="Concepto no encontrado.")

        if ObraContratoService.linea_base_congelada(session, concepto.id_obra):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "RN-SUPT-01.6: Línea base congelada tras la Nota #1 de Apertura. "
                    "No se pueden eliminar conceptos del catálogo de la obra."
                ),
            )

        tipo_c = session.get(CatTipoConcepto, concepto.id_tipo_concepto)
        if (tipo_c and tipo_c.clave.upper() == "EXTRAORDINARIO") or concepto.dictamen_apu_url:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="RN-SUPT-01.6: No se pueden eliminar conceptos extraordinarios autorizados con dictamen APU.",
            )

        tiene_estimacion = session.exec(
            select(EstimacionDetalles).where(
                EstimacionDetalles.id_obra_concepto == id_obra_concepto
            )
        ).first()
        tiene_prueba = session.exec(
            select(ControlCalidadPruebas).where(
                ControlCalidadPruebas.id_obra_concepto == id_obra_concepto
            )
        ).first()
        if tiene_estimacion or tiene_prueba:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "RN-SUPT-01.6: No se puede eliminar el concepto porque ya cuenta con "
                    "estimaciones o pruebas de laboratorio asociadas."
                ),
            )

        maestro = session.get(CatConceptosMaestro, concepto.id_concepto_maestro)
        clave_concepto = maestro.clave_concepto if maestro else str(id_obra_concepto)
        id_obra = concepto.id_obra

        session.delete(concepto)
        session.commit()

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=usuario.id_usuario,
            id_obra=id_obra,
            tipo_accion="CATALOGO",
            accion_ejecutada="ELIMINACION_CONCEPTO_OBRA",
            descripcion=f"Eliminación del concepto ordinario {clave_concepto} (ID {id_obra_concepto}) del catálogo de obra",
            ip_origen=ip_origen,
        )

        return {
            "detalle": f"Concepto '{clave_concepto}' eliminado correctamente del catálogo de la obra.",
            "id_obra_concepto": id_obra_concepto,
            "id_obra": id_obra,
            "clave_concepto": clave_concepto,
        }

    @staticmethod
    def crear_concepto_extraordinario(
        session: Session,
        inyeccion_in: models.ConceptoExtraordinarioInyeccion,
        residente: Usuarios,
        ip_origen: str,
    ) -> models.ConceptoCatalogoPublic:
        """Inyecta un concepto extraordinario respaldado por dictamen APU PDF y firma SAT del Residente."""
        obra = ObraContratoService.obtener_obra(session, inyeccion_in.id_obra)
        validar_formato_y_tamano_archivo(inyeccion_in.dictamen_apu_url, (".pdf",))

        revalidar_credenciales_y_firmar_sat(
            correo_confirmacion=inyeccion_in.correo_confirmacion,
            password_confirmacion=inyeccion_in.password_confirmacion,
            usuario=residente,
            entidad="CONCEPTO_EXTRAORDINARIO",
            id_referencia=obra.id_obra,
            cadena_original=(
                f"APU-EXTRAORDINARIO:OBRA:{obra.id_obra}-"
                f"CLAVE:{inyeccion_in.clave_concepto.strip().upper()}"
            ),
        )

        clave_norm = inyeccion_in.clave_concepto.strip().upper()
        duplicado = session.exec(
            select(ObraConceptos)
            .join(CatConceptosMaestro)
            .where(
                ObraConceptos.id_obra == obra.id_obra,
                CatConceptosMaestro.clave_concepto == clave_norm,
            )
        ).first()
        if duplicado:
            raise HTTPException(
                status_code=400,
                detail=f"RN-SUPT-01.2: La clave '{clave_norm}' ya existe en el catálogo de esta obra.",
            )

        tipo_ext = session.exec(
            select(CatTipoConcepto).where(CatTipoConcepto.clave == "EXTRAORDINARIO")
        ).first()

        id_sub_ext = CatalogoConceptosService._resolver_o_crear_subpartida(
            session, inyeccion_in.partida, inyeccion_in.subpartida
        )
        maestro_ext = CatalogoConceptosService._upsert_concepto_maestro(
            session=session,
            id_subpartida=id_sub_ext,
            id_unidad=inyeccion_in.id_unidad,
            clave_concepto=clave_norm,
            descripcion=inyeccion_in.descripcion,
            precio_referencia=inyeccion_in.precio_unitario,
        )
        nuevo_ext = ObraConceptos(
            id_obra=obra.id_obra,
            id_concepto_maestro=maestro_ext.id_concepto_maestro,
            id_tipo_concepto=tipo_ext.id_tipo_concepto if tipo_ext else 2,
            cantidad_presupuestada=inyeccion_in.cantidad_presupuestada,
            cantidad_adicional_autorizada=Decimal("0.00"),
            precio_unitario=inyeccion_in.precio_unitario,
            fecha_inicio_programada=inyeccion_in.fecha_inicio_programada,
            fecha_fin_programada=inyeccion_in.fecha_fin_programada,
            dictamen_apu_url=inyeccion_in.dictamen_apu_url,
            autorizado_por_residente=False,
        )
        session.add(nuevo_ext)
        session.commit()
        session.refresh(nuevo_ext)

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=residente.id_usuario,
            id_obra=obra.id_obra,
            tipo_accion="AUTORIZACION",
            accion_ejecutada="INYECCION_CONCEPTO_EXTRAORDINARIO_APU",
            descripcion=f"Concepto extraordinario {clave_norm} autorizado con APU",
            ip_origen=ip_origen,
        )
        return CatalogoConceptosService.enriquecer_concepto(session, nuevo_ext)

    @staticmethod
    def inyectar_concepto_extraordinario(
        session: Session,
        inyeccion_in: models.ConceptoExtraordinarioInyeccion,
        residente: Usuarios,
        ip_origen: str,
    ) -> models.ConceptoCatalogoPublic:
        """Alias compatible hacia atrás de crear_concepto_extraordinario."""
        return CatalogoConceptosService.crear_concepto_extraordinario(
            session, inyeccion_in, residente, ip_origen
        )
