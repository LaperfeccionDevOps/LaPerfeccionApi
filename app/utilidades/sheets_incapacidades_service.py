import logging
import os
from datetime import date
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.orm import Session

from utilidades.drive_oauth_service import get_sheets_service


logger = logging.getLogger(__name__)


NOMBRE_HOJA = "INCAPACIDADES"

ARL_ACCIDENTE_TRABAJO = (
    "SEGUROS DE VIDA SURAMERICANA S.A."
)

ESTADOS_GOOGLE_SHEETS = {
    "PAGADO": "PAGADA",
    "NEGADO": "NEGADA",
    "SIN RECOBRO": "SIN RECOBRO",
    "SIN_RECOBRO": "SIN RECOBRO",
}

ESTADOS_PERMITIDOS_GOOGLE_SHEETS = {
    "APROBADA",
    "PENDIENTE RADICACION",
    "RADICADO",
    "EN PROCESO DE PAGO",
    "PAGADO",
    "NEGADO",
    "SIN RECOBRO",
    "SIN_RECOBRO",
}

ENCABEZADOS = [
    "AÑO",
    "MES",
    "DOCUMENTO",
    "NOMBRES Y APELLIDOS",
    "FECHA INICIAL",
    "FECHA FINAL",
    "DIAS TOTALES",
    "INDICADOR DE PRORROGA",
    "VALOR 3 DIAS",
    "DIAS (3)",
    "VALOR 2 DIAS",
    "DIAS (2)",
    "TIPO DE INCAPACIDAD",
    "EPS",
    "# RADICADO",
    "FECHA DE RADICADO",
    "FECHA DE PAGO",
    "VALOR PAGADO",
    "DIFERENCIA",
    "ESTADO INCAPACIDADES",
    "OBSERVACIONES",
    "IdIncapacidadTrabajador",
]


def _obtener_spreadsheet_id() -> str:
    spreadsheet_id = os.getenv(
        "GOOGLE_SHEETS_INCAPACIDADES_ID", ""
    ).strip()

    if not spreadsheet_id:
        raise RuntimeError(
            "No se ha configurado "
            "GOOGLE_SHEETS_INCAPACIDADES_ID."
        )

    return spreadsheet_id


def _formatear_fecha(valor):
    if valor is None or valor == "":
        return ""

    if isinstance(valor, date):
        return (valor - date(1899, 12, 30)).days

    raise ValueError(
        f"Formato de fecha no válido: {valor}"
    )


def _formatear_texto(valor) -> str:
    if valor is None:
        return ""

    return str(valor).strip()


def _formatear_valor(valor):
    if valor is None:
        return ""

    if isinstance(valor, Decimal):
        return float(valor)

    return valor


def obtener_datos_incapacidad(
    db: Session,
    id_incapacidad: int,
):
    consulta = text(
        """
        SELECT
            i."IdIncapacidadTrabajador",
            rp."NumeroIdentificacion",
            rp."Nombres",
            rp."Apellidos",
            i."FechaInicio",
            i."FechaFinal",
            i."DiasIncapacidad",
            i."EsProrroga",
            i."TipoIncapacidad",
            i."DescripcionTipoIncapacidad",
            te."Descripcion" AS "Eps",
            i."NumeroRadicado",
            i."FechaRadicacion",
            i."FechaPago",
            i."ValorPagado",
            i."Estado",
            i."CausalNegacion"
        FROM public."IncapacidadTrabajador" i
        INNER JOIN public."RegistroPersonal" rp
            ON rp."IdRegistroPersonal" =
               i."IdRegistroPersonal"
        LEFT JOIN public."TipoEps" te
            ON te."IdTipoEps" = rp."IdTipoEps"
        WHERE
            i."IdIncapacidadTrabajador" = :id_incapacidad
            AND i."Activo" = TRUE
            AND UPPER(COALESCE(i."Estado", ''))
                <> 'BORRADOR'
        LIMIT 1
        """
    )

    return db.execute(
        consulta,
        {
            "id_incapacidad": id_incapacidad,
        },
    ).mappings().first()


# INC-04.5.D.1: consulta preparada, deliberadamente no conectada
# al sincronizador. No publicar columnas financieras hasta autorizacion.
def obtener_liquidacion_para_google_sheets(db: Session, id_incapacidad: int):
    """Lee exclusivamente la version vigente; no calcula ni escribe."""
    from repositories.incapacidad_liquidacion_repo import (
        VERSIONES_REGLA_AUTORIZADAS,
    )

    fila = db.execute(text("""
        SELECT l."IdIncapacidadTrabajador", l."IdIncapacidadLiquidacion", l."Version",
               l."VersionRegla", l."FechaInicio", l."FechaFinal",
               l."DiasTotales", l."DiasEmpresa", l."DiasEntidad",
               l."DiasSinRecobro", l."ValorEmpresa", l."ValorEntidad",
               i."ValorPagado"
        FROM public."IncapacidadLiquidacion" l
        INNER JOIN public."IncapacidadTrabajador" i
            ON i."IdIncapacidadTrabajador" = l."IdIncapacidadTrabajador"
        WHERE l."IdIncapacidadTrabajador" = :id
          AND l."Vigente" = TRUE AND i."Activo" = TRUE
    """), {"id": id_incapacidad}).mappings().one_or_none()

    if fila is None:
        return None
    version = fila["VersionRegla"]
    if (not version or version.strip().upper().startswith("SIMULACION")
            or version not in VERSIONES_REGLA_AUTORIZADAS):
        raise ValueError("Liquidacion no autorizada para Google Sheets")
    return dict(fila)


# INC-04.5.D.2: configuracion cerrada hasta autorizacion de Nomina.
# No habilitar sin validar reglas, migracion y politica de datos manuales.
POLITICA_FINANCIERA_SHEETS = None


def construir_columnas_financieras(datos, liquidacion, *, politica):
    """Mapeo puro. No consulta servicios externos ni modifica registros."""
    from repositories.incapacidad_liquidacion_repo import (
        VERSIONES_REGLA_AUTORIZADAS,
    )

    if politica is None:
        return {}
    if liquidacion is None:
        return {}  # No reemplazar datos manuales por ceros o blancos.
    version = liquidacion["VersionRegla"]
    if (not isinstance(version, str)
            or version.strip().upper().startswith("SIMULACION")
            or version not in VERSIONES_REGLA_AUTORIZADAS):
        raise ValueError("Liquidacion no autorizada para Google Sheets")
    for campo in ("IdIncapacidadTrabajador", "FechaInicio", "FechaFinal", "ValorPagado"):
        if datos[campo] != liquidacion[campo]:
            raise ValueError("Datos de incapacidad y liquidacion inconsistentes")
    dias = [liquidacion[c] for c in ("DiasEmpresa", "DiasEntidad", "DiasSinRecobro")]
    if (any(type(d) is not int or d < 0 for d in dias)
            or sum(dias) != liquidacion["DiasTotales"]
            or sum(dias) != datos["DiasIncapacidad"]
            or sum(dias) != (datos["FechaFinal"] - datos["FechaInicio"]).days + 1):
        raise ValueError("Dias financieros inconsistentes")
    empresa, entidad = (liquidacion[c] for c in ("ValorEmpresa", "ValorEntidad"))
    pagado = datos["ValorPagado"]
    for valor in (empresa, entidad) + (() if pagado is None else (pagado,)):
        if not isinstance(valor, Decimal) or not valor.is_finite() or valor < 0:
            raise ValueError("Valor financiero invalido")

    # INC-04.9: J y S sin pago confirmadas por Nomina.
    # Mes y diferencia negativa siguen pendientes de confirmacion.
    mes = politica["mes"]
    dias_j = politica["dias_j"]
    sin_pago = politica["sin_pago"]
    negativos = politica["diferencia_negativa"]
    if (mes not in ("NUMERO", "NOMBRE")
            or dias_j != "ENTIDAD"
            or sin_pago != "VACIO"
            or type(negativos) is not bool):
        raise ValueError("Politica financiera Sheets invalida")
    meses = ("ENERO", "FEBRERO", "MARZO", "ABRIL", "MAYO", "JUNIO",
             "JULIO", "AGOSTO", "SEPTIEMBRE", "OCTUBRE", "NOVIEMBRE", "DICIEMBRE")
    numero_mes = datos["FechaInicio"].month
    if pagado is None:
        diferencia = ""
    else:
        diferencia = entidad - pagado
        if diferencia < 0 and not negativos:
            diferencia = Decimal("0")
    return {
        "B": numero_mes if mes == "NUMERO" else meses[numero_mes - 1],
        "I": _formatear_valor(entidad),
        "J": dias[1],
        "K": _formatear_valor(empresa),
        "L": dias[0],
        "S": _formatear_valor(diferencia),
    }


def construir_datos_google_sheets(datos) -> dict:
    fecha_inicio = datos["FechaInicio"]

    nombre_completo = (
        f'{datos["Nombres"] or ""} '
        f'{datos["Apellidos"] or ""}'
    ).strip().upper()

    tipo_incapacidad = _formatear_texto(
        datos["TipoIncapacidad"]
    ).upper()

    estado = _formatear_texto(
        datos["Estado"]
    ).upper()

    if tipo_incapacidad == "ACCIDENTE_TRABAJO":
        eps = ARL_ACCIDENTE_TRABAJO
    else:
        eps = _formatear_texto(
            datos["Eps"]
        ).upper()

    return {
        "A": fecha_inicio.year if fecha_inicio else "",
        "C": _formatear_texto(
            datos["NumeroIdentificacion"]
        ),
        "D": nombre_completo,
        "E": _formatear_fecha(datos["FechaInicio"]),
        "F": _formatear_fecha(datos["FechaFinal"]),
        "G": datos["DiasIncapacidad"],
        "H": "S" if datos["EsProrroga"] else "N",
        "M": _formatear_texto(
            datos["DescripcionTipoIncapacidad"]
        ).upper(),
        "N": eps,
        "O": _formatear_texto(datos["NumeroRadicado"]).upper(),
        "P": _formatear_fecha(datos["FechaRadicacion"]),
        "Q": _formatear_fecha(datos["FechaPago"]),
        "R": _formatear_valor(datos["ValorPagado"]),
        "T": ESTADOS_GOOGLE_SHEETS.get(estado, ""),
        "V": str(datos["IdIncapacidadTrabajador"]),
    }


def _validar_encabezados(
    service,
    spreadsheet_id: str,
) -> None:
    respuesta = (
        service.spreadsheets()
        .values()
        .get(
            spreadsheetId=spreadsheet_id,
            range=f"{NOMBRE_HOJA}!A1:V1",
        )
        .execute()
    )

    filas = respuesta.get("values", [])

    if not filas or filas[0] != ENCABEZADOS:
        raise RuntimeError(
            "Los encabezados del Google Sheets "
            "de incapacidades no coinciden "
            "con la estructura esperada."
        )


def _buscar_fila_incapacidad(
    service,
    spreadsheet_id: str,
    id_incapacidad: int,
):
    respuesta = (
        service.spreadsheets()
        .values()
        .get(
            spreadsheetId=spreadsheet_id,
            range=f"{NOMBRE_HOJA}!V2:V",
        )
        .execute()
    )

    filas = respuesta.get("values", [])
    identificador = str(id_incapacidad).strip()

    coincidencias = []

    for numero_fila, fila in enumerate(
        filas,
        start=2,
    ):
        if fila and str(fila[0]).strip() == identificador:
            coincidencias.append(numero_fila)

    if len(coincidencias) > 1:
        raise RuntimeError(
            f"Se encontraron filas duplicadas "
            f"para la incapacidad {id_incapacidad}."
        )

    return coincidencias[0] if coincidencias else None


def _crear_fila_incapacidad(
    service,
    spreadsheet_id: str,
    datos: dict,
):
    fila = [
        datos.get(chr(65 + indice), "")
        for indice in range(22)
    ]

    return (
        service.spreadsheets()
        .values()
        .append(
            spreadsheetId=spreadsheet_id,
            range=f"{NOMBRE_HOJA}!A1:V",
            valueInputOption="RAW",
            insertDataOption="INSERT_ROWS",
            body={
                "values": [fila],
            },
        )
        .execute()
    )


def _actualizar_fila_incapacidad(
    service,
    spreadsheet_id: str,
    numero_fila: int,
    datos: dict,
):
    actualizaciones = []

    for columna, valor in datos.items():
        actualizaciones.append(
            {
                "range": (
                    f"{NOMBRE_HOJA}!"
                    f"{columna}{numero_fila}"
                ),
                "values": [[valor]],
            }
        )

    return (
        service.spreadsheets()
        .values()
        .batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={
                "valueInputOption": "RAW",
                "data": actualizaciones,
            },
        )
        .execute()
    )


def _aplicar_formato_fechas(service, spreadsheet_id: str, numero_fila: int):
    metadata = service.spreadsheets().get(
        spreadsheetId=spreadsheet_id,
        fields="sheets(properties(sheetId,title))",
    ).execute()
    sheet_id = next(
        hoja["properties"]["sheetId"]
        for hoja in metadata["sheets"]
        if hoja["properties"]["title"] == NOMBRE_HOJA
    )
    solicitudes = []
    for columna in (4, 5, 15, 16):
        solicitudes.append({
            "repeatCell": {
                "range": {
                    "sheetId": sheet_id,
                    "startRowIndex": numero_fila - 1,
                    "endRowIndex": numero_fila,
                    "startColumnIndex": columna,
                    "endColumnIndex": columna + 1,
                },
                "cell": {"userEnteredFormat": {"numberFormat": {
                    "type": "DATE", "pattern": "dd/mm/yyyy",
                }}},
                "fields": "userEnteredFormat.numberFormat",
            }
        })
    service.spreadsheets().batchUpdate(
        spreadsheetId=spreadsheet_id,
        body={"requests": solicitudes},
    ).execute()


def _retirar_fila_incapacidad(service, spreadsheet_id: str, numero_fila: int):
    # No borrar información manual sin una política de conservación aprobada.
    respuesta = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=f"{NOMBRE_HOJA}!A{numero_fila}:V{numero_fila}",
        valueRenderOption="FORMULA",
    ).execute()
    fila = (respuesta.get("values") or [[]])[0]
    if any(len(fila) > i and fila[i] not in (None, "")
           for i in (1, 8, 9, 10, 11, 18, 20)):
        raise RuntimeError("Retiro pendiente: la fila contiene datos manuales o pendientes de definición.")

    # Limpiar únicamente el registro, sin desplazar otras filas ni sus formatos.
    return service.spreadsheets().values().clear(
        spreadsheetId=spreadsheet_id,
        range=f"{NOMBRE_HOJA}!A{numero_fila}:V{numero_fila}",
        body={},
    ).execute()


def sincronizar_incapacidad_google_sheets(
    db: Session,
    id_incapacidad: int,
) -> dict:
    try:
        datos = obtener_datos_incapacidad(
            db=db,
            id_incapacidad=id_incapacidad,
        )

        spreadsheet_id = _obtener_spreadsheet_id()

        service = get_sheets_service()

        _validar_encabezados(
            service=service,
            spreadsheet_id=spreadsheet_id,
        )

        numero_fila = _buscar_fila_incapacidad(
            service=service,
            spreadsheet_id=spreadsheet_id,
            id_incapacidad=id_incapacidad,
        )

        estado = _formatear_texto(datos["Estado"]).upper() if datos else ""

        if estado not in ESTADOS_PERMITIDOS_GOOGLE_SHEETS:
            if numero_fila is not None:
                _retirar_fila_incapacidad(service, spreadsheet_id, numero_fila)
                accion = "RETIRADA"
            else:
                accion = "EXCLUIDA"
            logger.info("Incapacidad %s sincronizada: %s", id_incapacidad, accion)
            return {"success": True, "id_incapacidad": id_incapacidad, "accion": accion}

        datos_sheet = construir_datos_google_sheets(datos)
        if estado == "NEGADO":
            datos_sheet["U"] = (datos["CausalNegacion"] or "").upper()

        if numero_fila is None:
            _crear_fila_incapacidad(
                service=service,
                spreadsheet_id=spreadsheet_id,
                datos=datos_sheet,
            )

            numero_fila = _buscar_fila_incapacidad(
                service, spreadsheet_id, id_incapacidad
            )
            if numero_fila is None:
                raise RuntimeError("No se encontró la fila recién creada.")
            accion = "CREADA"

        else:
            _actualizar_fila_incapacidad(
                service=service,
                spreadsheet_id=spreadsheet_id,
                numero_fila=numero_fila,
                datos=datos_sheet,
            )

            accion = "ACTUALIZADA"

        _aplicar_formato_fechas(service, spreadsheet_id, numero_fila)

        logger.info(
            "Incapacidad %s sincronizada: %s",
            id_incapacidad,
            accion,
        )

        return {
            "success": True,
            "id_incapacidad": id_incapacidad,
            "accion": accion,
        }

    except Exception:
        logger.exception(
            "Error sincronizando incapacidad %s "
            "con Google Sheets.",
            id_incapacidad,
        )

        return {
            "success": False,
            "id_incapacidad": id_incapacidad,
            "message": (
                "No fue posible sincronizar "
                "la incapacidad con Google Sheets."
            ),
        }
