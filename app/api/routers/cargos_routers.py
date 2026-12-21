import logging
import re
import unicodedata
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import text, bindparam
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from infrastructure.db.deps import get_db
from infrastructure.security.role_guard import require_roles_ids

router = APIRouter(prefix="/api/cargos", tags=["cargos"])
require_gestion_cargos = require_roles_ids(2, 13)
logger = logging.getLogger(__name__)


class CargoCrearIn(BaseModel):
    NombreCargo: str
    IdTipificacionRQSeleccion: int = Field(gt=0)
    IdsPerfilRQ: list[int] = Field(min_length=1)


class CargoOut(BaseModel):
    IdCargo: int
    NombreCargo: str
    IdTipoCargo: Optional[int] = None
    Activo: bool
    UsuarioActualizacion: Optional[str] = None
    IdTipificacionRQSeleccion: int
    IdsPerfilRQ: list[int]
    DiasMaximosGestion: int


@router.get("/catalogos")
def consultar_catalogos(db: Session = Depends(get_db), current=Depends(require_gestion_cargos)):
    perfiles = db.execute(text('''
        SELECT "IdPerfilRQ", "CodigoPerfil", "DescripcionPerfil", "Genero", "NivelEscolaridad"
        FROM public."PerfilRQ" WHERE "Activo" = true ORDER BY "CodigoPerfil"
    ''')).mappings().all()
    tipificaciones = db.execute(text('''
        SELECT "IdTipificacionRQSeleccion", "Nombre", "DiasMaximosGestion"
        FROM public."TipificacionRQSeleccion" WHERE "Activo" = true
        ORDER BY "DiasMaximosGestion", "Nombre"
    ''')).mappings().all()
    return {"Perfiles": [dict(r) for r in perfiles], "Tipificaciones": [dict(r) for r in tipificaciones]}


def _normalizar_busqueda_cargo(valor: str) -> str:
    valor = unicodedata.normalize("NFKD", valor.upper())
    valor = "".join(c for c in valor if not unicodedata.combining(c))
    valor = re.sub(r"\(\s*A\s*\)", "", valor)
    return " ".join(re.sub(r"[^\w]+", " ", valor).split())


@router.get("/buscar")
def buscar_cargos(q: str = Query("", max_length=200), db: Session = Depends(get_db), current=Depends(require_gestion_cargos)):
    consulta = _normalizar_busqueda_cargo(q)
    if len(consulta) < 2:
        return {"Coincidencias": [], "Duplicado": False}
    exacto = " ".join(q.split()).upper()
    filas = db.execute(text('''
        SELECT "IdCargo", "NombreCargo", "Activo"
        FROM public."Cargo" ORDER BY "NombreCargo", "IdCargo"
    ''')).mappings().all()
    resultados = []
    for fila in filas:
        nombre = fila["NombreCargo"]
        duplicado = " ".join(nombre.split()).upper() == exacto
        normalizado = _normalizar_busqueda_cargo(nombre)
        if duplicado or all(p in normalizado for p in consulta.split()):
            resultados.append({**dict(fila), "DuplicadoExacto": duplicado})
    resultados.sort(key=lambda r: (not r["DuplicadoExacto"], not r["Activo"], r["NombreCargo"]))
    return {"Coincidencias": resultados[:30], "Duplicado": any(r["DuplicadoExacto"] for r in resultados)}


@router.post("", response_model=CargoOut, status_code=201)
def crear_cargo(payload: CargoCrearIn, db: Session = Depends(get_db), current=Depends(require_gestion_cargos)):
    nombre = " ".join(payload.NombreCargo.split()).upper()
    if not nombre:
        raise HTTPException(400, "El nombre del cargo es obligatorio.")
    perfiles = sorted(set(payload.IdsPerfilRQ))
    if not perfiles or any(p <= 0 for p in perfiles):
        raise HTTPException(400, "Seleccione perfiles válidos.")
    usuario = current["usuario"].NombreUsuario
    try:
        # Serializa las altas de este catálogo para comprobar duplicados normalizados.
        db.execute(text('LOCK TABLE public."Cargo" IN SHARE ROW EXCLUSIVE MODE'))
        existente = db.execute(text('''
            SELECT "IdCargo", "NombreCargo" FROM public."Cargo"
            WHERE UPPER(TRIM(REGEXP_REPLACE("NombreCargo", '[[:space:]]+', ' ', 'g'))) = :nombre
            LIMIT 1
        '''), {"nombre": nombre}).mappings().first()
        if existente:
            raise HTTPException(409, f'El cargo "{existente["NombreCargo"].strip()}" ya existe con IdCargo {existente["IdCargo"]}.')
        tip = db.execute(text('''
            SELECT "DiasMaximosGestion" FROM public."TipificacionRQSeleccion"
            WHERE "IdTipificacionRQSeleccion" = :id AND "Activo" = true FOR SHARE
        '''), {"id": payload.IdTipificacionRQSeleccion}).mappings().first()
        if not tip:
            raise HTTPException(400, "La tipificación seleccionada no existe o está inactiva.")
        activos = db.execute(text('''
            SELECT "IdPerfilRQ" FROM public."PerfilRQ"
            WHERE "IdPerfilRQ" IN :ids AND "Activo" = true ORDER BY "IdPerfilRQ" FOR SHARE
        ''').bindparams(bindparam("ids", expanding=True)), {"ids": perfiles}).scalars().all()
        if set(activos) != set(perfiles):
            raise HTTPException(400, "Uno o más perfiles no existen o están inactivos.")
        nuevo = db.execute(text('''
            INSERT INTO public."Cargo" ("NombreCargo", "IdTipoCargo", "Activo", "FechaCreacion", "UsuarioActualizacion", "IdTipificacionRQSeleccion")
            VALUES (:nombre, NULL, true, NOW(), :usuario, :tipificacion)
            RETURNING "IdCargo", "NombreCargo", "IdTipoCargo", "Activo", "UsuarioActualizacion", "IdTipificacionRQSeleccion"
        '''), {"nombre": nombre, "usuario": usuario, "tipificacion": payload.IdTipificacionRQSeleccion}).mappings().one()
        db.execute(text('''
            INSERT INTO public."CargoPerfilRQ" ("IdCargo", "IdPerfilRQ", "Activo", "UsuarioActualizacion")
            VALUES (:cargo, :perfil, true, :usuario)
        '''), [{"cargo": nuevo["IdCargo"], "perfil": p, "usuario": usuario} for p in perfiles])
        resultado = CargoOut(**dict(nuevo), IdsPerfilRQ=perfiles, DiasMaximosGestion=tip["DiasMaximosGestion"])
        db.commit()
        return resultado
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError:
        db.rollback()
        logger.exception("Conflicto de integridad creando cargo")
        raise HTTPException(409, "No fue posible crear el cargo por un conflicto de integridad.")
    except Exception:
        db.rollback()
        logger.exception("Error creando cargo")
        raise HTTPException(500, "No fue posible crear el cargo.")
