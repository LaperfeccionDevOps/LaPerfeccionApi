
# app/infrastructure/security/comercial_guard.py

from fastapi import Depends, HTTPException, status
from sqlalchemy import text
from sqlalchemy.orm import Session

from infrastructure.db.deps import get_db
from infrastructure.security.auth_dependencies import get_current_user


# ============================================================
# ROLES Y PERMISOS EXISTENTES
# ============================================================

ROL_SUPER_ADMIN = 5
NOMBRE_ROL_COMERCIAL = "Comercial"

PERMISO_COMERCIAL_LEAD_CREAR = "COMERCIAL_LEAD_CREAR"


# ============================================================
# VALIDACIONES INTERNAS
# ============================================================

def _obtener_roles_ids(current: dict) -> set[int]:
    roles_ids = set()

    for id_rol in current.get("roles_ids") or []:
        try:
            roles_ids.add(int(id_rol))
        except (TypeError, ValueError):
            continue

    return roles_ids


def _es_rol_comercial(roles_ids: set[int], db: Session) -> bool:
    if not roles_ids:
        return False

    ids_comercial = db.execute(
        text("""
            SELECT "IdRol"
            FROM public."Roles"
            WHERE "NombreRol" = :nombre_rol
        """),
        {"nombre_rol": NOMBRE_ROL_COMERCIAL},
    ).scalars().all()

    return len(ids_comercial) == 1 and ids_comercial[0] in roles_ids


def _validar_usuario_activo(current: dict):
    usuario = current.get("usuario")

    if usuario is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Usuario no autenticado.",
        )

    if usuario.HashEstado != "ACTIVO":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="El usuario no se encuentra activo.",
        )

    return usuario


def _tiene_permiso_comercial(
    current: dict,
    db: Session,
    codigo: str,
) -> bool:

    usuario = _validar_usuario_activo(current)

    resultado = db.execute(
        text("""
            SELECT EXISTS (
                SELECT 1
                FROM public."UsuarioPermiso" up
                INNER JOIN public."Permiso" p
                    ON p."IdPermiso" = up."IdPermiso"
                INNER JOIN public."Usuario" u
                    ON u."IdUsuario" = up."IdUsuario"
                WHERE up."IdUsuario" = :id_usuario
                  AND p."Codigo" = :codigo
                  AND up."Activo" = TRUE
                  AND p."Activo" = TRUE
                  AND u."HashEstado" = 'ACTIVO'
            )
        """),
        {
            "id_usuario": usuario.IdUsuario,
            "codigo": codigo,
        },
    ).scalar()

    return bool(resultado)


# ============================================================
# CAPACIDADES DEL USUARIO EN COMERCIAL
# ============================================================

def obtener_permisos_comercial(
    current: dict,
    db: Session,
) -> dict:

    _validar_usuario_activo(current)

    roles_ids = _obtener_roles_ids(current)

    es_super_admin = ROL_SUPER_ADMIN in roles_ids
    es_comercial = _es_rol_comercial(roles_ids, db)

    # SuperAdmin tiene acceso exclusivamente de consulta.
    # Esta restriccion prevalece sobre otros roles o permisos.
    if es_super_admin:
        return {
            "puede_acceder": True,
            "puede_crear_lead": False,
            "puede_consultar": True,
            "puede_gestionar": False,
            "puede_asignar_permisos": True,
        }

    # El rol Comercial tiene gestion completa.
    if es_comercial:
        return {
            "puede_acceder": True,
            "puede_crear_lead": True,
            "puede_consultar": True,
            "puede_gestionar": True,
            "puede_asignar_permisos": False,
        }

    # Otros roles requieren permiso adicional activo.
    puede_crear = _tiene_permiso_comercial(
        current,
        db,
        PERMISO_COMERCIAL_LEAD_CREAR,
    )

    return {
        "puede_acceder": puede_crear,
        "puede_crear_lead": puede_crear,
        "puede_consultar": False,
        "puede_gestionar": False,
        "puede_asignar_permisos": False,
    }


# ============================================================
# DEPENDENCIAS DE SEGURIDAD PARA ENDPOINTS
# ============================================================

def require_comercial_acceso(
    current=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    permisos = obtener_permisos_comercial(current, db)

    if not permisos["puede_acceder"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tienes acceso al modulo Comercial.",
        )

    return current


def require_comercial_crear_lead(
    current=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    permisos = obtener_permisos_comercial(current, db)

    if not permisos["puede_crear_lead"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tienes permiso para crear Leads.",
        )

    return current


def require_comercial_consulta(
    current=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    permisos = obtener_permisos_comercial(current, db)

    if not permisos["puede_consultar"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tienes permiso para consultar Leads.",
        )

    return current


def require_comercial_gestion(
    current=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    permisos = obtener_permisos_comercial(current, db)

    if not permisos["puede_gestionar"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tienes permiso para gestionar Leads.",
        )

    return current


def require_comercial_asignar_permisos(
    current=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    permisos = obtener_permisos_comercial(current, db)

    if not permisos["puede_asignar_permisos"]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo SuperAdmin puede asignar permisos.",
        )

    return current
