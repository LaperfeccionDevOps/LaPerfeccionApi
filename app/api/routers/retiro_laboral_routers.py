# ruff: noqa: B008, BLE001, RUF010, UP045

from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from domain.schemas.retiro_laboral import (
    RetiroLaboralCreate,
    RetiroLaboralDetalleUpdate,
    RetiroLaboralEstadoUpdate,
)
from infrastructure.db.deps import get_db
from infrastructure.security.role_guard import require_roles_ids
from services.rrll_documentos_service import (
    generar_y_registrar_carta_finalizacion,
    generar_y_registrar_paquete_retiro,
    generar_y_registrar_primer_llamado,
    generar_y_registrar_segundo_llamado,
)


router = APIRouter(prefix="/api/retiros-laborales", tags=["Retiros Laborales"])

def _bloquear_retiro_editable(db: Session, id_retiro_laboral: int):
    """Serializa la gestión con la cancelación y protege el histórico."""
    fila = db.execute(text("""
        SELECT "EstadoCasoRRLL" FROM public."RetiroLaboral"
        WHERE "IdRetiroLaboral" = :id FOR UPDATE
    """), {"id": id_retiro_laboral}).mappings().first()
    if fila is None:
        raise HTTPException(status_code=404, detail="Retiro laboral no encontrado.")
    if (fila["EstadoCasoRRLL"] or "").strip().upper() == "CANCELADO":
        raise HTTPException(status_code=409, detail="El retiro está cancelado. Solo se permite consulta.")



@router.get("/motivos")
def listar_motivos_retiro(db: Session = Depends(get_db)):
    try:
        query = text("""
            SELECT
                "IdMotivoRetiro",
                "Nombre",
                "Descripcion",
                "Activo",
                "FechaCreacion",
                "FechaActualizacion",
                "CreadoPor",
                "UsuarioActualizacion"
            FROM public."MotivoRetiro"
            WHERE "Activo" = true
            ORDER BY "IdMotivoRetiro";
        """)

        result = db.execute(query)
        motivos = result.mappings().all()

        return {
            "success": True,
            "message": "Motivos de retiro consultados correctamente.",
            "data": [dict(row) for row in motivos]
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al consultar motivos de retiro: {str(e)}")


@router.get("/motivos/{id_motivo_retiro}/documentos")
def listar_documentos_por_motivo(id_motivo_retiro: int, db: Session = Depends(get_db)):
    try:
        query = text("""
            SELECT
                mrd."IdMotivoRetiroDocumento",
                mrd."IdMotivoRetiro",
                tdr."IdTipoDocumentoRetiro",
                tdr."Nombre",
                tdr."Descripcion",
                mrd."EsObligatorio",
                mrd."Orden",
                mrd."Activo"
            FROM public."MotivoRetiroDocumento" mrd
            INNER JOIN public."TipoDocumentoRetiro" tdr
                ON mrd."IdTipoDocumentoRetiro" = tdr."IdTipoDocumentoRetiro"
            WHERE mrd."IdMotivoRetiro" = :id_motivo_retiro
              AND mrd."Activo" = true
              AND tdr."Activo" = true
            ORDER BY mrd."Orden";
        """)

        result = db.execute(query, {"id_motivo_retiro": id_motivo_retiro})
        documentos = result.mappings().all()

        return {
            "success": True,
            "message": "Documentos del motivo consultados correctamente.",
            "data": [dict(row) for row in documentos]
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al consultar documentos del motivo: {str(e)}")


@router.post("")
def crear_retiro_laboral(payload: RetiroLaboralCreate, db: Session = Depends(get_db)):
    try:
        query = text("""
            INSERT INTO public."RetiroLaboral" (
                "IdRegistroPersonal",
                "IdCliente",
                "IdMotivoRetiro",
                "IdEstadoProceso",
                "FechaProceso",
                "FechaRetiro",
                "FechaCierre",
                "FechaEnvioNomina",
                "ObservacionGeneral",
                "Activo",
                "FechaCreacion",
                "UsuarioActualizacion"
            )
            VALUES (
                :IdRegistroPersonal,
                :IdCliente,
                :IdMotivoRetiro,
                :IdEstadoProceso,
                :FechaProceso,
                :FechaRetiro,
                :FechaCierre,
                :FechaEnvioNomina,
                :ObservacionGeneral,
                true,
                CURRENT_TIMESTAMP,
                :UsuarioActualizacion
            )
            RETURNING "IdRetiroLaboral";
        """)

        result = db.execute(query, {
            "IdRegistroPersonal": payload.IdRegistroPersonal,
            "IdCliente": payload.IdCliente,
            "IdMotivoRetiro": payload.IdMotivoRetiro,
            "IdEstadoProceso": payload.IdEstadoProceso,
            "FechaProceso": payload.FechaProceso,
            "FechaRetiro": payload.FechaRetiro,
            "FechaCierre": payload.FechaCierre,
            "FechaEnvioNomina": payload.FechaEnvioNomina,
            "ObservacionGeneral": payload.ObservacionGeneral,
            "UsuarioActualizacion": payload.UsuarioActualizacion
        })

        nuevo_id = result.scalar()
        db.commit()

        return {
            "success": True,
            "message": "Retiro laboral creado correctamente.",
            "data": {
                "IdRetiroLaboral": nuevo_id
            }
        }

    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Error al crear retiro laboral: {str(e)}")





@router.get("/dashboard-indicadores")
def dashboard_indicadores_rrll(
    anio: Optional[int] = Query(None, ge=2000, le=2100),
    mes: Optional[int] = Query(None, ge=1, le=12),
    id_cliente: Optional[int] = Query(None, ge=1),
    tipo_periodo: str = Query("gestion"),
    anio_grafica: Optional[int] = Query(None, ge=2026, le=2100),
    db: Session = Depends(get_db)
):
    """
    Indicadores RRLL de retiros.

    tipo_periodo:
    - gestion: mide la actividad de RRLL. Para abiertos usa FechaProceso/FechaCreacion
      y para ENVIADO_NOMINA/CERRADO usa FechaCierre.
    - retiro: mide por FechaRetiro, que corresponde al último día laborado.

    Reglas:
    - No se excluyen registros por Activo=false.
    - ABIERTO, DEVUELTO_NOMINA, ENVIADO_NOMINA y CERRADO se muestran separados.
    - FechaCierre representa el momento en que RRLL termina su gestión y entrega
      el proceso a Nómina.
    - Los porcentajes se calculan sobre el total real del filtro.
    """
    try:
        tipo_periodo = (tipo_periodo or "gestion").strip().lower()

        if tipo_periodo not in ("gestion", "retiro"):
            raise HTTPException(
                status_code=400,
                detail="tipo_periodo debe ser 'gestion' o 'retiro'."
            )

        anio_actual = int(
            db.execute(
                text("SELECT EXTRACT(YEAR FROM CURRENT_DATE)::int;")
            ).scalar()
        )
        anio_consulta = anio or anio_actual

        if tipo_periodo == "retiro":
            fecha_referencia = 'rl."FechaRetiro"'
        else:
            fecha_referencia = """
                CASE
                    WHEN UPPER(TRIM(COALESCE(rl."EstadoCasoRRLL", ''))) =
                         'DEVUELTO_NOMINA'
                        THEN COALESCE(
                            rl."FechaObservacionNomina",
                            rl."FechaActualizacion",
                            rl."FechaCreacion"
                        )
                    WHEN UPPER(TRIM(COALESCE(rl."EstadoCasoRRLL", ''))) IN
                         ('ENVIADO_NOMINA', 'CERRADO')
                        THEN COALESCE(
                            rl."FechaCierre",
                            rl."FechaActualizacion",
                            rl."FechaCreacion"
                        )
                    ELSE COALESCE(
                        rl."FechaProceso",
                        rl."FechaCreacion",
                        rl."FechaActualizacion"
                    )
                END
            """

        anio_grafica_consulta = anio_grafica or anio_actual

        params = {
            "anio": anio_consulta,
            "anio_grafica": anio_grafica_consulta,
            "mes": mes,
            "id_cliente": id_cliente,
        }

        filtro_periodo = f"""
            EXTRACT(YEAR FROM ({fecha_referencia})) = :anio
            AND (
                :mes IS NULL
                OR EXTRACT(MONTH FROM ({fecha_referencia})) = :mes
            )
            AND (:id_cliente IS NULL OR rl."IdCliente" = :id_cliente)
        """

        cte_base = f"""
            WITH base AS (
                SELECT
                    rl."IdRetiroLaboral",
                    rl."IdRegistroPersonal",
                    rl."IdCliente",
                    COALESCE(
                        NULLIF(TRIM(c."Nombre"), ''),
                        'SIN SEDE REGISTRADA'
                    ) AS sede,
                    COALESCE(
                        NULLIF(TRIM(mr."Nombre"), ''),
                        'SIN MOTIVO'
                    ) AS motivo,
                    COALESCE(
                        NULLIF(TRIM(tr."Nombre"), ''),
                        'SIN TIPIFICACIÓN'
                    ) AS tipificacion,
                    UPPER(
                        TRIM(
                            COALESCE(rl."EstadoCasoRRLL", 'SIN ESTADO')
                        )
                    ) AS estado,
                    COALESCE(rl."Activo", true) AS activo,
                    rl."FechaProceso",
                    rl."FechaRetiro",
                    rl."FechaCierre",
                    rl."FechaObservacionNomina",
                    rl."ObservacionNomina",
                    rl."FechaCreacion",
                    rl."FechaActualizacion",
                    ({fecha_referencia}) AS fecha_referencia,
                    rp."Nombres",
                    rp."Apellidos",
                    rp."NumeroIdentificacion",
                    CASE
                        /*
                         * Regla actual del negocio:
                         * - IdTipificacionRetiro = 1 corresponde a ABANDONO.
                         * - IdMotivoRetiro = 2 corresponde al motivo catalogado como
                         *   TERMINACIÓN DE CONTRATO CON JUSTA CAUSA/ABANDONO DE CARGO.
                         *
                         * Estos procesos no requieren entrevista de retiro y se muestran
                         * en la tarjeta "No aplica por abandono de cargo".
                         */
                        WHEN rl."IdTipificacionRetiro" = 1
                             OR rl."IdMotivoRetiro" = 2
                            THEN true
                        ELSE false
                    END AS es_abandono,

                    CASE
                        WHEN rl."IdTipificacionRetiro" = 1
                             OR rl."IdMotivoRetiro" = 2
                            THEN false
                        ELSE EXISTS (
                            SELECT 1
                            FROM public."EntrevistaRetiro" er
                            WHERE er."IdRetiroLaboral"
                                  = rl."IdRetiroLaboral"
                        )
                    END AS entrevista_realizada
                FROM public."RetiroLaboral" rl
                LEFT JOIN public."RegistroPersonal" rp
                    ON rp."IdRegistroPersonal" = rl."IdRegistroPersonal"
                LEFT JOIN public."Cliente" c
                    ON c."IdCliente" = rl."IdCliente"
                LEFT JOIN public."MotivoRetiro" mr
                    ON mr."IdMotivoRetiro" = rl."IdMotivoRetiro"
                LEFT JOIN public."TipificacionRetiro" tr
                    ON tr."IdTipificacionRetiro" = rl."IdTipificacionRetiro"
                WHERE {filtro_periodo}
                  AND rl."EstadoCasoRRLL" <> 'CANCELADO'
            )
        """

        def primera_fila(sql):
            fila = db.execute(text(sql), params).mappings().first()
            return dict(fila) if fila else {}

        def lista_filas(sql):
            return [
                dict(fila)
                for fila in db.execute(text(sql), params).mappings().all()
            ]

        query_totales = cte_base + """
            SELECT
                COUNT(*)::int AS total_retiros,

                COUNT(*) FILTER (
                    WHERE estado IN ('ABIERTO', 'DEVUELTO_NOMINA')
                )::int AS en_gestion_rrll,

                COUNT(*) FILTER (
                    WHERE estado IN ('ENVIADO_NOMINA', 'CERRADO')
                )::int AS enviados_nomina,

                COUNT(*) FILTER (
                    WHERE estado = 'CERRADO'
                )::int AS cerrados,

                COUNT(*) FILTER (
                    WHERE estado = 'ABIERTO' AND activo = false
                )::int AS abiertos_inactivos,

                COUNT(*) FILTER (
                    WHERE es_abandono
                )::int AS entrevistas_no_aplican_abandono,

                COUNT(*) FILTER (
                    WHERE NOT es_abandono
                )::int AS procesos_requieren_entrevista,

                COUNT(*) FILTER (
                    WHERE NOT es_abandono
                      AND entrevista_realizada
                )::int AS entrevistas_realizadas,

                COUNT(*) FILTER (
                    WHERE NOT es_abandono
                      AND NOT entrevista_realizada
                )::int AS entrevistas_pendientes,

                ROUND(
                    COUNT(*) FILTER (
                        WHERE NOT es_abandono
                          AND entrevista_realizada
                    ) * 100.0
                    /
                    NULLIF(
                        COUNT(*) FILTER (
                            WHERE NOT es_abandono
                        ),
                        0
                    ),
                    2
                ) AS porcentaje_entrevistas

            FROM base;
        """

        query_estados = cte_base + """
            SELECT
                estado,
                COUNT(*)::int AS cantidad,
                ROUND(
                    COUNT(*) * 100.0 /
                    NULLIF(SUM(COUNT(*)) OVER (), 0),
                    2
                ) AS porcentaje
            FROM base
            GROUP BY estado
            ORDER BY cantidad DESC, estado;
        """

        query_sedes = cte_base + """
            SELECT
                "IdCliente" AS id_cliente,
                sede,
                COUNT(*)::int AS cantidad,
                ROUND(
                    COUNT(*) * 100.0 /
                    NULLIF(SUM(COUNT(*)) OVER (), 0),
                    2
                ) AS porcentaje
            FROM base
            GROUP BY "IdCliente", sede
            ORDER BY cantidad DESC, sede;
        """

        query_motivos = cte_base + """
            SELECT
                motivo,
                COUNT(*)::int AS cantidad,
                ROUND(
                    COUNT(*) * 100.0 /
                    NULLIF(SUM(COUNT(*)) OVER (), 0),
                    2
                ) AS porcentaje
            FROM base
            GROUP BY motivo
            ORDER BY cantidad DESC, motivo;
        """

        query_tipificaciones = cte_base + """
            SELECT
                tipificacion,
                COUNT(*)::int AS cantidad,
                ROUND(
                    COUNT(*) * 100.0 /
                    NULLIF(SUM(COUNT(*)) OVER (), 0),
                    2
                ) AS porcentaje
            FROM base
            GROUP BY tipificacion
            ORDER BY cantidad DESC, tipificacion;
        """

        query_motivos_sede = cte_base + """
            SELECT
                "IdCliente" AS id_cliente,
                sede,
                motivo,
                COUNT(*)::int AS cantidad,
                ROUND(
                    COUNT(*) * 100.0 /
                    NULLIF(
                        SUM(COUNT(*)) OVER (
                            PARTITION BY "IdCliente", sede
                        ),
                        0
                    ),
                    2
                ) AS porcentaje_dentro_sede,
                ROUND(
                    COUNT(*) * 100.0 /
                    NULLIF(SUM(COUNT(*)) OVER (), 0),
                    2
                ) AS porcentaje_total
            FROM base
            GROUP BY "IdCliente", sede, motivo
            ORDER BY cantidad DESC, sede, motivo;
        """

        query_tipificaciones_sede = cte_base + """
            SELECT
                "IdCliente" AS id_cliente,
                sede,
                tipificacion,
                COUNT(*)::int AS cantidad,
                ROUND(
                    COUNT(*) * 100.0 /
                    NULLIF(
                        SUM(COUNT(*)) OVER (
                            PARTITION BY "IdCliente", sede
                        ),
                        0
                    ),
                    2
                ) AS porcentaje_dentro_sede,
                ROUND(
                    COUNT(*) * 100.0 /
                    NULLIF(SUM(COUNT(*)) OVER (), 0),
                    2
                ) AS porcentaje_total
            FROM base
            GROUP BY "IdCliente", sede, tipificacion
            ORDER BY cantidad DESC, sede, tipificacion;
        """

        query_entrevistas = cte_base + """
            SELECT
                estado,
                cantidad,
                ROUND(
                    cantidad * 100.0 /
                    NULLIF(SUM(cantidad) OVER (), 0),
                    2
                ) AS porcentaje
            FROM (
                SELECT
                    CASE
                        WHEN entrevista_realizada
                            THEN 'REALIZADA'
                        ELSE 'PENDIENTE'
                    END AS estado,
                    COUNT(*)::int AS cantidad
                FROM base
                WHERE NOT es_abandono
                GROUP BY
                    CASE
                        WHEN entrevista_realizada
                            THEN 'REALIZADA'
                        ELSE 'PENDIENTE'
                    END
            ) resumen
            ORDER BY cantidad DESC, estado;
        """

        query_tiempo_rrll = cte_base + """
            SELECT
                ROUND(
                    AVG(
                        EXTRACT(
                            EPOCH FROM ("FechaCierre" - "FechaRetiro")
                        ) / 86400.0
                    ) FILTER (
                        WHERE "FechaRetiro" IS NOT NULL
                          AND "FechaCierre" IS NOT NULL
                          AND "FechaCierre" >= "FechaRetiro"
                          AND estado IN ('ENVIADO_NOMINA', 'CERRADO')
                    )::numeric,
                    2
                ) AS promedio_dias_gestion_rrll,

                COUNT(*) FILTER (
                    WHERE "FechaRetiro" IS NOT NULL
                      AND "FechaCierre" IS NOT NULL
                      AND "FechaCierre" >= "FechaRetiro"
                      AND estado IN ('ENVIADO_NOMINA', 'CERRADO')
                )::int AS registros_validos,

                COUNT(*) FILTER (
                    WHERE "FechaRetiro" IS NOT NULL
                      AND "FechaCierre" IS NOT NULL
                      AND "FechaCierre" < "FechaRetiro"
                      AND estado IN ('ENVIADO_NOMINA', 'CERRADO')
                )::int AS registros_excluidos_fecha_futura

            FROM base;
        """

        # Evolución mensual: usa un año propio para la gráfica.
        # Azul: procesos iniciados por RRLL.
        # Verde: procesos enviados a Nómina por RRLL.
        query_gestion_mensual = """
            WITH meses AS (
                SELECT generate_series(1, 12)::int AS numero_mes
            ),
            iniciados AS (
                SELECT
                    EXTRACT(
                        MONTH FROM COALESCE(
                            rl."FechaProceso",
                            rl."FechaCreacion"
                        )
                    )::int AS numero_mes,
                    COUNT(*)::int AS cantidad
                FROM public."RetiroLaboral" rl
                WHERE EXTRACT(
                    YEAR FROM COALESCE(
                        rl."FechaProceso",
                        rl."FechaCreacion"
                    )
                ) = :anio_grafica
                  AND rl."EstadoCasoRRLL" <> 'CANCELADO'
                  AND (:id_cliente IS NULL OR rl."IdCliente" = :id_cliente)
                GROUP BY 1
            ),
            enviados AS (
                SELECT
                    EXTRACT(MONTH FROM rl."FechaCierre")::int AS numero_mes,
                    COUNT(*)::int AS cantidad
                FROM public."RetiroLaboral" rl
                WHERE UPPER(
                    TRIM(COALESCE(rl."EstadoCasoRRLL", ''))
                ) IN ('ENVIADO_NOMINA', 'CERRADO')
                  AND rl."FechaCierre" IS NOT NULL
                  AND EXTRACT(YEAR FROM rl."FechaCierre") = :anio_grafica
                  AND rl."EstadoCasoRRLL" <> 'CANCELADO'
                  AND (:id_cliente IS NULL OR rl."IdCliente" = :id_cliente)
                GROUP BY 1
            )
            SELECT
                m.numero_mes,
                CASE m.numero_mes
                    WHEN 1 THEN 'ENERO'
                    WHEN 2 THEN 'FEBRERO'
                    WHEN 3 THEN 'MARZO'
                    WHEN 4 THEN 'ABRIL'
                    WHEN 5 THEN 'MAYO'
                    WHEN 6 THEN 'JUNIO'
                    WHEN 7 THEN 'JULIO'
                    WHEN 8 THEN 'AGOSTO'
                    WHEN 9 THEN 'SEPTIEMBRE'
                    WHEN 10 THEN 'OCTUBRE'
                    WHEN 11 THEN 'NOVIEMBRE'
                    WHEN 12 THEN 'DICIEMBRE'
                END AS mes,
                COALESCE(i.cantidad, 0)::int AS procesos_iniciados,
                COALESCE(e.cantidad, 0)::int AS enviados_nomina
            FROM meses m
            LEFT JOIN iniciados i ON i.numero_mes = m.numero_mes
            LEFT JOIN enviados e ON e.numero_mes = m.numero_mes
            ORDER BY m.numero_mes;
        """

        query_recientes = cte_base + """
            SELECT
                "IdRetiroLaboral",
                "Nombres",
                "Apellidos",
                "NumeroIdentificacion",
                sede AS sede_cliente,
                motivo AS motivo_retiro,
                tipificacion AS tipificacion_retiro,
                estado AS "EstadoCasoRRLL",
                "FechaProceso",
                "FechaCierre",
                fecha_referencia
            FROM base
            ORDER BY fecha_referencia DESC NULLS LAST,
                     "IdRetiroLaboral" DESC
            LIMIT 10;
        """

        query_anios = """
            SELECT DISTINCT anio
            FROM (
                SELECT EXTRACT(
                    YEAR FROM COALESCE(
                        "FechaProceso",
                        "FechaCreacion",
                        "FechaRetiro"
                    )
                )::int AS anio
                FROM public."RetiroLaboral"

                UNION

                SELECT EXTRACT(YEAR FROM "FechaCierre")::int AS anio
                FROM public."RetiroLaboral"
                WHERE "FechaCierre" IS NOT NULL

                UNION

                SELECT EXTRACT(YEAR FROM "FechaRetiro")::int AS anio
                FROM public."RetiroLaboral"
                WHERE "FechaRetiro" IS NOT NULL
            ) anios
            WHERE anio IS NOT NULL
            ORDER BY anio DESC;
        """

        query_clientes = """
            SELECT
                c."IdCliente" AS id_cliente,
                c."Nombre" AS cliente
            FROM public."Cliente" c
            WHERE NULLIF(TRIM(COALESCE(c."Nombre", '')), '') IS NOT NULL
            ORDER BY c."Nombre";
        """

        totales = primera_fila(query_totales)

        return {
            "success": True,
            "message": "Indicadores RRLL consultados correctamente.",
            "data": {
                "filtros": {
                    "anio": anio_consulta,
                    "mes": mes,
                    "id_cliente": id_cliente,
                    "tipo_periodo": tipo_periodo,
                    "anio_grafica": anio_grafica_consulta,
                    "anios_disponibles": [
                        fila["anio"]
                        for fila in db.execute(
                            text(query_anios)
                        ).mappings().all()
                    ],
                    "clientes": [
                        dict(fila)
                        for fila in db.execute(
                            text(query_clientes)
                        ).mappings().all()
                    ],
                },
                "totales": totales,
                "estados": lista_filas(query_estados),
                "sedes": lista_filas(query_sedes),
                "motivos": lista_filas(query_motivos),
                "tipificaciones": lista_filas(query_tipificaciones),
                "motivos_por_sede": lista_filas(query_motivos_sede),
                "tipificaciones_por_sede": lista_filas(
                    query_tipificaciones_sede
                ),
                "entrevistas": lista_filas(query_entrevistas),
                "tiempo_gestion_rrll": primera_fila(query_tiempo_rrll),
                "gestion_mensual": [
                    dict(fila)
                    for fila in db.execute(
                        text(query_gestion_mensual),
                        params
                    ).mappings().all()
                ],
                "retiros_recientes": lista_filas(query_recientes),
            },
        }

    except HTTPException:
        raise

    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Error consultando indicadores RRLL: {str(e)}"
        )

@router.get("/bandeja-rrll", dependencies=[Depends(require_roles_ids(12, 13))])
def listar_bandeja_retiros_rrll(db: Session = Depends(get_db)):
    """
    Bandeja de retiros para Relaciones Laborales.

    - ABIERTOS_OPERACIONES: proceso iniciado por Operaciones y aún pendiente allí.
    - CERRADOS_OPERACIONES: Operaciones ya cerró/envió el caso a RRLL y puede gestionarse.

    Endpoint de solo consulta: no inserta, no actualiza y no elimina información.
    """
    try:
        query = text("""
            SELECT
                rl."IdRetiroLaboral",
                rl."IdRegistroPersonal",
                rl."IdCliente",
                rl."IdVinculacionLaboral",
                vl."IdEmpresaContratante",
                ec."Codigo" AS "CodigoEmpresa",
                ec."Nombre" AS "NombreEmpresa",
                ec."Logo" AS "LogoEmpresa",
                rp."NumeroIdentificacion",
                rp."Nombres",
                rp."Apellidos",
                CONCAT_WS(
                    ' ',
                    NULLIF(TRIM(COALESCE(rp."Nombres", '')), ''),
                    NULLIF(TRIM(COALESCE(rp."Apellidos", '')), '')
                ) AS "NombreCompleto",
                c."Nombre" AS "NombreCliente",
                mr."Nombre" AS "NombreMotivoRetiro",
                rl."FechaProceso",
                rl."FechaRetiro",
                rl."FechaEnvioOperaciones",
                rl."EstadoCasoRRLL",
                rl."FechaCreacion", rl."FechaCancelacion", rl."MotivoCancelacion", rl."UsuarioCancelacion",
                rl."IdUsuarioCancelacion", rl."NombreUsuarioCancelacion",
                rl."IdUsuarioCreacion",
                (SELECT r."IdRQOperaciones" FROM public."RQOperaciones" r
                 WHERE r."IdRetiroLaboral" = rl."IdRetiroLaboral"
                 ORDER BY r."IdRQOperaciones" DESC LIMIT 1) AS "IdRQOperaciones",
                (SELECT r."ConsecutivoRQ" FROM public."RQOperaciones" r
                 WHERE r."IdRetiroLaboral" = rl."IdRetiroLaboral"
                 ORDER BY r."IdRQOperaciones" DESC LIMIT 1) AS "ConsecutivoRQ",
                ps."IdPazYSalvo",
                psd."EstadoPazYSalvo",
                CASE
                    WHEN rl."EstadoCasoRRLL" = 'CANCELADO' THEN 'CANCELADOS'
                    WHEN UPPER(TRIM(COALESCE(rl."EstadoCasoRRLL", ''))) =
                         'PENDIENTE_OPERACIONES'
                        THEN 'ABIERTOS_OPERACIONES'
                    WHEN UPPER(TRIM(COALESCE(rl."EstadoCasoRRLL", ''))) IN
                         ('ABIERTO', 'DEVUELTO_NOMINA', 'ENVIADO_NOMINA', 'CERRADO')
                        THEN 'CERRADOS_OPERACIONES'
                    ELSE NULL
                END AS "GrupoBandeja"
            FROM public."RetiroLaboral" rl
            INNER JOIN public."RegistroPersonal" rp
                ON rp."IdRegistroPersonal" = rl."IdRegistroPersonal"
            LEFT JOIN public."VinculacionLaboral" vl
                ON vl."IdVinculacionLaboral" = rl."IdVinculacionLaboral"
            LEFT JOIN public."EmpresaContratante" ec
                ON ec."IdEmpresaContratante" = vl."IdEmpresaContratante"
            LEFT JOIN public."Cliente" c
                ON c."IdCliente" = rl."IdCliente"
            LEFT JOIN public."MotivoRetiro" mr
                ON mr."IdMotivoRetiro" = rl."IdMotivoRetiro"
            LEFT JOIN LATERAL (
                SELECT
                    p."IdPazYSalvo"
                FROM public."PazYSalvoOperaciones" p
                WHERE p."IdRetiroLaboral" = rl."IdRetiroLaboral"
                ORDER BY p."IdPazYSalvo" DESC
                LIMIT 1
            ) ps ON true
            LEFT JOIN LATERAL (
                SELECT
                    d."EstadoPazYSalvo"
                FROM public."PazYSalvoOperacionesDetalle" d
                WHERE d."IdPazYSalvo" = ps."IdPazYSalvo"
                ORDER BY d."IdPazYSalvoDetalle" DESC
                LIMIT 1
            ) psd ON true
            WHERE (rl."EstadoCasoRRLL" = 'CANCELADO' OR
                (
                    UPPER(TRIM(COALESCE(rl."EstadoCasoRRLL", ''))) =
                        'PENDIENTE_OPERACIONES'
                    AND COALESCE(rl."Activo", true) = true
                    AND rl."FechaEnvioOperaciones" IS NULL
                )
                OR (
                    UPPER(TRIM(COALESCE(rl."EstadoCasoRRLL", ''))) IN
                        ('ABIERTO', 'DEVUELTO_NOMINA', 'ENVIADO_NOMINA', 'CERRADO')
                )
            )
            ORDER BY
                CASE
                    WHEN UPPER(TRIM(COALESCE(rl."EstadoCasoRRLL", ''))) =
                         'PENDIENTE_OPERACIONES' THEN 0
                    ELSE 1
                END,
                COALESCE(
                    rl."FechaCancelacion",
                    rl."FechaEnvioOperaciones",
                    rl."FechaProceso",
                    rl."FechaCreacion"
                ) DESC NULLS LAST,
                rl."IdRetiroLaboral" DESC;
        """)

        rows = [dict(row) for row in db.execute(query).mappings().all()]

        abiertos_operaciones = [
            row for row in rows
            if row.get("GrupoBandeja") == "ABIERTOS_OPERACIONES"
        ]
        cerrados_operaciones = [
            row for row in rows
            if row.get("GrupoBandeja") == "CERRADOS_OPERACIONES"
        ]

        return {
            "success": True,
            "message": "Bandeja de retiros RRLL consultada correctamente.",
            "data": {
                "abiertos_operaciones": abiertos_operaciones,
                "cerrados_operaciones": cerrados_operaciones,
                "cancelados": [row for row in rows if row.get("GrupoBandeja") == "CANCELADOS"],
            },
        }

    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Error al consultar la bandeja de retiros RRLL: {str(e)}",
        )


@router.get("/devueltos-nomina")
def listar_retiros_devueltos_nomina(db: Session = Depends(get_db)):
    """
    Lista únicamente los retiros que Nómina devolvió a Relaciones Laborales
    y que aún están pendientes de corrección y reenvío.

    La devolución se identifica por EstadoCasoRRLL = DEVUELTO_NOMINA.
    El motivo y la fecha se toman de los campos de observación de Nómina.
    """
    try:
        query = text("""
            SELECT
                rl."IdRetiroLaboral",
                rl."IdRegistroPersonal",
                rp."NumeroIdentificacion",
                rp."Nombres",
                rp."Apellidos",
                CONCAT_WS(
                    ' ',
                    NULLIF(TRIM(COALESCE(rp."Nombres", '')), ''),
                    NULLIF(TRIM(COALESCE(rp."Apellidos", '')), '')
                ) AS "NombreCompleto",
                rl."ObservacionNomina" AS "MotivoDevolucion",
                rl."ObservacionNomina",
                rl."FechaObservacionNomina" AS "FechaDevolucionNomina",
                rl."FechaObservacionNomina",
                rl."EstadoCasoRRLL",
                rp."IdEstadoProceso"
            FROM public."RetiroLaboral" rl
            INNER JOIN public."RegistroPersonal" rp
                ON rp."IdRegistroPersonal" = rl."IdRegistroPersonal"
            WHERE UPPER(
                TRIM(
                    COALESCE(rl."EstadoCasoRRLL", '')
                )
            ) = 'DEVUELTO_NOMINA'
            ORDER BY
                rl."FechaObservacionNomina" DESC NULLS LAST,
                rl."FechaActualizacion" DESC NULLS LAST,
                rl."IdRetiroLaboral" DESC;
        """)

        rows = db.execute(query).mappings().all()

        return {
            "success": True,
            "message": "Retiros devueltos por Nómina consultados correctamente.",
            "data": [dict(row) for row in rows],
        }

    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Error al consultar retiros devueltos por Nómina: {str(e)}",
        )


@router.get("/{id_retiro_laboral}")
def consultar_retiro_laboral(id_retiro_laboral: int, db: Session = Depends(get_db)):
    try:
        query = text("""
            SELECT
               rl."IdRetiroLaboral",
        rl."IdRegistroPersonal",
        rl."IdCliente",
        rl."IdVinculacionLaboral",
        vl."IdEmpresaContratante",
        ec."Codigo" AS "CodigoEmpresa",
        ec."Nombre" AS "NombreEmpresa",
        ec."Logo" AS "LogoEmpresa",
        c."Nombre" AS "NombreCliente",
        rl."IdMotivoRetiro",
        mr."Nombre" AS "NombreMotivoRetiro",
        rl."FechaProceso",
        rl."FechaRetiro",
        rl."FechaCierre",
        rl."FechaEnvioNomina",
        rl."ObservacionGeneral",
        rl."IdTipificacionRetiro",
        rl."ObservacionRetiro",
        rl."ObservacionNomina",
        rl."FechaObservacionNomina",
        rl."DevolucionCarnet",
        rl."RetiroLegalizado",
        rl."EstadoCasoRRLL",
        rl."Activo",
        rl."FechaCreacion",
        rl."FechaActualizacion",
        rl."UsuarioActualizacion"
    FROM public."RetiroLaboral" rl
    LEFT JOIN public."VinculacionLaboral" vl
        ON vl."IdVinculacionLaboral" = rl."IdVinculacionLaboral"
    LEFT JOIN public."EmpresaContratante" ec
        ON ec."IdEmpresaContratante" = vl."IdEmpresaContratante"
    LEFT JOIN public."Cliente" c
        ON rl."IdCliente" = c."IdCliente"
    LEFT JOIN public."MotivoRetiro" mr
        ON rl."IdMotivoRetiro" = mr."IdMotivoRetiro"
    WHERE rl."IdRetiroLaboral" = :id_retiro_laboral;
        """)

        result = db.execute(query, {"id_retiro_laboral": id_retiro_laboral})
        retiro = result.mappings().first()

        if not retiro:
            raise HTTPException(status_code=404, detail="Retiro laboral no encontrado.")

        return {
            "success": True,
            "message": "Retiro laboral consultado correctamente.",
            "data": dict(retiro)
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error al consultar retiro laboral: {str(e)}")



@router.get(
    "/{id_retiro_laboral}/evidencias-operaciones",
    dependencies=[Depends(require_roles_ids(12, 13))],
)
def listar_evidencias_operaciones_retiro(
    id_retiro_laboral: int,
    db: Session = Depends(get_db)
):
    """
    Retorna las evidencias cargadas por Operaciones para el Paz y Salvo
    asociado al retiro laboral.

    Estas evidencias son visibles para RRLL y permanecen separadas del
    documento oficial de Paz y Salvo registrado en RetiroLaboralAdjunto.
    """
    try:
        retiro = db.execute(
            text("""
                SELECT
                    rl."IdRetiroLaboral",
                    rl."IdRegistroPersonal",
                    pso."IdPazYSalvo"
                FROM public."RetiroLaboral" rl
                LEFT JOIN LATERAL (
                    SELECT p."IdPazYSalvo"
                    FROM public."PazYSalvoOperaciones" p
                    WHERE p."IdRetiroLaboral" = rl."IdRetiroLaboral"
                    ORDER BY p."IdPazYSalvo" DESC
                    LIMIT 1
                ) pso ON true
                WHERE rl."IdRetiroLaboral" = :id_retiro_laboral;
            """),
            {"id_retiro_laboral": id_retiro_laboral}
        ).mappings().first()

        if not retiro:
            raise HTTPException(
                status_code=404,
                detail="Retiro laboral no encontrado."
            )

        rows = db.execute(
            text("""
                SELECT
                    e."IdPazYSalvoEvidencia",
                    e."IdPazYSalvo",
                    e."IdRetiroLaboral",
                    e."TipoEvidencia",
                    e."NombreArchivo",
                    e."NombreArchivoOriginal",
                    e."RutaArchivo",
                    e."ExtensionArchivo",
                    e."MimeType",
                    e."PesoArchivo",
                    e."Observacion",
                    e."Activo",
                    e."Eliminado",
                    e."FechaCreacion",
                    e."FechaActualizacion",
                    e."CreadoPor",
                    e."UsuarioActualizacion"
                FROM public."PazYSalvoOperacionesEvidencia" e
                WHERE e."IdRetiroLaboral" = :id_retiro_laboral
                  AND (
                        :id_paz_y_salvo IS NULL
                        OR e."IdPazYSalvo" = :id_paz_y_salvo
                      )
                  AND COALESCE(e."Activo", true) = true
                  AND COALESCE(e."Eliminado", false) = false
                ORDER BY
                    e."FechaCreacion" ASC,
                    e."IdPazYSalvoEvidencia" ASC;
            """),
            {
                "id_retiro_laboral": id_retiro_laboral,
                "id_paz_y_salvo": retiro["IdPazYSalvo"],
            }
        ).mappings().all()

        return {
            "success": True,
            "message": "Evidencias de Operaciones consultadas correctamente.",
            "data": [dict(row) for row in rows],
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Error al consultar evidencias de Operaciones: {str(e)}"
        )


@router.get(
    "/{id_retiro_laboral}/evidencias-operaciones/{id_evidencia}/descargar",
    dependencies=[Depends(require_roles_ids(12, 13))],
)
def descargar_evidencia_operaciones_retiro(
    id_retiro_laboral: int,
    id_evidencia: int,
    db: Session = Depends(get_db)
):
    """
    Descarga una evidencia de Operaciones asociada al retiro laboral.

    El filtro por IdRetiroLaboral + IdPazYSalvoEvidencia evita que una
    evidencia de otro retiro pueda consultarse desde este endpoint.
    """
    try:
        row = db.execute(
            text("""
                SELECT
                    e."IdPazYSalvoEvidencia",
                    e."IdRetiroLaboral",
                    e."NombreArchivo",
                    e."NombreArchivoOriginal",
                    e."RutaArchivo",
                    e."ExtensionArchivo",
                    e."MimeType"
                FROM public."PazYSalvoOperacionesEvidencia" e
                WHERE e."IdPazYSalvoEvidencia" = :id_evidencia
                  AND e."IdRetiroLaboral" = :id_retiro_laboral
                  AND COALESCE(e."Activo", true) = true
                  AND COALESCE(e."Eliminado", false) = false
                LIMIT 1;
            """),
            {
                "id_evidencia": id_evidencia,
                "id_retiro_laboral": id_retiro_laboral,
            }
        ).mappings().first()

        if not row:
            raise HTTPException(
                status_code=404,
                detail="Evidencia de Operaciones no encontrada."
            )

        ruta_archivo = Path(row["RutaArchivo"])

        if not ruta_archivo.exists() or not ruta_archivo.is_file():
            raise HTTPException(
                status_code=404,
                detail="El archivo de evidencia no existe en el servidor."
            )

        nombre_descarga = (
            row["NombreArchivoOriginal"]
            or row["NombreArchivo"]
            or f"evidencia_operaciones_{id_evidencia}"
        )

        media_type = row["MimeType"] or "application/octet-stream"

        return FileResponse(
            path=str(ruta_archivo),
            media_type=media_type,
            filename=nombre_descarga,
        )

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Error al descargar evidencia de Operaciones: {str(e)}"
        )

@router.put("/{id_retiro_laboral}/estado")
def actualizar_estado_retiro_laboral(
    id_retiro_laboral: int,
    payload: RetiroLaboralEstadoUpdate,
    db: Session = Depends(get_db)
):
    try:
        _bloquear_retiro_editable(db, id_retiro_laboral)
        retiro_row = db.execute(
            text("""
                SELECT
                    "IdRetiroLaboral",
                    "IdRegistroPersonal",
                    "IdMotivoRetiro",
                    "FechaRetiro",
                    "IdTipificacionRetiro"
                FROM public."RetiroLaboral"
                WHERE "IdRetiroLaboral" = :id_retiro_laboral;
            """),
            {"id_retiro_laboral": id_retiro_laboral}
        ).mappings().first()

        if not retiro_row:
            db.rollback()
            raise HTTPException(status_code=404, detail="Retiro laboral no encontrado.")

        id_registro_personal = retiro_row["IdRegistroPersonal"]
        id_motivo_retiro = retiro_row["IdMotivoRetiro"]

        estado_destino = (
            payload.EstadoCasoRRLL or ""
        ).strip().upper()

        if estado_destino == "CANCELADO":
            raise HTTPException(status_code=409, detail="Use la cancelación integral desde Operaciones.")

        # Motivos que por regla de negocio no requieren tipificación:
        # 2  = Terminación con justa causa / abandono de cargo
        # 10 = Nunca ingresó
        motivos_sin_tipificacion = {
            2,
            10,
        }

        # La tipificación puede permanecer vacía mientras el caso está ABIERTO.
        # Para enviar a Nómina o cerrar solo se exceptúan los motivos 2 y 10.
        if (
            estado_destino in ("ENVIADO_NOMINA", "CERRADO")
            and id_motivo_retiro not in motivos_sin_tipificacion
            and not retiro_row["IdTipificacionRetiro"]
        ):
            db.rollback()
            raise HTTPException(
                status_code=400,
                detail=(
                    "Debe seleccionar la tipificación del retiro "
                    "antes de enviar el proceso a Nómina o cerrarlo."
                ),
            )

        fecha_cierre = payload.FechaCierre
        fecha_envio_nomina = payload.FechaEnvioNomina

        if estado_destino == "ENVIADO_NOMINA":
            fecha_cierre = payload.FechaCierre or datetime.now(timezone.utc)
            fecha_envio_nomina = None

        result_retiro = db.execute(
            text("""
               UPDATE public."RetiroLaboral"
                    SET
                        "EstadoCasoRRLL" = :EstadoCasoRRLL,
                        "FechaCierre" = :FechaCierre,
                        "FechaEnvioNomina" = :FechaEnvioNomina,
                        "Activo" = CASE
                            WHEN :EstadoCasoRRLL IN ('ABIERTO', 'DEVUELTO_NOMINA') THEN true
                            WHEN :EstadoCasoRRLL IN ('ENVIADO_NOMINA', 'CERRADO') THEN false
                            ELSE "Activo"
                        END,
                        "FechaActualizacion" = CURRENT_TIMESTAMP,
                        "UsuarioActualizacion" = :UsuarioActualizacion
                WHERE "IdRetiroLaboral" = :id_retiro_laboral
                RETURNING
                    "IdRetiroLaboral",
                    "IdRegistroPersonal",
                    "FechaRetiro";
            """),
            {
                "EstadoCasoRRLL": payload.EstadoCasoRRLL,
                "FechaCierre": fecha_cierre,
                "FechaEnvioNomina": fecha_envio_nomina,
                "UsuarioActualizacion": payload.UsuarioActualizacion,
                "id_retiro_laboral": id_retiro_laboral
            }
        )

        retiro_actualizado = result_retiro.mappings().first()

        if not retiro_actualizado:
            db.rollback()
            raise HTTPException(status_code=404, detail="No se pudo actualizar el retiro laboral.")

        # Nunca ingresó (motivo 10) no maneja Paz y Salvo de Operaciones.
        if (
            retiro_actualizado["FechaRetiro"]
            and id_motivo_retiro != 10
        ):
            paz_existente = db.execute(
                text("""
                    SELECT "IdPazYSalvo"
                    FROM public."PazYSalvoOperaciones"
                    WHERE "IdRetiroLaboral" = :id_retiro_laboral
                       OR ("IdRegistroPersonal" = :id_registro_personal
                       AND "IdRetiroLaboral" IS NULL
                       AND NOT EXISTS (SELECT 1 FROM public."PazYSalvoOperacionesDetalle" d
                           WHERE d."IdPazYSalvo" = "PazYSalvoOperaciones"."IdPazYSalvo"
                             AND d."EstadoPazYSalvo" = 'CANCELADO'))
                    ORDER BY ("IdRetiroLaboral" = :id_retiro_laboral) DESC NULLS LAST, "IdPazYSalvo" DESC
                    LIMIT 1;
                """),
                {
                    "id_retiro_laboral": retiro_actualizado["IdRetiroLaboral"],
                    "id_registro_personal": retiro_actualizado["IdRegistroPersonal"],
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
                        "id_registro_personal": retiro_actualizado["IdRegistroPersonal"],
                        "id_retiro_laboral": retiro_actualizado["IdRetiroLaboral"],
                        "fecha_retiro": retiro_actualizado["FechaRetiro"],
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
                        "id_registro_personal": retiro_actualizado["IdRegistroPersonal"],
                        "fecha_retiro": retiro_actualizado["FechaRetiro"],
                        "observacion": "Sincronizado desde cierre RRLL",
                        "usuario": payload.UsuarioActualizacion or "RRLL",
                        "id_retiro_laboral": retiro_actualizado["IdRetiroLaboral"],
                    }
                )

        db.execute(
            text("""
                UPDATE public."RegistroPersonal"
                SET "IdEstadoProceso" = :IdEstadoProceso
                WHERE "IdRegistroPersonal" = :IdRegistroPersonal;
            """),
            {
                "IdEstadoProceso": payload.IdEstadoProceso,
                "IdRegistroPersonal": id_registro_personal
            }
        )

        db.commit()

        return {
            "success": True,
            "message": "Estado del retiro laboral actualizado correctamente.",
            "data": {
                "IdRetiroLaboral": retiro_actualizado["IdRetiroLaboral"],
                "IdRegistroPersonal": id_registro_personal,
                "EstadoCasoRRLL": payload.EstadoCasoRRLL,
                "IdEstadoProceso": payload.IdEstadoProceso,
                "FechaCierre": fecha_cierre,
                "FechaEnvioNomina": fecha_envio_nomina
            }
        }

    except HTTPException:
        db.rollback()
        raise

    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail=f"Error al actualizar estado del retiro laboral: {str(e)}"
        )

@router.put("/{id_retiro_laboral}/detalle")
def actualizar_detalle_retiro_laboral(
    id_retiro_laboral: int,
    payload: RetiroLaboralDetalleUpdate,
    db: Session = Depends(get_db)
):
    try:
        _bloquear_retiro_editable(db, id_retiro_laboral)
        query_retiro_actual = text("""
            SELECT
                "IdRetiroLaboral",
                "IdRegistroPersonal",
                "IdMotivoRetiro",
                "FechaRetiro"
            FROM public."RetiroLaboral"
            WHERE "IdRetiroLaboral" = :id_retiro_laboral;
        """)

        retiro_actual = db.execute(
            query_retiro_actual,
            {"id_retiro_laboral": id_retiro_laboral}
        ).mappings().first()

        if not retiro_actual:
            raise HTTPException(
                status_code=404,
                detail="No se encontró el retiro laboral para actualizar."
            )

        query = text("""
            UPDATE public."RetiroLaboral"
            SET
                "FechaRetiro" = COALESCE(:FechaRetiro, "FechaRetiro"),
                "IdTipificacionRetiro" = COALESCE(:IdTipificacionRetiro, "IdTipificacionRetiro"),
                "ObservacionRetiro" = COALESCE(:ObservacionRetiro, "ObservacionRetiro"),
                "DevolucionCarnet" = COALESCE(:DevolucionCarnet, "DevolucionCarnet"),
                "RetiroLegalizado" = COALESCE(:RetiroLegalizado, "RetiroLegalizado"),
                "FechaActualizacion" = CURRENT_TIMESTAMP,
                "UsuarioActualizacion" = :UsuarioActualizacion
            WHERE "IdRetiroLaboral" = :id_retiro_laboral
            RETURNING
                "IdRetiroLaboral",
                "IdRegistroPersonal",
                "FechaRetiro",
                "IdTipificacionRetiro",
                "ObservacionRetiro",
                "DevolucionCarnet",
                "RetiroLegalizado",
                "FechaActualizacion",
                "UsuarioActualizacion";
        """)

        result = db.execute(query, {
            "FechaRetiro": payload.FechaRetiro,
            "IdTipificacionRetiro": payload.IdTipificacionRetiro,
            "ObservacionRetiro": payload.ObservacionRetiro,
            "DevolucionCarnet": payload.DevolucionCarnet,
            "RetiroLegalizado": payload.RetiroLegalizado,
            "UsuarioActualizacion": payload.UsuarioActualizacion,
            "id_retiro_laboral": id_retiro_laboral
        })

        row = result.mappings().first()

        if not row:
            raise HTTPException(
                status_code=404,
                detail="No se encontró el retiro laboral para actualizar."
            )

        fecha_ultimo_dia_laborado = row["FechaRetiro"]
        id_motivo_retiro = retiro_actual["IdMotivoRetiro"]

        # Nunca ingresó (motivo 10) no maneja Paz y Salvo de Operaciones.
        if (
            fecha_ultimo_dia_laborado
            and id_motivo_retiro != 10
        ):
            query_paz_salvo_existente = text("""
                SELECT "IdPazYSalvo"
                FROM public."PazYSalvoOperaciones"
                WHERE "IdRetiroLaboral" = :id_retiro_laboral
                   OR ("IdRegistroPersonal" = :id_registro_personal
                       AND "IdRetiroLaboral" IS NULL
                       AND NOT EXISTS (SELECT 1 FROM public."PazYSalvoOperacionesDetalle" d
                           WHERE d."IdPazYSalvo" = "PazYSalvoOperaciones"."IdPazYSalvo"
                             AND d."EstadoPazYSalvo" = 'CANCELADO'))
                ORDER BY ("IdRetiroLaboral" = :id_retiro_laboral) DESC NULLS LAST, "IdPazYSalvo" DESC
                LIMIT 1;
            """)

            paz_salvo_existente = db.execute(
                query_paz_salvo_existente,
                {
                    "id_retiro_laboral": id_retiro_laboral,
                    "id_registro_personal": row["IdRegistroPersonal"],
                }
            ).mappings().first()

            if paz_salvo_existente:
                query_update_paz_salvo = text("""
                    UPDATE public."PazYSalvoOperaciones"
                    SET
                        "IdRegistroPersonal" = :id_registro_personal,
                        "IdRetiroLaboral" = :id_retiro_laboral,
                        "FechaUltimoDiaLaborado" = :fecha_ultimo_dia_laborado,
                        "UsuarioCreacion" = :usuario_actualizacion,
                        "FechaCarga" = CURRENT_TIMESTAMP
                    WHERE "IdPazYSalvo" = :id_paz_y_salvo;
                """)

                db.execute(query_update_paz_salvo, {
                    "id_registro_personal": row["IdRegistroPersonal"],
                    "id_retiro_laboral": id_retiro_laboral,
                    "fecha_ultimo_dia_laborado": fecha_ultimo_dia_laborado,
                    "usuario_actualizacion": payload.UsuarioActualizacion or "RRLL",
                    "id_paz_y_salvo": paz_salvo_existente["IdPazYSalvo"],
                })

            else:
                query_insert_paz_salvo = text("""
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
                        :fecha_ultimo_dia_laborado,
                        :observacion,
                        :usuario_creacion,
                        CURRENT_TIMESTAMP,
                        :id_retiro_laboral,
                        CURRENT_TIMESTAMP
                    );
                """)

                db.execute(query_insert_paz_salvo, {
                    "id_registro_personal": row["IdRegistroPersonal"],
                    "fecha_ultimo_dia_laborado": fecha_ultimo_dia_laborado,
                    "observacion": payload.ObservacionRetiro,
                    "usuario_creacion": payload.UsuarioActualizacion or "RRLL",
                    "id_retiro_laboral": id_retiro_laboral,
                })

        db.commit()

        return {
            "success": True,
            "message": "Detalle del retiro actualizado correctamente.",
            "data": dict(row)
        }

    except HTTPException:
        db.rollback()
        raise

    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail=f"Error actualizando detalle del retiro: {str(e)}"
        )
@router.post("/{id_retiro_laboral}/documentos/primer-llamado/generar")
def generar_primer_llamado_endpoint(
    id_retiro_laboral: int,
    db: Session = Depends(get_db)
):
    try:
        _bloquear_retiro_editable(db, id_retiro_laboral)
        row = generar_y_registrar_primer_llamado(
            db=db,
            id_retiro_laboral=id_retiro_laboral,
            usuario_actualizacion="RRLL"
        )

        return {
            "success": True,
            "message": "Primer llamado generado y registrado correctamente.",
            "data": row
        }

    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail=f"Error al generar y registrar el primer llamado: {str(e)}"
        )


@router.post("/{id_retiro_laboral}/documentos/segundo-llamado/generar")
def generar_segundo_llamado_endpoint(
    id_retiro_laboral: int,
    db: Session = Depends(get_db)
):
    try:
        _bloquear_retiro_editable(db, id_retiro_laboral)
        row = generar_y_registrar_segundo_llamado(
            db=db,
            id_retiro_laboral=id_retiro_laboral,
            usuario_actualizacion="RRLL"
        )

        return {
            "success": True,
            "message": "Segundo llamado generado y registrado correctamente.",
            "data": row
        }

    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail=f"Error al generar y registrar el segundo llamado: {str(e)}"
        )


@router.post("/{id_retiro_laboral}/documentos/carta-finalizacion/generar")
def generar_carta_finalizacion_endpoint(
    id_retiro_laboral: int,
    db: Session = Depends(get_db)
):
    try:
        _bloquear_retiro_editable(db, id_retiro_laboral)
        row = generar_y_registrar_carta_finalizacion(
            db=db,
            id_retiro_laboral=id_retiro_laboral,
            usuario_actualizacion="RRLL"
        )

        return {
            "success": True,
            "message": "Carta de finalización generada y registrada correctamente.",
            "data": row
        }

    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail=f"Error al generar y registrar la carta de finalización: {str(e)}"
        )


@router.post("/{id_retiro_laboral}/documentos/paquete-retiro/generar")
def generar_paquete_retiro_endpoint(
    id_retiro_laboral: int,
    db: Session = Depends(get_db)
):
    try:
        _bloquear_retiro_editable(db, id_retiro_laboral)
        row = generar_y_registrar_paquete_retiro(
            db=db,
            id_retiro_laboral=id_retiro_laboral,
            usuario_actualizacion="RRLL"
        )

        return {
            "success": True,
            "message": "Paquete de retiro generado y registrado correctamente.",
            "data": row
        }

    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail=f"Error al generar y registrar el paquete de retiro: {str(e)}"
        )

@router.get("/carpeta-digital/{id_registro_personal}/documentos")
def obtener_documentos_retiro_carpeta_digital(
    id_registro_personal: int,
    db: Session = Depends(get_db)
):
    try:
        query_retiro = text("""
            SELECT "IdRetiroLaboral"
FROM public."RetiroLaboral"
WHERE "IdRegistroPersonal" = :id_registro_personal
  AND "EstadoCasoRRLL" <> 'CANCELADO'
ORDER BY "IdRetiroLaboral" DESC
LIMIT 1;
        """)

        retiro = db.execute(
            query_retiro,
            {"id_registro_personal": id_registro_personal}
        ).mappings().first()

        if not retiro:
            return {
                "success": True,
                "message": "El trabajador no tiene retiro laboral registrado.",
                "data": []
            }

        id_retiro_laboral = retiro["IdRetiroLaboral"]

        query_documentos = text("""
            SELECT
                tdr."IdTipoDocumentoRetiro",
                tdr."Nombre" AS "NombreDocumento",
                tdr."Descripcion",
                COALESCE(tdr."Activo", true) AS "TipoActivo",
                adj."IdRetiroLaboralAdjunto",
                :id_retiro_laboral AS "IdRetiroLaboral",
                adj."NombreArchivo",
                COALESCE(adj."NombreArchivoOriginal", adj."NombreArchivo") AS "NombreArchivoOriginal",
                adj."RutaArchivo",
                adj."ExtensionArchivo",
                adj."PesoArchivo",
                adj."Observacion",
                COALESCE(adj."OrigenArchivo", 'MANUAL') AS "OrigenArchivo",
                adj."MimeType",
                adj."FechaCreacion",
                adj."FechaActualizacion"
            FROM public."TipoDocumentoRetiro" tdr
            LEFT JOIN LATERAL (
                SELECT
                    rla."IdRetiroLaboralAdjunto",
                    rla."IdRetiroLaboral",
                    rla."IdTipoDocumentoRetiro",
                    rla."NombreArchivo",
                    rla."NombreArchivoOriginal",
                    rla."RutaArchivo",
                    rla."ExtensionArchivo",
                    rla."PesoArchivo",
                    rla."Observacion",
                    rla."OrigenArchivo",
                    rla."MimeType",
                    rla."FechaCreacion",
                    rla."FechaActualizacion"
                FROM public."RetiroLaboralAdjunto" rla
                WHERE rla."IdRetiroLaboral" = :id_retiro_laboral
                  AND rla."IdTipoDocumentoRetiro" = tdr."IdTipoDocumentoRetiro"
                  AND COALESCE(rla."Eliminado", false) = false
                  AND COALESCE(rla."Activo", true) = true
                ORDER BY rla."IdRetiroLaboralAdjunto" DESC
                LIMIT 1
            ) adj ON true
            WHERE COALESCE(tdr."Activo", true) = true
            AND tdr."IdTipoDocumentoRetiro" IN (1, 2, 4, 10, 15, 16, 17, 18)
            ORDER BY tdr."IdTipoDocumentoRetiro";
        """)

        documentos = db.execute(
            query_documentos,
            {"id_retiro_laboral": id_retiro_laboral}
        ).mappings().all()

        data = []

        for row in documentos:
            item = dict(row)
            item["Adjuntado"] = item.get("IdRetiroLaboralAdjunto") is not None
            data.append(item)

        query_entrevista = text("""
            SELECT
                "IdEntrevistaRetiro",
                "IdRetiroLaboral",
                "IdRegistroPersonal",
                "RutaPdf",
                "PdfGenerado",
                "FechaEnvio"
            FROM public."EntrevistaRetiro"
            WHERE "IdRegistroPersonal" = :id_registro_personal
              AND "IdRetiroLaboral" = :id_retiro_laboral
              AND COALESCE("PdfGenerado", false) = true
              AND "RutaPdf" IS NOT NULL
            ORDER BY "IdEntrevistaRetiro" DESC
            LIMIT 1;
        """)

        entrevista = db.execute(
            query_entrevista,
            {
                "id_registro_personal": id_registro_personal,
                "id_retiro_laboral": id_retiro_laboral
            }
        ).mappings().first()

        data.append({
            "IdTipoDocumentoRetiro": 999,
            "NombreDocumento": "Entrevista de retiro",
            "Descripcion": "Entrevista diligenciada por el trabajador.",
            "TipoActivo": True,
            "IdRetiroLaboralAdjunto": None,
            "IdEntrevistaRetiro": entrevista["IdEntrevistaRetiro"] if entrevista else None,
            "IdRetiroLaboral": entrevista["IdRetiroLaboral"] if entrevista else id_retiro_laboral,
            "NombreArchivo": "entrevista_retiro.pdf" if entrevista else None,
            "NombreArchivoOriginal": "entrevista_retiro.pdf" if entrevista else None,
            "RutaArchivo": entrevista["RutaPdf"] if entrevista else None,
            "ExtensionArchivo": ".pdf" if entrevista else None,
            "PesoArchivo": None,
            "Observacion": None,
            "OrigenArchivo": "ENTREVISTA",
            "MimeType": "application/pdf",
            "FechaCreacion": entrevista["FechaEnvio"] if entrevista else None,
            "FechaActualizacion": None,
            "Adjuntado": entrevista is not None
        })

        return {
            "success": True,
            "message": "Documentos de retiro consultados correctamente.",
            "data": data
        }

    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Error al consultar documentos de retiro para carpeta digital: {str(e)}"
        )

@router.get("/carpeta-digital/entrevista-retiro/{id_entrevista_retiro}/descargar")
def descargar_entrevista_retiro_carpeta_digital(
    id_entrevista_retiro: int,
    db: Session = Depends(get_db)
):
    try:
        query = text("""
            SELECT "RutaPdf"
            FROM public."EntrevistaRetiro"
            WHERE "IdEntrevistaRetiro" = :id_entrevista_retiro
              AND COALESCE("PdfGenerado", false) = true
              AND "RutaPdf" IS NOT NULL
            LIMIT 1;
        """)

        row = db.execute(
            query,
            {"id_entrevista_retiro": id_entrevista_retiro}
        ).mappings().first()

        if not row:
            raise HTTPException(status_code=404, detail="Entrevista de retiro no encontrada.")

        ruta_pdf = Path(row["RutaPdf"])

        if not ruta_pdf.exists():
            raise HTTPException(status_code=404, detail="El archivo PDF de entrevista no existe en el servidor.")

        return FileResponse(
            path=str(ruta_pdf),
            media_type="application/pdf",
            filename=f"entrevista_retiro_{id_entrevista_retiro}.pdf"
        )

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Error al descargar entrevista de retiro: {str(e)}"
        )