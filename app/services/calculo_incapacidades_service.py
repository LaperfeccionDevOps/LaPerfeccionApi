
"""Motor puro de simulacion.
No escribe en BD ni llama servicios externos.
"""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP, localcontext


D = Decimal


@dataclass(frozen=True)
class Reglas:

    tasa_eps: Decimal
    piso_al_50: bool
    redondeo: str
    version: str


def calcular(
    *,
    inicio: date,
    fin: date,
    salario: Decimal,
    minimo: Decimal,
    tipo: str,
    prorroga: bool,
    dias_previos: int,
    reglas: Reglas
):
    """
    Simula la liquidacion de una incapacidad.

    Los dias previos deben proceder de un evento validado.
    El salario y el minimo corresponden al inicio del evento original.
    No establece automaticamente relaciones entre eventos.
    """

    # =====================================================
    # 1. VALIDACIONES FINANCIERAS
    # =====================================================

    if not isinstance(salario, D) or not isinstance(minimo, D):
        raise ValueError("Salarios deben ser Decimal")

    if (
        not salario.is_finite()
        or not minimo.is_finite()
        or min(salario, minimo) <= 0
    ):
        raise ValueError("Salarios invalidos")

    if (
        fin < inicio
        or (fin - inicio).days >= 3650
        or type(dias_previos) is not int
        or dias_previos < 0
    ):
        raise ValueError(
            "Fechas o dias acumulados invalidos"
        )

    if prorroga != (dias_previos > 0):
        raise ValueError(
            "Prorroga requiere evento previo validado"
        )

    if (
        not isinstance(reglas.tasa_eps, D)
        or not reglas.tasa_eps.is_finite()
        or not D(0) < reglas.tasa_eps <= D(1)
    ):
        raise ValueError("Tasa EPS invalida")

    if (
        reglas.redondeo not in ("DIA", "TRAMO", "TOTAL")
        or not reglas.version.strip()
        or type(reglas.piso_al_50) is not bool
    ):
        raise ValueError("Politica incompleta")

    if not reglas.version.upper().startswith("SIMULACION") and (
        reglas.tasa_eps != D("0.6667")
        or not reglas.piso_al_50
        or reglas.redondeo != "TOTAL"
    ):
        raise ValueError("Reglas definitivas requieren 66.67%, piso al 50% y redondeo TOTAL")

    # =====================================================
    # 2. VALIDACION DEL TIPO DE INCAPACIDAD
    # =====================================================

    if tipo not in (
        "INCAPACIDAD_1_2_DIAS",
        "INCAPACIDAD_3_MAS_DIAS",
        "ACCIDENTE_TRANSITO",
        "ACCIDENTE_TRABAJO",
        "LICENCIA_MATERNA",
        "LICENCIA_PATERNA"
    ):
        raise ValueError(
            "Tipo sin regla confirmada"
        )

    total = (fin - inicio).days + 1

    if (
        (
            tipo == "INCAPACIDAD_1_2_DIAS"
            and total not in (1, 2)
        )
        or (
            tipo == "INCAPACIDAD_3_MAS_DIAS"
            and total < 3
        )
    ):
        raise ValueError(
            "Dias incompatibles con tipo"
        )

    if tipo == "LICENCIA_PATERNA" and prorroga:
        raise ValueError("La licencia de paternidad no admite prorrogas")

    if tipo == "LICENCIA_MATERNA" and prorroga:
        raise ValueError(
            "Prorroga de licencia sin regla confirmada"
        )

    # =====================================================
    # 3. CALCULO DE SALARIOS DIARIOS
    # =====================================================

    with localcontext() as ctx:

        ctx.prec = 40

        diario = salario / D(30)
        piso = minimo / D(30)

        tramos = []

        # =================================================
        # 4. DISTRIBUCION DE DIAS Y RESPONSABLES
        # =================================================

        for offset in range(total):

            dia = dias_previos + offset + 1
            fecha = inicio + timedelta(days=offset)

            aplica = False

            # LICENCIAS DE MATERNIDAD Y PATERNIDAD

            if tipo in ("LICENCIA_MATERNA", "LICENCIA_PATERNA"):

                responsable = "EPS"
                tasa = D(1)

            # ACCIDENTE DE TRABAJO

            elif tipo == "ACCIDENTE_TRABAJO":

                responsable = (
                    "EMPRESA" if dia == 1 else "ARL"
                )

                tasa = D(1)

            # ENFERMEDAD GENERAL O ACCIDENTE DE TRANSITO

            elif dia <= 2 and not prorroga:

                responsable = "EMPRESA"
                tasa = D(1)

            # DIAS POSTERIORES AL 180

            elif dia > 180:

                responsable = "SIN_RECOBRO"
                tasa = D(0)

            # DIAS A CARGO DE LA EPS

            else:

                responsable = "EPS"

                tasa = (
                    reglas.tasa_eps
                    if dia < 90
                    else D("0.5")
                )

                aplica = (
                    dia < 90
                    or reglas.piso_al_50
                )

            # =============================================
            # 5. CALCULO DEL VALOR DIARIO
            # =============================================

            valor = diario * tasa

            if aplica:
                valor = max(valor, piso)

            clave = (
                responsable,
                tasa,
                aplica,
                valor
            )

            # =============================================
            # 6. AGRUPACION DE TRAMOS
            # =============================================

            if tramos and tramos[-1]["clave"] == clave:

                t = tramos[-1]

                t["FechaHasta"] = fecha
                t["DiaAcumuladoHasta"] = dia
                t["Dias"] += 1

            else:

                tramos.append(
                    dict(
                        clave=clave,
                        FechaDesde=fecha,
                        FechaHasta=fecha,
                        Dias=1,
                        DiaAcumuladoDesde=dia,
                        DiaAcumuladoHasta=dia,
                        ResponsablePago=responsable,
                        Porcentaje=tasa * 100,
                        SalarioDiario=diario,
                        SalarioMinimoDiario=piso,
                        ValorDiarioAplicado=valor,
                        AplicaPisoMinimo=aplica
                    )
                )

        # =================================================
        # 7. REDONDEO FINANCIERO
        # =================================================

        # Redondeo acumulado por responsable: el detalle suma exactamente
        # el total redondeado, sin redondear cada dia ni cada tramo aislado.
        acumulados = {}
        for orden, t in enumerate(tramos, 1):

            t.pop("clave")

            t["Orden"] = orden

            v = t["ValorDiarioAplicado"]

            if reglas.redondeo == "DIA":

                t["ValorTramo"] = (
                    v.quantize(
                        D(1),
                        rounding=ROUND_HALF_UP
                    )
                    * t["Dias"]
                )

            elif reglas.redondeo == "TOTAL":
                responsable = t["ResponsablePago"]
                anterior = acumulados.get(responsable, D(0))
                actual = anterior + v * t["Dias"]
                t["ValorTramo"] = (
                    actual.quantize(D(1), rounding=ROUND_HALF_UP)
                    - anterior.quantize(D(1), rounding=ROUND_HALF_UP)
                )
                acumulados[responsable] = actual

            else:

                t["ValorTramo"] = (
                    v * t["Dias"]
                ).quantize(
                    D(1),
                    rounding=ROUND_HALF_UP
                )

        # =================================================
        # 8. CLASIFICACION DE RESPONSABILIDADES
        # =================================================

        empresa = [
            t for t in tramos
            if t["ResponsablePago"] == "EMPRESA"
        ]

        entidad = [
            t for t in tramos
            if t["ResponsablePago"] in ("EPS", "ARL")
        ]

        sin = [
            t for t in tramos
            if t["ResponsablePago"] == "SIN_RECOBRO"
        ]

        # =================================================
        # 9. RESULTADO CONSOLIDADO
        # =================================================

        return dict(

            DiasTotales=total,

            DiasEmpresa=sum(
                t["Dias"] for t in empresa
            ),

            DiasEntidad=sum(
                t["Dias"] for t in entidad
            ),

            DiasSinRecobro=sum(
                t["Dias"] for t in sin
            ),

            ValorEmpresa=sum(
                (
                    t["ValorTramo"]
                    for t in empresa
                ),
                D(0)
            ),

            ValorEntidad=sum(
                (
                    t["ValorTramo"]
                    for t in entidad
                ),
                D(0)
            ),

            VersionRegla=reglas.version,

            Detalle=tramos
        )
