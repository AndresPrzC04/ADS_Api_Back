"""Servicios de padrón de contratistas, obras públicas, contratos, anticipos y pólizas.

Contexto del módulo:
    Gestiona el ciclo inicial y contractual de las obras (`RF-ADM-04`, `RF-ADM-06`),
    aplicando el congelamiento de línea base tras la Nota #1 de Apertura, filtrado por rol
    y búsqueda paramétrica, así como la administración de empresas contratistas.

Clases contenidas:
    - `ContratistaService`: Alta, consulta paginada y baja lógica de contratistas.
    - `ObraContratoService`: CRUD de obras, contratos, anticipos por ejercicio fiscal y pólizas.
"""

from datetime import date
from decimal import Decimal
from typing import List, Optional
from fastapi import HTTPException, status
from sqlmodel import Session, col, or_, select

from app.core.domain_helpers import obtener_estatus_por_clave, redondear_2
from app.core.security import validar_formato_y_tamano_archivo
from app.models_base import (
    BitacoraNotas,
    CatEstatus,
    CatTipoNotaBitacora,
    CatTipoPoliza,
    Contratistas,
    ContratoAnticipos,
    Contratos,
    Estimaciones,
    Obras,
    ObrasAsignaciones,
    Polizas,
    Usuarios,
)
from app.modules.usuarios_accesos.service import AsignacionObraService, AuditoriaService
from . import models


class ContratistaService:
    """Gestiona el padrón de empresas contratistas registradas en 3NF."""

    @staticmethod
    def crear(session: Session, contratista_in: models.ContratistaCreate) -> Contratistas:
        """Registra una nueva empresa contratista validando unicidad de RFC."""
        rfc_upper = contratista_in.rfc.strip().upper()
        existente = session.exec(
            select(Contratistas).where(Contratistas.rfc == rfc_upper)
        ).first()
        if existente:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Ya existe una empresa contratista registrada con este RFC.",
            )
        nuevo = Contratistas(
            rfc=rfc_upper,
            razon_social=contratista_in.razon_social,
            registro_iva=contratista_in.registro_iva,
            registro_cmic=contratista_in.registro_cmic,
            registro_padron=contratista_in.registro_padron,
            activo=True,
        )
        session.add(nuevo)
        session.commit()
        session.refresh(nuevo)
        return nuevo

    @staticmethod
    def consultar(session: Session, skip: int = 0, limit: int = 100) -> List[Contratistas]:
        """Lista paginada de empresas contratistas."""
        return list(session.exec(select(Contratistas).offset(skip).limit(limit)).all())

    @staticmethod
    def desactivar(session: Session, id_contratista: int) -> Contratistas:
        """Aplica baja lógica a una empresa contratista por ID."""
        contratista = session.get(Contratistas, id_contratista)
        if not contratista:
            raise HTTPException(status_code=404, detail="Empresa contratista no encontrada.")
        contratista.activo = False
        session.add(contratista)
        session.commit()
        session.refresh(contratista)
        return contratista


class ObraContratoService:
    """Administra obras públicas, contratos, pólizas de fianza y anticipos (RF-ADM-04)."""

    @staticmethod
    def linea_base_congelada(session: Session, id_obra: int) -> bool:
        """Indica si la línea base contractual está congelada por Nota de Apertura firmada o estimaciones."""
        tipo_apertura = session.exec(
            select(CatTipoNotaBitacora).where(CatTipoNotaBitacora.clave == "APERTURA")
        ).first()
        if tipo_apertura:
            nota_apertura_firmada = session.exec(
                select(BitacoraNotas).where(
                    BitacoraNotas.id_obra == id_obra,
                    BitacoraNotas.id_tipo_nota == tipo_apertura.id_tipo_nota,
                    col(BitacoraNotas.firmada).is_(True),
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
            fecha_fin=obra.fecha_fin,
        )

    @staticmethod
    def crear_obra(
        session: Session, obra_in: models.ObraCreate, admin: Usuarios, ip_origen: str
    ) -> models.ObraPublic:
        """Registra una obra nueva en estado EN_CONFIGURACION y genera auditoría."""
        if obra_in.fecha_fin < obra_in.fecha_inicio:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="La fecha de término no puede ser anterior a la fecha de inicio.",
            )

        est_config = obtener_estatus_por_clave(
            session,
            "OBRA",
            "EN_CONFIGURACION",
            detalle_faltante="Catálogo de estatus EN_CONFIGURACION no inicializado.",
        )
        assert est_config is not None

        nueva_obra = Obras(
            id_estatus=est_config.id_estatus,
            nombre_obra=obra_in.nombre_obra,
            lugar_obra=obra_in.lugar_obra,
            presupuesto_total=obra_in.presupuesto_total,
            fecha_inicio=obra_in.fecha_inicio,
            fecha_fin=obra_in.fecha_fin,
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
            ip_origen=ip_origen,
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
        """Lista obras visibles según el rol del usuario autenticado y filtros opcionales."""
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
        """Obtiene una obra por ID o lanza HTTP 404 si no existe."""
        obra = session.get(Obras, id_obra)
        if not obra:
            raise HTTPException(status_code=404, detail="Obra no encontrada.")
        return obra

    @staticmethod
    def actualizar_obra(
        session: Session, id_obra: int, obra_in: models.ObraUpdate, admin: Usuarios, ip_origen: str
    ) -> models.ObraPublic:
        """Actualiza datos de una obra respetando el congelamiento de línea base (RN-ADM-04.5)."""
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
                    ),
                )

        datos = obra_in.model_dump(exclude_unset=True)
        for campo, valor in datos.items():
            setattr(obra, campo, valor)

        if obra.fecha_fin < obra.fecha_inicio:
            raise HTTPException(
                status_code=400,
                detail="La fecha de término no puede ser menor a la de inicio.",
            )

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
            ip_origen=ip_origen,
        )
        return ObraContratoService._enriquecer_obra_public(session, obra)

    @staticmethod
    def registrar_contrato(
        session: Session, contrato_in: models.ContratoCreate, admin: Usuarios, ip_origen: str
    ) -> Contratos:
        """Registra el contrato principal de una obra y evalúa activación automática."""
        obra = ObraContratoService.obtener_obra(session, contrato_in.id_obra)
        contratista = session.get(Contratistas, contrato_in.id_contratista)
        if not contratista or not contratista.activo:
            raise HTTPException(
                status_code=404, detail="Empresa contratista no encontrada o inactiva."
            )

        if contrato_in.monto_contrato > obra.presupuesto_total:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El monto del contrato no puede superar el presupuesto total autorizado de la obra.",
            )

        if contrato_in.monto_anticipo > contrato_in.monto_contrato:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El monto de anticipo no puede superar el monto total del contrato.",
            )

        if contrato_in.archivo_contrato:
            validar_formato_y_tamano_archivo(contrato_in.archivo_contrato, (".pdf",))

        existente_obra = session.exec(
            select(Contratos).where(Contratos.id_obra == contrato_in.id_obra)
        ).first()
        if existente_obra:
            raise HTTPException(
                status_code=400, detail="Esta obra ya tiene un contrato principal registrado."
            )

        existente_num = session.exec(
            select(Contratos).where(Contratos.numero_contrato == contrato_in.numero_contrato)
        ).first()
        if existente_num:
            raise HTTPException(
                status_code=400, detail="El número de contrato ya existe en el sistema."
            )

        est_vigente = obtener_estatus_por_clave(
            session, "CONTRATO", "VIGENTE", obligatorio=False
        )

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
            archivo_contrato=contrato_in.archivo_contrato,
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
            ip_origen=ip_origen,
        )
        return nuevo_contrato

    @staticmethod
    def actualizar_contrato(
        session: Session, id_contrato: int, contrato_in: models.ContratoUpdate, admin: Usuarios
    ) -> Contratos:
        """Actualiza un contrato antes del congelamiento de línea base (RN-ADM-04.5)."""
        contrato = session.get(Contratos, id_contrato)
        if not contrato:
            raise HTTPException(status_code=404, detail="Contrato no encontrado.")

        if ObraContratoService.linea_base_congelada(session, contrato.id_obra):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="RN-ADM-04.5: No se puede modificar directamente el contrato una vez abierta la bitácora.",
            )

        if contrato_in.archivo_contrato:
            validar_formato_y_tamano_archivo(contrato_in.archivo_contrato, (".pdf",))

        obra = ObraContratoService.obtener_obra(session, contrato.id_obra)
        if contrato_in.monto_contrato and contrato_in.monto_contrato > obra.presupuesto_total:
            raise HTTPException(
                status_code=400,
                detail="El monto del contrato no puede exceder el presupuesto total de la obra.",
            )

        monto_cont_final = (
            contrato_in.monto_contrato
            if contrato_in.monto_contrato is not None
            else contrato.monto_contrato
        )
        monto_ant_final = (
            contrato_in.monto_anticipo
            if contrato_in.monto_anticipo is not None
            else contrato.monto_anticipo
        )
        if monto_ant_final > monto_cont_final:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El monto de anticipo no puede superar el monto total del contrato.",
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
        """Registra una póliza de garantía asociada a un contrato y evalúa activación de obra."""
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
            raise HTTPException(
                status_code=400, detail="El número de póliza ya se encuentra registrado."
            )

        nueva_poliza = Polizas(
            id_contrato=poliza_in.id_contrato,
            id_tipo_poliza=poliza_in.id_tipo_poliza,
            numero_poliza=poliza_in.numero_poliza,
            fecha_emision=poliza_in.fecha_emision,
            fecha_vencimiento=poliza_in.fecha_vencimiento,
            archivo_poliza=poliza_in.archivo_poliza,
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
            ip_origen=ip_origen,
        )
        return nueva_poliza

    @staticmethod
    def actualizar_poliza_renovada(
        session: Session, id_poliza: int, poliza_in: models.PolizaUpdate, admin: Usuarios
    ) -> Polizas:
        """Actualiza vigencia o PDF de una póliza renovada."""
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
        """Registra un anticipo por ejercicio fiscal validando el tope del monto contratado."""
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
                ),
            )

        existentes = list(
            session.exec(
                select(ContratoAnticipos).where(ContratoAnticipos.id_contrato == id_contrato)
            ).all()
        )
        suma_anticipos = redondear_2(
            sum((a.monto_anticipo for a in existentes), Decimal("0.00"))
            + anticipo_in.monto_anticipo
        )
        if suma_anticipos > contrato.monto_contrato:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"La suma de anticipos por ejercicio (${suma_anticipos:,.2f}) "
                    f"no puede exceder el monto total del contrato (${contrato.monto_contrato:,.2f})."
                ),
            )

        nuevo_ant = ContratoAnticipos(
            id_contrato=id_contrato,
            ejercicio_fiscal=anticipo_in.ejercicio_fiscal,
            monto_anticipo=redondear_2(anticipo_in.monto_anticipo),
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
        """Lista los anticipos registrados de un contrato ordenados por ejercicio fiscal."""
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
