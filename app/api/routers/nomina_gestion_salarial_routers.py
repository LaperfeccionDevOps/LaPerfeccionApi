from datetime import date
from io import BytesIO
from zipfile import BadZipFile

from openpyxl.utils.exceptions import InvalidFileException

from fastapi.responses import StreamingResponse
from openpyxl import Workbook

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    UploadFile,
    HTTPException,
    status,
)
from sqlalchemy.orm import Session

from infrastructure.db.deps import get_db
from infrastructure.security.auth_dependencies import get_current_user
from services.gestion_salarial_service import GestionSalarialService


router = APIRouter(
    prefix="/api/nomina-gestion-salarial",
    tags=["Nómina - Gestión Salarial"],
)


ROLES_NOMINA_PERMITIDOS = {
    "Nómina",
    "Nomina",
}


MAXIMO_ARCHIVO_BYTES = 20 * 1024 * 1024


def _obtener_valor_usuario(usuario, *nombres):
    for nombre in nombres:
        if isinstance(usuario, dict) and nombre in usuario:
            return usuario.get(nombre)

        if hasattr(usuario, nombre):
            return getattr(usuario, nombre)

    return None


def _obtener_rol_actual(usuario):
    rol = _obtener_valor_usuario(
        usuario,
        "role",
        "rol",
        "Rol",
        "NombreRol",
        "nombre_rol",
    )

    if rol:
        return str(rol).strip()

    roles = _obtener_valor_usuario(
        usuario,
        "roles",
        "Roles",
    )

    if isinstance(roles, (list, tuple, set)):
        for rol in roles:
            if isinstance(rol, str):
                valor = rol.strip()
            else:
                valor = _obtener_valor_usuario(
                    rol,
                    "Nombre",
                    "NombreRol",
                    "nombre",
                    "nombre_rol",
                )

            if valor in ROLES_NOMINA_PERMITIDOS or valor == "Super Administrador":
                return valor

    return ""


def validar_acceso_nomina(
    usuario_actual=Depends(get_current_user),
):
    rol = _obtener_rol_actual(usuario_actual)

    if (
        rol not in ROLES_NOMINA_PERMITIDOS
        or 17 not in usuario_actual.get("roles_ids", [])
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "No tiene permisos para gestionar "
                "los salarios de Nómina."
            ),
        )

    return usuario_actual


def validar_acceso_consulta_salarial(
    usuario_actual=Depends(get_current_user),
):
    rol = _obtener_rol_actual(usuario_actual)
    if rol == "Super Administrador" and 5 in usuario_actual.get("roles_ids", []):
        return usuario_actual

    return validar_acceso_nomina(usuario_actual)


def _leer_archivo(archivo: UploadFile):
    """Valida el nombre y tamaño del Excel y cierra el archivo recibido."""
    nombre = (archivo.filename or "").replace("\\", "/").split("/")[-1]
    try:
        if not nombre.lower().endswith(".xlsx"):
            raise HTTPException(400, "Debe cargar un archivo .xlsx.")
        contenido = archivo.file.read(MAXIMO_ARCHIVO_BYTES + 1)
    finally:
        archivo.file.close()
    if not contenido:
        raise HTTPException(400, "El archivo Excel está vacío.")
    if len(contenido) > MAXIMO_ARCHIVO_BYTES:
        raise HTTPException(413, "El archivo supera el máximo de 20 MB.")
    return nombre, contenido


@router.post("/validar-maestro")
def validar_maestro_salarial(
    archivo: UploadFile = File(...),
    fecha_vigencia: date = Form(...),
    db: Session = Depends(get_db),
    usuario_actual=Depends(validar_acceso_nomina),
):
    nombre_archivo, contenido = _leer_archivo(archivo)

    servicio = GestionSalarialService(db)

    try:
        resultado = servicio.validar_aplicacion(contenido, fecha_vigencia)

        return {
            "success": True,
            "mensaje": "Validación del maestro salarial finalizada.",
            "nombre_archivo": nombre_archivo,
            "fecha_vigencia": fecha_vigencia,
            "resultado": resultado,
        }

    except HTTPException:
        raise

    except (ValueError, BadZipFile, InvalidFileException):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El maestro salarial contiene datos o un formato inválido.",
        )

    finally:
        db.rollback()


@router.post("/actualizar-maestro")
def actualizar_maestro_salarial(
    archivo: UploadFile = File(...),
    fecha_vigencia: date = Form(...),
    db: Session = Depends(get_db),
    usuario_actual=Depends(validar_acceso_nomina),
):
    nombre, contenido = _leer_archivo(archivo)
    usuario = usuario_actual["usuario"].NombreUsuario
    try:
        resultado = GestionSalarialService(db).aplicar_maestro(
            contenido, nombre, fecha_vigencia, usuario
        )
        if not resultado["success"] and not resultado.get("carga_registrada"):
            raise HTTPException(
                409, detail=resultado["resultado"]["ValidacionesPendientes"]
            )
        return resultado
    except (ValueError, BadZipFile, InvalidFileException):
        raise HTTPException(
            409, "Carga no aplicada. Verifique los datos y vigencias."
        )
    finally:
        db.rollback()


@router.get("/historial-cargas")
def historial_cargas(
    limite: int = 50,
    desplazamiento: int = 0,
    db: Session = Depends(get_db),
    usuario_actual=Depends(validar_acceso_consulta_salarial),
):
    try:
        return GestionSalarialService(db).repo.listar_cargas(
            limite, desplazamiento
        )
    except ValueError:
        raise HTTPException(400, "Paginación inválida.")


@router.get("/historial-cargas/{id_carga}")
def detalle_carga(
    id_carga: int,
    db: Session = Depends(get_db),
    usuario_actual=Depends(validar_acceso_consulta_salarial),
):
    repo = GestionSalarialService(db).repo
    carga = repo.obtener_carga(id_carga)
    if carga is None:
        raise HTTPException(404, "Carga no encontrada.")
    return {"carga": carga, "detalle": repo.obtener_detalle_carga(id_carga)}


def _obtener_original(repo, id_carga):
    carga = repo.obtener_carga(id_carga)
    if carga is None:
        raise HTTPException(404, "Carga no encontrada.")
    if carga["TipoCarga"] != "ORIGINAL":
        raise HTTPException(409, "Seleccione la carga original.")
    return carga


@router.get("/historial-cargas/{id_carga}/inconsistencias")
def inconsistencias_carga(
    id_carga: int,
    db: Session = Depends(get_db),
    usuario_actual=Depends(validar_acceso_consulta_salarial),
):
    repo = GestionSalarialService(db).repo
    carga = _obtener_original(repo, id_carga)
    pendientes = repo.obtener_pendientes_carga(id_carga)
    return {
        "carga": carga,
        "total_pendientes": len(pendientes),
        "detalle": pendientes,
    }


@router.get("/historial-cargas/{id_carga}/inconsistencias/excel")
def descargar_inconsistencias(
    id_carga: int,
    db: Session = Depends(get_db),
    usuario_actual=Depends(validar_acceso_consulta_salarial),
):
    resultado = inconsistencias_carga(id_carga, db, usuario_actual)
    libro = Workbook()
    try:
        hoja = libro.active
        hoja.title = "INCONSISTENCIAS"
        hoja.append([
            "IdDetalleOriginal", "NumeroFilaExcel", "IDENTIFICACION",
            "NOMBRE COMPLETO", "SALARIO", "NombreAplicativo",
            "SalarioAnterior", "EstadoValidacion", "Observacion",
        ])
        for d in resultado["detalle"]:
            hoja.append([
                str(d["IdCargaMaestroSalarialDetalle"]),
                d["NumeroFilaExcel"],
                d["NumeroIdentificacionExcel"],
                d["NombreCompletoExcel"] or d["NombreCompletoAplicativo"],
                d["SalarioNuevo"],
                d["NombreCompletoAplicativo"],
                d["SalarioAnterior"],
                d["EstadoValidacion"],
                d["Observacion"],
            ])
            # Conservar los textos literales y evitar fórmulas.
            for celda in hoja[hoja.max_row]:
                if isinstance(celda.value, str):
                    celda.data_type = "s"
            hoja.cell(hoja.max_row, 1).number_format = "@"
            hoja.cell(hoja.max_row, 3).number_format = "@"
        hoja.freeze_panes = "A2"
        hoja.auto_filter.ref = hoja.dimensions
        for columna, ancho in zip(
            "ABCDEFGHI", [22, 18, 24, 42, 20, 42, 20, 28, 75]
        ):
            hoja.column_dimensions[columna].width = ancho
        salida = BytesIO()
        libro.save(salida)
    finally:
        libro.close()
    salida.seek(0)
    return StreamingResponse(
        salida,
        media_type=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
        headers={
            "Content-Disposition": (
                f'attachment; filename="inconsistencias_{id_carga}.xlsx"'
            ),
            "Cache-Control": "no-store",
        },
    )


@router.post("/historial-cargas/{id_carga}/validar-correccion")
def validar_correccion_salarial(
    id_carga: int,
    archivo: UploadFile = File(...),
    db: Session = Depends(get_db),
    usuario_actual=Depends(validar_acceso_nomina),
):
    nombre, contenido = _leer_archivo(archivo)
    servicio = GestionSalarialService(db)
    try:
        carga = _obtener_original(servicio.repo, id_carga)
        resultado = servicio.validar_correccion(id_carga, contenido)
        return {
            "success": True,
            "mensaje": "Validación de correcciones finalizada.",
            "nombre_archivo": nombre,
            "id_carga_original": id_carga,
            "fecha_vigencia": carga["FechaVigencia"],
            "resultado": resultado,
        }
    except (ValueError, BadZipFile, InvalidFileException):
        raise HTTPException(400, "Corrección inválida. Revise el Excel y la carga.")
    finally:
        db.rollback()


@router.post("/historial-cargas/{id_carga}/aplicar-correccion")
def aplicar_correccion_salarial(
    id_carga: int,
    archivo: UploadFile = File(...),
    db: Session = Depends(get_db),
    usuario_actual=Depends(validar_acceso_nomina),
):
    nombre, contenido = _leer_archivo(archivo)
    usuario = usuario_actual["usuario"].NombreUsuario
    servicio = GestionSalarialService(db)
    try:
        _obtener_original(servicio.repo, id_carga)
        resultado = servicio.aplicar_correccion(
            id_carga, contenido, nombre, usuario
        )
        if not resultado["success"] and not resultado.get("carga_registrada"):
            motivos = resultado["resultado"].get("ValidacionesPendientes")
            raise HTTPException(
                409, detail=motivos or "No hay correcciones válidas para aplicar."
            )
        return resultado
    except (ValueError, BadZipFile, InvalidFileException):
        raise HTTPException(409, "Corrección no aplicada. Revise los datos.")
    finally:
        db.rollback()


# GS-10: consulta para Nómina y SuperAdmin; gestión exclusiva de Nómina.
from pydantic import BaseModel, Field
from decimal import Decimal


class ActualizacionSalarialIndividual(BaseModel):
    SalarioNuevo: Decimal
    SalarioEsperado: Decimal
    FechaVigencia: date
    MotivoCambio: str = Field(min_length=1, max_length=1000)


@router.get("/trabajadores")
def buscar_trabajadores(consulta: str, limite: int = 30,
                         db: Session = Depends(get_db),
                         usuario_actual=Depends(validar_acceso_consulta_salarial)):
    try:
        return GestionSalarialService(db).buscar_trabajadores_individual(consulta, limite)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    finally:
        db.rollback()


@router.get("/trabajadores/{persona}/historial")
def historial_trabajador(persona: int, db: Session = Depends(get_db),
                         usuario_actual=Depends(validar_acceso_consulta_salarial)):
    try:
        return GestionSalarialService(db).consultar_trabajador_individual(persona)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    finally:
        db.rollback()


@router.post("/trabajadores/{persona}/validar-actualizacion")
def validar_actualizacion_individual(persona: int, payload: ActualizacionSalarialIndividual,
                                      db: Session = Depends(get_db),
                                      usuario_actual=Depends(validar_acceso_nomina)):
    try:
        return GestionSalarialService(db).validar_individual(persona, payload.SalarioNuevo,
            payload.FechaVigencia, payload.MotivoCambio, payload.SalarioEsperado)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    finally:
        db.rollback()


@router.post("/trabajadores/{persona}/actualizar")
def actualizar_individual(persona: int, payload: ActualizacionSalarialIndividual,
                           db: Session = Depends(get_db),
                           usuario_actual=Depends(validar_acceso_nomina)):
    try:
        return GestionSalarialService(db).aplicar_individual(persona, payload.SalarioNuevo,
            payload.FechaVigencia, payload.MotivoCambio, payload.SalarioEsperado,
            usuario_actual["usuario"].NombreUsuario)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    finally:
        db.rollback()
