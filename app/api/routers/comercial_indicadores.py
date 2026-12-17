"""Indicadores comerciales de solo lectura.

Cohorte por fecha de creacion del Lead (hora Colombia); resultados actuales.
El mismo universo filtrado alimenta resumen, graficas y detalle paginado.
"""
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.orm import Session

from infrastructure.db.deps import get_db
from infrastructure.security.comercial_guard import require_comercial_consulta


router = APIRouter()
_ZONA_COLOMBIA = timezone(timedelta(hours=-5))
Periodo = Literal["todo", "semana", "mes", "anio", "personalizado"]
Grupo = Literal["todos", "cotizados", "sin_cotizar"]

_ESTADOS = (
    ("PENDIENTE_COTIZAR", "Pendiente cotizar"),
    ("COTIZADO", "Cotizado"),
    ("GANADA", "Ganada"),
    ("PERDIDA", "Perdida"),
    ("CANCELADA", "Cancelada"),
    ("NO_COTIZADO", "No cotizado"),
)


def _porcentaje(numerador, denominador):
    if not denominador:
        return 0.0
    return float(
        (Decimal(numerador) * 100 / Decimal(denominador)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    )


def _siguiente_mes(dia):
    return date(dia.year + (dia.month == 12), dia.month % 12 + 1, 1)


def _resolver_periodo(periodo, fecha, desde, hasta):
    """Devuelve limites calendario inclusivo/exclusivo y granularidad."""
    if periodo == "todo":
        if desde is not None or hasta is not None:
            raise HTTPException(422, "Use periodo personalizado para indicar desde y hasta.")
        return None, None, "month"
    referencia = fecha or datetime.now(_ZONA_COLOMBIA).date()
    if periodo != "personalizado" and (desde is not None or hasta is not None):
        raise HTTPException(422, "Use periodo personalizado para indicar desde y hasta.")
    try:
        if periodo == "semana":
            inicio = referencia - timedelta(days=referencia.weekday())
            return inicio, inicio + timedelta(days=7), "day"
        if periodo == "mes":
            inicio = referencia.replace(day=1)
            return inicio, _siguiente_mes(inicio), "day"
        if periodo == "anio":
            inicio = date(referencia.year, 1, 1)
            return inicio, date(referencia.year + 1, 1, 1), "month"
        if desde is None or hasta is None or hasta < desde:
            raise HTTPException(422, "Indique un rango de fechas valido (desde y hasta).")
        fin = hasta + timedelta(days=1)
        if (fin - desde).days > 366 * 20:
            raise HTTPException(422, "El rango personalizado no puede superar 20 anios. Use Todos para consultar el historico completo.")
        return desde, fin, "day" if (fin - desde).days <= 62 else "month"
    except (ValueError, OverflowError):
        raise HTTPException(422, "El periodo seleccionado esta fuera del rango valido.")


def _filtros(
    periodo: Periodo = Query("todo"),
    fecha: date | None = Query(None),
    desde: date | None = Query(None),
    hasta: date | None = Query(None),
    id_responsable: UUID | None = Query(None),
    id_origen: int | None = Query(None, gt=0),
    id_linea_negocio: int | None = Query(None, gt=0),
):
    inicio, fin, granularidad = _resolver_periodo(periodo, fecha, desde, hasta)
    condiciones = []
    parametros = {"granularidad": granularidad}
    if inicio is not None:
        condiciones.append('l."FechaCreacion" >= :inicio')
        parametros["inicio"] = datetime.combine(inicio, time.min, _ZONA_COLOMBIA)
    if fin is not None:
        condiciones.append('l."FechaCreacion" < :fin')
        parametros["fin"] = datetime.combine(fin, time.min, _ZONA_COLOMBIA)
    for nombre, columna, valor in (
        ("id_responsable", '"IdUsuarioResponsable"', id_responsable),
        ("id_origen", '"IdOrigenLead"', id_origen),
        ("id_linea_negocio", '"IdLineaNegocio"', id_linea_negocio),
    ):
        if valor is not None:
            # Solo columnas constantes; los valores siempre se enlazan.
            condiciones.append(f"l.{columna} = :{nombre}")
            parametros[nombre] = valor
    return {
        "periodo": periodo,
        "inicio": inicio,
        "fin": fin,
        "granularidad": granularidad,
        "condiciones": condiciones,
        "parametros": parametros,
    }


def _base(filtros):
    where = " AND ".join(filtros["condiciones"]) or "TRUE"
    # Una fila por Lead. Los intentos SMTP se verifican con EXISTS:
    # nunca multiplican una cotizacion ni un Lead.
    return f"""
WITH base AS (
    SELECT
        l."IdLead" AS id_lead,
        l."RazonSocial" AS razon_social,
        l."FechaCreacion" AS fecha_creacion,
        l."FechaCierre" AS fecha_cierre,
        CAST(l."FechaCreacion" AT TIME ZONE 'America/Bogota' AS date) AS fecha_local,
        e."Codigo" AS estado,
        e."Nombre" AS nombre_estado,
        CAST(l."IdUsuarioResponsable" AS text) AS id_responsable,
        u."NombreUsuario" AS responsable,
        CAST(l."IdOrigenLead" AS text) AS id_origen,
        o."Nombre" AS origen,
        CAST(l."IdLineaNegocio" AS text) AS id_linea_negocio,
        n."Nombre" AS linea_negocio,
        c.total AS cotizaciones,
        c.enviadas AS enviadas,
        c.enviadas > 0 AS cotizado,
        c.primera AS primera_cotizacion
    FROM public."ComercialLead" l
    JOIN public."ComercialEstadoLead" e
        ON e."IdEstadoLead" = l."IdEstadoLead"
    JOIN public."Usuario" u ON u."IdUsuario" = l."IdUsuarioResponsable"
    JOIN public."ComercialOrigenLead" o ON o."IdOrigenLead" = l."IdOrigenLead"
    JOIN public."ComercialLineaNegocio" n ON n."IdLineaNegocio" = l."IdLineaNegocio"
    LEFT JOIN LATERAL (
        SELECT COUNT(*) AS total,
               COUNT(*) FILTER (WHERE q.confirmada) AS enviadas,
               MIN(q.fecha_envio) FILTER (WHERE q.confirmada) AS primera
        FROM (
            SELECT c."FechaEnvio" AS fecha_envio,
                   (c."EstadoCotizacion" = 'ENVIADA'
                    AND c."FechaEnvio" IS NOT NULL
                    AND EXISTS (
                        SELECT 1 FROM public."ComercialCotizacionEnvio" ce
                        WHERE ce."IdCotizacion" = c."IdCotizacion"
                          AND ce."EstadoEnvio" = 'ENVIADO'
                    )) AS confirmada
            FROM public."ComercialLeadCotizacion" c
            WHERE c."IdLead" = l."IdLead"
        ) q
    ) c ON TRUE
    WHERE {where}
)
"""


def _consulta_resumen(filtros):
    # Todas las agregaciones provienen de una unica sentencia/snapshot.
    campos = (
        ("estado", "estado", "nombre_estado"),
        ("evolucion",
         "CAST(CAST(date_trunc(CAST(:granularidad AS text), CAST(fecha_local AS timestamp)) AS date) AS text)",
         "CAST(CAST(date_trunc(CAST(:granularidad AS text), CAST(fecha_local AS timestamp)) AS date) AS text)"),
        ("responsable", "id_responsable", "responsable"),
        ("origen", "id_origen", "origen"),
        ("linea", "id_linea_negocio", "linea_negocio"),
    )
    partes = []
    for tipo, clave, etiqueta in campos:
        partes.append(f"""
SELECT '{tipo}' AS tipo, {clave} AS clave, {etiqueta} AS etiqueta,
       estado, cotizado, COUNT(*) AS cantidad,
       COALESCE(SUM(cotizaciones), 0) AS cotizaciones,
       COALESCE(SUM(enviadas), 0) AS enviadas
FROM base
GROUP BY 2, 3, 4, 5
""")
    return _base(filtros) + " UNION ALL ".join(partes)


def _resumen_filas(filas, filtros):
    estados = {
        codigo: {"codigo": codigo, "nombre": nombre, "cotizados": 0, "sin_cotizar": 0}
        for codigo, nombre in _ESTADOS
    }
    dimensiones = {k: {} for k in ("evolucion", "responsable", "origen", "linea")}
    total_cotizaciones = enviadas = 0
    for f in filas:
        grupo = "cotizados" if f["cotizado"] else "sin_cotizar"
        cantidad = int(f["cantidad"])
        if f["tipo"] == "estado":
            item = estados.setdefault(f["estado"], {
                "codigo": f["estado"], "nombre": f["etiqueta"],
                "cotizados": 0, "sin_cotizar": 0,
            })
            item[grupo] += cantidad
            total_cotizaciones += int(f["cotizaciones"])
            enviadas += int(f["enviadas"])
        else:
            item = dimensiones[f["tipo"]].setdefault(f["clave"], {
                "id": f["clave"], "nombre": f["etiqueta"],
                "cotizados": 0, "sin_cotizar": 0, "ganadas": 0,
                "cotizaciones_enviadas": 0,
            })
            item[grupo] += cantidad
            if f["estado"] == "GANADA":
                item["ganadas"] += cantidad
            item["cotizaciones_enviadas"] += int(f["enviadas"])

    cotizados = sum(e["cotizados"] for e in estados.values())
    sin_cotizar = sum(e["sin_cotizar"] for e in estados.values())
    total = cotizados + sin_cotizar

    for e in estados.values():
        e["total"] = e["cotizados"] + e["sin_cotizar"]
        e["porcentaje_general"] = _porcentaje(e["total"], total)
        e["porcentaje_general_cotizados"] = _porcentaje(e["cotizados"], total)
        e["porcentaje_general_sin_cotizar"] = _porcentaje(e["sin_cotizar"], total)
        e["porcentaje_grupo_cotizados"] = _porcentaje(e["cotizados"], cotizados)
        e["porcentaje_grupo_sin_cotizar"] = _porcentaje(e["sin_cotizar"], sin_cotizar)

    # Completar dias/meses sin registros en periodos seleccionados.
    periodos = dimensiones["evolucion"]
    inicio, fin = filtros["inicio"], filtros["fin"]
    if inicio is not None and fin is not None:
        dia = inicio if filtros["granularidad"] == "day" else inicio.replace(day=1)
        while dia < fin:
            clave = dia.isoformat()
            periodos.setdefault(clave, {
                "id": clave, "nombre": clave, "cotizados": 0,
                "sin_cotizar": 0, "ganadas": 0, "cotizaciones_enviadas": 0,
            })
            if filtros["granularidad"] == "day":
                dia += timedelta(days=1)
            elif dia.year == fin.year and dia.month == fin.month:
                break
            else:
                dia = _siguiente_mes(dia)

    for coleccion in dimensiones.values():
        for item in coleccion.values():
            item["total"] = item["cotizados"] + item["sin_cotizar"]
            item["porcentaje_general"] = _porcentaje(item["total"], total)
            item["porcentaje_cotizacion"] = _porcentaje(item["cotizados"], item["total"])
            item["porcentaje_ganadas"] = _porcentaje(item["ganadas"], item["total"])

    ganadas = estados["GANADA"]["total"]
    perdidas = estados["PERDIDA"]["total"]
    return {
        "filtros": {
            "periodo": filtros["periodo"],
            "desde": inicio.isoformat() if inicio else None,
            "hasta": (fin - timedelta(days=1)).isoformat() if fin else None,
            "granularidad": filtros["granularidad"],
            "criterio_fecha": "CREACION_LEAD",
            "estados": "ACTUALES",
        },
        "resumen": {
            "total_leads": total,
            "leads_cotizados": cotizados,
            "leads_sin_cotizar": sin_cotizar,
            "porcentaje_cotizados": _porcentaje(cotizados, total),
            "porcentaje_sin_cotizar": _porcentaje(sin_cotizar, total),
            "cotizaciones_registradas": total_cotizaciones,
            "cotizaciones_enviadas": enviadas,
            "ganadas": ganadas,
            "porcentaje_conversion_general": _porcentaje(ganadas, total),
            "porcentaje_efectividad_cierre": _porcentaje(ganadas, ganadas + perdidas),
        },
        "estados": list(estados.values()),
        "evolucion": sorted(periodos.values(), key=lambda e: e["id"]),
        "responsables": sorted(dimensiones["responsable"].values(), key=lambda e: (-e["total"], e["nombre"])),
        "origenes": sorted(dimensiones["origen"].values(), key=lambda e: (-e["total"], e["nombre"])),
        "lineas_negocio": sorted(dimensiones["linea"].values(), key=lambda e: (-e["total"], e["nombre"])),
    }


@router.get("/indicadores", summary="Consultar indicadores comerciales")
def consultar_indicadores(
    filtros=Depends(_filtros),
    db: Session = Depends(get_db),
    current=Depends(require_comercial_consulta),
):
    filas = db.execute(text(_consulta_resumen(filtros)), filtros["parametros"]).mappings().all()
    return _resumen_filas(filas, filtros)


@router.get("/indicadores/detalle", summary="Consultar Leads de un indicador")
def consultar_detalle_indicadores(
    grupo: Grupo = Query("todos"),
    estado: str | None = Query(None, max_length=60),
    segmento_fecha: date | None = Query(None),
    offset: int = Query(0, ge=0),
    limite: int = Query(20, ge=1, le=100),
    filtros=Depends(_filtros),
    db: Session = Depends(get_db),
    current=Depends(require_comercial_consulta),
):
    condiciones = []
    parametros = dict(filtros["parametros"], offset=offset, limite=limite)
    if grupo == "cotizados":
        condiciones.append("cotizado IS TRUE")
    elif grupo == "sin_cotizar":
        condiciones.append("cotizado IS FALSE")
    if estado:
        condiciones.append("estado = :estado")
        parametros["estado"] = estado
    if segmento_fecha is not None:
        # Usa la misma agrupacion temporal que la grafica.
        condiciones.append(
            "CAST(date_trunc(CAST(:granularidad AS text), CAST(fecha_local AS timestamp)) AS date) = :segmento_fecha"
        )
        parametros["segmento_fecha"] = segmento_fecha
    where = " AND ".join(condiciones) or "TRUE"
    # Una sentencia: pagina y total corresponden al mismo universo.
    sql = _base(filtros) + f"""
, coincidencias AS (
    SELECT id_lead, razon_social, fecha_creacion, fecha_cierre,
           estado, nombre_estado, id_responsable, responsable,
           id_origen, origen, id_linea_negocio, linea_negocio,
           cotizado, cotizaciones, enviadas, primera_cotizacion
    FROM base WHERE {where}
), pagina AS (
    SELECT * FROM coincidencias
    ORDER BY fecha_creacion DESC, id_lead DESC
    OFFSET :offset LIMIT :limite
)
SELECT (SELECT COUNT(*) FROM coincidencias) AS total,
       COALESCE(
           (SELECT jsonb_agg(to_jsonb(p) ORDER BY p.fecha_creacion DESC, p.id_lead DESC)
            FROM pagina p),
           CAST('[]' AS jsonb)
       ) AS registros
"""
    fila = db.execute(text(sql), parametros).mappings().one()
    return {
        "total": int(fila["total"]), "offset": offset, "limite": limite,
        "registros": fila["registros"],
    }
