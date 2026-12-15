from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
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

# Intervención 10.001.012.003: contexto general neutral o por ciclo.
class ContextoLaboralSeleccionIn(BaseModel):
    IdVinculacionLaboral: Optional[int] = Field(default=None, gt=0)
    ContextoLaboralSeleccion: str


def _ciclo_laboral_seleccion(db: Session, id_registro: int, bloquear: bool = False):
    # La misma fila de RegistroPersonal serializa guardados y asignación de empresa.
    persona = db.execute(text("""
        SELECT "FechaIngresoHistorica" FROM public."RegistroPersonal"
        WHERE "IdRegistroPersonal" = :id
    """ + (" FOR UPDATE" if bloquear else "")), {"id": id_registro}).mappings().first()
    if persona is None:
        raise HTTPException(404, "Aspirante no encontrado")
    ciclos = db.execute(text("""
        SELECT "IdVinculacionLaboral", "EstadoVinculacion", "ContextoLaboralSeleccion"
        FROM public."VinculacionLaboral" WHERE "IdRegistroPersonal" = :id
    """ + (" FOR UPDATE" if bloquear else "")), {"id": id_registro}).mappings().all()
    abiertos = [c for c in ciclos if c["EstadoVinculacion"] in ("EN_PROCESO", "ACTIVO")]
    if len(abiertos) > 1:
        raise HTTPException(409, "Existe más de una vinculación abierta.")
    if abiertos and abiertos[0]["EstadoVinculacion"] == "EN_PROCESO":
        return {"IdVinculacionLaboral": abiertos[0]["IdVinculacionLaboral"],
                "ContextoLaboralSeleccion": abiertos[0]["ContextoLaboralSeleccion"]}
    historico = bool(ciclos) or persona["FechaIngresoHistorica"] is not None or db.execute(text("""
        SELECT EXISTS (SELECT 1 FROM public."ContratacionBasica" WHERE "IdRegistroPersonal" = :id)
            OR EXISTS (SELECT 1 FROM public."RetiroLaboral" WHERE "IdRegistroPersonal" = :id)
    """), {"id": id_registro}).scalar()
    if historico:
        if bloquear:
            raise HTTPException(409, "Inicie el ciclo laboral correspondiente antes de guardar.")
        return {"IdVinculacionLaboral": None, "ContextoLaboralSeleccion": None}
    # Borrador neutral: separado de la descripción original del aspirante.
    filas = db.execute(text("""
        SELECT "ContextoLaboralSeleccion" FROM public."DatosSeleccion"
        WHERE "IdRegistroPersonal" = :id AND "IdVinculacionLaboral" IS NULL
        LIMIT 2
    """ + (" FOR UPDATE" if bloquear else "")), {"id": id_registro}).mappings().all()
    if len(filas) > 1:
        raise HTTPException(409, "Existen datos de selección duplicados. Solicite revisión.")
    if bloquear and not filas:
        raise HTTPException(409, "Guarde primero los Datos Personales de Selección.")
    return {"IdVinculacionLaboral": None,
            "ContextoLaboralSeleccion": filas[0]["ContextoLaboralSeleccion"] if filas else None}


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
        if ciclo['IdVinculacionLaboral'] != payload.IdVinculacionLaboral:
            raise HTTPException(status_code=409, detail="No coincide el ciclo laboral abierto. Vuelva a abrir el candidato.")
        if payload.IdVinculacionLaboral is None:
            cambio = db.execute(text("""
                UPDATE public."DatosSeleccion" SET "ContextoLaboralSeleccion" = :contexto
                WHERE "IdRegistroPersonal" = :id AND "IdVinculacionLaboral" IS NULL
            """), {"contexto": contexto, "id": id_registro_personal})
        else:
            cambio = db.execute(text("""
                UPDATE public."VinculacionLaboral" SET "ContextoLaboralSeleccion" = :contexto
                WHERE "IdVinculacionLaboral" = :ciclo AND "IdRegistroPersonal" = :id
                  AND "EstadoVinculacion" = 'EN_PROCESO'
            """), {"contexto": contexto, "ciclo": payload.IdVinculacionLaboral, "id": id_registro_personal})
        if cambio.rowcount != 1:
            raise HTTPException(409, "No fue posible identificar un único registro de selección.")
        db.commit()
        return {"IdVinculacionLaboral": payload.IdVinculacionLaboral, "ContextoLaboralSeleccion": contexto}
    except Exception:
        db.rollback()
        raise
