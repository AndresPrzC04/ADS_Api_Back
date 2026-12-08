# ESPECIFICACIÓN COMPLETA DE CASOS DE USO (v5.1)

**Sistema de Administración y Control de Obras Públicas (ADS — LOPSRM)**

| Campo | Valor |
| --- | --- |
| Proyecto | Sistema de Administración y Control de Obras Públicas (ADS) |
| Versión Vigente | v5.1 (100% sincronizada con `ADS_Api_Back` y `obra-publica-frontend`) |
| Cobertura | 18 Casos de Uso detallados (`CU-01` a `CU-18`) organizados en los 3 Paquetes Funcionales |
| Nota de depuración v5.1 | Excluye requisitos derogados (diagramas de Gantt, números generadores con croquis y recalendarización automática) e integra `RF-ADM-08`, `RN-SUPT-01.6` y `RN-SUPT-03.8`. |

## Resumen General de Casos de Uso

| ID | Caso de Uso | Actor Principal | Requerimientos |
| --- | --- | --- | --- |
| **CU-01** | Gestión de Usuarios, Roles Únicos y Diccionario de Correos | Administrador | RF-ADM-01, RF-ADM-02, RNF-SEG-06 |
| **CU-02** | Alta de Obra, Contratos, Pólizas y Activación Automática | Administrador / Residente | RF-ADM-04, RF-ADM-06 |
| **CU-03** | Gestión de Vacantes Operativas y Relevo de Personal | Administrador | RF-ADM-03, RF-SYS-02 |
| **CU-04** | Gestión del Repositorio Previo al Inicio y Expediente Documental | Administrador / Residente | RF-ADM-07, RF-ADM-08 |
| **CU-05** | Carga, Importación Excel, Edición y Eliminación de Conceptos Ordinarios | Superintendente / Administrador | RF-SUPT-01, RN-SUPT-01.6 |
| **CU-06** | Programación Temporal por Concepto (Pre-Apertura) | Superintendente / Administrador | RF-SUPT-02 |
| **CU-07** | Apertura de Bitácora Electrónica (Nota #1) y Congelamiento de Línea Base | Residente | RF-RES-01, RF-BIT-02 |
| **CU-08** | Emisión, Edición Previa y Multifirma de Notas de Bitácora vía SAT | Residente / Supervisor / Superintendente | RF-BIT-01, RF-BIT-02, RF-SUP-02, RF-SUPT-04 |
| **CU-09** | Suspensión Temporal y Reanudación de Obra (sin Recalendarizar) | Residente | RF-RES-02, RF-SYS-01 |
| **CU-10** | Autorización e Inyección de Precios Extraordinarios con Dictamen APU | Residente | RF-RES-04 |
| **CU-11** | Reporte Diario de Supervisión, Incidentes y Corte Oficial `Avances_Fisicos` | Supervisor | RF-SUP-03 |
| **CU-12** | Control de Calidad, Pruebas de Laboratorio y Monitoreo de Actividades Críticas | Supervisor | RF-SUP-04, RF-SUP-05 |
| **CU-13** | Creación, Subsanación y Exportación Excel de Estimaciones (con Correspondencia por Tipo) | Superintendente | RF-SUPT-03, RF-SUPT-06, RF-SUPT-07, RN-SUPT-03.8 |
| **CU-14** | Revisión Técnica, Dictamen SAT y Control de Plazo de 15 Días | Supervisor | RF-SUP-01, RF-SUP-06 |
| **CU-15** | Autorización de Pago de Estimación con Candado Presupuestal `HTTP 409` | Residente | RF-RES-03, RN-DIR-01.5 |
| **CU-16** | Carga de Comprobantes Fiscales CFDI (PDF + XML) y Liquidación Manual de Pago | Superintendente / Residente | RF-SUPT-05, RF-RES-06 |
| **CU-17** | Recepción Física, Consolidación Financiera, Finiquito y Cierre Definitivo | Residente | RF-RES-05, RF-RES-01 |
| **CU-18** | Consulta de Tablero Ejecutivo, Alertas Internas y Exportación PDF/Excel | Personal Directivo / Administrador | RF-DIR-01, RF-DIR-02, RF-DIR-03 |

---

## Paquete 1 — Identidad, Obras, Contratos y Expediente Documental

### CU-01: Gestión de Usuarios, Roles Únicos y Diccionario de Correos
- **Actor Principal:** Administrador (`RF-ADM-01`, `RF-ADM-02`, `RNF-SEG-06`).
- **Precondiciones:** Sesión activa con rol `ADMINISTRADOR` y dominios/correos base configurados en `Cat_Correos_Autorizados`.
- **Flujo Principal:**
  1. El Administrador registra dominios institucionales o correos de contratistas en `Cat_Correos_Autorizados`.
  2. Ingresa los datos del usuario (nombre completo, correo único, contraseña >= 8 caracteres, rol único 1:1 y RFC de 12-13 caracteres si es firmante).
  3. El backend valida el correo contra el diccionario vigente, encripta la contraseña con `bcrypt` (12 rondas) y persiste la cuenta en `Usuarios`.
  4. Para cuentas existentes, permite actualizar datos, restablecer contraseñas o aplicar suspensión lógica (respetando quórum mínimo 2/1 y prohibición de auto-suspensión).
  5. Cada operación queda registrada en `Auditoria_Logs`.
- **Flujos Alternos / Excepciones:** Correo fuera del diccionario autorizado, RFC inválido o intento de suspender al último administrador -> `HTTP 400`. Cambio de rol con historial/firmas -> `HTTP 400`.
- **Postcondiciones:** Identidad creada, actualizada o suspendida sin borrado físico; cuenta suspendida bloquea tokens JWT previos de inmediato (`HTTP 403`).

### CU-02: Alta de Obra, Contratos, Pólizas y Activación Automática
- **Actor Principal:** Administrador (alta de obra) y Residente asignado (facultad compartida v5.1 en contratos, anticipos y pólizas) (`RF-ADM-04`).
- **Precondiciones:** Empresa contratista registrada en `Contratistas` y usuarios operativos activos con RFC válido.
- **Flujo Principal:**
  1. El Administrador crea la obra pública (`POST /obras-contratos/obras`), quedando obligatoriamente en estatus `EN_CONFIGURACION`.
  2. El Administrador o el Residente asignado registra el contrato (`POST /contratos`), sus anticipos por ejercicio fiscal (`POST /contratos/{id}/anticipos`) y las pólizas de fianza (`POST /polizas`, PDF <= 25 MB).
  3. El Administrador vincula 1 Residente, 1 Supervisor y 1 Superintendente en `Obras_Asignaciones`.
  4. El backend ejecuta `evaluar_activacion_obra()`: al verificar tríada completa + contrato + póliza, cambia automáticamente `Obras` a `EN_EJECUCION`.
- **Flujos Alternos / Excepciones:** Intento de editar contrato u obra tras la firma de la Nota #1 -> `HTTP 400` (línea base congelada). Residente operando en obra no asignada -> `HTTP 403`.
- **Postcondiciones:** Obra en `EN_EJECUCION` lista para apertura de bitácora y eventos auditados.

### CU-03: Gestión de Vacantes Operativas y Relevo de Personal
- **Actor Principal:** Administrador (`RF-ADM-03`, `RF-SYS-02`).
- **Precondiciones:** Obra en `EN_EJECUCION` con equipo operativo asignado y suplente activo disponible con exactamente el mismo rol.
- **Flujo Principal:**
  1. Ante baja, suspensión de cuenta o desvinculación (`PATCH /asignaciones/{id}/desvincular`), el backend estampa `fecha_fin_asignacion` sin borrar el historial y transita la obra a `ALERTA_VACANTE_OPERATIVA`.
  2. El Administrador ejecuta `POST /usuarios-accesos/relevos` indicando usuario saliente, entrante y `fecha_relevo`.
  3. El backend valida que el suplente esté activo y tenga el mismo `id_rol_usuario`, cierra la asignación saliente, crea la nueva fila en `Obras_Asignaciones` y ejecuta `evaluar_activacion_obra()`.
  4. Registra `RELEVO_PERSONAL_OPERATIVO` en `Auditoria_Logs`.
- **Flujos Alternos / Excepciones:** Suplente inactivo o de rol distinto -> `HTTP 400`. Asignar un segundo titular del mismo rol sin relevo -> `HTTP 400`.
- **Postcondiciones:** Obra restaurada a `EN_EJECUCION`; autoría y firmas históricas del saliente permanecen inmutables.

### CU-04: Gestión del Repositorio Previo al Inicio y Expediente Documental
- **Actor Principal:** Administrador y Residente asignado (escritura); todos los roles con acceso a la obra (consulta/descarga) (`RF-ADM-07`, `RF-ADM-08`).
- **Precondiciones:** Obra creada en el sistema; archivo permitido (`.pdf`, `.jpg`, `.jpeg`, `.png` <= 25 MB).
- **Flujo Principal:**
  1. El Administrador o Residente sube documentos en los 3 bloques del Repositorio Previo (Planeación, Contratación e Inicio Operativo) vía `POST /obras/{id}/documentos-previos/upload`.
  2. El backend valida extensión/tamaño, guarda el archivo con UUID en `./uploads/` y actualiza el checklist visual informativo (modo flexible: no bloquea la Nota #1).
  3. Cualquier usuario autorizado consulta el inventario consolidado (`GET /obras/{id}/documentos`) y descarga archivos vía `FileResponse` (`GET /obras/{id}/documentos/descargar`).
  4. El Administrador o Residente puede aplicar baja lógica (`DELETE /obras/{id}/documentos-previos/{id_doc}`).
- **Flujos Alternos / Excepciones:** Archivo ejecutable (`.exe`, `.js`, `.ps1`) o > 25 MB -> `HTTP 400`.
- **Postcondiciones:** Documentación resguardada y cada carga/descarga auditada en `Auditoria_Logs`.

---

## Paquete 2 — Catálogo de Conceptos, Bitácora Multifirma y Supervisión

### CU-05: Carga, Importación Excel, Edición y Eliminación de Conceptos Ordinarios
- **Actor Principal:** Superintendente y Administrador (`RF-SUPT-01`, `RN-SUPT-01.6`).
- **Precondiciones:** Obra configurada; Nota #1 de `APERTURA` aún **no** firmada (línea base abierta).
- **Flujo Principal:**
  1. El Superintendente o Administrador carga conceptos manualmente (`POST /obras/{id}/catalogo`) o importa un presupuesto Excel `.xlsx` (`POST /obras/{id}/conceptos/importar-excel`).
  2. El backend normaliza partidas, subpartidas y unidades de medida, ejecuta upsert en `Cat_Conceptos_Maestro` y vincula `Obra_Conceptos` como `ORDINARIO` respetando el tope presupuestal contractual.
  3. Antes de la Nota #1, puede editar volúmenes, precios unitarios o fechas (`PATCH /conceptos/{id}`) o eliminar conceptos ordinarios (`DELETE /conceptos/{id}`, `RN-SUPT-01.6`) sin alterar `Cat_Conceptos_Maestro`.
- **Flujos Alternos / Excepciones:** Exceso de tope presupuestal -> `HTTP 400`. Edición/eliminación tras Nota #1 -> `HTTP 400`. Intento de eliminar concepto extraordinario APU -> `HTTP 403`. Concepto con estimaciones o pruebas de laboratorio asociadas -> `HTTP 409`.
- **Postcondiciones:** Presupuesto ordinario estructurado por partidas y subtotales; eliminaciones registradas como `ELIMINACION_CONCEPTO_OBRA` en `Auditoria_Logs`.

### CU-06: Programación Temporal por Concepto (Pre-Apertura)
- **Actor Principal:** Superintendente y Administrador (`RF-SUPT-02`).
- **Precondiciones:** Conceptos registrados en `Obra_Conceptos` y línea base aún no congelada.
- **Flujo Principal:**
  1. El actor captura `fecha_inicio_programada` y `fecha_fin_programada` para cada concepto de obra.
  2. El backend valida `fecha_fin_programada >= fecha_inicio_programada` y que el intervalo esté contenido dentro del plazo contractual (`Obras.fecha_inicio` a `Obras.fecha_fin`).
  3. Persiste la programación para el cálculo automático del Avance Físico Programado y detección de actividades críticas.
- **Flujos Alternos / Excepciones:** Fechas fuera del plazo contractual o posteriores a la Nota #1 -> `HTTP 400`.
- **Postcondiciones:** Programa temporal consolidado y listo para seguimiento en `ProgramaPage` y tablero directivo.

### CU-07: Apertura de Bitácora Electrónica (Nota #1) y Congelamiento de Línea Base
- **Actor Principal:** Residente (`RF-RES-01`, `RF-BIT-02`).
- **Precondiciones:** Obra en `EN_EJECUCION` (contrato, pólizas y tríada operativa completos) y sin nota de `APERTURA` previa.
- **Flujo Principal:**
  1. El Residente crea la Nota #1 con tipo `APERTURA` (`POST /bitacora-expediente/notas`).
  2. Firma electrónicamente revalidando correo y contraseña en `SatFirmaModal` (`PATCH /notas/{id}/firmar`, `skipAuthRedirect=true`).
  3. El backend invoca `POST /api/sat/firmar` en `sat_mock_api` (`:8002`), almacena el sello SHA-256 en `Bitacora_Notas_Firmas` y marca `firmada = True`.
- **Flujos Alternos / Excepciones:** Otro rol intenta emitir `APERTURA` -> `HTTP 403`. Segunda `APERTURA` en la misma obra -> `HTTP 409`. Simulador SAT caído -> `HTTP 502`.
- **Postcondiciones:** Línea base contractual y precios unitarios congelados; bitácora habilitada para notas subsecuentes.

### CU-08: Emisión, Edición Previa y Multifirma de Notas de Bitácora vía SAT
- **Actor Principal:** Residente, Supervisor y Superintendente (`RF-BIT-01`, `RF-BIT-02`, `RF-SUP-02`, `RF-SUPT-04`).
- **Precondiciones:** Nota #1 de `APERTURA` firmada; obra no cerrada (`CIERRE`).
- **Flujo Principal:**
  1. El actor operativo crea una nota según los tipos permitidos a su rol (0 fotos mínimas en notas generales; >= 6 fotos en `AVISO_TERMINACION` del Superintendente).
  2. Mientras existan 0 firmas, únicamente el autor puede editar asunto y descripción (`PATCH /notas/{id}`) y agregar o eliminar evidencias.
  3. Cualquiera de los 3 perfiles operativos asignados firma la nota vía `SatFirmaModal` (`PATCH /notas/{id}/firmar`).
  4. El backend revalida credenciales, obtiene sello SHA-256 del SAT, inserta en `Bitacora_Notas_Firmas` y registra en `Auditoria_Logs`.
- **Flujos Alternos / Excepciones:** Edición o borrado de evidencia tras 1.ª firma -> `HTTP 403`. Doble firma del mismo usuario -> `HTTP 409`. `AVISO_TERMINACION` con < 6 fotos -> `HTTP 400`. Credenciales incorrectas -> `HTTP 401` dentro del modal sin cerrar sesión.
- **Postcondiciones:** Nota inmutable con historial visible de firmantes (nombre, rol, fecha y sello SHA-256).

### CU-09: Suspensión Temporal y Reanudación de Obra (sin Recalendarizar)
- **Actor Principal:** Residente (`RF-RES-02`, `RF-SYS-01`).
- **Precondiciones:** Obra en `EN_EJECUCION` (para suspender) o en `SUSPENDIDA` (para reanudar) con Nota #1 firmada.
- **Flujo Principal:**
  1. El Residente crea y firma vía SAT una nota tipo `SUSPENSION_TEMPORAL` indicando causa y fecha.
  2. El backend cambia automáticamente `Obras` a `SUSPENDIDA` sin alterar `Obras.fecha_fin` ni `Obra_Conceptos`.
  3. Posteriormente, el Residente crea y firma vía SAT una nota tipo `REANUDACION`.
  4. El backend restaura `Obras` a `EN_EJECUCION` conservando el historial íntegro de fechas y motivos.
- **Flujos Alternos / Excepciones:** Rol distinto a Residente -> `HTTP 403`. Fallo del SAT -> `HTTP 502` sin transitar estatus.
- **Postcondiciones:** Estatus operativo actualizado y auditado sin recalendarización automática.

### CU-10: Autorización e Inyección de Precios Extraordinarios con Dictamen APU
- **Actor Principal:** Residente (`RF-RES-04`).
- **Precondiciones:** Obra en `EN_EJECUCION`, concepto no contemplado en el catálogo ordinario y archivo PDF del dictamen técnico/APU (<= 25 MB).
- **Flujo Principal:**
  1. El Residente completa el formulario de concepto extraordinario en `CatalogoPage` adjuntando el PDF del dictamen APU y revalidando sus credenciales en `SatFirmaModal`.
  2. Envía `POST /obras-contratos/conceptos/extraordinarios/upload`.
  3. El backend guarda el PDF en `./uploads/apu/`, solicita sello SHA-256 al SAT, inyecta el concepto en `Obra_Conceptos` con `id_tipo_concepto = EXTRAORDINARIO` y `autorizado_por_residente = True`, y registra en auditoría.
- **Flujos Alternos / Excepciones:** PDF > 25 MB o extensión no permitida -> `HTTP 400`. Si falla la firma SAT (`502`) o validación, el backend elimina el PDF subido (rollback físico).
- **Postcondiciones:** Nuevo concepto `EXTRAORDINARIO` disponible exclusivamente para estimaciones de tipo `EXTRAORDINARIA`.

### CU-11: Reporte Diario de Supervisión, Incidentes y Corte Oficial `Avances_Fisicos`
- **Actor Principal:** Supervisor (`RF-SUP-03`).
- **Precondiciones:** Obra en `EN_EJECUCION` con Nota #1 firmada; máximo un reporte por obra y fecha.
- **Flujo Principal:**
  1. El Supervisor crea y guarda manualmente un reporte en `BORRADOR` (`POST /reportes-diarios`) capturando actividades, clima controlado (`SOLEADO`/`NUBLADO`/`LLUVIOSO`/`TORMENTA`), horas de lluvia (0–24), contadores de maquinaria/equipo/personal, incidentes con semáforo y avance físico acumulado (máx. 2 decimales).
  2. Adjunta fotografías (`POST /evidencias/upload`, pudiendo eliminar/reemplazar fotos mientras esté en `BORRADOR`).
  3. Envía el reporte (`PATCH /reportes-diarios/{id}/enviar`): el backend verifica mínimo **5 fotografías** y progresividad sin retroceso (`0% <= Avance_Anterior <= Avance_Nuevo <= 100%`).
  4. Firma vía SAT (`PATCH /reportes-diarios/{id}/firmar`): congela el reporte en `FIRMADO` e inserta automáticamente el corte oficial en `Avances_Fisicos`.
- **Flujos Alternos / Excepciones:** Menos de 5 fotos, > 2 decimales o retroceso de porcentaje -> `HTTP 400`. Edición/eliminación tras firma -> `HTTP 403`.
- **Postcondiciones:** Reporte inmutable y nuevo corte oficial de Avance Físico Real activo para candado presupuestal.

### CU-12: Control de Calidad, Pruebas de Laboratorio y Monitoreo de Actividades Críticas
- **Actor Principal:** Supervisor (`RF-SUP-04`, `RF-SUP-05`).
- **Precondiciones:** Conceptos existentes en `Obra_Conceptos` y catálogo `Cat_Tipo_Ensayo` activo.
- **Flujo Principal:**
  1. El Supervisor carga una prueba de laboratorio en PDF (<= 25 MB) asociada a un concepto (`POST /calidad-pruebas/upload`), indicando fecha de muestreo, `valor_obtenido` atómico y dictamen (`APROBADO` o `RECHAZADO`).
  2. Si el dictamen es `RECHAZADO`, el sistema genera advertencias preventivas visibles en estimaciones y en la campana de alertas internas.
  3. En `ProgramaPage`, el sistema compara `fecha_fin_programada` contra el volumen acumulado aprobado (`GET /obras/{id}/actividades-criticas`), resaltando en rojo los conceptos vencidos sin alcanzar 100%.
- **Flujos Alternos / Excepciones:** Archivo no PDF o > 25 MB -> `HTTP 400`.
- **Postcondiciones:** Registro de calidad persistido y alertas preventivas actualizadas bajo demanda.

---

## Paquete 3 — Ciclo Financiero de Estimaciones, Pagos, Cierre y Reportes

### CU-13: Creación, Subsanación y Exportación Excel de Estimaciones (con Correspondencia por Tipo)
- **Actor Principal:** Superintendente (`RF-SUPT-03`, `RF-SUPT-06`, `RF-SUPT-07`, `RN-SUPT-03.8`).
- **Precondiciones:** Obra en `EN_EJECUCION` con catálogo cargado y al menos un Reporte Diario `FIRMADO` dentro del periodo al enviar a revisión.
- **Flujo Principal:**
  1. El Superintendente abre el editor de estimaciones, elige el tipo (`ORDINARIA`, `CANTIDADES_ADICIONALES` o `EXTRAORDINARIA`) y captura periodo, amortización editable y retención por atraso opcional (`>= 0`).
  2. La UI filtra dinámicamente solo los conceptos elegibles para ese tipo; el backend valida `RN-SUPT-03.8` (`ORDINARIA`->ordinarios con tope presupuestado; `CANTIDADES_ADICIONALES`->ordinarios con `cantidad_adicional_autorizada > 0` y tope adicional; `EXTRAORDINARIA`->extraordinarios APU), saldos acumulados y ausencia de traslape.
  3. Guarda el borrador (`POST /estimaciones/`), consulta carátula calculada (`IVA=16%`, `SFP=0.5%`, `Neto`) y descarga el libro `.xlsx` oficial desde FastAPI (`GET /estimaciones/{id}/exportar-excel`).
  4. Envía a revisión (`PATCH /estimaciones/{id}/enviar-revision`). Si resulta `RECHAZADA`, subsana conceptos/fechas (`PATCH /estimaciones/{id}/corregir`) incrementando `version_subsanacion` y reenvía.
- **Flujos Alternos / Excepciones:** Mezcla de tipos de concepto, traslape de fechas o falta de reporte diario firmado -> `HTTP 400`. Avance financiero excede avance físico -> `HTTP 409`.
- **Postcondiciones:** Estimación en `EN_REVISION` con fecha de recepción registrada para conteo de 15 días.

### CU-14: Revisión Técnica, Dictamen SAT y Control de Plazo de 15 Días
- **Actor Principal:** Supervisor (`RF-SUP-01`, `RF-SUP-06`).
- **Precondiciones:** Estimación en `EN_REVISION` y corte vigente en `Avances_Fisicos`.
- **Flujo Principal:**
  1. El Supervisor consulta las estimaciones pendientes y verifica alertas de plazo normativo (`GET /estimaciones/obra/{id}/alertas-plazo-15-dias`: días 10–14 Amarilla, 15+ Roja) y advertencias por ensayos rechazados.
  2. Revisa la carátula y emite dictamen `APROBADA` o `RECHAZADA` (con motivo obligatorio en rechazo) firmando vía `SatFirmaModal` (`POST /estimaciones/{id}/dictaminar`).
  3. Si aprueba, el backend valida el candado `Avance Financiero <= Avance Físico Real`, sella vía SAT y guarda el historial inmutable en `Revision_Estimaciones`.
- **Flujos Alternos / Excepciones:** Violación del candado presupuestal -> `HTTP 409 Conflict`. Rechazo sin observaciones -> `HTTP 400`. Fallo SAT -> `HTTP 502`.
- **Postcondiciones:** Estimación en `APROBADA` (lista para el Residente) o en `RECHAZADA` (habilitada para subsanación del Superintendente).

### CU-15: Autorización de Pago de Estimación con Candado Presupuestal `HTTP 409`
- **Actor Principal:** Residente (`RF-RES-03`, `RN-DIR-01.5`).
- **Precondiciones:** Estimación en estatus `APROBADA` por el Supervisor.
- **Flujo Principal:**
  1. El Residente revisa los importes dictaminados y selecciona "Autorizar para pago" confirmando credenciales en `SatFirmaModal`.
  2. Envía `PATCH /estimaciones/{id}/autorizar-pago`.
  3. El backend realiza doble verificación del candado físico >= financiero, solicita sello SHA-256 al SAT, actualiza el estatus a `AUTORIZADA_PAGO` (sin marcar pagada aún) y registra en auditoría.
- **Flujos Alternos / Excepciones:** Violación de candado -> `HTTP 409`. Credenciales inválidas -> `HTTP 401`. SAT caído -> `HTTP 502`.
- **Postcondiciones:** Estimación en `AUTORIZADA_PAGO`, habilitando la carga de CFDI por el Superintendente.

### CU-16: Carga de Comprobantes Fiscales CFDI (PDF + XML) y Liquidación Manual de Pago
- **Actor Principal:** Superintendente (CFDI) y Residente / Administrador (registro manual de pago) (`RF-SUPT-05`, `RF-RES-06`).
- **Precondiciones:** Estimación en `AUTORIZADA_PAGO`.
- **Flujo Principal:**
  1. El Superintendente sube `.pdf` y `.xml` (<= 25 MB c/u) con `folio_fiscal_uuid` único y `monto_factura` exacto (`POST /estimaciones/facturacion/upload`).
  2. El backend valida cuadre exacto contra `monto_autorizado_neto`, unicidad de UUID y persiste en `Facturacion_Estimacion`.
  3. El Residente (o Administrador como respaldo) registra el pago manual único (`POST /estimaciones/pagos`) con fecha, monto exacto y referencia bancaria.
  4. El backend inserta en `Estimaciones_Pagadas`, cambia la estimación a `LIQUIDADA` y actualiza el Avance Financiero Pagado.
- **Flujos Alternos / Excepciones:** Monto distinto al neto autorizado o intento de pago sin CFDI -> `HTTP 400`. UUID o folio duplicado -> `HTTP 409`.
- **Postcondiciones:** Estimación `LIQUIDADA` e irreversible con respaldo fiscal completo.

### CU-17: Recepción Física, Consolidación Financiera, Finiquito y Cierre Definitivo
- **Actor Principal:** Residente (`RF-RES-05`, `RF-RES-01`).
- **Precondiciones:** Nota `AVISO_TERMINACION` firmada por el Superintendente con >= 6 fotografías y 100% de estimaciones en estado `LIQUIDADA`.
- **Flujo Principal:**
  1. El Residente solicita la emisión del Finiquito desde `CierreObraPanel` firmando en `SatFirmaModal` (`POST /obras-contratos/obras/{id}/finiquito`).
  2. El backend revalida credenciales, obtiene sello SHA-256 del SAT, verifica `AVISO_TERMINACION` (>= 6 fotos) y 0 estimaciones pendientes, consolida montos (contratado, ordinario, adicionales, extraordinario, amortizado y liquidado) y actualiza `Obra = FINIQUITADA` y `Contrato = FINIQUITADO`.
  3. El Residente emite y firma la nota final `CIERRE` en bitácora (`POST /notas` + `PATCH /notas/{id}/firmar`), congelando irreversiblemente bitácora y evidencias.
- **Flujos Alternos / Excepciones:** Precondición incumplida -> `HTTP 400`. Intento de alta/edición en bitácora tras `CIERRE` -> `HTTP 403`.
- **Postcondiciones:** Obra y contrato cerrados, bitácora congelada en solo lectura y correos de contratistas sin otros contratos vigentes inactivados.

### CU-18: Consulta de Tablero Ejecutivo, Alertas Internas y Exportación PDF/Excel
- **Actor Principal:** Personal Directivo y Administrador (`RF-DIR-01`, `RF-DIR-02`, `RF-DIR-03`).
- **Precondiciones:** Sesión activa con rol `DIRECTIVO` o `ADMINISTRADOR`.
- **Flujo Principal:**
  1. El Directivo consulta el tablero global (`GET /directivo/dashboard`) con indicadores separados de Avance Físico Programado, Avance Físico Real, Avance Financiero Autorizado y Avance Financiero Pagado.
  2. Consulta la campana de alertas internas (`GET /obras/alertas-internas`) y expedientes en modo estrictamente solo lectura.
  3. Solicita la exportación gerencial (`GET /directivo/obras/{id}/reporte-financiero/exportar?formato=pdf|xlsx`); el backend genera el archivo binario en memoria (`reportlab` / `openpyxl`) y audita la descarga en `Auditoria_Logs`.
- **Flujos Alternos / Excepciones:** Cualquier petición `POST`/`PATCH`/`DELETE` del rol `DIRECTIVO` es bloqueada de inmediato con `HTTP 403 Forbidden`.
- **Postcondiciones:** Reporte gerencial descargado y evento auditado sin modificar datos operativos.
