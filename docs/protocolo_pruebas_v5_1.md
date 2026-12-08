# PROTOCOLO FORMAL DE PRUEBAS UNITARIAS, INTEGRALES Y DE ACEPTACIÓN

**Sistema de Administración y Control de Obras Públicas (ADS)** — Versión 5.1

## 1. Ficha de Control del Protocolo

| Campo | Valor |
| --- | --- |
| Proyecto | Sistema de Administración y Control de Obras Públicas (ADS) |
| Versión de Referencia | v5.1 (Backend `ADS_Api_Back` + Frontend `sistema-obra-publica-frontend`) |
| Cobertura Automatizada | 12 Pruebas Unitarias Puras (`PU-01` a `PU-12`) + 23 Pruebas de Integración (`PI-01` a `PI-23`) |
| Suites de Código | `tests/test_unitarias_dominio.py` y `tests/test_auditoria_v5.py` |
| Estándar de Referencia | ISO/IEC 25010 (Adecuación Funcional, Seguridad, Fiabilidad, Rendimiento, Usabilidad, Mantenibilidad) |
| Estado de Ejecución | Aprobado (100% pruebas activas en verde; 0 errores de compilación y tipado) |

## 2. Estrategia, Entorno de Pruebas e Inyección de Dependencias

Para garantizar determinismo y repetibilidad sin alterar la base de datos de operación real, el protocolo separa dos capas ejecutables:

1. **Pruebas Unitarias Puras (`tests/test_unitarias_dominio.py`):** se ejecutan en menos de 1 segundo sin levantar FastAPI ni PostgreSQL. Validan funciones deterministas de dominio, criptografía, validación de archivos y el contrato abstracto `FirmaExternaProvider` inyectando respuestas HTTP simuladas mediante `unittest.mock.patch` y `MagicMock`.
2. **Pruebas de Integración HTTP (`tests/test_auditoria_v5.py`):** sobrescriben la dependencia FastAPI `get_session` con un motor SQLite en memoria (`StaticPool`), siembran catálogos base (`seed_catalogos_base`) y usuarios de los 5 roles, redirigen `UPLOADS_DIR` a un directorio temporal limpiado en `tearDown()` e inyectan sellos SAT simulados (`patch("app.core.security.solicitar_firma_externa")`) para validar flujos transaccionales completos sobre `TestClient`.

### Criterios de Entrada y Salida
- **Entrada:** entorno virtual Python activo (`requirements.txt`), dependencias Node.js instaladas (`package.json`) y 0 errores de sintaxis (`compileall`).
- **Salida (Aprobación):** 0 fallos (`FAILED`) y 0 errores (`ERROR`) en ambas suites Python, 100% de endpoints documentados con respuestas de error en `app.openapi()`, y 0 errores en `tsc -b`, `vite build` y `oxlint`.

---

## 3. Protocolo de Pruebas Unitarias Puras (`tests/test_unitarias_dominio.py`)

| ID | Función / Módulo | Precondiciones | Datos / Mocks Inyectados | Resultado Esperado | Postcondiciones | Estado |
| --- | --- | --- | --- | --- | --- | --- |
| **PU-01** | `redondear_2` (`domain_helpers.py`) | Módulo `domain_helpers` cargado. | `Decimal("1234.565")`, `Decimal("1234.564")`, `Decimal("0")`. | Retorna `1234.57`, `1234.56` y `0.00` con `ROUND_HALF_UP`. | Sin mutación de estado global. | OK |
| **PU-02** | `validar_max_dos_decimales` (`domain_helpers.py`) | Regla `RN-SUP-03.5` vigente. | `Decimal("12.50")`, `Decimal("100")`, `None` y valor inválido `Decimal("12.505")`. | Acepta hasta 2 decimales y `None`; lanza `ValueError` ante 3 decimales. | Rechazo estricto sin redondeo silencioso. | OK |
| **PU-03** | `get_password_hash` / `verify_password` (`security.py`) | Librería `bcrypt` disponible (`RNF-SEG-01`). | Contraseña `"ClaveSegura2026!"`, incorrecta `"ClaveIncorrecta"` y cadena vacía `""`. | Genera dos hashes distintos con prefijo `$2b$12$` (12 rondas); valida solo la correcta. | Ninguna contraseña en texto plano almacenada. | OK |
| **PU-04** | `create_access_token` / `decode_access_token` (`security.py`) | `SECRET_KEY` definida en entorno (`RNF-SEG-05`). | Payload `{"sub":"42","rol":"RESIDENTE"}` con vigencia `+20m` y token expirado `-5s`. | Decodifica payload íntegro cuando es vigente; lanza `HTTPException(401)` si expiró. | Sesiones expiradas invalidadas deterministamente. | OK |
| **PU-05** | `refrescar_token_si_corresponde` (`security.py`) | Umbral de refresco configurado en 10 min (`RNF-SEG-05`). | Token fresco (`18m` restantes) y token por vencer (`4m` restantes). | Retorna `None` para token fresco; emite nuevo JWT con `exp` mayor para token `< 10m`. | Renovación condicionada únicamente bajo umbral. | OK |
| **PU-06** | `validar_formato_y_tamano_archivo` (`security.py`) | Lista `EXTENSIONES_PROHIBIDAS` y tope 25 MB (`RNF-REN-01`, `RNF-USA-05`). | `"evidencia_01.jpg"` (5 MB); ejecutables `.exe`, `.js`, `.ps1`, `.bat`; `"plano.pdf"` (26 MB). | Acepta JPG 5 MB; rechaza con `HTTPException(400)` todos los ejecutables y archivos > 25 MB. | Bloqueo preventivo antes de escribir en disco. | OK |
| **PU-07** | `_sanitizar_subcarpeta` (`storage.py`) | Reglas de seguridad de rutas locales. | `"obra_12/previos"` vs. `"../etc/passwd"`, `"obra_1/../../secret"`, `""`, `"carpeta con espacios"`. | Acepta ruta limpia y rechaza con `HTTPException(400)` todo intento de path traversal. | Ninguna ruta escapa de `UPLOADS_DIR`. | OK |
| **PU-08** | `FirmaExternaProvider` / `SatHttpClient` (`sat_client.py`) | Protocolo `@runtime_checkable` cargado (`RF-BIT-02`). | `SatHttpClient` + mock `httpx.post` retornando `HTTP 200` con `sello_digital`. | `isinstance(cliente, FirmaExternaProvider)` es `True` y retorna `"SHA256-SELLO-UNIT-OK"`. | Contrato DIP verificado sin llamada real de red. | OK |
| **PU-09** | `SatHttpClient.solicitar_firma` fallos (`sat_client.py`) | Cliente apuntando a URL simulada (`RN-BIT-02.2`). | Mock `httpx.ConnectError` y respuesta `HTTP 422` del proveedor SAT. | Ambos escenarios lanzan `HTTPException(502 Bad Gateway)`. | Aborta sellado ante caída o rechazo externo. | OK |
| **PU-10** | `EstimacionService._calcular_totales_financieros` | Tasas oficiales IVA 16% y SFP 0.5% (`RN-SUPT-03.7`). | Bruto `100000.00`, amortización `10000.00`, retención atraso `1500.00`. | Calcula `IVA=14400.00`, `SFP=500.00`, `Neto=102400.00`. | Exactitud financiera verificada a 2 decimales. | OK |
| **PU-11** | `_calcular_totales_financieros` límites negativos | Reglas de consistencia financiera. | Amortización `15000 > Bruto 10000`; deducciones que producen neto negativo. | Lanza `HTTPException(400)` en ambos escenarios. | Impide borradores con montos negativos. | OK |
| **PU-12** | `respuestas_error` / `ErrorResponse` (`openapi_responses.py`) | Módulo OpenAPI cargado. | Códigos `(400, 401, 409)` con descripción personalizada para `409`. | Genera diccionario con modelo `ErrorResponse` y descripción específica para `409`. | Contrato OpenAPI consistente en Swagger UI. | OK |

---

## 4. Protocolo de Pruebas de Integración Automatizadas (`tests/test_auditoria_v5.py`)

| ID / Método | RF / RNF | Precondiciones | Datos / Payload Inyectado | Resultado Esperado | Postcondiciones | Estado |
| --- | --- | --- | --- | --- | --- | --- |
| **PI-01** (`test_01`) | 3NF, `RNF-SEG-01` | Esquema `Obras_db.sql` y `SQLModel.metadata`. | Comparación de 36 tablas, `seed_catalogos_base` y alta con bcrypt. | 36 tablas sincronizadas, catálogos sembrados y hash bcrypt de 12 rondas. | BD en memoria inicializada sin discrepancias. | OK |
| **PI-02** (`test_02`) | `RNF-SEG-04` | Código fuente en `app/modules/`. | Escaneo estático de llamadas a firma legada. | 0 referencias activas a firmas fuera de `sat_client`. | Desacoplamiento de firma garantizado. | OK |
| **PI-03** (`test_03`) | `RNF-REN-04`, `RNF-DIS-01` | `app/main.py` y carpeta `scripts/`. | Verificación regex CORS LAN y presencia de `backup_db.sh` / `.ps1`. | Regex LAN válida, headers expuestos y ambos scripts presentes. | Entorno LAN y respaldos verificados. | OK |
| **PI-04** (`test_04` / `04b`) | `RF-BIT-02` | Contrato HTTP `/api/sat/firmar`. | Payload `{rfc, cadena_original, entidad, id_referencia}` válido e inválido. | `HTTP 200` con sello SHA-256 o `HTTP 422`/`502` ante error. | Contrato SAT validado (`04b` skipped si corre externo). | OK |
| **PI-05** (`test_05`) | `RNF-SEG-05`, `RN-ADM-01.4` | Usuario activo sembrado. | `POST /login` válido; luego `PATCH /usuarios/{id}/suspender` y acceso con token previo. | Login `200`; tras suspensión, token previo rechazado con `403`. | Bloqueo inmediato de cuentas inactivas. | OK |
| **PI-06** (`test_06`) | `RF-ADM-01`, `RNF-SEG-06` | Un administrador activo y diccionario de correos. | Intento de auto-suspensión, correo no autorizado y operativo sin RFC válido. | Rechazo `HTTP 400` en los 3 controles. | Quórum 2/1, diccionario y RFC garantizados. | OK |
| **PI-07** (`test_07`) | `RF-ADM-06` | Obras con distintos nombres, contratos y estatus. | `GET /obras?q=...&estatus=...` con texto parcial y estatus. | Retorna únicamente obras coincidentes case-insensitive. | Búsqueda paramétrica verificada. | OK |
| **PI-08** (`test_08`) | `RF-RES-01`, `RF-BIT-01`, `RF-BIT-02` | Obra `EN_EJECUCION` sin notas previas. | Nota #1 `APERTURA`, edición con 0 firmas, firma SAT, edición post-firma, doble firma y fallo SAT `502`. | Edición `200` con 0 firmas; `403` post-firma; `409` doble firma; `502` si SAT falla. | Nota inmutable con sello en `Bitacora_Notas_Firmas`. | OK |
| **PI-09** (`test_09`) | `RF-RES-02`, `RF-SYS-01` | Obra `EN_EJECUCION` con Nota #1 firmada. | Notas firmadas `SUSPENSION_TEMPORAL` y `REANUDACION`. | Alterna `SUSPENDIDA` y `EN_EJECUCION` sin modificar `fecha_fin` ni conceptos. | Historial preservado sin recalendarización. | OK |
| **PI-10** (`test_10`) | `RF-SUP-03` | Obra abierta; Supervisor asignado. | Reporte diario `BORRADOR`, 5 fotos, envío, firma SAT y segundo reporte con porcentaje menor. | Firma crea corte en `Avances_Fisicos`; retroceso bloqueado con `HTTP 400`. | Progresividad física garantizada. | OK |
| **PI-11** (`test_11`) | `RF-SUPT-03/05/06`, `RF-SUP-01`, `RF-RES-03/06` | Obra con catálogo y reporte diario firmado. | Borrador -> envío -> rechazo -> subsanación (`v2`) -> aprobación SAT -> autorización SAT -> CFDI -> pago manual -> Excel. | Transiciones `200`/`201` hasta `LIQUIDADA` y descarga `.xlsx` válida. | Ciclo financiero completo y auditable. | OK |
| **PI-12** (`test_12`) | `RN-DIR-01.5`, `RN-SUP-01.2` | Avance físico real inferior al avance financiero solicitado. | Dictamen/envío con monto que excede `% físico real`. | Rechazo automático `HTTP 409 Conflict`. | Candado presupuestal preservado. | OK |
| **PI-13** (`test_13`) | `RF-DIR-01`, `RF-DIR-03` | Obra con movimientos financieros. | `GET /directivo/dashboard` y `/reporte-financiero/exportar?formato=pdf\|xlsx`. | JSON KPIs `200` y binarios `%PDF` / `PK` (`.xlsx`) válidos con auditoría. | Reportes ejecutivos auditados. | OK |
| **PI-14** (`test_14`) | `RF-SUP-05`, `RF-SUP-06`, `RNF-USA-03` | Concepto vencido y estimación en revisión > 10/15 días. | `GET /actividades-criticas` y `/obras/alertas-internas` por rol. | Alerta roja en concepto vencido y alertas escaladas por plazo/rol. | Alertas bajo demanda verificadas. | OK |
| **PI-15** (`test_15`) | `RF-ADM-07`, `RNF-USA-05` | Obra activa y directorio temporal `UPLOADS_DIR`. | Subida válida, descarga `FileResponse` y subida de `.exe` / `.js`. | Descarga `200` auditada; ejecutables rechazados con `HTTP 400`. | Repositorio libre de ejecutables. | OK |
| **PI-16** (`test_16`) | `RF-ADM-04` (v5.1), `RN-ADM-03.1` | Residente asignado a Obra A y no asignado a Obra B. | Alta/edición de contrato, póliza y anticipo en Obra A y en Obra B. | `201`/`200` en Obra A; `HTTP 403` en Obra B. | Permiso compartido con aislamiento por obra. | OK |
| **PI-17** (`test_17`) | `RF-ADM-08` | Catálogo `Cat_Tipo_Documento_Previo` sembrado. | Upload PDF en repositorio previo, consulta checklist 3 bloques y `DELETE` baja lógica. | Checklist actualizado, descarga `200`, baja lógica `activo=False` sin bloquear Nota #1. | Modo flexible del repositorio previo confirmado. | OK |
| **PI-18** (`test_18`) | `RF-ADM-03`, `RNF-SEG-03` | Asignaciones y relevo ejecutados. | `GET /obras/{id}/asignaciones` y `GET /auditoria`. | Distingue activas/históricas y expone `accion_nombre` legible. | Trazabilidad histórica íntegra. | OK |
| **PI-19** (`test_19`) | `RF-RES-05`, `RNF-SEG-05` | Estimaciones liquidadas y `AVISO_TERMINACION` con 6 fotos. | `POST /finiquito` (SAT) y petición `PATCH` con JWT `< 10 min`. | Obra=`FINIQUITADA`, Contrato=`FINIQUITADO` y cabecera `X-Refreshed-Token` emitida. | Cierre legal y refresco JWT verificados. | OK |
| **PI-20** (`test_20`) | Varios v5.1 | Obra abierta y borrador de estimación. | Edición de fechas con traslape, 3 decimales en reporte, doble `APERTURA`/`CIERRE`, tope 25 MB y reset password. | `400` en traslape/3 decimales; `409` en duplicado; `200` en reset auditado. | Reglas finas de v5.1 confirmadas. | OK |
| **PI-21** (`test_21`) | `RN-SUPT-01.6` | Obra con 2 conceptos ordinarios antes de Nota #1. | Verifica `clave_tipo_concepto=ORDINARIO`, `DELETE` por Supervisor (`403`), por Superintendente (`200`), firma `APERTURA` y `DELETE` post-apertura (`400`). | Elimina solo `Obra_Conceptos` antes de Nota #1; preserva `Cat_Conceptos_Maestro` y audita `ELIMINACION_CONCEPTO_OBRA`. | Borrado seguro y congelamiento post-apertura verificados. | OK |
| **PI-22** (`test_22`) | `RN-SUPT-03.8` | Obra con concepto ordinario (`10 + 5 adic.`) y extraordinario APU (`8`). | 7 combinaciones: `ORDINARIA`+ext (`400`), `ORDINARIA`>10 (`400`), `ORDINARIA`=10 (`201`), `ADICIONALES`+ext (`400`), `ADICIONALES`=5 (`201`), `EXTRAORDINARIA`+ord (`400`), `EXTRAORDINARIA`=4 (`201`). | Acepta solo combinaciones válidas y rechaza toda mezcla o sobrevolumen con `HTTP 400`. | Segregación estricta de conceptos por tipo de estimación. | OK |

---

## 5. Protocolo de Casos de Prueba Funcionales y de Aceptación (`CP-01` a `CP-12` — v5.1)

Complementando las pruebas unitarias (`PU-01` a `PU-12`) y las pruebas de integración (`PI-01` a `PI-22`), esta sección detalla los **12 casos de prueba funcionales punta a punta con pasos de ejecución numerados** para validación manual/operativa en navegador con los 5 roles semilla y los 3 servicios activos (`ADS_Api_Back`, `obra-publica-frontend` y `sat_mock_api`).

| Caso | Requerimientos Principales | Funcionalidad Validada | Estado |
| --- | --- | --- | --- |
| **CP-01** | `RF-ADM-01`, `RNF-SEG-06` | Gestión de cuentas de usuario, diccionario de correos y suspensión | Aprobada |
| **CP-02** | `RF-ADM-02`, `RF-ADM-03` | Rol único, asignación a obras, aislamiento y relevo operativo | Aprobada |
| **CP-03** | `RF-ADM-04`, `RF-ADM-08` | Alta de obra, contratos/pólizas (Admin/Residente) y repositorio previo | Aprobada |
| **CP-04** | `RF-SUPT-01`, `RN-SUPT-01.6` | Importación Excel `.xlsx` (`ORDINARIO`), edición y borrado pre-apertura | Aprobada |
| **CP-05** | `RF-SUP-03`, `RF-SUP-04` | Reporte diario (5 fotos, 2 decimales, sin retroceso) y pruebas de laboratorio | Aprobada |
| **CP-06** | `RF-SUPT-03`, `RN-SUPT-03.8` | Creación de estimaciones con correspondencia estricta por tipo y exportación Excel | Aprobada |
| **CP-07** | `RF-SUP-01`, `RF-SUP-06`, `RN-DIR-01.5` | Revisión técnica SAT, candado presupuestal `HTTP 409` y rechazo/subsanación | Aprobada |
| **CP-08** | `RF-RES-03`, `RF-SUPT-05`, `RF-RES-06` | Autorización de pago SAT, carga CFDI (`PDF`+`XML`) y liquidación manual | Aprobada |
| **CP-09** | `RF-RES-01`, `RF-BIT-01`, `RF-BIT-02` | Apertura, edición sin firmas, multifirma SAT, cierre e inalterabilidad | Aprobada |
| **CP-10** | `RF-RES-04`, `RF-RES-05` | Inyección de concepto extraordinario APU y emisión de Finiquito | Aprobada |
| **CP-11** | `RNF-SEG-01`, `RNF-SEG-04`, `RNF-SEG-05` | Seguridad: bcrypt 12r, JWT 20 min, refresco condicionado y bloqueo inmediato | Aprobada |
| **CP-12** | `RF-DIR-01/02/03`, `RNF-REN-01/03`, `RNF-USA-05` | Archivos 25 MB, bloqueo `.exe`/`.js`, paginación y tablero/exportación Directivo | Aprobada |

### CP-01: Gestión de cuentas de usuario y diccionario de correos
- **Requerimiento relacionado:** `RF-ADM-01`, `RNF-SEG-06`.
- **Objetivo:** Comprobar que el Administrador pueda registrar dominios autorizados, crear, modificar, restablecer contraseña y suspender lógicamente cuentas sin afectar el quórum mínimo.
- **Precondiciones:** Sesión activa como `ADMINISTRADOR`; al menos 2 cuentas de administrador activas para probar suspensión.
- **Datos de entrada:** Dominio autorizado en `Cat_Correos_Autorizados`; usuario nuevo con correo válido y RFC de 13 caracteres; cambio de nombre y acción de suspensión.
- **Pasos de ejecución:**
  1. Ingresar al módulo de Administración y registrar un dominio en Correos Autorizados.
  2. Crear un usuario operativo con correo perteneciente a dicho dominio y RFC válido.
  3. Consultar el usuario en el listado y modificar su nombre o restablecer su contraseña.
  4. Suspender lógicamente la cuenta recién creada.
  5. Intentar iniciar sesión o consumir un endpoint con la cuenta suspendida.
- **Resultado esperado:** Usuario creado y actualizado correctamente; la cuenta suspendida es rechazada con `HTTP 403` y cada evento queda en `Auditoria_Logs`.
- **Postcondiciones:** Cuenta con `activo = False` preservando historial referencial.
- **Resultado obtenido:** Validado en simulación operativa y `test_05`/`test_06`/`test_20`. — **Estado:** Aprobada.

### CP-02: Asignación de rol único, aislamiento por obra y relevo operativo
- **Requerimiento relacionado:** `RF-ADM-02`, `RF-ADM-03`, `RF-SYS-02`.
- **Objetivo:** Verificar que un usuario operativo solo opere en sus obras asignadas y que el relevo preserve la autoría histórica.
- **Precondiciones:** Existen al menos dos obras (`Obra A` y `Obra B`) y dos usuarios con rol `SUPERVISOR`.
- **Datos de entrada:** `Supervisor 1` asignado a `Obra A` (no a `Obra B`); `Supervisor 2` como suplente.
- **Pasos de ejecución:**
  1. Vincular `Supervisor 1` únicamente a `Obra A`.
  2. Ingresar como `Supervisor 1` y consultar el catálogo y bitácora de `Obra A`.
  3. Intentar acceder por URL/API a recursos de `Obra B`.
  4. Desde `ADMINISTRADOR`, desvincular a `Supervisor 1` y verificar transición a `ALERTA_VACANTE_OPERATIVA`.
  5. Ejecutar el relevo operativo asignando a `Supervisor 2`.
- **Resultado esperado:** Acceso permitido en `Obra A`, `HTTP 403` en `Obra B`, alerta de vacante al desvincular y restauración a `EN_EJECUCION` tras el relevo.
- **Postcondiciones:** `Obras_Asignaciones` registra fecha de corte del saliente y nueva vigencia del suplente.
- **Resultado obtenido:** Validado en simulación y `test_16`/`test_18`. — **Estado:** Aprobada.

### CP-03: Alta de obra, contratos/pólizas compartidos y repositorio previo al inicio
- **Requerimiento relacionado:** `RF-ADM-04` (v5.1), `RF-ADM-08`.
- **Objetivo:** Verificar el ciclo `EN_CONFIGURACION -> EN_EJECUCION`, la facultad compartida del Residente en contratos/pólizas y el modo flexible del Repositorio Previo.
- **Precondiciones:** Contratista activo y tríada operativa creada.
- **Datos de entrada:** Obra nueva, contrato PDF (<= 25 MB), póliza de fianza, anticipo por ejercicio fiscal y 1 documento previo PDF.
- **Pasos de ejecución:**
  1. Crear una obra nueva como `ADMINISTRADOR` y verificar estatus `EN_CONFIGURACION`.
  2. Asignar Residente, Supervisor y Superintendente.
  3. Ingresar como `RESIDENTE` asignado y registrar contrato, anticipo y póliza.
  4. Cargar un documento en el Repositorio Previo (bloque Planeación) y verificar el checklist visual.
  5. Verificar transición automática de la obra a `EN_EJECUCION` sin bloqueo por documentos previos faltantes.
- **Resultado esperado:** Obra activa en `EN_EJECUCION`, documento previo descargable y baja lógica funcional.
- **Postcondiciones:** Contrato, pólizas y repositorio previo persistidos y auditados.
- **Resultado obtenido:** Validado en simulación y `test_16`/`test_17`. — **Estado:** Aprobada.

### CP-04: Catálogo de conceptos — Importación Excel, edición y eliminación pre-apertura
- **Requerimiento relacionado:** `RF-SUPT-01`, `RN-SUPT-01.6`.
- **Objetivo:** Validar que la importación Excel clasifica los conceptos como `ORDINARIO` y que el Superintendente puede editarlos o eliminarlos únicamente antes de la Nota #1.
- **Precondiciones:** Obra configurada sin Nota #1 de `APERTURA` firmada; archivo presupuesto `.xlsx` válido.
- **Datos de entrada:** Archivo `Catalogos_201414.xlsx` con conceptos ordinarios.
- **Pasos de ejecución:**
  1. Ingresar como `SUPERINTENDENTE` a Catálogo de Conceptos e importar el archivo `.xlsx`.
  2. Verificar que cada concepto muestre etiqueta `ORDINARIO` y subtotales por partida correctos.
  3. Editar la cantidad o fechas programadas de un concepto ordinario.
  4. Eliminar un concepto ordinario desde la tabla y confirmar el diálogo.
  5. Firmar la Nota #1 de `APERTURA` como `RESIDENTE` e intentar eliminar otro concepto ordinario.
- **Resultado esperado:** Importación clasificada como `ORDINARIO`, edición y eliminación exitosas pre-apertura (`HTTP 200`), y bloqueo `HTTP 400` post-apertura preservando `Cat_Conceptos_Maestro`.
- **Postcondiciones:** Evento `ELIMINACION_CONCEPTO_OBRA` registrado en `Auditoria_Logs`.
- **Resultado obtenido:** Validado en `test_21` y frontend compilado. — **Estado:** Aprobada.

### CP-05: Reporte diario de supervisión (5 fotos) y control de calidad
- **Requerimiento relacionado:** `RF-SUP-03`, `RF-SUP-04`.
- **Objetivo:** Comprobar la exigencia de 5 fotografías, precisión de 2 decimales, no retroceso de avance físico y advertencia por prueba de laboratorio rechazada.
- **Precondiciones:** Obra en `EN_EJECUCION` con Nota #1 firmada; sesión de `SUPERVISOR`.
- **Datos de entrada:** Borrador con avance `15.123` (inválido), avance `15.50` con 4 fotos (inválido) y con 5 fotos (válido); ensayo PDF con dictamen `RECHAZADO`.
- **Pasos de ejecución:**
  1. Crear un reporte diario en `BORRADOR` y probar captura con 3 decimales (`15.123`).
  2. Corregir a `15.50`, adjuntar 4 fotografías e intentar enviar.
  3. Adjuntar la 5.ª fotografía, enviar (`ENVIADO`) y firmar vía `SatFirmaModal`.
  4. Crear reporte del día siguiente con porcentaje menor (`10.00`) e intentar enviar.
  5. Cargar una prueba de laboratorio PDF con dictamen `RECHAZADO`.
- **Resultado esperado:** Rechazo `HTTP 400` en 3 decimales, < 5 fotos y retroceso; generación de corte oficial en `Avances_Fisicos` al firmar; alerta amarilla visible por ensayo rechazado.
- **Postcondiciones:** Reporte inmutable (`FIRMADO`) y registro en `Avances_Fisicos`.
- **Resultado obtenido:** Validado en `test_10`, `test_14` y `test_20`. — **Estado:** Aprobada.

### CP-06: Estimaciones con correspondencia estricta por tipo y exportación Excel
- **Requerimiento relacionado:** `RF-SUPT-03`, `RN-SUPT-03.8`.
- **Objetivo:** Validar que `ORDINARIA` solo admita ordinarios, `CANTIDADES_ADICIONALES` solo adicionales autorizadas y `EXTRAORDINARIA` solo extraordinarios APU, y que el Excel se descargue desde FastAPI.
- **Precondiciones:** Obra con concepto ordinario, concepto con cantidad adicional autorizada, concepto extraordinario APU y reporte diario `FIRMADO` en el periodo.
- **Datos de entrada:** Borradores con combinaciones válidas e inválidas de tipo/concepto y retención por atraso opcional.
- **Pasos de ejecución:**
  1. Abrir el modal de nueva estimación como `SUPERINTENDENTE` y elegir `ORDINARIA`.
  2. Verificar que la tabla muestre únicamente conceptos ordinarios y guardar borrador.
  3. Cambiar a `CANTIDADES_ADICIONALES` y `EXTRAORDINARIA` verificando el filtrado dinámico y validando rechazo `HTTP 400` ante mezcla vía API.
  4. Descargar el archivo `.xlsx` oficial de la estimación desde el botón Exportar Excel.
  5. Enviar la estimación ordinaria a `EN_REVISION`.
- **Resultado esperado:** Mezclas rechazadas con `HTTP 400`, carátula calculada (`IVA 16%`, `SFP 0.5%`), descarga `.xlsx` en 2 hojas con fórmulas y transición a `EN_REVISION`.
- **Postcondiciones:** Estimación en `EN_REVISION` con `fecha_recepcion` registrada.
- **Resultado obtenido:** Validado en `test_11` y `test_22`. — **Estado:** Aprobada.

### CP-07: Revisión técnica del Supervisor, candado `HTTP 409` y subsanación
- **Requerimiento relacionado:** `RF-SUP-01`, `RF-SUP-06`, `RF-SUPT-06`, `RN-DIR-01.5`.
- **Objetivo:** Comprobar dictamen `RECHAZADA` con observaciones, subsanación (`version_subsanacion++`), dictamen `APROBADA` con firma SAT y candado presupuestal `HTTP 409`.
- **Precondiciones:** Estimación en `EN_REVISION`; `SUPERVISOR` asignado.
- **Datos de entrada:** Dictamen `RECHAZADA` con observación; corrección del Superintendente; intento de aprobar un monto cuyo porcentaje exceda el avance físico real.
- **Pasos de ejecución:**
  1. Ingresar como `SUPERVISOR` y dictaminar `RECHAZADA` con motivo técnico y firma SAT.
  2. Como `SUPERINTENDENTE`, editar la estimación rechazada (incluyendo fechas) y reenviar (`v2`).
  3. Intentar aprobar una estimación que supere el `% de avance físico real`.
  4. Ajustar dentro del límite físico y dictaminar `APROBADA` firmando en `SatFirmaModal`.
- **Resultado esperado:** Historial inmutable en `Revision_Estimaciones`, bloqueo `HTTP 409 Conflict` ante exceso presupuestal y cambio a `APROBADA` dentro del límite.
- **Postcondiciones:** Estimación `APROBADA` habilitada para el Residente.
- **Resultado obtenido:** Validado en `test_11` y `test_12`. — **Estado:** Aprobada.

### CP-08: Autorización de pago del Residente, CFDI y liquidación manual
- **Requerimiento relacionado:** `RF-RES-03`, `RF-SUPT-05`, `RF-RES-06`.
- **Objetivo:** Validar el flujo `APROBADA -> AUTORIZADA_PAGO -> CFDI -> LIQUIDADA`.
- **Precondiciones:** Estimación en estado `APROBADA`.
- **Datos de entrada:** Firma SAT del Residente; archivos CFDI `.pdf` y `.xml` (<= 25 MB c/u) con UUID único y monto exacto; referencia bancaria de pago manual.
- **Pasos de ejecución:**
  1. Como `RESIDENTE`, autorizar para pago firmando en `SatFirmaModal` y verificar estatus `AUTORIZADA_PAGO`.
  2. Como `SUPERINTENDENTE`, cargar CFDI con monto distinto (verificar rechazo `HTTP 400`) y luego con monto exacto.
  3. Como `RESIDENTE` (o `ADMINISTRADOR`), registrar el pago único manual con fecha y referencia.
  4. Verificar transición a `LIQUIDADA` y actualización del Avance Financiero Pagado.
- **Resultado esperado:** Cuadre exacto validado, pago bloqueado sin CFDI previo y liquidación registrada en `Estimaciones_Pagadas`.
- **Postcondiciones:** Estimación en estado terminal `LIQUIDADA`.
- **Resultado obtenido:** Validado en `test_11`. — **Estado:** Aprobada.

### CP-09: Multifirma electrónica en bitácora, cierre e inalterabilidad
- **Requerimiento relacionado:** `RF-RES-01`, `RF-BIT-01`, `RF-BIT-02`, `RNF-SEG-02`.
- **Objetivo:** Verificar edición previa a firma, multifirma con `sat_mock_api`, manejo de fallo `HTTP 502` y congelamiento definitivo tras `CIERRE`.
- **Precondiciones:** Obra en `EN_EJECUCION` con Nota #1 firmada.
- **Datos de entrada:** Nota operativa general, firma de 2 roles distintos, intento de segunda firma del mismo usuario y nota `CIERRE` del Residente.
- **Pasos de ejecución:**
  1. Crear una nota general (0 fotos mínimas) y editar su texto mientras tiene 0 firmas.
  2. Estampar la primera firma vía `SatFirmaModal` e intentar editar nuevamente la nota.
  3. Intentar volver a firmar con el mismo usuario y luego estampar la firma de un segundo perfil.
  4. Emitir y firmar nota `CIERRE` como `RESIDENTE` e intentar crear otra nota posterior.
- **Resultado esperado:** Edición `200` con 0 firmas, `403` tras 1.ª firma, `409` ante doble firma del mismo usuario y bloqueo irreversible `403` tras `CIERRE`.
- **Postcondiciones:** Sello SHA-256 persistido en `Bitacora_Notas_Firmas` y bitácora congelada.
- **Resultado obtenido:** Validado en `test_08` y `test_20`. — **Estado:** Aprobada.

### CP-10: Inyección de concepto extraordinario APU y emisión de Finiquito
- **Requerimiento relacionado:** `RF-RES-04`, `RF-RES-05`.
- **Objetivo:** Comprobar el alta de un concepto extraordinario con PDF APU y la consolidación final del Finiquito.
- **Precondiciones:** Obra abierta; para finiquito, todas las estimaciones en `LIQUIDADA` y nota `AVISO_TERMINACION` firmada con >= 6 fotos.
- **Datos de entrada:** PDF de dictamen APU (<= 25 MB), datos de concepto extraordinario y credenciales SAT del Residente.
- **Pasos de ejecución:**
  1. Como `RESIDENTE`, inyectar un concepto extraordinario adjuntando PDF APU y firmando vía SAT.
  2. Verificar que aparezca con etiqueta `EXTRAORDINARIO` y enlace descargable al APU.
  3. Intentar emitir Finiquito sin `AVISO_TERMINACION` de 6 fotos (verificar rechazo `HTTP 400`).
  4. Cumplir precondiciones y emitir Finiquito con firma SAT.
- **Resultado esperado:** Concepto extraordinario habilitado; Finiquito consolida montos y cierra `Obra = FINIQUITADA` y `Contrato = FINIQUITADO`.
- **Postcondiciones:** Resumen financiero de acta emitido y auditado.
- **Resultado obtenido:** Validado en `test_19` y `test_22`. — **Estado:** Aprobada.

### CP-11: Seguridad de contraseña, revalidación SAT y renovación condicionada de JWT
- **Requerimiento relacionado:** `RNF-SEG-01`, `RNF-SEG-04`, `RNF-SEG-05`.
- **Objetivo:** Comprobar almacenamiento seguro (`bcrypt` 12r), expiración JWT (20 min), cabecera `X-Refreshed-Token` y no cierre de sesión ante error `401` dentro de `SatFirmaModal`.
- **Precondiciones:** Usuario activo y sesión iniciada.
- **Datos de entrada:** Contraseña errónea dentro de `SatFirmaModal`; petición de escritura con JWT `< 10 min`; token expirado.
- **Pasos de ejecución:**
  1. Verificar en BD que `password_hash` inicia con `$2b$12$` (nunca texto plano).
  2. Ingresar una contraseña incorrecta en `SatFirmaModal` y comprobar que el error `401` se muestra inline sin cerrar la sesión (`skipAuthRedirect=true`).
  3. Ejecutar una operación `POST`/`PATCH` cuando resten < 10 min al JWT y verificar cabecera `X-Refreshed-Token`.
  4. Enviar una petición con un token expirado (> 20 min) y confirmar rechazo `HTTP 401`.
- **Resultado esperado:** Todos los controles de sesión, cifrado y revalidación responden exactamente conforme a `RNF-SEG-01`, `04` y `05`.
- **Postcondiciones:** Sesiones expiradas invalidadas y tokens renovados solo bajo umbral en escrituras.
- **Resultado obtenido:** Validado en `PU-03`–`PU-05`, `test_05` y `test_19`. — **Estado:** Aprobada.

### CP-12: Archivos 25 MB, bloqueo de ejecutables, paginación y reportes Directivo
- **Requerimiento relacionado:** `RF-DIR-01`, `RF-DIR-02`, `RF-DIR-03`, `RNF-REN-01`, `RNF-REN-03`, `RNF-USA-05`.
- **Objetivo:** Validar límites documentales (25 MB), rechazo de `.exe`/`.js`, paginación (20/100), solo lectura del Directivo y exportación PDF/Excel en memoria.
- **Precondiciones:** Sesión `DIRECTIVO` y sesión operativa con permiso de carga.
- **Datos de entrada:** Archivo PDF válido (<= 25 MB), archivo `.exe`/`.js`, archivo > 25 MB y solicitud de exportación PDF y Excel.
- **Pasos de ejecución:**
  1. Cargar un archivo permitido (<= 25 MB) y confirmar éxito y descarga segura `FileResponse`.
  2. Intentar subir un archivo `.exe` o `.js` y un archivo > 25 MB.
  3. Consultar bitácora y auditoría verificando paginación (`skip`, `limit` default 20 / máx. 100).
  4. Ingresar como `DIRECTIVO`, abrir tablero ejecutivo, intentar una escritura (`PATCH`/`POST`) y exportar reporte en PDF y Excel.
- **Resultado esperado:** Ejecutables y > 25 MB rechazados (`HTTP 400`), escritura del Directivo bloqueada (`HTTP 403`), tablero < 5 s y binarios PDF/Excel descargados con auditoría.
- **Postcondiciones:** Eventos de descarga registrados en `Auditoria_Logs`.
- **Resultado obtenido:** Validado en `PU-06`, `test_13`, `test_15` y `test_20`. — **Estado:** Aprobada.

---

## 6. Verificación Estática, Contratos OpenAPI y Frontend

| Nivel | Comando Ejecutado | Criterio de Aceptación | Resultado |
| --- | --- | --- | --- |
| Compilación Backend | `python -m compileall -q app tests` | 0 errores de sintaxis en los 35 módulos de `app/` y suites en `tests/`. | Aprobado (0 errores) |
| Contrato OpenAPI | Validación de `app.openapi()` | 100% de las rutas (`108/108`) declaran respuestas de error explícitas (`ErrorResponse`). | Aprobado (100%) |
| Pruebas Unitarias Puras | `python -m unittest tests/test_unitarias_dominio.py -v` | 12/12 pruebas en verde en < 2 s. | Aprobado (`12/12 OK`) |
| Pruebas de Integración | `python -m unittest tests/test_auditoria_v5.py -v` | 0 fallos ni errores en la suite integral (`test_01` a `test_22`). | Aprobado (`OK`) |
| Build y Lint Frontend | `npm run build` (`tsc -b && vite build`) y `npm run lint` (`oxlint`) | 0 errores de TypeScript, bundle productivo generado en `dist/` y 0 errores de lint. | Aprobado (0 errores) |

---

## 7. Cuadro de Validación del Protocolo de Pruebas

| Rol | Nombre y Cargo | Fecha y Firma |
| --- | --- | --- |
| Responsable de QA / Pruebas | [Nombre completo] | ______________________ / [Fecha] |
| Líder Técnico / Desarrollo | [Nombre completo] | ______________________ / [Fecha] |
| Validación del Área Requirente | [Nombre completo] | ______________________ / [Fecha] |
