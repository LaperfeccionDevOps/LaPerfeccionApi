# ruff: noqa: B008, BLE001, RUF010

import os
from io import BytesIO
from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel
from fastapi.responses import StreamingResponse
from sqlalchemy import text
from sqlalchemy.orm import Session
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from infrastructure.db.deps import get_db
from repositories.gestion_salarial_repo import GestionSalarialRepo

from utilidades.reporte_synergy_excel import (
    consultar_datos_reporte_synergy,
    normalizar_filas_reporte,
    preparar_filas_maestro_dotacion,
)
from utilidades.drive_service import sincronizar_registro_contratacion_dotacion

router = APIRouter(prefix="/api/nomina-retiros", tags=["Nómina Retiros"])

COLOMBIA_TZ = timezone(timedelta(hours=-5))


class ObservacionNominaRequest(BaseModel):
    observacion_nomina: str | None = None


class FinalizarRetiroNominaRequest(BaseModel):
    fecha_pago_liquidacion: date


class DevolverRetiroNominaRequest(BaseModel):
    motivo_devolucion: str


FILTRO_NOMINA_SQL = """
UPPER(COALESCE(rl."EstadoCasoRRLL", '')) <> 'CANCELADO' AND (
    rp."IdEstadoProceso" IN (30, 32, 35)
    OR UPPER(COALESCE(rl."EstadoCasoRRLL", '')) IN ('ABIERTO', 'ENVIADO_NOMINA', 'CERRADO')
)
"""


def _consultar_retiros_nomina(db: Session):
    query = text(f"""
        SELECT
            rl."IdRetiroLaboral",
            rl."IdRegistroPersonal",
            rp."NumeroIdentificacion",
            rp."Nombres",
            rp."Apellidos",
            COALESCE(c."Nombre", 'SIN CLIENTE') AS "NombreCliente",
            rl."IdVinculacionLaboral",
            ec."Codigo" AS "EmpresaCodigo",
            ec."Nombre" AS "EmpresaNombre",
            rl."FechaProceso",
            rl."FechaRetiro",
            rl."FechaCierre",
            rl."FechaEnvioNomina",
            rl."FechaPagoLiquidacion",
            rl."EstadoCasoRRLL",
            rp."IdEstadoProceso",
            ep."Nombre" AS "EstadoProceso",
            mr."Nombre" AS "MotivoRetiro",
            tr."Nombre" AS "TipificacionRetiro",
            rl."ObservacionGeneral",
            rl."ObservacionRetiro",
            rl."ObservacionNomina",
            rl."UsuarioObservacionNomina",
            rl."FechaObservacionNomina",
            CASE
                WHEN rp."IdEstadoProceso" = 32
                  OR UPPER(COALESCE(rl."EstadoCasoRRLL", '')) = 'ENVIADO_NOMINA'
                THEN true
                ELSE false
            END AS "PuedeGestionarNomina"
        FROM public."RetiroLaboral" rl
        INNER JOIN public."RegistroPersonal" rp
            ON rp."IdRegistroPersonal" = rl."IdRegistroPersonal"
        LEFT JOIN public."VinculacionLaboral" vl_empresa
            ON vl_empresa."IdVinculacionLaboral" = rl."IdVinculacionLaboral"
        LEFT JOIN public."EmpresaContratante" ec
            ON ec."IdEmpresaContratante" = vl_empresa."IdEmpresaContratante"
        LEFT JOIN public."Cliente" c
            ON c."IdCliente" = rl."IdCliente"
        LEFT JOIN public."EstadoProceso" ep
            ON ep."IdEstadoProceso" = rp."IdEstadoProceso"
        LEFT JOIN public."MotivoRetiro" mr
            ON mr."IdMotivoRetiro" = rl."IdMotivoRetiro"
        LEFT JOIN public."TipificacionRetiro" tr
            ON tr."IdTipificacionRetiro" = rl."IdTipificacionRetiro"
        WHERE {FILTRO_NOMINA_SQL}
        ORDER BY
            CASE
                WHEN rp."IdEstadoProceso" = 32
                  OR UPPER(COALESCE(rl."EstadoCasoRRLL", '')) = 'ENVIADO_NOMINA'
                THEN 0
                WHEN rp."IdEstadoProceso" = 35 THEN 1
                ELSE 2
            END,
            rl."FechaCreacion" DESC;
    """)

    return [dict(row) for row in db.execute(query).mappings().all()]


def _valor_fecha_excel(fecha):
    if not fecha:
        return ""

    if isinstance(fecha, datetime):
        return fecha.date()

    return fecha


def _valor_fecha_hora_excel(fecha):
    if not fecha:
        return ""

    if isinstance(fecha, datetime):
        if fecha.tzinfo is not None:
            fecha = fecha.astimezone(COLOMBIA_TZ).replace(tzinfo=None)

        return fecha

    return fecha


def _nombre_completo(row):
    nombres = row.get("Nombres") or ""
    apellidos = row.get("Apellidos") or ""
    return " ".join(f"{nombres} {apellidos}".split()).upper()


def _configurar_hoja_detalle(ws, titulo, registros):
    verde = "008060"
    verde_claro = "E8F7F0"
    gris_texto = "374151"
    blanco = "FFFFFF"
    gris_fila = "F9FAFB"
    borde_color = "D9E2EC"

    header_fill = PatternFill("solid", fgColor=verde)
    title_fill = PatternFill("solid", fgColor=verde_claro)
    thin = Side(style="thin", color=borde_color)
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    ws.merge_cells("A1:G1")
    ws["A1"] = titulo
    ws["A1"].font = Font(bold=True, size=16, color=verde)
    ws["A1"].fill = title_fill
    ws["A1"].alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 30

    ws.merge_cells("A2:G2")
    ws["A2"] = f"Generado: {datetime.now(COLOMBIA_TZ).strftime('%d/%m/%Y %I:%M %p')}"
    ws["A2"].font = Font(italic=True, size=10, color="6B7280")
    ws["A2"].alignment = Alignment(horizontal="left", vertical="center")

    encabezados = [
        "Identificación",
        "Nombre completo",
        "Fecha de retiro",
        "Fecha envío RRLL a Nómina",
        "Fecha pago liquidación",
        "Cliente",
        "Estado",
    ]

    for col, header in enumerate(encabezados, start=1):
        cell = ws.cell(row=4, column=col, value=header)
        cell.fill = header_fill
        cell.font = Font(bold=True, color=blanco)
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = border

    ws.row_dimensions[4].height = 24

    for row_idx, registro in enumerate(registros, start=5):
        estado_caso = str(registro.get("EstadoCasoRRLL") or "").upper()
        id_estado = int(registro.get("IdEstadoProceso") or 0)

        if id_estado == 35:
            estado_excel = "Retirado"
        elif id_estado == 32 or estado_caso == "ENVIADO_NOMINA":
            estado_excel = "Cerrado"
        elif estado_caso == "CERRADO":
            estado_excel = "Cerrado"
        else:
           estado_excel = "Abierto"

        valores = [
            registro.get("NumeroIdentificacion") or "",
            _nombre_completo(registro),
            _valor_fecha_excel(registro.get("FechaRetiro")),
            _valor_fecha_hora_excel(registro.get("FechaCierre")),
            _valor_fecha_excel(registro.get("FechaPagoLiquidacion")),
            " ".join(
                str(registro.get("NombreCliente") or "SIN CLIENTE")
                .replace("\r", " ")
                .replace("\n", " ")
                .split()
            ).upper(),
            estado_excel.upper(),
        ]

        for col_idx, valor in enumerate(valores, start=1):
            cell = ws.cell(row=row_idx, column=col_idx, value=valor)
            cell.border = border
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            cell.font = Font(color=gris_texto)

            if row_idx % 2 == 0:
                cell.fill = PatternFill("solid", fgColor=gris_fila)

            if col_idx in (3, 5) and valor:
                cell.number_format = "DD/MM/YYYY"

            if col_idx == 4 and valor:
                cell.number_format = "DD/MM/YYYY hh:mm AM/PM"

            if col_idx == 7:
                estado = str(valor).upper()
                if "RETIRADO" in estado:
                    cell.fill = PatternFill("solid", fgColor="DCFCE7")
                    cell.font = Font(color="166534", bold=True)
                elif "CERRADO" in estado or "NÓMINA" in estado or "NOMINA" in estado:
                    cell.fill = PatternFill("solid", fgColor="DBEAFE")
                    cell.font = Font(color="1D4ED8", bold=True)
                else:
                    cell.fill = PatternFill("solid", fgColor="FEF3C7")
                    cell.font = Font(color="92400E", bold=True)

        ws.row_dimensions[row_idx].height = 30

    widths = {
        "A": 20,
        "B": 42,
        "C": 18,
        "D": 28,
        "E": 24,
        "F": 60,
        "G": 24,
    }

    for col, width in widths.items():
        ws.column_dimensions[col].width = width

    ws.freeze_panes = "A5"
    ws.auto_filter.ref = f"A4:G{max(4, len(registros) + 4)}"


@router.get("")
def listar_retiros_nomina(db: Session = Depends(get_db)):
    try:
        query = text(f"""
            SELECT
                rl."IdRetiroLaboral",
                rl."IdRegistroPersonal",
                rp."NumeroIdentificacion",
                rp."Nombres",
                rp."Apellidos",
                COALESCE(c."Nombre", 'SIN CLIENTE') AS "NombreCliente",
            rl."IdVinculacionLaboral",
            ec."Codigo" AS "EmpresaCodigo",
            ec."Nombre" AS "EmpresaNombre",
                rl."FechaProceso",
                rl."FechaRetiro",
                pso."FechaCreacion" AS "FechaPazYSalvo",
                rl."FechaCierre",
                rl."FechaEnvioNomina",
                rl."FechaPagoLiquidacion",
                rl."EstadoCasoRRLL",
                rl."FechaCreacion", rl."FechaCancelacion", rl."MotivoCancelacion", rl."UsuarioCancelacion",
                rl."IdUsuarioCancelacion", rl."NombreUsuarioCancelacion",
                rq_hist."IdRQOperaciones", rq_hist."ConsecutivoRQ",
                pso."IdPazYSalvo",

                -- Último día laborado hasta creación del Paz y Salvo.
                -- Esta medición se conserva en días calendario.
                CASE
                    WHEN rl."FechaRetiro" IS NOT NULL
                     AND pso."FechaCreacion" IS NOT NULL
                     AND DATE(pso."FechaCreacion") >= rl."FechaRetiro"
                    THEN DATE(pso."FechaCreacion") - rl."FechaRetiro"
                    ELSE NULL
                END AS "DiasRetiroPazYSalvo",

                -- Paz y Salvo hasta cierre de RRLL.
                -- Se entrega en segundos para mostrar minutos, horas o días
                -- sin perder la hora real del proceso.
                CASE
                    WHEN pso."FechaCreacion" IS NOT NULL
                     AND rl."FechaCierre" IS NOT NULL
                     AND rl."FechaCierre" >= pso."FechaCreacion"
                    THEN ROUND(
                        EXTRACT(
                            EPOCH FROM (
                                rl."FechaCierre" - pso."FechaCreacion"
                            )
                        )
                    )::bigint
                    ELSE NULL
                END AS "SegundosPazYSalvoCierreRRLL",

                -- Cierre de RRLL hasta gestión/finalización de Nómina.
                -- También se entrega en segundos para conservar la precisión.
                CASE
                    WHEN rl."FechaCierre" IS NOT NULL
                     AND rl."FechaEnvioNomina" IS NOT NULL
                     AND rl."FechaEnvioNomina" >= rl."FechaCierre"
                    THEN ROUND(
                        EXTRACT(
                            EPOCH FROM (
                                rl."FechaEnvioNomina" - rl."FechaCierre"
                            )
                        )
                    )::bigint
                    ELSE NULL
                END AS "SegundosCierreRRLLNomina",

                rp."IdEstadoProceso",
                ep."Nombre" AS "EstadoProceso",
                mr."Nombre" AS "MotivoRetiro",
                tr."Nombre" AS "TipificacionRetiro",
                rl."ObservacionGeneral",
                rl."ObservacionRetiro",
                rl."ObservacionNomina",
                rl."UsuarioObservacionNomina",
                rl."FechaObservacionNomina",

                CASE
                    WHEN rl."EstadoCasoRRLL" = 'CANCELADO' THEN false
                    WHEN rp."IdEstadoProceso" = 32
                      OR UPPER(
                            TRIM(
                                COALESCE(rl."EstadoCasoRRLL", '')
                            )
                         ) = 'ENVIADO_NOMINA'
                    THEN true
                    ELSE false
                END AS "PuedeGestionarNomina"

            FROM public."RetiroLaboral" rl

            INNER JOIN public."RegistroPersonal" rp
                ON rp."IdRegistroPersonal" = rl."IdRegistroPersonal"
        LEFT JOIN public."VinculacionLaboral" vl_empresa
            ON vl_empresa."IdVinculacionLaboral" = rl."IdVinculacionLaboral"
        LEFT JOIN public."EmpresaContratante" ec
            ON ec."IdEmpresaContratante" = vl_empresa."IdEmpresaContratante"

            -- Se toma un solo Paz y Salvo por retiro.
            -- Esto evita que el mismo retiro aparezca repetido cuando
            -- existen varios registros asociados.
            LEFT JOIN LATERAL (
                SELECT
                    pso_ultimo."FechaCreacion", pso_ultimo."IdPazYSalvo"
                FROM public."PazYSalvoOperaciones" pso_ultimo
                WHERE pso_ultimo."IdRetiroLaboral" = rl."IdRetiroLaboral"
                ORDER BY
                    pso_ultimo."FechaCreacion" DESC NULLS LAST
                LIMIT 1
            ) pso ON true
            LEFT JOIN LATERAL (
                SELECT rq."IdRQOperaciones", rq."ConsecutivoRQ"
                FROM public."RQOperaciones" rq
                WHERE rq."IdRetiroLaboral" = rl."IdRetiroLaboral"
                  AND rq."EstadoRQ" = 'CANCELADO'
                ORDER BY rq."IdRQOperaciones" DESC
                LIMIT 1
            ) rq_hist ON rl."EstadoCasoRRLL" = 'CANCELADO'

            LEFT JOIN public."Cliente" c
                ON c."IdCliente" = rl."IdCliente"

            LEFT JOIN public."EstadoProceso" ep
                ON ep."IdEstadoProceso" = rp."IdEstadoProceso"

            LEFT JOIN public."MotivoRetiro" mr
                ON mr."IdMotivoRetiro" = rl."IdMotivoRetiro"

            LEFT JOIN public."TipificacionRetiro" tr
                ON tr."IdTipificacionRetiro" = rl."IdTipificacionRetiro"

            WHERE ({FILTRO_NOMINA_SQL}) OR rl."EstadoCasoRRLL" = 'CANCELADO'

            ORDER BY
                CASE
                    WHEN rp."IdEstadoProceso" = 32
                      OR UPPER(
                            TRIM(
                                COALESCE(rl."EstadoCasoRRLL", '')
                            )
                         ) = 'ENVIADO_NOMINA'
                    THEN 0

                    WHEN rp."IdEstadoProceso" = 35
                    THEN 1

                    ELSE 2
                END,
                rl."FechaCreacion" DESC;
        """)

        rows = db.execute(query).mappings().all()

        return {
            "success": True,
            "message": "Retiros de nómina consultados correctamente.",
            "data": [dict(row) for row in rows],
        }

    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Error al consultar retiros de nómina: {e!s}"
        )

@router.put("/{id_retiro_laboral}/observacion-nomina")
def guardar_observacion_nomina(
    id_retiro_laboral: int,
    payload: ObservacionNominaRequest,
    db: Session = Depends(get_db)
):
    try:
        query_retiro = text("""
            SELECT
                rl."IdRetiroLaboral",
                rl."EstadoCasoRRLL",
                rp."IdEstadoProceso"
            FROM public."RetiroLaboral" rl
            INNER JOIN public."RegistroPersonal" rp
                ON rp."IdRegistroPersonal" = rl."IdRegistroPersonal"
            WHERE rl."IdRetiroLaboral" = :id_retiro_laboral
            FOR UPDATE OF rl, rp;
        """)

        retiro = db.execute(
            query_retiro,
            {"id_retiro_laboral": id_retiro_laboral}
        ).mappings().first()

        if not retiro:
            raise HTTPException(status_code=404, detail="Retiro laboral no encontrado.")

        estado_caso = str(retiro["EstadoCasoRRLL"] or "").upper()
        if estado_caso == "CANCELADO":
            raise HTTPException(status_code=409, detail="El retiro cancelado es de solo consulta.")

        if estado_caso not in ("ENVIADO_NOMINA", "CERRADO"):
            raise HTTPException(
                status_code=400,
                detail="Solo se puede registrar observación de nómina en retiros enviados a nómina o retirados."
            )

        query_update = text("""
            UPDATE public."RetiroLaboral"
            SET
                "ObservacionNomina" = :observacion_nomina,
                "UsuarioObservacionNomina" = 'nomina',
                "FechaObservacionNomina" = NOW(),
                "FechaActualizacion" = NOW(),
                "UsuarioActualizacion" = 'nomina'
            WHERE "IdRetiroLaboral" = :id_retiro_laboral
            RETURNING
                "IdRetiroLaboral",
                "ObservacionNomina",
                "UsuarioObservacionNomina",
                "FechaObservacionNomina";
        """)

        actualizado = db.execute(query_update, {
            "id_retiro_laboral": id_retiro_laboral,
            "observacion_nomina": payload.observacion_nomina,
        }).mappings().first()

        db.commit()

        return {
            "success": True,
            "message": "Observación de nómina guardada correctamente.",
            "data": dict(actualizado),
        }

    except HTTPException:
        db.rollback()
        raise

    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail=f"Error guardando observación de nómina: {e!s}"
        )


@router.get("/indicadores")
def obtener_indicadores_nomina_retiros(db: Session = Depends(get_db)):
    try:
        # ============================================================
        # 1. TOTALES POR ESTADO
        # ============================================================
        query_totales = text(f"""
            WITH clasificados AS (
                SELECT
                    rl."IdRetiroLaboral",

                    CASE
                        WHEN rp."IdEstadoProceso" = 35
                        THEN 'RETIRADO'

                        WHEN rp."IdEstadoProceso" = 32
                          OR UPPER(
                                TRIM(
                                    COALESCE(rl."EstadoCasoRRLL", '')
                                )
                             ) IN (
                                'ENVIADO_NOMINA',
                                'CERRADO'
                             )
                        THEN 'CERRADO'

                        WHEN UPPER(
                                TRIM(
                                    COALESCE(rl."EstadoCasoRRLL", '')
                                )
                             ) = 'ABIERTO'
                        THEN 'ABIERTO'

                        ELSE 'OTRO'
                    END AS grupo

                FROM public."RetiroLaboral" rl

                INNER JOIN public."RegistroPersonal" rp
                    ON rp."IdRegistroPersonal" = rl."IdRegistroPersonal"

                WHERE {FILTRO_NOMINA_SQL}
            )

            SELECT
                COUNT(*) FILTER (
                    WHERE grupo = 'CERRADO'
                )::int AS cerrados,

                COUNT(*) FILTER (
                    WHERE grupo = 'ABIERTO'
                )::int AS abiertos,

                COUNT(*) FILTER (
                    WHERE grupo = 'RETIRADO'
                )::int AS retirados,

                COUNT(*)::int AS total

            FROM clasificados;
        """)

        totales_row = db.execute(query_totales).mappings().first()

        abiertos = int(totales_row["abiertos"] or 0)
        cerrados = int(totales_row["cerrados"] or 0)
        retirados = int(totales_row["retirados"] or 0)
        total = int(totales_row["total"] or 0)

        # ============================================================
        # 2. RETIROS POR MES
        # ============================================================
        query_retiros_mes = text(f"""
            SELECT
                EXTRACT(YEAR FROM datos.fecha_base)::int AS anio,
                EXTRACT(MONTH FROM datos.fecha_base)::int AS mes_numero,
                COUNT(
                    DISTINCT datos.id_retiro_laboral
                )::int AS cantidad

            FROM (
                SELECT
                    rl."IdRetiroLaboral" AS id_retiro_laboral,
                    rl."FechaRetiro" AS fecha_base

                FROM public."RetiroLaboral" rl

                INNER JOIN public."RegistroPersonal" rp
                    ON rp."IdRegistroPersonal" = rl."IdRegistroPersonal"

                WHERE {FILTRO_NOMINA_SQL}
                  AND rl."FechaRetiro" IS NOT NULL
            ) datos

            GROUP BY
                EXTRACT(YEAR FROM datos.fecha_base),
                EXTRACT(MONTH FROM datos.fecha_base)

            ORDER BY
                anio,
                mes_numero;
        """)

        meses_nombre = {
            1: "enero",
            2: "febrero",
            3: "marzo",
            4: "abril",
            5: "mayo",
            6: "junio",
            7: "julio",
            8: "agosto",
            9: "septiembre",
            10: "octubre",
            11: "noviembre",
            12: "diciembre",
        }

        retiros_por_mes_rows = (
            db.execute(query_retiros_mes)
            .mappings()
            .all()
        )

        retiros_por_mes = [
            {
                "mes": (
                    f"{meses_nombre.get(int(row['mes_numero']), 'sin-mes')}"
                    f"-{int(row['anio'])}"
                ),
                "cantidad": int(row["cantidad"] or 0),
            }
            for row in retiros_por_mes_rows
        ]

        # ============================================================
        # 3. PROMEDIOS DE TIEMPO
        # ============================================================
        query_promedios = text(f"""
            SELECT
                -- Último día laborado hasta Paz y Salvo:
                -- se conserva en días calendario.
                ROUND(
                    AVG(
                        CASE
                            WHEN rl."FechaRetiro" IS NOT NULL
                             AND pso."FechaCreacion" IS NOT NULL
                             AND DATE(pso."FechaCreacion") >=
                                 rl."FechaRetiro"
                            THEN
                                DATE(pso."FechaCreacion")
                                - rl."FechaRetiro"
                            ELSE NULL
                        END
                    ),
                    2
                ) AS promedio_paz_y_salvo_dias,

                -- Paz y Salvo hasta cierre de RRLL:
                -- resultado exacto en segundos.
                ROUND(
                    AVG(
                        CASE
                            WHEN pso."FechaCreacion" IS NOT NULL
                             AND rl."FechaCierre" IS NOT NULL
                             AND rl."FechaCierre" >=
                                 pso."FechaCreacion"
                            THEN EXTRACT(
                                EPOCH FROM (
                                    rl."FechaCierre"
                                    - pso."FechaCreacion"
                                )
                            )
                            ELSE NULL
                        END
                    ),
                    0
                ) AS promedio_rrll_segundos,

                -- Cierre de RRLL hasta finalización de Nómina:
                -- resultado exacto en segundos.
                ROUND(
                    AVG(
                        CASE
                            WHEN rl."FechaCierre" IS NOT NULL
                             AND rl."FechaEnvioNomina" IS NOT NULL
                             AND rl."FechaEnvioNomina" >=
                                 rl."FechaCierre"
                            THEN EXTRACT(
                                EPOCH FROM (
                                    rl."FechaEnvioNomina"
                                    - rl."FechaCierre"
                                )
                            )
                            ELSE NULL
                        END
                    ),
                    0
                ) AS promedio_nomina_segundos

            FROM public."RetiroLaboral" rl

            INNER JOIN public."RegistroPersonal" rp
                ON rp."IdRegistroPersonal" = rl."IdRegistroPersonal"

            -- Se usa un único Paz y Salvo por retiro para que
            -- cada proceso participe una sola vez en el promedio.
            LEFT JOIN LATERAL (
                SELECT
                    pso_ultimo."FechaCreacion"
                FROM public."PazYSalvoOperaciones" pso_ultimo
                WHERE
                    pso_ultimo."IdRetiroLaboral" =
                    rl."IdRetiroLaboral"
                ORDER BY
                    pso_ultimo."FechaCreacion" DESC NULLS LAST
                LIMIT 1
            ) pso ON true

            WHERE {FILTRO_NOMINA_SQL};
        """)

        promedios_row = (
            db.execute(query_promedios)
            .mappings()
            .first()
        )

        promedio_paz_y_salvo_dias = float(
            promedios_row["promedio_paz_y_salvo_dias"] or 0
        )

        promedio_rrll_segundos = int(
            promedios_row["promedio_rrll_segundos"] or 0
        )

        promedio_nomina_segundos = int(
            promedios_row["promedio_nomina_segundos"] or 0
        )

        # Estos valores en días se conservan temporalmente por
        # compatibilidad con el frontend actual.
        promedio_rrll_dias = round(
            promedio_rrll_segundos / 86400,
            2
        )

        promedio_nomina_dias = round(
            promedio_nomina_segundos / 86400,
            2
        )

        return {
            "success": True,
            "message": (
                "Indicadores de nómina retiros consultados "
                "correctamente."
            ),
            "data": {
                "totales": {
                    "abiertos": abiertos,
                    "cerrados": cerrados,
                    "retirados": retirados,
                    "total": total,
                },

                "promedios": {
                    # Valores anteriores conservados para no romper
                    # inmediatamente el frontend actual.
                    "pazYSalvo": promedio_paz_y_salvo_dias,
                    "rrll": promedio_rrll_dias,
                    "nomina": promedio_nomina_dias,
                    "operaciones": promedio_paz_y_salvo_dias,

                    # Nuevos valores exactos que utilizará el frontend.
                    "pazYSalvoDias": promedio_paz_y_salvo_dias,
                    "rrllSegundos": promedio_rrll_segundos,
                    "nominaSegundos": promedio_nomina_segundos,
                },

                "distribucionEstados": [
                    {
                        "estado": "Abierto",
                        "cantidad": abiertos,
                    },
                    {
                        "estado": "Cerrado",
                        "cantidad": cerrados,
                    },
                    {
                        "estado": "Retirado",
                        "cantidad": retirados,
                    },
                ],

                "retirosPorMes": retiros_por_mes,
            },
        }

    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=(
                "Error al consultar indicadores de nómina retiros: "
                f"{e!s}"
            )
        )

@router.get("/reporte-excel")
def descargar_reporte_excel_nomina_retiros(db: Session = Depends(get_db)):
    try:
        rows = _consultar_retiros_nomina(db)

        def prioridad_excel(row):
            estado_caso = str(row.get("EstadoCasoRRLL") or "").upper()
            id_estado = int(row.get("IdEstadoProceso") or 0)

            if id_estado == 32 or estado_caso == "ENVIADO_NOMINA":
                return 1  # CERRADO

            if id_estado == 35:
                return 3  # RETIRADO

            return 2  # ABIERTO


        rows = sorted(
            rows,
            key=lambda row: (
                prioridad_excel(row),
                str(row.get("FechaRetiro") or ""),
                _nombre_completo(row),
            )
        )

        wb = Workbook()
        ws = wb.active
        ws.title = "Nomina Retiros"

        _configurar_hoja_detalle(ws, "Reporte Nómina Retiros", rows)

        output = BytesIO()
        wb.save(output)
        output.seek(0)

        nombre_archivo = f"Reporte_Nomina_Retiros_{datetime.now(COLOMBIA_TZ).strftime('%Y%m%d_%H%M%S')}.xlsx"

        headers = {
            "Content-Disposition": f'attachment; filename="{nombre_archivo}"'
        }

        return StreamingResponse(
            output,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers=headers,
        )

    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Error al generar reporte Excel de nómina retiros: {e!s}"
        )


@router.put("/{id_retiro_laboral}/finalizar")
def finalizar_retiro_nomina(
    id_retiro_laboral: int,
    payload: FinalizarRetiroNominaRequest,
    db: Session = Depends(get_db)
):
    try:
        query_estado_retirado = text("""
            SELECT "IdEstadoProceso"
            FROM public."EstadoProceso"
            WHERE "Nombre" ILIKE 'Retirado'
              AND "Estado" = B'1'
            LIMIT 1;
        """)

        estado_retirado = db.execute(query_estado_retirado).mappings().first()

        if not estado_retirado:
            raise HTTPException(
                status_code=400,
                detail="No existe el estado Retirado activo en EstadoProceso."
            )

        id_estado_retirado = estado_retirado["IdEstadoProceso"]

        query_retiro = text("""
            SELECT
                rl."IdRetiroLaboral",
                rl."IdRegistroPersonal",
                rl."IdVinculacionLaboral",
                rl."FechaRetiro",
                rl."EstadoCasoRRLL",
                rp."IdEstadoProceso"
            FROM public."RetiroLaboral" rl
            INNER JOIN public."RegistroPersonal" rp
                ON rp."IdRegistroPersonal" = rl."IdRegistroPersonal"
            WHERE rl."IdRetiroLaboral" = :id_retiro_laboral
            FOR UPDATE OF rl, rp;
        """)

        retiro = db.execute(
            query_retiro,
            {"id_retiro_laboral": id_retiro_laboral}
        ).mappings().first()

        if not retiro:
            raise HTTPException(status_code=404, detail="Retiro laboral no encontrado.")

        estado_caso = str(retiro["EstadoCasoRRLL"] or "").upper()
        if estado_caso == "CANCELADO":
            raise HTTPException(status_code=409, detail="El retiro cancelado es de solo consulta.")

        if estado_caso != "ENVIADO_NOMINA":
            raise HTTPException(
                status_code=400,
                detail="Solo se pueden finalizar retiros enviados a nómina."
            )

        query_documentos_obligatorios = text("""
            SELECT
                tdr."IdTipoDocumentoRetiro",
                tdr."Nombre" AS "NombreDocumento",
                CASE
                    WHEN EXISTS (
                        SELECT 1
                        FROM public."RetiroLaboralAdjunto" rla
                        WHERE rla."IdRetiroLaboral" = :id_retiro_laboral
                          AND rla."IdTipoDocumentoRetiro" = tdr."IdTipoDocumentoRetiro"
                          AND COALESCE(rla."Activo", true) = true
                          AND COALESCE(rla."Eliminado", false) = false
                          AND rla."RutaArchivo" IS NOT NULL
                    ) THEN true
                    ELSE false
                END AS "Adjuntado"
            FROM public."TipoDocumentoRetiro" tdr
            -- ÚNICOS DOCUMENTOS OBLIGATORIOS PARA FINALIZAR:
            -- 15 = Retiro ARL
            -- 16 = Liquidación de contrato
            WHERE tdr."IdTipoDocumentoRetiro" IN (15, 16)
            ORDER BY tdr."IdTipoDocumentoRetiro";
        """)

        documentos_estado = db.execute(
            query_documentos_obligatorios,
            {"id_retiro_laboral": id_retiro_laboral}
        ).mappings().all()

        documentos_faltantes = [
            doc["NombreDocumento"]
            for doc in documentos_estado
            if not bool(doc["Adjuntado"])
        ]

        if documentos_faltantes:
            raise HTTPException(
                status_code=400,
                detail={
                    "message": "No se puede finalizar el retiro. Faltan documentos obligatorios de nómina.",
                    "documentos_faltantes": documentos_faltantes,
                }
            )

        # Cierre del ciclo laboral EXACTO que originó este retiro.
        # Si es un retiro histórico sin IdVinculacionLaboral, se conserva
        # el comportamiento anterior: no se adivina ni se crea otro ciclo.
        id_vinculacion_laboral = retiro["IdVinculacionLaboral"]
        estado_vinculacion = None
        fecha_retiro_vinculacion = None

        if id_vinculacion_laboral is not None:
            fecha_retiro_laboral = retiro["FechaRetiro"]
            if fecha_retiro_laboral is None:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "El retiro está vinculado a un ciclo laboral, pero no tiene "
                        "FechaRetiro. Revise el retiro antes de finalizarlo."
                    ),
                )

            vinculacion = db.execute(
                text("""
                    SELECT
                        "IdVinculacionLaboral",
                        "IdRegistroPersonal",
                        "EstadoVinculacion",
                        "FechaRetiro"
                    FROM public."VinculacionLaboral"
                    WHERE "IdVinculacionLaboral" = :id_vinculacion_laboral
                    FOR UPDATE;
                """),
                {"id_vinculacion_laboral": id_vinculacion_laboral},
            ).mappings().first()

            if vinculacion is None or (
                int(vinculacion["IdRegistroPersonal"])
                != int(retiro["IdRegistroPersonal"])
            ):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "La vinculación asociada al retiro no existe o pertenece "
                        "a otro trabajador. No se modificó ningún ciclo laboral."
                    ),
                )

            estado_vinculacion = str(
                vinculacion["EstadoVinculacion"] or ""
            ).strip().upper()
            fecha_retiro_vinculacion = vinculacion["FechaRetiro"]

            if estado_vinculacion not in ("ACTIVO", "EN_PROCESO", "RETIRADO"):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "El ciclo laboral asociado tiene un estado inesperado. "
                        "Revíselo antes de finalizar el retiro."
                    ),
                )

            if (
                fecha_retiro_vinculacion is not None
                and fecha_retiro_vinculacion != fecha_retiro_laboral
            ):
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "La fecha de retiro del ciclo laboral es distinta de la "
                        "registrada en el retiro. Se requiere revisión manual."
                    ),
                )

            # Evitar retirar al trabajador si ya existe otro ciclo abierto
            # (por ejemplo, un reintegro posterior). Nunca cerrar ese otro ciclo.
            otro_ciclo_abierto = db.execute(
                text("""
                    SELECT "IdVinculacionLaboral"
                    FROM public."VinculacionLaboral"
                    WHERE "IdRegistroPersonal" = :id_registro_personal
                      AND "IdVinculacionLaboral" <> :id_vinculacion_laboral
                      AND "EstadoVinculacion" IN ('ACTIVO', 'EN_PROCESO')
                    LIMIT 1;
                """),
                {
                    "id_registro_personal": retiro["IdRegistroPersonal"],
                    "id_vinculacion_laboral": id_vinculacion_laboral,
                },
            ).mappings().first()

            if otro_ciclo_abierto is not None:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "El trabajador tiene otro ciclo laboral abierto. "
                        "Revise el reintegro antes de finalizar este retiro."
                    ),
                )

        if id_vinculacion_laboral is None:
            ciclo_abierto = db.execute(text("""
                SELECT "IdVinculacionLaboral"
                FROM public."VinculacionLaboral"
                WHERE "IdRegistroPersonal" = :persona
                  AND "EstadoVinculacion" IN ('ACTIVO', 'EN_PROCESO')
                LIMIT 1;
            """), {"persona": retiro["IdRegistroPersonal"]}).first()
            if ciclo_abierto is not None:
                raise HTTPException(status_code=409, detail=(
                    "El retiro no identifica el ciclo laboral abierto. Requiere revisión."
                ))

        query_update_retiro = text("""
            UPDATE public."RetiroLaboral"
            SET
                "EstadoCasoRRLL" = 'CERRADO',
                "Activo" = false,
                "FechaEnvioNomina" = NOW(),
                "FechaPagoLiquidacion" = :fecha_pago_liquidacion,
                "FechaActualizacion" = NOW(),
                "UsuarioActualizacion" = 'nomina'
            WHERE "IdRetiroLaboral" = :id_retiro_laboral;
        """)

        query_update_registro = text("""
            UPDATE public."RegistroPersonal"
            SET
                "IdEstadoProceso" = :id_estado_retirado,
                "FechaActualizacion" = NOW(),
                "UsuarioActualizacion" = 'nomina_contratacion'
            WHERE "IdRegistroPersonal" = :id_registro_personal;
        """)

        db.execute(
            query_update_retiro,
            {
                "id_retiro_laboral": id_retiro_laboral,
                "fecha_pago_liquidacion": payload.fecha_pago_liquidacion,
            }
        )

        db.execute(
            query_update_registro,
            {
                "id_estado_retirado": id_estado_retirado,
                "id_registro_personal": retiro["IdRegistroPersonal"],
            }
        )

        # La vinculación, el caso RRLL y el estado del trabajador se
        # confirman en la MISMA transacción. Se usa FechaRetiro del caso
        # (último día laborado), NO FechaPagoLiquidacion ni la fecha de hoy.
        # No se compara con hoy: QA puede usar fechas de prueba futuras.
        if id_vinculacion_laboral is not None and (
            estado_vinculacion != "RETIRADO"
            or fecha_retiro_vinculacion is None
        ):
            vinculacion_actualizada = db.execute(
                text("""
                    UPDATE public."VinculacionLaboral"
                    SET
                        "EstadoVinculacion" = 'RETIRADO',
                        "FechaRetiro" = :fecha_retiro,
                        "FechaActualizacion" = NOW(),
                        "UsuarioActualizacion" = 'nomina'
                    WHERE "IdVinculacionLaboral" = :id_vinculacion_laboral
                      AND "IdRegistroPersonal" = :id_registro_personal
                      AND "EstadoVinculacion" IN (
                          'ACTIVO', 'EN_PROCESO', 'RETIRADO'
                      )
                      AND (
                          "FechaRetiro" IS NULL
                          OR "FechaRetiro" = :fecha_retiro
                      )
                    RETURNING "IdVinculacionLaboral";
                """),
                {
                    "id_vinculacion_laboral": id_vinculacion_laboral,
                    "id_registro_personal": retiro["IdRegistroPersonal"],
                    "fecha_retiro": retiro["FechaRetiro"],
                },
            ).mappings().first()

            if vinculacion_actualizada is None:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "No se pudo cerrar de forma segura el ciclo laboral "
                        "asociado. La finalización del retiro fue revertida."
                    ),
                )

        # GS-10: cerrar la vigencia salarial en la misma transacción.
        # RegistroPersonal permanece bloqueado desde la consulta inicial.
        try:
            GestionSalarialRepo(db).cerrar_historial_por_retiro(
                retiro["IdRegistroPersonal"],
                id_vinculacion_laboral,
                retiro["FechaRetiro"],
                id_retiro_nomina=id_retiro_laboral,
            )
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        db.commit()

        # ------------------------------------------------------------
        # Sincronizar Dotación después de confirmar el retiro en BD.
        #
        # La actualización del trabajador a RETIRADO ya quedó confirmada
        # antes de intentar Google Sheet. Si la sincronización externa
        # falla, el retiro NO se revierte y este endpoint conserva su
        # respuesta exitosa para no inducir a repetir la finalización.
        # ------------------------------------------------------------
        try:
            hoy = datetime.now(COLOMBIA_TZ).date()
            hace_800_dias = hoy - timedelta(days=800)
            fecha_fin_reporte = hoy + timedelta(days=90)

            rows_dotacion = consultar_datos_reporte_synergy(
                db,
                hace_800_dias.strftime("%Y-%m-%d"),
                fecha_fin_reporte.strftime("%Y-%m-%d"),
            )

            filas_dotacion = normalizar_filas_reporte(rows_dotacion)
            filas_base_dotacion = (
                filas_dotacion
                if filas_dotacion
                else [{"sin_datos": "No hay registros"}]
            )

            filas_maestro_dotacion = preparar_filas_maestro_dotacion(
                filas_base_dotacion,
                db,
            )

            sincronizar_registro_contratacion_dotacion(
                filas_maestro_dotacion
            )

        except Exception as error_sincronizacion_dotacion:
            print(
                "ADVERTENCIA DOTACION - El retiro quedó confirmado en BD, "
                "pero no fue posible sincronizar Google Sheet: "
                f"{error_sincronizacion_dotacion}"
            )

        return {
            "success": True,
            "message": "Retiro finalizado correctamente por nómina.",
            "data": {
                "IdRetiroLaboral": id_retiro_laboral,
                "IdRegistroPersonal": retiro["IdRegistroPersonal"],
                "IdEstadoProceso": id_estado_retirado,
                "EstadoProceso": "Retirado",
                "FechaPagoLiquidacion": payload.fecha_pago_liquidacion.isoformat(),
            },
        }

    except HTTPException:
        db.rollback()
        raise

    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail=f"Error al finalizar retiro desde nómina: {e!s}"
        )

@router.put("/{id_retiro_laboral}/devolver")
def devolver_retiro_rrll(
    id_retiro_laboral: int,
    payload: DevolverRetiroNominaRequest,
    db: Session = Depends(get_db),
):
    try:
        motivo_devolucion = (payload.motivo_devolucion or "").strip()

        if not motivo_devolucion:
            raise HTTPException(
                status_code=400,
                detail="Debe registrar el motivo de devolución antes de enviar el retiro a RRLL.",
            )

        query_retiro = text("""
            SELECT
                rl."IdRetiroLaboral",
                rl."IdRegistroPersonal",
                rl."EstadoCasoRRLL",
                rp."IdEstadoProceso"
            FROM public."RetiroLaboral" rl
            INNER JOIN public."RegistroPersonal" rp
                ON rp."IdRegistroPersonal" = rl."IdRegistroPersonal"
            WHERE rl."IdRetiroLaboral" = :id_retiro_laboral
            FOR UPDATE OF rl, rp;
        """)

        retiro = db.execute(
            query_retiro,
            {"id_retiro_laboral": id_retiro_laboral},
        ).mappings().first()

        if not retiro:
            raise HTTPException(
                status_code=404,
                detail="Retiro laboral no encontrado.",
            )

        estado_caso = str(retiro["EstadoCasoRRLL"] or "").strip().upper()
        if estado_caso == "CANCELADO":
            raise HTTPException(status_code=409, detail="El retiro cancelado es de solo consulta.")

        if estado_caso != "ENVIADO_NOMINA":
            raise HTTPException(
                status_code=400,
                detail="Solo se pueden devolver retiros enviados a nómina.",
            )

        query_estado_devolucion = text("""
            SELECT
                "IdEstadoProceso",
                "Nombre"
            FROM public."EstadoProceso"
            WHERE "IdEstadoProceso" = 33
            LIMIT 1;
        """)

        estado_devolucion = (
            db.execute(query_estado_devolucion)
            .mappings()
            .first()
        )

        if not estado_devolucion:
            raise HTTPException(
                status_code=400,
                detail="No existe el estado Devolución con IdEstadoProceso 33.",
            )

        query_update_retiro = text("""
            UPDATE public."RetiroLaboral"
            SET
                "EstadoCasoRRLL" = 'DEVUELTO_NOMINA',
                "Activo" = true,
                "ObservacionNomina" = :motivo_devolucion,
                "UsuarioObservacionNomina" = 'nomina',
                "FechaObservacionNomina" = NOW(),
                "FechaActualizacion" = NOW(),
                "UsuarioActualizacion" = 'nomina'
            WHERE "IdRetiroLaboral" = :id_retiro_laboral
            RETURNING
                "IdRetiroLaboral",
                "IdRegistroPersonal",
                "EstadoCasoRRLL",
                "ObservacionNomina",
                "FechaObservacionNomina";
        """)

        retiro_actualizado = db.execute(
            query_update_retiro,
            {
                "id_retiro_laboral": id_retiro_laboral,
                "motivo_devolucion": motivo_devolucion,
            },
        ).mappings().first()

        query_update_registro = text("""
            UPDATE public."RegistroPersonal"
            SET
                "IdEstadoProceso" = :id_estado_devolucion,
                "FechaActualizacion" = NOW(),
                "UsuarioActualizacion" = 'nomina'
            WHERE "IdRegistroPersonal" = :id_registro_personal;
        """)

        db.execute(
            query_update_registro,
            {
                "id_estado_devolucion": estado_devolucion["IdEstadoProceso"],
                "id_registro_personal": retiro["IdRegistroPersonal"],
            },
        )

        db.commit()

        return {
            "success": True,
            "message": "Retiro devuelto correctamente a Relaciones Laborales.",
            "data": {
                "IdRetiroLaboral": retiro_actualizado["IdRetiroLaboral"],
                "IdRegistroPersonal": retiro_actualizado["IdRegistroPersonal"],
                "IdEstadoProceso": estado_devolucion["IdEstadoProceso"],
                "EstadoProceso": estado_devolucion["Nombre"] or "Devolución",
                "EstadoCasoRRLL": retiro_actualizado["EstadoCasoRRLL"],
                "MotivoDevolucion": retiro_actualizado["ObservacionNomina"],
                "FechaDevolucion": retiro_actualizado["FechaObservacionNomina"],
            },
        }

    except HTTPException:
        db.rollback()
        raise

    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail=f"Error al devolver retiro a RRLL: {e!s}",
        )



# ============================================================
# ABIERTOS OPERACIONES - SOLO CONSULTA
# NO INSERTA
# NO ACTUALIZA
# NO ELIMINA
# ============================================================
@router.get("/abiertos-operaciones")
def listar_retiros_abiertos_operaciones(db: Session = Depends(get_db)):
    """
    Consulta exclusivamente retiros que todavía se encuentran en gestión
    de Operaciones.

    Se mantiene separado del listado general de Nómina para no incluir
    PENDIENTE_OPERACIONES en indicadores, reporte Excel ni flujo editable.
    """
    try:
        query = text("""
            SELECT
                rl."IdRetiroLaboral",
                rl."IdRegistroPersonal",
                rp."NumeroIdentificacion",
                rp."Nombres",
                rp."Apellidos",
                COALESCE(c."Nombre", 'SIN CLIENTE') AS "NombreCliente",
            rl."IdVinculacionLaboral",
            ec."Codigo" AS "EmpresaCodigo",
            ec."Nombre" AS "EmpresaNombre",
                rl."FechaProceso",
                rl."FechaRetiro",
                rl."FechaCreacion",
                rl."EstadoCasoRRLL",
                rp."IdEstadoProceso",
                ep."Nombre" AS "EstadoProceso",
                mr."Nombre" AS "MotivoRetiro",
                ps."IdPazYSalvo",
                psd."IdPazYSalvoDetalle",
                psd."EstadoPazYSalvo",
                false AS "PuedeGestionarNomina"
            FROM public."RetiroLaboral" rl
            INNER JOIN public."RegistroPersonal" rp
                ON rp."IdRegistroPersonal" = rl."IdRegistroPersonal"
        LEFT JOIN public."VinculacionLaboral" vl_empresa
            ON vl_empresa."IdVinculacionLaboral" = rl."IdVinculacionLaboral"
        LEFT JOIN public."EmpresaContratante" ec
            ON ec."IdEmpresaContratante" = vl_empresa."IdEmpresaContratante"
            LEFT JOIN public."Cliente" c
                ON c."IdCliente" = rl."IdCliente"
            LEFT JOIN public."EstadoProceso" ep
                ON ep."IdEstadoProceso" = rp."IdEstadoProceso"
            LEFT JOIN public."MotivoRetiro" mr
                ON mr."IdMotivoRetiro" = rl."IdMotivoRetiro"
            LEFT JOIN LATERAL (
                SELECT pso."IdPazYSalvo"
                FROM public."PazYSalvoOperaciones" pso
                WHERE pso."IdRetiroLaboral" = rl."IdRetiroLaboral"
                ORDER BY
                    pso."FechaCreacion" DESC NULLS LAST,
                    pso."IdPazYSalvo" DESC
                LIMIT 1
            ) ps ON true
            LEFT JOIN LATERAL (
                SELECT
                    psod."IdPazYSalvoDetalle",
                    psod."EstadoPazYSalvo"
                FROM public."PazYSalvoOperacionesDetalle" psod
                WHERE psod."IdPazYSalvo" = ps."IdPazYSalvo"
                ORDER BY
                    psod."FechaActualizacion" DESC NULLS LAST,
                    psod."IdPazYSalvoDetalle" DESC
                LIMIT 1
            ) psd ON true
            WHERE UPPER(TRIM(COALESCE(rl."EstadoCasoRRLL", '')))
                    = 'PENDIENTE_OPERACIONES'
              AND COALESCE(rl."Activo", true) = true
              AND rl."FechaEnvioOperaciones" IS NULL
            ORDER BY rl."FechaCreacion" DESC;
        """)

        rows = db.execute(query).mappings().all()

        return {
            "success": True,
            "message": "Retiros abiertos en Operaciones consultados correctamente.",
            "data": [dict(row) for row in rows],
        }

    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Error al consultar retiros abiertos en Operaciones: {e!s}",
        )


@router.get("/{id_retiro_laboral}/adjuntos")
def listar_adjuntos_nomina_retiro(
    id_retiro_laboral: int,
    db: Session = Depends(get_db)
):
    try:
        query = text("""
            WITH ultimo_adjunto AS (
                SELECT DISTINCT ON (rla."IdTipoDocumentoRetiro")
                    rla."IdRetiroLaboralAdjunto",
                    rla."IdRetiroLaboral",
                    rla."IdTipoDocumentoRetiro",
                    rla."NombreArchivo",
                    rla."NombreArchivoOriginal",
                    rla."RutaArchivo",
                    rla."ExtensionArchivo",
                    rla."PesoArchivo",
                    rla."OrigenArchivo",
                    rla."FechaCreacion",
                    rla."CreadoPor"
                FROM public."RetiroLaboralAdjunto" rla
                WHERE rla."IdRetiroLaboral" = :id_retiro_laboral
                  AND COALESCE(rla."Activo", true) = true
                  AND COALESCE(rla."Eliminado", false) = false
                ORDER BY
                    rla."IdTipoDocumentoRetiro",
                    rla."FechaCreacion" DESC,
                    rla."IdRetiroLaboralAdjunto" DESC
            )
            SELECT
                tdr."IdTipoDocumentoRetiro",
                tdr."Nombre" AS "NombreDocumento",
                ua."IdRetiroLaboralAdjunto",
                ua."IdRetiroLaboral",
                ua."NombreArchivo",
                ua."NombreArchivoOriginal",
                ua."RutaArchivo",
                ua."ExtensionArchivo",
                ua."PesoArchivo",
                ua."OrigenArchivo",
                ua."FechaCreacion",
                ua."CreadoPor",
                CASE
                    WHEN ua."IdRetiroLaboralAdjunto" IS NOT NULL THEN true
                    ELSE false
                END AS "Adjuntado"
            FROM public."TipoDocumentoRetiro" tdr
            LEFT JOIN ultimo_adjunto ua
                ON ua."IdTipoDocumentoRetiro" = tdr."IdTipoDocumentoRetiro"
            WHERE
                tdr."IdTipoDocumentoRetiro" IN (1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16)
                OR UPPER(TRIM(tdr."Nombre")) IN (
                    'SOPORTE NÓMINA',
                    'SOPORTE NOMINA',
                    'AUTORIZACIÓN DE DESCUENTO',
                    'AUTORIZACION DE DESCUENTO'
                )
            ORDER BY
                CASE
                    WHEN tdr."IdTipoDocumentoRetiro" BETWEEN 1 AND 16
                        THEN tdr."IdTipoDocumentoRetiro"
                    WHEN UPPER(TRIM(tdr."Nombre")) IN ('SOPORTE NÓMINA', 'SOPORTE NOMINA')
                        THEN 17
                    WHEN UPPER(TRIM(tdr."Nombre")) IN (
                        'AUTORIZACIÓN DE DESCUENTO',
                        'AUTORIZACION DE DESCUENTO'
                    )
                        THEN 18
                    ELSE 99
                END,
                tdr."IdTipoDocumentoRetiro";
        """)

        rows = db.execute(
            query,
            {"id_retiro_laboral": id_retiro_laboral}
        ).mappings().all()

        return {
            "success": True,
            "message": "Adjuntos del retiro consultados correctamente.",
            "data": [dict(row) for row in rows],
        }

    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Error consultando adjuntos del retiro: {e!s}"
        )

@router.post("/{id_retiro_laboral}/adjuntos")
async def subir_adjunto_nomina_retiro(
    id_retiro_laboral: int,
    IdTipoDocumentoRetiro: int = Form(...),
    file: UploadFile = File(...),
    db: Session = Depends(get_db)
):
    try:
        query_tipo_documento = text("""
            SELECT
                "IdTipoDocumentoRetiro",
                "Nombre"
            FROM public."TipoDocumentoRetiro"
            WHERE "IdTipoDocumentoRetiro" = :id_tipo_documento_retiro
            LIMIT 1;
        """)

        tipo_documento = db.execute(
            query_tipo_documento,
            {"id_tipo_documento_retiro": IdTipoDocumentoRetiro}
        ).mappings().first()

        if not tipo_documento:
            raise HTTPException(
                status_code=404,
                detail="El tipo de documento de retiro no existe."
            )

        nombre_tipo_documento = str(tipo_documento["Nombre"] or "").strip()
        nombre_normalizado = (
            nombre_tipo_documento
            .upper()
            .replace("Á", "A")
            .replace("É", "E")
            .replace("Í", "I")
            .replace("Ó", "O")
            .replace("Ú", "U")
        )

        documentos_permitidos = {
            "RETIRO ARL",
            "LIQUIDACION DE CONTRATO",
            "SOPORTE NOMINA",
            "AUTORIZACION DE DESCUENTO",
        }

        if nombre_normalizado not in documentos_permitidos:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Nómina solo puede adjuntar Retiro ARL, Liquidación de contrato, "
                    "Soporte Nómina o Autorización de descuento."
                )
            )

        query_retiro = text("""
            SELECT
                rl."IdRetiroLaboral",
                rl."IdRegistroPersonal",
                rl."EstadoCasoRRLL",
                rp."IdEstadoProceso"
            FROM public."RetiroLaboral" rl
            INNER JOIN public."RegistroPersonal" rp
                ON rp."IdRegistroPersonal" = rl."IdRegistroPersonal"
            WHERE rl."IdRetiroLaboral" = :id_retiro_laboral
            FOR UPDATE OF rl, rp;
        """)

        retiro = db.execute(
            query_retiro,
            {"id_retiro_laboral": id_retiro_laboral}
        ).mappings().first()

        if not retiro:
            raise HTTPException(status_code=404, detail="Retiro laboral no encontrado.")

        estado_caso = str(retiro["EstadoCasoRRLL"] or "").upper()
        if estado_caso == "CANCELADO":
            raise HTTPException(status_code=409, detail="El retiro cancelado es de solo consulta.")

        if estado_caso not in ("ENVIADO_NOMINA", "CERRADO"):
            raise HTTPException(
                status_code=400,
                detail="Solo se pueden adjuntar documentos de nómina a retiros enviados a nómina o retirados."
            )

        contenido = await file.read()

        if not contenido:
            raise HTTPException(status_code=400, detail="El archivo está vacío.")

        extension = os.path.splitext(file.filename or "")[1].lower() or ".pdf"
        fecha_nombre = datetime.now(COLOMBIA_TZ).strftime("%Y%m%d_%H%M%S")

        nombre_archivo = (
            f"retiro_{id_retiro_laboral}_tipo_{IdTipoDocumentoRetiro}_{fecha_nombre}{extension}"
        )

        carpeta_destino = os.path.join(
            "storage",
            "rrll",
            "retiros",
            str(id_retiro_laboral)
        )

        os.makedirs(carpeta_destino, exist_ok=True)

        ruta_archivo = os.path.join(carpeta_destino, nombre_archivo)

        with open(ruta_archivo, "wb") as f:
            f.write(contenido)

        ruta_bd = ruta_archivo.replace("\\", "/")

        query_insert = text("""
            INSERT INTO public."RetiroLaboralAdjunto"
            (
                "IdRetiroLaboral",
                "IdTipoDocumentoRetiro",
                "NombreArchivo",
                "RutaArchivo",
                "ExtensionArchivo",
                "PesoArchivo",
                "Observacion",
                "Activo",
                "FechaCreacion",
                "FechaActualizacion",
                "CreadoPor",
                "UsuarioActualizacion",
                "OrigenArchivo",
                "MimeType",
                "NombreArchivoOriginal",
                "Eliminado"
            )
            VALUES
            (
                :id_retiro_laboral,
                :id_tipo_documento_retiro,
                :nombre_archivo,
                :ruta_archivo,
                :extension_archivo,
                :peso_archivo,
                :observacion,
                true,
                NOW(),
                NOW(),
                'nomina',
                'nomina',
                'NOMINA',
                :mime_type,
                :nombre_archivo_original,
                false
            )
            RETURNING "IdRetiroLaboralAdjunto";
        """)

        nuevo = db.execute(query_insert, {
            "id_retiro_laboral": id_retiro_laboral,
            "id_tipo_documento_retiro": IdTipoDocumentoRetiro,
            "nombre_archivo": nombre_archivo,
            "ruta_archivo": ruta_bd,
            "extension_archivo": extension,
            "peso_archivo": len(contenido),
            "observacion": "Carga desde módulo Nómina Retiros",
            "mime_type": file.content_type or "application/pdf",
            "nombre_archivo_original": file.filename or nombre_archivo,
        }).mappings().first()

        db.commit()

        return {
            "success": True,
            "message": "Documento de nómina adjuntado correctamente.",
            "data": {
                "IdRetiroLaboralAdjunto": nuevo["IdRetiroLaboralAdjunto"],
                "IdRetiroLaboral": id_retiro_laboral,
                "IdTipoDocumentoRetiro": IdTipoDocumentoRetiro,
                "NombreDocumento": nombre_tipo_documento,
                "NombreArchivo": nombre_archivo,
            },
        }

    except HTTPException:
        db.rollback()
        raise

    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail=f"Error al adjuntar documento de nómina: {e!s}"
        )
