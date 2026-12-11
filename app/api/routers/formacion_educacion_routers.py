from typing import Optional, Union, Any, Dict
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from sqlalchemy import text

from infrastructure.db.deps import get_db
from infrastructure.security.role_guard import require_roles_ids

router = APIRouter(
    prefix="/api/candidatos",
    tags=["candidatos - formacion"],
)

# ─────────────────────────────────────────────
# Normalizador: EstudiaActualmente (DB es VARCHAR)
# ─────────────────────────────────────────────
def _normalizar_estudia_actualmente(valor: Optional[Union[bool, str]]) -> Optional[str]:
    if valor is None:
        return None
    if isinstance(valor, bool):
        return "Si" if valor else "No"

    s = str(valor).strip().lower()
    if s in {"si", "sí", "s", "true", "1", "y", "yes"}:
        return "Si"
    if s in {"no", "n", "false", "0"}:
        return "No"
    return str(valor).strip()


# ─────────────────────────────────────────────
# Schemas (solo los 4 campos pedidos)
# ─────────────────────────────────────────────
class FormacionEducacionUpdate(BaseModel):
    IdNivelEducativo: Optional[int] = Field(default=None)
    EstudiaActualmente: Optional[Union[bool, str]] = Field(default=None)
    DescripcionFormacionAcademica: Optional[str] = Field(default=None, max_length=500)
    IdTipoEstadoFormacion: Optional[int] = Field(default=None)

    UsuarioActualizacion: Optional[str] = Field(default=None, max_length=100)

    class Config:
        extra = "forbid"


class FormacionEducacionOut(BaseModel):
    IdRegistroPersonal: int
    IdNivelEducativo: Optional[int] = None
    EstudiaActualmente: Optional[str] = None
    DescripcionFormacionAcademica: Optional[str] = None
    IdTipoEstadoFormacion: Optional[int] = None


def _row_to_out(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "IdRegistroPersonal": row.get("IdRegistroPersonal"),
        "IdNivelEducativo": row.get("IdNivelEducativo"),
        "EstudiaActualmente": row.get("EstudiaActualmente"),
        "DescripcionFormacionAcademica": row.get("DescripcionFormacionAcademica"),
        "IdTipoEstadoFormacion": row.get("IdTipoEstadoFormacion"),
    }


# ─────────────────────────────────────────────
# SQL (con comillas porque tu tabla/columnas están en CamelCase)
# ─────────────────────────────────────────────
SQL_SELECT = """
SELECT
  "IdRegistroPersonal",
  "IdNivelEducativo",
  "EstudiaActualmente",
  "DescripcionFormacionAcademica",
  "IdTipoEstadoFormacion"
FROM public."RegistroPersonal"
WHERE "IdRegistroPersonal" = :id_registro_personal
"""

SQL_EXISTS = """
SELECT 1
FROM public."RegistroPersonal"
WHERE "IdRegistroPersonal" = :id_registro_personal
"""

SQL_UPDATE = """
UPDATE public."RegistroPersonal"
SET
  "IdNivelEducativo" = COALESCE(:id_nivel_educativo, "IdNivelEducativo"),
  "EstudiaActualmente" = COALESCE(:estudia_actualmente, "EstudiaActualmente"),
  "DescripcionFormacionAcademica" = COALESCE(:descripcion_formacion_academica, "DescripcionFormacionAcademica"),
  "IdTipoEstadoFormacion" = COALESCE(:id_tipo_estado_formacion, "IdTipoEstadoFormacion"),
  "FechaActualizacion" = NOW(),
  "UsuarioActualizacion" = COALESCE(:usuario_actualizacion, "UsuarioActualizacion")
WHERE "IdRegistroPersonal" = :id_registro_personal
RETURNING
  "IdRegistroPersonal",
  "IdNivelEducativo",
  "EstudiaActualmente",
  "DescripcionFormacionAcademica",
  "IdTipoEstadoFormacion"
"""


# ─────────────────────────────────────────────
# Endpoints
# ─────────────────────────────────────────────
@router.get("/{id_registro_personal}/formacion-educacion", response_model=FormacionEducacionOut)
def obtener_formacion_educacion(
    id_registro_personal: int,
    db: Session = Depends(get_db),
):
    row = db.execute(
        text(SQL_SELECT),
        {"id_registro_personal": id_registro_personal},
    ).mappings().first()

    if not row:
        raise HTTPException(
            status_code=404,
            detail=f"No existe RegistroPersonal con IdRegistroPersonal={id_registro_personal}",
        )

    return _row_to_out(row)


@router.put("/{id_registro_personal}/formacion-educacion", response_model=FormacionEducacionOut)
def guardar_actualizar_formacion_educacion(
    id_registro_personal: int,
    payload: FormacionEducacionUpdate,
    db: Session = Depends(get_db),
):
    exists = db.execute(
        text(SQL_EXISTS),
        {"id_registro_personal": id_registro_personal},
    ).first()

    if not exists:
        raise HTTPException(
            status_code=404,
            detail=f"No existe RegistroPersonal con IdRegistroPersonal={id_registro_personal}",
        )

    params = {
        "id_registro_personal": id_registro_personal,
        "id_nivel_educativo": payload.IdNivelEducativo,
        "estudia_actualmente": _normalizar_estudia_actualmente(payload.EstudiaActualmente),
        "descripcion_formacion_academica": payload.DescripcionFormacionAcademica,
        "id_tipo_estado_formacion": payload.IdTipoEstadoFormacion,
        "usuario_actualizacion": payload.UsuarioActualizacion,
    }

    try:
        row = db.execute(text(SQL_UPDATE), params).mappings().first()
        db.commit()
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail=f"Error actualizando Formación/Educación en RegistroPersonal: {str(e)}",
        )

    if not row:
        raise HTTPException(status_code=500, detail="No fue posible actualizar (sin retorno).")

    return _row_to_out(row)


# Intervención 07: valoración de Selección independiente del aspirante.
class FormacionSeleccionUpdate(BaseModel):
    IdNivelEducativo: Optional[int] = None
    EstudiaActualmente: Optional[Union[bool, str]] = None
    IdTipoEstadoFormacion: Optional[int] = None
    ContextoAcademicoSeleccion: str
    IdVinculacionLaboral: int = Field(gt=0)

    class Config:
        extra = "forbid"


def _ciclo_seleccion(db: Session, id_registro: int, bloquear: bool = False):
    if bloquear:
        registro = db.execute(text("""
            SELECT 1 FROM public."RegistroPersonal"
            WHERE "IdRegistroPersonal" = :id FOR UPDATE
        """), {"id": id_registro}).first()
        if not registro:
            raise HTTPException(status_code=404, detail="Aspirante no encontrado")
    sql = """
        SELECT "IdVinculacionLaboral", "ContextoAcademicoSeleccion"
        FROM public."VinculacionLaboral"
        WHERE "IdRegistroPersonal" = :id
          AND "EstadoVinculacion" = 'EN_PROCESO'
        ORDER BY "NumeroCiclo" DESC NULLS LAST, "IdVinculacionLaboral" DESC
        LIMIT 1
    """
    if bloquear:
        sql += " FOR UPDATE"
    return db.execute(text(sql), {"id": id_registro}).mappings().first()


@router.get("/{id_registro_personal}/formacion-educacion/seleccion")
def obtener_formacion_seleccion(
    id_registro_personal: int,
    db: Session = Depends(get_db),
    current=Depends(require_roles_ids(2)),
):
    ciclo = _ciclo_seleccion(db, id_registro_personal)
    return dict(ciclo) if ciclo else {
        "IdVinculacionLaboral": None, "ContextoAcademicoSeleccion": None
    }


@router.put("/{id_registro_personal}/formacion-educacion/seleccion")
def guardar_formacion_seleccion(
    id_registro_personal: int,
    payload: FormacionSeleccionUpdate,
    db: Session = Depends(get_db),
    current=Depends(require_roles_ids(2)),
):
    contexto = payload.ContextoAcademicoSeleccion.strip()
    if not contexto:
        raise HTTPException(status_code=422, detail="La descripción académica de Selección es obligatoria.")
    try:
        ciclo = _ciclo_seleccion(db, id_registro_personal, bloquear=True)
        if not ciclo or ciclo["IdVinculacionLaboral"] != payload.IdVinculacionLaboral:
            raise HTTPException(status_code=409, detail="No coincide el ciclo laboral abierto. Verifique la empresa y vuelva a abrir el candidato.")
        usuario = str(current.get("email") or current.get("sub") or "seleccion")[:100]
        row = db.execute(text(SQL_UPDATE), {
            "id_registro_personal": id_registro_personal,
            "id_nivel_educativo": payload.IdNivelEducativo,
            "estudia_actualmente": _normalizar_estudia_actualmente(payload.EstudiaActualmente),
            "descripcion_formacion_academica": None,
            "id_tipo_estado_formacion": payload.IdTipoEstadoFormacion,
            "usuario_actualizacion": usuario,
        }).mappings().first()
        db.execute(text("""
            UPDATE public."VinculacionLaboral"
            SET "ContextoAcademicoSeleccion" = :contexto
            WHERE "IdVinculacionLaboral" = :ciclo
        """), {"contexto": contexto, "ciclo": payload.IdVinculacionLaboral})
        resultado = _row_to_out(row)
        resultado.update(ContextoAcademicoSeleccion=contexto, IdVinculacionLaboral=payload.IdVinculacionLaboral)
        db.commit()
        return resultado
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise HTTPException(status_code=500, detail="No fue posible guardar la formación de Selección.")
