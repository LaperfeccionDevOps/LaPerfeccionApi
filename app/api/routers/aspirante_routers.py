# ruff: noqa: B008, BLE001, DTZ003
# app/api/routers/aspirante_routers.py
# ruff: noqa

from datetime import date, datetime, timedelta
from math import isfinite

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from application.services.aspirante_service import (
    actualizar_registro,
    crear_experiencia_laboral_seleccion,
    crear_registro,
    eliminar_experiencia_laboral_seleccion,
)
from domain.models.aspirante import RegistroPersonal
from domain.schemas.aspirante import (
    ExperienciaLaboralCreateSeleccionSchema,
    RegistroPersonalCreate,
    RegistroPersonalOut,
)
from infrastructure.db.deps import get_db
from infrastructure.security.auth_dependencies import get_current_user
from infrastructure.security.role_guard import require_roles_ids

router = APIRouter()

# ------------------ Roles ------------------
ROL_ADMIN = 1
ROL_SELECCION = 2
ROL_CONTRATACION = 3
ROL_ASPIRANTE = 4
ROL_SUPER_ADMIN = 5
ROL_OPERACIONES = 6
ROL_HSE = 10
ROL_BIENESTAR = 16
ROL_TALENTO_HUMANO = 13
ROL_DESARROLLADOR = 15
ROL_NOMINA = 17

PERMISO_OPERACIONES_PROCESOS_DISCIPLINARIOS = "OPERACIONES_PROCESOS_DISCIPLINARIOS"
PERMISO_OPERACIONES_RETIROS = "OPERACIONES_RETIROS"

ROLES_CONSULTA_ASPIRANTES = {
    ROL_SUPER_ADMIN,
    ROL_SELECCION,
    ROL_TALENTO_HUMANO,
    ROL_CONTRATACION,
    ROL_OPERACIONES,
    ROL_HSE,
    ROL_BIENESTAR,
    ROL_NOMINA,
}


def require_consulta_aspirantes_operaciones(
    current=Depends(get_current_user),
):
    roles_ids = {
        int(rol_id)
        for rol_id in (current.get("roles_ids") or [])
        if str(rol_id).isdigit()
    }
    permisos = {
        str(permiso).strip().upper()
        for permiso in (current.get("permisos") or [])
        if permiso
    }

    tiene_rol = bool(roles_ids & ROLES_CONSULTA_ASPIRANTES)
    tiene_permiso_operaciones = bool(
        permisos
        & {
            PERMISO_OPERACIONES_PROCESOS_DISCIPLINARIOS,
            PERMISO_OPERACIONES_RETIROS,
        }
    )

    if not tiene_rol and not tiene_permiso_operaciones:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tienes permisos para este recurso",
        )

    return current



# Restricción puntual del listado general de Selección.
# Compras (8) y Contabilidad (7) pueden tener permisos de Operaciones,
# pero esos permisos no les habilitan el listado masivo de aspirantes.
# Se conserva el acceso si el usuario tiene además un rol habilitado
# expresamente para consultar aspirantes (p. ej., Selección o Talento Humano).
def require_listado_aspirantes_seleccion(
    current=Depends(require_consulta_aspirantes_operaciones),
):
    roles_ids = {
        int(rol_id)
        for rol_id in (current.get("roles_ids") or [])
        if str(rol_id).isdigit()
    }

    if roles_ids & {7, 8} and not (roles_ids & (ROLES_CONSULTA_ASPIRANTES | {ROL_ADMIN, ROL_DESARROLLADOR})):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tienes permisos para consultar el listado de Selección",
        )

    return current

def _exists_registro_personal(db: Session, id_registro: int) -> bool:
    row = db.execute(
        text("""
            SELECT 1
            FROM "RegistroPersonal"
            WHERE "IdRegistroPersonal" = :id
            LIMIT 1
        """),
        {"id": id_registro},
    ).first()
    return row is not None


def _get_registro_personal_by_id(db: Session, id_registro: int):
    row = db.execute(
        text("""
            SELECT *
            FROM "RegistroPersonal"
            WHERE "IdRegistroPersonal" = :id
            LIMIT 1
        """),
        {"id": id_registro},
    ).mappings().first()
    return dict(row) if row else None


def _get_registro_personal_by_documento(db: Session, numero: str):
    row = db.execute(
        text("""
            SELECT *
            FROM "RegistroPersonal"
            WHERE "NumeroIdentificacion" = :num
            LIMIT 1
        """),
        {"num": numero},
    ).mappings().first()
    return dict(row) if row else None


@router.post("/registro-personal", status_code=status.HTTP_201_CREATED)
def crear_registro_personal(
    payload: RegistroPersonalCreate,
    db: Session = Depends(get_db),
):
    try:
        crear_registro(db, payload)
        return [{"mensaje": "Registro creado con exito"}]
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error controlado {e!s}",
        )


class EmpresaContratanteSeleccion(BaseModel):
    IdEmpresaContratante: int
    UsuarioActualizacion: str | None = None


class RegistroPersonalUpdate(BaseModel):
    IdFondoPensiones: int | None = None
    IdFondoCesantias: int | None = None
    PesoKilogramos: float | None = None
    AlturaMetros: float | None = None
    ContactoEmergencia: str | None = None
    TelefonoContactoEmergencia: str | None = None
    UsuarioActualizacion: str | None = None


@router.put("/registro-personal/{id_registro}")
def actualizar_registro_personal(
    id_registro: int,
    payload: RegistroPersonalUpdate,
    db: Session = Depends(get_db),
    current=Depends(require_roles_ids(ROL_SELECCION, ROL_TALENTO_HUMANO, ROL_CONTRATACION)),
):
    if not _exists_registro_personal(db, id_registro):
        raise HTTPException(status_code=404, detail="Aspirante no encontrado")

    data = payload.model_dump(exclude_unset=True)

    if not data:
        return {"message": "No se recibieron campos para actualizar", "idRegistroPersonal": id_registro}

    set_parts = []
    params = {"id": id_registro}

    allowed = {
        "IdFondoPensiones",
        "IdFondoCesantias",
        "PesoKilogramos",
        "AlturaMetros",
        "ContactoEmergencia",
        "TelefonoContactoEmergencia",
        "UsuarioActualizacion",
    }

    for k, v in data.items():
        if k in allowed:
            set_parts.append(f"\"{k}\" = :{k}")
            params[k] = v

    ahora = datetime.utcnow()
    set_parts.append("\"FechaActualizacion\" = :FechaActualizacion")
    params["FechaActualizacion"] = ahora

    if not set_parts:
        return {"message": "No hay campos válidos para actualizar", "idRegistroPersonal": id_registro}

    sql = f"""
        UPDATE "RegistroPersonal"
        SET {", ".join(set_parts)}
        WHERE "IdRegistroPersonal" = :id
    """

    try:
        db.execute(text(sql), params)
        db.commit()
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Error al actualizar RegistroPersonal: {e!s}")

    return {"message": "Registro actualizado correctamente", "idRegistroPersonal": id_registro}


@router.get("/aspirantes/perfiles-seleccion")
def listar_perfiles_filtro_seleccion(
    db: Session = Depends(get_db),
    current=Depends(require_listado_aspirantes_seleccion),
):
    rows = db.execute(text("""
        SELECT "IdPerfilRQ", "CodigoPerfil", "DescripcionPerfil", "Genero",
               "NivelEscolaridad", "Observaciones"
        FROM public."PerfilRQ"
        WHERE COALESCE("Activo", TRUE) = TRUE
        ORDER BY "IdPerfilRQ"
    """)).mappings().all()
    return {"data": [dict(row) for row in rows]}


@router.get("/aspirantes")
def listar_aspirantes(
    db: Session = Depends(get_db),
    fecha_desde: date | None = Query(None),
    fecha_hasta: date | None = Query(None),
    id_estado: int | None = Query(None),
    search: str | None = Query(None),
    limit: int | None = Query(None, ge=1, le=500),
    offset: int = Query(0, ge=0),
    paginado_seleccion: bool = Query(False),
    id_perfil_rq: int | None = Query(None, gt=0),
    listado_contratacion: bool = Query(False),
    paginado_contratacion: bool = Query(False),
    empresa_contratacion: str | None = Query(None),
    estado_contratacion: str | None = Query(None),
    current=Depends(require_listado_aspirantes_seleccion),
):
    try:
        sql = """
            SELECT DISTINCT
                rp."IdRegistroPersonal",
                rp."IdTipoIdentificacion",
                rp."IdTipoCargo",
                rp."IdTipoEps",
                rp."IdTipoEstadoCivil",
                rp."IdTipoGenero",
                rp."IdEstadoProceso",
                rp."NumeroIdentificacion",
                rp."FechaExpedicion",
                rp."LugarExpedicion",
                rp."Nombres",
                rp."Apellidos",
                rp."IdCargo",
                rp."Email",
                rp."Celular",
                rp."TieneWhatsapp",
                rp."NumeroWhatsapp",
                rp."PesoKilogramos",
                rp."AlturaMetros",
                rp."NombreContactoEmergencia",
                rp."ContactoEmergencia",
                rp."FechaCreacion",
                rp."FechaActualizacion",
                rp."UsuarioActualizacion",
                rp."FechaNacimiento",
                rp."IdFondoPensiones",
                rp."IdLimitacionFisicaHijo",
                rp."IdNivelEducativo",
                rp."TieneHijos",
                rp."CuantosHijos",
                rp."TelefonoContactoEmergencia",
                rp."EstudiaActualmente",
                rp."IdTipoEstadoFormacion",
                rp."ComoSeEnteroVacante",
                rp."IdLugarNacimiento",
                rp."TieneLimitacionesFisicas",
                rp."DescripcionFormacionAcademica",
                rp."IdLimitacionFisica",
                rp."IdFondoCesantias",
                esp."Nombre" AS "EstadoProceso",
                DA."Direccion",
                L."Nombre" AS "Ciudad",
                DA."Barrio",
                CARG."NombreCargo",
                ASCARGO."Salario",
                COALESCE(
                CB."FechaIngreso",
                rp."FechaIngresoHistorica"
            ) AS "FechaIngreso",
                CL."Nombre" AS "NombreCliente",
                CASE
                    WHEN rp."IdEstadoProceso" IN (18, 19, 20, 21, 22, 24, 26)
                    THEN COALESCE(RQ_ACTUAL."IdEmpresaContratante", VL_ACTUAL."IdEmpresaContratante")
                    ELSE VL_ACTUAL."IdEmpresaContratante"
                END AS "IdEmpresaContratante",
                RQ_ACTUAL."IdRQOperaciones" AS "IdRQOperacionesAsociada",
                EC."Codigo" AS "CodigoEmpresa",
                EC."Nombre" AS "NombreEmpresa",
                EC."Logo" AS "LogoEmpresa",
                CASE
                    WHEN rp."IdEstadoProceso" = 25 THEN TRUE
                    WHEN rp."FechaIngresoHistorica" IS NOT NULL THEN TRUE
                    WHEN EXISTS (
                        SELECT 1
                        FROM "ContratacionBasica" CB_HIST
                        WHERE CB_HIST."IdRegistroPersonal" = rp."IdRegistroPersonal"
                    ) THEN TRUE
                    WHEN EXISTS (
                        SELECT 1
                        FROM "RetiroLaboral" RL_HIST
                        WHERE RL_HIST."IdRegistroPersonal" = rp."IdRegistroPersonal"
                    ) THEN TRUE
                    ELSE FALSE
                END AS "TuvoContratacion"
            FROM "RegistroPersonal" rp
            LEFT JOIN "EstadoProceso" esp ON rp."IdEstadoProceso" = esp."IdEstadoProceso"
            LEFT JOIN "DatosAdicionales" DA ON DA."IdRegistroPersonal" = rp."IdRegistroPersonal"
            LEFT JOIN "Localidad" L ON L."IdLocalidad" = DA."IdLocalidad"
            LEFT JOIN "AsignacionCargoCliente" ASCARGO ON ASCARGO."IdRegistroPersonal" = rp."IdRegistroPersonal"
            LEFT JOIN "Cargo" CARG ON CARG."IdCargo" = ASCARGO."IdCargo"
            LEFT JOIN "ContratacionBasica" CB ON CB."IdRegistroPersonal" = rp."IdRegistroPersonal"
            LEFT JOIN "Cliente" CL ON CL."IdCliente" = ASCARGO."IdCliente"
            LEFT JOIN LATERAL (
                SELECT
                    vl."IdVinculacionLaboral",
                    vl."IdEmpresaContratante"
                FROM public."VinculacionLaboral" vl
                WHERE vl."IdRegistroPersonal" = rp."IdRegistroPersonal"
                ORDER BY
                    CASE
                        WHEN vl."EstadoVinculacion" IN ('EN_PROCESO', 'ACTIVO') THEN 0
                        ELSE 1
                    END,
                    vl."NumeroCiclo" DESC,
                    vl."IdVinculacionLaboral" DESC
                LIMIT 1
            ) VL_ACTUAL ON TRUE
            -- Empresa heredada de la RQ activa (REEMPLAZO o PERSONAL_NUEVO). No modifica ciclos laborales.
            LEFT JOIN LATERAL (
                SELECT
                    rq."IdRQOperaciones",
                    rq."IdEmpresaContratante"
                FROM public."RQCandidato" rc
                INNER JOIN public."RQOperaciones" rq
                    ON rq."IdRQOperaciones" = rc."IdRQOperaciones"
                WHERE rc."IdRegistroPersonal" = rp."IdRegistroPersonal"
                  AND rc."Activo" = TRUE
                  AND rq."TipoRQ" IN ('PERSONAL_NUEVO', 'REEMPLAZO')
                  AND rq."IdEmpresaContratante" IS NOT NULL
                ORDER BY rc."IdRQCandidato" DESC
                LIMIT 1
            ) RQ_ACTUAL ON TRUE
            LEFT JOIN public."EmpresaContratante" EC
                ON EC."IdEmpresaContratante" = CASE
                    WHEN rp."IdEstadoProceso" IN (18, 19, 20, 21, 22, 24, 26)
                    THEN COALESCE(RQ_ACTUAL."IdEmpresaContratante", VL_ACTUAL."IdEmpresaContratante")
                    ELSE VL_ACTUAL."IdEmpresaContratante"
                END
            WHERE 1=1
        """

        params = {}

        # Perfil y zona son atributos de Selección, independientes del ciclo laboral.
        if paginado_seleccion:
            # Solo el listado de Selección debe mostrar el cargo efectivo de la RQ.
            # Usa las mismas condiciones que GET /asignacion-cargo-cliente/{id}.
            # Si no hay RQ aplicable, conserva exactamente el cargo tradicional.
            sql = sql.replace(
                'CARG."NombreCargo",',
                'COALESCE(RQ_CARGO."NombreCargo", CARG."NombreCargo") AS "NombreCargo",',
                1,
            )
            sql = sql.replace('WHERE 1=1', """LEFT JOIN LATERAL (
                SELECT ca_rq."NombreCargo"
                FROM public."RQCandidato" rc_cargo
                INNER JOIN public."RQOperaciones" rq_cargo
                    ON rq_cargo."IdRQOperaciones" = rc_cargo."IdRQOperaciones"
                LEFT JOIN public."Cargo" ca_rq
                    ON ca_rq."IdCargo" = rq_cargo."IdCargo"
                WHERE rc_cargo."IdRegistroPersonal" = rp."IdRegistroPersonal"
                  AND rp."IdEstadoProceso" IN (18, 19, 20, 21, 22, 24, 26)
                  AND rc_cargo."Activo" = TRUE
                  AND rq_cargo."Activo" = TRUE
                  AND rq_cargo."EnviadoSeleccion" = TRUE
                  AND rq_cargo."IdCargo" IS NOT NULL
                  AND rq_cargo."IdCliente" IS NOT NULL
                  AND rc_cargo."Salario" IS NOT NULL
                  AND COALESCE(rq_cargo."EstadoRQ", '') NOT IN ('CANCELADA', 'ANULADA')
                ORDER BY COALESCE(rc_cargo."FechaActualizacion", rc_cargo."FechaVinculacion") DESC,
                         rc_cargo."IdRQCandidato" DESC
                LIMIT 1
            ) RQ_CARGO ON TRUE
            WHERE 1=1""", 1)
            sql = sql.replace('SELECT DISTINCT', '''SELECT DISTINCT
                APZS."IdPerfilRQ" AS "IdPerfilRQ",
                PRQ."CodigoPerfil" AS "CodigoPerfil",
                PRQ."DescripcionPerfil" AS "DescripcionPerfil",
                ZS."NombreZona" AS "NombreZona",''', 1)
            sql = sql.replace('WHERE 1=1', '''LEFT JOIN LATERAL (
                SELECT a."IdPerfilRQ", a."IdZonaSeleccion"
                FROM public."AsignacionPerfilZonaSeleccion" a
                WHERE a."IdRegistroPersonal" = rp."IdRegistroPersonal"
                ORDER BY a."IdAsignacionPerfilZonaSeleccion" DESC
                LIMIT 1
            ) APZS ON TRUE
            LEFT JOIN public."PerfilRQ" PRQ ON PRQ."IdPerfilRQ" = APZS."IdPerfilRQ"
            LEFT JOIN public."TipoZonaSeleccion" ZS ON ZS."IdZonaSeleccion" = APZS."IdZonaSeleccion"
            WHERE 1=1''', 1)
            if id_perfil_rq is not None:
                sql += ' AND APZS."IdPerfilRQ" = :id_perfil_rq'
                params["id_perfil_rq"] = id_perfil_rq

        # Modo optativo: conserva la respuesta tradicional para otros módulos.
        if paginado_seleccion:
            limit = limit if limit is not None else 10
            sql += """ AND upper(trim(COALESCE(esp."Nombre", ''))) <> 'CONTRATADO'"""

        # Contratación: misma población que la vista, incluidos históricos.
        # No altera el listado general ni la paginación de Selección.
        if (listado_contratacion or paginado_contratacion) and not paginado_seleccion:
            sql += """ AND (
                trim(COALESCE(esp."Nombre", '')) = 'Avanza a Contratación'
                OR rp."IdEstadoProceso" = 25
                OR rp."FechaIngresoHistorica" IS NOT NULL
                OR EXISTS (SELECT 1 FROM "ContratacionBasica" cb_h
                           WHERE cb_h."IdRegistroPersonal" = rp."IdRegistroPersonal")
                OR EXISTS (SELECT 1 FROM "RetiroLaboral" rl_h
                           WHERE rl_h."IdRegistroPersonal" = rp."IdRegistroPersonal")
            )"""

        if paginado_contratacion and not paginado_seleccion:
            limit = limit if limit is not None else 10
            if estado_contratacion and estado_contratacion != 'todos':
                sql += " AND trim(COALESCE(esp.\"Nombre\", '')) = :estado_contratacion"
                params["estado_contratacion"] = estado_contratacion
            if empresa_contratacion and empresa_contratacion != 'todas':
                # Prioridad de empresa del listado; RQ activa como respaldo.
                codigo = """COALESCE(NULLIF(upper(trim(EC."Codigo")), ''),
                    CASE EC."IdEmpresaContratante" WHEN 1 THEN 'ALP' WHEN 2 THEN 'MI' END,
                    (SELECT NULLIF(upper(trim(e."Codigo")), '') FROM "EmpresaContratante" e
                     WHERE e."IdEmpresaContratante" = RQ_ACTUAL."IdEmpresaContratante"), '')"""
                if empresa_contratacion == 'sin_asignar':
                    sql += f" AND ({codigo}) = ''"
                else:
                    sql += f" AND ({codigo}) = :empresa_contratacion"
                    params["empresa_contratacion"] = empresa_contratacion
            if search:
                sql += """ AND (strpos(lower(concat_ws(' ', COALESCE(rp."Nombres", ''),
                    COALESCE(rp."Apellidos", ''))), lower(:busqueda_contratacion)) > 0
                    OR strpos(lower(COALESCE(rp."NumeroIdentificacion", '')),
                    lower(:busqueda_contratacion)) > 0)"""
                params["busqueda_contratacion"] = search

        if fecha_desde:
            sql += ' AND rp."FechaCreacion" >= :fecha_desde'
            params["fecha_desde"] = fecha_desde

        if fecha_hasta:
            sql += ' AND rp."FechaCreacion" < :fecha_hasta_exclusiva'
            params["fecha_hasta_exclusiva"] = fecha_hasta + timedelta(days=1)

        if id_estado:
            sql += ' AND rp."IdEstadoProceso" = :id_estado'
            params["id_estado"] = id_estado

        if search and paginado_seleccion:
            # Búsqueda literal por nombre completo o identificación, como en Selección.
            termino = search.strip()
            if termino:
                sql += """
                    AND (
                        strpos(lower(concat_ws(' ', COALESCE(rp."Nombres", ''),
                            COALESCE(rp."Apellidos", ''))), lower(:busqueda_seleccion)) > 0
                        OR strpos(lower(COALESCE(rp."NumeroIdentificacion", '')),
                            lower(:busqueda_seleccion)) > 0
                    )
                """
                params["busqueda_seleccion"] = termino

        if search and not paginado_seleccion and not paginado_contratacion:
            s = search.strip()

            terminos = [
                termino
                for termino in s.split()
                if termino.strip()
            ]

            for indice, termino in enumerate(terminos):
                parametro_nombre = f"search_nombre_{indice}"
                parametro_documento = f"search_documento_{indice}"

                sql += f"""
                    AND (
                        upper(
                            concat_ws(
                                ' ',
                                COALESCE(rp."Nombres", ''),
                                COALESCE(rp."Apellidos", '')
                            )
                        ) LIKE :{parametro_nombre}
                        OR COALESCE(
                            rp."NumeroIdentificacion",
                            ''
                        ) ILIKE :{parametro_documento}
                    )
                """

                params[parametro_nombre] = (
                    f"%{termino.upper()}%"
                )
                params[parametro_documento] = (
                    f"%{termino}%"
                )

        # Contar las mismas filas DISTINCT del listado antes de paginar.
        total = None
        if paginado_seleccion or paginado_contratacion:
            total = db.execute(
                text("SELECT COUNT(*) FROM (" + sql + ") AS listado_seleccion"),
                params,
            ).scalar_one()

        # Mantener SELECT DISTINCT para evitar duplicados por relaciones JOIN.
        # Conservar el orden estable y la paginación opcional de producción.
        sql += ' ORDER BY rp."FechaCreacion" DESC, rp."IdRegistroPersonal" DESC'
        if limit is not None:
            sql += " LIMIT :limit OFFSET :offset"
            params["limit"] = limit
            params["offset"] = offset

        rows = db.execute(text(sql), params).mappings().all()
        items = [dict(row) for row in rows]
        if paginado_seleccion or paginado_contratacion:
            return {"items": items, "total": int(total)}
        return items

    except SQLAlchemyError as e:
        raise HTTPException(
            status_code=500,
            detail=f"Error al listar aspirantes con detalles: {e!s}"
        )


@router.get("/aspirantes/busqueda", response_model=list[RegistroPersonalOut])
def buscar_aspirantes_por_fecha_y_estado(
    fecha: date = Query(...),
    estado: int = Query(...),
    db: Session = Depends(get_db),
    current=Depends(
        require_roles_ids(
        ROL_SELECCION,
        ROL_TALENTO_HUMANO,
        ROL_CONTRATACION,
        ROL_OPERACIONES,
        ROL_NOMINA,
    )
    ),
):
    try:
        inicio = datetime.combine(fecha, datetime.min.time())
        fin = inicio + timedelta(days=1)

        rows = db.execute(
            text("""
                SELECT *
                FROM "RegistroPersonal"
                WHERE "IdEstadoProceso" = :estado
                AND "FechaCreacion" >= :inicio
                AND "FechaCreacion" < :fin
                ORDER BY "FechaCreacion" DESC
            """),
            {"estado": estado, "inicio": inicio, "fin": fin},
        ).mappings().all()

        return [dict(r) for r in rows]

    except SQLAlchemyError as e:
        raise HTTPException(status_code=500, detail=f"Error en busqueda: {e!s}")


@router.get("/aspirantes/documento")
def obtener_registro_personal(
    id: str,
    db: Session = Depends(get_db)
):
    referencias = db.query(RegistroPersonal).filter(RegistroPersonal.NumeroIdentificacion == id).all()
    if not referencias:
        raise HTTPException(status_code=404, detail="No se encontraron registros de aspirante para ese ID")
    return referencias


@router.post("/aspirantes/{id_registro}/sincronizar-seleccion")
def sincronizar_seleccion_aspirante(
    id_registro: int,
    db: Session = Depends(get_db),
    current=Depends(require_roles_ids(
        ROL_SUPER_ADMIN, ROL_SELECCION, ROL_TALENTO_HUMANO,
        ROL_DESARROLLADOR, ROL_CONTRATACION,
    )),
):
    """Regulariza el primer ingreso cuando la empresa fue asignada por SQL."""
    try:
        persona = db.execute(text("""
            SELECT "IdEstadoProceso" FROM public."RegistroPersonal"
            WHERE "IdRegistroPersonal" = :id FOR UPDATE
        """), {"id": id_registro}).first()
        if not persona:
            raise HTTPException(404, "Aspirante no encontrado")
        if persona[0] not in (18, 19, 20, 21, 22, 24, 26, 27, 28, 34):
            return {"ok": True, "aplica": False}
        ciclos = db.execute(text("""
            SELECT "IdVinculacionLaboral", "IdEmpresaContratante",
                   "NumeroCiclo", "TipoVinculacion", "EstadoVinculacion"
            FROM public."VinculacionLaboral"
            WHERE "IdRegistroPersonal" = :id FOR UPDATE
        """), {"id": id_registro}).mappings().all()
        if len(ciclos) != 1:
            return {"ok": True, "aplica": False}
        ciclo = ciclos[0]
        if (ciclo["NumeroCiclo"] != 1 or ciclo["TipoVinculacion"] != "NUEVO"
                or ciclo["EstadoVinculacion"] != "EN_PROCESO"
                or ciclo["IdEmpresaContratante"] not in (1, 2)):
            return {"ok": True, "aplica": False}
        from api.routers.seleccion_rq_routers import _actualizar_logos_documentos_primer_ciclo
        _actualizar_logos_documentos_primer_ciclo(
            db, id_registro, int(ciclo["IdVinculacionLaboral"]),
            int(ciclo["IdEmpresaContratante"]),
        )
        db.commit()
        return {"ok": True}
    except Exception:
        db.rollback()
        raise


@router.post("/aspirantes/{id_registro}/empresa-contratante")
def asignar_empresa_contratante_aspirante(
    id_registro: int,
    payload: EmpresaContratanteSeleccion,
    db: Session = Depends(get_db),
    current=Depends(
        require_roles_ids(
            ROL_SUPER_ADMIN,
            ROL_SELECCION,
            ROL_TALENTO_HUMANO,
            ROL_DESARROLLADOR,
        )
    ),
):
    """
    Asigna la empresa contratante al inicio del flujo de Selección.

    Para aspirantes nuevos sin ciclo laboral:
    - crea VinculacionLaboral ciclo 1
    - TipoVinculacion = NUEVO
    - EstadoVinculacion = EN_PROCESO

    Si ya existe un ciclo abierto:
    - devuelve la empresa ya asignada;
    - si el ciclo aún no tiene empresa, la asigna;
    - no crea ciclos duplicados.

    No modifica RegistroPersonal.
    """
    usuario = (
        (payload.UsuarioActualizacion or "").strip()
        or str(current.get("email") or current.get("sub") or "seleccion")
    )

    try:
        registro = db.execute(
            text("""
                SELECT "IdRegistroPersonal"
                FROM public."RegistroPersonal"
                WHERE "IdRegistroPersonal" = :id_registro
                FOR UPDATE;
            """),
            {"id_registro": id_registro},
        ).mappings().first()

        if not registro:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Aspirante no encontrado",
            )

        empresa = db.execute(
            text("""
                SELECT
                    "IdEmpresaContratante",
                    "Codigo",
                    "Nombre",
                    "Logo"
                FROM public."EmpresaContratante"
                WHERE "IdEmpresaContratante" = :id_empresa
                  AND "Activo" = TRUE
                LIMIT 1;
            """),
            {"id_empresa": payload.IdEmpresaContratante},
        ).mappings().first()

        if not empresa:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="La empresa contratante seleccionada no existe o no está activa.",
            )

        vinculacion_abierta = db.execute(
            text("""
                SELECT
                    vl."IdVinculacionLaboral",
                    vl."NumeroCiclo",
                    vl."TipoVinculacion",
                    vl."EstadoVinculacion",
                    vl."IdEmpresaContratante"
                FROM public."VinculacionLaboral" vl
                WHERE vl."IdRegistroPersonal" = :id_registro
                  AND vl."EstadoVinculacion" IN ('EN_PROCESO', 'ACTIVO')
                ORDER BY
                    vl."NumeroCiclo" DESC,
                    vl."IdVinculacionLaboral" DESC
                LIMIT 1
                FOR UPDATE;
            """),
            {"id_registro": id_registro},
        ).mappings().first()

        creada = False
        empresa_asignada = False

        if vinculacion_abierta:
            id_empresa_actual = vinculacion_abierta.get(
                "IdEmpresaContratante"
            )

            if (
                id_empresa_actual is not None
                and int(id_empresa_actual)
                != int(payload.IdEmpresaContratante)
            ):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        "El ciclo laboral actual ya tiene una empresa "
                        "contratante diferente asignada."
                    ),
                )

            if id_empresa_actual is None:
                db.execute(
                    text("""
                        UPDATE public."VinculacionLaboral"
                        SET "IdEmpresaContratante" = :id_empresa,
                            "FechaActualizacion" = NOW(),
                            "UsuarioActualizacion" = :usuario
                        WHERE "IdVinculacionLaboral" = :id_vinculacion;
                    """),
                    {
                        "id_empresa": payload.IdEmpresaContratante,
                        "usuario": usuario,
                        "id_vinculacion": vinculacion_abierta[
                            "IdVinculacionLaboral"
                        ],
                    },
                )
                empresa_asignada = True

            id_vinculacion = int(
                vinculacion_abierta["IdVinculacionLaboral"]
            )
            numero_ciclo = int(vinculacion_abierta["NumeroCiclo"])
            tipo_vinculacion = vinculacion_abierta["TipoVinculacion"]
            estado_vinculacion = vinculacion_abierta[
                "EstadoVinculacion"
            ]

        else:
            ultimo_ciclo = db.execute(
                text("""
                    SELECT COALESCE(MAX("NumeroCiclo"), 0) AS "UltimoCiclo"
                    FROM public."VinculacionLaboral"
                    WHERE "IdRegistroPersonal" = :id_registro;
                """),
                {"id_registro": id_registro},
            ).mappings().first()

            numero_ciclo = int(
                (ultimo_ciclo or {}).get("UltimoCiclo") or 0
            ) + 1

            # Este endpoint inicia el ciclo NUEVO de un aspirante que
            # todavía no tiene ciclo abierto. Los reintegros conservan
            # su flujo específico y no pasan por este endpoint.
            nueva_vinculacion = db.execute(
                text("""
                    INSERT INTO public."VinculacionLaboral"
                    (
                        "IdRegistroPersonal",
                        "NumeroCiclo",
                        "TipoVinculacion",
                        "EstadoVinculacion",
                        "FechaInicioProceso",
                        "FechaIngreso",
                        "FechaRetiro",
                        "IdCargo",
                        "IdCliente",
                        "Salario",
                        "IdTipoContrato",
                        "FechaCreacion",
                        "FechaActualizacion",
                        "UsuarioActualizacion",
                        "IdEmpresaContratante"
                    )
                    VALUES
                    (
                        :id_registro,
                        :numero_ciclo,
                        'NUEVO',
                        'EN_PROCESO',
                        NOW(),
                        NULL,
                        NULL,
                        NULL,
                        NULL,
                        NULL,
                        NULL,
                        NOW(),
                        NOW(),
                        :usuario,
                        :id_empresa
                    )
                    RETURNING
                        "IdVinculacionLaboral",
                        "NumeroCiclo",
                        "TipoVinculacion",
                        "EstadoVinculacion";
                """),
                {
                    "id_registro": id_registro,
                    "numero_ciclo": numero_ciclo,
                    "usuario": usuario,
                    "id_empresa": payload.IdEmpresaContratante,
                },
            ).mappings().first()

            if not nueva_vinculacion:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="No fue posible crear el ciclo laboral inicial.",
                )

            id_vinculacion = int(
                nueva_vinculacion["IdVinculacionLaboral"]
            )
            numero_ciclo = int(nueva_vinculacion["NumeroCiclo"])
            tipo_vinculacion = nueva_vinculacion["TipoVinculacion"]
            estado_vinculacion = nueva_vinculacion[
                "EstadoVinculacion"
            ]
            creada = True
            empresa_asignada = True

        if empresa_asignada and numero_ciclo == 1 and tipo_vinculacion == "NUEVO" and estado_vinculacion == "EN_PROCESO":
            # Importacion local: reutilizar la misma transaccion y protecciones de RQ.
            from api.routers.seleccion_rq_routers import _actualizar_logos_documentos_primer_ciclo
            _actualizar_logos_documentos_primer_ciclo(
                db, id_registro, id_vinculacion, int(payload.IdEmpresaContratante)
            )

        db.commit()

        return {
            "ok": True,
            "IdRegistroPersonal": id_registro,
            "IdVinculacionLaboral": id_vinculacion,
            "NumeroCiclo": numero_ciclo,
            "TipoVinculacion": tipo_vinculacion,
            "EstadoVinculacion": estado_vinculacion,
            "IdEmpresaContratante": int(
                empresa["IdEmpresaContratante"]
            ),
            "CodigoEmpresa": empresa["Codigo"],
            "NombreEmpresa": empresa["Nombre"],
            "LogoEmpresa": empresa["Logo"],
            "VinculacionCreada": creada,
            "EmpresaAsignada": empresa_asignada,
        }

    except HTTPException:
        db.rollback()
        raise
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error al asignar empresa contratante: {e!s}",
        )


def _asegurar_vinculacion_nueva_desde_rq(
    db: Session, id_registro: int, usuario: str
) -> dict:
    """Respaldo al pasar a Contratación: vincula la empresa de una RQ inequívoca.

    La asignación inicial debe ocurrir al asociar el candidato a la RQ.
    Este respaldo NO crea reintegros ni modifica ciclos históricos.
    Se llama con RegistroPersonal bloqueado y dentro de la transacción actual.
    """
    empresas = db.execute(
        text("""
            SELECT DISTINCT rq."IdEmpresaContratante"
            FROM public."RQCandidato" rc
            JOIN public."RQOperaciones" rq
              ON rq."IdRQOperaciones" = rc."IdRQOperaciones"
            JOIN public."EmpresaContratante" ec
              ON ec."IdEmpresaContratante" = rq."IdEmpresaContratante"
            WHERE rc."IdRegistroPersonal" = :id_registro
              AND rc."Activo" = TRUE
              AND rq."TipoRQ" IN ('PERSONAL_NUEVO', 'REEMPLAZO')
              AND rq."IdEmpresaContratante" IS NOT NULL
              AND ec."Activo" = TRUE;
        """),
        {"id_registro": id_registro},
    ).scalars().all()

    if len(empresas) > 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "El aspirante tiene RQ activas de diferentes empresas. "
                "Revise la asociación antes de avanzar a Contratación."
            ),
        )
    if not empresas:
        return {"accion": "SIN_RQ_UNIVOCA", "IdVinculacionLaboral": None}

    id_empresa = int(empresas[0])
    ciclo_abierto = db.execute(
        text("""
            SELECT "IdVinculacionLaboral", "IdEmpresaContratante"
            FROM public."VinculacionLaboral"
            WHERE "IdRegistroPersonal" = :id_registro
              AND "EstadoVinculacion" IN ('EN_PROCESO', 'ACTIVO')
            ORDER BY "NumeroCiclo" DESC, "IdVinculacionLaboral" DESC
            LIMIT 1 FOR UPDATE;
        """),
        {"id_registro": id_registro},
    ).mappings().first()

    if ciclo_abierto:
        empresa_actual = ciclo_abierto["IdEmpresaContratante"]
        if empresa_actual is not None and int(empresa_actual) != id_empresa:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "La empresa de la RQ no coincide con la del ciclo "
                    "laboral abierto. No se modificó la vinculación."
                ),
            )
        if empresa_actual is None:
            db.execute(
                text("""
                    UPDATE public."VinculacionLaboral"
                    SET "IdEmpresaContratante" = :id_empresa,
                        "FechaActualizacion" = NOW(),
                        "UsuarioActualizacion" = :usuario
                    WHERE "IdVinculacionLaboral" = :id_vinculacion;
                """),
                {
                    "id_empresa": id_empresa,
                    "usuario": usuario,
                    "id_vinculacion": ciclo_abierto["IdVinculacionLaboral"],
                },
            )
            accion = "EMPRESA_ASIGNADA_A_CICLO_ABIERTO"
        else:
            accion = "CICLO_ABIERTO_EXISTENTE"
        return {
            "accion": accion,
            "IdVinculacionLaboral": int(ciclo_abierto["IdVinculacionLaboral"]),
            "IdEmpresaContratante": id_empresa,
        }

    # Si hay un ciclo anterior, el nuevo proceso puede ser un REINTEGRO.
    # Nunca crear automáticamente un ciclo NUEVO sobre ese histórico.
    existe_historico = db.execute(
        text("""
            SELECT 1 FROM public."VinculacionLaboral"
            WHERE "IdRegistroPersonal" = :id_registro LIMIT 1;
        """),
        {"id_registro": id_registro},
    ).first()
    if existe_historico:
        return {"accion": "HISTORICO_NO_MODIFICADO", "IdVinculacionLaboral": None}

    # También protege históricos migrados que todavía no tienen ciclo laboral.
    # Si ya hubo retiro o ingreso histórico, corresponde al flujo de reintegros.
    antecedente_laboral = db.execute(
        text("""
            SELECT (
                EXISTS (
                    SELECT 1 FROM public."RetiroLaboral"
                    WHERE "IdRegistroPersonal" = :id_registro
                )
                OR EXISTS (
                    SELECT 1 FROM public."ContratacionBasica"
                    WHERE "IdRegistroPersonal" = :id_registro
                )
                OR EXISTS (
                    SELECT 1 FROM public."RegistroPersonal"
                    WHERE "IdRegistroPersonal" = :id_registro
                      AND "FechaIngresoHistorica" IS NOT NULL
                )
            ) AS "EsHistorico";
        """),
        {"id_registro": id_registro},
    ).scalar()
    if antecedente_laboral:
        return {"accion": "HISTORICO_NO_MODIFICADO", "IdVinculacionLaboral": None}

    nuevo_ciclo = db.execute(
        text("""
            INSERT INTO public."VinculacionLaboral"
            (
                "IdRegistroPersonal", "NumeroCiclo", "TipoVinculacion",
                "EstadoVinculacion", "FechaInicioProceso", "FechaIngreso",
                "FechaRetiro", "IdCargo", "IdCliente", "Salario",
                "IdTipoContrato", "FechaCreacion", "FechaActualizacion",
                "UsuarioActualizacion", "IdEmpresaContratante"
            )
            VALUES
            (
                :id_registro, 1, 'NUEVO', 'EN_PROCESO', NOW(),
                NULL, NULL, NULL, NULL, NULL, NULL,
                NOW(), NOW(), :usuario, :id_empresa
            )
            RETURNING "IdVinculacionLaboral";
        """),
        {"id_registro": id_registro, "usuario": usuario, "id_empresa": id_empresa},
    ).scalar_one()
    return {
        "accion": "CICLO_CREADO_DESDE_RQ",
        "IdVinculacionLaboral": int(nuevo_ciclo),
        "IdEmpresaContratante": id_empresa,
    }


@router.get("/aspirantes/{id_registro}", response_model=RegistroPersonalOut)
def obtener_aspirante(
    id_registro: int,
    db: Session = Depends(get_db),
    current=Depends(require_consulta_aspirantes_operaciones),
):
    aspirante = _get_registro_personal_by_id(db, id_registro)

    if not aspirante:
        raise HTTPException(status_code=404, detail="Aspirante no encontrado")

    return aspirante


def _exigir_asignacion_guardada_para_contratacion(
    db: Session, id_registro: int, bloquear: bool = False,
) -> dict:
    """Comprueba la asignación persistida, no los datos precargados de la RQ/VL."""
    bloqueo_sql = " FOR UPDATE" if bloquear else ""
    asignacion = db.execute(
        text("""
            SELECT "IdAsignacionCargoCliente", "IdCargo", "IdCliente", "Salario"
            FROM public."AsignacionCargoCliente"
            WHERE "IdRegistroPersonal" = :id
            ORDER BY "FechaActualizacion" DESC NULLS LAST,
                     "FechaCreacion" DESC NULLS LAST,
                     "IdAsignacionCargoCliente" DESC
            LIMIT 1
        """ + bloqueo_sql),
        {"id": id_registro},
    ).mappings().first()
    valida = False
    if asignacion is not None:
        try:
            salario = float(asignacion["Salario"])
            valida = (
                int(asignacion["IdCargo"]) > 0
                and int(asignacion["IdCliente"]) > 0
                and isfinite(salario) and salario > 0
            )
        except (TypeError, ValueError, OverflowError):
            valida = False
    if not valida:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Asignación pendiente de guardar. No es posible avanzar a Contratación. "
                "Complete el cargo, cliente y salario y oprima Guardar en "
                "Asignación de cargo y cliente, incluso si los datos ya aparecen "
                "diligenciados desde la RQ. Luego intente nuevamente."
            ),
        )
    return dict(asignacion)


@router.get("/aspirantes/{id_registro}/asignacion-guardada")
def verificar_asignacion_guardada(
    id_registro: int,
    db: Session = Depends(get_db),
    current=Depends(require_roles_ids(ROL_SELECCION, ROL_TALENTO_HUMANO, ROL_CONTRATACION)),
):
    """Consulta de solo lectura utilizada al intentar avanzar a Contratación."""
    return {
        "success": True,
        "data": _exigir_asignacion_guardada_para_contratacion(db, id_registro),
    }


@router.put("/aspirantes/{id_registro}/estado")
def actualizar_estado_aspirante(
    id_registro: int,
    nuevo_estado: int = Query(...),
    usuario: str = Query(...),
    db: Session = Depends(get_db),
    current=Depends(require_roles_ids(ROL_SELECCION, ROL_TALENTO_HUMANO, ROL_CONTRATACION)),
):
    """
    Actualiza el estado general del aspirante.

    Cuando el aspirante entra realmente al estado 24
    (Avanza a Contratación) o al estado 27
    (Desiste del Proceso), registra el movimiento en
    HistorialEstadoContratacion dentro de la misma transacción.

    No altera los demás cambios de estado ni registra duplicados
    cuando el registro ya se encuentra en el mismo estado.
    """

    usuario_movimiento = (usuario or "sistema").strip() or "sistema"
    ahora = datetime.utcnow()

    try:
        # Bloquea el registro durante la transacción y obtiene
        # el estado real anterior antes de realizar el cambio.
        registro_actual = db.execute(
            text("""
                SELECT "IdEstadoProceso"
                FROM "RegistroPersonal"
                WHERE "IdRegistroPersonal" = :id
                FOR UPDATE
            """),
            {"id": id_registro},
        ).mappings().first()

        if not registro_actual:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Aspirante no encontrado",
            )

        estado_anterior = registro_actual.get("IdEstadoProceso")

        # El estado 25 se formaliza exclusivamente por el botón C, que valida
        # la empresa, activa el ciclo y conserva la trazabilidad salarial.
        if nuevo_estado == 25 and estado_anterior != 25:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Para marcar como Contratado utilice el botón C del módulo de Contratación.",
            )

        # La asignación real debe existir en AsignacionCargoCliente, incluso si
        # el candidato ya recibió los datos del cargo mediante una RQ.
        if nuevo_estado == 24:
            _exigir_asignacion_guardada_para_contratacion(db, id_registro, bloquear=True)

        # El estado 24 admite un primer proceso sin empresa y sin ciclo.
        # Conserva la asignación inequívoca de RQ, si existe, y los controles
        # de integridad de los ciclos; la empresa activa se exige en estado 25.
        resultado_vinculacion_rq = None
        vinculacion_actual = None
        if nuevo_estado == 24:
            if estado_anterior not in (25, 30, 31, 32, 33, 35):
                resultado_vinculacion_rq = _asegurar_vinculacion_nueva_desde_rq(
                    db, id_registro, usuario_movimiento
                )

            ciclos_abiertos = db.execute(text("""
                SELECT vl."IdVinculacionLaboral", vl."NumeroCiclo",
                       vl."TipoVinculacion", vl."EstadoVinculacion",
                       vl."IdEmpresaContratante"
                FROM public."VinculacionLaboral" vl
                WHERE vl."IdRegistroPersonal" = :id
                  AND vl."EstadoVinculacion" IN ('EN_PROCESO', 'ACTIVO')
                ORDER BY vl."NumeroCiclo" DESC NULLS LAST,
                         vl."IdVinculacionLaboral" DESC
                LIMIT 2 FOR UPDATE OF vl
            """), {"id": id_registro}).mappings().all()

            if len(ciclos_abiertos) > 1:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Existe más de una vinculación abierta. Revise el ciclo laboral antes de avanzar a Contratación.",
                )
            vinculacion_actual = ciclos_abiertos[0] if ciclos_abiertos else None

            if vinculacion_actual is None:
                # No usar el borrador sin ciclo para un reintegro o histórico.
                historico = db.execute(text("""
                    SELECT (
                        EXISTS (SELECT 1 FROM public."VinculacionLaboral"
                                WHERE "IdRegistroPersonal" = :id)
                        OR EXISTS (SELECT 1 FROM public."RetiroLaboral"
                                   WHERE "IdRegistroPersonal" = :id)
                        OR EXISTS (SELECT 1 FROM public."RegistroPersonal"
                                   WHERE "IdRegistroPersonal" = :id
                                     AND "FechaIngresoHistorica" IS NOT NULL)
                        OR EXISTS (SELECT 1 FROM public."HistorialEstadoContratacion"
                                   WHERE "IdRegistroPersonal" = :id
                                     AND ("EstadoNuevo" = 25 OR "EstadoAnterior" = 25))
                        OR (:estado <> 24 AND EXISTS (
                            SELECT 1 FROM public."ContratacionBasica"
                            WHERE "IdRegistroPersonal" = :id))
                    )
                """), {"id": id_registro, "estado": estado_anterior}).scalar()
                if historico or estado_anterior not in (18, 19, 20, 21, 22, 24, 26, 27, 28, 34):
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Existe un antecedente laboral. Inicie el ciclo correspondiente antes de avanzar a Contratación.",
                    )
            elif vinculacion_actual["EstadoVinculacion"] != "EN_PROCESO":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="No existe un ciclo laboral EN_PROCESO para esta Selección. Revise la vinculación antes de avanzar a Contratación.",
                )

            # Si la RQ creó el primer ciclo o asignó su empresa, sincronizar
            # los documentos como antes, sin inventar una empresa por defecto.
            if (
                vinculacion_actual
                and vinculacion_actual["IdEmpresaContratante"]
                and (resultado_vinculacion_rq or {}).get("accion") in (
                    "CICLO_CREADO_DESDE_RQ", "EMPRESA_ASIGNADA_A_CICLO_ABIERTO"
                )
                and vinculacion_actual["NumeroCiclo"] == 1
                and vinculacion_actual["TipoVinculacion"] == "NUEVO"
            ):
                from api.routers.seleccion_rq_routers import _actualizar_logos_documentos_primer_ciclo
                _actualizar_logos_documentos_primer_ciclo(
                    db, id_registro,
                    int(vinculacion_actual["IdVinculacionLaboral"]),
                    int(vinculacion_actual["IdEmpresaContratante"]),
                )

        # QA: entrevista obligatoria para entrar al estado 24.
        # Se conserva la entrevista cuando el mismo proceso vuelve desde Contratación.
        # En reintegros, no se acepta una entrevista de un ciclo laboral anterior.
        if nuevo_estado == 24:
            entrevista_cols = {
                fila[0] for fila in db.execute(text("""
                    SELECT column_name FROM information_schema.columns
                    WHERE table_schema = 'public' AND table_name = 'EntrevistaCandidato'
                """)).fetchall()
            }
            fk_entrevista = [
                col for col in ('IdRegistroPersonal', 'IdRegistroPerso')
                if col in entrevista_cols
            ]
            if not fk_entrevista:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail='No se puede verificar la entrevista del aspirante.',
                )

            condiciones_fk = ' OR '.join(f'"{col}" = :id' for col in fk_entrevista)
            parametros_entrevista = {"id": id_registro}
            filtro_ciclo = ''
            if vinculacion_actual is None:
                filtro_ciclo = ' AND "IdVinculacionLaboral" IS NULL'
            elif ('IdVinculacionLaboral' in entrevista_cols
                    and (vinculacion_actual.get('NumeroCiclo') or 1) > 1):
                filtro_ciclo = ' AND "IdVinculacionLaboral" = :vinculacion'
                parametros_entrevista['vinculacion'] = vinculacion_actual['IdVinculacionLaboral']

            existe_entrevista = db.execute(text(f"""
                SELECT 1 FROM public."EntrevistaCandidato"
                WHERE ({condiciones_fk}) {filtro_ciclo}
                LIMIT 1
            """), parametros_entrevista).scalar()
            if not existe_entrevista:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        'No es posible avanzar a Contratación. '
                        'Debe realizar y guardar la entrevista de Selección '
                        'correspondiente al proceso actual.'
                    ),
                )

        # Intervención 07: valoración académica guardada y reflejada en la
        # entrevista del ciclo actual. No se reutiliza una entrevista histórica.
        if nuevo_estado == 24:
            if vinculacion_actual is None:
                contextos_neutrales = db.execute(text("""
                    SELECT "IdVinculacionLaboral", "ContextoAcademicoSeleccion", "ContextoLaboralSeleccion"
                    FROM public."DatosSeleccion"
                    WHERE "IdRegistroPersonal" = :id
                      AND "IdVinculacionLaboral" IS NULL
                    LIMIT 2 FOR UPDATE
                """), {"id": id_registro}).mappings().all()
                if len(contextos_neutrales) > 1:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Hay datos de Selección duplicados para el proceso sin ciclo.",
                    )
                if not contextos_neutrales:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Guarde primero los Datos Personales de Selección.",
                    )
                contexto_actual = contextos_neutrales[0]
            else:
                contexto_actual = db.execute(text("""
                    SELECT "IdVinculacionLaboral", "ContextoAcademicoSeleccion", "ContextoLaboralSeleccion"
                    FROM public."VinculacionLaboral"
                    WHERE "IdRegistroPersonal" = :id
                      AND "IdVinculacionLaboral" = :ciclo
                      AND "EstadoVinculacion" = 'EN_PROCESO'
                    LIMIT 1 FOR UPDATE
                """), {"id": id_registro, "ciclo": vinculacion_actual["IdVinculacionLaboral"]}).mappings().first()
                if not contexto_actual:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="El ciclo laboral actual cambió. Vuelva a abrir el candidato.",
                    )
            contexto = (contexto_actual["ContextoAcademicoSeleccion"] or "").strip()
            if not contexto:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Guarde primero la descripción académica en Formación y Educación.",
                )
            entrevista_academica = db.execute(text(f"""
                SELECT "ContextoAcademicoSeleccion"
                FROM public."EntrevistaCandidato"
                WHERE ({condiciones_fk}) AND "IdVinculacionLaboral" IS NOT DISTINCT FROM CAST(:ciclo AS bigint)
                ORDER BY "FechaCreacion" DESC NULLS LAST, "IdEntrevista" DESC
                LIMIT 1
            """), {"id": id_registro, "ciclo": contexto_actual["IdVinculacionLaboral"]}).scalar()
            if (entrevista_academica or "").strip() != contexto:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Guarde nuevamente la entrevista con la descripción académica actual antes de avanzar a Contratación.",
                )

        # Intervención 07.016: contexto laboral vigente en la entrevista.
        if nuevo_estado == 24:
            contexto_laboral = (contexto_actual["ContextoLaboralSeleccion"] or "").strip()
            if not contexto_laboral:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Guarde primero el concepto final de las referencias en Referencias.",
                )
            entrevista_laboral = db.execute(text(f"""
                SELECT "ContextoLaboralSeleccion"
                FROM public."EntrevistaCandidato"
                WHERE ({condiciones_fk}) AND "IdVinculacionLaboral" IS NOT DISTINCT FROM CAST(:ciclo AS bigint)
                ORDER BY "FechaCreacion" DESC NULLS LAST, "IdEntrevista" DESC
                LIMIT 1
            """), {"id": id_registro, "ciclo": contexto_actual["IdVinculacionLaboral"]}).scalar()
            if (entrevista_laboral or "").strip() != contexto_laboral:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Guarde nuevamente la entrevista con el concepto final de las referencias actualizado antes de avanzar a Contratación.",
                )

        # QA: confirmación de referencias laborales obligatoria (documento 68).
        # Se verifica el archivo persistido, no solo el formulario diligenciado.
        # Para reintegros, nunca se acepta un documento de otro ciclo laboral.
        if nuevo_estado == 24:
            parametros_referencia = {"id": id_registro, "tipo": 68}
            filtro_vinculacion = ""
            if vinculacion_actual is None:
                filtro_vinculacion = ' AND rtd."IdVinculacionLaboral" IS NULL'
            elif (vinculacion_actual.get("NumeroCiclo") or 1) > 1:
                filtro_vinculacion = ' AND rtd."IdVinculacionLaboral" = :vinculacion'
                parametros_referencia["vinculacion"] = vinculacion_actual["IdVinculacionLaboral"]

            existe_referencia = db.execute(text(f"""
                SELECT 1
                FROM public."RelacionTipoDocumentacion" rtd
                INNER JOIN public."Documentos" d
                    ON d."IdDocumento" = rtd."IdDocumento"
                WHERE rtd."IdRegistroPersonal" = :id
                  AND d."IdTipoDocumentacion" = :tipo
                  AND d."DocumentoCargado" IS NOT NULL
                  AND octet_length(d."DocumentoCargado") > 0
                  {filtro_vinculacion}
                LIMIT 1
            """), parametros_referencia).scalar()

            if not existe_referencia:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        "No es posible avanzar a Contratación. "
                        "Debe guardar y adjuntar la confirmación de referencias laborales "
                        "(documento 68) correspondiente al proceso actual."
                    ),
                )

        # QA: todos los documentos de Seguridad obligatorios salvo 58, 61, 60 y 15.
        # Entrevista 67 y referencias 68 ya tienen validaciones específicas anteriores.
        if nuevo_estado == 24:
            tipos_obligatorios = {
                6: 'Antecedentes de policía',
                7: 'Antecedentes disciplinarios procuraduría',
                8: 'Antecedentes disciplinarios contraloría',
                9: 'Antecedentes disciplinarios rama judicial',
                17: 'Examen médico ingreso',
                21: 'Pruebas de conocimiento',
                73: 'Tratamiento de datos',
            }
            params_docs = {'id': id_registro, 'tipos': tuple(tipos_obligatorios)}
            filtro_docs = ''
            if vinculacion_actual is None:
                filtro_docs = ' AND rtd."IdVinculacionLaboral" IS NULL'
            elif (vinculacion_actual.get('NumeroCiclo') or 1) > 1:
                filtro_docs = ' AND rtd."IdVinculacionLaboral" = :vinculacion'
                params_docs['vinculacion'] = vinculacion_actual['IdVinculacionLaboral']

            filas_docs = db.execute(text(f"""
                SELECT DISTINCT d."IdTipoDocumentacion"
                FROM public."RelacionTipoDocumentacion" rtd
                JOIN public."Documentos" d ON d."IdDocumento" = rtd."IdDocumento"
                WHERE rtd."IdRegistroPersonal" = :id
                  AND d."IdTipoDocumentacion" IN (6, 7, 8, 9, 17, 21, 73, 42)
                  AND d."DocumentoCargado" IS NOT NULL
                  AND octet_length(d."DocumentoCargado") > 0
                  {filtro_docs}
            """), {k: v for k, v in params_docs.items() if k != 'tipos'}).scalars().all()
            existentes = {int(tipo) for tipo in filas_docs}
            # Equivalencia visual ya existente: firma digital 42 cubre tratamiento 73.
            if 42 in existentes:
                existentes.add(73)
            faltantes = [nombre for tipo, nombre in tipos_obligatorios.items() if tipo not in existentes]
            if faltantes:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=('No es posible avanzar a Contratación: faltan documentos obligatorios de Seguridad. '
                            'Documentos pendientes: ' + '; '.join(faltantes)),
                )

        # Protección exclusiva para usuarios que operan únicamente con rol de Selección.
        # No interfiere con los cambios realizados por Contratación o Talento Humano.
        roles_ids = {
            int(rol_id)
            for rol_id in (current.get("roles_ids") or [])
            if str(rol_id).isdigit()
        }
        es_solo_seleccion = (
            ROL_SELECCION in roles_ids
            and ROL_CONTRATACION not in roles_ids
            and ROL_TALENTO_HUMANO not in roles_ids
        )

        estados_protegidos = {24, 25, 30, 31, 32, 33, 35}
        estados_seleccion = {18, 19, 20, 21, 22, 26, 27, 28, 34}

        if (
            es_solo_seleccion
            and estado_anterior in estados_protegidos
            and nuevo_estado in estados_seleccion
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"El registro se encuentra en un estado protegido "
                    f"({estado_anterior}) y no puede regresar al flujo de Selección."
                ),
            )

        db.execute(
            text("""
                UPDATE "RegistroPersonal"
                SET "IdEstadoProceso" = :nuevo_estado,
                    "FechaActualizacion" = :fecha,
                    "UsuarioActualizacion" = :usuario
                WHERE "IdRegistroPersonal" = :id
            """),
            {
                "nuevo_estado": nuevo_estado,
                "fecha": ahora,
                "usuario": usuario_movimiento,
                "id": id_registro,
            },
        )

        historial_registrado = False

        # Registra únicamente transiciones reales hacia:
        # 24 = Avanza a Contratación
        # 27 = Desiste del Proceso
        #
        # Si ya se encuentra en el mismo estado y vuelven a guardar,
        # no genera una fila duplicada.
        if nuevo_estado in (24, 27) and estado_anterior != nuevo_estado:
            db.execute(
                text("""
                    INSERT INTO public."HistorialEstadoContratacion"
                    (
                        "IdRegistroPersonal",
                        "EstadoAnterior",
                        "EstadoNuevo",
                        "FechaMovimiento",
                        "UsuarioMovimiento"
                    )
                    VALUES
                    (
                        :id_registro,
                        :estado_anterior,
                        :estado_nuevo,
                        NOW(),
                        :usuario
                    )
                """),
                {
                    "id_registro": id_registro,
                    "estado_anterior": estado_anterior,
                    "estado_nuevo": nuevo_estado,
                    "usuario": usuario_movimiento,
                },
            )
            historial_registrado = True

        db.commit()

    except HTTPException:
        db.rollback()
        raise
    except SQLAlchemyError as e:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail=f"Error al actualizar el estado: {e!s}",
        )

    return {
        "message": "Estado actualizado correctamente",
        "idRegistroPersonal": id_registro,
        "estadoAnterior": estado_anterior,
        "nuevoEstado": nuevo_estado,
        "usuario": usuario_movimiento,
        "historialContratacionRegistrado": historial_registrado,
        "vinculacionRQ": resultado_vinculacion_rq,
    }


@router.get("/aspirante_detalle/{id}")
def obtener_registro_personal(
    id: int,
    db: Session = Depends(get_db),
    current=Depends(require_roles_ids(ROL_SELECCION)),
):
    """
    Endpoint legado del detalle de Selección.

    Se conserva exactamente con la forma de respuesta actual para no romper
    AspiranteDetailModal ni otros consumidores existentes. La separación por
    ciclos se expone en /aspirante_detalle/{id}/ciclos.
    """
    referencias = (
        db.query(RegistroPersonal)
        .filter(RegistroPersonal.IdRegistroPersonal == id)
        .all()
    )

    if not referencias:
        raise HTTPException(
            status_code=404,
            detail="No se encontraron registros de aspirante para ese ID",
        )

    return referencias


@router.get("/aspirante_detalle/{id}/ciclos")
def obtener_detalle_aspirante_por_ciclos(
    id: int,
    db: Session = Depends(get_db),
    current=Depends(
        require_roles_ids(
            ROL_SUPER_ADMIN,
            ROL_SELECCION,
            ROL_TALENTO_HUMANO,
            ROL_CONTRATACION,
            ROL_DESARROLLADOR,
        )
    ),
):
    """
    Consulta de apoyo para Selección que separa la información laboral
    dependiente de VinculacionLaboral.

    IMPORTANTE:
    - Solo consulta; no inserta, no actualiza y no elimina.
    - No reemplaza el endpoint legado /aspirante_detalle/{id}.
    - No toca Documentos, DatosSeleccion ni Entrevista en esta fase.
    - Conserva registros legacy cuyo IdVinculacionLaboral es NULL dentro
      del histórico, para no perder información anterior a la separación
      por ciclos.
    """

    persona = db.execute(
        text(
            """
            SELECT
                rp."IdRegistroPersonal",
                rp."NumeroIdentificacion",
                rp."Nombres",
                rp."Apellidos",
                rp."IdEstadoProceso",
                rp."FechaIngresoHistorica",
                rp."FechaCreacion",
                rp."FechaActualizacion",
                rp."UsuarioActualizacion"
            FROM public."RegistroPersonal" rp
            WHERE rp."IdRegistroPersonal" = :id
            LIMIT 1;
            """
        ),
        {"id": id},
    ).mappings().first()

    if not persona:
        raise HTTPException(
            status_code=404,
            detail="No se encontraron registros de aspirante para ese ID",
        )

    vinculaciones = db.execute(
        text(
            """
            SELECT
                vl."IdVinculacionLaboral",
                vl."IdRegistroPersonal",
                vl."NumeroCiclo",
                vl."TipoVinculacion",
                vl."EstadoVinculacion",
                vl."FechaInicioProceso",
                vl."FechaIngreso",
                vl."FechaRetiro",
                vl."IdCargo",
                vl."IdCliente",
                vl."Salario",
                vl."IdTipoContrato",
                vl."FechaVencimientoContrato",
                vl."FechaCreacion",
                vl."FechaActualizacion",
                vl."UsuarioActualizacion",
                vl."IdEmpresaContratante",
                ec."Codigo" AS "CodigoEmpresa",
                ec."Nombre" AS "NombreEmpresa",
                ec."Logo" AS "LogoEmpresa"
            FROM public."VinculacionLaboral" vl
            LEFT JOIN public."EmpresaContratante" ec
                ON ec."IdEmpresaContratante" = vl."IdEmpresaContratante"
            WHERE vl."IdRegistroPersonal" = :id
            ORDER BY
                vl."NumeroCiclo" DESC,
                vl."IdVinculacionLaboral" DESC;
            """
        ),
        {"id": id},
    ).mappings().all()

    vinculacion_actual = next(
        (
            dict(v)
            for v in vinculaciones
            if str(v.get("EstadoVinculacion") or "").strip().upper()
            in {"EN_PROCESO", "ACTIVO"}
        ),
        None,
    )

    if vinculacion_actual is None and vinculaciones:
        vinculacion_actual = dict(vinculaciones[0])

    id_vinculacion_actual = (
        int(vinculacion_actual["IdVinculacionLaboral"])
        if vinculacion_actual
        and vinculacion_actual.get("IdVinculacionLaboral") is not None
        else None
    )

    nucleo_rows = db.execute(
        text(
            """
            SELECT
                nf."IdNucleoFamiliar",
                nf."IdRegistroPersonal",
                nf."IdVinculacionLaboral",
                nf."Nombre",
                nf."Parentesco",
                nf."Edad",
                nf."Ocupacion",
                nf."Telefono",
                nf."Observaciones",
                nf."DependeEconomicamente",
                nf."TieneparentescoEnLaEmpresa",
                nf."NombreFamiliarEmpresa",
                nf."CargoDesempenaEmpresa",
                nf."CedulaFamiliarEmpresa",
                nf."ParentescoFamiliarEmpresa"
            FROM public."NucleoFamiliar" nf
            WHERE nf."IdRegistroPersonal" = :id
            ORDER BY nf."IdNucleoFamiliar";
            """
        ),
        {"id": id},
    ).mappings().all()

    referencias_rows = db.execute(
        text(
            """
            SELECT
                r."IdReferencia",
                r."IdRegistroPersonal",
                r."IdVinculacionLaboral",
                r."IdTipoReferencia",
                r."Nombre",
                r."Telefono",
                r."Parentesco",
                r."TiempoConocerlo",
                r."FechaCreacion",
                r."FechaActualizacion"
            FROM public."Referencia" r
            WHERE r."IdRegistroPersonal" = :id
            ORDER BY r."IdReferencia";
            """
        ),
        {"id": id},
    ).mappings().all()

    experiencia_rows = db.execute(
        text(
            """
            SELECT
                el."IdExperienciaLaboral",
                el."IdRegistroPersonal",
                el."IdVinculacionLaboral",
                el."Cargo",
                el."Compania",
                el."TiempoDuracion",
                el."Funciones",
                el."JefeInmediato",
                el."TelefonoJefe",
                el."TieneExperienciaPrevia"
            FROM public."ExperienciaLaboral" el
            WHERE el."IdRegistroPersonal" = :id
            ORDER BY el."IdExperienciaLaboral";
            """
        ),
        {"id": id},
    ).mappings().all()

    def separar_por_ciclo(rows):
        actuales = []
        historicos = []

        for row in rows:
            item = dict(row)
            id_vinc = item.get("IdVinculacionLaboral")

            if (
                id_vinculacion_actual is not None
                and id_vinc is not None
                and int(id_vinc) == id_vinculacion_actual
            ):
                actuales.append(item)
            else:
                historicos.append(item)

        return actuales, historicos

    nucleo_actual, nucleo_historico = separar_por_ciclo(nucleo_rows)
    referencias_actuales, referencias_historicas = separar_por_ciclo(
        referencias_rows
    )
    experiencia_actual, experiencia_historica = separar_por_ciclo(
        experiencia_rows
    )

    vinculaciones_historicas = [
        dict(v)
        for v in vinculaciones
        if (
            id_vinculacion_actual is None
            or v.get("IdVinculacionLaboral") is None
            or int(v["IdVinculacionLaboral"]) != id_vinculacion_actual
        )
    ]

    # Consulta adicional: la empresa de una RQ de personal nuevo no debe
    # confundirse con la empresa de un ciclo laboral anterior.
    rq_empresa = db.execute(
        text("""
            SELECT rq."IdRQOperaciones", rq."IdEmpresaContratante",
                   ec."Codigo" AS "CodigoEmpresa",
                   ec."Nombre" AS "NombreEmpresa"
            FROM public."RQCandidato" rc
            JOIN public."RQOperaciones" rq
              ON rq."IdRQOperaciones" = rc."IdRQOperaciones"
            JOIN public."EmpresaContratante" ec
              ON ec."IdEmpresaContratante" = rq."IdEmpresaContratante"
            WHERE rc."IdRegistroPersonal" = :id
              AND rc."Activo" = TRUE
              AND rq."TipoRQ" IN ('PERSONAL_NUEVO', 'REEMPLAZO')
              AND rq."IdEmpresaContratante" IS NOT NULL
            ORDER BY rc."IdRQCandidato" DESC
            LIMIT 1;
        """),
        {"id": id},
    ).mappings().first()

    return {
        "ok": True,
        "soloConsulta": True,
        "empresaRequisicionActiva": dict(rq_empresa) if rq_empresa else None,
        "persona": dict(persona),
        "esReintegroActual": bool(
            vinculacion_actual
            and str(
                vinculacion_actual.get("TipoVinculacion") or ""
            ).strip().upper()
            == "REINTEGRO"
        ),
        "vinculacionActual": vinculacion_actual,
        "vinculacionesHistoricas": vinculaciones_historicas,
        "actual": {
            "nucleoFamiliar": nucleo_actual,
            "referencias": referencias_actuales,
            "experienciaLaboral": experiencia_actual,
        },
        "historico": {
            "nucleoFamiliar": nucleo_historico,
            "referencias": referencias_historicas,
            "experienciaLaboral": experiencia_historica,
        },
        "pendienteSepararEnSiguientesFases": [
            "Documentos",
            "DatosSeleccion",
            "Entrevista",
        ],
    }


@router.put("/registro-personal/full/{id_registro}", response_model=RegistroPersonalOut)
def actualizar_registro_personal_full(
    id_registro: int,
    payload: RegistroPersonalCreate,
    db: Session = Depends(get_db)
):
    try:
        config_row = db.execute(
            text('SELECT "Valor" FROM "Configuracion" WHERE "Nombre" = :nombre LIMIT 1'),
            {"nombre": "RegistrosActualzacionesPermitidos"}
        ).first()

        if not config_row:
            raise HTTPException(status_code=500, detail="No se encontró configuración para RegistrosActualizacionesPermitidos")

        valor_config = int(config_row[0])

        contador_row = db.execute(
            text('SELECT "Contador" FROM "ContadorRegistroPersonal" WHERE "IdRegistroPersonal" = :id LIMIT 1'),
            {"id": id_registro}
        ).first()

        if not contador_row:
            raise HTTPException(status_code=400, detail="No se encontró contador para el registro personal")

        contador_actual = int(contador_row[0])

        if valor_config <= contador_actual:
            raise HTTPException(
                status_code=400,
                detail="No es posible actualizar el registro ya que alcanzó el límite permitido para actualizar. Para más información, contactar con el área de Talento Humano."
            )

        registro = actualizar_registro(db, id_registro, payload)
        return registro

    except HTTPException as e:
        raise e
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error controlado {e!s}",
        )


@router.post("/experiencia-laboral")
def crear_experiencia_laboral_seleccion_endpoint(
    payload: ExperienciaLaboralCreateSeleccionSchema,
    db: Session = Depends(get_db),
):
    return crear_experiencia_laboral_seleccion(db, payload)


@router.delete("/experiencia-laboral/{id_experiencia_laboral}")
def eliminar_experiencia_laboral_endpoint(
    id_experiencia_laboral: int,
    db: Session = Depends(get_db),
):
    return eliminar_experiencia_laboral_seleccion(
        db,
        id_experiencia_laboral
    )
