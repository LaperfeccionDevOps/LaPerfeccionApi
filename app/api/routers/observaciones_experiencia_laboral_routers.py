from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from typing import Optional
from sqlalchemy.orm import Session
from sqlalchemy import text
import datetime

from infrastructure.db.deps import get_db
from infrastructure.security.role_guard import require_roles_ids

router = APIRouter(
    prefix="/observaciones-experiencia-laboral",
    tags=["observaciones experiencia laboral"],
)

# ----------------------------
# Schemas
# ----------------------------
class ObservacionUpsertIn(BaseModel):
    Observaciones: str
    UsuarioActualizacion: str

class ObservacionOut(BaseModel):
    IdExperienciaLaboral: int
    Observaciones: Optional[str] = None
    UsuarioActualizacion: Optional[str] = None
    FechaCreacion: Optional[str] = None
    FechaActualizacion: Optional[str] = None


def _dt_to_iso(v):
    if v is None:
        return None
    if isinstance(v, (datetime.datetime, datetime.date)):
        try:
            return v.isoformat()
        except Exception:
            return str(v)
    return str(v)

# ----------------------------
# GET
# ----------------------------
@router.get("/{id_experiencia_laboral}", response_model=ObservacionOut, summary="Get Observacion")
def get_observacion(id_experiencia_laboral: int, db: Session = Depends(get_db)):
    row = db.execute(text("""
        SELECT
            "IdExperienciaLaboral",
            "Observaciones",
            "UsuarioActualizacion",
            "FechaCreacion",
            "FechaActualizacion"
        FROM public."ObservacionExperienciaLaboral"
        WHERE "IdExperienciaLaboral" = :id
        LIMIT 1
    """), {"id": id_experiencia_laboral}).mappings().first()

    if not row:
        raise HTTPException(status_code=404, detail="No hay observación para esta experiencia laboral.")

    return {
        "IdExperienciaLaboral": row["IdExperienciaLaboral"],
        "Observaciones": row.get("Observaciones"),
        "UsuarioActualizacion": row.get("UsuarioActualizacion"),
        "FechaCreacion": _dt_to_iso(row.get("FechaCreacion")),
        "FechaActualizacion": _dt_to_iso(row.get("FechaActualizacion")),
    }

# ----------------------------
# PUT (UPSERT)
# ----------------------------
@router.put("/{id_experiencia_laboral}", summary="Upsert Observacion")
def upsert_observacion(id_experiencia_laboral: int, payload: ObservacionUpsertIn, db: Session = Depends(get_db)):
    db.execute(text("""
        INSERT INTO public."ObservacionExperienciaLaboral" (
            "IdExperienciaLaboral",
            "Observaciones",
            "UsuarioActualizacion",
            "FechaCreacion",
            "FechaActualizacion"
        )
        VALUES (
            :IdExperienciaLaboral,
            :Observaciones,
            :UsuarioActualizacion,
            now(),
            now()
        )
        ON CONFLICT ("IdExperienciaLaboral")
        DO UPDATE SET
            "Observaciones" = EXCLUDED."Observaciones",
            "UsuarioActualizacion" = EXCLUDED."UsuarioActualizacion",
            "FechaActualizacion" = now()
    """), {
        "IdExperienciaLaboral": id_experiencia_laboral,
        "Observaciones": payload.Observaciones,
        "UsuarioActualizacion": payload.UsuarioActualizacion,
    })

    db.commit()
    return {"ok": True, "IdExperienciaLaboral": id_experiencia_laboral}

# Intervención 07.016: contexto general por ciclo, sin alterar endpoints históricos.
class ContextoLaboralSeleccionIn(BaseModel):
    IdVinculacionLaboral: int
    ContextoLaboralSeleccion: str


def _ciclo_laboral_seleccion(db, id_registro, bloquear=False):
    if bloquear:
        registro = db.execute(text('''SELECT 1 FROM public."RegistroPersonal"
            WHERE "IdRegistroPersonal" = :id FOR UPDATE'''), {"id": id_registro}).first()
        if not registro:
            raise HTTPException(status_code=404, detail="Aspirante no encontrado")
    sql = '''SELECT "IdVinculacionLaboral", "ContextoLaboralSeleccion"
        FROM public."VinculacionLaboral"
        WHERE "IdRegistroPersonal" = :id AND "EstadoVinculacion" = 'EN_PROCESO'
        ORDER BY "NumeroCiclo" DESC NULLS LAST, "IdVinculacionLaboral" DESC LIMIT 1'''
    if bloquear:
        sql += ' FOR UPDATE'
    return db.execute(text(sql), {"id": id_registro}).mappings().first()


@router.get('/seleccion/{id_registro_personal}')
def obtener_contexto_laboral_seleccion(id_registro_personal: int, db: Session = Depends(get_db), current=Depends(require_roles_ids(2))):
    ciclo = _ciclo_laboral_seleccion(db, id_registro_personal)
    return dict(ciclo) if ciclo else {"IdVinculacionLaboral": None, "ContextoLaboralSeleccion": None}


@router.put('/seleccion/{id_registro_personal}')
def guardar_contexto_laboral_seleccion(id_registro_personal: int, payload: ContextoLaboralSeleccionIn, db: Session = Depends(get_db), current=Depends(require_roles_ids(2))):
    contexto = payload.ContextoLaboralSeleccion.strip()
    if not contexto:
        raise HTTPException(status_code=422, detail="El concepto final de las referencias es obligatorio.")
    try:
        ciclo = _ciclo_laboral_seleccion(db, id_registro_personal, bloquear=True)
        if not ciclo or ciclo['IdVinculacionLaboral'] != payload.IdVinculacionLaboral:
            raise HTTPException(status_code=409, detail="No coincide el ciclo laboral abierto. Vuelva a abrir el candidato.")
        db.execute(text('''UPDATE public."VinculacionLaboral"
            SET "ContextoLaboralSeleccion" = :contexto
            WHERE "IdVinculacionLaboral" = :ciclo AND "IdRegistroPersonal" = :id'''),
            {"contexto": contexto, "ciclo": payload.IdVinculacionLaboral, "id": id_registro_personal})
        db.commit()
        return {"IdVinculacionLaboral": payload.IdVinculacionLaboral, "ContextoLaboralSeleccion": contexto}
    except Exception:
        db.rollback()
        raise
