import os
from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import create_engine, text
from datetime import datetime
# Importamos la librería para cargar el archivo .env
from dotenv import load_dotenv

# Cargamos las variables de entorno desde el archivo .env
load_dotenv()

app = FastAPI(title="API Intermedia - Puente SQL Server Seguro")

# ------------------------------------------------------------------
# CONFIGURACIÓN SEGURA DE CONEXIÓN (Leyendo desde el entorno)
# ------------------------------------------------------------------
DRIVER = os.getenv("DB_DRIVER", "ODBC Driver 17 for SQL Server")
SERVER = os.getenv("DB_SERVER")
DATABASE = os.getenv("DB_DATABASE")
USER = os.getenv("DB_USER")
PASSWORD = os.getenv("DB_PASSWORD")

# Validamos que no falte ninguna credencial crítica antes de arrancar
if not all([SERVER, DATABASE, USER, PASSWORD]):
    raise RuntimeError("ERROR: Faltan credenciales de base de datos en el archivo .env")

DATABASE_URL = f"mssql+pyodbc://{USER}:{PASSWORD}@{SERVER}/{DATABASE}?driver={DRIVER}"

# Creamos el engine global
engine = create_engine(
    DATABASE_URL, 
    pool_pre_ping=True, 
    pool_size=10, 
    max_overflow=20
)

def get_engine():
    return engine
# ------------------------------------------------------------------
# ENDPOINT: Actualizar Solicitante / Trámite
# ------------------------------------------------------------------
@app.put('/api/actualizar-solicitante')
async def actualizar_solicitante(request: Request):
    # 1. Recepción de datos directo del JSON plano enviado por Flask
    data = await request.json()
    
    # 2. Mapeo y validación de campos obligatorios según lo enviado por la App Principal
    campos_obligatorios = ['idlote', 'manzana', 'lote', 'nombre', 'paterno']
    for campo in campos_obligatorios:
        if campo not in data or data[campo] is None or str(data[campo]).strip() == "":
            return JSONResponse(
                status_code=status.HTTP_400_BAD_REQUEST,
                content={"status": "error", "mensaje": f"Falta el campo obligatorio: {campo}"}
            )

    # Variables asignadas desde el payload de la App Principal
    id_lote_principal = data.get('idlote')
    mza = data.get('manzana')
    lote = data.get('lote')
    nombre = data.get('nombre')
    paterno = data.get('paterno')
    materno = data.get('materno', '')
    num_contrato_principal = data.get('contrato')
    usuario_sistema = data.get('usuario_sistema', 'Admin_Sincro')
    
    # Nota: Como tu App Principal no envía id_empleado numérico, mapeamos el string o dejamos uno por defecto
    id_empleado = 1724  

    db_engine = get_engine()

    try:
        with db_engine.begin() as conn:
            # --- PASO 1: OBTENER DATOS DEL LOTE ---
            # Buscamos directamente por IdLote (ya que la app principal lo tiene)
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
            
            # Si la base de datos no tiene contrato asignado, usamos el que viene de la App Principal
            num_contrato = num_contrato_db if num_contrato_db else num_contrato_principal

            # --- PASO 2: ACTUALIZAR SOLICITUDES Y OBTENER SÓLO IDSOLICITANTE ---
            res_sol = conn.execute(text("""
                UPDATE Solicitudes 
                SET FechaUltimaMod = GETDATE()
                OUTPUT INSERTED.IdSolicitante
                WHERE IdPrograma = :prog AND IdDelegacion = :del AND Folio = :folio
            """), {
                "prog": id_prog, "del": id_del, "folio": folio
            }).fetchone()
            
            if not res_sol:
                return JSONResponse(
                    status_code=status.HTTP_404_NOT_FOUND,
                    content={"status": "error", "mensaje": "No se encontró una Solicitud activa para este lote."}
                )
            
            id_sol = res_sol[0]

            # --- PASO 3: ACTUALIZACIÓN DE DATOS PERSONALES ---
            conn.execute(text("""
                UPDATE Solicitantes 
                SET Nombre = :nom, Paterno = :pat, Materno = :mat,
                    FechaUltimaMod = GETDATE()
                WHERE IdSolicitante = :idsol
            """), {
                "nom": nombre, "pat": paterno, "mat": materno, "idsol": id_sol
            })

            # --- PASO 4: HISTORICO DE PAGOS ---
            if num_contrato:
                res_mov = conn.execute(text("SELECT ISNULL(MAX(NumMov), 0) + 1 FROM HistoricoPagos WHERE NumContrato = :c"), {"c": num_contrato}).fetchone()
                nuevo_num_mov = res_mov[0]

                res_monto = conn.execute(text("SELECT CAST(Descripcion AS DECIMAL(18,2)) FROM CatalogoUsoDeSuelo WHERE IdUsoDeSuelo = :id"), {"id": id_uso}).fetchone()
                monto_pago = res_monto[0] if res_monto else 0

                conn.execute(text("""
                    INSERT INTO HistoricoPagos (NumContrato, NumMov, Enviar, FechaCaptura, IdEmpCrea, MontoPagoRecibido, TipoMov, FechaCorte, FechaOperacion, Observaciones) 
                    VALUES (:contrato, :numov, 1, GETDATE(), :idemp, :monto, 10, DATEADD(MONTH, 1, GETDATE()), GETDATE(), 'ACTUALIZACION TRAMITE WEB')
                """), {"contrato": num_contrato, "numov": nuevo_num_mov, "idemp": id_empleado, "monto": monto_pago})

                # --- PASO 5: CONTROL DE CONTRATOS ---
                conn.execute(text("""
                    IF NOT EXISTS (SELECT 1 FROM ControlContratos WHERE NumContrato = :contrato)
                    BEGIN
                        INSERT INTO ControlContratos (NumContrato, Enviar, FechaCaptura, IdEmpCrea, FechaProximoCorte)
                        VALUES (:contrato, 1, GETDATE(), :idemp, DATEADD(MONTH, 1, GETDATE()))
                    END
                """), {"contrato": num_contrato, "idemp": id_empleado})

            # --- PASO 6: MOV_ESCRITURAS ---
            ver_plano_str = str(v_plano if v_plano else 0).zfill(3)
            num_escritura = f"{id_del}{id_prog}{id_lote}{ver_plano_str}{id_del}{id_prog}{id_lote}"

            conn.execute(text("""
                IF NOT EXISTS (SELECT 1 FROM MovEscrituras WHERE NumEscritura = :ne)
                BEGIN
                    INSERT INTO MovEscrituras (NumEscritura, IdDelegacion, IdPrograma, idlote, FechaEmision, AtendidoPor, Enviar, FechaCaptura, FechaUltimaMod, Observaciones, aprobDel, aprobTec, aprobFin, aprobJur, EscImp, CerNot, EscEnt, FirmasInt, FirmasDirJur, FirmasDirGral, SelloNot, IRPP, TipoSolicitud)
                    VALUES (:ne, :del, :prog, :idl, GETDATE(), :user, 1, GETDATE(), GETDATE(), 'TRAMITE ACTUALIZADO POR WEB', 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1)
                END
            """), {"ne": num_escritura, "del": id_del, "prog": id_prog, "idl": id_lote, "user": usuario_sistema})

            # --- PASO 7: ACTUALIZAR LOTES ---
            conn.execute(text("""
                UPDATE LOTES SET Enviar = 1, FechaUltimaMod = GETDATE(), NumEscritura = :ne WHERE IdLote = :idl
            """), {"ne": num_escritura, "idl": id_lote})

            # --- PASO 8: SEGUIMIENTO ---
            res_cons = conn.execute(text("""
                SELECT ISNULL(MAX(Consecutivo), 0) + 1 
                FROM SEGUIMIENTO 
                WHERE Origen = 'E' AND IdDelegacion = :id_del
            """), {"id_del": id_del}).fetchone()
            
            conn.execute(text("""
                INSERT INTO Seguimiento (IdElemento, Origen, IdConsecutivo, Consecutivo, IdDelegacion, IdAccion, IdOperador, FechaOperacion, FechaRegistro, Observaciones, Estatus, Enviar)
                VALUES (:numesc, 'E', 1, :cons, :id_del, 0, 1724, GETDATE(), GETDATE(), 'ACTUALIZACION REALIZADA DESDE PORTAL WEB', 'A', 1)
            """), {"numesc": num_escritura, "cons": res_cons[0], "id_del": id_del})

        return {"status": "success", "mensaje": f"Trámite actualizado. Escritura vinculada: {num_escritura}"}

    except Exception as e:
        # Esto imprimirá el error real de SQL Server en la consola de tu API intermedia
        print(f"CRITICAL SQL ERROR: {str(e)}") 
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"status": "error", "mensaje": "Error interno al actualizar la base de datos."}
        )