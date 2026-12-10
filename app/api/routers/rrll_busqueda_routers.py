# ruff: noqa: B008, BLE001, RUF010, SIM114

import unicodedata
from datetime import date, datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from infrastructure.db.deps import get_db


# =========================
# CONFIG: Estados globales
# =========================
# Estos IDs salen de public."EstadoProceso"

ESTADO_GLOBAL_CONTRATADO = 25
ESTADO_GLOBAL_ABIERTO = 30
ESTADO_GLOBAL_ENVIADO_NOMINA = 32
ESTADO_GLOBAL_DEVUELTO_NOMINA = 33

# FUTURO: cuando exista el módulo Nómina, Nómina pondrá el estado final RETIRADO.


class TrabajadorBusquedaOut(BaseModel):
    IdRegistroPersonal: int
    IdTipoIdentificacion: int
    NumeroDocumento: str
    Nombres: str
    Apellidos: str
    NombreCompleto: str


class TrabajadorBusquedaDetalleOut(BaseModel):
    IdRegistroPersonal: int
    IdTipoIdentificacion: int
    NumeroDocumento: str
    Nombres: str
    Apellidos: str
    NombreCompleto: str

    Direccion: str | None = None
    Barrio: str | None = None
    Telefono: str | None = None
    Correo: str | None = None
    Cargo: str | None = None

    IdCliente: int | None = None
    ClienteNombre: str | None = None

    IdRetiroLaboral: int | None = None
    IdMotivoRetiro: int | None = None
    MotivoRetiroNombre: str | None = None
    FechaProceso: str | None = None
    FechaCierre: str | None = None
    FechaEnvioOperaciones: str | None = None

    IdTipificacionRetiro: int | None = None
    ObservacionRetiro: str | None = None
    DevolucionCarnet: bool | None = None

    FechaInicio: str | None = None
    FechaUltimoDiaLaborado: str | None = None

    # Empresa contratante del ciclo laboral actual
    IdVinculacionLaboral: int | None = None
    IdEmpresaContratante: int | None = None
    CodigoEmpresa: str | None = None
    NombreEmpresa: str | None = None
    LogoEmpresa: str | None = None


class RetiroLaboralCreate(BaseModel):
    IdRegistroPersonal: int
    IdCliente: int
    IdMotivoRetiro: int
    FechaProceso: date
    FechaRetiro: date | None = None
    ObservacionGeneral: str | None = None
    UsuarioActualizacion: str | None = None
    EstadoCasoRRLL: str = Field(default="ABIERTO")


class RetiroLaboralCreateOut(BaseModel):
    IdRetiroLaboral: int
    IdVinculacionLaboral: int
    IdRegistroPersonal: int
    IdCliente: int
    IdMotivoRetiro: int
    EstadoCasoRRLL: str
    FechaProceso: date
    FechaRetiro: date | None = None
    ObservacionGeneral: str | None = None
    Activo: bool


class RetiroLaboralUpdate(BaseModel):
    IdCliente: Optional[int] = None
    IdMotivoRetiro: Optional[int] = None
    FechaProceso: Optional[date] = None
    FechaRetiro: Optional[date] = None
    FechaCierre: Optional[datetime] = None
    FechaEnvioOperaciones: Optional[datetime] = None
    FechaEnvioNomina: Optional[datetime] = None
    ObservacionGeneral: Optional[str] = None
    Activo: Optional[bool] = None
    UsuarioActualizacion: Optional[str] = None

    # Estado del caso RRLL (PENDIENTE_OPERACIONES | ABIERTO | ENVIADO_NOMINA | DEVUELTO_NOMINA | CERRADO)
    EstadoCasoRRLL: Optional[str] = None


class RetiroLaboralUpdateOut(BaseModel):
    IdRetiroLaboral: int
    IdRegistroPersonal: int
    IdCliente: int
    IdMotivoRetiro: int
    EstadoCasoRRLL: str
    FechaProceso: date
    FechaRetiro: date | None = None
    ObservacionGeneral: str | None = None
    Activo: bool


class RetiroMotivoRRLLUpdate(BaseModel):
    DescripcionRetiroRRLL: str = Field(..., min_length=3, max_length=5000)
    UsuarioValidacionRRLL: str = Field(..., min_length=1, max_length=150)


class RetiroMotivoRRLLOut(BaseModel):
    IdRetiroLaboral: int
    IdRegistroPersonal: int
    DescripcionTrabajador: str | None = None
    DescripcionRetiroRRLL: str | None = None
    EstadoValidacionRRLL: str
    UsuarioValidacionRRLL: str | None = None
    FechaValidacionRRLL: datetime | None = None


router = APIRouter(prefix="/api/rrll", tags=["RRLL - Búsqueda"])


def _norm_tipo(tipo: str) -> str:
    return (tipo or "").strip().upper()


def _norm_num(num: str) -> str:
    return "".join([c for c in (num or "").strip() if c.isdigit()])


ZONA_HORARIA_COLOMBIA = timezone(timedelta(hours=-5))


def _ahora_colombia() -> datetime:
    """
    Fecha y hora actuales de Colombia usando UTC-5 fijo.

    Colombia no maneja cambio estacional de hora, por lo que UTC-5 evita la
    dependencia del paquete tzdata en Windows y conserva la fecha local real.
    """
    return datetime.now(ZONA_HORARIA_COLOMBIA)


TIPO_DOC_TO_ID = {
    "CC": 1, "C": 1, "CEDULA DE CIUDADANIA": 1, "CÉDULA DE CIUDADANÍA": 1,
    "CE": 2, "E": 2, "CEDULA DE EXTRANJERIA": 2, "CÉDULA DE EXTRANJERÍA": 2,
    "PPT": 3, "U": 3, "PERMISO PROTECCION": 3, "PERMISO DE PROTECCION": 3,
    "TI": 4, "T": 4, "TARJETA DE IDENTIDAD": 4,
}


def _actualizar_estado_global_trabajador(db: Session, id_registro_personal: int, id_estado_proceso: int):
    q = text("""
        UPDATE public."RegistroPersonal"
        SET "IdEstadoProceso" = :id_estado
        WHERE "IdRegistroPersonal" = :id_rp
        RETURNING "IdRegistroPersonal", "IdEstadoProceso";
    """)
    row = db.execute(q, {"id_estado": id_estado_proceso, "id_rp": id_registro_personal}).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="No existe el trabajador para actualizar estado global.")
    return row


def _validar_estado_caso(valor: str) -> str:
    v = (valor or "").strip().upper()
    estados_validos = (
        "PENDIENTE_OPERACIONES",
        "ABIERTO",
        "ENVIADO_NOMINA",
        "DEVUELTO_NOMINA",
        "CERRADO",
    )

    if v not in estados_validos:
        raise HTTPException(
            status_code=400,
            detail=(
                "EstadoCasoRRLL inválido. Usa PENDIENTE_OPERACIONES, ABIERTO, "
                "ENVIADO_NOMINA, DEVUELTO_NOMINA o CERRADO."
            ),
        )

    return v


def _obtener_fecha_ultimo_dia_laborado(db: Session, id_registro_personal: int, id_retiro_laboral: int | None = None):
    if id_retiro_laboral is None:
        return None
    paz = db.execute(text("""
        SELECT p."FechaUltimoDiaLaborado"
        FROM public."PazYSalvoOperaciones" p
        JOIN public."RetiroLaboral" rl ON rl."IdRetiroLaboral" = p."IdRetiroLaboral"
        WHERE p."IdRegistroPersonal" = :id_registro_personal
          AND p."IdRetiroLaboral" = :id_retiro_laboral
          AND rl."EstadoCasoRRLL" <> 'CANCELADO'
        ORDER BY p."IdPazYSalvo" DESC LIMIT 1
    """), {"id_registro_personal": id_registro_personal, "id_retiro_laboral": id_retiro_laboral}).mappings().first()
    return paz["FechaUltimoDiaLaborado"] if paz else None


def _vincular_entrevista_pendiente_a_retiro(
    db: Session,
    id_registro_personal: int,
    id_retiro_laboral: int
):
    entrevista_pendiente = db.execute(
        text("""
            SELECT "IdEntrevistaRetiro"
            FROM public."EntrevistaRetiro"
            WHERE "IdRegistroPersonal" = :id_registro_personal
              AND "IdRetiroLaboral" IS NULL
              AND "Estado" = 'PENDIENTE_VINCULAR'
            ORDER BY "FechaCreacion" DESC, "IdEntrevistaRetiro" DESC
            LIMIT 1
        """),
        {"id_registro_personal": id_registro_personal}
    ).mappings().first()

    if not entrevista_pendiente:
        return None

    vinculada = db.execute(
        text("""
            UPDATE public."EntrevistaRetiro"
            SET
                "IdRetiroLaboral" = :id_retiro_laboral,
                "Estado" = 'VINCULADA'
            WHERE "IdEntrevistaRetiro" = :id_entrevista
            RETURNING "IdEntrevistaRetiro", "IdRetiroLaboral", "Estado"
        """),
        {
            "id_retiro_laboral": id_retiro_laboral,
            "id_entrevista": entrevista_pendiente["IdEntrevistaRetiro"]
        }
    ).mappings().first()

    return vinculada


@router.get("/trabajador/por-numero")
def buscar_trabajador_por_numero(
    numero_documento: str = Query(..., description="Número de documento (sin puntos)"),
    db: Session = Depends(get_db),
):
    numero = _norm_num(numero_documento)

    if not numero:
        raise HTTPException(status_code=400, detail="numero_documento es obligatorio.")

    q = text("""
        SELECT
          rp."IdRegistroPersonal"      AS "IdRegistroPersonal",
          rp."IdTipoIdentificacion"    AS "IdTipoIdentificacion",
          rp."NumeroIdentificacion"    AS "NumeroDocumento",
          rp."Nombres"                 AS "Nombres",
          rp."Apellidos"               AS "Apellidos",
          COALESCE(rp."Nombres",'') || ' ' || COALESCE(rp."Apellidos",'') AS "NombreCompleto"
        FROM public."RegistroPersonal" rp
        WHERE REPLACE(REPLACE(TRIM(rp."NumeroIdentificacion"),'.',''),' ','') = :numero
        LIMIT 1;
    """)

    row = db.execute(q, {"numero": numero}).mappings().first()

    if not row:
        raise HTTPException(
            status_code=404,
            detail="No se encontró trabajador con ese número de documento."
        )

    return dict(row)


@router.get("/trabajador/buscar-texto", response_model=list[TrabajadorBusquedaOut])
def buscar_trabajador_por_texto(
    texto: str = Query(..., description="Número, nombres, apellidos o nombre completo"),
    limite: int = Query(10, ge=1, le=50, description="Cantidad máxima de resultados"),
    db: Session = Depends(get_db),
):
    texto_limpio = (texto or "").strip()
    numero = _norm_num(texto_limpio)

    if not texto_limpio:
        raise HTTPException(status_code=400, detail="texto es obligatorio.")

    q = text("""
        SELECT
          rp."IdRegistroPersonal"      AS "IdRegistroPersonal",
          rp."IdTipoIdentificacion"    AS "IdTipoIdentificacion",
          rp."NumeroIdentificacion"    AS "NumeroDocumento",
          rp."Nombres"                 AS "Nombres",
          rp."Apellidos"               AS "Apellidos",
          COALESCE(rp."Nombres",'') || ' ' || COALESCE(rp."Apellidos",'') AS "NombreCompleto"
        FROM public."RegistroPersonal" rp
        WHERE
          (
            :numero <> ''
            AND REPLACE(REPLACE(TRIM(rp."NumeroIdentificacion"),'.',''),' ','') LIKE :numero_like
          )
          OR UPPER(COALESCE(rp."Nombres", '')) LIKE :texto_like
          OR UPPER(COALESCE(rp."Apellidos", '')) LIKE :texto_like
          OR UPPER(COALESCE(rp."Nombres",'') || ' ' || COALESCE(rp."Apellidos",'')) LIKE :texto_like
        ORDER BY rp."FechaCreacion" DESC NULLS LAST, rp."IdRegistroPersonal" DESC
        LIMIT :limite;
    """)

    rows = db.execute(
        q,
        {
            "numero": numero,
            "numero_like": f"%{numero}%",
            "texto_like": f"%{texto_limpio.upper()}%",
            "limite": limite,
        },
    ).mappings().all()

    return [dict(row) for row in rows]


@router.get("/trabajador", response_model=TrabajadorBusquedaOut)
def buscar_trabajador_por_documento(
    tipo_documento: str = Query(..., description="CC | CE | TI | PPT"),
    numero_documento: str = Query(..., description="Número de documento (sin puntos)"),
    db: Session = Depends(get_db),
):
    tipo_txt = _norm_tipo(tipo_documento)
    numero = _norm_num(numero_documento)

    if not tipo_txt or not numero:
        raise HTTPException(status_code=400, detail="tipo_documento y numero_documento son obligatorios.")

    id_tipo = TIPO_DOC_TO_ID.get(tipo_txt)
    if not id_tipo:
        raise HTTPException(status_code=400, detail=f"tipo_documento inválido: {tipo_documento}. Usa CC, CE, TI o PPT.")

    q = text("""
        SELECT
          rp."IdRegistroPersonal"      AS "IdRegistroPersonal",
          rp."IdTipoIdentificacion"    AS "IdTipoIdentificacion",
          rp."NumeroIdentificacion"    AS "NumeroDocumento",
          rp."Nombres"                 AS "Nombres",
          rp."Apellidos"               AS "Apellidos",
          COALESCE(rp."Nombres",'') || ' ' || COALESCE(rp."Apellidos",'') AS "NombreCompleto"
        FROM public."RegistroPersonal" rp
        WHERE rp."IdTipoIdentificacion" = :id_tipo
          AND REPLACE(REPLACE(TRIM(rp."NumeroIdentificacion"),'.',''),' ','') = :numero
        LIMIT 1;
    """)

    row = db.execute(q, {"id_tipo": id_tipo, "numero": numero}).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="No se encontró trabajador con ese documento.")
    return dict(row)


@router.get("/trabajador/buscar", response_model=list[TrabajadorBusquedaOut])
def buscar_trabajadores_por_documento_o_nombre(
    busqueda: str = Query(..., min_length=2, description="Número de documento o nombre del trabajador"),
    tipo_documento: str | None = Query(None, description="CC | CE | TI | PPT. Opcional para búsqueda por nombre"),
    limite: int = Query(20, ge=1, le=50),
    db: Session = Depends(get_db),
):
    termino = " ".join((busqueda or "").strip().split())

    if len(termino) < 2:
        raise HTTPException(
            status_code=400,
            detail="Debe escribir al menos 2 caracteres para buscar."
        )

    tipo_txt = _norm_tipo(tipo_documento) if tipo_documento else ""
    id_tipo = None

    if tipo_txt:
        id_tipo = TIPO_DOC_TO_ID.get(tipo_txt)
        if not id_tipo:
            raise HTTPException(
                status_code=400,
                detail=f"tipo_documento inválido: {tipo_documento}. Usa CC, CE, TI o PPT."
            )

    solo_digitos = termino.isdigit()
    parametros = {"limite": limite}
    condiciones = []

    if id_tipo is not None:
        condiciones.append('rp."IdTipoIdentificacion" = :id_tipo')
        parametros["id_tipo"] = id_tipo

    if solo_digitos:
        numero = _norm_num(termino)
        condiciones.append(
            'REPLACE(REPLACE(TRIM(rp."NumeroIdentificacion"),\'.\',\'\'),\' \',\'\') LIKE :numero'
        )
        parametros["numero"] = f"%{numero}%"
    else:
        expresion_nombre = '''
            UPPER(
                TRANSLATE(
                    CONCAT_WS(' ', COALESCE(rp."Nombres", ''), COALESCE(rp."Apellidos", '')),
                    'ÁÉÍÓÚÜÑáéíóúüñ',
                    'AEIOUUNAEIOUUN'
                )
            )
        '''

        termino_sin_acentos = unicodedata.normalize("NFKD", termino)
        termino_sin_acentos = "".join(
            caracter
            for caracter in termino_sin_acentos
            if not unicodedata.combining(caracter)
        )

        tokens = [
            token
            for token in termino_sin_acentos.upper().split()
            if token.strip()
        ]

        for index, token in enumerate(tokens):
            nombre_parametro = f"token_{index}"
            condiciones.append(f"{expresion_nombre} LIKE :{nombre_parametro}")
            parametros[nombre_parametro] = f"%{token}%"

    where_sql = " AND ".join(condiciones)

    q = text(f"""
        SELECT
          rp."IdRegistroPersonal"      AS "IdRegistroPersonal",
          rp."IdTipoIdentificacion"    AS "IdTipoIdentificacion",
          rp."NumeroIdentificacion"    AS "NumeroDocumento",
          rp."Nombres"                 AS "Nombres",
          rp."Apellidos"               AS "Apellidos",
          TRIM(
              CONCAT_WS(
                  ' ',
                  COALESCE(rp."Nombres", ''),
                  COALESCE(rp."Apellidos", '')
              )
          ) AS "NombreCompleto"
        FROM public."RegistroPersonal" rp
        WHERE {where_sql}
        ORDER BY
          CASE
            WHEN REPLACE(REPLACE(TRIM(rp."NumeroIdentificacion"),'.',''),' ','') = :coincidencia_exacta
            THEN 0
            ELSE 1
          END,
          rp."Nombres",
          rp."Apellidos",
          rp."IdRegistroPersonal" DESC
        LIMIT :limite;
    """)

    parametros["coincidencia_exacta"] = _norm_num(termino) if solo_digitos else ""

    rows = db.execute(q, parametros).mappings().all()
    return [dict(row) for row in rows]


@router.get("/trabajador/detalle", response_model=TrabajadorBusquedaDetalleOut)
def buscar_trabajador_detalle_por_documento(
    tipo_documento: str = Query(..., description="CC | CE | TI | PPT"),
    numero_documento: str = Query(..., description="Número de documento (sin puntos)"),
    db: Session = Depends(get_db),
):
    tipo_txt = _norm_tipo(tipo_documento)
    numero = _norm_num(numero_documento)

    if not tipo_txt or not numero:
        raise HTTPException(status_code=400, detail="tipo_documento y numero_documento son obligatorios.")

    id_tipo = TIPO_DOC_TO_ID.get(tipo_txt)
    if not id_tipo:
        raise HTTPException(status_code=400, detail=f"tipo_documento inválido: {tipo_documento}. Usa CC, CE, TI o PPT.")

    q = text("""
        SELECT
          rp."IdRegistroPersonal"      AS "IdRegistroPersonal",
          rp."IdTipoIdentificacion"    AS "IdTipoIdentificacion",
          rp."NumeroIdentificacion"    AS "NumeroDocumento",
          rp."Nombres"                 AS "Nombres",
          rp."Apellidos"               AS "Apellidos",
          COALESCE(rp."Nombres",'') || ' ' || COALESCE(rp."Apellidos",'') AS "NombreCompleto",

          da."Direccion"               AS "Direccion",
          da."Barrio"                  AS "Barrio",
          rp."Celular"                 AS "Telefono",
          rp."Email"                   AS "Correo",

          cg."NombreCargo"             AS "Cargo",

          COALESCE(rrll."IdCliente", acc."IdCliente") AS "IdCliente",
          c."Nombre"                                  AS "ClienteNombre",

          rrll."IdRetiroLaboral"                      AS "IdRetiroLaboral",
          rrll."IdMotivoRetiro"                       AS "IdMotivoRetiro",
          mr."Nombre"                                 AS "MotivoRetiroNombre",
          rrll."FechaProceso"::text                   AS "FechaProceso",
          rrll."FechaCierre"::text                    AS "FechaCierre",
          TO_CHAR(
              timezone(
                  'America/Bogota',
                  COALESCE(
                      rrll."FechaEnvioOperaciones",
                      pys."FechaCreacion"
                  )
              ),
              'YYYY-MM-DD'
          ) AS "FechaEnvioOperaciones",
          rrll."IdTipificacionRetiro"                 AS "IdTipificacionRetiro",
          rrll."ObservacionRetiro"                    AS "ObservacionRetiro",
          rrll."DevolucionCarnet"                     AS "DevolucionCarnet",

          COALESCE(
                cb."FechaIngreso",
                rp."FechaIngresoHistorica"
        )::text                                    AS "FechaInicio",

          vl_actual."IdVinculacionLaboral"          AS "IdVinculacionLaboral",
          vl_actual."IdEmpresaContratante"         AS "IdEmpresaContratante",
          vl_actual."CodigoEmpresa"                AS "CodigoEmpresa",
          vl_actual."NombreEmpresa"                AS "NombreEmpresa",
          vl_actual."LogoEmpresa"                  AS "LogoEmpresa"

        FROM public."RegistroPersonal" rp

        LEFT JOIN public."DatosAdicionales" da
          ON da."IdRegistroPersonal" = rp."IdRegistroPersonal"

        LEFT JOIN LATERAL (
            SELECT
              a."IdCliente",
              a."IdCargo"
            FROM public."AsignacionCargoCliente" a
            WHERE a."IdRegistroPersonal" = rp."IdRegistroPersonal"
            ORDER BY
              COALESCE(a."FechaActualizacion", a."FechaCreacion") DESC NULLS LAST,
              a."IdAsignacionCargoCliente" DESC
            LIMIT 1
        ) acc ON true

        LEFT JOIN LATERAL (
            SELECT
              rl."IdRetiroLaboral",
              rl."IdCliente",
              rl."IdMotivoRetiro",
              rl."FechaProceso",
              rl."FechaRetiro",
              rl."FechaCierre",
              rl."FechaEnvioOperaciones",
              rl."IdTipificacionRetiro",
              rl."ObservacionRetiro",
              rl."DevolucionCarnet",
              rl."EstadoCasoRRLL",
              rl."Activo"
            FROM public."RetiroLaboral" rl
            WHERE rl."IdRegistroPersonal" = rp."IdRegistroPersonal"
            ORDER BY rl."IdRetiroLaboral" DESC
            LIMIT 1
        ) rrll ON UPPER(COALESCE(rrll."EstadoCasoRRLL", '')) NOT IN ('PENDIENTE_OPERACIONES', 'CANCELADO')

        LEFT JOIN LATERAL (
            SELECT
                COALESCE(p."FechaCarga", p."FechaCreacion") AS "FechaCreacion",
                p."FechaUltimoDiaLaborado",
                p."IdRetiroLaboral"
            FROM public."PazYSalvoOperaciones" p
            WHERE p."IdRetiroLaboral" = rrll."IdRetiroLaboral"
            ORDER BY p."IdPazYSalvo" DESC
            LIMIT 1
        ) pys ON true

        LEFT JOIN public."Cliente" c
          ON c."IdCliente" = COALESCE(rrll."IdCliente", acc."IdCliente")

        LEFT JOIN public."MotivoRetiro" mr
          ON mr."IdMotivoRetiro" = rrll."IdMotivoRetiro"

        LEFT JOIN public."Cargo" cg
          ON cg."IdCargo" = acc."IdCargo"

        LEFT JOIN LATERAL (
            SELECT cb2."FechaIngreso"
            FROM public."ContratacionBasica" cb2
            WHERE cb2."IdRegistroPersonal" = rp."IdRegistroPersonal"
            ORDER BY cb2."IdContratacionBasica" DESC
            LIMIT 1
        ) cb ON true

        LEFT JOIN LATERAL (
            SELECT
                vl."IdVinculacionLaboral",
                vl."IdEmpresaContratante",
                ec."Codigo" AS "CodigoEmpresa",
                ec."Nombre" AS "NombreEmpresa",
                ec."Logo" AS "LogoEmpresa"
            FROM public."VinculacionLaboral" vl
            LEFT JOIN public."EmpresaContratante" ec
                ON ec."IdEmpresaContratante" = vl."IdEmpresaContratante"
            WHERE vl."IdRegistroPersonal" = rp."IdRegistroPersonal"
              AND UPPER(COALESCE(vl."EstadoVinculacion", '')) IN (
                  'ACTIVO',
                  'EN_PROCESO'
              )
            ORDER BY
                CASE
                    WHEN UPPER(COALESCE(vl."EstadoVinculacion", '')) = 'ACTIVO'
                    THEN 0
                    ELSE 1
                END,
                vl."NumeroCiclo" DESC NULLS LAST,
                vl."IdVinculacionLaboral" DESC
            LIMIT 1
        ) vl_actual ON true

        WHERE rp."IdTipoIdentificacion" = :id_tipo
          AND REPLACE(REPLACE(TRIM(rp."NumeroIdentificacion"),'.',''),' ','') = :numero
        LIMIT 1;
    """)

    row = db.execute(q, {"id_tipo": id_tipo, "numero": numero}).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="No se encontró trabajador con ese documento.")

    out = dict(row)

    fecha_ultimo_dia = _obtener_fecha_ultimo_dia_laborado(db, out["IdRegistroPersonal"], out.get("IdRetiroLaboral"))
    out["FechaUltimoDiaLaborado"] = fecha_ultimo_dia.isoformat() if fecha_ultimo_dia else None

    return out


@router.get("/retiro/activo/{id_registro_personal}")
def validar_retiro_activo(
    id_registro_personal: int,
    db: Session = Depends(get_db)
):
    q = text("""
        SELECT
            "IdRetiroLaboral",
            "IdRegistroPersonal",
            "IdCliente",
            "IdMotivoRetiro",
            "IdTipificacionRetiro",
            "ObservacionRetiro",
            "DevolucionCarnet",
            "EstadoCasoRRLL",
            "FechaProceso",
            "FechaRetiro",
            "Activo",
            "FechaEnvioOperaciones",
            "FechaEnvioNomina",
            "FechaCierre"
        FROM public."RetiroLaboral"
        WHERE "IdRegistroPersonal" = :id_registro_personal
          -- PENDIENTE_OPERACIONES se excluye de forma intencional:
          -- el retiro existe, pero todavía no ha sido enviado a RRLL.
          AND "IdRetiroLaboral" = (
              SELECT MAX(rl."IdRetiroLaboral") FROM public."RetiroLaboral" rl
              WHERE rl."IdRegistroPersonal" = :id_registro_personal
          )
          AND UPPER(COALESCE("EstadoCasoRRLL", '')) IN (
              'ABIERTO',
              'ENVIADO_NOMINA',
              'DEVUELTO_NOMINA',
              'CERRADO'
          )
        ORDER BY "IdRetiroLaboral" DESC
        LIMIT 1;
    """)

    active = db.execute(q, {"id_registro_personal": id_registro_personal}).mappings().first()

    fecha_ultimo_dia = _obtener_fecha_ultimo_dia_laborado(db, id_registro_personal, active["IdRetiroLaboral"] if active else None)

    if active:
        retiro = dict(active)
        estado = str(retiro.get("EstadoCasoRRLL") or "").upper()

        retiro["FechaUltimoDiaLaborado"] = fecha_ultimo_dia
        retiro["BloqueadoRRLL"] = estado in ("ENVIADO_NOMINA", "CERRADO")
        retiro["Owner"] = "NOMINA" if estado == "ENVIADO_NOMINA" else "RRLL"

        return {
            "tieneRetiroActivo": True,
            "retiro": retiro
        }

    return {
        "tieneRetiroActivo": False,
        "retiro": {
            "IdRegistroPersonal": id_registro_personal,
            "FechaUltimoDiaLaborado": fecha_ultimo_dia,
            "BloqueadoRRLL": False,
            "Owner": "RRLL"
        }
    }

# =========================
# POST: crear retiro
# =========================
@router.post("/retiro", response_model=RetiroLaboralCreateOut)
def crear_retiro_laboral(
    payload: RetiroLaboralCreate,
    db: Session = Depends(get_db),
):
    estado_caso = _validar_estado_caso(payload.EstadoCasoRRLL)

    q_active = text("""
        SELECT "IdRetiroLaboral"
        FROM public."RetiroLaboral"
        WHERE "IdRegistroPersonal" = :id_registro_personal
          AND "Activo" = true
        ORDER BY "IdRetiroLaboral" DESC
        LIMIT 1;
    """)
    active = db.execute(q_active, {"id_registro_personal": payload.IdRegistroPersonal}).mappings().first()
    if active:
        raise HTTPException(
            status_code=409,
            detail=f"Ya existe un retiro ACTIVO para este trabajador (IdRetiroLaboral={active['IdRetiroLaboral']})."
        )

    # PENDIENTE_OPERACIONES debe existir como retiro activo para que
    # Operaciones pueda asociar Paz y Salvo + RQ, aunque RRLL todavía no lo vea.
    activo_inicial = True
    if estado_caso in ("CERRADO", "ENVIADO_NOMINA"):
        activo_inicial = False

    vinculaciones = db.execute(text("""
        SELECT vl."IdVinculacionLaboral", vl."FechaIngreso",
               vl."IdEmpresaContratante", ec."Codigo" AS "CodigoEmpresa"
        FROM public."VinculacionLaboral" vl
        LEFT JOIN public."EmpresaContratante" ec
          ON ec."IdEmpresaContratante" = vl."IdEmpresaContratante"
        WHERE vl."IdRegistroPersonal" = :id_registro_personal
          AND UPPER(TRIM(COALESCE(vl."EstadoVinculacion", ''))) = 'ACTIVO'
        ORDER BY vl."IdVinculacionLaboral"
        LIMIT 2
        FOR UPDATE OF vl;
    """), {"id_registro_personal": payload.IdRegistroPersonal}).mappings().all()

    if len(vinculaciones) != 1:
        raise HTTPException(status_code=409, detail="El trabajador debe tener una única vinculación laboral activa para crear el retiro.")
    vinculacion = vinculaciones[0]
    if not vinculacion["CodigoEmpresa"] or not vinculacion["FechaIngreso"]:
        raise HTTPException(status_code=409, detail="La vinculación activa no tiene empresa contratante o fecha de ingreso válida.")
    if payload.FechaRetiro and payload.FechaRetiro < vinculacion["FechaIngreso"]:
        raise HTTPException(status_code=409, detail="La fecha de retiro es anterior al ingreso del ciclo laboral activo.")

    q_insert = text("""
        INSERT INTO public."RetiroLaboral" (
            "IdRegistroPersonal",
            "IdVinculacionLaboral",
            "IdCliente",
            "IdMotivoRetiro",
            "EstadoCasoRRLL",
            "FechaProceso",
            "FechaRetiro",
            "ObservacionGeneral",
            "Activo",
            "FechaCreacion",
            "FechaActualizacion",
            "UsuarioActualizacion"
        )
        VALUES (
            :id_registro_personal,
            :id_vinculacion_laboral,
            :id_cliente,
            :id_motivo_retiro,
            :estado_caso_rrll,
            :fecha_proceso,
            :fecha_retiro,
            :observacion_general,
            :activo,
            now(),
            now(),
            :usuario_actualizacion
        )
        RETURNING
            "IdRetiroLaboral",
            "IdRegistroPersonal",
            "IdVinculacionLaboral",
            "IdCliente",
            "IdMotivoRetiro",
            "EstadoCasoRRLL",
            "FechaProceso",
            "FechaRetiro",
            "ObservacionGeneral",
            "Activo";
    """)

    try:
        row = db.execute(q_insert, {
            "id_registro_personal": payload.IdRegistroPersonal,
            "id_vinculacion_laboral": vinculacion["IdVinculacionLaboral"],
            "id_cliente": payload.IdCliente,
            "id_motivo_retiro": payload.IdMotivoRetiro,
            "estado_caso_rrll": estado_caso,
            "fecha_proceso": payload.FechaProceso,
            "fecha_retiro": payload.FechaRetiro,
            "observacion_general": payload.ObservacionGeneral,
            "activo": activo_inicial,
            "usuario_actualizacion": payload.UsuarioActualizacion,
        }).mappings().first()

        if row:
            _vincular_entrevista_pendiente_a_retiro(
                db=db,
                id_registro_personal=row["IdRegistroPersonal"],
                id_retiro_laboral=row["IdRetiroLaboral"]
            )

        db.commit()

    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Error creando retiro: {str(e)}")

    if not row:
        raise HTTPException(status_code=500, detail="No se pudo crear el retiro.")

    return dict(row)


# =========================
# GET: consultar motivo oficial de retiro validado por RRLL
# =========================
@router.get(
    "/retiro/{id_retiro_laboral}/motivo-rrll",
    response_model=RetiroMotivoRRLLOut,
)
def consultar_motivo_retiro_rrll(
    id_retiro_laboral: int = Path(..., ge=1),
    db: Session = Depends(get_db),
):
    q = text("""
        SELECT
            rl."IdRetiroLaboral" AS "IdRetiroLaboral",
            rl."IdRegistroPersonal" AS "IdRegistroPersonal",
            respuesta_trabajador."DescripcionTrabajador" AS "DescripcionTrabajador",
            rl."DescripcionRetiroRRLL" AS "DescripcionRetiroRRLL",
            COALESCE(rl."EstadoValidacionRRLL", 'PENDIENTE') AS "EstadoValidacionRRLL",
            rl."UsuarioValidacionRRLL" AS "UsuarioValidacionRRLL",
            rl."FechaValidacionRRLL" AS "FechaValidacionRRLL"
        FROM public."RetiroLaboral" rl
        LEFT JOIN LATERAL (
            SELECT
                NULLIF(
                    TRIM(
                        COALESCE(
                            to_jsonb(err)->>'Respuesta',
                            to_jsonb(err)->>'ValorRespuesta',
                            to_jsonb(err)->>'RespuestaTexto',
                            to_jsonb(err)->>'DescripcionRespuesta',
                            ''
                        )
                    ),
                    ''
                ) AS "DescripcionTrabajador"
            FROM public."EntrevistaRetiro" er
            INNER JOIN public."EntrevistaRetiroRespuesta" err
                ON NULLIF(to_jsonb(err)->>'IdEntrevistaRetiro', '')::integer
                   = er."IdEntrevistaRetiro"
            WHERE er."IdRetiroLaboral" = rl."IdRetiroLaboral"
              AND NULLIF(
                    COALESCE(
                        to_jsonb(err)->>'IdPreguntaEntrevistaRetiro',
                        to_jsonb(err)->>'IdPregunta',
                        ''
                    ),
                    ''
                  )::integer = 18
            LIMIT 1
        ) respuesta_trabajador ON true
        WHERE rl."IdRetiroLaboral" = :id_retiro_laboral
        LIMIT 1;
    """)

    row = db.execute(
        q,
        {"id_retiro_laboral": id_retiro_laboral},
    ).mappings().first()

    if not row:
        raise HTTPException(
            status_code=404,
            detail="No existe el retiro laboral solicitado.",
        )

    return dict(row)


# =========================
# PUT: guardar motivo oficial de retiro validado por RRLL
# =========================
@router.put(
    "/retiro/{id_retiro_laboral}/motivo-rrll",
    response_model=RetiroMotivoRRLLOut,
)
def actualizar_motivo_retiro_rrll(
    payload: RetiroMotivoRRLLUpdate,
    id_retiro_laboral: int = Path(..., ge=1),
    db: Session = Depends(get_db),
):
    descripcion = " ".join(payload.DescripcionRetiroRRLL.strip().split())
    usuario = payload.UsuarioValidacionRRLL.strip()

    if len(descripcion) < 3:
        raise HTTPException(
            status_code=400,
            detail="La descripción oficial de RRLL debe tener al menos 3 caracteres.",
        )

    if not usuario:
        raise HTTPException(
            status_code=400,
            detail="UsuarioValidacionRRLL es obligatorio.",
        )

    q_update = text("""
        UPDATE public."RetiroLaboral"
        SET
            "DescripcionRetiroRRLL" = :descripcion_retiro_rrll,
            "EstadoValidacionRRLL" = 'VALIDADO',
            "UsuarioValidacionRRLL" = :usuario_validacion_rrll,
            "FechaValidacionRRLL" = CURRENT_TIMESTAMP,
            "FechaActualizacion" = CURRENT_TIMESTAMP,
            "UsuarioActualizacion" = :usuario_validacion_rrll
        WHERE "IdRetiroLaboral" = :id_retiro_laboral
        RETURNING
            "IdRetiroLaboral",
            "IdRegistroPersonal",
            "DescripcionRetiroRRLL",
            COALESCE("EstadoValidacionRRLL", 'PENDIENTE') AS "EstadoValidacionRRLL",
            "UsuarioValidacionRRLL",
            "FechaValidacionRRLL";
    """)

    try:
        estado = db.execute(text('''
            SELECT "EstadoCasoRRLL" FROM public."RetiroLaboral"
            WHERE "IdRetiroLaboral" = :id FOR UPDATE
        '''), {"id": id_retiro_laboral}).scalar_one_or_none()
        if estado == "CANCELADO":
            db.rollback()
            raise HTTPException(status_code=409, detail="El retiro está cancelado. Solo se permite consulta.")
        updated = db.execute(
            q_update,
            {
                "id_retiro_laboral": id_retiro_laboral,
                "descripcion_retiro_rrll": descripcion,
                "usuario_validacion_rrll": usuario,
            },
        ).mappings().first()

        if not updated:
            db.rollback()
            raise HTTPException(
                status_code=404,
                detail="No existe el retiro laboral solicitado.",
            )

        q_respuesta = text("""
            SELECT
                NULLIF(
                    TRIM(
                        COALESCE(
                            to_jsonb(err)->>'Respuesta',
                            to_jsonb(err)->>'ValorRespuesta',
                            to_jsonb(err)->>'RespuestaTexto',
                            to_jsonb(err)->>'DescripcionRespuesta',
                            ''
                        )
                    ),
                    ''
                ) AS "DescripcionTrabajador"
            FROM public."EntrevistaRetiro" er
            INNER JOIN public."EntrevistaRetiroRespuesta" err
                ON NULLIF(to_jsonb(err)->>'IdEntrevistaRetiro', '')::integer
                   = er."IdEntrevistaRetiro"
            WHERE er."IdRetiroLaboral" = :id_retiro_laboral
              AND NULLIF(
                    COALESCE(
                        to_jsonb(err)->>'IdPreguntaEntrevistaRetiro',
                        to_jsonb(err)->>'IdPregunta',
                        ''
                    ),
                    ''
                  )::integer = 18
            LIMIT 1;
        """)

        respuesta = db.execute(
            q_respuesta,
            {"id_retiro_laboral": id_retiro_laboral},
        ).mappings().first()

        db.commit()

    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail=f"Error guardando el motivo oficial de RRLL: {str(e)}",
        )

    result = dict(updated)
    result["DescripcionTrabajador"] = (
        respuesta.get("DescripcionTrabajador") if respuesta else None
    )
    return result


# =========================
# PUT: actualizar retiro (y sincroniza estado global)
# =========================
@router.put("/retiro/{id_retiro_laboral}", response_model=RetiroLaboralUpdateOut)
def actualizar_retiro_laboral(
    id_retiro_laboral: int = Path(..., description="IdRetiroLaboral a actualizar"),
    payload: RetiroLaboralUpdate = None,
    db: Session = Depends(get_db),
):
    q_get = text("""
        SELECT
            "IdRetiroLaboral",
            "IdRegistroPersonal",
            "IdCliente",
            "IdMotivoRetiro",
            "EstadoCasoRRLL",
            "FechaProceso",
            "FechaRetiro",
            "FechaEnvioOperaciones",
            "FechaEnvioNomina",
            "FechaCierre",
            "ObservacionGeneral",
            "Activo"
        FROM public."RetiroLaboral"
        WHERE "IdRetiroLaboral" = :id_retiro_laboral
        LIMIT 1 FOR UPDATE;
    """)

    current = db.execute(q_get, {"id_retiro_laboral": id_retiro_laboral}).mappings().first()

    if not current:
        raise HTTPException(status_code=404, detail="No existe el retiro a actualizar.")

    if current["EstadoCasoRRLL"] == "CANCELADO":
        db.rollback()
        raise HTTPException(status_code=409, detail="El retiro está cancelado. Solo se permite consulta.")

    nuevo_estado_caso = None

    if payload and payload.EstadoCasoRRLL is not None:
        nuevo_estado_caso = _validar_estado_caso(payload.EstadoCasoRRLL)

    activo_forzado = payload.Activo if payload else None
    fecha_cierre_forzada = payload.FechaCierre if payload else None
    fecha_envio_operaciones_forzada = (
        payload.FechaEnvioOperaciones if payload else None
    )
    fecha_envio_nomina_forzada = payload.FechaEnvioNomina if payload else None

    if nuevo_estado_caso == "CERRADO":
        activo_forzado = False
        if fecha_cierre_forzada is None:
            fecha_cierre_forzada = _ahora_colombia()

    elif nuevo_estado_caso == "ENVIADO_NOMINA":
        activo_forzado = False
        if fecha_cierre_forzada is None:
            fecha_cierre_forzada = _ahora_colombia()

    elif nuevo_estado_caso in (
        "PENDIENTE_OPERACIONES",
        "ABIERTO",
        "DEVUELTO_NOMINA",
    ):
        activo_forzado = True

    if activo_forzado is True:
        q_other = text("""
            SELECT "IdRetiroLaboral"
            FROM public."RetiroLaboral"
            WHERE "IdRegistroPersonal" = :id_registro_personal
              AND "Activo" = true
              AND "IdRetiroLaboral" <> :id_retiro_laboral
            ORDER BY "IdRetiroLaboral" DESC
            LIMIT 1;
        """)

        other = db.execute(q_other, {
            "id_registro_personal": current["IdRegistroPersonal"],
            "id_retiro_laboral": id_retiro_laboral
        }).mappings().first()

        if other:
            raise HTTPException(
                status_code=409,
                detail=f"No se puede activar. Ya existe otro retiro ACTIVO para este trabajador (IdRetiroLaboral={other['IdRetiroLaboral']})."
            )

    def _aplicar_estado_global_si_corresponde():
        if not nuevo_estado_caso:
            return

        if nuevo_estado_caso == "PENDIENTE_OPERACIONES":
            # El estado global OPERACIONES todavía no se parametriza aquí.
            # Mientras el RQ siga en manos de Operaciones, no cambiamos
            # RegistroPersonal.IdEstadoProceso para no inventar un ID.
            return

        if nuevo_estado_caso == "ABIERTO":
            _actualizar_estado_global_trabajador(
                db,
                current["IdRegistroPersonal"],
                ESTADO_GLOBAL_ABIERTO
            )

        elif nuevo_estado_caso == "DEVUELTO_NOMINA":
            _actualizar_estado_global_trabajador(
                db,
                current["IdRegistroPersonal"],
                ESTADO_GLOBAL_DEVUELTO_NOMINA
            )

        elif nuevo_estado_caso == "ENVIADO_NOMINA":
            _actualizar_estado_global_trabajador(
                db,
                current["IdRegistroPersonal"],
                ESTADO_GLOBAL_ENVIADO_NOMINA
            )

        elif nuevo_estado_caso == "CERRADO":
            _actualizar_estado_global_trabajador(
                db,
                current["IdRegistroPersonal"],
                ESTADO_GLOBAL_ENVIADO_NOMINA
            )

    q_update = text("""
        UPDATE public."RetiroLaboral"
        SET
            "IdCliente" = COALESCE(:id_cliente, "IdCliente"),
            "IdMotivoRetiro" = COALESCE(:id_motivo_retiro, "IdMotivoRetiro"),
            "EstadoCasoRRLL" = COALESCE(:estado_caso_rrll, "EstadoCasoRRLL"),
            "FechaProceso" = COALESCE(:fecha_proceso, "FechaProceso"),
            "FechaRetiro" = COALESCE(:fecha_retiro, "FechaRetiro"),
            "FechaCierre" = COALESCE(:fecha_cierre, "FechaCierre"),
            "FechaEnvioOperaciones" = COALESCE(:fecha_envio_operaciones, "FechaEnvioOperaciones"),
            "FechaEnvioNomina" = COALESCE(:fecha_envio_nomina, "FechaEnvioNomina"),
            "ObservacionGeneral" = COALESCE(:observacion_general, "ObservacionGeneral"),
            "Activo" = COALESCE(:activo, "Activo"),
            "FechaActualizacion" = now(),
            "UsuarioActualizacion" = COALESCE(:usuario_actualizacion, "UsuarioActualizacion")
        WHERE "IdRetiroLaboral" = :id_retiro_laboral
        RETURNING
            "IdRetiroLaboral",
            "IdRegistroPersonal",
            "IdCliente",
            "IdMotivoRetiro",
            "EstadoCasoRRLL",
            "FechaProceso",
            "FechaRetiro",
            "ObservacionGeneral",
            "Activo";
    """)

    try:
        row = db.execute(q_update, {
            "id_retiro_laboral": id_retiro_laboral,
            "id_cliente": payload.IdCliente if payload else None,
            "id_motivo_retiro": payload.IdMotivoRetiro if payload else None,
            "estado_caso_rrll": nuevo_estado_caso,
            "fecha_proceso": payload.FechaProceso if payload else None,
            "fecha_retiro": payload.FechaRetiro if payload else None,
            "fecha_cierre": fecha_cierre_forzada,
            "fecha_envio_operaciones": fecha_envio_operaciones_forzada,
            "fecha_envio_nomina": fecha_envio_nomina_forzada,
            "observacion_general": payload.ObservacionGeneral if payload else None,
            "activo": activo_forzado,
            "usuario_actualizacion": payload.UsuarioActualizacion if payload else None,
        }).mappings().first()

        if row:
            _vincular_entrevista_pendiente_a_retiro(
                db=db,
                id_registro_personal=row["IdRegistroPersonal"],
                id_retiro_laboral=row["IdRetiroLaboral"]
            )

            if row["FechaRetiro"]:
                paz_existente = db.execute(
                    text("""
                        SELECT "IdPazYSalvo"
                        FROM public."PazYSalvoOperaciones"
                        WHERE "IdRetiroLaboral" = :id_retiro_laboral
                          AND "IdRegistroPersonal" = :id_registro_personal
                        ORDER BY "IdPazYSalvo" DESC
                        LIMIT 1;
                    """),
                    {
                        "id_retiro_laboral": row["IdRetiroLaboral"],
                        "id_registro_personal": row["IdRegistroPersonal"],
                    }
                ).mappings().first()

                if paz_existente:
                    db.execute(
                        text("""
                            UPDATE public."PazYSalvoOperaciones"
                            SET
                                "IdRegistroPersonal" = :id_registro_personal,
                                "IdRetiroLaboral" = :id_retiro_laboral,
                                "FechaUltimoDiaLaborado" = :fecha_retiro,
                                "FechaCarga" = CURRENT_TIMESTAMP,
                                "UsuarioCreacion" = :usuario
                            WHERE "IdPazYSalvo" = :id_paz_y_salvo;
                        """),
                        {
                            "id_registro_personal": row["IdRegistroPersonal"],
                            "id_retiro_laboral": row["IdRetiroLaboral"],
                            "fecha_retiro": row["FechaRetiro"],
                            "usuario": payload.UsuarioActualizacion or "RRLL",
                            "id_paz_y_salvo": paz_existente["IdPazYSalvo"],
                        }
                    )
                else:
                    db.execute(
                        text("""
                            INSERT INTO public."PazYSalvoOperaciones"
                            (
                                "IdRegistroPersonal",
                                "FechaUltimoDiaLaborado",
                                "Observacion",
                                "UsuarioCreacion",
                                "FechaCreacion",
                                "IdRetiroLaboral",
                                "FechaCarga"
                            )
                            VALUES
                            (
                                :id_registro_personal,
                                :fecha_retiro,
                                :observacion,
                                :usuario,
                                CURRENT_TIMESTAMP,
                                :id_retiro_laboral,
                                CURRENT_TIMESTAMP
                            );
                        """),
                        {
                            "id_registro_personal": row["IdRegistroPersonal"],
                            "fecha_retiro": row["FechaRetiro"],
                            "observacion": payload.ObservacionGeneral,
                            "usuario": payload.UsuarioActualizacion or "RRLL",
                            "id_retiro_laboral": row["IdRetiroLaboral"],
                        }
                    )

                # FechaEnvioOperaciones significa que Operaciones ya entregó
                # formalmente el caso a RRLL. No debe registrarse mientras el
                # caso siga en PENDIENTE_OPERACIONES.
                estado_resultante = str(
                    row.get("EstadoCasoRRLL") or ""
                ).strip().upper()

                if estado_resultante != "PENDIENTE_OPERACIONES":
                    # Se conserva la primera fecha registrada para que
                    # actualizaciones posteriores no cambien la fecha original.
                    db.execute(
                        text("""
                            UPDATE public."RetiroLaboral"
                            SET
                                "FechaEnvioOperaciones" = COALESCE(
                                    "FechaEnvioOperaciones",
                                    :fecha_envio_operaciones
                                ),
                                "FechaActualizacion" = CURRENT_TIMESTAMP
                            WHERE "IdRetiroLaboral" = :id_retiro_laboral;
                        """),
                        {
                            "id_retiro_laboral": row["IdRetiroLaboral"],
                            "fecha_envio_operaciones": _ahora_colombia(),
                        },
                    )

        _aplicar_estado_global_si_corresponde()
        db.commit()

    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Error actualizando retiro: {str(e)}")

    if not row:
        raise HTTPException(status_code=500, detail="No se pudo actualizar el retiro.")

    return dict(row)