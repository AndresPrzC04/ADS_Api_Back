from collections import OrderedDict
from datetime import date, datetime, time, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple
from fastapi import HTTPException, status
from sqlmodel import Session, col, func, or_, select
from app.core.security import (
    revalidar_credenciales_y_firmar_sat,
    validar_formato_y_tamano_archivo,
)
from app.core.storage import resolver_archivo_local
from app.models_base import (
    AvancesFisicos,
    BitacoraNotas,
    CatConceptosMaestro,
    CatEstatus,
    CatPartidas,
    CatSubpartidas,
    CatTipoConcepto,
    CatTipoDocumentoPrevio,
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
    EvidenciaAdjunta,
    FacturacionEstimacion,
    ObraConceptos,
    ObraDocumentosPrevios,
    Obras,
    ObrasAsignaciones,
    Polizas,
    ReporteDiarioSupervision,
    RevisionEstimaciones,
    Usuarios,
)
from app.modules.usuarios_accesos.service import AsignacionObraService, AuditoriaService
from . import models


def _redondear_2(valor: Decimal) -> Decimal:
    return valor.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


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


# ==========================================
# 1. SERVICIO: EMPRESAS CONTRATISTAS (3NF)
# ==========================================
class ContratistaService:
    @staticmethod
    def crear(session: Session, contratista_in: models.ContratistaCreate) -> Contratistas:
        rfc_upper = contratista_in.rfc.strip().upper()
        existente = session.exec(
            select(Contratistas).where(Contratistas.rfc == rfc_upper)
        ).first()
        if existente:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Ya existe una empresa contratista registrada con este RFC."
            )
        nuevo = Contratistas(
            rfc=rfc_upper,
            razon_social=contratista_in.razon_social,
            registro_iva=contratista_in.registro_iva,
            registro_cmic=contratista_in.registro_cmic,
            registro_padron=contratista_in.registro_padron,
            activo=True
        )
        session.add(nuevo)
        session.commit()
        session.refresh(nuevo)
        return nuevo

    @staticmethod
    def consultar(session: Session, skip: int = 0, limit: int = 100) -> List[Contratistas]:
        return list(session.exec(select(Contratistas).offset(skip).limit(limit)).all())

    @staticmethod
    def desactivar(session: Session, id_contratista: int) -> Contratistas:
        contratista = session.get(Contratistas, id_contratista)
        if not contratista:
            raise HTTPException(status_code=404, detail="Empresa contratista no encontrada.")
        contratista.activo = False
        session.add(contratista)
        session.commit()
        session.refresh(contratista)
        return contratista


# ==========================================
# 2. SERVICIO: OBRAS PÚBLICAS, CONTRATOS Y PÓLIZAS (RF-ADM-04)
# ==========================================
class ObraContratoService:
    @staticmethod
    def linea_base_congelada(session: Session, id_obra: int) -> bool:
        tipo_apertura = session.exec(
            select(CatTipoNotaBitacora).where(CatTipoNotaBitacora.clave == "APERTURA")
        ).first()
        if tipo_apertura:
            nota_apertura_firmada = session.exec(
                select(BitacoraNotas).where(
                    BitacoraNotas.id_obra == id_obra,
                    BitacoraNotas.id_tipo_nota == tipo_apertura.id_tipo_nota,
                    col(BitacoraNotas.firmada).is_(True)
                )
            ).first()
            if nota_apertura_firmada:
                return True

        tiene_estimacion = session.exec(
            select(Estimaciones).where(Estimaciones.id_obra == id_obra)
        ).first()
        return tiene_estimacion is not None

    @staticmethod
    def _enriquecer_obra_public(session: Session, obra: Obras) -> models.ObraPublic:
        est = session.get(CatEstatus, obra.id_estatus)
        return models.ObraPublic(
            id_obra=obra.id_obra,
            id_estatus=obra.id_estatus,
            clave_estatus=est.clave if est else None,
            nombre_obra=obra.nombre_obra,
            lugar_obra=obra.lugar_obra,
            presupuesto_total=obra.presupuesto_total,
            fecha_inicio=obra.fecha_inicio,
            fecha_fin=obra.fecha_fin
        )

    @staticmethod
    def crear_obra(
        session: Session, obra_in: models.ObraCreate, admin: Usuarios, ip_origen: str
    ) -> models.ObraPublic:
        if obra_in.fecha_fin < obra_in.fecha_inicio:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="La fecha de término no puede ser anterior a la fecha de inicio."
            )

        est_config = session.exec(
            select(CatEstatus).where(
                CatEstatus.ambito == "OBRA",
                CatEstatus.clave == "EN_CONFIGURACION"
            )
        ).first()
        if not est_config:
            raise HTTPException(status_code=500, detail="Catálogo de estatus EN_CONFIGURACION no inicializado.")

        nueva_obra = Obras(
            id_estatus=est_config.id_estatus,
            nombre_obra=obra_in.nombre_obra,
            lugar_obra=obra_in.lugar_obra,
            presupuesto_total=obra_in.presupuesto_total,
            fecha_inicio=obra_in.fecha_inicio,
            fecha_fin=obra_in.fecha_fin
        )
        session.add(nueva_obra)
        session.commit()
        session.refresh(nueva_obra)

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=admin.id_usuario,
            id_obra=nueva_obra.id_obra,
            tipo_accion="CREACION",
            accion_ejecutada="ALTA_OBRA_PUBLICA",
            descripcion=f"Registro inicial de obra '{nueva_obra.nombre_obra}' en EN_CONFIGURACION",
            ip_origen=ip_origen
        )
        return ObraContratoService._enriquecer_obra_public(session, nueva_obra)

    @staticmethod
    def listar_obras_segun_rol(
        session: Session,
        current_user: Usuarios,
        skip: int = 0,
        limit: int = 100,
        q: Optional[str] = None,
        estatus: Optional[str] = None,
    ) -> List[models.ObraPublic]:
        rol_nombre = current_user.rol.nombre.upper() if current_user.rol else ""
        stmt = select(Obras)

        if rol_nombre not in {"ADMINISTRADOR", "DIRECTIVO"}:
            hoy = date.today()
            stmt = stmt.join(
                ObrasAsignaciones,
                col(ObrasAsignaciones.id_obra) == col(Obras.id_obra),
            ).where(
                ObrasAsignaciones.id_usuario == current_user.id_usuario,
                col(ObrasAsignaciones.fecha_inicio_asignacion) <= hoy,
                or_(
                    col(ObrasAsignaciones.fecha_fin_asignacion).is_(None),
                    col(ObrasAsignaciones.fecha_fin_asignacion) >= hoy,
                ),
            )

        if q and q.strip():
            patron = f"%{q.strip()}%"
            stmt = stmt.outerjoin(
                Contratos,
                col(Contratos.id_obra) == col(Obras.id_obra),
            ).where(
                or_(
                    col(Obras.nombre_obra).ilike(patron),
                    col(Contratos.numero_contrato).ilike(patron),
                )
            )

        if estatus and estatus.strip():
            clave_est = estatus.strip().upper()
            stmt = stmt.join(
                CatEstatus,
                col(CatEstatus.id_estatus) == col(Obras.id_estatus),
            ).where(
                CatEstatus.ambito == "OBRA",
                CatEstatus.clave == clave_est,
            )

        obras = list(
            session.exec(
                stmt.distinct()
                .order_by(col(Obras.id_obra).asc())
                .offset(skip)
                .limit(limit)
            ).all()
        )
        return [ObraContratoService._enriquecer_obra_public(session, o) for o in obras]

    @staticmethod
    def obtener_obra(session: Session, id_obra: int) -> Obras:
        obra = session.get(Obras, id_obra)
        if not obra:
            raise HTTPException(status_code=404, detail="Obra no encontrada.")
        return obra

    @staticmethod
    def actualizar_obra(
        session: Session, id_obra: int, obra_in: models.ObraUpdate, admin: Usuarios, ip_origen: str
    ) -> models.ObraPublic:
        obra = ObraContratoService.obtener_obra(session, id_obra)

        if ObraContratoService.linea_base_congelada(session, id_obra):
            if any([
                obra_in.presupuesto_total is not None,
                obra_in.fecha_inicio is not None,
                obra_in.fecha_fin is not None,
            ]):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        "RN-ADM-04.5: Línea base contractual congelada. La obra ya cuenta con Nota de Apertura "
                        "firmada o estimaciones registradas; no se pueden editar montos ni plazos directamente."
                    )
                )

        datos = obra_in.model_dump(exclude_unset=True)
        for campo, valor in datos.items():
            setattr(obra, campo, valor)

        if obra.fecha_fin < obra.fecha_inicio:
            raise HTTPException(status_code=400, detail="La fecha de término no puede ser menor a la de inicio.")

        session.add(obra)
        session.commit()
        session.refresh(obra)

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=admin.id_usuario,
            id_obra=obra.id_obra,
            tipo_accion="MODIFICACION",
            accion_ejecutada="EDICION_OBRA",
            descripcion=f"Actualización de datos de la obra ID {id_obra}",
            ip_origen=ip_origen
        )
        return ObraContratoService._enriquecer_obra_public(session, obra)

    @staticmethod
    def registrar_contrato(
        session: Session, contrato_in: models.ContratoCreate, admin: Usuarios, ip_origen: str
    ) -> Contratos:
        obra = ObraContratoService.obtener_obra(session, contrato_in.id_obra)
        contratista = session.get(Contratistas, contrato_in.id_contratista)
        if not contratista or not contratista.activo:
            raise HTTPException(status_code=404, detail="Empresa contratista no encontrada o inactiva.")

        if contrato_in.monto_contrato > obra.presupuesto_total:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El monto del contrato no puede superar el presupuesto total autorizado de la obra."
            )

        if contrato_in.monto_anticipo > contrato_in.monto_contrato:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El monto de anticipo no puede superar el monto total del contrato."
            )

        if contrato_in.archivo_contrato:
            validar_formato_y_tamano_archivo(contrato_in.archivo_contrato, (".pdf",))

        existente_obra = session.exec(
            select(Contratos).where(Contratos.id_obra == contrato_in.id_obra)
        ).first()
        if existente_obra:
            raise HTTPException(status_code=400, detail="Esta obra ya tiene un contrato principal registrado.")

        existente_num = session.exec(
            select(Contratos).where(Contratos.numero_contrato == contrato_in.numero_contrato)
        ).first()
        if existente_num:
            raise HTTPException(status_code=400, detail="El número de contrato ya existe en el sistema.")

        est_vigente = session.exec(
            select(CatEstatus).where(CatEstatus.ambito == "CONTRATO", CatEstatus.clave == "VIGENTE")
        ).first()

        nuevo_contrato = Contratos(
            id_obra=contrato_in.id_obra,
            id_contratista=contrato_in.id_contratista,
            id_estatus=est_vigente.id_estatus if est_vigente else 1,
            numero_contrato=contrato_in.numero_contrato,
            fecha_contrato=contrato_in.fecha_contrato,
            numero_adendum=contrato_in.numero_adendum,
            fecha_adendum=contrato_in.fecha_adendum,
            monto_contrato=contrato_in.monto_contrato,
            monto_anticipo=contrato_in.monto_anticipo,
            archivo_contrato=contrato_in.archivo_contrato
        )
        session.add(nuevo_contrato)
        session.commit()
        session.refresh(nuevo_contrato)

        AsignacionObraService.evaluar_activacion_obra(session, contrato_in.id_obra)

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=admin.id_usuario,
            id_obra=contrato_in.id_obra,
            tipo_accion="CREACION",
            accion_ejecutada="REGISTRO_CONTRATO",
            descripcion=f"Alta de contrato {nuevo_contrato.numero_contrato}",
            ip_origen=ip_origen
        )
        return nuevo_contrato

    @staticmethod
    def actualizar_contrato(
        session: Session, id_contrato: int, contrato_in: models.ContratoUpdate, admin: Usuarios
    ) -> Contratos:
        contrato = session.get(Contratos, id_contrato)
        if not contrato:
            raise HTTPException(status_code=404, detail="Contrato no encontrado.")

        if ObraContratoService.linea_base_congelada(session, contrato.id_obra):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="RN-ADM-04.5: No se puede modificar directamente el contrato una vez abierta la bitácora."
            )

        if contrato_in.archivo_contrato:
            validar_formato_y_tamano_archivo(contrato_in.archivo_contrato, (".pdf",))

        obra = ObraContratoService.obtener_obra(session, contrato.id_obra)
        if contrato_in.monto_contrato and contrato_in.monto_contrato > obra.presupuesto_total:
            raise HTTPException(
                status_code=400,
                detail="El monto del contrato no puede exceder el presupuesto total de la obra."
            )

        monto_cont_final = (
            contrato_in.monto_contrato if contrato_in.monto_contrato is not None else contrato.monto_contrato
        )
        monto_ant_final = (
            contrato_in.monto_anticipo if contrato_in.monto_anticipo is not None else contrato.monto_anticipo
        )
        if monto_ant_final > monto_cont_final:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El monto de anticipo no puede superar el monto total del contrato."
            )

        datos = contrato_in.model_dump(exclude_unset=True)
        for campo, valor in datos.items():
            setattr(contrato, campo, valor)

        session.add(contrato)
        session.commit()
        session.refresh(contrato)
        return contrato

    @staticmethod
    def registrar_poliza(
        session: Session, poliza_in: models.PolizaCreate, admin: Usuarios, ip_origen: str
    ) -> Polizas:
        contrato = session.get(Contratos, poliza_in.id_contrato)
        if not contrato:
            raise HTTPException(status_code=404, detail="Contrato no encontrado.")

        tipo_poliza = session.get(CatTipoPoliza, poliza_in.id_tipo_poliza)
        if not tipo_poliza or not tipo_poliza.activo:
            raise HTTPException(status_code=404, detail="Tipo de póliza no válido o inactivo.")

        validar_formato_y_tamano_archivo(poliza_in.archivo_poliza, (".pdf",))

        duplicada = session.exec(
            select(Polizas).where(Polizas.numero_poliza == poliza_in.numero_poliza)
        ).first()
        if duplicada:
            raise HTTPException(status_code=400, detail="El número de póliza ya se encuentra registrado.")

        nueva_poliza = Polizas(
            id_contrato=poliza_in.id_contrato,
            id_tipo_poliza=poliza_in.id_tipo_poliza,
            numero_poliza=poliza_in.numero_poliza,
            fecha_emision=poliza_in.fecha_emision,
            fecha_vencimiento=poliza_in.fecha_vencimiento,
            archivo_poliza=poliza_in.archivo_poliza
        )
        session.add(nueva_poliza)
        session.commit()
        session.refresh(nueva_poliza)

        AsignacionObraService.evaluar_activacion_obra(session, contrato.id_obra)

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=admin.id_usuario,
            id_obra=contrato.id_obra,
            tipo_accion="CREACION",
            accion_ejecutada="REGISTRO_POLIZA",
            descripcion=f"Registro de póliza {nueva_poliza.numero_poliza}",
            ip_origen=ip_origen
        )
        return nueva_poliza

    @staticmethod
    def actualizar_poliza_renovada(
        session: Session, id_poliza: int, poliza_in: models.PolizaUpdate, admin: Usuarios
    ) -> Polizas:
        poliza = session.get(Polizas, id_poliza)
        if not poliza:
            raise HTTPException(status_code=404, detail="Póliza no encontrada.")

        if poliza_in.archivo_poliza:
            validar_formato_y_tamano_archivo(poliza_in.archivo_poliza, (".pdf",))
            poliza.archivo_poliza = poliza_in.archivo_poliza
        if poliza_in.fecha_emision is not None:
            poliza.fecha_emision = poliza_in.fecha_emision
        if poliza_in.fecha_vencimiento:
            poliza.fecha_vencimiento = poliza_in.fecha_vencimiento

        session.add(poliza)
        session.commit()
        session.refresh(poliza)
        return poliza

    @staticmethod
    def registrar_anticipo(
        session: Session,
        id_contrato: int,
        anticipo_in: models.ContratoAnticipoCreate,
        admin: Usuarios,
        ip_origen: str,
    ) -> ContratoAnticipos:
        contrato = session.get(Contratos, id_contrato)
        if not contrato:
            raise HTTPException(status_code=404, detail="Contrato no encontrado.")

        duplicado = session.exec(
            select(ContratoAnticipos).where(
                ContratoAnticipos.id_contrato == id_contrato,
                ContratoAnticipos.ejercicio_fiscal == anticipo_in.ejercicio_fiscal,
            )
        ).first()
        if duplicado:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Ya existe un anticipo registrado para el contrato {contrato.numero_contrato} "
                    f"en el ejercicio fiscal {anticipo_in.ejercicio_fiscal}."
                )
            )

        existentes = list(
            session.exec(
                select(ContratoAnticipos).where(ContratoAnticipos.id_contrato == id_contrato)
            ).all()
        )
        suma_anticipos = _redondear_2(
            sum((a.monto_anticipo for a in existentes), Decimal("0.00"))
            + anticipo_in.monto_anticipo
        )
        if suma_anticipos > contrato.monto_contrato:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"La suma de anticipos por ejercicio (${suma_anticipos:,.2f}) "
                    f"no puede exceder el monto total del contrato (${contrato.monto_contrato:,.2f})."
                )
            )

        nuevo_ant = ContratoAnticipos(
            id_contrato=id_contrato,
            ejercicio_fiscal=anticipo_in.ejercicio_fiscal,
            monto_anticipo=_redondear_2(anticipo_in.monto_anticipo),
            porcentaje_amortizacion_default=anticipo_in.porcentaje_amortizacion_default,
        )
        contrato.monto_anticipo = suma_anticipos
        session.add(nuevo_ant)
        session.add(contrato)
        session.commit()
        session.refresh(nuevo_ant)

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=admin.id_usuario,
            id_obra=contrato.id_obra,
            tipo_accion="CREACION",
            accion_ejecutada=f"REGISTRO_ANTICIPO_{id_contrato}_{anticipo_in.ejercicio_fiscal}",
            descripcion=(
                f"Registro de anticipo ejercicio {anticipo_in.ejercicio_fiscal} "
                f"por ${nuevo_ant.monto_anticipo:,.2f} en contrato {contrato.numero_contrato}"
            ),
            ip_origen=ip_origen,
        )
        return nuevo_ant

    @staticmethod
    def listar_anticipos(session: Session, id_contrato: int) -> List[ContratoAnticipos]:
        contrato = session.get(Contratos, id_contrato)
        if not contrato:
            raise HTTPException(status_code=404, detail="Contrato no encontrado.")
        return list(
            session.exec(
                select(ContratoAnticipos)
                .where(ContratoAnticipos.id_contrato == id_contrato)
                .order_by(col(ContratoAnticipos.ejercicio_fiscal).asc())
            ).all()
        )


# ==========================================
# 3. SERVICIO: CATÁLOGO DE CONCEPTOS POR PARTIDA/SUBPARTIDA, EXCEL Y APU (RF-SUPT-01, RF-RES-04)
# ==========================================
class CatalogoConceptosService:
    @staticmethod
    def _resolver_o_crear_subpartida(session: Session, nombre_partida: str, nombre_subpartida: str) -> int:
        """3NF: Resuelve o crea la partida y subpartida en Cat_Partidas y Cat_Subpartidas."""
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
                CatSubpartidas.nombre == s_norm
            )
        ).first()
        if not subpartida:
            subpartida = CatSubpartidas(
                id_partida=partida.id_partida,
                nombre=s_norm,
                activo=True
            )
            session.add(subpartida)
            session.flush()
        return subpartida.id_subpartida

    @staticmethod
    def _resolver_o_crear_unidad(session: Session, unidad_raw: str) -> CatUnidadesMedida:
        """3NF: Resuelve o crea la unidad de medida en Cat_Unidades_Medida."""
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
        """3NF: Hace upsert por clave_concepto en el Catálogo Maestro General (Cat_Conceptos_Maestro)."""
        clave_norm = clave_concepto.strip().upper()
        desc_norm = descripcion.strip()
        precio_val = (
            _redondear_2(precio_referencia)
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
        clave_norm = concepto_in.clave_concepto.strip().upper()
        existente = session.exec(
            select(CatConceptosMaestro).where(CatConceptosMaestro.clave_concepto == clave_norm)
        ).first()
        if existente:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"La clave '{clave_norm}' ya existe en el Catálogo Maestro General."
            )

        unidad = session.get(CatUnidadesMedida, concepto_in.id_unidad)
        if not unidad or not unidad.activo:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Unidad de medida ID {concepto_in.id_unidad} no válida o inactiva."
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
                _redondear_2(concepto_in.precio_referencia)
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
        """
        Importa el libro/tabulador Excel (.xlsx) directo a Cat_Conceptos_Maestro haciendo upsert por
        clave_concepto y creando automáticamente Cat_Partidas, Cat_Subpartidas y Cat_Unidades_Medida faltantes.
        """
        validar_formato_y_tamano_archivo(
            nombre_o_ruta=nombre_archivo,
            extensiones_validas=(".xlsx",),
            tamano_bytes=len(contenido_archivo),
            max_mb=25
        )

        import openpyxl

        try:
            wb = openpyxl.load_workbook(BytesIO(contenido_archivo), data_only=True)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"No se pudo leer el archivo Excel (.xlsx): {exc}"
            )

        if nombre_hoja:
            if nombre_hoja not in wb.sheetnames:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"La hoja '{nombre_hoja}' no existe en el libro. Hojas disponibles: {wb.sheetnames}"
                )
            ws = wb[nombre_hoja]
        else:
            ws = wb.active
            if ws is None:
                raise HTTPException(status_code=400, detail="El archivo Excel no contiene hojas activas.")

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
                )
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
                if "partida" in indices else "GENERAL"
            )
            subpartida_val = (
                str(ws.cell(row_idx, indices["subpartida"]).value or "GENERAL").strip()
                if "subpartida" in indices else "GENERAL"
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
                        precio_dec = _redondear_2(Decimal(str(raw_precio)))
                        if precio_dec > Decimal("0.00"):
                            precio_ref = precio_dec
                    except (InvalidOperation, TypeError):
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"Fila {row_idx}: Precio de referencia inválido para clave '{clave_val}'."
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
                detail="No se encontraron renglones de conceptos válidos en la hoja seleccionada."
            )

        session.commit()
        resultado: List[models.ConceptoMaestroPublic] = []
        for m in procesados.values():
            session.refresh(m)
            resultado.append(CatalogoConceptosService.enriquecer_concepto_maestro(session, m))
        return resultado

    @staticmethod
    def enriquecer_concepto(session: Session, c: ObraConceptos) -> models.ConceptoCatalogoPublic:
        maestro = session.get(CatConceptosMaestro, c.id_concepto_maestro)
        sub = session.get(CatSubpartidas, maestro.id_subpartida) if maestro else None
        part = session.get(CatPartidas, sub.id_partida) if sub else None
        return models.ConceptoCatalogoPublic(
            id_obra_concepto=c.id_obra_concepto,
            id_concepto_maestro=c.id_concepto_maestro,
            id_obra=c.id_obra,
            id_tipo_concepto=c.id_tipo_concepto,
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
            autorizado_por_residente=c.autorizado_por_residente
        )

    @staticmethod
    def cargar_conceptos_ordinarios(
        session: Session,
        conceptos_in: List[models.ConceptoCatalogoCreate],
        id_obra_path: Optional[int] = None,
    ) -> List[models.ConceptoCatalogoPublic]:
        if not conceptos_in:
            raise HTTPException(status_code=400, detail="Debe enviar al menos un concepto para cargar.")

        id_obra = id_obra_path if id_obra_path is not None else conceptos_in[0].id_obra
        if id_obra is None:
            raise HTTPException(status_code=400, detail="Debe especificar el id_obra de los conceptos.")

        obra = ObraContratoService.obtener_obra(session, id_obra)

        if ObraContratoService.linea_base_congelada(session, id_obra):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "RN-SUPT-01.3: Línea base congelada. No se pueden agregar conceptos ordinarios "
                    "una vez firmada la apertura o iniciadas las estimaciones."
                )
            )

        contrato = session.exec(select(Contratos).where(Contratos.id_obra == id_obra)).first()
        tope_financiero = min(obra.presupuesto_total, contrato.monto_contrato) if contrato else obra.presupuesto_total

        existentes = list(
            session.exec(
                select(ObraConceptos).where(ObraConceptos.id_obra == id_obra)
            ).all()
        )
        importe_actual = sum(
            (c.cantidad_presupuestada * c.precio_unitario for c in existentes),
            Decimal("0.00")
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
                raise HTTPException(status_code=400, detail="Todos los conceptos del lote deben pertenecer a la misma obra.")

            if item.id_concepto_maestro is not None:
                maestro_ref = session.get(CatConceptosMaestro, item.id_concepto_maestro)
                if not maestro_ref or not maestro_ref.activo:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=f"Concepto maestro ID {item.id_concepto_maestro} no encontrado o inactivo."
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
                        detail=f"RN-SUPT-01.2: El concepto maestro '{clave_ref}' ya existe en esta obra."
                    )
                ids_maestro_lote.add(maestro_ref.id_concepto_maestro)
                claves_lote.add(clave_ref)
            else:
                if not item.clave_concepto or not item.clave_concepto.strip():
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Debe proporcionar 'id_concepto_maestro' o 'clave_concepto' para cada renglón."
                    )
                if not item.descripcion or not item.descripcion.strip():
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Debe proporcionar 'descripcion' para la clave '{item.clave_concepto}'."
                    )
                if item.id_unidad is None:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"Debe proporcionar 'id_unidad' para la clave '{item.clave_concepto}'."
                    )
                clave_norm = item.clave_concepto.strip().upper()
                if clave_norm in claves_existentes or clave_norm in claves_lote:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"RN-SUPT-01.2: La clave de concepto '{clave_norm}' ya existe en esta obra."
                    )
                claves_lote.add(clave_norm)
                unidad = session.get(CatUnidadesMedida, item.id_unidad)
                if not unidad or not unidad.activo:
                    raise HTTPException(status_code=404, detail=f"Unidad de medida ID {item.id_unidad} no válida.")

            importe_nuevo += (item.cantidad_presupuestada * item.precio_unitario)

        if (importe_actual + importe_nuevo) > tope_financiero:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"RN-SUPT-01.1: La sumatoria del catálogo (${importe_actual + importe_nuevo:,.2f}) "
                    f"excede el tope contractual/presupuestal (${tope_financiero:,.2f})."
                )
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
                autorizado_por_residente=True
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
        nombre_hoja: Optional[str] = None
    ) -> models.ImportacionExcelObraPublic:
        """
        RN-SUPT-01.4 y RN-SUPT-01.5: Importa el catálogo de conceptos directamente desde un archivo
        Excel (.xlsx) con formato de presupuesto por obra (Partida, Subpartida, Clave, Descripción,
        Unidad, Cantidad, Costo directo unitario).
        """
        validar_formato_y_tamano_archivo(
            nombre_o_ruta=nombre_archivo,
            extensiones_validas=(".xlsx",),
            tamano_bytes=len(contenido_archivo),
            max_mb=25
        )

        import openpyxl

        try:
            wb = openpyxl.load_workbook(BytesIO(contenido_archivo), data_only=True)
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"No se pudo leer el archivo Excel (.xlsx): {exc}"
            )

        if nombre_hoja:
            if nombre_hoja not in wb.sheetnames:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"La hoja '{nombre_hoja}' no existe en el libro. Hojas disponibles: {wb.sheetnames}"
                )
            ws = wb[nombre_hoja]
        else:
            ws = wb.active
            if ws is None:
                raise HTTPException(status_code=400, detail="El archivo Excel no contiene hojas activas.")

        # Localizar automáticamente la fila de encabezados (Partida, Subpartida, Clave, Unidad, Cantidad, Costo...)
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
                    elif ("costo directo unitario" in texto or "precio unitario" in texto) and "letra" not in texto:
                        indices["precio_unitario"] = col_idx
                break

        requeridas = {"clave", "descripcion", "unidad", "cantidad", "precio_unitario"}
        if fila_encabezado is None or not requeridas.issubset(indices.keys()):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Formato de Excel no reconocido. La hoja debe contener encabezados con: "
                    "Partida, Subpartida, Clave, Descripción resumida, Unidad, Cantidad y Costo directo unitario."
                )
            )

        conceptos_parseados: List[models.ConceptoCatalogoCreate] = []
        for row_idx in range(fila_encabezado + 1, ws.max_row + 1):
            clave_val = ws.cell(row_idx, indices["clave"]).value
            if clave_val is None or not str(clave_val).strip():
                # Fin de la tabla de conceptos (antes del bloque de subtotales)
                if conceptos_parseados:
                    break
                continue

            partida_val = (
                str(ws.cell(row_idx, indices["partida"]).value or "GENERAL").strip()
                if "partida" in indices else "GENERAL"
            )
            subpartida_val = (
                str(ws.cell(row_idx, indices["subpartida"]).value or "GENERAL").strip()
                if "subpartida" in indices else "GENERAL"
            )
            desc_val = str(ws.cell(row_idx, indices["descripcion"]).value or "").strip()
            unidad_raw = str(ws.cell(row_idx, indices["unidad"]).value or "").strip()
            unidad_obj = CatalogoConceptosService._resolver_o_crear_unidad(session, unidad_raw)

            try:
                cant_dec = Decimal(str(ws.cell(row_idx, indices["cantidad"]).value))
                pu_dec = _redondear_2(Decimal(str(ws.cell(row_idx, indices["precio_unitario"]).value)))
            except (InvalidOperation, TypeError):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Fila {row_idx}: Cantidad o Costo directo unitario inválido para clave '{clave_val}'."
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
                    precio_unitario=pu_dec
                )
            )

        if not conceptos_parseados:
            raise HTTPException(
                status_code=400,
                detail="No se encontraron renglones de conceptos válidos en la hoja seleccionada."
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
        """
        RN-SUPT-01.4: Genera el desglose jerárquico del catálogo agrupado por Partida y Subpartida
        con subtotales y total general calculado.
        """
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
            importe = _redondear_2(c.cantidad_presupuestada * c.precio_unitario)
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
                        importe_subtotal=_redondear_2(sub_total)
                    )
                )
            partidas_resumen.append(
                models.SubtotalPartidaPublic(
                    partida=nombre_partida,
                    cantidad_conceptos=count_partida,
                    importe_subtotal=_redondear_2(subtotal_partida),
                    subpartidas=sub_items
                )
            )

        contrato = session.exec(select(Contratos).where(Contratos.id_obra == id_obra)).first()
        tope = min(obra.presupuesto_total, contrato.monto_contrato) if contrato else obra.presupuesto_total

        return models.ResumenPresupuestoObraPublic(
            id_obra=obra.id_obra,
            nombre_obra=obra.nombre_obra,
            total_conceptos=len(conceptos),
            total_presupuesto_calculado=_redondear_2(total_calc),
            presupuesto_tope_obra=tope,
            saldo_disponible_catalogo=max(Decimal("0.00"), _redondear_2(tope - total_calc)),
            partidas=partidas_resumen
        )

    @staticmethod
    def editar_concepto_ordinario(
        session: Session, id_obra_concepto: int, concepto_in: models.ConceptoCatalogoUpdate
    ) -> models.ConceptoCatalogoPublic:
        concepto = session.get(ObraConceptos, id_obra_concepto)
        if not concepto:
            raise HTTPException(status_code=404, detail="Concepto no encontrado.")

        if ObraContratoService.linea_base_congelada(session, concepto.id_obra):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="RN-SUPT-01.3: Los precios unitarios y volúmenes originales están bloqueados e inmutables."
            )

        maestro = session.get(CatConceptosMaestro, concepto.id_concepto_maestro)
        if not maestro:
            raise HTTPException(status_code=404, detail="Concepto maestro asociado no encontrado.")

        datos = concepto_in.model_dump(exclude_unset=True)
        nueva_part = datos.pop("partida", None)
        nueva_sub = datos.pop("subpartida", None)
        if nueva_part is not None or nueva_sub is not None:
            sub_actual = session.get(CatSubpartidas, maestro.id_subpartida)
            part_actual = session.get(CatPartidas, sub_actual.id_partida) if sub_actual else None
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
                    select(CatConceptosMaestro).where(CatConceptosMaestro.clave_concepto == clave_norm)
                ).first()
                if duplicada:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail=f"La clave '{clave_norm}' ya existe en el catálogo maestro."
                    )
                maestro.clave_concepto = clave_norm
        if "descripcion" in datos:
            maestro.descripcion = str(datos.pop("descripcion")).strip()

        for campo, valor in datos.items():
            setattr(concepto, campo, valor)

        obra = ObraContratoService.obtener_obra(session, concepto.id_obra)
        contrato = session.exec(select(Contratos).where(Contratos.id_obra == concepto.id_obra)).first()
        tope = min(obra.presupuesto_total, contrato.monto_contrato) if contrato else obra.presupuesto_total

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
            Decimal("0.00")
        )
        if suma_total > tope:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"RN-SUPT-01.1: La modificación rebasa el tope presupuestal (${tope:,.2f})."
            )

        session.add(maestro)
        session.add(concepto)
        session.commit()
        session.refresh(concepto)
        return CatalogoConceptosService.enriquecer_concepto(session, concepto)

    @staticmethod
    def crear_concepto_extraordinario(
        session: Session,
        inyeccion_in: models.ConceptoExtraordinarioInyeccion,
        residente: Usuarios,
        ip_origen: str
    ) -> models.ConceptoCatalogoPublic:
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
                CatConceptosMaestro.clave_concepto == clave_norm
            )
        ).first()
        if duplicado:
            raise HTTPException(
                status_code=400,
                detail=f"RN-SUPT-01.2: La clave '{clave_norm}' ya existe en el catálogo de esta obra."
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
            autorizado_por_residente=False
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
            ip_origen=ip_origen
        )
        return CatalogoConceptosService.enriquecer_concepto(session, nuevo_ext)

    @staticmethod
    def inyectar_concepto_extraordinario(
        session: Session,
        inyeccion_in: models.ConceptoExtraordinarioInyeccion,
        residente: Usuarios,
        ip_origen: str
    ) -> models.ConceptoCatalogoPublic:
        return CatalogoConceptosService.crear_concepto_extraordinario(
            session, inyeccion_in, residente, ip_origen
        )


# ==========================================
# 4. SERVICIO: AVANCES FÍSICOS, DASHBOARD DIRECTIVO, REPORTES Y FINIQUITO
# ==========================================
class DirectivoFiniquitoService:
    @staticmethod
    def obtener_ultimo_avance_fisico(session: Session, id_obra: int) -> Decimal:
        ultimo = session.exec(
            select(AvancesFisicos)
            .where(AvancesFisicos.id_obra == id_obra)
            .order_by(col(AvancesFisicos.id_avance).desc())
        ).first()
        return ultimo.porcentaje_fisico if ultimo else Decimal("0.00")

    @staticmethod
    def calcular_avances_obra(session: Session, obra: Obras, fecha_corte: Optional[date] = None) -> dict:
        corte = fecha_corte or date.today()
        contrato = session.exec(select(Contratos).where(Contratos.id_obra == obra.id_obra)).first()
        monto_contrato = contrato.monto_contrato if contrato else obra.presupuesto_total

        pct_fisico_real = DirectivoFiniquitoService.obtener_ultimo_avance_fisico(session, obra.id_obra)

        # RF-DIR-01: Avance físico programado al corte con base en Obra_Conceptos.fecha_fin_programada <= fecha_corte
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
            _redondear_2((suma_programada / obra.presupuesto_total) * Decimal("100.00"))
            if obra.presupuesto_total > 0 else Decimal("0.00")
        )

        # RF-DIR-01: Avance financiero autorizado (estimaciones en APROBADA / AUTORIZADA_PAGO / LIQUIDADA)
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
            _redondear_2((suma_autorizada / obra.presupuesto_total) * Decimal("100.00"))
            if obra.presupuesto_total > 0 else Decimal("0.00")
        )

        # RF-DIR-01: Avance financiero pagado (Estimaciones_Pagadas)
        pagos = list(
            session.exec(
                select(EstimacionesPagadas)
                .join(Estimaciones, col(Estimaciones.id_estimacion) == col(EstimacionesPagadas.id_estimacion))
                .where(Estimaciones.id_obra == obra.id_obra)
            ).all()
        )
        suma_pagada = sum((p.monto_pagado for p in pagos), Decimal("0.00"))
        pct_fin_pagado = (
            _redondear_2((suma_pagada / obra.presupuesto_total) * Decimal("100.00"))
            if obra.presupuesto_total > 0 else Decimal("0.00")
        )

        est_pend = session.exec(
            select(CatEstatus).where(CatEstatus.ambito == "REVISION", CatEstatus.clave == "PENDIENTE")
        ).first()
        alertas: List[str] = []
        if est_pend:
            revs_pendientes = list(
                session.exec(
                    select(RevisionEstimaciones)
                    .join(Estimaciones)
                    .where(
                        Estimaciones.id_obra == obra.id_obra,
                        RevisionEstimaciones.id_estatus_revision == est_pend.id_estatus,
                        col(RevisionEstimaciones.fecha_autorizacion).is_(None)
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
        id_reporte: Optional[int] = None
    ) -> AvancesFisicos:
        obra = ObraContratoService.obtener_obra(session, id_obra)
        corte = fecha_corte or date.today()
        metricas = DirectivoFiniquitoService.calcular_avances_obra(session, obra, corte)

        avance_anterior = metricas["pct_fisico_real"]
        pct_fisico_final = (
            _redondear_2(porcentaje_fisico_nuevo)
            if porcentaje_fisico_nuevo is not None
            else avance_anterior
        )

        if pct_fisico_final < avance_anterior:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Inconsistencia de avance físico: El avance por registrar ({pct_fisico_final}%) "
                    f"no puede ser menor al último avance registrado previamente ({avance_anterior}%)."
                )
            )
        if pct_fisico_final < Decimal("0.00") or pct_fisico_final > Decimal("100.00"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El porcentaje de avance físico debe estar entre 0.00% y 100.00%."
            )

        if metricas["pct_fin_autorizado"] > pct_fisico_final:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Violación de control presupuestal: El avance financiero no puede superar al avance físico real ejecutado"
            )

        nuevo_corte = AvancesFisicos(
            id_obra=obra.id_obra,
            id_reporte=id_reporte,
            fecha_corte=corte,
            porcentaje_fisico=pct_fisico_final,
            porcentaje_financiero_real=metricas["pct_fin_autorizado"]
        )
        session.add(nuevo_corte)
        session.commit()
        session.refresh(nuevo_corte)
        return nuevo_corte

    @staticmethod
    def obtener_dashboard_ejecutivo(session: Session) -> List[models.DashboardObraItem]:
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
                    cumple_candado_fisico_financiero=(m["pct_fin_autorizado"] <= m["pct_fisico_real"]),
                    alertas_plazo_revision=m["alertas"]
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

        est_aprob = session.exec(
            select(CatEstatus).where(CatEstatus.ambito == "REVISION", CatEstatus.clave == "APROBADA")
        ).first()
        monto_neto_aut = Decimal("0.00")
        if est_aprob:
            revs = list(
                session.exec(
                    select(RevisionEstimaciones)
                    .join(Estimaciones)
                    .where(
                        Estimaciones.id_obra == id_obra,
                        RevisionEstimaciones.id_estatus_revision == est_aprob.id_estatus
                    )
                ).all()
            )
            monto_neto_aut = sum((r.monto_autorizado_neto for r in revs), Decimal("0.00"))

        pagos = list(
            session.exec(
                select(EstimacionesPagadas)
                .join(Estimaciones, col(Estimaciones.id_estimacion) == col(EstimacionesPagadas.id_estimacion))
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
            fecha_generacion=date.today()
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
        resumen, _, _ = DirectivoFiniquitoService._construir_datos_reporte_financiero(session, id_obra)

        AuditoriaService.registrar_evento(
            session=session,
            id_usuario=usuario.id_usuario,
            id_obra=resumen.id_obra,
            tipo_accion="CONSULTA_REPORTE",
            accion_ejecutada=f"EXPORTACION_REPORTE_GERENCIAL_OBRA_{resumen.id_obra}_{int(date.today().strftime('%Y%m%d'))}",
            descripcion=f"Exportación de reporte gerencial financiero de obra ID {resumen.id_obra}",
            ip_origen=ip_origen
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

        # Sección 1: Indicadores financieros consolidados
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

        # Sección 2: Tabla desglosada de estimaciones y pagos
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
            c_vacio = ws.cell(row=fila_datos, column=1, value="No existen estimaciones registradas para esta obra.")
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

        # Tabla 1: Indicadores financieros consolidados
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

        # Tabla 2: Estimaciones liquidadas
        story.append(Paragraph("2. Estimaciones Liquidadas", style_sec))
        liquidadas = [item for item in desglose if item["monto_pagado"] is not None]
        data_liq: List[List[str]] = [
            ["# Est.", "Tipo", "Periodo", "Folio Pago", "Fecha Pago", "Monto Pagado"]
        ]
        if not liquidadas:
            data_liq.append(["-", "Sin estimaciones liquidadas a la fecha de corte", "-", "-", "-", "$0.00"])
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
        """RF-DIR-03 / RN-DIR-03.2: Genera en memoria el reporte financiero en Excel o PDF y registra auditoría."""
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
        """
        RF-SUP-05: Monitoreo de fechas programadas y actividades críticas de una obra.
        Suma Estimacion_Detalles.cantidad_estimada de estimaciones en APROBADA, AUTORIZADA_PAGO o LIQUIDADA
        y marca vencida_con_atraso cuando fecha_fin_programada < hoy y cantidad_aprobada < cantidad_presupuestada.
        """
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
                .join(Estimaciones, col(Estimaciones.id_estimacion) == col(EstimacionDetalles.id_estimacion))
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
            cant_aprob = _redondear_2(aprobado_por_concepto.get(c.id_obra_concepto, Decimal("0.00")))
            pct_ejecutado = (
                _redondear_2((cant_aprob / c.cantidad_presupuestada) * Decimal("100.00"))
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
        """
        RNF-USA-03: Panel consolidado de alertas internas calculadas bajo demanda según rol y Obras_Asignaciones.
        """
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

        est_vacante = session.exec(
            select(CatEstatus).where(
                CatEstatus.ambito == "OBRA",
                CatEstatus.clave == "ALERTA_VACANTE_OPERATIVA",
            )
        ).first()
        est_rev_pend = session.exec(
            select(CatEstatus).where(CatEstatus.ambito == "REVISION", CatEstatus.clave == "PENDIENTE")
        ).first()
        est_est_rech = session.exec(
            select(CatEstatus).where(CatEstatus.ambito == "ESTIMACION", CatEstatus.clave == "RECHAZADA")
        ).first()
        est_cal_rech = session.exec(
            select(CatEstatus).where(CatEstatus.ambito == "CALIDAD", CatEstatus.clave == "RECHAZADO")
        ).first()

        alertas: List[models.AlertaInternaPublic] = []

        for obra in obras_visibles:
            # 1. Vacantes operativas -> ADMINISTRADOR y DIRECTIVO (ROJA)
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

            # 2. Plazos de revisión de estimaciones (RF-SUP-06)
            if rol_nombre in {"SUPERVISOR", "RESIDENTE", "DIRECTIVO"} and est_rev_pend is not None:
                revs_pend = list(
                    session.exec(
                        select(RevisionEstimaciones)
                        .join(Estimaciones, col(Estimaciones.id_estimacion) == col(RevisionEstimaciones.id_estimacion))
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

            # 3. Estimaciones en estado RECHAZADA -> SUPERINTENDENTE asignado (AMARILLA)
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

            # 4. Pruebas de laboratorio RECHAZADO (RF-SUP-04) -> SUPERVISOR y RESIDENTE asignados (AMARILLA)
            if rol_nombre in {"SUPERVISOR", "RESIDENTE"} and est_cal_rech is not None:
                pruebas_rech = list(
                    session.exec(
                        select(ControlCalidadPruebas)
                        .join(ObraConceptos, col(ObraConceptos.id_obra_concepto) == col(ControlCalidadPruebas.id_obra_concepto))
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
                        if concepto else None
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
        ip_origen: str
    ) -> models.ActaFiniquitoResumen:
        obra = ObraContratoService.obtener_obra(session, id_obra)
        contrato = session.exec(select(Contratos).where(Contratos.id_obra == id_obra)).first()
        if not contrato:
            raise HTTPException(status_code=400, detail="La obra no cuenta con un contrato registrado.")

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
                    col(BitacoraNotas.firmada).is_(True)
                )
            ).first()
        if not nota_aviso:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="RF-RES-05: Precondición incumplida. No existe nota de AVISO_TERMINACION firmada en bitácora."
            )

        num_fotos = session.exec(
            select(func.count(col(EvidenciaAdjunta.id_evidencia))).where(
                EvidenciaAdjunta.id_nota == nota_aviso.id_nota
            )
        ).one()
        if num_fotos < 6:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"RF-RES-05 / RN-SUPT-05.2: El Aviso de Terminación requiere mínimo 6 fotografías (actuales: {num_fotos})."
            )

        estimaciones = list(session.exec(select(Estimaciones).where(Estimaciones.id_obra == id_obra)).all())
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
                    )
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

        est_obra_fin = session.exec(
            select(CatEstatus).where(CatEstatus.ambito == "OBRA", CatEstatus.clave == "FINIQUITADA")
        ).first()
        est_cont_fin = session.exec(
            select(CatEstatus).where(CatEstatus.ambito == "CONTRATO", CatEstatus.clave == "FINIQUITADO")
        ).first()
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
            ip_origen=ip_origen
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
            sello_digital_residente=sello
        )


# ==========================================
# 5. SERVICIO: EXPEDIENTE DOCUMENTAL Y DESCARGA SEGURA POR OBRA (RF-ADM-07)
# ==========================================
class DocumentosObraService:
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
        ObraContratoService.obtener_obra(session, id_obra)
        documentos: List[models.DocumentoObraPublic] = []

        # 1. Contrato
        contrato = session.exec(select(Contratos).where(Contratos.id_obra == id_obra)).first()
        if contrato and contrato.archivo_contrato:
            fecha_c = (
                datetime.combine(contrato.fecha_contrato, time.min, tzinfo=timezone.utc)
                if contrato.fecha_contrato else None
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

        # 2. Pólizas del contrato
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
                    if pol.fecha_emision else None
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

        # 3. Facturas CFDI (PDF y XML)
        facturas = list(
            session.exec(
                select(FacturacionEstimacion, Estimaciones)
                .join(Estimaciones, col(Estimaciones.id_estimacion) == col(FacturacionEstimacion.id_estimacion))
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

        # 4. Pruebas de laboratorio
        pruebas = list(
            session.exec(
                select(ControlCalidadPruebas, ObraConceptos)
                .join(ObraConceptos, col(ObraConceptos.id_obra_concepto) == col(ControlCalidadPruebas.id_obra_concepto))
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

        # 5. Dictámenes APU extraordinarios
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

        # 6. Evidencias adjuntas (de notas de bitácora y reportes diarios de supervisión)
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

        # 7. Documentos previos al inicio de obra activos (Repositorio flexible)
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
                if tipo_dp else f"Tipo ID {dp.id_tipo_doc}"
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
            _redondear_2((Decimal(rec_cargados) / Decimal(total_rec)) * Decimal("100.00"))
            if total_rec > 0 else Decimal("100.00")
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
