
# ruff: noqa: B008

import logging

from fastapi import APIRouter, Depends, HTTPException, Path
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from infrastructure.db.deps import get_db
from infrastructure.security.role_guard import require_roles_ids

from domain.schemas.seleccion_perfil_zona_schema import (
    PerfilZonaSeleccionUpsertRequest,
    PerfilZonaSeleccionResponse,
)


logger = logging.getLogger(__name__)


router = APIRouter(
    prefix="/api/seleccion/perfil-zona",
    tags=["Seleccion - Perfil y Zona"],
)


require_seleccion = require_roles_ids(2)


# ============================================================
# VALIDACIONES INDEPENDIENTES
# ============================================================

def _validar_aspirante(
    db: Session,
    id_registro_personal: int,
):
    existe = db.execute(
        text("""
            SELECT 1
            FROM public."RegistroPersonal"
            WHERE "IdRegistroPersonal" = :id
        """),
        {"id": id_registro_personal},
    ).scalar()

    if existe is None:
        raise HTTPException(
            status_code=404,
            detail="El aspirante no existe.",
        )


def _validar_perfil(
    db: Session,
    id_perfil: int,
):
    existe = db.execute(
        text("""
            SELECT 1
            FROM public."PerfilRQ"
            WHERE "IdPerfilRQ" = :id
              AND COALESCE("Activo", true) = true
        """),
        {"id": id_perfil},
    ).scalar()

    if existe is None:
        raise HTTPException(
            status_code=422,
            detail="El perfil seleccionado no existe o está inactivo.",
        )


def _validar_zona(
    db: Session,
    id_zona: int,
):
    existe = db.execute(
        text("""
            SELECT 1
            FROM public."TipoZonaSeleccion"
            WHERE "IdZonaSeleccion" = :id
              AND "Activo" = true
        """),
        {"id": id_zona},
    ).scalar()

    if existe is None:
        raise HTTPException(
            status_code=422,
            detail="La zona seleccionada no existe o está inactiva.",
        )


def _usuario_actual(current) -> str:

    usuario = current.get("usuario")

    nombre = getattr(
        usuario,
        "NombreUsuario",
        None,
    )

    if not isinstance(nombre, str) or not nombre.strip():
        raise HTTPException(
            status_code=401,
            detail="No se pudo identificar al usuario autenticado.",
        )

    nombre = nombre.strip()

    if len(nombre) > 150:
        raise HTTPException(
            status_code=422,
            detail="El nombre de usuario supera la longitud permitida.",
        )

    return nombre


# ============================================================
# 01. CATALOGO DE PERFILES
# ============================================================

@router.get("/perfiles")
def listar_perfiles(
    db: Session = Depends(get_db),
    current=Depends(require_seleccion),
):
    rows = db.execute(
        text("""
            SELECT
                "IdPerfilRQ",
                "CodigoPerfil",
                "DescripcionPerfil",
                "Genero",
                "NivelEscolaridad",
                "Observaciones"
            FROM public."PerfilRQ"
            WHERE COALESCE("Activo", true) = true
            ORDER BY "IdPerfilRQ" ASC
        """)
    ).mappings().all()

    return {
        "success": True,
        "data": [dict(row) for row in rows],
    }


# ============================================================
# 02. CATALOGO DE ZONAS
# ============================================================

@router.get("/zonas")
def listar_zonas(
    db: Session = Depends(get_db),
    current=Depends(require_seleccion),
):
    rows = db.execute(
        text("""
            SELECT
                "IdZonaSeleccion",
                "NombreZona"
            FROM public."TipoZonaSeleccion"
            WHERE "Activo" = true
            ORDER BY "OrdenVisualizacion" ASC NULLS LAST,
                     "NombreZona" ASC
        """)
    ).mappings().all()

    return {
        "success": True,
        "data": [dict(row) for row in rows],
    }


# ============================================================
# 03. CONSULTAR ASIGNACION DEL ASPIRANTE
# ============================================================

@router.get("/{id_registro_personal}")
def obtener_asignacion(
    id_registro_personal: int = Path(..., gt=0),
    db: Session = Depends(get_db),
    current=Depends(require_seleccion),
):
    _validar_aspirante(
        db,
        id_registro_personal,
    )

    row = db.execute(
        text("""
            SELECT
                "IdAsignacionPerfilZonaSeleccion",
                "IdRegistroPersonal",
                "IdPerfilRQ",
                "IdZonaSeleccion",
                "FechaCreacion",
                "FechaActualizacion",
                "UsuarioActualizacion"
            FROM public."AsignacionPerfilZonaSeleccion"
            WHERE "IdRegistroPersonal" = :id
        """),
        {"id": id_registro_personal},
    ).mappings().first()

    if row is None:
        return {
            "success": True,
            "data": {
                "IdAsignacionPerfilZonaSeleccion": None,
                "IdRegistroPersonal": id_registro_personal,
                "IdPerfilRQ": None,
                "IdZonaSeleccion": None,
                "FechaCreacion": None,
                "FechaActualizacion": None,
                "UsuarioActualizacion": None,
            },
        }

    return {
        "success": True,
        "data": dict(row),
    }


# ============================================================
# 04. GUARDAR O ACTUALIZAR PERFIL Y ZONA
# ============================================================

@router.patch(
    "/{id_registro_personal}",
    response_model=PerfilZonaSeleccionResponse,
)
def guardar_asignacion(
    payload: PerfilZonaSeleccionUpsertRequest,
    id_registro_personal: int = Path(..., gt=0),
    db: Session = Depends(get_db),
    current=Depends(require_seleccion),
):
    usuario = _usuario_actual(current)

    try:

        _validar_aspirante(
            db,
            id_registro_personal,
        )

        if payload.IdPerfilRQ is not None:
            _validar_perfil(
                db,
                payload.IdPerfilRQ,
            )

        if payload.IdZonaSeleccion is not None:
            _validar_zona(
                db,
                payload.IdZonaSeleccion,
            )

        row = db.execute(
            text("""
                INSERT INTO public."AsignacionPerfilZonaSeleccion"
                AS asignacion (
                    "IdRegistroPersonal",
                    "IdPerfilRQ",
                    "IdZonaSeleccion",
                    "FechaCreacion",
                    "FechaActualizacion",
                    "UsuarioActualizacion"
                )
                VALUES (
                    :id_registro_personal,
                    :id_perfil,
                    :id_zona,
                    NOW(),
                    NOW(),
                    :usuario
                )
                ON CONFLICT ("IdRegistroPersonal")
                DO UPDATE SET

                    "IdPerfilRQ" = COALESCE(
                        EXCLUDED."IdPerfilRQ",
                        asignacion."IdPerfilRQ"
                    ),

                    "IdZonaSeleccion" = COALESCE(
                        EXCLUDED."IdZonaSeleccion",
                        asignacion."IdZonaSeleccion"
                    ),

                    "FechaActualizacion" = NOW(),

                    "UsuarioActualizacion" =
                        EXCLUDED."UsuarioActualizacion"

                RETURNING
                    "IdAsignacionPerfilZonaSeleccion",
                    "IdRegistroPersonal",
                    "IdPerfilRQ",
                    "IdZonaSeleccion",
                    "FechaCreacion",
                    "FechaActualizacion",
                    "UsuarioActualizacion"
            """),
            {
                "id_registro_personal": id_registro_personal,
                "id_perfil": payload.IdPerfilRQ,
                "id_zona": payload.IdZonaSeleccion,
                "usuario": usuario,
            },
        ).mappings().one()

        resultado = PerfilZonaSeleccionResponse.model_validate(
            dict(row)
        )

        db.commit()

        return resultado

    except HTTPException:
        db.rollback()
        raise

    except SQLAlchemyError:
        db.rollback()

        logger.exception(
            "Error guardando perfil y zona del aspirante %s",
            id_registro_personal,
        )

        raise HTTPException(
            status_code=500,
            detail="No fue posible guardar la asignación de perfil y zona.",
        )

    except Exception:
        db.rollback()
        raise
