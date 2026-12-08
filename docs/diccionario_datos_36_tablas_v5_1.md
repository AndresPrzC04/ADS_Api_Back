# ESPECIFICACIÓN TÉCNICA DE BASE DE DATOS — ESQUEMA OBRAS_DB.SQL

**Diccionario de Datos y Modelo Relacional (3NF — 36 Tablas)**  
Sistema de Administración y Control de Obras Públicas (ADS — v5.1)

| Campo | Valor |
| --- | --- |
| Esquema físico documentado | `Obras_db.sql` (36 tablas: 15 catálogos maestros y 21 tablas operativas) |
| Nivel de normalización | Tercera Forma Normal estricta (3NF: 1NF + 2NF + 3NF) |
| Entorno tecnológico | PostgreSQL 16, Python 3.11+ (FastAPI / SQLModel), despliegue Linux/Nginx |
| Marco normativo y funcional | LOPSRM, Reglamento de la LOPSRM y Expediente Técnico ADS v5.1 |

## 1. Introducción y Criterios de Normalización (3NF)

El presente documento detalla la estructura física, llaves e integridad declarativa del esquema relacional vigente `Obras_db.sql` (36 tablas sincronizadas al 100% con `app/models_base.py`), actualizado a la versión **v5.1** del Sistema ADS (incorporando la depuración de requisitos derogados —sin números generadores ni Gantt— y las nuevas entidades de catálogo maestro, multifirma de bitácora, incidentes, anticipos por ejercicio y repositorio previo al inicio):

- **Primera Forma Normal (1NF):** Todos los atributos son atómicos. En `Control_Calidad_Pruebas` se separa `valor_obtenido` de `id_estatus_dictamen`; en `Reporte_Diario_Supervision` los incidentes se extrajeron a `Reporte_Incidentes` y las fotografías a `Evidencia_Adjunta`.
- **Segunda Forma Normal (2NF):** Todas las entidades emplean clave primaria subrogada (`SERIAL`) o compartida 1:1 (`Estimaciones_Pagadas.id_estimacion`), reforzadas con restricciones `UNIQUE` compuestas sobre llaves naturales como `(id_obra, id_concepto_maestro)`, `(id_obra, id_tipo_estimacion, numero_estimacion)`, `(id_obra, consecutivo_nota)` y `(id_nota, id_usuario)`.
- **Tercera Forma Normal (3NF):** Se eliminaron dependencias transitivas y columnas redundantes: `Contratistas` separado de `Contratos`; jerarquía `Cat_Partidas -> Cat_Subpartidas -> Cat_Conceptos_Maestro -> Obra_Conceptos`; `Estimacion_Detalles` sin `id_obra` redundante; `Auditoria_Logs` sin `rol_obra` duplicado; estados centralizados en `Cat_Estatus(ambito, clave)`.
- **Trazabilidad y Multifirma:** `version_subsanacion` en `Estimaciones`, `version_revisada` en `Revision_Estimaciones` y tabla hija `Bitacora_Notas_Firmas` para multifirma auditable con sello SHA-256.
- **Restricciones CHECK en motor:** Validación nativa en PostgreSQL contra montos `<= 0`, fechas invertidas, porcentajes fuera de `[0, 100]`, regla XOR en `Evidencia_Adjunta` (nota de bitácora vs. reporte diario) y candado `CHECK (porcentaje_financiero_real <= porcentaje_fisico)` en `Avances_Fisicos`.

## 2. Catálogos Maestros del Sistema (Tablas 1 a 15)

Las siguientes 15 tablas almacenan catálogos institucionales, parámetros de operación, padrón de contratistas y diccionario de correos autorizados. Implementan baja lógica mediante `activo` (`RN-ADM-05.1`).

### 2.1. `Rol_Usuario` — Referencia: RF-ADM-02 (RN-ADM-02.1) / RF-SYS-02

Define los 5 perfiles únicos de acceso al sistema (cardinalidad 1:1 por usuario).

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_rol_usuario` | `SERIAL` | PK | Identificador único autoincremental de `Rol_Usuario`. |
| `nombre` | `VARCHAR(50)` | UNIQUE, NOT NULL | Denominación legible mostrada en interfaz de usuario y reportes. |
| `descripcion` | `VARCHAR(255)` | NULL | Descripción funcional o técnica detallada del registro. |
| `activo` | `BOOLEAN` | NOT NULL, DEFAULT TRUE | Indicador de baja lógica (`TRUE` = vigente, `FALSE` = inactivo sin afectar integridad histórica). |

### 2.2. `Cat_Estatus` — Referencia: RF-ADM-05 (RN-ADM-05.1)

Catálogo maestro unificado de estados operativos por ámbito (`OBRA`, `CONTRATO`, `ESTIMACION`, `REVISION`, `PAGO`, `REPORTE_DIARIO`, `INCIDENTE`, `CALIDAD`).

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_estatus` | `SERIAL` | PK | Estado operativo del ciclo de vida referenciado en `Cat_Estatus`. |
| `ambito` | `VARCHAR(30)` | NOT NULL | Dominio de aplicación del estatus (`OBRA`, `CONTRATO`, `ESTIMACION`, `REVISION`, `PAGO`, `REPORTE_DIARIO`, `INCIDENTE`, `CALIDAD`). |
| `clave` | `VARCHAR(50)` | NOT NULL | Código programático normalizado único en el catálogo. |
| `nombre` | `VARCHAR(100)` | NOT NULL | Denominación legible mostrada en interfaz de usuario y reportes. |
| `activo` | `BOOLEAN` | NOT NULL, DEFAULT TRUE | Indicador de baja lógica (`TRUE` = vigente, `FALSE` = inactivo sin afectar integridad histórica). |

**Restricciones DDL:** `uq_estatus_ambito_clave UNIQUE (ambito, clave)`

### 2.3. `Cat_Unidades_Medida` — Referencia: RF-ADM-05 (RN-ADM-05.1) / RF-SUPT-01

Estandariza las unidades físicas normalizadas utilizadas en el catálogo maestro y conceptos de obra.

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_unidad` | `SERIAL` | PK | Identificador único autoincremental de `Cat_Unidades_Medida`. |
| `clave` | `VARCHAR(20)` | UNIQUE, NOT NULL | Código programático normalizado único en el catálogo. |
| `nombre` | `VARCHAR(100)` | NOT NULL | Denominación legible mostrada en interfaz de usuario y reportes. |
| `activo` | `BOOLEAN` | NOT NULL, DEFAULT TRUE | Indicador de baja lógica (`TRUE` = vigente, `FALSE` = inactivo sin afectar integridad histórica). |

### 2.4. `Cat_Partidas` — Referencia: RF-SUPT-01 / 3NF

Catálogo normalizado de partidas presupuestales de alto nivel para agrupación y subtotales.

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_partida` | `SERIAL` | PK | Identificador único autoincremental de `Cat_Partidas`. |
| `nombre` | `VARCHAR(120)` | UNIQUE, NOT NULL | Denominación legible mostrada en interfaz de usuario y reportes. |
| `activo` | `BOOLEAN` | NOT NULL, DEFAULT TRUE | Indicador de baja lógica (`TRUE` = vigente, `FALSE` = inactivo sin afectar integridad histórica). |

### 2.5. `Cat_Subpartidas` — Referencia: RF-SUPT-01 / 3NF

Catálogo normalizado de subpartidas dependientes de `Cat_Partidas`, evitando redundancia textual.

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_subpartida` | `SERIAL` | PK | Identificador único autoincremental de `Cat_Subpartidas`. |
| `id_partida` | `INTEGER` | FK -> Cat_Partidas, NOT NULL | Llave foránea hacia `Cat_Partidas(id_partida)`. |
| `nombre` | `VARCHAR(120)` | NOT NULL | Denominación legible mostrada en interfaz de usuario y reportes. |
| `activo` | `BOOLEAN` | NOT NULL, DEFAULT TRUE | Indicador de baja lógica (`TRUE` = vigente, `FALSE` = inactivo sin afectar integridad histórica). |

**Restricciones DDL:** `uq_subpartida_por_partida UNIQUE (id_partida, nombre)`

### 2.6. `Cat_Tipo_Concepto` — Referencia: RF-SUPT-01 / RF-RES-04 (RN-RES-04.1)

Clasifica los conceptos de obra entre `ORDINARIO` (contrato base) y `EXTRAORDINARIO` (requiere dictamen APU).

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_tipo_concepto` | `SERIAL` | PK | Identificador único autoincremental de `Cat_Tipo_Concepto`. |
| `clave` | `VARCHAR(30)` | UNIQUE, NOT NULL | Código programático normalizado único en el catálogo. |
| `nombre` | `VARCHAR(100)` | NOT NULL | Denominación legible mostrada en interfaz de usuario y reportes. |
| `requiere_apu` | `BOOLEAN` | NOT NULL, DEFAULT FALSE | Si es `TRUE` (`EXTRAORDINARIO`), exige dictamen técnico y APU en PDF con firma SAT (`RF-RES-04`). |
| `activo` | `BOOLEAN` | NOT NULL, DEFAULT TRUE | Indicador de baja lógica (`TRUE` = vigente, `FALSE` = inactivo sin afectar integridad histórica). |

### 2.7. `Cat_Conceptos_Maestro` — Referencia: RF-SUPT-01 (RN-SUPT-01.2, RN-SUPT-01.4)

Tabulador general institucional de conceptos reutilizables entre múltiples obras (normalizado con subpartida y unidad).

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_concepto_maestro` | `SERIAL` | PK | Identificador único autoincremental de `Cat_Conceptos_Maestro`. |
| `id_subpartida` | `INTEGER` | FK -> Cat_Subpartidas, NOT NULL | Llave foránea hacia `Cat_Subpartidas(id_subpartida)`. |
| `id_unidad` | `INTEGER` | FK -> Cat_Unidades_Medida, NOT NULL | Llave foránea hacia `Cat_Unidades_Medida(id_unidad)`. |
| `clave_concepto` | `VARCHAR(100)` | UNIQUE, NOT NULL | Atributo `clave_concepto` de la entidad `Cat_Conceptos_Maestro`. |
| `descripcion` | `TEXT` | NOT NULL | Descripción funcional o técnica detallada del registro. |
| `precio_referencia` | `NUMERIC(15, 2)` | NULL | Precio unitario de referencia opcional en el tabulador maestro (`> 0`). |
| `activo` | `BOOLEAN` | NOT NULL, DEFAULT TRUE | Indicador de baja lógica (`TRUE` = vigente, `FALSE` = inactivo sin afectar integridad histórica). |

**Restricciones DDL:** `chk_precio_ref_positivo CHECK (precio_referencia IS NULL OR precio_referencia > 0)`

### 2.8. `Cat_Tipo_Estimacion` — Referencia: RF-SUPT-03 (RN-SUPT-03.1 a RN-SUPT-03.3, RN-SUPT-03.8)

Define las modalidades de estimación: `ORDINARIA`, `CANTIDADES_ADICIONALES` y `EXTRAORDINARIA`.

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_tipo_estimacion` | `SERIAL` | PK | Identificador único autoincremental de `Cat_Tipo_Estimacion`. |
| `clave` | `VARCHAR(40)` | UNIQUE, NOT NULL | Código programático normalizado único en el catálogo. |
| `nombre` | `VARCHAR(100)` | NOT NULL | Denominación legible mostrada en interfaz de usuario y reportes. |
| `descripcion` | `TEXT` | NULL | Descripción funcional o técnica detallada del registro. |
| `activo` | `BOOLEAN` | NOT NULL, DEFAULT TRUE | Indicador de baja lógica (`TRUE` = vigente, `FALSE` = inactivo sin afectar integridad histórica). |

### 2.9. `Cat_Tipo_Poliza` — Referencia: RF-ADM-04 / RF-ADM-05

Clasifica las garantías financieras obligatorias del contrato (`ANTICIPO`, `CUMPLIMIENTO`, `VICIOS_OCULTOS`).

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_tipo_poliza` | `SERIAL` | PK | Identificador único autoincremental de `Cat_Tipo_Poliza`. |
| `clave` | `VARCHAR(50)` | UNIQUE, NOT NULL | Código programático normalizado único en el catálogo. |
| `nombre` | `VARCHAR(100)` | NOT NULL | Denominación legible mostrada en interfaz de usuario y reportes. |
| `activo` | `BOOLEAN` | NOT NULL, DEFAULT TRUE | Indicador de baja lógica (`TRUE` = vigente, `FALSE` = inactivo sin afectar integridad histórica). |

### 2.10. `Cat_Tipo_Nota_Bitacora` — Referencia: RF-RES-01 / RF-RES-02 / RF-SUP-02 / RF-SUPT-04

Parametriza los tipos de asiento en bitácora, su rol exclusivo (si aplica) y el mínimo de fotografías exigidas (ej. 6 en `AVISO_TERMINACION`).

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_tipo_nota` | `SERIAL` | PK | Identificador único autoincremental de `Cat_Tipo_Nota_Bitacora`. |
| `clave` | `VARCHAR(50)` | UNIQUE, NOT NULL | Código programático normalizado único en el catálogo. |
| `nombre` | `VARCHAR(120)` | NOT NULL | Denominación legible mostrada en interfaz de usuario y reportes. |
| `id_rol_exclusivo` | `INTEGER` | FK -> Rol_Usuario, NULL | Si no es `NULL`, restringe la emisión del tipo de nota exclusivamente a dicho rol (ej. `APERTURA`/`CIERRE` solo `RESIDENTE`). |
| `min_imagenes` | `INTEGER` | NOT NULL, DEFAULT 0 | Mínimo de evidencias fotográficas requeridas antes de la primera firma (ej. 6 en `AVISO_TERMINACION`, 0 en notas generales). |
| `activo` | `BOOLEAN` | NOT NULL, DEFAULT TRUE | Indicador de baja lógica (`TRUE` = vigente, `FALSE` = inactivo sin afectar integridad histórica). |

### 2.11. `Cat_Tipo_Ensayo` — Referencia: RF-SUP-04 (RN-SUP-04.1)

Catálogo técnico de pruebas de laboratorio y control de calidad con su norma oficial de referencia.

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_tipo_ensayo` | `SERIAL` | PK | Identificador único autoincremental de `Cat_Tipo_Ensayo`. |
| `clave` | `VARCHAR(40)` | UNIQUE, NOT NULL | Código programático normalizado único en el catálogo. |
| `nombre` | `VARCHAR(150)` | NOT NULL | Denominación legible mostrada en interfaz de usuario y reportes. |
| `norma_referencia` | `VARCHAR(100)` | NULL | Norma oficial mexicana o internacional aplicable al ensayo (ej. `NMX-C-416-ONNCCE`). |
| `activo` | `BOOLEAN` | NOT NULL, DEFAULT TRUE | Indicador de baja lógica (`TRUE` = vigente, `FALSE` = inactivo sin afectar integridad histórica). |

### 2.12. `Cat_Tipo_Documento_Previo` — Referencia: RF-ADM-08 (RN-ADM-08.1 — v5.1)

Clasifica los documentos del Repositorio Previo al Inicio en 3 bloques (`PLANEACION`, `CONTRATACION`, `INICIO_OPERATIVO`).

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_tipo_doc` | `SERIAL` | PK | Identificador único autoincremental de `Cat_Tipo_Documento_Previo`. |
| `clave` | `VARCHAR(60)` | UNIQUE, NOT NULL | Código programático normalizado único en el catálogo. |
| `nombre` | `VARCHAR(150)` | NOT NULL | Denominación legible mostrada en interfaz de usuario y reportes. |
| `bloque` | `VARCHAR(40)` | NOT NULL | Etapa normativa del documento previo: `PLANEACION`, `CONTRATACION` o `INICIO_OPERATIVO`. |
| `obligatorio_recomendado` | `BOOLEAN` | NOT NULL, DEFAULT TRUE | Indica si el documento es recomendado en la lista de verificación flexible (`RF-ADM-08`). |
| `activo` | `BOOLEAN` | NOT NULL, DEFAULT TRUE | Indicador de baja lógica (`TRUE` = vigente, `FALSE` = inactivo sin afectar integridad histórica). |

**Restricciones DDL:** `chk_bloque_tipo_doc_previo CHECK (bloque IN ('PLANEACION', 'CONTRATACION', 'INICIO_OPERATIVO'))`

### 2.13. `Tipo_Accion` — Referencia: RF-ADM-05 / RNF-SEG-03

Taxonomía de eventos auditables registrados en la bitácora inmutable `Auditoria_Logs`.

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_accion` | `SERIAL` | PK | Identificador único autoincremental de `Tipo_Accion`. |
| `tipo_accion` | `VARCHAR(100)` | NOT NULL | Categoría macro del evento auditable (`SEGURIDAD`, `CREACION`, `FIRMA`, `AUTORIZACION`, `RELEVO`, `CATALOGO`, etc.). |
| `accion_ejecutada` | `VARCHAR(255)` | UNIQUE, NOT NULL | Identificador único y legible de la acción ejecutada por el backend. |
| `descripcion` | `TEXT` | NULL | Descripción funcional o técnica detallada del registro. |
| `activo` | `BOOLEAN` | NOT NULL, DEFAULT TRUE | Indicador de baja lógica (`TRUE` = vigente, `FALSE` = inactivo sin afectar integridad histórica). |

### 2.14. `Contratistas` — Referencia: 3NF / RF-ADM-01 / RF-ADM-04

Padrón de empresas contratistas separado de `Contratos` para eliminar la dependencia transitiva `RFC -> Razón Social`.

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_contratista` | `SERIAL` | PK | Identificador único autoincremental de `Contratistas`. |
| `rfc` | `VARCHAR(13)` | UNIQUE, NOT NULL | Registro Federal de Contribuyentes único (12 caracteres persona moral, 13 persona física; obligatorio para firmantes). |
| `razon_social` | `VARCHAR(255)` | NOT NULL | Denominación o razón social legal completa de la empresa contratista. |
| `registro_iva` | `VARCHAR(100)` | NULL | Atributo `registro_iva` de la entidad `Contratistas`. |
| `registro_cmic` | `VARCHAR(100)` | NULL | Atributo `registro_cmic` de la entidad `Contratistas`. |
| `registro_padron` | `VARCHAR(100)` | NULL | Atributo `registro_padron` de la entidad `Contratistas`. |
| `activo` | `BOOLEAN` | NOT NULL, DEFAULT TRUE | Indicador de baja lógica (`TRUE` = vigente, `FALSE` = inactivo sin afectar integridad histórica). |

### 2.15. `Cat_Correos_Autorizados` — Referencia: RF-ADM-01 (RN-ADM-01.8 a RN-ADM-01.11) / RNF-SEG-06

Diccionario de dominios institucionales y correos empresariales vigentes autorizados para alta/edición de usuarios.

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_correo_autorizado` | `SERIAL` | PK | Identificador único autoincremental de `Cat_Correos_Autorizados`. |
| `id_contratista` | `INTEGER` | FK -> Contratistas, NULL | Llave foránea hacia `Contratistas(id_contratista)`. |
| `tipo_registro` | `VARCHAR(20)` | NOT NULL | Tipo de entrada en el diccionario autorizado: `DOMINIO` o `CORREO`. |
| `valor` | `VARCHAR(150)` | UNIQUE, NOT NULL | Dominio institucional (ej. `dependencia.gob.mx`) o correo empresarial autorizado. |
| `activo` | `BOOLEAN` | NOT NULL, DEFAULT TRUE | Indicador de baja lógica (`TRUE` = vigente, `FALSE` = inactivo sin afectar integridad histórica). |

**Restricciones DDL:** `chk_tipo_registro_correo CHECK (tipo_registro IN ('DOMINIO', 'CORREO'))`

## 3. Tablas Operativas y Transaccionales (Tablas 16 a 36)

Las siguientes 21 entidades soportan identidad, obras, asignaciones, contratos, anticipos, pólizas, conceptos por obra, estimaciones, revisión técnica, CFDI, pagos, supervisión diaria, avances físicos, bitácora multifirma, calidad, auditoría y documentos previos al inicio.

### 3.1. `Usuarios` — Referencia: RF-ADM-01 / RF-ADM-02 / RNF-SEG-01

Almacena identidad, rol único (1:1), RFC obligatorio para firmantes, hash bcrypt (12 rondas) y estado de activación lógica.

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_usuario` | `SERIAL` | PK | Usuario responsable o autor vinculado al registro. |
| `id_rol_usuario` | `INTEGER` | FK -> Rol_Usuario, NOT NULL | Llave foránea hacia `Rol_Usuario(id_rol_usuario)`. |
| `nombre_completo` | `VARCHAR(255)` | NOT NULL | Atributo `nombre_completo` de la entidad `Usuarios`. |
| `correo` | `VARCHAR(150)` | UNIQUE, NOT NULL | Atributo `correo` de la entidad `Usuarios`. |
| `rfc` | `VARCHAR(13)` | UNIQUE, NULL | Registro Federal de Contribuyentes único (12 caracteres persona moral, 13 persona física; obligatorio para firmantes). |
| `password_hash` | `VARCHAR(255)` | NOT NULL | Contraseña encriptada mediante `bcrypt` con factor de costo de 12 rondas (`RNF-SEG-01`). |
| `firma_electronica` | `VARCHAR(255)` | NULL | Campo reservado/legado opcional (la firma activa se sella vía `FirmaExternaProvider` / SAT). |
| `activo` | `BOOLEAN` | NOT NULL, DEFAULT TRUE | Indicador de baja lógica (`TRUE` = vigente, `FALSE` = inactivo sin afectar integridad histórica). |

**Restricciones DDL:** `chk_usuario_rfc_longitud CHECK (rfc IS NULL OR char_length(rfc) BETWEEN 12 AND 13)`

### 3.2. `Obras` — Referencia: RF-ADM-04 (RN-ADM-04.1 a RN-ADM-04.5) / RF-ADM-06

Entidad raíz de cada proyecto de obra pública con presupuesto autorizado, ubicación, fechas contractuales y estatus operativo.

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_obra` | `SERIAL` | PK | Obra pública a la que pertenece el registro. |
| `id_estatus` | `INTEGER` | FK -> Cat_Estatus, NOT NULL | Estado operativo del ciclo de vida referenciado en `Cat_Estatus`. |
| `nombre_obra` | `VARCHAR(255)` | NOT NULL | Atributo `nombre_obra` de la entidad `Obras`. |
| `lugar_obra` | `VARCHAR(255)` | NULL | Atributo `lugar_obra` de la entidad `Obras`. |
| `presupuesto_total` | `NUMERIC(15, 2)` | NOT NULL | Techo presupuestal autorizado de la obra (`> 0`), congelado tras la Nota #1 de Apertura. |
| `fecha_inicio` | `DATE` | NOT NULL | Fecha contractual de inicio de trabajos. |
| `fecha_fin` | `DATE` | NOT NULL | Fecha contractual de terminación (`>= fecha_inicio`, no recalendarizable automáticamente en v5.1). |

**Restricciones DDL:** `chk_presupuesto_obra_positivo CHECK (presupuesto_total > 0)` | `chk_fechas_obra CHECK (fecha_fin >= fecha_inicio)`

### 3.3. `Obras_Asignaciones` — Referencia: RF-ADM-03 (RN-ADM-03.1 a RN-ADM-03.7) / RF-SYS-02

Tabla puente (N:M) que vincula personal operativo (1 Residente, 1 Supervisor, 1 Superintendente activos por obra) y conserva historial de relevos.

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_asignacion` | `SERIAL` | PK | Identificador único autoincremental de `Obras_Asignaciones`. |
| `id_usuario` | `INTEGER` | FK -> Usuarios, NOT NULL | Usuario responsable o autor vinculado al registro. |
| `id_obra` | `INTEGER` | FK -> Obras, NOT NULL | Obra pública a la que pertenece el registro. |
| `fecha_inicio_asignacion` | `DATE` | NOT NULL | Fecha desde la cual el usuario operativo ejerce facultades activas en la obra. |
| `fecha_fin_asignacion` | `DATE` | NULL | Fecha de término o corte por relevo (`NULL` mientras la asignación esté vigente). |

**Restricciones DDL:** `chk_fechas_asignacion CHECK (fecha_fin_asignacion IS NULL OR fecha_fin_asignacion >= fecha_inicio_asignacion)`

### 3.4. `Contratos` — Referencia: 3NF / RF-ADM-04 (v5.1) / RF-RES-05

Formaliza el instrumento legal 1:1 con la obra, montos contratados, adendums y ruta al PDF del contrato.

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_contrato` | `SERIAL` | PK | Identificador único autoincremental de `Contratos`. |
| `id_obra` | `INTEGER` | FK -> Obras, UNIQUE, NOT NULL | Obra pública a la que pertenece el registro. |
| `id_contratista` | `INTEGER` | FK -> Contratistas, NOT NULL | Llave foránea hacia `Contratistas(id_contratista)`. |
| `id_estatus` | `INTEGER` | FK -> Cat_Estatus, NOT NULL | Estado operativo del ciclo de vida referenciado en `Cat_Estatus`. |
| `numero_contrato` | `VARCHAR(100)` | UNIQUE, NOT NULL | Folio legal único del contrato de obra pública. |
| `fecha_contrato` | `DATE` | NULL | Atributo `fecha_contrato` de la entidad `Contratos`. |
| `numero_adendum` | `VARCHAR(100)` | NULL | Atributo `numero_adendum` de la entidad `Contratos`. |
| `fecha_adendum` | `DATE` | NULL | Atributo `fecha_adendum` de la entidad `Contratos`. |
| `monto_contrato` | `NUMERIC(15, 2)` | NOT NULL | Importe total pactado en el contrato (`> 0`). |
| `monto_anticipo` | `NUMERIC(15, 2)` | NOT NULL, DEFAULT 0.00 | Importe del anticipo otorgado (`0 <= monto_anticipo <= monto_contrato` o `> 0` por ejercicio). |
| `archivo_contrato` | `VARCHAR(255)` | NULL | Ruta relativa al PDF digitalizado del contrato (<= 25 MB). |

**Restricciones DDL:** `chk_monto_contrato_positivo CHECK (monto_contrato > 0)` | `chk_monto_anticipo_rango CHECK (monto_anticipo >= 0 AND monto_anticipo <= monto_contrato)`

### 3.5. `Contrato_Anticipos` — Referencia: 3NF / RF-ADM-04 / RF-SUPT-03 (RN-SUPT-03.7)

Desglosa los anticipos contractuales por ejercicio fiscal y su fracción por defecto de amortización `[0, 1]`.

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_anticipo` | `SERIAL` | PK | Identificador único autoincremental de `Contrato_Anticipos`. |
| `id_contrato` | `INTEGER` | FK -> Contratos, NOT NULL | Llave foránea hacia `Contratos(id_contrato)`. |
| `ejercicio_fiscal` | `INTEGER` | NOT NULL | Año fiscal del anticipo (`>= 2000`, único por contrato). |
| `monto_anticipo` | `NUMERIC(15, 2)` | NOT NULL | Importe del anticipo otorgado (`0 <= monto_anticipo <= monto_contrato` o `> 0` por ejercicio). |
| `porcentaje_amortizacion_default` | `NUMERIC(5, 4)` | NOT NULL, DEFAULT 0.1000 | Fracción decimal de amortización sugerida en rango `[0.0000, 1.0000]`. |

**Restricciones DDL:** `uq_anticipo_contrato_anio UNIQUE (id_contrato, ejercicio_fiscal)` | `chk_ejercicio_fiscal_min CHECK (ejercicio_fiscal >= 2000)` | `chk_contrato_anticipo_positivo CHECK (monto_anticipo > 0)` | `chk_pct_amort_default_rango CHECK (porcentaje_amortizacion_default >= 0 AND porcentaje_amortizacion_default <= 1)`

### 3.6. `Polizas` — Referencia: RF-ADM-04 (v5.1) / RF-ADM-07

Registra las pólizas de fianza vinculadas al contrato, vigencias y respaldo digital PDF.

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_poliza` | `SERIAL` | PK | Identificador único autoincremental de `Polizas`. |
| `id_contrato` | `INTEGER` | FK -> Contratos, NOT NULL | Llave foránea hacia `Contratos(id_contrato)`. |
| `id_tipo_poliza` | `INTEGER` | FK -> Cat_Tipo_Poliza, NOT NULL | Llave foránea hacia `Cat_Tipo_Poliza(id_tipo_poliza)`. |
| `numero_poliza` | `VARCHAR(100)` | UNIQUE, NOT NULL | Folio único emitido por la institución afianzadora. |
| `fecha_emision` | `DATE` | NULL | Atributo `fecha_emision` de la entidad `Polizas`. |
| `fecha_vencimiento` | `DATE` | NOT NULL | Fecha límite de vigencia de la póliza de fianza. |
| `archivo_poliza` | `VARCHAR(255)` | NOT NULL | Ruta relativa al PDF de la póliza digitalizada (<= 25 MB). |

### 3.7. `Obra_Conceptos` — Referencia: RF-SUPT-01 (RN-SUPT-01.1 a RN-SUPT-01.6) / RF-SUPT-02 / RF-RES-04

Tabla asociativa 3NF entre `Obras` y `Cat_Conceptos_Maestro` con cantidades presupuestadas/adicionales, P.U., fechas programadas y dictamen APU.

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_obra_concepto` | `SERIAL` | PK | Identificador único autoincremental de `Obra_Conceptos`. |
| `id_obra` | `INTEGER` | FK -> Obras, NOT NULL | Obra pública a la que pertenece el registro. |
| `id_concepto_maestro` | `INTEGER` | FK -> Cat_Conceptos_Maestro, NOT NULL | Llave foránea hacia `Cat_Conceptos_Maestro(id_concepto_maestro)`. |
| `id_tipo_concepto` | `INTEGER` | FK -> Cat_Tipo_Concepto, NOT NULL | Llave foránea hacia `Cat_Tipo_Concepto(id_tipo_concepto)`. |
| `cantidad_presupuestada` | `NUMERIC(15, 2)` | NOT NULL, DEFAULT 0.00 | Volumen original contratado para el concepto (`>= 0`). |
| `cantidad_adicional_autorizada` | `NUMERIC(15, 2)` | NOT NULL, DEFAULT 0.00 | Volumen excedente autorizado por el Residente mediante nota `AUTORIZACION_ADICIONALES` (`>= 0`). |
| `precio_unitario` | `NUMERIC(15, 2)` | NOT NULL | Precio unitario pactado (`> 0`), congelado tras la Nota #1 de Apertura (`RN-SUPT-01.3`). |
| `fecha_inicio_programada` | `DATE` | NULL | Fecha programada de inicio del concepto alineada al plazo contractual (`RF-SUPT-02`). |
| `fecha_fin_programada` | `DATE` | NULL | Fecha programada de término del concepto (`>= fecha_inicio_programada`). |
| `dictamen_apu_url` | `VARCHAR(255)` | NULL | Ruta relativa al PDF del dictamen técnico y APU (obligatorio en conceptos extraordinarios, `RF-RES-04`). |
| `autorizado_por_residente` | `BOOLEAN` | NOT NULL, DEFAULT TRUE | Bandera de autorización del concepto en catálogo (el tipo oficial se determina por `id_tipo_concepto`). |

**Restricciones DDL:** `uq_concepto_maestro_por_obra UNIQUE (id_obra, id_concepto_maestro)` | `chk_cant_presupuestada CHECK (cantidad_presupuestada >= 0)` | `chk_cant_adicional CHECK (cantidad_adicional_autorizada >= 0)` | `chk_precio_unitario_positivo CHECK (precio_unitario > 0)` | `chk_fechas_programadas_concepto CHECK (fecha_inicio_programada IS NULL OR fecha_fin_programada IS NULL OR fecha_fin_programada >= fecha_inicio_programada)`

### 3.8. `Estimaciones` — Referencia: RF-SUPT-03 (RN-SUPT-03.1 a RN-SUPT-03.8) / RF-SUPT-06 / RF-SUPT-07

Carátula financiera de cada estimación con numeración independiente por tipo, versión de subsanación, IVA 16%, SFP 0.5%, amortización y retención opcional.

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_estimacion` | `SERIAL` | PK | Identificador único autoincremental de `Estimaciones`. |
| `id_obra` | `INTEGER` | FK -> Obras, NOT NULL | Obra pública a la que pertenece el registro. |
| `id_superintendente` | `INTEGER` | FK -> Usuarios, NOT NULL | Llave foránea hacia `Usuarios(id_usuario)`. |
| `id_tipo_estimacion` | `INTEGER` | FK -> Cat_Tipo_Estimacion, NOT NULL | Llave foránea hacia `Cat_Tipo_Estimacion(id_tipo_estimacion)`. |
| `id_estatus` | `INTEGER` | FK -> Cat_Estatus, NOT NULL | Estado operativo del ciclo de vida referenciado en `Cat_Estatus`. |
| `numero_estimacion` | `INTEGER` | NOT NULL | Consecutivo secuencial (`1..n`) independiente por obra y tipo de estimación. |
| `version_subsanacion` | `INTEGER` | NOT NULL, DEFAULT 1 | Contador incremental de iteraciones de corrección tras dictámenes `RECHAZADA` (`>= 1`). |
| `periodo_inicio` | `DATE` | NOT NULL | Fecha inicial del corte estimado (sin traslape en ordinarias, editable en borrador/rechazada). |
| `periodo_fin` | `DATE` | NOT NULL | Fecha final del corte estimado (`>= periodo_inicio`, respaldado por reporte diario `FIRMADO`). |
| `fecha_presentacion` | `DATE` | NOT NULL, DEFAULT CURRENT_DATE | Atributo `fecha_presentacion` de la entidad `Estimaciones`. |
| `monto_bruto` | `NUMERIC(15, 2)` | NOT NULL, DEFAULT 0.00 | Suma de `cantidad_estimada * precio_unitario` de los detalles de la estimación. |
| `monto_amortizacion` | `NUMERIC(15, 2)` | NOT NULL, DEFAULT 0.00 | Importe de amortización de anticipo aplicado en la carátula. |
| `iva` | `NUMERIC(15, 2)` | NOT NULL, DEFAULT 0.00 | Impuesto al Valor Agregado calculado automáticamente: `(monto_bruto - monto_amortizacion) * 16%`. |
| `retencion_atraso` | `NUMERIC(15, 2)` | NOT NULL, DEFAULT 0.00 | Retención opcional capturada manualmente (`>= 0`, sin cálculo automático en v5.1). |
| `retencion_sfp` | `NUMERIC(15, 2)` | NOT NULL, DEFAULT 0.00 | Derecho de inspección y vigilancia SFP calculado automáticamente: `monto_bruto * 0.5%`. |
| `monto_neto` | `NUMERIC(15, 2)` | NOT NULL, DEFAULT 0.00 | Importe líquido resultante: `monto_bruto - monto_amortizacion + iva - retencion_sfp - retencion_atraso`. |

**Restricciones DDL:** `uq_numero_estimacion_obra_tipo UNIQUE (id_obra, id_tipo_estimacion, numero_estimacion)` | `chk_numero_estimacion_positivo CHECK (numero_estimacion > 0)` | `chk_version_subsanacion_min CHECK (version_subsanacion >= 1)` | `chk_periodo_estimacion CHECK (periodo_fin >= periodo_inicio)` | `chk_iva_no_negativo CHECK (iva >= 0)` | `chk_retencion_atraso_no_negativa CHECK (retencion_atraso >= 0)` | `chk_retencion_sfp_no_negativa CHECK (retencion_sfp >= 0)`

### 3.9. `Estimacion_Detalles` — Referencia: 3NF / RF-SUPT-03 (RN-SUPT-03.5, RN-SUPT-03.8)

Desglose por concepto estimado (reemplaza el enfoque antiguo de números generadores), garantizando control estricto de saldos acumulados.

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_estimacion_detalle` | `SERIAL` | PK | Identificador único autoincremental de `Estimacion_Detalles`. |
| `id_estimacion` | `INTEGER` | FK -> Estimaciones, NOT NULL | Llave foránea hacia `Estimaciones(id_estimacion)`. |
| `id_obra_concepto` | `INTEGER` | FK -> Obra_Conceptos, NOT NULL | Llave foránea hacia `Obra_Conceptos(id_obra_concepto)`. |
| `cantidad_estimada` | `NUMERIC(15, 2)` | NOT NULL | Volumen ejecutado estimado para el concepto (`> 0`, sujeto a tope y correspondencia `RN-SUPT-03.8`). |

**Restricciones DDL:** `uq_detalle_estimacion_concepto UNIQUE (id_estimacion, id_obra_concepto)` | `chk_cant_estimada_pos CHECK (cantidad_estimada > 0)`

### 3.10. `Revision_Estimaciones` — Referencia: RF-SUP-01 / RF-SUP-06 / RF-RES-03

Historial inmutable de dictámenes del Supervisor por versión, fecha de recepción (plazo 15 días), motivo de rechazo y sello SAT.

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_revision` | `SERIAL` | PK | Identificador único autoincremental de `Revision_Estimaciones`. |
| `id_estimacion` | `INTEGER` | FK -> Estimaciones, NOT NULL | Llave foránea hacia `Estimaciones(id_estimacion)`. |
| `id_supervisor` | `INTEGER` | FK -> Usuarios, NOT NULL | Llave foránea hacia `Usuarios(id_usuario)`. |
| `id_estatus_revision` | `INTEGER` | FK -> Cat_Estatus, NOT NULL | Llave foránea hacia `Cat_Estatus(id_estatus)`. |
| `version_revisada` | `INTEGER` | NOT NULL, DEFAULT 1 | Versión de la estimación evaluada en este dictamen (único por estimación). |
| `fecha_recepcion` | `DATE` | NOT NULL, DEFAULT CURRENT_DATE | Fecha de envío a revisión que detona el contador normativo de 15 días naturales (`RF-SUP-06`). |
| `fecha_autorizacion` | `DATE` | NULL | Atributo `fecha_autorizacion` de la entidad `Revision_Estimaciones`. |
| `observaciones_rechazo` | `TEXT` | NULL | Motivo técnico obligatorio cuando el Supervisor dicta `RECHAZADA`. |
| `monto_autorizado_neto` | `NUMERIC(15, 2)` | NOT NULL, DEFAULT 0.00 | Importe neto avalado por el Supervisor para autorización y cuadre exacto de CFDI. |
| `sello_firma_supervisor` | `VARCHAR(255)` | NULL | Sello criptográfico SHA-256 del dictamen emitido vía `sat_mock_api`. |

**Restricciones DDL:** `uq_revision_estimacion_version UNIQUE (id_estimacion, version_revisada)` | `chk_version_revisada_rev CHECK (version_revisada >= 1)`

### 3.11. `Facturacion_Estimacion` — Referencia: RF-SUPT-05 (RN-SUPT-05.1, RN-SUPT-05.2)

Comprobante fiscal CFDI 1:1 con la estimación (`PDF` + `XML` <= 25 MB c/u, UUID único y cuadre exacto contra monto autorizado).

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_factura` | `SERIAL` | PK | Identificador único autoincremental de `Facturacion_Estimacion`. |
| `id_estimacion` | `INTEGER` | FK -> Estimaciones, UNIQUE, NOT NULL | Llave foránea hacia `Estimaciones(id_estimacion)`. |
| `folio_fiscal` | `VARCHAR(100)` | UNIQUE, NOT NULL | UUID fiscal único e irrepetible del CFDI (`RN-SUPT-05.1`). |
| `monto_factura` | `NUMERIC(15, 2)` | NOT NULL | Monto total del comprobante CFDI; debe cuadrar exactamente con el neto autorizado (`RN-SUPT-05.2`). |
| `ruta_pdf` | `VARCHAR(255)` | NOT NULL | Ruta relativa al archivo PDF del CFDI (<= 25 MB). |
| `ruta_xml` | `VARCHAR(255)` | NOT NULL | Ruta relativa al archivo XML estructurado del CFDI (<= 25 MB). |
| `fecha_carga` | `TIMESTAMP` | NOT NULL, DEFAULT CURRENT_TIMESTAMP | Marca de tiempo UTC de carga del archivo en el servidor. |

**Restricciones DDL:** `chk_monto_factura_positivo CHECK (monto_factura > 0)`

### 3.12. `Estimaciones_Pagadas` — Referencia: 3NF / RF-RES-06 (RN-RES-06.1, RN-RES-06.2)

Registro manual de liquidación en pago único (relación 1:1 con PK compartida `id_estimacion`) alimentando Avance Financiero Pagado.

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_estimacion` | `INTEGER` | PK, FK -> Estimaciones | Llave foránea hacia `Estimaciones(id_estimacion)`. |
| `id_estatus_pago` | `INTEGER` | FK -> Cat_Estatus, NOT NULL | Llave foránea hacia `Cat_Estatus(id_estatus)`. |
| `folio_estimacion` | `VARCHAR(100)` | UNIQUE, NOT NULL | Referencia bancaria o folio presupuestal único de la liquidación manual. |
| `monto_pagado` | `NUMERIC(15, 2)` | NOT NULL | Importe liquidado en pago único manual (`RF-RES-06`); alimenta Avance Financiero Pagado. |
| `fecha_pago` | `DATE` | NOT NULL | Fecha efectiva de liquidación registrada por Residente o Administrador. |

**Restricciones DDL:** `chk_monto_pagado_positivo CHECK (monto_pagado > 0)`

### 3.13. `Reporte_Diario_Supervision` — Referencia: RF-SUP-03 (RN-SUP-03.1 a RN-SUP-03.5)

Reporte diario de campo con clima, horas de lluvia, recursos, avance físico (máx. 2 decimales sin retroceso), flujo `BORRADOR -> ENVIADO -> FIRMADO` y sello SAT.

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_reporte` | `SERIAL` | PK | Referencia al reporte diario de supervisión (en `Evidencia_Adjunta`, XOR con `id_nota`). |
| `id_obra` | `INTEGER` | FK -> Obras, NOT NULL | Obra pública a la que pertenece el registro. |
| `id_supervisor` | `INTEGER` | FK -> Usuarios, NOT NULL | Llave foránea hacia `Usuarios(id_usuario)`. |
| `id_estatus_reporte` | `INTEGER` | FK -> Cat_Estatus, NOT NULL | Llave foránea hacia `Cat_Estatus(id_estatus)`. |
| `fecha_reporte` | `DATE` | NOT NULL | Día natural supervisado (único por obra, `RN-SUP-03.1`). |
| `actividades_realizadas` | `TEXT` | NULL | Atributo `actividades_realizadas` de la entidad `Reporte_Diario_Supervision`. |
| `clima` | `VARCHAR(20)` | NULL | Condición climatológica controlada: `SOLEADO`, `NUBLADO`, `LLUVIOSO` o `TORMENTA`. |
| `horas_lluvia` | `NUMERIC(4, 2)` | NOT NULL, DEFAULT 0.00 | Horas de precipitación registradas en la jornada (`0.00` a `24.00`). |
| `maquinaria_cantidad` | `INTEGER` | NOT NULL, DEFAULT 0 | Atributo `maquinaria_cantidad` de la entidad `Reporte_Diario_Supervision`. |
| `equipo_cantidad` | `INTEGER` | NOT NULL, DEFAULT 0 | Atributo `equipo_cantidad` de la entidad `Reporte_Diario_Supervision`. |
| `personal_cantidad` | `INTEGER` | NOT NULL, DEFAULT 0 | Atributo `personal_cantidad` de la entidad `Reporte_Diario_Supervision`. |
| `porcentaje_avance_reportado` | `NUMERIC(5, 2)` | NULL | Porcentaje de avance físico acumulado (máx. 2 decimales, progresivo sin retroceso `RN-SUP-03.5`). |
| `sello_digital` | `VARCHAR(255)` | NULL | Sello criptográfico SHA-256 devuelto por el proveedor externo de firma (`sat_mock_api`). |
| `fecha_envio` | `TIMESTAMP` | NULL | Atributo `fecha_envio` de la entidad `Reporte_Diario_Supervision`. |
| `fecha_firma` | `TIMESTAMP` | NULL | Atributo `fecha_firma` de la entidad `Reporte_Diario_Supervision`. |

**Restricciones DDL:** `uq_reporte_diario_obra_fecha UNIQUE (id_obra, fecha_reporte)` | `chk_clima_reporte CHECK (clima IS NULL OR clima IN ('SOLEADO', 'NUBLADO', 'LLUVIOSO', 'TORMENTA'))` | `chk_horas_lluvia CHECK (horas_lluvia >= 0 AND horas_lluvia <= 24)` | `chk_maquinaria_no_negativa CHECK (maquinaria_cantidad >= 0)` | `chk_equipo_no_negativo CHECK (equipo_cantidad >= 0)` | `chk_personal_no_negativo CHECK (personal_cantidad >= 0)` | `chk_porcentaje_avance_rango CHECK (porcentaje_avance_reportado IS NULL OR (porcentaje_avance_reportado >= 0 AND porcentaje_avance_reportado <= 100))`

### 3.14. `Reporte_Incidentes` — Referencia: 3NF / RF-SUP-03 (RN-SUP-03.2)

Incidentes de campo asociados al reporte diario con semáforo de seguimiento (`CREADO`, `EMITIDO`, `ATENDIDO`).

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_incidente` | `SERIAL` | PK | Identificador único autoincremental de `Reporte_Incidentes`. |
| `id_reporte` | `INTEGER` | FK -> Reporte_Diario_Supervision, NOT NULL | Referencia al reporte diario de supervisión (en `Evidencia_Adjunta`, XOR con `id_nota`). |
| `id_estatus_incidente` | `INTEGER` | FK -> Cat_Estatus, NOT NULL | Llave foránea hacia `Cat_Estatus(id_estatus)`. |
| `suceso` | `TEXT` | NOT NULL | Descripción técnica del incidente ocurrido durante la jornada de supervisión. |
| `accion_solucion` | `TEXT` | NULL | Medida correctiva o seguimiento aplicado al incidente. |

### 3.15. `Avances_Fisicos` — Referencia: RF-DIR-01 (RN-DIR-01.3, RN-DIR-01.5) / RF-SUP-03

Cortes oficiales de avance físico y financiero real con candado DDL `CHECK (porcentaje_financiero_real <= porcentaje_fisico)`.

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_avance` | `SERIAL` | PK | Identificador único autoincremental de `Avances_Fisicos`. |
| `id_obra` | `INTEGER` | FK -> Obras, NOT NULL | Obra pública a la que pertenece el registro. |
| `id_reporte` | `INTEGER` | FK -> Reporte_Diario_Supervision, NULL | Referencia al reporte diario de supervisión (en `Evidencia_Adjunta`, XOR con `id_nota`). |
| `fecha_corte` | `DATE` | NOT NULL | Atributo `fecha_corte` de la entidad `Avances_Fisicos`. |
| `porcentaje_fisico` | `NUMERIC(5, 2)` | NOT NULL, DEFAULT 0.00 | Avance físico real oficial acumulado (`0.00` a `100.00`) generado al firmar reporte diario. |
| `porcentaje_financiero_real` | `NUMERIC(5, 2)` | NOT NULL, DEFAULT 0.00 | Avance financiero real acumulado (`<= porcentaje_fisico` por candado DDL y `HTTP 409`). |

**Restricciones DDL:** `chk_candado_fisico_financiero CHECK (porcentaje_financiero_real <= porcentaje_fisico)` | `chk_fisico_rango CHECK (porcentaje_fisico >= 0 AND porcentaje_fisico <= 100)` | `chk_fin_rango CHECK (porcentaje_financiero_real >= 0 AND porcentaje_financiero_real <= 100)`

### 3.16. `Bitacora_Notas` — Referencia: RF-RES-01 / RF-RES-02 / RF-SUP-02 / RF-SUPT-04 / RF-BIT-01

Libro electrónico consecutivo e inmutable de obra; editable solo con 0 firmas y congelado irreversiblemente tras nota `CIERRE`.

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_nota` | `SERIAL` | PK | Referencia a la nota de bitácora (mutuamente excluyente con `id_reporte` en `Evidencia_Adjunta`). |
| `id_obra` | `INTEGER` | FK -> Obras, NOT NULL | Obra pública a la que pertenece el registro. |
| `id_usuario` | `INTEGER` | FK -> Usuarios, NOT NULL | Usuario responsable o autor vinculado al registro. |
| `id_tipo_nota` | `INTEGER` | FK -> Cat_Tipo_Nota_Bitacora, NOT NULL | Llave foránea hacia `Cat_Tipo_Nota_Bitacora(id_tipo_nota)`. |
| `consecutivo_nota` | `INTEGER` | NOT NULL | Folio secuencial inmutable por obra (`1` reservado para `APERTURA`). |
| `asunto` | `VARCHAR(255)` | NOT NULL | Atributo `asunto` de la entidad `Bitacora_Notas`. |
| `descripcion` | `TEXT` | NOT NULL | Descripción funcional o técnica detallada del registro. |
| `fecha_registro` | `TIMESTAMP` | NOT NULL, DEFAULT CURRENT_TIMESTAMP | Atributo `fecha_registro` de la entidad `Bitacora_Notas`. |
| `firmada` | `BOOLEAN` | NOT NULL, DEFAULT FALSE | Indica si la nota ya cuenta con al menos una firma SAT (activa inmutabilidad `HTTP 403`). |
| `sello_digital` | `VARCHAR(255)` | NULL | Sello criptográfico SHA-256 devuelto por el proveedor externo de firma (`sat_mock_api`). |

**Restricciones DDL:** `uq_consecutivo_bitacora_obra UNIQUE (id_obra, consecutivo_nota)` | `chk_consecutivo_nota_min CHECK (consecutivo_nota >= 1)`

### 3.17. `Bitacora_Notas_Firmas` — Referencia: 3NF / RF-BIT-01 / RF-BIT-02

Multifirma electrónica auditable (máx. 1 firma por usuario y nota) almacenando sello SHA-256 emitido por `sat_mock_api`.

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_firma` | `SERIAL` | PK | Identificador único autoincremental de `Bitacora_Notas_Firmas`. |
| `id_nota` | `INTEGER` | FK -> Bitacora_Notas, NOT NULL, ON DELETE RESTRICT | Referencia a la nota de bitácora (mutuamente excluyente con `id_reporte` en `Evidencia_Adjunta`). |
| `id_usuario` | `INTEGER` | FK -> Usuarios, NOT NULL, ON DELETE RESTRICT | Usuario responsable o autor vinculado al registro. |
| `fecha_firma` | `TIMESTAMP` | NOT NULL, DEFAULT CURRENT_TIMESTAMP | Atributo `fecha_firma` de la entidad `Bitacora_Notas_Firmas`. |
| `sello_digital` | `VARCHAR(255)` | NOT NULL | Sello criptográfico SHA-256 devuelto por el proveedor externo de firma (`sat_mock_api`). |

**Restricciones DDL:** `uq_bitacora_nota_usuario_firma UNIQUE (id_nota, id_usuario)`

### 3.18. `Evidencia_Adjunta` — Referencia: RF-SUP-03 / RF-SUPT-04 / RNF-REN-01

Evidencias fotográficas (<= 25 MB, máx. 6 por lote) con restricción XOR exclusiva entre `Bitacora_Notas` y `Reporte_Diario_Supervision`.

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_evidencia` | `SERIAL` | PK | Identificador único autoincremental de `Evidencia_Adjunta`. |
| `id_nota` | `INTEGER` | FK -> Bitacora_Notas, NULL | Referencia a la nota de bitácora (mutuamente excluyente con `id_reporte` en `Evidencia_Adjunta`). |
| `id_reporte` | `INTEGER` | FK -> Reporte_Diario_Supervision, NULL | Referencia al reporte diario de supervisión (en `Evidencia_Adjunta`, XOR con `id_nota`). |
| `ruta_archivo` | `VARCHAR(255)` | NOT NULL | Ruta relativa segura dentro de `./uploads/` con nombre aleatorio UUID (máx. 25 MB). |
| `descripcion_pie_foto` | `VARCHAR(255)` | NULL | Atributo `descripcion_pie_foto` de la entidad `Evidencia_Adjunta`. |
| `fecha_carga` | `TIMESTAMP` | NOT NULL, DEFAULT CURRENT_TIMESTAMP | Marca de tiempo UTC de carga del archivo en el servidor. |

**Restricciones DDL:** `chk_evidencia_origen_unico CHECK ((id_nota IS NOT NULL AND id_reporte IS NULL) OR (id_nota IS NULL AND id_reporte IS NOT NULL))`

### 3.19. `Control_Calidad_Pruebas` — Referencia: RF-SUP-04 (RN-SUP-04.1, RN-SUP-04.2) / 1NF y 3NF

Ensayos de laboratorio vinculados a `Obra_Conceptos`, separando medición atómica (`valor_obtenido`) del dictamen (`id_estatus_dictamen`).

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_prueba` | `SERIAL` | PK | Identificador único autoincremental de `Control_Calidad_Pruebas`. |
| `id_obra_concepto` | `INTEGER` | FK -> Obra_Conceptos, NOT NULL | Llave foránea hacia `Obra_Conceptos(id_obra_concepto)`. |
| `id_tipo_ensayo` | `INTEGER` | FK -> Cat_Tipo_Ensayo, NOT NULL | Llave foránea hacia `Cat_Tipo_Ensayo(id_tipo_ensayo)`. |
| `id_estatus_dictamen` | `INTEGER` | FK -> Cat_Estatus, NOT NULL | Llave foránea hacia `Cat_Estatus(id_estatus)`. |
| `fecha_muestreo` | `DATE` | NOT NULL | Atributo `fecha_muestreo` de la entidad `Control_Calidad_Pruebas`. |
| `valor_obtenido` | `VARCHAR(100)` | NOT NULL | Medición atómica obtenida en laboratorio (1NF, ej. `96.4%`, `255 kg/cm2`). |
| `url_reporte_laboratorio` | `VARCHAR(255)` | NOT NULL | Ruta relativa al informe PDF emitido por el laboratorio (<= 25 MB). |

### 3.20. `Auditoria_Logs` — Referencia: RNF-SEG-03 / RF-ADM-01 / RF-ADM-03 / RF-DIR-03

Pista inmutable de auditoría con usuario, obra opcional, acción normalizada (`Tipo_Accion`), IP origen y marcas de tiempo UTC (retención >= 5 años).

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_log` | `SERIAL` | PK | Identificador único autoincremental de `Auditoria_Logs`. |
| `id_obra` | `INTEGER` | FK -> Obras, NULL | Obra pública a la que pertenece el registro. |
| `id_usuario` | `INTEGER` | FK -> Usuarios, NOT NULL | Usuario responsable o autor vinculado al registro. |
| `id_accion` | `INTEGER` | FK -> Tipo_Accion, NOT NULL | Llave foránea hacia `Tipo_Accion(id_accion)`. |
| `ip_origen` | `VARCHAR(45)` | NULL | Dirección IPv4/IPv6 del cliente desde donde se originó la transacción auditable. |
| `fecha_inicio` | `TIMESTAMP` | NOT NULL, DEFAULT CURRENT_TIMESTAMP | Fecha contractual de inicio de trabajos. |
| `fecha_cierre` | `TIMESTAMP` | NOT NULL, DEFAULT CURRENT_TIMESTAMP | Atributo `fecha_cierre` de la entidad `Auditoria_Logs`. |

### 3.21. `Obra_Documentos_Previos` — Referencia: RF-ADM-08 (RN-ADM-08.1 — v5.1)

Repositorio flexible de documentos previos al inicio cargados por Administrador o Residente asignado con baja lógica (`activo`).

| Columna | Tipo de Dato | Llaves / Restricciones | Descripción y Regla de Negocio |
| --- | --- | --- | --- |
| `id_doc_previo` | `SERIAL` | PK | Identificador único autoincremental de `Obra_Documentos_Previos`. |
| `id_obra` | `INTEGER` | FK -> Obras, NOT NULL, ON DELETE RESTRICT | Obra pública a la que pertenece el registro. |
| `id_tipo_doc` | `INTEGER` | FK -> Cat_Tipo_Documento_Previo, NOT NULL, ON DELETE RESTRICT | Llave foránea hacia `Cat_Tipo_Documento_Previo(id_tipo_doc)`. |
| `id_usuario_carga` | `INTEGER` | FK -> Usuarios, NOT NULL, ON DELETE RESTRICT | Llave foránea hacia `Usuarios(id_usuario)`. |
| `nombre_original` | `VARCHAR(255)` | NOT NULL | Nombre original sanitizado del documento cargado en el repositorio previo. |
| `ruta_archivo` | `VARCHAR(255)` | NOT NULL | Ruta relativa segura dentro de `./uploads/` con nombre aleatorio UUID (máx. 25 MB). |
| `observaciones` | `TEXT` | NULL | Atributo `observaciones` de la entidad `Obra_Documentos_Previos`. |
| `fecha_carga` | `TIMESTAMP` | NOT NULL, DEFAULT CURRENT_TIMESTAMP | Marca de tiempo UTC de carga del archivo en el servidor. |
| `activo` | `BOOLEAN` | NOT NULL, DEFAULT TRUE | Indicador de baja lógica (`TRUE` = vigente, `FALSE` = inactivo sin afectar integridad histórica). |

## 4. Notas de Implementación en Backend y PostgreSQL (v5.1)

- **Control de versiones y correspondencia de estimaciones (`RN-SUPT-03.8`, `RF-SUPT-06`):** `uq_numero_estimacion_obra_tipo UNIQUE (id_obra, id_tipo_estimacion, numero_estimacion)` permite numeración independiente para `ORDINARIA`, `CANTIDADES_ADICIONALES` y `EXTRAORDINARIA`; la capa de negocio impide mezclar tipos de concepto (`HTTP 400`) y preserva cada dictamen en `Revision_Estimaciones`.
- **Índices explícitos en llaves foráneas (`RNF-REN-02`, `RNF-REN-03`):** `Obras_db.sql` crea índices B-Tree dedicados sobre las llaves foráneas y claves de búsqueda principales (`ix_obra_conceptos_id_obra`, `ix_estimaciones_id_obra`, `ix_bitacora_notas_id_obra`, `ix_reporte_diario_supervision_id_obra`, `ix_obra_documentos_previos_id_obra`, entre otros) garantizando consultas paginadas (default 20, máx. 100) por debajo de 2 s.
- **Baja lógica, quórum y borrado controlado (`RN-ADM-01.3`, `RN-SUPT-01.6`):** Usuarios y catálogos nunca se eliminan físicamente. Excepcionalmente, `Obra_Conceptos` admite borrado controlado de conceptos ordinarios antes de la Nota #1 de Apertura y sin referencias en `Estimacion_Detalles` ni `Control_Calidad_Pruebas`, dejando intacto `Cat_Conceptos_Maestro` y registrando `ELIMINACION_CONCEPTO_OBRA` en `Auditoria_Logs`.
- **Almacenamiento, zona horaria y respaldos (`RNF-REN-01`, `RNF-SEG-05`, `RNF-DIS-01`):** Tope unificado de **25 MB por archivo** (máx. 6 archivos / 150 MB por lote) con bloqueo de ejecutables, marcas de tiempo en UTC, expiración JWT de 20 min con renovación condicionada (`X-Refreshed-Token`) y respaldo diario automatizado con `pg_dump` (`scripts/backup_db.sh` / `.ps1`).
