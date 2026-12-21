# ruff: noqa: B008

from datetime import date, datetime, time, timedelta
from typing import Optional
from datetime import timezone
from io import BytesIO

from fastapi import APIRouter, Depends, Form, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy import text
from sqlalchemy.orm import Session
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo

from infrastructure.db.deps import get_db
from infrastructure.security.role_guard import require_roles_ids


# ============================================================
# RQ - SELECCION
#
# Bandeja general de requisiciones recibidas por Seleccion.
# - REEMPLAZO y PERSONAL_NUEVO.
# - Consecutivo funcional RQ-GTH-#.
# - Tipificacion/SLA de Seleccion.
# - Fecha efectiva de recibido y dias habiles.
# - Festivos Colombia autogestionados por backend.
# - Candidatos vinculados y cobertura real por CONTRATADO (25).
# - KPI por candidato.
# - Observacion de rechazo de Contratacion.
# - NO USAR CASCADE.
# ============================================================

router = APIRouter(
    prefix="/api/seleccion/rq",
    tags=["Seleccion - RQ"],
)

ROL_SELECCION = 2
ROL_CONTRATACION = 3
require_seleccion_rq = require_roles_ids(ROL_SELECCION)
# Solo lectura de empresa asociada a una RQ: Seleccion y Contratacion.
require_consulta_empresa_rq = require_roles_ids(ROL_SELECCION, ROL_CONTRATACION)

TZ_COLOMBIA = timezone(timedelta(hours=-5), name="America/Bogota")
ESTADO_CONTRATADO = 25
ESTADO_DESISTE = 27
ESTADO_RECHAZADO = 28


# ============================================================
# HELPERS GENERALES
# ============================================================

def _usuario_actual(current) -> str:
    """
    Obtiene un texto trazable del usuario autenticado.

    Nunca convierte el objeto ORM Usuario completo a texto. Prioriza
    NombreUsuario y luego Usuario; además soporta estructuras anidadas
    que pueda devolver el guard de seguridad.
    """
    if current is None:
        return "SELECCION"

    claves = (
        "NombreUsuario",
        "Usuario",
        "nombre_usuario",
        "username",
        "usuario",
        "CorreoCorporativo",
        "Email",
        "email",
        "sub",
    )

    def _extraer(valor):
        if valor is None:
            return None

        if isinstance(valor, str):
            limpio = valor.strip()
            return limpio[:100] if limpio else None

        if isinstance(valor, dict):
            for clave in claves:
                dato = valor.get(clave)
                if isinstance(dato, str) and dato.strip():
                    return dato.strip()[:100]

                # El contexto autenticado puede traer el modelo ORM Usuario
                # dentro de una clave como "Usuario". En ese caso entramos al
                # objeto y extraemos NombreUsuario/Usuario, sin serializarlo.
                if dato is not None and dato is not valor:
                    encontrado = _extraer(dato)
                    if encontrado:
                        return encontrado

            for clave in ("current_user", "user", "usuario_actual", "usuario_obj"):
                anidado = valor.get(clave)
                if anidado is not None and anidado is not valor:
                    encontrado = _extraer(anidado)
                    if encontrado:
                        return encontrado
            return None

        for atributo in claves:
            dato = getattr(valor, atributo, None)
            if isinstance(dato, str) and dato.strip():
                return dato.strip()[:100]

        for atributo in ("current_user", "user", "usuario_actual", "usuario_obj"):
            anidado = getattr(valor, atributo, None)
            if anidado is not None and anidado is not valor:
                encontrado = _extraer(anidado)
                if encontrado:
                    return encontrado

        return None

    return _extraer(current) or "SELECCION"

def _a_fecha(valor) -> Optional[date]:
    if valor is None:
        return None
    if isinstance(valor, datetime):
        return valor.date()
    if isinstance(valor, date):
        return valor
    return date.fromisoformat(str(valor)[:10])


def _a_datetime_colombia(valor) -> Optional[datetime]:
    if valor is None:
        return None
    if isinstance(valor, date) and not isinstance(valor, datetime):
        return datetime.combine(valor, time.min, tzinfo=TZ_COLOMBIA)
    if not isinstance(valor, datetime):
        valor = datetime.fromisoformat(str(valor))
    if valor.tzinfo is None:
        return valor.replace(tzinfo=TZ_COLOMBIA)
    return valor.astimezone(TZ_COLOMBIA)


def _siguiente_lunes(fecha: date) -> date:
    """Ley Emiliani: traslada al lunes siguiente cuando no cae lunes."""
    return fecha + timedelta(days=(7 - fecha.weekday()) % 7)


def _festivos_colombia_calculados(anio: int) -> dict[date, str]:
    """
    Genera el calendario base de festivos nacionales de Colombia.

    La tabla FestivoColombia sigue siendo la fuente consultada por el sistema.
    Este calculo sirve para autoprovisionar un año que aun no exista.
    Si una norma futura agrega/cambia un festivo, el catalogo puede ajustarse
    sin cambiar el calculo de dias habiles de las RQ ya registradas.
    """
    # Calculo de Pascua (algoritmo de Meeus/Jones/Butcher).
    # Se implementa aqui para no depender del paquete externo python-dateutil.
    a = anio % 19
    b = anio // 100
    c = anio % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    mes_pascua = (h + l - 7 * m + 114) // 31
    dia_pascua = ((h + l - 7 * m + 114) % 31) + 1
    pascua = date(anio, mes_pascua, dia_pascua)

    festivos = {
        date(anio, 1, 1): "Año Nuevo",
        _siguiente_lunes(date(anio, 1, 6)): "Día de los Reyes Magos",
        _siguiente_lunes(date(anio, 3, 19)): "Día de San José",
        pascua - timedelta(days=3): "Jueves Santo",
        pascua - timedelta(days=2): "Viernes Santo",
        date(anio, 5, 1): "Día del Trabajo",
        _siguiente_lunes(pascua + timedelta(days=39)): "Ascensión del Señor",
        _siguiente_lunes(pascua + timedelta(days=60)): "Corpus Christi",
        _siguiente_lunes(pascua + timedelta(days=68)): "Sagrado Corazón de Jesús",
        _siguiente_lunes(date(anio, 6, 29)): "San Pedro y San Pablo",
        date(anio, 7, 20): "Día de la Independencia",
        date(anio, 8, 7): "Batalla de Boyacá",
        _siguiente_lunes(date(anio, 8, 15)): "Asunción de la Virgen",
        _siguiente_lunes(date(anio, 10, 12)): "Día de la Raza",
        _siguiente_lunes(date(anio, 11, 1)): "Todos los Santos",
        _siguiente_lunes(date(anio, 11, 11)): "Independencia de Cartagena",
        date(anio, 12, 8): "Inmaculada Concepción",
        date(anio, 12, 25): "Navidad",
    }
    return festivos


def _asegurar_festivos_anio(db: Session, anio: int) -> None:
    """Carga automaticamente el año si no existe ningun festivo para él."""
    existe = db.execute(
        text(
            """
            SELECT 1
            FROM public."FestivoColombia"
            WHERE "Fecha" >= :inicio
              AND "Fecha" < :fin
            LIMIT 1;
            """
        ),
        {"inicio": date(anio, 1, 1), "fin": date(anio + 1, 1, 1)},
    ).first()

    if existe:
        return

    for fecha_festivo, nombre in _festivos_colombia_calculados(anio).items():
        db.execute(
            text(
                """
                INSERT INTO public."FestivoColombia"
                    ("Fecha", "Nombre", "Activo", "UsuarioActualizacion")
                VALUES
                    (:fecha, :nombre, true, 'BACKEND_RQ_SELECCION')
                ON CONFLICT ("Fecha") DO NOTHING;
                """
            ),
            {"fecha": fecha_festivo, "nombre": nombre},
        )
    # La transacción pertenece al endpoint llamador; no liberar sus bloqueos aquí.


def _festivos_entre(db: Session, inicio: date, fin: date) -> set[date]:
    if fin < inicio:
        inicio, fin = fin, inicio

    for anio in range(inicio.year, fin.year + 1):
        _asegurar_festivos_anio(db, anio)

    rows = db.execute(
        text(
            """
            SELECT "Fecha"
            FROM public."FestivoColombia"
            WHERE COALESCE("Activo", true) = true
              AND "Fecha" BETWEEN :inicio AND :fin;
            """
        ),
        {"inicio": inicio, "fin": fin},
    ).all()
    return {_a_fecha(row[0]) for row in rows if row[0] is not None}


def _es_habil(fecha: date, festivos: set[date]) -> bool:
    return fecha.weekday() < 5 and fecha not in festivos


def _siguiente_dia_habil(fecha: date, festivos: set[date]) -> date:
    cursor = fecha
    while not _es_habil(cursor, festivos):
        cursor += timedelta(days=1)
    return cursor


def _fecha_recibido_seleccion(db: Session, fecha_envio) -> Optional[date]:
    """
    Regla acordada:
    - Día hábil hasta 12:00:00 -> mismo día.
    - Desde 12:01 -> siguiente día hábil.
    - Sábado/domingo/festivo -> siguiente día hábil.
    """
    dt = _a_datetime_colombia(fecha_envio)
    if dt is None:
        return None

    base = dt.date()
    festivos = _festivos_entre(db, base, base + timedelta(days=14))

    if not _es_habil(base, festivos):
        return _siguiente_dia_habil(base + timedelta(days=1), festivos)

    # La regla de negocio dice "hasta las 12:00" y "desde las 12:01".
    # Por ello, 12:00:xx se conserva en el mismo día; 12:01:00 en adelante avanza.
    if (dt.hour, dt.minute) <= (12, 0):
        return base

    return _siguiente_dia_habil(base + timedelta(days=1), festivos)


def _dias_habiles_inclusivos(db: Session, inicio: Optional[date], fin: Optional[date]) -> int:
    if inicio is None or fin is None or fin < inicio:
        return 0

    festivos = _festivos_entre(db, inicio, fin)
    total = 0
    cursor = inicio
    while cursor <= fin:
        if _es_habil(cursor, festivos):
            total += 1
        cursor += timedelta(days=1)
    return total


def _kpi_candidato(estado_id, dias_gestion: int, dias_maximos) -> Optional[str]:
    if dias_maximos is None:
        return None

    estado_id = int(estado_id) if estado_id is not None else None
    limite = int(dias_maximos)

    if estado_id in {ESTADO_DESISTE, ESTADO_RECHAZADO}:
        return "CANCELADA"

    if estado_id == ESTADO_CONTRATADO:
        return "CUMPLE" if dias_gestion <= limite else "NO CUMPLE"

    return "EN TIEMPO" if dias_gestion <= limite else "NO CUMPLE"


def _estado_bandeja_por_cobertura(cantidad_solicitada: int, candidatos: list[dict]) -> str:
    # Solo cubren la RQ los candidatos con vínculo ACTIVO y contratación válida.
    # Los históricos/inactivos se conservan para trazabilidad, pero no cubren.
    contratados = sum(1 for c in candidatos if c.get("CuentaComoCubierto"))
    activos_vinculados = sum(1 for c in candidatos if c.get("ActivoVinculacion"))

    if cantidad_solicitada > 0 and contratados >= cantidad_solicitada:
        return "CERRADO"
    if activos_vinculados > 0:
        return "EN_PROCESO"
    return "ABIERTO"


# ============================================================
# CONSULTA BASE RQ
# ============================================================

CONSULTA_BASE_RQ_SELECCION = """
    SELECT
        rq."IdRQOperaciones",
        rq."ConsecutivoRQ",
        rq."TipoRQ",
        rq."CantidadSolicitada",
        rq."EnviadoSeleccion",
        rq."FechaEnvioSeleccion",
        rq."IdRetiroLaboral",
        rq."IdPazYSalvo",
        rq."IdRegistroPersonal",
        rq."IdCliente",
        rq."IdEmpresaContratante",
        rq."IdUsuarioLider",
        rq."IdPerfilRQ",
        rq."TipoNotificacion",
        rq."FechaRetiro",
        rq."FechaUltimoDiaLaborado",
        rq."Observacion",
        rq."RequiereReemplazo",
        rq."Ciudad",
        rq."IdCiudad",
        rq."IdTipoContrato",
        rq."DuracionContratoMeses",
        rq."CargoAprobadoPlanta",
        rq."Turno",
        rq."MotivoVacante",
        rq."IdMotivoVacanteRQ",
        rq."ObservacionCliente",
        rq."FechaRegistro",
        rq."EstadoRQ",
        rq."EnviadoRRLL",
        rq."FechaEnvioRRLL",
        rq."FechaCreacion",
        rq."FechaActualizacion",
        rq."IdTipificacionRQSeleccion",

        trs."Nombre" AS "TipificacionSeleccion",
        trs."DiasMaximosGestion",

        rp."NumeroIdentificacion",
        NULLIF(
            TRIM(COALESCE(rp."Nombres", '') || ' ' || COALESCE(rp."Apellidos", '')),
            ''
        ) AS "NombreCompleto",

        c."Nombre" AS "NombreCliente",
        ec."Codigo" AS "CodigoEmpresaContratante",
        ec."Nombre" AS "NombreEmpresaContratante",
        rq."IdCargo",
        ca."NombreCargo",
        u."NombreUsuario" AS "NombreLider",
        prq."CodigoPerfil",
        prq."DescripcionPerfil",
        prq."Genero" AS "GeneroPerfil",
        prq."NivelEscolaridad" AS "NivelEscolaridadPerfil",
        prq."Observaciones" AS "ObservacionesPerfil",
        ciu."Nombre" AS "NombreCiudadCatalogo",
        COALESCE(NULLIF(TRIM(ciu."Nombre"), ''), NULLIF(TRIM(rq."Ciudad"), '')) AS "NombreCiudadFinal",
        tc."Descripcion" AS "TipoContrato",
        mvrq."Nombre" AS "NombreMotivoVacanteCatalogo",
        COALESCE(NULLIF(TRIM(mvrq."Nombre"), ''), NULLIF(TRIM(rq."MotivoVacante"), '')) AS "NombreMotivoVacanteFinal",
        rl."EstadoCasoRRLL",
        rl."FechaEnvioOperaciones",
        rl."FechaCreacion" AS "FechaCreacionRetiro",
        rl."MotivoCancelacion", rl."FechaCancelacion",
        rl."UsuarioCancelacion", rl."IdUsuarioCancelacion",
        rl."NombreUsuarioCancelacion"

    FROM public."RQOperaciones" rq
    LEFT JOIN public."RetiroLaboral" rl
        ON rl."IdRetiroLaboral" = rq."IdRetiroLaboral"
    LEFT JOIN public."RegistroPersonal" rp
        ON rp."IdRegistroPersonal" = rq."IdRegistroPersonal"
    INNER JOIN public."Cliente" c
        ON c."IdCliente" = rq."IdCliente"
    LEFT JOIN public."EmpresaContratante" ec
        ON ec."IdEmpresaContratante" = rq."IdEmpresaContratante"
    INNER JOIN public."Usuario" u
        ON u."IdUsuario" = rq."IdUsuarioLider"
    LEFT JOIN public."PerfilRQ" prq
        ON prq."IdPerfilRQ" = rq."IdPerfilRQ"
    LEFT JOIN public."Cargo" ca
        ON ca."IdCargo" = rq."IdCargo"
    LEFT JOIN public."Ciudad" ciu
        ON ciu."IdCiudad" = rq."IdCiudad"
    LEFT JOIN public."TipoContrato" tc
        ON tc."IdTipoContrato" = rq."IdTipoContrato"
    LEFT JOIN public."MotivoVacanteRQ" mvrq
        ON mvrq."IdMotivoVacanteRQ" = rq."IdMotivoVacanteRQ"
    LEFT JOIN public."TipificacionRQSeleccion" trs
        ON trs."IdTipificacionRQSeleccion" = rq."IdTipificacionRQSeleccion"
"""


def _consultar_candidatos(db: Session, id_rq_operaciones: int, fecha_recibido: Optional[date], dias_maximos) -> list[dict]:
    rows = db.execute(
        text(
            """
            SELECT
                rc."IdRQCandidato",
                rc."IdRegistroPersonal",
                rc."Activo" AS "ActivoVinculacion",
                rc."FechaVinculacion",
                rc."UsuarioVinculacion",
                rc."Salario",
                CASE WHEN COALESCE(rc."Activo", true) = true
                     THEN rq_empresa."IdEmpresaContratante" ELSE NULL END AS "IdEmpresaContratante",
                CASE WHEN COALESCE(rc."Activo", true) = true
                     THEN ec_empresa."Codigo" ELSE NULL END AS "CodigoEmpresaContratante",
                CASE WHEN COALESCE(rc."Activo", true) = true
                     THEN ec_empresa."Nombre" ELSE NULL END AS "NombreEmpresaContratante",
                rp."NumeroIdentificacion",
                NULLIF(TRIM(COALESCE(rp."Nombres", '') || ' ' || COALESCE(rp."Apellidos", '')), '') AS "NombreCompleto",
                rp."IdEstadoProceso",
                ep."Nombre" AS "EstadoProceso",
                cb."FechaIngreso",
                hent."FechaEntregaContratacion",
                hc."FechaContratado",
                hcan."FechaCancelacion",
                ore."ObservacionesRechazo",
                ore."FechaRechazo"
            FROM public."RQCandidato" rc
            INNER JOIN public."RQOperaciones" rq_empresa
                ON rq_empresa."IdRQOperaciones" = rc."IdRQOperaciones"
            LEFT JOIN public."EmpresaContratante" ec_empresa
                ON ec_empresa."IdEmpresaContratante" = rq_empresa."IdEmpresaContratante"
            INNER JOIN public."RegistroPersonal" rp
                ON rp."IdRegistroPersonal" = rc."IdRegistroPersonal"
            LEFT JOIN public."EstadoProceso" ep
                ON ep."IdEstadoProceso" = rp."IdEstadoProceso"
            LEFT JOIN LATERAL (
                SELECT cb1."FechaIngreso"
                FROM public."ContratacionBasica" cb1
                WHERE cb1."IdRegistroPersonal" = rp."IdRegistroPersonal"
                ORDER BY cb1."IdContratacionBasica" DESC
                LIMIT 1
            ) cb ON true
            LEFT JOIN LATERAL (
                SELECT (h."FechaMovimiento" AT TIME ZONE 'America/Bogota')::date AS "FechaEntregaContratacion"
                FROM public."HistorialEstadoContratacion" h
                WHERE h."IdRegistroPersonal" = rp."IdRegistroPersonal"
                  AND h."EstadoNuevo" = 24
                ORDER BY h."FechaMovimiento" DESC, h."IdHistorialEstadoContratacion" DESC
                LIMIT 1
            ) hent ON true
            LEFT JOIN LATERAL (
                SELECT (h."FechaMovimiento" AT TIME ZONE 'America/Bogota')::date AS "FechaContratado"
                FROM public."HistorialEstadoContratacion" h
                WHERE h."IdRegistroPersonal" = rp."IdRegistroPersonal"
                  AND h."EstadoNuevo" = 25
                  AND h."FechaMovimiento" >= rc."FechaVinculacion"
                  AND NOT EXISTS (
                      SELECT 1
                      FROM public."RQCandidato" rc_posterior
                      WHERE rc_posterior."IdRegistroPersonal" = rc."IdRegistroPersonal"
                        AND rc_posterior."IdRQOperaciones" <> rc."IdRQOperaciones"
                        AND rc_posterior."FechaVinculacion" > rc."FechaVinculacion"
                        AND rc_posterior."FechaVinculacion" <= h."FechaMovimiento"
                  )
                ORDER BY h."FechaMovimiento" DESC, h."IdHistorialEstadoContratacion" DESC
                LIMIT 1
            ) hc ON true
            LEFT JOIN LATERAL (
                SELECT (h."FechaMovimiento" AT TIME ZONE 'America/Bogota')::date AS "FechaCancelacion"
                FROM public."HistorialEstadoContratacion" h
                WHERE h."IdRegistroPersonal" = rp."IdRegistroPersonal"
                  AND h."EstadoNuevo" IN (27, 28)
                ORDER BY h."FechaMovimiento" DESC, h."IdHistorialEstadoContratacion" DESC
                LIMIT 1
            ) hcan ON true
            LEFT JOIN LATERAL (
                SELECT o."ObservacionesRechazo", o."FechaRechazo"
                FROM public."ObsRechazoContratacion" o
                WHERE o."IdRegistroPersonal" = rp."IdRegistroPersonal"
                ORDER BY o."FechaRechazo" DESC, o."IdObsRechazoContratacion" DESC
                LIMIT 1
            ) ore ON true
            WHERE rc."IdRQOperaciones" = :id_rq_operaciones
            ORDER BY rc."FechaVinculacion" ASC, rc."IdRQCandidato" ASC;
            """
        ),
        {"id_rq_operaciones": id_rq_operaciones},
    ).mappings().all()

    hoy = datetime.now(TZ_COLOMBIA).date()
    candidatos = []

    for row in rows:
        estado_id = int(row["IdEstadoProceso"]) if row["IdEstadoProceso"] is not None else None
        fecha_contratado = _a_fecha(row["FechaContratado"])
        fecha_cancelacion = _a_fecha(row["FechaCancelacion"])
        fecha_rechazo = _a_fecha(row["FechaRechazo"])

        if estado_id == ESTADO_CONTRATADO and fecha_contratado:
            fecha_fin_kpi = fecha_contratado
        elif estado_id == ESTADO_DESISTE and fecha_cancelacion:
            # Selección registra el paso real a 27 en HistorialEstadoContratacion.
            # Esa fecha congela los días de gestión del candidato desistido.
            fecha_fin_kpi = fecha_cancelacion
        elif estado_id == ESTADO_RECHAZADO:
            # Contratación conserva FechaRechazo en ObsRechazoContratacion.
            # Si no existiera, usamos como respaldo el historial del estado 28.
            fecha_fin_kpi = fecha_rechazo or fecha_cancelacion or hoy
        else:
            fecha_fin_kpi = hoy

        # La contratación pertenece a esta RQ únicamente si el lateral hc encontró
        # una transición real a CONTRATADO (25) posterior a FechaVinculacion.
        # No se compara contra FechaRecibidoSeleccion: una RQ enviada después de
        # las 12:00 puede tener fecha efectiva del siguiente día hábil, aunque
        # Selección haya vinculado y Contratación haya contratado al candidato
        # el mismo día del envío. La protección contra contrataciones históricas
        # ya está garantizada por h.FechaMovimiento >= rc.FechaVinculacion y por
        # la exclusión de vínculos posteriores a otra RQ dentro del lateral hc.
        contratacion_temporalmente_valida = bool(
            estado_id == ESTADO_CONTRATADO
            and fecha_contratado is not None
        )

        if estado_id == ESTADO_CONTRATADO and not contratacion_temporalmente_valida:
            dias_gestion = None
            kpi = None
        else:
            dias_gestion = _dias_habiles_inclusivos(db, fecha_recibido, fecha_fin_kpi)
            kpi = _kpi_candidato(estado_id, dias_gestion, dias_maximos)

        activo_vinculacion = bool(row["ActivoVinculacion"])
        cuenta_como_cubierto = bool(
            activo_vinculacion and contratacion_temporalmente_valida
        )

        candidatos.append({
            "IdRQCandidato": int(row["IdRQCandidato"]),
            "IdRegistroPersonal": int(row["IdRegistroPersonal"]),
            "ActivoVinculacion": activo_vinculacion,
            "FechaVinculacion": row["FechaVinculacion"],
            "UsuarioVinculacion": row["UsuarioVinculacion"],
            "Salario": float(row["Salario"]) if row["Salario"] is not None else None,
            "IdEmpresaContratante": int(row["IdEmpresaContratante"]) if row["IdEmpresaContratante"] is not None else None,
            "CodigoEmpresaContratante": row["CodigoEmpresaContratante"],
            "NombreEmpresaContratante": row["NombreEmpresaContratante"],
            "NumeroIdentificacion": row["NumeroIdentificacion"],
            "NombreCompleto": row["NombreCompleto"],
            "IdEstadoProceso": estado_id,
            "EstadoProceso": row["EstadoProceso"],
            # Columna L: fecha en que Selección avanza el candidato a Contratación (estado 24).
            "FechaEntregaContratacion": _a_fecha(row["FechaEntregaContratacion"]),
            # Columna T: fecha de ingreso registrada en ContratacionBasica.
            "FechaIngreso": _a_fecha(row["FechaIngreso"]),
            # Se conserva para cobertura/KPI: transición real a CONTRATADO (estado 25).
            "FechaContratado": fecha_contratado,
            "ObservacionContratacion": row["ObservacionesRechazo"],
            "FechaRechazo": row["FechaRechazo"],
            "FechaCancelacion": fecha_cancelacion,
            "DiasGestion": dias_gestion,
            "KPI": kpi,
            "CuentaComoCubierto": cuenta_como_cubierto,
        })

    return candidatos


def _serializar_rq_seleccion(db: Session, row, incluir_candidatos: bool = True) -> dict:
    id_rq = int(row["IdRQOperaciones"])
    cantidad_solicitada = int(row["CantidadSolicitada"] or 1)
    consecutivo = int(row["ConsecutivoRQ"]) if row["ConsecutivoRQ"] is not None else None
    fecha_recibido = _fecha_recibido_seleccion(db, row["FechaEnvioSeleccion"])
    dias_maximos = int(row["DiasMaximosGestion"]) if row["DiasMaximosGestion"] is not None else None

    candidatos = _consultar_candidatos(db, id_rq, fecha_recibido, dias_maximos) if incluir_candidatos else []
    cantidad_contratados = sum(1 for c in candidatos if c["CuentaComoCubierto"])
    cantidad_pendientes = max(cantidad_solicitada - cantidad_contratados, 0)
    estado_bandeja = _estado_bandeja_por_cobertura(cantidad_solicitada, candidatos)

    cancelada = row["EstadoRQ"] == "CANCELADO" or row["EstadoCasoRRLL"] == "CANCELADO"
    if cancelada:
        estado_bandeja = "CANCELADO"
        cantidad_pendientes = 0
        cantidad_contratados = 0
    hoy = datetime.now(TZ_COLOMBIA).date()

    # Días en proceso de la RQ:
    # - ABIERTO / EN_PROCESO: cuenta desde el recibido efectivo en Selección hasta hoy.
    # - CERRADO: se congela en la fecha en que se completó la cobertura real.
    #   Si la RQ requiere varios cupos, corresponde a la contratación del último
    #   candidato que completa la cantidad solicitada.
    fechas_cobertura = sorted(
        [
            _a_fecha(c.get("FechaContratado"))
            for c in candidatos
            if c.get("CuentaComoCubierto") and c.get("FechaContratado") is not None
        ]
    )

    if estado_bandeja == "CERRADO" and len(fechas_cobertura) >= cantidad_solicitada:
        fecha_cierre_cobertura = fechas_cobertura[cantidad_solicitada - 1]
        fecha_fin_gestion_rq = fecha_cierre_cobertura
    else:
        fecha_cierre_cobertura = None
        fecha_fin_gestion_rq = hoy

    if cancelada:
        fecha_fin_gestion_rq = _a_datetime_colombia(row["FechaCancelacion"])
        fecha_fin_gestion_rq = fecha_fin_gestion_rq.date() if fecha_fin_gestion_rq else None
    dias_gestion_rq = _dias_habiles_inclusivos(
        db,
        fecha_recibido,
        fecha_fin_gestion_rq,
    )

    return {
        "IdRQOperaciones": id_rq,
        "ConsecutivoRQ": consecutivo,
        "CodigoRQ": f"RQ-GTH-{consecutivo}" if consecutivo is not None else None,
        "TipoRQ": row["TipoRQ"],
        "EstadoBandeja": estado_bandeja,
        "EstadoRQ": row["EstadoRQ"],
        "CantidadSolicitada": cantidad_solicitada,
        "CantidadContratados": cantidad_contratados,
        "CantidadPendientes": cantidad_pendientes,
        "CoberturaCompleta": not cancelada and cantidad_contratados >= cantidad_solicitada,
        "EnviadoSeleccion": bool(row["EnviadoSeleccion"]),
        "FechaEnvioSeleccion": row["FechaEnvioSeleccion"],
        "FechaRecibidoSeleccion": fecha_recibido,
        "DiasGestionRQ": dias_gestion_rq,
        "FechaCierreCobertura": fecha_cierre_cobertura,

        "IdTipificacionRQSeleccion": (
            int(row["IdTipificacionRQSeleccion"])
            if row["IdTipificacionRQSeleccion"] is not None else None
        ),
        "TipificacionSeleccion": row["TipificacionSeleccion"],
        "DiasMaximosGestion": dias_maximos,

        "IdRetiroLaboral": int(row["IdRetiroLaboral"]) if row["IdRetiroLaboral"] is not None else None,
        "IdPazYSalvo": int(row["IdPazYSalvo"]) if row["IdPazYSalvo"] is not None else None,
        "IdRegistroPersonal": int(row["IdRegistroPersonal"]) if row["IdRegistroPersonal"] is not None else None,
        "NumeroIdentificacion": row["NumeroIdentificacion"],
        "NombreCompleto": row["NombreCompleto"],
        "IdCliente": int(row["IdCliente"]) if row["IdCliente"] is not None else None,
        "NombreCliente": row["NombreCliente"],
        "IdEmpresaContratante": int(row["IdEmpresaContratante"]) if row["IdEmpresaContratante"] is not None else None,
        "CodigoEmpresaContratante": row["CodigoEmpresaContratante"],
        "NombreEmpresaContratante": row["NombreEmpresaContratante"],
        "IdCargo": int(row["IdCargo"]) if row["IdCargo"] is not None else None,
        "NombreCargo": row["NombreCargo"],
        "IdUsuarioLider": str(row["IdUsuarioLider"]) if row["IdUsuarioLider"] is not None else None,
        "NombreLider": row["NombreLider"],
        "IdPerfilRQ": int(row["IdPerfilRQ"]) if row["IdPerfilRQ"] is not None else None,
        "CodigoPerfil": row["CodigoPerfil"],
        "DescripcionPerfil": row["DescripcionPerfil"],
        "GeneroPerfil": row["GeneroPerfil"],
        "NivelEscolaridadPerfil": row["NivelEscolaridadPerfil"],
        "ObservacionesPerfil": row["ObservacionesPerfil"],
        "TipoNotificacion": row["TipoNotificacion"],
        "FechaRetiro": row["FechaRetiro"],
        "FechaUltimoDiaLaborado": row["FechaUltimoDiaLaborado"],
        "Observacion": row["Observacion"],
        "RequiereReemplazo": bool(row["RequiereReemplazo"]),
        "IdCiudad": int(row["IdCiudad"]) if row["IdCiudad"] is not None else None,
        "Ciudad": row["NombreCiudadFinal"],
        "IdTipoContrato": int(row["IdTipoContrato"]) if row["IdTipoContrato"] is not None else None,
        "DuracionContratoMeses": row["DuracionContratoMeses"],
        "TipoContrato": row["TipoContrato"],
        "CargoAprobadoPlanta": row["CargoAprobadoPlanta"],
        "Turno": row["Turno"],
        "IdMotivoVacanteRQ": int(row["IdMotivoVacanteRQ"]) if row["IdMotivoVacanteRQ"] is not None else None,
        "MotivoVacante": row["NombreMotivoVacanteFinal"],
        "ObservacionCliente": row["ObservacionCliente"],
        "FechaRegistro": row["FechaRegistro"],
        "EnviadoRRLL": bool(row["EnviadoRRLL"]),
        "FechaEnvioRRLL": row["FechaEnvioRRLL"],
        "EstadoCasoRRLL": row["EstadoCasoRRLL"],
        "FechaEnvioOperaciones": row["FechaEnvioOperaciones"],
        "FechaCreacion": row["FechaCreacion"],
        "FechaActualizacion": row["FechaActualizacion"],
        "FechaCreacionRetiro": row["FechaCreacionRetiro"],
        "MotivoCancelacion": row["MotivoCancelacion"],
        "FechaCancelacion": row["FechaCancelacion"],
        "UsuarioCancelacion": row["UsuarioCancelacion"],
        "IdUsuarioCancelacion": str(row["IdUsuarioCancelacion"]) if row["IdUsuarioCancelacion"] else None,
        "NombreUsuarioCancelacion": row["NombreUsuarioCancelacion"] or row["UsuarioCancelacion"],
        "Candidatos": candidatos,
    }


def _obtener_rq_row(db: Session, id_rq_operaciones: int):
    return db.execute(
        text(
            CONSULTA_BASE_RQ_SELECCION
            + """
            WHERE rq."IdRQOperaciones" = :id_rq_operaciones
              AND (COALESCE(rq."Activo", true) = true OR rq."EstadoRQ" = 'CANCELADO')
              AND COALESCE(rq."EnviadoSeleccion", false) = true
              AND rq."FechaEnvioSeleccion" IS NOT NULL
              AND NULLIF(TRIM(COALESCE(rq."TipoRQ", '')), '') IS NOT NULL
            LIMIT 1;
            """
        ),
        {"id_rq_operaciones": id_rq_operaciones},
    ).mappings().first()


def _validar_rq(db: Session, id_rq_operaciones: int, *, solo_consulta: bool = False):
    if not solo_consulta:
        # Serializar las escrituras con la cancelación de Operaciones.
        db.execute(text('SELECT "IdRQOperaciones" FROM public."RQOperaciones" WHERE "IdRQOperaciones" = :id FOR UPDATE'), {"id": id_rq_operaciones})
    row = _obtener_rq_row(db, id_rq_operaciones)
    if not row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="La RQ no existe o todavía no ha sido enviada formalmente a Selección.",
        )
    if not solo_consulta and (row["EstadoRQ"] == "CANCELADO" or row["EstadoCasoRRLL"] == "CANCELADO"):
        raise HTTPException(status_code=409, detail="La RQ está cancelada y solo permite consulta.")
    return row



def _pdf_contiene_logo_empresa(lector, imagen) -> bool:
    """Reconoce el logo existente por pixeles, no por nombre o dimensiones solas."""
    from PIL import Image, ImageChops, ImageStat

    referencia = Image.frombytes("RGB", imagen.getSize(), imagen.getRGBData())
    for pagina in lector.pages:
        for recurso in pagina.images:
            candidata = recurso.image
            if candidata is None or candidata.size != referencia.size:
                continue
            diferencia = ImageChops.difference(candidata.convert("RGB"), referencia)
            # Tolera una recompresion JPEG leve del generador HTML.
            if max(ImageStat.Stat(diferencia).rms) <= 5.0:
                return True
    return False


def _actualizar_logos_documentos_primer_ciclo(db: Session, id_registro: int,
                                               id_ciclo: int, id_empresa: int) -> None:
    """Actualiza presentacion de PDFs iniciales sin reconstruir su contenido.

    Conserva el PDF fuente como adjunto interno. No confirma la transaccion.
    Solo se invoca al asignar por primera vez la empresa de un ciclo NUEVO.
    """
    from pathlib import Path
    from pypdf import PdfReader, PdfWriter, Transformation
    from reportlab.pdfgen import canvas
    from reportlab.lib.utils import ImageReader

    params = {"persona": id_registro, "ciclo": id_ciclo, "empresa": id_empresa}
    permitido = db.execute(text('''
        SELECT 1 FROM public."VinculacionLaboral" v
        WHERE v."IdVinculacionLaboral" = :ciclo
          AND v."IdRegistroPersonal" = :persona
          AND v."IdEmpresaContratante" = :empresa
          AND v."NumeroCiclo" = 1 AND v."TipoVinculacion" = 'NUEVO'
          AND v."EstadoVinculacion" = 'EN_PROCESO'
          AND NOT EXISTS (SELECT 1 FROM public."VinculacionLaboral" x
              WHERE x."IdRegistroPersonal" = :persona
                AND x."IdVinculacionLaboral" <> :ciclo)
          AND (
              NOT EXISTS (SELECT 1 FROM public."ContratacionBasica"
                  WHERE "IdRegistroPersonal" = :persona)
              OR (
                  EXISTS (SELECT 1 FROM public."RegistroPersonal"
                      WHERE "IdRegistroPersonal" = :persona AND "IdEstadoProceso" = 24)
                  AND (
                      EXISTS (SELECT 1 FROM public."DatosSeleccion"
                          WHERE "IdRegistroPersonal" = :persona AND "IdVinculacionLaboral" IS NULL)
                      OR EXISTS (
                          SELECT 1 FROM public."RelacionTipoDocumentacion" r
                          JOIN public."Documentos" d ON d."IdDocumento" = r."IdDocumento"
                          WHERE r."IdRegistroPersonal" = :persona
                            AND r."IdVinculacionLaboral" IS NULL
                            AND d."IdTipoDocumentacion" IN (67, 68, 73)
                      )
                  )
              )
          )
          AND NOT EXISTS (SELECT 1 FROM public."HistorialEstadoContratacion"
              WHERE "IdRegistroPersonal" = :persona
                AND ("EstadoNuevo" = 25 OR "EstadoAnterior" = 25))
          AND NOT EXISTS (SELECT 1 FROM public."RetiroLaboral"
              WHERE "IdRegistroPersonal" = :persona)
          AND NOT EXISTS (SELECT 1 FROM public."RegistroPersonal"
              WHERE "IdRegistroPersonal" = :persona AND "FechaIngresoHistorica" IS NOT NULL)
    '''), params).first()
    if not permitido:
        return
    duplicados = db.execute(text('''
        SELECT d."IdTipoDocumentacion"
        FROM public."RelacionTipoDocumentacion" r
        JOIN public."Documentos" d ON d."IdDocumento" = r."IdDocumento"
        WHERE r."IdRegistroPersonal" = :persona
          AND (r."IdVinculacionLaboral" IS NULL OR r."IdVinculacionLaboral" = :ciclo)
          AND d."IdTipoDocumentacion" IN (67, 68, 73)
        GROUP BY d."IdTipoDocumentacion" HAVING COUNT(*) > 1
    '''), params).first()
    if duplicados:
        raise HTTPException(409, "Documentos de Seleccion duplicados; requiere revision.")
    # Adoptar únicamente un borrador inequívoco de DatosSeleccion.
    # El guard anterior excluye reintegros, migrados e históricos.
    datos = db.execute(text('''
        SELECT "IdDatosSeleccion", "IdVinculacionLaboral",
               "ContextoAcademicoSeleccion", "ContextoLaboralSeleccion"
        FROM public."DatosSeleccion"
        WHERE "IdRegistroPersonal" = :persona
        ORDER BY "IdDatosSeleccion" FOR UPDATE
    '''), params).mappings().all()
    neutros = [d for d in datos if d["IdVinculacionLaboral"] is None]
    if neutros:
        if len(datos) != 1:
            raise HTTPException(409, "Datos de Seleccion ambiguos; requiere revision antes de asociar el ciclo.")
        db.execute(text('''
            UPDATE public."VinculacionLaboral"
            SET "ContextoAcademicoSeleccion" = COALESCE(
                    NULLIF(BTRIM("ContextoAcademicoSeleccion"), ''), :academico),
                "ContextoLaboralSeleccion" = COALESCE(
                    NULLIF(BTRIM("ContextoLaboralSeleccion"), ''), :laboral)
            WHERE "IdVinculacionLaboral" = :ciclo
              AND "IdRegistroPersonal" = :persona
        '''), {**params, "academico": neutros[0]["ContextoAcademicoSeleccion"],
                         "laboral": neutros[0]["ContextoLaboralSeleccion"]})
        db.execute(text('''
            UPDATE public."DatosSeleccion"
            SET "IdVinculacionLaboral" = :ciclo
            WHERE "IdDatosSeleccion" = :dato
              AND "IdRegistroPersonal" = :persona
              AND "IdVinculacionLaboral" IS NULL
        '''), {**params, "dato": neutros[0]["IdDatosSeleccion"]})
    # Asociar datos previos solo al primer ciclo NUEVO sin antecedentes.
    # Los registros dependientes conservan sus identificadores originales.
    for tabla in ("EntrevistaCandidato", "ExperienciaLaboral", "Referencia"):
        db.execute(text(f'''
            UPDATE public."{tabla}"
            SET "IdVinculacionLaboral" = :ciclo
            WHERE "IdRegistroPersonal" = :persona
              AND "IdVinculacionLaboral" IS NULL
        '''), params)
    db.execute(text('''
        UPDATE public."RelacionTipoDocumentacion" r
        SET "IdVinculacionLaboral" = :ciclo
        FROM public."Documentos" d
        WHERE d."IdDocumento" = r."IdDocumento"
          AND r."IdRegistroPersonal" = :persona
          AND r."IdVinculacionLaboral" IS NULL
          AND d."IdTipoDocumentacion" IN (67, 68, 73)
    '''), params)
    docs = db.execute(text('''
        SELECT d."IdDocumento", d."IdTipoDocumentacion", d."DocumentoCargado"
        FROM public."RelacionTipoDocumentacion" r
        JOIN public."Documentos" d ON d."IdDocumento" = r."IdDocumento"
        WHERE r."IdRegistroPersonal" = :persona AND r."IdVinculacionLaboral" = :ciclo
          AND d."IdTipoDocumentacion" IN (67,68,73)
        ORDER BY d."IdDocumento" FOR UPDATE OF d
    '''), params).mappings().all()
    if not docs:
        return
    tipos = [d["IdTipoDocumentacion"] for d in docs]
    if len(tipos) != len(set(tipos)):
        raise HTTPException(409, "Documentos de Seleccion duplicados en el primer ciclo.")
    logo = db.execute(text('''
        SELECT "Logo" FROM public."EmpresaContratante"
        WHERE "IdEmpresaContratante" = :empresa AND "Activo" = TRUE
    '''), params).scalar()
    if not logo:
        raise HTTPException(409, "La empresa contratante no tiene logotipo configurado.")
    try:
        imagen = ImageReader(str(Path(__file__).resolve().parents[2] / logo))
        iw, ih = imagen.getSize()
        for doc in docs:
            id_doc = doc["IdDocumento"]
            cantidad = db.execute(text('''
                SELECT COUNT(*) FROM public."RelacionTipoDocumentacion"
                WHERE "IdDocumento" = :documento
            '''), {"documento": id_doc}).scalar_one()
            if cantidad != 1:
                raise HTTPException(409, "Documento compartido por varias relaciones; no se modifico.")
            original = bytes(doc["DocumentoCargado"] or b"")
            lector = PdfReader(BytesIO(original), strict=True)
            if lector.is_encrypted or not lector.pages:
                raise ValueError("PDF cifrado o vacio")
            if any(f.get("/FT") == "/Sig" for f in (lector.get_fields() or {}).values()):
                raise ValueError("PDF con firma digital; requiere tratamiento especial")
            marca_empresa = (lector.metadata or {}).get("/ALPSeleccionEmpresa")
            if marca_empresa == str(id_empresa):
                continue
            if marca_empresa and marca_empresa != str(id_empresa):
                raise ValueError("PDF marcado para otra empresa; requiere revision")
            if lector.attachments:
                # Los PDF producidos por la version anterior ya tienen logo.
                # No superponer otro ni modificar adjuntos desconocidos.
                if (not marca_empresa and
                        set(lector.attachments.keys()) == {"original_sin_modificar.pdf"}):
                    continue
                raise ValueError("PDF con adjuntos previos o empresa diferente; requiere revision")
            # Compatibilidad con PDFs anteriores sin marca: si el logo de
            # esta empresa ya existe, conservar los bytes y la presentacion.
            if _pdf_contiene_logo_empresa(lector, imagen):
                continue
            escritor = PdfWriter()
            for pagina in lector.pages:
                anotaciones = pagina.get("/Annots")
                if anotaciones:
                    for referencia in anotaciones.get_object():
                        anotacion = referencia.get_object()
                        subtipo = str(anotacion.get("/Subtype", ""))
                        if subtipo != "/Link":
                            raise ValueError(
                                f"PDF con anotacion no admitida: {subtipo}"
                            )
                if pagina.rotation:
                    pagina.transfer_rotation_to_content()
                caja = pagina.cropbox
                ancho, alto = float(caja.width), float(caja.height)
                if ancho <= 0 or alto <= 100:
                    raise ValueError("Dimensiones de PDF invalidas")
                # Ajuste visual: logo mayor y aprovechamiento del espacio superior.
                # Se conserva toda la pagina original y su copia adjunta.
                es_alp = int(id_empresa) == 1
                franja = 90.0 if es_alp else 66.0
                escala = (alto - franja) / alto
                # El tratamiento tiene un encabezado original amplio. Subir
                # el contenido solo dentro de la franja reservada, sin recortarlo.
                if int(doc["IdTipoDocumentacion"]) == 73:
                    franja = 0.0 if es_alp else 20.0
                    escala = (alto - franja) / alto
                    # El logo se ubica en el espacio blanco original; validar en QA.

                destino = escritor.add_blank_page(width=ancho, height=alto)
                transformacion = (Transformation()
                    .translate(-float(caja.left), -float(caja.bottom))
                    .scale(escala)
                    .translate((ancho - ancho * escala) / 2, 0))
                destino.merge_transformed_page(pagina, transformacion)
                capa = BytesIO()
                lienzo = canvas.Canvas(capa, pagesize=(ancho, alto))
                # ALP: ampliar el logo sin deformarlo; MI conserva su formato.
                ancho_logo = 287.0 if es_alp else 205.0
                alto_logo = 72.8 if es_alp else 52.0
                factor = min(ancho_logo / iw, alto_logo / ih, (ancho - 48.0) / iw)
                lienzo.drawImage(imagen, 24, alto - 8 - ih * factor,
                                 width=iw * factor, height=ih * factor, mask="auto")
                lienzo.save()
                capa.seek(0)
                destino.merge_page(PdfReader(capa).pages[0])
            escritor.add_metadata({"/ALPSeleccionEmpresa": str(id_empresa)})
            escritor.add_attachment("original_sin_modificar.pdf", original)
            salida = BytesIO()
            escritor.write(salida)
            actualizado = salida.getvalue()
            verificacion = PdfReader(BytesIO(actualizado))
            if len(verificacion.pages) != len(lector.pages):
                raise ValueError("Cambio inesperado de paginas")
            if verificacion.attachments["original_sin_modificar.pdf"][0] != original:
                raise ValueError("No se conservo el original")
            db.execute(text('''
                UPDATE public."Documentos" SET "DocumentoCargado" = :pdf
                WHERE "IdDocumento" = :documento
            '''), {"pdf": actualizado, "documento": id_doc})
    except HTTPException:
        raise
    except Exception as exc:
        import traceback
        traceback.print_exc()
        raise HTTPException(409, "No fue posible actualizar los PDF de Seleccion de forma segura. Se revirtio la asignacion.") from exc


def _asegurar_vinculacion_inicial_rq(
    db: Session,
    id_registro_personal: int,
    rq,
    usuario: str,
    salario: Optional[float] = None,
) -> dict:
    """Inicia el ciclo NUEVO/EN_PROCESO para un aspirante sin historia laboral.

    REEMPLAZO y PERSONAL_NUEVO describen la requisicion; ambos pueden
    originar un ingreso laboral NUEVO. El registro personal debe estar
    bloqueado FOR UPDATE por el endpoint que llama a este helper.

    No activa el trabajador, no crea reintegros y no reescribe historicos.
    La operacion participa de la transaccion del endpoint llamador.
    """
    tipo_rq = str(rq["TipoRQ"] or "").strip().upper()
    if tipo_rq not in {"REEMPLAZO", "PERSONAL_NUEVO"}:
        return {"accion": "TIPO_RQ_NO_APLICA", "IdVinculacionLaboral": None}

    id_empresa = rq["IdEmpresaContratante"]
    if id_empresa is None:
        raise HTTPException(
            status_code=409,
            detail="La RQ debe tener una empresa contratante definida.",
        )
    id_empresa = int(id_empresa)

    empresa_activa = db.execute(
        text("""
            SELECT 1
            FROM public."EmpresaContratante"
            WHERE "IdEmpresaContratante" = :id_empresa
              AND "Activo" = TRUE
            LIMIT 1;
        """),
        {"id_empresa": id_empresa},
    ).first()
    if not empresa_activa:
        raise HTTPException(
            status_code=409,
            detail="La empresa contratante de la RQ no existe o no esta activa.",
        )

    ultimo_ciclo = db.execute(
        text("""
            SELECT "IdVinculacionLaboral", "NumeroCiclo",
                   "TipoVinculacion", "EstadoVinculacion",
                   "IdEmpresaContratante"
            FROM public."VinculacionLaboral"
            WHERE "IdRegistroPersonal" = :id_registro
            ORDER BY "NumeroCiclo" DESC, "IdVinculacionLaboral" DESC
            LIMIT 1
            FOR UPDATE;
        """),
        {"id_registro": id_registro_personal},
    ).mappings().first()

    if ultimo_ciclo:
        id_vinculacion = int(ultimo_ciclo["IdVinculacionLaboral"])
        estado = str(ultimo_ciclo["EstadoVinculacion"] or "").upper()
        tipo = str(ultimo_ciclo["TipoVinculacion"] or "").upper()
        empresa_actual = ultimo_ciclo["IdEmpresaContratante"]

        if estado == "EN_PROCESO":
            if empresa_actual is not None and int(empresa_actual) != id_empresa:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Ya existe un ciclo laboral EN_PROCESO con otra empresa. "
                        "Revise su origen antes de cambiar la RQ; no se sobreescribio."
                    ),
                )
            # Los reintegros tienen su propio ciclo; no se convierten en NUEVO.
            if tipo != "NUEVO":
                return {
                    "accion": "CICLO_NO_NUEVO_EXISTENTE_NO_MODIFICADO",
                    "IdVinculacionLaboral": id_vinculacion,
                }
            if empresa_actual is None:
                db.execute(
                    text("""
                        UPDATE public."VinculacionLaboral"
                        SET "IdEmpresaContratante" = :id_empresa,
                            "FechaActualizacion" = NOW(),
                            "UsuarioActualizacion" = :usuario
                        WHERE "IdVinculacionLaboral" = :id_vinculacion
                          AND "EstadoVinculacion" = 'EN_PROCESO'
                          AND "IdEmpresaContratante" IS NULL;
                    """),
                    {
                        "id_empresa": id_empresa,
                        "usuario": usuario,
                        "id_vinculacion": id_vinculacion,
                    },
                )
                _actualizar_logos_documentos_primer_ciclo(db, id_registro_personal, id_vinculacion, id_empresa)
                accion = "EMPRESA_ASIGNADA_A_CICLO_ABIERTO"
            else:
                accion = "CICLO_ABIERTO_EXISTENTE"
            # Una RQ de reemplazo también puede traer duración del titular.
            # Solo se aplica al ciclo NUEVO/EN_PROCESO sin fecha de ingreso.
            if tipo_rq in {"PERSONAL_NUEVO", "REEMPLAZO"} and rq["DuracionContratoMeses"] is not None:
                db.execute(text("""
                    UPDATE public."VinculacionLaboral"
                    SET "IdTipoContrato" = :tipo, "DuracionContratoMeses" = :meses,
                        "FechaActualizacion" = NOW(), "UsuarioActualizacion" = :usuario
                    WHERE "IdVinculacionLaboral" = :id AND "EstadoVinculacion" = 'EN_PROCESO'
                      AND "TipoVinculacion" = 'NUEVO' AND "FechaIngreso" IS NULL
                """), {"tipo": rq["IdTipoContrato"], "meses": rq["DuracionContratoMeses"],
                       "usuario": usuario, "id": id_vinculacion})
            return {"accion": accion, "IdVinculacionLaboral": id_vinculacion}

        if estado == "ACTIVO":
            # Un trabajador con ciclo ACTIVO no debe entrar como NUEVO
            # mediante una RQ de Seleccion, aunque RegistroPersonal este
            # desactualizado. Su caso requiere revisar el ciclo existente.
            raise HTTPException(
                status_code=409,
                detail="La persona ya tiene una vinculacion laboral ACTIVA; revise el ciclo antes de asociarla.",
            )

        # RETIRADO y otros estados: corresponde validar el reintegro.
        return {
            "accion": "HISTORICO_NO_MODIFICADO",
            "IdVinculacionLaboral": id_vinculacion,
        }

    # Un migrado sin VinculacionLaboral no debe convertirse en un ingreso NUEVO.
    antecedente = db.execute(
        text("""
            SELECT (
                EXISTS (
                    SELECT 1 FROM public."RetiroLaboral"
                    WHERE "IdRegistroPersonal" = :id_registro
                )
                OR EXISTS (
                    SELECT 1 FROM public."ContratacionBasica"
                    WHERE "IdRegistroPersonal" = :id_registro
                )
                OR EXISTS (
                    SELECT 1 FROM public."RegistroPersonal"
                    WHERE "IdRegistroPersonal" = :id_registro
                      AND "FechaIngresoHistorica" IS NOT NULL
                )
            ) AS "EsHistorico";
        """),
        {"id_registro": id_registro_personal},
    ).scalar()

    if antecedente:
        return {"accion": "HISTORICO_NO_MODIFICADO", "IdVinculacionLaboral": None}

    nuevo_ciclo = db.execute(
        text("""
            INSERT INTO public."VinculacionLaboral"
            (
                "IdRegistroPersonal", "NumeroCiclo", "TipoVinculacion",
                "EstadoVinculacion", "FechaInicioProceso", "FechaIngreso",
                "FechaRetiro", "IdCargo", "IdCliente", "Salario",
                "IdTipoContrato", "DuracionContratoMeses", "FechaCreacion", "FechaActualizacion",
                "UsuarioActualizacion", "IdEmpresaContratante"
            )
            VALUES
            (
                :id_registro, 1, 'NUEVO', 'EN_PROCESO', NOW(),
                NULL, NULL, :id_cargo, :id_cliente, :salario,
                :id_tipo_contrato, :duracion, NOW(), NOW(), :usuario, :id_empresa
            )
            RETURNING "IdVinculacionLaboral";
        """),
        {
            "id_registro": id_registro_personal,
            "id_cargo": rq["IdCargo"],
            "id_cliente": rq["IdCliente"],
            "salario": salario,
            "id_tipo_contrato": rq["IdTipoContrato"],
            "duracion": rq["DuracionContratoMeses"],
            "usuario": usuario,
            "id_empresa": id_empresa,
        },
    ).scalar_one()

    _actualizar_logos_documentos_primer_ciclo(db, id_registro_personal, int(nuevo_ciclo), id_empresa)
    return {
        "accion": "CICLO_CREADO_DESDE_RQ",
        "IdVinculacionLaboral": int(nuevo_ciclo),
        "IdEmpresaContratante": id_empresa,
    }


# ============================================================
# CATALOGOS
# ============================================================

@router.get("/catalogos/tipificaciones")
def listar_tipificaciones_seleccion(
    db: Session = Depends(get_db),
    current=Depends(require_seleccion_rq),
):
    rows = db.execute(
        text(
            """
            SELECT
                "IdTipificacionRQSeleccion",
                "Nombre",
                "DiasMaximosGestion"
            FROM public."TipificacionRQSeleccion"
            WHERE COALESCE("Activo", true) = true
            ORDER BY "IdTipificacionRQSeleccion";
            """
        )
    ).mappings().all()

    return {"success": True, "data": [dict(r) for r in rows]}


# ============================================================
# LISTADO GENERAL
# ============================================================

@router.get("")
@router.get("/")
def listar_rq_recibidas_seleccion(
    db: Session = Depends(get_db),
    current=Depends(require_seleccion_rq),
):
    rows = db.execute(
        text(
            CONSULTA_BASE_RQ_SELECCION
            + """
            WHERE (COALESCE(rq."Activo", true) = true OR rq."EstadoRQ" = 'CANCELADO')
              AND COALESCE(rq."EnviadoSeleccion", false) = true
              AND rq."FechaEnvioSeleccion" IS NOT NULL
              AND NULLIF(TRIM(COALESCE(rq."TipoRQ", '')), '') IS NOT NULL
            ORDER BY
                rq."FechaEnvioSeleccion" DESC NULLS LAST,
                rq."FechaRegistro" DESC,
                rq."IdRQOperaciones" DESC;
            """
        )
    ).mappings().all()

    data = []

    # Mantiene sincronizado el EstadoRQ técnico con la cobertura real también
    # durante la consulta general. Así, cuando Contratación cambia un candidato
    # a CONTRATADO (25), la RQ no queda visualmente CERRADA mientras en BD
    # permanece EN_PROCESO.
    usuario = _usuario_actual(current)
    cambios_estado = False

    for row in rows:
        item = _serializar_rq_seleccion(db, row)

        if item["EstadoBandeja"] == "CANCELADO":
            data.append(item)
            continue
        if item["CoberturaCompleta"]:
            estado_esperado = "CUBIERTA"
        elif any(c["ActivoVinculacion"] for c in item["Candidatos"]):
            estado_esperado = "EN_PROCESO"
        else:
            estado_esperado = (
                "ENVIADO_RRLL"
                if str(row["TipoRQ"] or "").upper() == "REEMPLAZO" and row["EnviadoRRLL"]
                else "ENVIADO_SELECCION"
            )

        if str(row["EstadoRQ"] or "") != estado_esperado:
            cambio = db.execute(
                text(
                    """
                    UPDATE public."RQOperaciones"
                    SET "EstadoRQ" = :estado,
                        "FechaActualizacion" = CURRENT_TIMESTAMP,
                        "UsuarioActualizacion" = :usuario
                    WHERE "IdRQOperaciones" = :id_rq
                      AND "EstadoRQ" <> 'CANCELADO' AND "Activo" = true
                      AND "EstadoRQ" = :estado_anterior
                      AND "EnviadoRRLL" = :enviado_rrll;
                    """
                ),
                {
                    "estado": estado_esperado,
                    "estado_anterior": row["EstadoRQ"],
                    "enviado_rrll": bool(row["EnviadoRRLL"]),
                    "usuario": usuario,
                    "id_rq": int(row["IdRQOperaciones"]),
                },
            )
            if cambio.rowcount:
                cambios_estado = True
                item["EstadoRQ"] = estado_esperado

        data.append(item)

    if cambios_estado:
        db.commit()

    return {
        "success": True,
        "message": "RQ recibidas por Selección consultadas correctamente.",
        "total": len(data),
        "resumen": {
            "Abiertos": sum(1 for item in data if item["EstadoBandeja"] == "ABIERTO"),
            "EnProceso": sum(1 for item in data if item["EstadoBandeja"] == "EN_PROCESO"),
            "Cerrados": sum(1 for item in data if item["EstadoBandeja"] == "CERRADO"),
            "Cancelados": sum(1 for item in data if item["EstadoBandeja"] == "CANCELADO"),
        },
        "data": data,
    }


# ============================================================
# ACTUALIZAR TIPIFICACION DE SELECCION
# ============================================================

@router.put("/{id_rq_operaciones}/tipificacion")
def actualizar_tipificacion_rq(
    id_rq_operaciones: int,
    id_tipificacion_rq_seleccion: int = Form(...),
    db: Session = Depends(get_db),
    current=Depends(require_seleccion_rq),
):
    _validar_rq(db, id_rq_operaciones)

    tipificacion = db.execute(
        text(
            """
            SELECT "IdTipificacionRQSeleccion", "Nombre", "DiasMaximosGestion"
            FROM public."TipificacionRQSeleccion"
            WHERE "IdTipificacionRQSeleccion" = :id
              AND COALESCE("Activo", true) = true
            LIMIT 1;
            """
        ),
        {"id": id_tipificacion_rq_seleccion},
    ).mappings().first()

    if not tipificacion:
        raise HTTPException(status_code=400, detail="La tipificación seleccionada no existe o está inactiva.")

    db.execute(
        text(
            """
            UPDATE public."RQOperaciones"
            SET "IdTipificacionRQSeleccion" = :id_tipificacion,
                "FechaActualizacion" = CURRENT_TIMESTAMP,
                "UsuarioActualizacion" = :usuario
            WHERE "IdRQOperaciones" = :id_rq;
            """
        ),
        {
            "id_tipificacion": id_tipificacion_rq_seleccion,
            "usuario": _usuario_actual(current),
            "id_rq": id_rq_operaciones,
        },
    )
    db.commit()

    row = _validar_rq(db, id_rq_operaciones, solo_consulta=True)
    return {
        "success": True,
        "message": "Tipificación de Selección actualizada correctamente.",
        "data": _serializar_rq_seleccion(db, row),
    }


# ============================================================
# VINCULAR CANDIDATO A RQ
# ============================================================

@router.get("/{id_rq_operaciones}/candidatos-disponibles")
def listar_candidatos_disponibles_rq(
    id_rq_operaciones: int,
    search: str = Query("", max_length=100),
    solo_perfil: bool = Query(True),
    limit: int = Query(30, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current=Depends(require_seleccion_rq),
):
    """Consulta de solo lectura para sugerencias y búsqueda manual en una RQ.

    La asignación de perfil vigente se obtiene del último registro de
    AsignacionPerfilZonaSeleccion. Las recomendaciones automáticas coinciden
    por IdPerfilRQ asignado, no por textos similares ni por género de la persona.
    La búsqueda manual sigue disponible para otros perfiles.
    La vinculación continúa siendo una acción explícita con sus validaciones.
    """
    row_rq = _validar_rq(db, id_rq_operaciones, solo_consulta=True)
    id_perfil = row_rq["IdPerfilRQ"]
    id_empresa = row_rq["IdEmpresaContratante"]
    termino = search.strip()
    respuesta = {
        "IdRQOperaciones": id_rq_operaciones,
        "IdPerfilRQ": id_perfil,
        "solo_perfil": solo_perfil,
        "limit": limit,
        "offset": offset,
        "has_more": False,
        "data": [],
    }

    if (
        row_rq["EstadoRQ"] in {"CANCELADO", "CERRADO", "CUBIERTA"}
        or row_rq["EstadoCasoRRLL"] == "CANCELADO"
    ):
        return {**respuesta, "motivo": "RQ_NO_GESTIONABLE"}

    if id_empresa is None or not db.execute(
        text('SELECT 1 FROM public."EmpresaContratante" WHERE "IdEmpresaContratante" = :id AND "Activo" = TRUE'),
        {"id": id_empresa},
    ).first():
        return {**respuesta, "motivo": "SIN_EMPRESA"}

    activos = db.execute(
        text("""
            SELECT COUNT(*)
            FROM public."RQCandidato"
            WHERE "IdRQOperaciones" = :id_rq
              AND COALESCE("Activo", TRUE) = TRUE
        """),
        {"id_rq": id_rq_operaciones},
    ).scalar() or 0
    if int(activos) >= int(row_rq["CantidadSolicitada"] or 1):
        return {**respuesta, "motivo": "SIN_CUPOS"}

    if solo_perfil and id_perfil is None:
        return {**respuesta, "motivo": "SIN_PERFIL"}

    # Evitar listar masivamente perfiles no relacionados en la búsqueda manual.
    if not solo_perfil and len(termino) < 2:
        return {**respuesta, "motivo": "BUSQUEDA_CORTA"}

    filas = db.execute(
        text(r"""
            WITH candidatos AS (
                SELECT rp."IdRegistroPersonal", rp."Nombres", rp."Apellidos",
                       rp."NumeroIdentificacion", rp."IdEstadoProceso",
                       ep."Nombre" AS "EstadoProceso",
                       cargo."NombreCargo",
                       perfil."IdPerfilRQ", perfil."CodigoPerfil", perfil."DescripcionPerfil",
                       COALESCE(
                           perfil."IdPerfilRQ" = :id_perfil,
                           FALSE
                       ) AS "PerfilCompatible"
                FROM public."RegistroPersonal" rp
                LEFT JOIN public."EstadoProceso" ep
                    ON ep."IdEstadoProceso" = rp."IdEstadoProceso"
                LEFT JOIN LATERAL (
                    SELECT ap."IdPerfilRQ"
                    FROM public."AsignacionPerfilZonaSeleccion" ap
                    WHERE ap."IdRegistroPersonal" = rp."IdRegistroPersonal"
                    ORDER BY ap."IdAsignacionPerfilZonaSeleccion" DESC
                    LIMIT 1
                ) asignacion ON TRUE
                LEFT JOIN public."PerfilRQ" perfil
                    ON perfil."IdPerfilRQ" = asignacion."IdPerfilRQ"
                   AND COALESCE(perfil."Activo", TRUE) = TRUE
                LEFT JOIN LATERAL (
                    SELECT ca."NombreCargo"
                    FROM public."AsignacionCargoCliente" acc
                    JOIN public."Cargo" ca ON ca."IdCargo" = acc."IdCargo"
                    WHERE acc."IdRegistroPersonal" = rp."IdRegistroPersonal"
                    ORDER BY acc."FechaActualizacion" DESC NULLS LAST,
                             acc."FechaCreacion" DESC NULLS LAST,
                             acc."IdCargo" DESC
                    LIMIT 1
                ) cargo ON TRUE
                WHERE rp."IdEstadoProceso" IN (18, 19, 20, 21, 22, 26)
                  AND NOT EXISTS (
                      SELECT 1
                      FROM public."RQCandidato" rc
                      JOIN public."RQOperaciones" rq_v
                        ON rq_v."IdRQOperaciones" = rc."IdRQOperaciones"
                      WHERE rc."IdRegistroPersonal" = rp."IdRegistroPersonal"
                        AND COALESCE(rc."Activo", TRUE) = TRUE
                        AND (
                            rc."IdRQOperaciones" = :id_rq
                            OR COALESCE(rq_v."Activo", TRUE) = TRUE
                        )
                  )
                  AND NOT EXISTS (
                      SELECT 1
                      FROM public."VinculacionLaboral" vl
                      WHERE vl."IdRegistroPersonal" = rp."IdRegistroPersonal"
                        AND (
                            vl."EstadoVinculacion" = 'ACTIVO'
                            OR (
                                vl."EstadoVinculacion" = 'EN_PROCESO'
                                AND vl."IdEmpresaContratante" IS NOT NULL
                                AND vl."IdEmpresaContratante" <> :id_empresa
                            )
                        )
                  )
                  AND (
                      :termino = ''
                      OR STRPOS(
                          LOWER(CONCAT_WS(' ', rp."Nombres", rp."Apellidos", rp."NumeroIdentificacion")),
                          LOWER(:termino)
                      ) > 0
                  )
            )
            SELECT *
            FROM candidatos
            WHERE (NOT :solo_perfil OR "PerfilCompatible")
            ORDER BY LOWER(COALESCE("Nombres", '')),
                     LOWER(COALESCE("Apellidos", '')),
                     "IdRegistroPersonal"
            LIMIT :limite OFFSET :offset
        """),
        {
            "id_rq": id_rq_operaciones,
            "id_perfil": id_perfil,
            "id_empresa": id_empresa,
            "termino": termino,
            "solo_perfil": solo_perfil,
            "limite": limit + 1,
            "offset": offset,
        },
    ).mappings().all()

    respuesta["data"] = [dict(fila) for fila in filas[:limit]]
    respuesta["has_more"] = len(filas) > limit
    return respuesta


@router.post("/{id_rq_operaciones}/candidatos")
def vincular_candidato_rq(
    id_rq_operaciones: int,
    id_registro_personal: int = Form(...),
    salario: float = Form(...),
    db: Session = Depends(get_db),
    current=Depends(require_seleccion_rq),
):
    row_rq = _validar_rq(db, id_rq_operaciones)
    cantidad_solicitada = int(row_rq["CantidadSolicitada"] or 1)

    # La empresa se hereda de la RQ, no de una vinculacion laboral ficticia.
    if row_rq["IdEmpresaContratante"] is None:
        raise HTTPException(status_code=409, detail="La RQ debe tener empresa contratante antes de asociar candidatos.")

    if salario <= 0:
        raise HTTPException(status_code=400, detail="El salario debe ser mayor a cero.")

    # Los festivos pueden autoprovisionarse con COMMIT: calcularlos ANTES
    # de bloquear el aspirante para mantener el bloqueo hasta el COMMIT final.
    fecha_recibido_rq = _fecha_recibido_seleccion(db, row_rq["FechaEnvioSeleccion"])

    persona = db.execute(
        text(
            """
            SELECT "IdRegistroPersonal"
            FROM public."RegistroPersonal"
            WHERE "IdRegistroPersonal" = :id
            FOR UPDATE;
            """
        ),
        {"id": id_registro_personal},
    ).first()
    if not persona:
        raise HTTPException(status_code=404, detail="El candidato no existe.")

    # Si la persona ya figura como CONTRATADO, una contratación histórica
    # anterior al recibido efectivo de esta RQ no puede asociarse como cobertura.
    estado_candidato = db.execute(
        text(
            """
            SELECT
                rp."IdEstadoProceso",
                hc."FechaContratado"
            FROM public."RegistroPersonal" rp
            LEFT JOIN LATERAL (
                SELECT (h."FechaMovimiento" AT TIME ZONE 'America/Bogota')::date AS "FechaContratado"
                FROM public."HistorialEstadoContratacion" h
                WHERE h."IdRegistroPersonal" = rp."IdRegistroPersonal"
                  AND h."EstadoNuevo" = 25
                ORDER BY h."FechaMovimiento" DESC
                LIMIT 1
            ) hc ON true
            WHERE rp."IdRegistroPersonal" = :id
            LIMIT 1;
            """
        ),
        {"id": id_registro_personal},
    ).mappings().first()

    estado_actual_candidato = (
        int(estado_candidato["IdEstadoProceso"])
        if estado_candidato and estado_candidato["IdEstadoProceso"] is not None
        else None
    )
    # REEMPLAZO y PERSONAL_NUEVO: asociar es distinto de entregar a Contratación.
    # No permitir asociar candidatos que ya salieron del flujo de Selección.
    if estado_actual_candidato not in {18, 19, 20, 21, 22, 26}:
        raise HTTPException(
            status_code=409,
            detail="Solo se pueden asociar aspirantes en etapas activas de Selección (18, 19, 20, 21, 22 o 26).",
        )

    fecha_contratado_candidato = (
        _a_fecha(estado_candidato["FechaContratado"])
        if estado_candidato and estado_candidato["FechaContratado"] is not None
        else None
    )

    if (
        estado_actual_candidato == ESTADO_CONTRATADO
        and (
            fecha_contratado_candidato is None
            or fecha_recibido_rq is None
            or fecha_contratado_candidato < fecha_recibido_rq
        )
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                "El candidato ya figura como contratado, pero su fecha de contratación "
                "es anterior al recibido efectivo de esta RQ y no puede contabilizarse "
                "como cobertura."
            ),
        )

    ya_vinculado = db.execute(
        text(
            """
            SELECT "IdRQCandidato", "Activo"
            FROM public."RQCandidato"
            WHERE "IdRQOperaciones" = :id_rq
              AND "IdRegistroPersonal" = :id_persona
            LIMIT 1;
            """
        ),
        {"id_rq": id_rq_operaciones, "id_persona": id_registro_personal},
    ).mappings().first()

    if ya_vinculado and bool(ya_vinculado["Activo"]):
        raise HTTPException(status_code=409, detail="El candidato ya está vinculado a esta RQ.")

    # Una persona no puede quedar vinculada activamente a dos RQ al mismo tiempo,
    # incluso si la RQ anterior ya quedó CUBIERTA. La cobertura cerrada conserva su
    # trazabilidad, pero para reutilizar a la persona en una RQ futura primero debe
    # inactivarse/liberarse expresamente la vinculación anterior. Así una nueva
    # contratación nunca nace con dos vínculos activos de RQ para la misma persona.
    otra_rq_activa = db.execute(
        text(
            """
            SELECT
                rc."IdRQOperaciones",
                rq."ConsecutivoRQ",
                rq."EstadoRQ"
            FROM public."RQCandidato" rc
            INNER JOIN public."RQOperaciones" rq
                ON rq."IdRQOperaciones" = rc."IdRQOperaciones"
            WHERE rc."IdRegistroPersonal" = :id_persona
              AND rc."IdRQOperaciones" <> :id_rq
              AND COALESCE(rc."Activo", true) = true
              AND COALESCE(rq."Activo", true) = true
            ORDER BY rc."FechaVinculacion" DESC, rc."IdRQCandidato" DESC
            LIMIT 1;
            """
        ),
        {"id_persona": id_registro_personal, "id_rq": id_rq_operaciones},
    ).mappings().first()

    if otra_rq_activa:
        consecutivo_otra = otra_rq_activa["ConsecutivoRQ"]
        codigo_otra = (
            f"RQ-GTH-{int(consecutivo_otra)}"
            if consecutivo_otra is not None
            else f"RQ #{int(otra_rq_activa['IdRQOperaciones'])}"
        )
        raise HTTPException(
            status_code=409,
            detail=(
                f"El candidato ya se encuentra vinculado activamente a {codigo_otra}. "
                "Para asignarlo a esta requisición, primero debe desvincularlo de la RQ actual."
            ),
        )

    # Los candidatos históricos/inactivos se conservan para trazabilidad y no
    # consumen cupo. La cantidad solicitada limita únicamente las vinculaciones
    # activas simultáneas de la RQ.
    activos_vinculados = db.execute(
        text(
            """
            SELECT COUNT(*)
            FROM public."RQCandidato"
            WHERE "IdRQOperaciones" = :id_rq
              AND COALESCE("Activo", true) = true;
            """
        ),
        {"id_rq": id_rq_operaciones},
    ).scalar() or 0

    if int(activos_vinculados) >= cantidad_solicitada:
        raise HTTPException(
            status_code=409,
            detail="La RQ ya tiene ocupados todos los cupos activos disponibles.",
        )

    # La cobertura definitiva sigue dependiendo exclusivamente de candidatos
    # que hayan llegado realmente a CONTRATADO (estado 25).
    contratados = db.execute(
        text(
            """
            SELECT COUNT(*)
            FROM public."RQCandidato" rc
            INNER JOIN public."RegistroPersonal" rp
                ON rp."IdRegistroPersonal" = rc."IdRegistroPersonal"
            INNER JOIN LATERAL (
                SELECT (h."FechaMovimiento" AT TIME ZONE 'America/Bogota')::date AS "FechaContratado"
                FROM public."HistorialEstadoContratacion" h
                WHERE h."IdRegistroPersonal" = rp."IdRegistroPersonal"
                  AND h."EstadoNuevo" = 25
                  AND h."FechaMovimiento" >= rc."FechaVinculacion"
                  AND NOT EXISTS (
                      SELECT 1
                      FROM public."RQCandidato" rc_posterior
                      WHERE rc_posterior."IdRegistroPersonal" = rc."IdRegistroPersonal"
                        AND rc_posterior."IdRQOperaciones" <> rc."IdRQOperaciones"
                        AND rc_posterior."FechaVinculacion" > rc."FechaVinculacion"
                        AND rc_posterior."FechaVinculacion" <= h."FechaMovimiento"
                  )
                ORDER BY h."FechaMovimiento" DESC, h."IdHistorialEstadoContratacion" DESC
                LIMIT 1
            ) hc ON true
            WHERE rc."IdRQOperaciones" = :id_rq
              AND COALESCE(rc."Activo", true) = true
              AND rp."IdEstadoProceso" = 25;
            """
        ),
        {"id_rq": id_rq_operaciones},
    ).scalar() or 0

    if int(contratados) >= cantidad_solicitada:
        raise HTTPException(
            status_code=409,
            detail="La RQ ya tiene cubierta la cantidad solicitada.",
        )

    usuario = _usuario_actual(current)

    if ya_vinculado:
        db.execute(
            text(
                """
                UPDATE public."RQCandidato"
                SET "Activo" = true,
                    "Salario" = :salario,
                    "FechaActualizacion" = CURRENT_TIMESTAMP,
                    "UsuarioActualizacion" = :usuario
                WHERE "IdRQCandidato" = :id;
                """
            ),
            {"salario": salario, "usuario": usuario, "id": int(ya_vinculado["IdRQCandidato"])},
        )
    else:
        db.execute(
            text(
                """
                INSERT INTO public."RQCandidato"
                    ("IdRQOperaciones", "IdRegistroPersonal", "Activo", "UsuarioVinculacion", "Salario")
                VALUES
                    (:id_rq, :id_persona, true, :usuario, :salario);
                """
            ),
            {"id_rq": id_rq_operaciones, "id_persona": id_registro_personal, "usuario": usuario, "salario": salario},
        )

    # La RQ fija la empresa desde la asociacion. Solo para aspirantes
    # sin historia laboral se crea el ciclo NUEVO/EN_PROCESO; no se activa.
    # El bloqueo de RegistroPersonal y la insercion de RQCandidato
    # mantienen ambas operaciones dentro de la misma transaccion.
    try:
        _asegurar_vinculacion_inicial_rq(
            db, id_registro_personal, row_rq, usuario, salario
        )
    except Exception:
        db.rollback()
        raise

    # Tanto REEMPLAZO como PERSONAL_NUEVO conservan el estado del candidato
    # hasta que Selección ejecute la entrega explícita a Contratación.

    # Al existir gestión real, la RQ pasa a EN_PROCESO salvo que ya esté cubierta.
    db.execute(
        text(
            """
            UPDATE public."RQOperaciones"
            SET "EstadoRQ" = CASE
                    WHEN "EstadoRQ" = 'CUBIERTA' THEN "EstadoRQ"
                    ELSE 'EN_PROCESO'
                END,
                "FechaActualizacion" = CURRENT_TIMESTAMP,
                "UsuarioActualizacion" = :usuario
            WHERE "IdRQOperaciones" = :id_rq;
            """
        ),
        {"usuario": usuario, "id_rq": id_rq_operaciones},
    )
    db.commit()

    row = _validar_rq(db, id_rq_operaciones, solo_consulta=True)
    return {
        "success": True,
        "message": "Candidato asociado a la RQ sin cambiar su estado de Selección.",
        "data": _serializar_rq_seleccion(db, row),
    }


# ============================================================
# EMPRESA DEL CANDIDATO POR SU RQ ACTIVA (SOLO CONSULTA)
# ============================================================

@router.get("/candidatos/empresas-contratantes")
def consultar_empresas_candidatos_rq(
    db: Session = Depends(get_db),
    current=Depends(require_consulta_empresa_rq),
):
    """Consulta agrupada de empresas por RQ activa (solo lectura).

    No inventa empresas ni elige una si hay varias RQ activas.
    """
    rows = db.execute(
        text("""
            SELECT rc."IdRegistroPersonal", rc."IdRQOperaciones",
                   rq."IdEmpresaContratante",
                   rq."IdTipoContrato",
                   rq."DuracionContratoMeses",
                   ec."Codigo" AS "CodigoEmpresaContratante",
                   ec."Nombre" AS "NombreEmpresaContratante"
            FROM public."RQCandidato" rc
            INNER JOIN public."RQOperaciones" rq
                ON rq."IdRQOperaciones" = rc."IdRQOperaciones"
            LEFT JOIN public."EmpresaContratante" ec
                ON ec."IdEmpresaContratante" = rq."IdEmpresaContratante"
            WHERE COALESCE(rc."Activo", true) = true
              AND COALESCE(rq."Activo", true) = true;
        """)
    ).mappings().all()

    agrupados = {}
    for row in rows:
        agrupados.setdefault(str(row["IdRegistroPersonal"]), []).append(row)

    empresas = {}
    conflictos = []
    for id_persona, asociaciones in agrupados.items():
        if len(asociaciones) != 1:
            conflictos.append(int(id_persona))
            continue
        row = asociaciones[0]
        if row["IdEmpresaContratante"] is None:
            continue
        empresas[id_persona] = {
            "IdRQOperaciones": int(row["IdRQOperaciones"]),
            "IdEmpresaContratante": int(row["IdEmpresaContratante"]),
            "IdTipoContrato": int(row["IdTipoContrato"]) if row["IdTipoContrato"] is not None else None,
            "DuracionContratoMeses": row["DuracionContratoMeses"],
            "CodigoEmpresaContratante": row["CodigoEmpresaContratante"],
            "NombreEmpresaContratante": row["NombreEmpresaContratante"],
        }

    return {"success": True, "data": empresas, "conflictos": conflictos}


@router.get("/candidatos/{id_registro_personal}/empresa-contratante")
def consultar_empresa_candidato_rq(
    id_registro_personal: int,
    db: Session = Depends(get_db),
    current=Depends(require_consulta_empresa_rq),
):
    """Empresa de la RQ activa, sin crear ni alterar VinculacionLaboral.

    El frontend de Seleccion puede usar este dato al consultar aspirantes.
    Si no hay RQ activa, la empresa sigue sin asignar.
    """
    rows = db.execute(
        text("""
            SELECT rc."IdRQOperaciones", rq."IdEmpresaContratante",
                   ec."Codigo" AS "CodigoEmpresaContratante",
                   ec."Nombre" AS "NombreEmpresaContratante"
            FROM public."RQCandidato" rc
            INNER JOIN public."RQOperaciones" rq
                ON rq."IdRQOperaciones" = rc."IdRQOperaciones"
            LEFT JOIN public."EmpresaContratante" ec
                ON ec."IdEmpresaContratante" = rq."IdEmpresaContratante"
            WHERE rc."IdRegistroPersonal" = :id_persona
              AND COALESCE(rc."Activo", true) = true
              AND COALESCE(rq."Activo", true) = true
            ORDER BY rc."FechaVinculacion" DESC, rc."IdRQCandidato" DESC
            LIMIT 2;
        """),
        {"id_persona": id_registro_personal},
    ).mappings().all()

    if len(rows) > 1:
        raise HTTPException(status_code=409, detail="El candidato tiene varias RQ activas; revise sus asociaciones.")
    if not rows:
        return {"success": True, "data": None}
    row = rows[0]
    return {"success": True, "data": {
        "IdRQOperaciones": int(row["IdRQOperaciones"]),
        "IdEmpresaContratante": int(row["IdEmpresaContratante"]) if row["IdEmpresaContratante"] is not None else None,
        "CodigoEmpresaContratante": row["CodigoEmpresaContratante"],
        "NombreEmpresaContratante": row["NombreEmpresaContratante"],
    }}


# ============================================================
# REEMPLAZO Y PERSONAL_NUEVO - ENTREGA EXPRESA A CONTRATACIÓN
# ============================================================

@router.post("/{id_rq_operaciones}/candidatos/{id_registro_personal}/avanzar-contratacion")
def avanzar_candidato_rq_a_contratacion(
    id_rq_operaciones: int,
    id_registro_personal: int,
    db: Session = Depends(get_db),
    current=Depends(require_seleccion_rq),
):
    """Acción explícita de Natalia, posterior a la asociación y selección.

    No cierra la RQ: la cobertura real continúa dependiendo del estado 25.
    """
    rq = _validar_rq(db, id_rq_operaciones)
    if str(rq["TipoRQ"] or "").strip().upper() not in {"PERSONAL_NUEVO", "REEMPLAZO"}:
        raise HTTPException(status_code=409, detail="Tipo de RQ no admitido para esta acción.")

    if rq["IdEmpresaContratante"] is None:
        raise HTTPException(status_code=409, detail="La RQ no tiene empresa contratante definida.")

    persona = db.execute(
        text('''
            SELECT "IdEstadoProceso"
            FROM public."RegistroPersonal"
            WHERE "IdRegistroPersonal" = :id_persona
            FOR UPDATE;
        '''),
        {"id_persona": id_registro_personal},
    ).mappings().first()
    if not persona:
        raise HTTPException(status_code=404, detail="El candidato no existe.")

    vinculo = db.execute(
        text('''
            SELECT "IdRQCandidato", "Salario"
            FROM public."RQCandidato"
            WHERE "IdRQOperaciones" = :id_rq
              AND "IdRegistroPersonal" = :id_persona
              AND COALESCE("Activo", true) = true
            FOR UPDATE;
        '''),
        {"id_rq": id_rq_operaciones, "id_persona": id_registro_personal},
    ).mappings().first()
    if not vinculo:
        raise HTTPException(status_code=404, detail="El candidato no está asociado activamente a esta RQ.")
    if vinculo["Salario"] is None or float(vinculo["Salario"]) <= 0:
        raise HTTPException(status_code=409, detail="Debe registrar un salario válido antes de avanzar.")

    estado_anterior = persona["IdEstadoProceso"]
    if estado_anterior == 24:
        raise HTTPException(status_code=409, detail="El candidato ya fue enviado a Contratación.")
    if estado_anterior not in {18, 19, 20, 21, 22, 26}:
        raise HTTPException(status_code=409, detail="El candidato no está en un estado activo de Selección.")

    usuario = _usuario_actual(current)
    # La RQ nunca debe saltarse la asignación guardada ni las demás reglas
    # del avance normal. Reutilizar la transición de estado autoritativa.
    from api.routers.aspirante_routers import (
        _exigir_asignacion_guardada_para_contratacion,
        actualizar_estado_aspirante,
    )

    try:
        _exigir_asignacion_guardada_para_contratacion(
            db, id_registro_personal, bloquear=True
        )
        _asegurar_vinculacion_inicial_rq(
            db, id_registro_personal, rq, usuario, float(vinculo["Salario"])
        )
        # Este controlador registra la trazabilidad y confirma la transacción
        # solamente después de superar todas las validaciones de Selección.
        actualizar_estado_aspirante(
            id_registro=id_registro_personal,
            nuevo_estado=24,
            usuario=usuario,
            db=db,
            current=current,
        )
    except Exception:
        db.rollback()
        raise

    rq_actualizada = _validar_rq(db, id_rq_operaciones, solo_consulta=True)
    return {
        "success": True,
        "message": "Candidato enviado a Contratación (estado 24) desde la RQ.",
        "data": _serializar_rq_seleccion(db, rq_actualizada),
    }


# ============================================================
# DESVINCULAR CANDIDATO (TRAZABILIDAD: INACTIVA, NO ELIMINA)
# ============================================================

@router.put("/{id_rq_operaciones}/candidatos/{id_registro_personal}/inactivar")
def inactivar_candidato_rq(
    id_rq_operaciones: int,
    id_registro_personal: int,
    db: Session = Depends(get_db),
    current=Depends(require_seleccion_rq),
):
    _validar_rq(db, id_rq_operaciones)

    result = db.execute(
        text(
            """
            UPDATE public."RQCandidato"
            SET "Activo" = false,
                "FechaActualizacion" = CURRENT_TIMESTAMP,
                "UsuarioActualizacion" = :usuario
            WHERE "IdRQOperaciones" = :id_rq
              AND "IdRegistroPersonal" = :id_persona
              AND COALESCE("Activo", true) = true;
            """
        ),
        {
            "usuario": _usuario_actual(current),
            "id_rq": id_rq_operaciones,
            "id_persona": id_registro_personal,
        },
    )

    if result.rowcount == 0:
        db.rollback()
        raise HTTPException(status_code=404, detail="No existe una vinculación activa de ese candidato con la RQ.")

    db.commit()
    row = _validar_rq(db, id_rq_operaciones, solo_consulta=True)
    return {
        "success": True,
        "message": "Candidato inactivado de la RQ sin eliminar su trazabilidad.",
        "data": _serializar_rq_seleccion(db, row),
    }


# ============================================================
# SINCRONIZAR ESTADO RQ SEGUN COBERTURA REAL
# ============================================================

@router.post("/{id_rq_operaciones}/sincronizar")
def sincronizar_estado_rq(
    id_rq_operaciones: int,
    db: Session = Depends(get_db),
    current=Depends(require_seleccion_rq),
):
    row = _validar_rq(db, id_rq_operaciones)

    # Un candidato que DESISTE (27) o es RECHAZADO (28) deja de ocupar
    # un cupo activo de la RQ, pero su registro se conserva para trazabilidad.
    # La sincronización aplica esta regla automáticamente a los vínculos
    # que todavía estén activos.
    usuario = _usuario_actual(current)
    db.execute(
        text(
            """
            UPDATE public."RQCandidato" rc
            SET "Activo" = false,
                "FechaActualizacion" = CURRENT_TIMESTAMP,
                "UsuarioActualizacion" = :usuario
            FROM public."RegistroPersonal" rp
            WHERE rc."IdRQOperaciones" = :id_rq
              AND rc."IdRegistroPersonal" = rp."IdRegistroPersonal"
              AND COALESCE(rc."Activo", true) = true
              AND rp."IdEstadoProceso" IN (27, 28);
            """
        ),
        {"usuario": usuario, "id_rq": id_rq_operaciones},
    )

    # Volvemos a serializar después de liberar los candidatos cancelados,
    # para calcular bandeja, cupos y cobertura con el estado real.
    data = _serializar_rq_seleccion(db, row)

    if data["CoberturaCompleta"]:
        nuevo_estado = "CUBIERTA"
    elif any(c["ActivoVinculacion"] for c in data["Candidatos"]):
        nuevo_estado = "EN_PROCESO"
    else:
        # Conservamos el estado técnico de envío original. Visualmente será ABIERTO.
        nuevo_estado = (
            "ENVIADO_RRLL"
            if str(row["TipoRQ"] or "").upper() == "REEMPLAZO" and row["EnviadoRRLL"]
            else "ENVIADO_SELECCION"
        )

    db.execute(
        text(
            """
            UPDATE public."RQOperaciones"
            SET "EstadoRQ" = :estado,
                "FechaActualizacion" = CURRENT_TIMESTAMP,
                "UsuarioActualizacion" = :usuario
            WHERE "IdRQOperaciones" = :id_rq;
            """
        ),
        {"estado": nuevo_estado, "usuario": usuario, "id_rq": id_rq_operaciones},
    )
    db.commit()

    row = _validar_rq(db, id_rq_operaciones, solo_consulta=True)
    return {
        "success": True,
        "message": "Estado de la RQ sincronizado con su cobertura real.",
        "data": _serializar_rq_seleccion(db, row),
    }


# ============================================================
# EXPORTAR EXCEL CONSOLIDADO RQ - SELECCION
# ============================================================

def _excel_texto(valor):
    return "" if valor is None else str(valor).strip()


def _excel_fecha(valor):
    if valor is None:
        return None
    if isinstance(valor, datetime) and valor.tzinfo is not None:
        return valor.astimezone(TZ_COLOMBIA).replace(tzinfo=None)
    return valor


def _filas_excel_rq(item: dict) -> list[list]:
    candidatos = item.get("Candidatos") or [None]
    es_reemplazo = str(item.get("TipoRQ") or "").upper() == "REEMPLAZO"
    perfil = _excel_texto(item.get("CodigoPerfil") or item.get("DescripcionPerfil"))
    codigo = _excel_texto(item.get("CodigoRQ")) or f'RQ #{item.get("IdRQOperaciones")}'
    filas = []

    for candidato in candidatos:
        c = candidato or {}
        estado = _excel_texto(c.get("EstadoProceso"))
        if not estado:
            estado = {
                "ABIERTO": "Abierto",
                "EN_PROCESO": "En proceso",
                "CERRADO": "Cerrado",
            }.get(
                _excel_texto(item.get("EstadoBandeja")),
                _excel_texto(item.get("EstadoBandeja")),
            )

        filas.append([
            codigo,                                                     # A
            _excel_texto(item.get("NombreCargo")),                     # B
            perfil,                                                     # C
            _excel_texto(item.get("NombreCliente")),                   # D
            _excel_texto(item.get("MotivoVacante")),                   # E
            _excel_texto(item.get("NombreCompleto")) if es_reemplazo else "",  # F
            _excel_texto(item.get("NumeroIdentificacion")) if es_reemplazo else "",  # G
            _excel_texto(item.get("NombreLider")),                     # H
            _excel_fecha(item.get("FechaRecibidoSeleccion")),          # I
            c.get("DiasGestion") if c.get("DiasGestion") is not None else item.get("DiasGestionRQ"),  # J
            estado,                                                     # K
            _excel_fecha(c.get("FechaEntregaContratacion")),           # L: transición a estado 24
            _excel_texto(c.get("NombreCompleto")),                     # M
            _excel_texto(c.get("NumeroIdentificacion")),               # N
            _excel_texto(item.get("ObservacionCliente") or item.get("Observacion")),  # O
            _excel_fecha(item.get("FechaEnvioSeleccion")),             # P
            _excel_texto(item.get("Ciudad")),                          # Q
            _excel_texto(item.get("TipificacionSeleccion")),           # R
            _excel_texto(c.get("KPI")),                                # S
            _excel_fecha(c.get("FechaIngreso")),                       # T: ContratacionBasica.FechaIngreso
            _excel_texto(c.get("ObservacionContratacion")),            # U
        ])

    return filas


@router.get("/exportar/contratados")
def exportar_excel_contratados_rq_seleccion(
    fecha_inicio: date,
    fecha_fin: date,
    db: Session = Depends(get_db),
    current=Depends(require_seleccion_rq),
):
    """Exporta únicamente personas contratadas por RQ dentro del rango indicado."""
    if fecha_fin < fecha_inicio:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="La fecha final no puede ser anterior a la fecha inicial.",
        )

    rows = db.execute(
        text(
            """
            SELECT
                rp."NumeroIdentificacion" AS "Documento",
                NULLIF(TRIM(COALESCE(rp."Nombres", '') || ' ' || COALESCE(rp."Apellidos", '')), '') AS "NombreCompleto",
                ca."NombreCargo" AS "Cargo",
                c."Nombre" AS "Sede",
                rp."Celular" AS "Telefono",
                rp."Email" AS "Correo",
                CASE
                    WHEN UPPER(COALESCE(rq."TipoRQ", '')) = 'REEMPLAZO'
                    THEN NULLIF(TRIM(COALESCE(rep."Nombres", '') || ' ' || COALESCE(rep."Apellidos", '')), '')
                    ELSE NULL
                END AS "PersonaAReemplazar",
                hc."FechaContratacion"
            FROM public."RQOperaciones" rq
            INNER JOIN public."RQCandidato" rc
                ON rc."IdRQOperaciones" = rq."IdRQOperaciones"
               AND COALESCE(rc."Activo", true) = true
            INNER JOIN public."RegistroPersonal" rp
                ON rp."IdRegistroPersonal" = rc."IdRegistroPersonal"
            LEFT JOIN public."Cargo" ca ON ca."IdCargo" = rq."IdCargo"
            LEFT JOIN public."Cliente" c ON c."IdCliente" = rq."IdCliente"
            LEFT JOIN public."RegistroPersonal" rep
                ON rep."IdRegistroPersonal" = rq."IdRegistroPersonal"
            INNER JOIN LATERAL (
                SELECT h."FechaMovimiento" AS "FechaContratacion"
                FROM public."HistorialEstadoContratacion" h
                WHERE h."IdRegistroPersonal" = rc."IdRegistroPersonal"
                  AND h."EstadoNuevo" = 25
                  AND h."FechaMovimiento" >= rc."FechaVinculacion"
                  AND NOT EXISTS (
                      SELECT 1
                      FROM public."RQCandidato" rc_posterior
                      WHERE rc_posterior."IdRegistroPersonal" = rc."IdRegistroPersonal"
                        AND rc_posterior."IdRQOperaciones" <> rc."IdRQOperaciones"
                        AND rc_posterior."FechaVinculacion" > rc."FechaVinculacion"
                        AND rc_posterior."FechaVinculacion" <= h."FechaMovimiento"
                  )
                ORDER BY h."FechaMovimiento" DESC, h."IdHistorialEstadoContratacion" DESC
                LIMIT 1
            ) hc ON true
            WHERE COALESCE(rq."Activo", true) = true
              AND rq."EstadoRQ" <> 'CANCELADO'
              AND rp."IdEstadoProceso" = 25
              AND hc."FechaContratacion" >= :fecha_inicio
              AND hc."FechaContratacion" < (:fecha_fin + INTERVAL '1 day')
            ORDER BY hc."FechaContratacion", rp."Apellidos", rp."Nombres";
            """
        ),
        {"fecha_inicio": fecha_inicio, "fecha_fin": fecha_fin},
    ).mappings().all()

    if not rows:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                f"No se encontraron personas contratadas por RQ entre "
                f"{fecha_inicio.strftime('%d/%m/%Y')} y {fecha_fin.strftime('%d/%m/%Y')}."
            ),
        )

    wb = Workbook()
    ws = wb.active
    ws.title = "Contratados RQ"
    ws.sheet_view.showGridLines = False

    verde_oscuro, verde_principal = "005C45", "008F68"
    verde_claro, verde_muy_claro = "DDF4EC", "F3FBF8"
    gris_texto, gris_borde, blanco = "475569", "D7E0E7", "FFFFFF"
    thin = Side(style="thin", color=gris_borde)
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    ws.merge_cells("A1:G1")
    ws["A1"] = "LA PERFECCIÓN  |  PERSONAL CONTRATADO POR RQ"
    ws["A1"].font = Font(bold=True, size=18, color=blanco)
    ws["A1"].fill = PatternFill("solid", fgColor=verde_oscuro)
    ws["A1"].alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[1].height = 34

    ws.merge_cells("A2:G2")
    ws["A2"] = (
        f"Periodo de contratación: {fecha_inicio.strftime('%d/%m/%Y')} al "
        f"{fecha_fin.strftime('%d/%m/%Y')}  |  Total contratados: {len(rows)}"
    )
    ws["A2"].font = Font(bold=True, size=10, color=gris_texto)
    ws["A2"].fill = PatternFill("solid", fgColor=verde_claro)
    ws["A2"].alignment = Alignment(horizontal="left", vertical="center")

    headers = [
        "NÚMERO DE DOCUMENTO", "NOMBRE COMPLETO", "CARGO", "SEDE",
        "TELÉFONO", "CORREO", "PERSONA A REEMPLAZAR",
    ]
    for col, h in enumerate(headers, 1):
        cell = ws.cell(4, col, h)
        cell.font = Font(bold=True, color=blanco, size=10)
        cell.fill = PatternFill("solid", fgColor=verde_principal)
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = border

    for rnum, row in enumerate(rows, 5):
        vals = [
            _excel_texto(row["Documento"]), _excel_texto(row["NombreCompleto"]),
            _excel_texto(row["Cargo"]), _excel_texto(row["Sede"]),
            _excel_texto(row["Telefono"]), _excel_texto(row["Correo"]),
            _excel_texto(row["PersonaAReemplazar"]),
        ]
        for col, value in enumerate(vals, 1):
            cell = ws.cell(rnum, col, value)
            cell.border = border
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            if rnum % 2 == 0:
                cell.fill = PatternFill("solid", fgColor=verde_muy_claro)
        ws.cell(rnum, 1).number_format = "@"
        ws.cell(rnum, 5).number_format = "@"
        ws.row_dimensions[rnum].height = 30

    last = 4 + len(rows)
    ref = f"A4:G{last}"
    table = Table(displayName="TablaContratadosRQ", ref=ref)
    table.tableStyleInfo = TableStyleInfo(
        name="TableStyleMedium4", showFirstColumn=False, showLastColumn=False,
        showRowStripes=True, showColumnStripes=False,
    )
    ws.add_table(table)

    for col, width in {"A":22, "B":34, "C":30, "D":48, "E":20, "F":36, "G":36}.items():
        ws.column_dimensions[col].width = width

    ws.freeze_panes = "A5"
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0

    salida = BytesIO()
    wb.save(salida)
    salida.seek(0)
    nombre = f"contratados_rq_{fecha_inicio:%Y%m%d}_{fecha_fin:%Y%m%d}.xlsx"

    return StreamingResponse(
        salida,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{nombre}"'},
    )


@router.get("/exportar/excel")
def exportar_excel_rq_seleccion(
    db: Session = Depends(get_db),
    current=Depends(require_seleccion_rq),
):
    """
    Exporta todas las RQ recibidas por Selección: abiertas, en proceso y cerradas.

    El archivo conserva la estructura operativa A:U utilizada por Selección,
    incluyendo trazabilidad de candidatos históricos. Los colores del reporte
    son únicamente de presentación; no modifican la lógica de cobertura/KPI.
    """
    rows = db.execute(
        text(
            CONSULTA_BASE_RQ_SELECCION
            + """
            WHERE COALESCE(rq."Activo", true) = true
              AND rq."EstadoRQ" <> 'CANCELADO'
              AND COALESCE(rq."EnviadoSeleccion", false) = true
              AND rq."FechaEnvioSeleccion" IS NOT NULL
              AND NULLIF(TRIM(COALESCE(rq."TipoRQ", '')), '') IS NOT NULL
            ORDER BY rq."FechaEnvioSeleccion" DESC NULLS LAST,
                     rq."FechaRegistro" DESC,
                     rq."IdRQOperaciones" DESC;
            """
        )
    ).mappings().all()

    items = [_serializar_rq_seleccion(db, row) for row in rows]

    wb = Workbook()
    ws = wb.active
    ws.title = "RQ Selección"
    ws.sheet_view.showGridLines = False

    # ------------------------------------------------------------
    # PALETA CORPORATIVA / ESTILOS BASE
    # ------------------------------------------------------------
    verde_oscuro = "005C45"
    verde_principal = "008F68"
    verde_medio = "21A67A"
    verde_claro = "DDF4EC"
    verde_muy_claro = "F3FBF8"
    azul_oscuro = "1E4E79"
    azul_claro = "EAF4FF"
    celeste_claro = "E8F7FA"
    amarillo_claro = "FFF4CC"
    naranja_claro = "FFE8CC"
    rojo_claro = "FDE2E2"
    morado_claro = "F1E8FF"
    gris_fondo = "F7F9FC"
    gris_texto = "475569"
    gris_borde = "D7E0E7"
    blanco = "FFFFFF"

    thin = Side(style="thin", color=gris_borde)
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    # ------------------------------------------------------------
    # TÍTULO Y SUBTÍTULO
    # ------------------------------------------------------------
    ws.merge_cells("A1:U1")
    titulo = ws["A1"]
    titulo.value = "LA PERFECCIÓN  |  REPORTE DE REQUISICIONES - SELECCIÓN"
    titulo.font = Font(bold=True, size=18, color=blanco)
    titulo.fill = PatternFill("solid", fgColor=verde_oscuro)
    titulo.alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[1].height = 34

    ws.merge_cells("A2:U2")
    subtitulo = ws["A2"]
    subtitulo.value = (
        "Consolidado de RQ recibidas por Selección · "
        f"Generado: {datetime.now(TZ_COLOMBIA).strftime('%d/%m/%Y %I:%M %p')}"
    )
    subtitulo.font = Font(italic=True, size=10, color=gris_texto)
    subtitulo.fill = PatternFill("solid", fgColor=verde_claro)
    subtitulo.alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[2].height = 23

    # ------------------------------------------------------------
    # ENCABEZADOS A:U
    # Se usan bloques de color por tipo de información para facilitar
    # la lectura sin alterar ninguna regla funcional del reporte.
    # ------------------------------------------------------------
    headers = [
        "CONSECUTIVO",
        "CARGO",
        "PERFIL",
        "SEDE",
        "MOTIVO DE SOLICITUD",
        "PERSONA A QUIEN SE REEMPLAZA",
        "N° DOC ID DE QUIEN SE REEMPLAZA",
        "SOLICITANTE",
        "F. RECIBIDO SELECCIÓN",
        "DÍAS DE GESTIÓN",
        "ESTADO",
        "F ENT A CONTR",
        "NOMBRE PERSONA CONTRATADA",
        "CEDULA",
        "OBSERVACIÓN OPERACIONES",
        "FECHA CARGUE OPERACIONES",
        "CIUDAD",
        "TIPIFICACIÓN DE CARGOS",
        "KPI",
        "F. DE INGRESO",
        "OBSERVACIONES",
    ]

    # A:E solicitud / F:H origen / I:L seguimiento / M:N candidato /
    # O:R operación y clasificación / S:U resultado.
    colores_header = [
        verde_principal, verde_principal, verde_principal, verde_principal, verde_principal,
        azul_oscuro, azul_oscuro, azul_oscuro,
        "C07A00", "C07A00", "C07A00", "C07A00",
        "6B4FA3", "6B4FA3",
        "287A8A", "287A8A", "287A8A", "287A8A",
        verde_oscuro, verde_oscuro, verde_oscuro,
    ]

    header_row = 4
    for i, h in enumerate(headers, 1):
        c = ws.cell(header_row, i, h)
        c.font = Font(bold=True, size=10, color=blanco)
        c.fill = PatternFill("solid", fgColor=colores_header[i - 1])
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = border

    ws.row_dimensions[header_row].height = 48

    # ------------------------------------------------------------
    # DATOS
    # ------------------------------------------------------------
    r = 5
    for item in items:
        for values in _filas_excel_rq(item):
            for col, value in enumerate(values, 1):
                c = ws.cell(r, col, value)
                c.border = border
                c.font = Font(size=10, color="1F2937")
                c.alignment = Alignment(vertical="top", wrap_text=True)

                # Fechas sin hora.
                if col in (9, 12, 20) and isinstance(value, (date, datetime)):
                    c.number_format = "dd/mm/yyyy"

                # Fecha/hora de cargue desde Operaciones.
                if col == 16 and isinstance(value, datetime):
                    c.number_format = "dd/mm/yyyy hh:mm"

                # Documentos siempre como texto para no perder ceros ni notación.
                if col in (7, 14) and value not in (None, ""):
                    c.number_format = "@"

                # Centrado de columnas operativas cortas.
                if col in (1, 3, 7, 9, 10, 11, 12, 14, 17, 19, 20):
                    c.alignment = Alignment(
                        horizontal="center",
                        vertical="center",
                        wrap_text=True,
                    )

            # Bandeado muy suave para conservar legibilidad en reportes largos.
            if r % 2 == 0:
                for col in range(1, 22):
                    ws.cell(r, col).fill = PatternFill("solid", fgColor=gris_fondo)

            # Consecutivo: referencia visual principal de cada RQ.
            ws.cell(r, 1).fill = PatternFill("solid", fgColor=verde_claro)
            ws.cell(r, 1).font = Font(bold=True, color=verde_oscuro)

            # Fechas clave con fondo suave.
            for col in (9, 12, 16, 20):
                if ws.cell(r, col).value not in (None, ""):
                    ws.cell(r, col).fill = PatternFill("solid", fgColor=azul_claro)

            # Días de gestión: amarillo para lectura rápida.
            if ws.cell(r, 10).value not in (None, ""):
                ws.cell(r, 10).fill = PatternFill("solid", fgColor=amarillo_claro)
                ws.cell(r, 10).font = Font(bold=True, color="8A5A00")

            # Tipificación.
            if ws.cell(r, 18).value not in (None, ""):
                ws.cell(r, 18).fill = PatternFill("solid", fgColor=morado_claro)
                ws.cell(r, 18).font = Font(bold=True, color="5B3A87")

            # ESTADO (columna K).
            estado = _excel_texto(ws.cell(r, 11).value).upper()
            if estado in ("CONTRATADO", "CERRADO"):
                ws.cell(r, 11).fill = PatternFill("solid", fgColor="D7F3E3")
                ws.cell(r, 11).font = Font(bold=True, color="12633E")
            elif estado in ("DESISTE DEL PROCESO", "RECHAZADO", "CANCELADO"):
                ws.cell(r, 11).fill = PatternFill("solid", fgColor=rojo_claro)
                ws.cell(r, 11).font = Font(bold=True, color="9B1C1C")
            elif estado in ("ABIERTO",):
                ws.cell(r, 11).fill = PatternFill("solid", fgColor=azul_claro)
                ws.cell(r, 11).font = Font(bold=True, color="1E4E79")
            elif estado in ("EN PROCESO", "EN_PROCESO", "AVANZA A CONTRATACIÓN", "AVANZA A CONTRATACION"):
                ws.cell(r, 11).fill = PatternFill("solid", fgColor=naranja_claro)
                ws.cell(r, 11).font = Font(bold=True, color="9A4D00")
            elif estado:
                ws.cell(r, 11).fill = PatternFill("solid", fgColor=celeste_claro)
                ws.cell(r, 11).font = Font(bold=True, color="246A75")

            # KPI (columna S): semáforo ejecutivo.
            kpi = _excel_texto(ws.cell(r, 19).value).upper()
            if kpi == "CUMPLE":
                ws.cell(r, 19).fill = PatternFill("solid", fgColor="C6EFCE")
                ws.cell(r, 19).font = Font(bold=True, color="006100")
            elif kpi == "NO CUMPLE":
                ws.cell(r, 19).fill = PatternFill("solid", fgColor="FFC7CE")
                ws.cell(r, 19).font = Font(bold=True, color="9C0006")
            elif kpi == "CANCELADA":
                ws.cell(r, 19).fill = PatternFill("solid", fgColor="E5E7EB")
                ws.cell(r, 19).font = Font(bold=True, color="374151")
            elif kpi == "EN TIEMPO":
                ws.cell(r, 19).fill = PatternFill("solid", fgColor="FFEB9C")
                ws.cell(r, 19).font = Font(bold=True, color="9C6500")

            r += 1

    last_row = max(r - 1, header_row)

    # ------------------------------------------------------------
    # TABLA, FILTROS, INMOVILIZACIÓN Y DIMENSIONES
    # ------------------------------------------------------------
    if last_row >= 5:
        tabla = Table(displayName="TablaRQSeleccion", ref=f"A{header_row}:U{last_row}")
        estilo_tabla = TableStyleInfo(
            name="TableStyleMedium4",
            showFirstColumn=False,
            showLastColumn=False,
            showRowStripes=False,
            showColumnStripes=False,
        )
        tabla.tableStyleInfo = estilo_tabla
        ws.add_table(tabla)
    else:
        ws.auto_filter.ref = f"A{header_row}:U{header_row}"

    ws.freeze_panes = "A5"

    widths = [
        17, 28, 18, 44, 32, 34, 23,
        23, 21, 17, 25, 19, 35, 19,
        66, 25, 19, 34, 17, 19, 56,
    ]
    for i, width in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = width

    # Filas compactas: aspecto de Excel operativo, sin perder legibilidad.
    for rownum in range(5, last_row + 1):
        ws.row_dimensions[rownum].height = 30

    # Fila separadora visual.
    ws.row_dimensions[3].height = 8
    for col in range(1, 22):
        ws.cell(3, col).fill = PatternFill("solid", fgColor=blanco)

    # Impresión más limpia.
    ws.print_title_rows = "1:4"
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.page_margins.left = 0.25
    ws.page_margins.right = 0.25
    ws.page_margins.top = 0.5
    ws.page_margins.bottom = 0.5

    output = BytesIO()
    wb.save(output)
    output.seek(0)

    filename = f"RQ_Seleccion_{datetime.now(TZ_COLOMBIA).strftime('%Y%m%d_%H%M%S')}.xlsx"

    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


# ============================================================
# KPI 1 - CONSULTA DE COBERTURA (NO SINCRONIZA ESTADO RQ)
# ============================================================

@router.get("/indicadores/cobertura")
def indicadores_cobertura_rq_seleccion(
    db: Session = Depends(get_db),
    current=Depends(require_seleccion_rq),
):
    """Devuelve RQ y coberturas con las mismas reglas de la bandeja.

    No modifica EstadoRQ ni registra actualizaciones de las RQ.
    El helper de festivos existente puede autoprovisionar el calendario
    FestivoColombia si el año consultado aún no está parametrizado.
    """
    rows = db.execute(text(CONSULTA_BASE_RQ_SELECCION + """
        WHERE COALESCE(rq."Activo", true) = true
              AND rq."EstadoRQ" <> 'CANCELADO'
          AND COALESCE(rq."EnviadoSeleccion", false) = true
          AND rq."FechaEnvioSeleccion" IS NOT NULL
          AND NULLIF(TRIM(COALESCE(rq."TipoRQ", '')), '') IS NOT NULL
        ORDER BY rq."FechaEnvioSeleccion" DESC, rq."IdRQOperaciones" DESC
    """)).mappings().all()
    items = [_serializar_rq_seleccion(db, row) for row in rows]
    return {"success": True, "total": len(items), "data": items}


# ============================================================
# DETALLE - DEBE IR AL FINAL PARA NO CAPTURAR /catalogos/...
# ============================================================

@router.get("/{id_rq_operaciones}")
def obtener_detalle_rq_seleccion(
    id_rq_operaciones: int,
    db: Session = Depends(get_db),
    current=Depends(require_seleccion_rq),
):
    row = _validar_rq(db, id_rq_operaciones, solo_consulta=True)
    return {
        "success": True,
        "message": "Detalle de RQ consultado correctamente.",
        "data": _serializar_rq_seleccion(db, row),
    }
