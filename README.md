# Obras_API (`ADS_Api_Back`)

Backend REST del **Sistema Administrador de Obras Públicas** construido con **FastAPI + SQLModel + PostgreSQL** (esquema normalizado en 3NF estricta de 34 tablas) y microservicio simulador de firma electrónica SAT (`sat_mock_api`).

---

## 1. Requisitos previos

- Python 3.12+ (entorno virtual `venv`)
- PostgreSQL 15+ (con herramientas `pg_dump`, `pg_restore` y `psql` en el `PATH`)
- Node.js 18+ / npm (para el frontend React)

---

## 2. Configuración inicial

1. Copia `.env.example` a `.env` y ajusta credenciales y rutas:

```env
DATABASE_URL=postgresql+psycopg://postgres:<PASSWORD>@localhost:5432/obras
SECRET_KEY=<CLAVE_SECRETA_SEGURA>
SAT_API_URL=http://127.0.0.1:8002
UPLOADS_DIR=./uploads
CORS_ORIGINS=http://localhost:5173,http://127.0.0.1:5173
```

> **CORS en red local (`RNF-REN-04` / `RNF-USA-04`):** además de los orígenes declarados en `CORS_ORIGINS`, `app/main.py` habilita automáticamente mediante expresión regular el acceso con credenciales desde direcciones privadas RFC1918 (`localhost`, `127.0.0.1`, `192.168.x.x`, `10.x.x.x`, `172.16-31.x.x`) en el puerto `:5173`, sin abrir `*`.

2. Instala dependencias y carga catálogos iniciales:

```bash
pip install -r requirements.txt
python -m app.core.seed
```

---

## 3. Arranque de los 3 servicios en red local (LAN)

Abre **3 terminales** independientes (o usa servicios gestionados en el host servidor):

1. **Microservicio simulador SAT (servicio independiente en `../sat_mock_api`, puerto `8002`)** — desde su propia carpeta/venv `../sat_mock_api`:
   ```bash
   uvicorn main:app --host 127.0.0.1 --port 8002
   # Si corre en otro equipo de la red local, usa --host 0.0.0.0 y apunta SAT_API_URL en ADS_Api_Back/.env a http://<IP_SAT>:8002
   ```

2. **Backend principal `Obras_API` (puerto `8000`)** — desde `ADS_Api_Back` (con `SAT_API_URL` configurado en `.env`):
   ```bash
   uvicorn app.main:app --host 0.0.0.0 --port 8000
   ```

3. **Frontend React + Vite (puerto `5173`)** — desde la carpeta del frontend (configurando previamente `VITE_API_URL=http://<IP_LOCAL>:8000/api/v1` en `.env`):
   ```bash
   npm run dev -- --host
   ```

Con esto, cualquier equipo en la misma red local podrá acceder desde el navegador a `http://<IP_LOCAL>:5173` (asegúrate de permitir los puertos TCP `5173` y `8000` en el firewall del equipo servidor; `8002` puede quedar en `127.0.0.1` si `sat_mock_api` corre en el mismo host que `Obras_API`).

---

## 4. Respaldo diario y recuperación de PostgreSQL (`RNF-DIS-01`)

Objetivos operativos: **RPO ≤ 24 horas** (respaldo diario automatizado) y **RTO ≤ 4 horas**.

### Generar respaldo manual o programado

- **Windows (PowerShell):**
  ```powershell
  .\scripts\backup_db.ps1
  # Opcional en SQL plano:
  .\scripts\backup_db.ps1 -PlainSql
  ```
- **Linux / macOS (Bash):**
  ```bash
  chmod +x scripts/backup_db.sh
  ./scripts/backup_db.sh
  ```

Los respaldos fechados se guardan en `./backups/` (excluido en `.gitignore`). Programa una ejecución diaria fuera de horario laboral mediante **Programador de tareas (Windows)** o **cron (Linux)**:

```cron
0 2 * * * /ruta/a/ADS_Api_Back/scripts/backup_db.sh >> /ruta/a/ADS_Api_Back/backups/backup.log 2>&1
```

> **Importante:** respalda también la carpeta `./uploads/` junto con los dumps de PostgreSQL para preservar los documentos físicos del expediente (`RF-ADM-07`).

### Restauración

Cada ejecución del script imprime el comando exacto de restauración. Ejemplo estándar:

```bash
# Formato custom (.dump):
pg_restore --clean --if-exists --no-owner --no-acl --dbname="postgresql://postgres:<PASSWORD>@localhost:5432/obras" backups/obras_backup_YYYYMMDD_HHMMSS.dump

# Formato SQL plano (.sql):
psql "postgresql://postgres:<PASSWORD>@localhost:5432/obras" -f backups/obras_backup_YYYYMMDD_HHMMSS.sql
```

---

## 5. Recuperación ante reinicio de FastAPI (`RNF-DIS-02`)

1. Verifica que PostgreSQL esté activo y accesible (`pg_isready -h localhost -p 5432`).
2. Verifica que el microservicio independiente `sat_mock_api` esté arriba (`GET http://127.0.0.1:8002/health`). Si cayó, reinícialo desde su propia carpeta/venv (`../sat_mock_api`):
   ```bash
   uvicorn main:app --host 127.0.0.1 --port 8002
   ```
3. Reinicia el backend principal:
   ```bash
   uvicorn app.main:app --host 0.0.0.0 --port 8000
   ```
   - El evento `lifespan` ejecuta `init_db()` de manera idempotente sin alterar datos existentes.
   - Los estados persistentes (obras, estimaciones, firmas electrónicas y logs de auditoría) permanecen íntegros en PostgreSQL y los archivos físicos en `UPLOADS_DIR`.
4. Comprueba disponibilidad en `GET http://<IP_LOCAL>:8000/` (`{"estatus": "activo", ...}`).
