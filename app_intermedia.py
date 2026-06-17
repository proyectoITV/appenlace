import os
from typing import List, Optional
from urllib.parse import quote_plus
from fastapi import FastAPI, Request, Header, HTTPException, status, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import create_engine, text
from datetime import datetime
# Importamos la librería para cargar el archivo .env
from dotenv import load_dotenv
from pydantic import BaseModel, Field

# Cargamos las variables de entorno desde el archivo .env
load_dotenv()

app = FastAPI(title="API Intermedia - Puente SQL Server Seguro")

# ------------------------------------------------------------------
# CONFIGURACIÓN SEGURA DE CONEXIÓN (Leyendo desde el entorno)
# ------------------------------------------------------------------
DRIVER = os.getenv("DB_DRIVER", "ODBC Driver 17 for SQL Server").strip()
SERVER = os.getenv("DB_SERVER", "").strip()
DATABASE = os.getenv("DB_DATABASE", "").strip()
USER = os.getenv("DB_USER", "").strip()
PASSWORD = os.getenv("DB_PASSWORD", "").strip()

# Validamos que no falte ninguna credencial crítica antes de arrancar
if not all([SERVER, DATABASE, USER, PASSWORD]):
    raise RuntimeError("ERROR: Faltan credenciales de base de datos en el archivo .env")

DATABASE_URL = (
    "mssql+pyodbc://"
    f"{quote_plus(USER)}:{quote_plus(PASSWORD)}@{SERVER}/{DATABASE}"
    f"?driver={quote_plus(DRIVER)}"
    "&TrustServerCertificate=yes"
)

# Creamos el engine global
engine = create_engine(
    DATABASE_URL, 
    pool_pre_ping=True, 
    pool_size=10, 
    max_overflow=20
)

INTERMEDIA_API_KEY = os.getenv("INTERMEDIA_API_KEY")

def get_engine():
    return engine


def validar_api_key(x_api_key: Optional[str] = Header(None)) -> Optional[str]:
    if INTERMEDIA_API_KEY and x_api_key != INTERMEDIA_API_KEY:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="API key inválida",
        )
    return x_api_key


class BuscarSolicitudLoteRequest(BaseModel):
    idcolonia: int
    idmunicipio: int
    manzana: str = Field(default="", max_length=10)
    lote: str = Field(default="", max_length=10)
    seccion: str = Field(default="", max_length=10)
    fila: str = Field(default="", max_length=10)


class NuevaContratacionRequest(BaseModel):
    idlote: Optional[int]
    manzana: str = Field(default="", max_length=10)
    lote: str = Field(default="", max_length=10)
    nombre: str
    paterno: str
    materno: Optional[str] = Field(default="", max_length=50)
    contrato: Optional[str] = None
    usuario_sistema: Optional[str] = Field(default="Admin_Sincro", max_length=50)
    fecha_movimiento: Optional[str] = None


# --- FUNCIÓN EXTRAÍDA DE LA CLASE ---
# --- FUNCIÓN EXTRAÍDA DE LA CLASE (CORREGIDA PARA INCLUIR NÚMERO DE ESCRITURA) ---
def buscar_solicitud_por_lote(payload: BuscarSolicitudLoteRequest) -> List[dict]:
    query = text("""
        SELECT TOP 100
            l.IdLote AS idlote,
            l.Manzana AS manzana,
            l.Lote AS lote,
            l.Seccion AS seccion,
            l.Fila AS fila,
            -- 1. Evaluamos si hay un trámite de escritura activo y NO cancelado
            CASE 
                WHEN me.NumEscritura IS NOT NULL AND ISNULL(me.Cancelado, 0) = 0 THEN 'EN ESCRITURACIÓN'
                ELSE CAST(s.EstatusSol AS VARCHAR(50))
            END AS Estatus_Final,
            sol.Nombre AS Nombre,
            sol.Paterno AS Paterno,
            sol.Materno AS Materno,
            -- 2. Evaluamos el contrato
            CASE 
                WHEN c.IdLote IS NULL OR ISNULL(c.Cancelado, 0) = 1 THEN NULL
                ELSE l.NumContrato 
            END AS Contrato,
            -- 3. EXTRAEMOS EL NÚMERO DE ESCRITURA (Si está cancelado o no existe, mandamos NULL)
            CASE 
                WHEN me.Cancelado = 1 THEN NULL
                ELSE me.NumEscritura
            END AS NumEscritura
        FROM Lotes l
        LEFT JOIN solicitudes s
            ON s.IdPrograma = l.IdPrograma
            AND s.IdDelegacion = l.IdDelegacion
            AND s.Folio = l.Folio
        LEFT JOIN Solicitantes sol
            ON sol.IdSolicitante = s.IdSolicitante
        -- Vinculamos MovEscrituras asegurando que no esté cancelado
        LEFT JOIN MovEscrituras me
            ON me.idlote = l.IdLote 
            AND ISNULL(me.Cancelado, 0) = 0
        -- Vinculamos la tabla Contratos directamente por el IdLote
        LEFT JOIN Contratos c
            ON c.IdLote = l.IdLote
            AND ISNULL(c.Cancelado, 0) = 0
        WHERE ISNULL(l.IdMunicipio, 0) = :idmunicipio
            AND ISNULL(l.IdColonia, 0) = :idcolonia
            AND ISNULL(l.Manzana, '') = :manzana
            AND ISNULL(l.Lote, '') = :lote
            AND ISNULL(l.Seccion, '') = :seccion
            AND ISNULL(l.Fila, '') = :fila
    """)
    try:
        with get_engine().connect() as conn:
            result = conn.execute(query, payload.model_dump())
            rows = result.mappings().all()
            return [dict(row) for row in rows]
    except Exception as exc:
        print(f"SQL SEARCH ERROR: {exc}")
        raise RuntimeError(f"No se pudo consultar SQL Server: {exc}") from exc

@app.post("/buscar-solicitud-por-lote")
async def buscar_solicitud(payload: BuscarSolicitudLoteRequest, x_api_key: Optional[str] = Depends(validar_api_key)):
    try:
        resultados = buscar_solicitud_por_lote(payload)
    except Exception as exc:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "codigo": "ERROR_DB",
                "mensaje": "No se pudo conectar a la base de datos SQL Server.",
                "detalle": str(exc),
                "datos": [],
                "resultados": []
            },
        )

    if not resultados:
        return {"codigo": "NO_EXISTE", "mensaje": "Lote no encontrado.", "datos": [], "resultados": []}

    estatus_solicitud = resultados[0].get("Estatus_Final")
    contrato_lote = resultados[0].get("Contrato")

    if estatus_solicitud == "EN ESCRITURACIÓN":
        return {
            "codigo": "ESCRITURA",
            "mensaje": "Este lote ya cuenta con un trámite de escritura activo.",
            "datos": resultados,
            "resultados": resultados
        }
    
    elif estatus_solicitud == "CONTRATADO" or (contrato_lote and str(contrato_lote).strip() != ""):
        for r in resultados:
            if not r.get("Estatus_Final"):
                r["Estatus_Final"] = "CONTRATADO"
                
        return {
            "codigo": "CONTRATADO",
            "mensaje": "Lote con contrato activo (pendiente de escriturar).",
            "datos": resultados,
            "resultados": resultados
        }
        
    else:
        return {
            "codigo": "DISPONIBLE",
            "mensaje": "Lote disponible para contratación.",
            "datos": resultados,
            "resultados": resultados
        }


@app.get("/api/ping")
async def ping():
    try:
        with get_engine().connect() as conn:
            conn.execute(text("SELECT 1"))
        return {"status": "online", "mensaje": "Conexión exitosa con el puente intermedio"}
    except Exception as exc:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"status": "error", "mensaje": "No se pudo conectar a SQL Server", "detalle": str(exc)}
        )


@app.post("/api/nueva-contratacion")
async def nueva_contratacion(request: Request, x_api_key: Optional[str] = Depends(validar_api_key)):
    data = await request.json()
    print("Nueva contratación payload:", data)

    campos_obligatorios = ['manzana', 'lote', 'nombre', 'paterno', 'contrato']
    for campo in campos_obligatorios:
        if campo not in data or data[campo] is None or str(data[campo]).strip() == "":
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"status": "error", "mensaje": f"Falta el campo obligatorio: {campo}"}
            )

    id_lote_principal = data.get('idlote')
    mza = data.get('manzana')
    lote = data.get('lote')
    nombre = data.get('nombre')
    paterno = data.get('paterno')
    materno = data.get('materno', '')
    num_contrato = data.get('contrato')
    usuario_sistema = data.get('usuario_sistema', 'Admin_Sincro')

    db_engine = get_engine()

    try:
        with db_engine.begin() as conn:
            res_lote = conn.execute(text("""
                SELECT IdLote, IdPrograma, IdDelegacion, Folio, Version_Plano, IdUsoDeSuelo, NumContrato
                FROM Lotes
                WHERE IdLote = :idlote
                   OR (ISNULL(manzana, '') = ISNULL(:mza, '') AND ISNULL(lote, '') = ISNULL(:lote, ''))
            """), {
                "idlote": id_lote_principal,
                "mza": mza,
                "lote": lote
            }).fetchone()

            if not res_lote:
                return JSONResponse(
                    status_code=status.HTTP_404_NOT_FOUND,
                    content={"status": "error", "mensaje": "Lote no encontrado en el sistema SQL."}
                )

            id_lote, id_prog, id_del, folio, v_plano, id_uso, contrato_db = res_lote

            if contrato_db and str(contrato_db).strip():
                return JSONResponse(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    content={"status": "error", "mensaje": "El lote ya tiene un contrato asignado."}
                )

            conn.execute(text("""
                UPDATE LOTES
                SET NumContrato = :contrato,
                    Enviar = 1,
                    FechaUltimaMod = GETDATE()
                WHERE IdLote = :idl
            """), {"contrato": num_contrato, "idl": id_lote})

            # --- BLOQUE PROTEGIDO PARA EL MONTO DE PAGO ---
            monto_pago = 0
            if id_uso is not None:
                try:
                    res_monto = conn.execute(text("""
                        SELECT CAST(Descripcion AS DECIMAL(18,2)) 
                        FROM CatalogoDeUsoDeSuelo 
                        WHERE IdUsoDeSuelo = :id
                    """), {"id": id_uso}).fetchone()
                    if res_monto:
                        monto_pago = res_monto[0]
                except Exception as table_exc:
                    print(f"ADVERTENCIA: No se pudo obtener el monto de CatalogoDeUsoDeSuelo: {table_exc}")
                    monto_pago = 0
            # -----------------------------------------------

            if num_contrato:
                res_mov = conn.execute(text("SELECT ISNULL(MAX(NumMov), 0) + 1 FROM HistoricoPagos WHERE NumContrato = :c"), {"c": num_contrato}).fetchone()
                nuevo_num_mov = res_mov[0]

                conn.execute(text("""
                    INSERT INTO HistoricoPagos (NumContrato, NumMov, Enviar, FechaCaptura, IdEmpCrea, MontoPagoRecibido, TipoMov, FechaCorte, FechaOperacion, Observaciones)
                    VALUES (:contrato, :numov, 1, GETDATE(), :idemp, :monto, 10, DATEADD(MONTH, 1, GETDATE()), GETDATE(), 'NUEVA CONTRATACION DESDE PORTAL WEB')
                """), {"contrato": num_contrato, "numov": nuevo_num_mov, "idemp": 2269, "monto": monto_pago})

                conn.execute(text("""
                    IF NOT EXISTS (SELECT 1 FROM ControlContratos WHERE NumContrato = :contrato)
                    BEGIN
                        INSERT INTO ControlContratos (NumContrato, Enviar, FechaCaptura, IdEmpCrea, FechaProximoCorte)
                        VALUES (:contrato, 1, GETDATE(), :idemp, DATEADD(MONTH, 1, GETDATE()))
                    END
                """), {"contrato": num_contrato, "idemp": 2269})

            # --- FORMATEO OFICIAL DE ESCRITURA Y ESCRITURACIÓN EN SQL SERVER ---
            conn.execute(text("""
                DECLARE @NumEscritura VARCHAR(30);
                
                -- 1. Dos dígitos de la delegación (ej: 4 -> '04')
                DECLARE @del_str VARCHAR(2) = RIGHT('0' + CAST(CAST(:del AS INT) AS VARCHAR(2)), 2);
                
                -- 2. Tres dígitos del programa (ej: 125 -> '125')
                DECLARE @prog_str VARCHAR(3) = RIGHT('00' + CAST(CAST(:prog AS INT) AS VARCHAR(3)), 3);
                
                -- 3. IdLote limpio sin decimales
                DECLARE @lote_str VARCHAR(12) = CAST(CAST(:idl AS BIGINT) AS VARCHAR(12));
                
                -- 4. Versión plano con ceros a la izquierda (3 - LEN)
                DECLARE @v_plano INT = ISNULL(CAST(:v_plano AS INT), 0);
                DECLARE @plano_str VARCHAR(3) = RIGHT('000' + CAST(@v_plano AS VARCHAR(3)), 3);

                -- ARMAMOS EL NÚMERO DE ESCRITURA OFICIAL EN BASE A TUS REGLAS DE NEGOCIO (14 caracteres)
                SET @NumEscritura = @del_str + @prog_str + @lote_str + @plano_str;

                IF NOT EXISTS (SELECT 1 FROM MovEscrituras WHERE NumEscritura = @NumEscritura)
                BEGIN
                    INSERT INTO MovEscrituras (
                        NumEscritura, IdDelegacion, IdPrograma, idlote, FechaEmision, 
                        AtendidoPor, Enviar, FechaCaptura, FechaUltimaMod, Observaciones, 
                        aprobDel, aprobTec, aprobFin, aprobJur, EscImp, CerNot, EscEnt, 
                        FirmasInt, FirmasDirJur, FirmasDirGral, SelloNot, IRPP, TipoSolicitud,Cancelado
                    )
                    VALUES (
                        @NumEscritura, CAST(:del AS INT), CAST(:prog AS INT), CAST(:idl AS INT), GETDATE(), 
                        :user, 1, GETDATE(), GETDATE(), 'CONTRATACION CREADA DESDE WEB', 
                        0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1,0
                    )
                END
                
                -- Forzar que la tabla Lotes se actualice también con el número generado oficial
                UPDATE LOTES 
                SET NumEscritura = @NumEscritura 
                WHERE IdLote = CAST(:idl AS INT);
            """), {
                "del": id_del, 
                "prog": id_prog, 
                "idl": id_lote, 
                "v_plano": v_plano,
                "user": usuario_sistema
            })

            # Reconstruimos la misma cadena limpia en Python únicamente para armar el JSON de respuesta
            del_pad = str(int(float(id_del))).zfill(2) if id_del is not None else "00"
            prog_pad = str(int(float(id_prog))).zfill(3) if id_prog is not None else "000"
            lote_pad = str(int(float(id_lote))).split('.')[0] if id_lote is not None else "0"
            plano_pad = str(int(float(v_plano))).zfill(3) if v_plano is not None else "000"
            num_escritura_real = f"{del_pad}{prog_pad}{lote_pad}{plano_pad}"

        return {
            "status": "success", 
            "mensaje": "Nueva contratación registrada correctamente.", 
            "idlote": id_lote, 
            "contrato": num_contrato, 
            "num_escritura": num_escritura_real
        }

    except Exception as e:
        error_real = str(e)
        print("\n" + "="*60)
        print(f"--- ERROR CRÍTICO ENCONTRADO (nueva_contratacion) ---")
        print(error_real)
        print("="*60 + "\n")
        
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "status": "error", 
                "mensaje": f"Falla de SQL Server: {error_real}"
            }
        )


# ------------------------------------------------------------------
# ENDPOINT: Actualizar Solicitante / Trámite
# ------------------------------------------------------------------
@app.put('/api/actualizar-solicitante')
async def actualizar_solicitante(request: Request, x_api_key: Optional[str] = Depends(validar_api_key)):
    data = await request.json()
    
    campos_obligatorios = ['idlote', 'manzana', 'lote', 'nombre', 'paterno']
    for campo in campos_obligatorios:
        if campo not in data or data[campo] is None or str(data[campo]).strip() == "":
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"status": "error", "mensaje": f"Falta el campo obligatorio: {campo}"}
            )

    id_lote_principal = data.get('idlote')
    mza = data.get('manzana')
    lote = data.get('lote')
    nombre = data.get('nombre')
    paterno = data.get('paterno')
    materno = data.get('materno', '')
    num_contrato_principal = data.get('contrato')
    usuario_sistema = data.get('usuario_sistema', 'Admin_Sincro')
    
    id_empleado = 2269  

    db_engine = get_engine()

    try:
        with db_engine.begin() as conn:
            res_lote = conn.execute(text("""
                SELECT IdLote, IdPrograma, IdDelegacion, Folio, Version_Plano, IdUsoDeSuelo, NumContrato
                FROM Lotes 
                WHERE IdLote = :idlote
                   OR (ISNULL(manzana, '') = ISNULL(:mza, '') AND ISNULL(lote, '') = ISNULL(:lote, ''))
            """), {
                "idlote": id_lote_principal, 
                "mza": mza, 
                "lote": lote
            }).fetchone()
            
            if not res_lote:
                return JSONResponse(
                    status_code=status.HTTP_404_NOT_FOUND,
                    content={"status": "error", "mensaje": "Lote no encontrado en el sistema SQL"}
                )
            
            id_lote, id_prog, id_del, folio, v_plano, id_uso, num_contrato_db = res_lote
            
            num_contrato = num_contrato_db if num_contrato_db else num_contrato_principal

            # --- SOLUCIÓN CONTRARRESTANTE PARA TRIGGERS DE SQL SERVER ---
            # Buscamos el IdSolicitante antes de hacer el UPDATE, eliminando el "OUTPUT INSERTED"
            res_sol_id = conn.execute(text("""
                SELECT IdSolicitante 
                FROM Solicitudes 
                WHERE IdPrograma = :prog AND IdDelegacion = :del AND Folio = :folio
            """), {"prog": id_prog, "del": id_del, "folio": folio}).fetchone()

            if not res_sol_id or res_sol_id[0] is None:
                return JSONResponse(
                    status_code=status.HTTP_404_NOT_FOUND,
                    content={"status": "error", "mensaje": "No se encontró una Solicitud activa para este lote."}
                )
            
            id_sol = res_sol_id[0]

            # Actualizamos de forma convencional sin disparar errores en el engine de triggers
            conn.execute(text("""
                UPDATE Solicitudes 
                SET FechaUltimaMod = GETDATE()
                WHERE IdPrograma = :prog AND IdDelegacion = :del AND Folio = :folio
            """), {"prog": id_prog, "del": id_del, "folio": folio})
            # ------------------------------------------------------------

            conn.execute(text("""
                UPDATE Solicitantes 
                SET Nombre = :nom, Paterno = :pat, Materno = :mat,
                    FechaUltimaMod = GETDATE()
                WHERE IdSolicitante = :idsol
            """), {
                "nom": nombre, "pat": paterno, "mat": materno, "idsol": id_sol
            })

            if num_contrato:
                res_mov = conn.execute(text("SELECT ISNULL(MAX(NumMov), 0) + 1 FROM HistoricoPagos WHERE NumContrato = :c"), {"c": num_contrato}).fetchone()
                nuevo_num_mov = res_mov[0]

                # --- BLOQUE PROTEGIDO PARA EL MONTO DE PAGO ---
                monto_pago = 0
                if id_uso is not None:
                    try:
                        res_monto = conn.execute(text("""
                            SELECT CAST(Descripcion AS DECIMAL(18,2)) 
                            FROM CatalogoDeUsoDeSuelo 
                            WHERE IdUsoDeSuelo = :id
                        """), {"id": id_uso}).fetchone()
                        if res_monto:
                            monto_pago = res_monto[0]
                    except Exception as table_exc:
                        print(f"ADVERTENCIA: No se pudo obtener el monto de CatalogoDeUsoDeSuelo (revisa si la tabla existe): {table_exc}")
                        monto_pago = 0
                # -----------------------------------------------

                conn.execute(text("""
                    INSERT INTO HistoricoPagos (NumContrato, NumMov, Enviar, FechaCaptura, IdEmpCrea, MontoPagoRecibido, TipoMov, FechaCorte, FechaOperacion, Observaciones) 
                    VALUES (:contrato, :numov, 1, GETDATE(), :idemp, :monto, 10, DATEADD(MONTH, 1, GETDATE()), GETDATE(), 'ACTUALIZACION TRAMITE WEB')
                """), {"contrato": num_contrato, "numov": nuevo_num_mov, "idemp": id_empleado, "monto": monto_pago})

                conn.execute(text("""
                    IF NOT EXISTS (SELECT 1 FROM ControlContratos WHERE NumContrato = :contrato)
                    BEGIN
                        INSERT INTO ControlContratos (NumContrato, Enviar, FechaCaptura, IdEmpCrea, FechaProximoCorte)
                        VALUES (:contrato, 1, GETDATE(), :idemp, DATEADD(MONTH, 1, GETDATE()))
                    END
                """), {"contrato": num_contrato, "idemp": id_empleado})

            # --- FORMATEO OFICIAL DE ESCRITURA Y ESCRITURACIÓN EN SQL SERVER ---
            # Guardamos la variable en Python para usar su valor dinámico en la respuesta final de FastAPI
            # ejecutando de forma nativa las reglas de negocio institucionales e insertando en cascada.
            conn.execute(text("""
                DECLARE @NumEscritura VARCHAR(30);
                
                -- 1. Dos dígitos de la delegación (ej: 4 -> '04')
                DECLARE @del_str VARCHAR(2) = RIGHT('0' + CAST(CAST(:del AS INT) AS VARCHAR(2)), 2);
                
                -- 2. Tres dígitos del programa (ej: 125 -> '125')
                DECLARE @prog_str VARCHAR(3) = RIGHT('00' + CAST(CAST(:prog AS INT) AS VARCHAR(3)), 3);
                
                -- 3. IdLote limpio sin decimales
                DECLARE @lote_str VARCHAR(12) = CAST(CAST(:idl AS BIGINT) AS VARCHAR(12));
                
                -- 4. Versión plano con ceros a la izquierda (3 - LEN)
                DECLARE @v_plano INT = ISNULL(CAST(:v_plano AS INT), 0);
                DECLARE @plano_str VARCHAR(3) = RIGHT('000' + CAST(@v_plano AS VARCHAR(3)), 3);

                -- ARMAMOS EL NÚMERO DE ESCRITURA OFICIAL (14 caracteres exactos)
                SET @NumEscritura = @del_str + @prog_str + @lote_str + @plano_str;

                -- Insertamos en MovEscrituras usando el número perfectamente formateado institucional
                IF NOT EXISTS (SELECT 1 FROM MovEscrituras WHERE NumEscritura = @NumEscritura)
                BEGIN
                    INSERT INTO MovEscrituras (
                        NumEscritura, IdDelegacion, IdPrograma, idlote, FechaEmision, 
                        AtendidoPor, Enviar, FechaCaptura, FechaUltimaMod, Observaciones, 
                        aprobDel, aprobTec, aprobFin, aprobJur, EscImp, CerNot, EscEnt, 
                        FirmasInt, FirmasDirJur, FirmasDirGral, SelloNot, IRPP, TipoSolicitud
                    )
                    VALUES (
                        @NumEscritura, CAST(:del AS INT), CAST(:prog AS INT), CAST(:idl AS INT), GETDATE(), 
                        :user, 1, GETDATE(), GETDATE(), 'TRAMITE ACTUALIZADO POR WEB', 
                        0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1
                    )
                END
                
                -- Actualizamos de una vez la tabla LOTES con este mismo número oficial
                UPDATE LOTES 
                SET Enviar = 1, 
                    FechaUltimaMod = GETDATE(), 
                    NumEscritura = @NumEscritura 
                WHERE IdLote = CAST(:idl AS INT);
                
                -- Guardamos el número generado en una tabla temporal o variable para recuperarlo si hiciera falta
                SELECT @NumEscritura AS ResultadoEscritura;
            """), {
                "del": id_del, 
                "prog": id_prog, 
                "idl": id_lote, 
                "v_plano": v_plano,
                "user": usuario_sistema
            })

            # Reconstruimos la cadena en Python únicamente para el mensaje de retorno de la API web
            del_pad = str(int(float(id_del))).zfill(2) if id_del is not None else "00"
            prog_pad = str(int(float(id_prog))).zfill(3) if id_prog is not None else "000"
            lote_pad = str(int(float(id_lote))).split('.')[0] if id_lote is not None else "0"
            plano_pad = str(int(float(v_plano))).zfill(3) if v_plano is not None else "000"
            num_escritura_real = f"{del_pad}{prog_pad}{lote_pad}{plano_pad}"

            res_cons = conn.execute(text("""
                SELECT ISNULL(MAX(Consecutivo), 0) + 1 
                FROM SEGUIMIENTO 
                WHERE Origen = 'E' AND IdDelegacion = :id_del
            """), {"id_del": id_del}).fetchone()
            
            conn.execute(text("""
                INSERT INTO Seguimiento (IdElemento, Origen, IdConsecutivo, Consecutivo, IdDelegacion, IdAccion, IdOperador, FechaOperacion, FechaRegistro, Observaciones, Estatus, Enviar)
                VALUES (:numesc, 'E', 1, :cons, :id_del, 0, :idem, GETDATE(), GETDATE(), 'ACTUALIZACION REALIZADA DESDE PORTAL WEB', 'A', 1)
            """), {"numesc": num_escritura_real, "cons": res_cons[0], "id_del": id_del})

        return {"status": "success", "mensaje": f"Trámite actualizado. Escritura vinculada: {num_escritura_real}"}

    except Exception as e:
        error_real = str(e)
        print("\n" + "="*60)
        print(f"--- ERROR CRÍTICO ENCONTRADO ---")
        print(error_real)
        print("="*60 + "\n")
        
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "status": "error", 
                "mensaje": f"Falla de SQL Server: {error_real}" 
            }
        )