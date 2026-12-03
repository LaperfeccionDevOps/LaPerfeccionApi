
"""Servicio de coordinacion de liquidaciones.

INC-04: simulacion financiera y validacion de fuentes.

No confirma transacciones.
No modifica Google Sheets.
No ejecuta pagos.
"""

from decimal import Decimal

from repositories.incapacidad_liquidacion_repo import (
    IncapacidadLiquidacionRepo,
)

from services.calculo_incapacidades_service import (
    Reglas,
    calcular,
)


class LiquidacionIncapacidadesService:

    def __init__(self, db):

        self.db = db

        self.repo = IncapacidadLiquidacionRepo(db)

    # =====================================================
    # 1. VALIDAR FUENTES FINANCIERAS
    # =====================================================

    def validar_fuentes(self, fuentes):

        incapacidad = fuentes["incapacidad"]
        salario = fuentes["salario"]
        minimo = fuentes["minimo"]

        persona = incapacidad["IdRegistroPersonal"]

        if salario["IdRegistroPersonal"] != persona:

            raise ValueError(
                "El salario no pertenece al trabajador"
            )

        inicio = incapacidad["FechaInicio"]
        fin = incapacidad["FechaFinal"]

        if inicio is None or fin is None:

            raise ValueError(
                "La incapacidad no tiene fechas validas"
            )

        if fin < inicio:

            raise ValueError(
                "La fecha final es anterior a la inicial"
            )

        dias = (fin - inicio).days + 1

        if dias != incapacidad["DiasIncapacidad"]:

            raise ValueError(
                "Los dias registrados no coinciden "
                "con las fechas de incapacidad"
            )

        referencia = fuentes["FechaReferenciaSalarial"]
        informacion = self.validar_evento(fuentes)
        evento = informacion.get("Evento")
        referencia_esperada = (
            evento["FechaInicioEvento"] if evento is not None else inicio
        )
        if referencia != referencia_esperada or referencia > inicio:
            raise ValueError("Fecha de referencia salarial incompatible con el evento")

        if salario["FechaDesde"] > referencia:

            raise ValueError(
                "La vigencia salarial es posterior "
                "al inicio del evento"
            )

        fecha_hasta = salario["FechaHasta"]

        if (
            fecha_hasta is not None
            and fecha_hasta < referencia
        ):

            raise ValueError(
                "La vigencia salarial ya estaba cerrada"
            )

        for nombre, valor in (
            (
                "Salario basico",
                salario["SalarioBasico"]
            ),
            (
                "Salario minimo",
                minimo["SalarioMinimo"]
            )
        ):

            if (
                not isinstance(valor, Decimal)
                or not valor.is_finite()
                or valor <= 0
            ):

                raise ValueError(
                    f"{nombre} invalido"
                )

        return dias

    # =====================================================
    # 2. CLASIFICACION DE ORIGEN
    # =====================================================

    @staticmethod
    def obtener_origen(tipo):

        if tipo in (
            "INCAPACIDAD_1_2_DIAS",
            "INCAPACIDAD_3_MAS_DIAS",
            "ACCIDENTE_TRANSITO"
        ):

            return "EPS"

        if tipo == "ACCIDENTE_TRABAJO":

            return "ARL"

        if tipo == "LICENCIA_MATERNA":

            return "MATERNIDAD"

        if tipo == "LICENCIA_PATERNA":

            return "PATERNIDAD"

        raise ValueError(
            "Tipo de incapacidad desconocido"
        )

    # =====================================================
    # 3. VALIDAR EVENTO EXISTENTE
    # =====================================================

    def validar_evento(self, fuentes):

        incapacidad = fuentes["incapacidad"]
        salario = fuentes["salario"]

        id_evento = incapacidad["IdIncapacidadEvento"]

        if id_evento is None:

            if incapacidad["EsProrroga"]:

                raise ValueError(
                    "La prorroga no tiene un evento asociado"
                )

            return {
                "IdIncapacidadEvento": None,
                "DiasPrevios": 0,
                "ContinuidadValidada": False
            }

        evento = self.repo.obtener_evento(
            id_evento
        )

        if evento is None or not evento["Activo"]:

            raise ValueError(
                "El evento no existe o esta inactivo"
            )

        if (
            evento["IdRegistroPersonal"]
            != incapacidad["IdRegistroPersonal"]
        ):

            raise ValueError(
                "El evento pertenece a otro trabajador"
            )

        if (
            evento["IdVinculacionLaboral"]
            != salario["IdVinculacionLaboral"]
        ):

            raise ValueError(
                "El evento pertenece a otro ciclo laboral"
            )

        if (
            incapacidad["FechaInicio"]
            < evento["FechaInicioEvento"]
        ):

            raise ValueError(
                "La incapacidad es anterior al evento"
            )

        return {
            "IdIncapacidadEvento": id_evento,
            "Evento": evento,
            "ContinuidadValidada": False
        }

    # =====================================================
    # 4. VALIDAR SECUENCIA DEL EVENTO
    # =====================================================

    @staticmethod
    def validar_continuidad_fechas(inicio, fin_anterior, origen):
        """Valida el intervalo sin sumar dias de interrupcion al evento."""
        interrupcion = (inicio - fin_anterior).days - 1
        if interrupcion < 0:
            raise ValueError("Las incapacidades tienen fechas superpuestas")
        limite = 30 if origen == "EPS" else 0
        if interrupcion > limite:
            raise ValueError(
                "La interrupcion entre incapacidades supera los 30 dias calendario"
                if origen == "EPS" else
                "La prorroga debe iniciar al dia siguiente de finalizar la incapacidad anterior"
            )

    def obtener_dias_previos(self, fuentes):

        incapacidad = fuentes["incapacidad"]

        informacion = self.validar_evento(
            fuentes
        )

        id_evento = informacion[
            "IdIncapacidadEvento"
        ]

        if id_evento is None:

            return 0

        evento = informacion["Evento"]

        registros = (
            self.repo.obtener_incapacidades_evento(
                id_evento
            )
        )

        id_actual = incapacidad[
            "IdIncapacidadTrabajador"
        ]

        inicio_actual = incapacidad["FechaInicio"]

        origen_actual = self.obtener_origen(
            incapacidad["TipoIncapacidad"]
        )

        if incapacidad["EsProrroga"] and origen_actual in ("PATERNIDAD", "MATERNIDAD"):
            raise ValueError("Este tipo de licencia no admite prorrogas")

        if not any(
            fila["IdIncapacidadTrabajador"] == id_actual
            for fila in registros
        ):

            raise ValueError(
                "La incapacidad no figura en su evento"
            )

        anteriores = []

        for fila in registros:

            if fila["IdIncapacidadTrabajador"] == id_actual:

                continue

            if (
                fila["FechaInicio"]
                <= incapacidad["FechaFinal"]
                and fila["FechaFinal"]
                >= inicio_actual
            ):

                raise ValueError(
                    "Existen incapacidades superpuestas "
                    "dentro del evento"
                )

            if fila["FechaInicio"] < inicio_actual:

                anteriores.append(fila)

        if not incapacidad["EsProrroga"]:

            if anteriores:

                raise ValueError(
                    "Una incapacidad inicial no puede "
                    "tener incapacidades anteriores "
                    "dentro del mismo evento"
                )

            if inicio_actual != evento["FechaInicioEvento"]:

                raise ValueError(
                    "La fecha inicial no coincide "
                    "con el inicio del evento"
                )

            return 0

        if not anteriores:

            raise ValueError(
                "No existe incapacidad inicial "
                "para la prorroga"
            )

        dias_previos = 0

        anterior = None

        estados_permitidos = {
            "APROBADA",
            "PENDIENTE RADICACION",
            "RADICADO",
            "EN PROCESO DE PAGO",
            "PAGADO",
            "NEGADO",
            "SIN RECOBRO",
            "SIN_RECOBRO"
        }

        for posicion, fila in enumerate(anteriores):

            if (
                fila["IdRegistroPersonal"]
                != incapacidad["IdRegistroPersonal"]
            ):

                raise ValueError(
                    "El evento contiene otro trabajador"
                )

            estado = str(
                fila["Estado"] or ""
            ).strip().upper()

            if estado not in estados_permitidos:

                raise ValueError(
                    "Existe una incapacidad anterior "
                    "sin gestion valida de Nomina"
                )

            if (
                self.obtener_origen(
                    fila["TipoIncapacidad"]
                )
                != origen_actual
            ):

                raise ValueError(
                    "El evento contiene origenes "
                    "de incapacidad incompatibles"
                )

            dias = (
                fila["FechaFinal"]
                - fila["FechaInicio"]
            ).days + 1

            if (
                dias <= 0
                or dias != fila["DiasIncapacidad"]
            ):

                raise ValueError(
                    "Dias anteriores inconsistentes"
                )

            if posicion == 0:

                if fila["EsProrroga"]:

                    raise ValueError(
                        "El evento comienza con una prorroga"
                    )

                if (
                    fila["FechaInicio"]
                    != evento["FechaInicioEvento"]
                ):

                    raise ValueError(
                        "Inicio del evento inconsistente"
                    )

            else:

                if not fila["EsProrroga"]:

                    raise ValueError(
                        "El evento contiene mas de "
                        "una incapacidad inicial"
                    )

                if (
                    fila["FechaInicio"]
                    <= anterior["FechaFinal"]
                ):

                    raise ValueError(
                        "Existen incapacidades anteriores "
                        "superpuestas"
                    )

                self.validar_continuidad_fechas(
                    fila["FechaInicio"], anterior["FechaFinal"], origen_actual
                )

            dias_previos += dias

            anterior = fila

        self.validar_continuidad_fechas(
            inicio_actual, anterior["FechaFinal"], origen_actual
        )

        # Se acumulan solo dias registrados, sin sumar interrupciones.
        # Se permiten diagnosticos diferentes dentro del evento.
        # La asociacion no constituye una validacion clinica automatica.

        return dias_previos

    # =====================================================
    # 5. SIMULAR LIQUIDACION FINANCIERA
    # =====================================================

    def simular(
        self,
        id_incapacidad,
        reglas: Reglas
    ):

        if not isinstance(reglas, Reglas):

            raise TypeError(
                "Se requieren reglas de simulacion validas"
            )

        if not reglas.version.upper().startswith(
            "SIMULACION"
        ):

            raise ValueError(
                "Solo se permiten reglas de simulacion"
            )

        fuentes = self.repo.obtener_fuentes(
            id_incapacidad
        )

        self.validar_fuentes(fuentes)

        incapacidad = fuentes["incapacidad"]
        salario = fuentes["salario"]
        minimo = fuentes["minimo"]

        dias_previos = self.obtener_dias_previos(
            fuentes
        )

        resultado = calcular(

            inicio=incapacidad["FechaInicio"],

            fin=incapacidad["FechaFinal"],

            salario=salario["SalarioBasico"],

            minimo=minimo["SalarioMinimo"],

            tipo=incapacidad["TipoIncapacidad"],

            prorroga=incapacidad["EsProrroga"],

            dias_previos=dias_previos,

            reglas=reglas
        )

        self.repo.validar_integridad(
            incapacidad,
            resultado
        )

        return {

            "EsSimulacion": True,

            "IdIncapacidadTrabajador": id_incapacidad,

            "IdRegistroPersonal": incapacidad[
                "IdRegistroPersonal"
            ],

            "IdIncapacidadEvento": incapacidad[
                "IdIncapacidadEvento"
            ],

            "IdHistorialSalario": salario[
                "IdHistorialSalario"
            ],

            "IdParametroSalarioMinimo": minimo[
                "IdParametroSalarioMinimo"
            ],

            "FechaReferenciaSalarial": fuentes["FechaReferenciaSalarial"],

            "SalarioBasico": salario[
                "SalarioBasico"
            ],

            "SalarioMinimo": minimo[
                "SalarioMinimo"
            ],

            "FuenteSalario": salario[
                "FuenteSalario"
            ],

            "DiasPrevios": dias_previos,

            "ContinuidadClinicaValidada": False,

            "ReglasFinancierasAutorizadas": False,

            "Resultado": resultado
        }

    # =====================================================
    # 6. CONSULTAR LIQUIDACION EXISTENTE
    # =====================================================

    def consultar_liquidacion(
        self,
        id_incapacidad
    ):

        liquidacion = (
            self.repo.obtener_liquidacion_vigente(
                id_incapacidad
            )
        )

        if liquidacion is None:

            return None

        detalle = (
            self.repo.obtener_detalle_liquidacion(
                liquidacion["IdIncapacidadLiquidacion"]
            )
        )

        return {
            "Liquidacion": liquidacion,
            "Detalle": detalle
        }

    # =====================================================
    # 7. CONSULTAR HISTORIAL FINANCIERO
    # =====================================================

    def consultar_historial(
        self,
        id_incapacidad
    ):

        return self.repo.obtener_historial_liquidaciones(
            id_incapacidad
        )

    # =====================================================
    # 8. PROTECCION DE LIQUIDACION DEFINITIVA
    # =====================================================

    def simular_reliquidacion(
        self,
        id_incapacidad,
        reglas: Reglas,
        *,
        id_liquidacion_esperada
    ):
        """Vista previa de una correccion; no autoriza ni escribe datos."""
        if (type(id_liquidacion_esperada) is not int
                or id_liquidacion_esperada <= 0):
            raise ValueError("Identificador de liquidacion vigente obligatorio")

        anterior = self.consultar_liquidacion(id_incapacidad)
        if (anterior is None or anterior["Liquidacion"][
                "IdIncapacidadLiquidacion"] != id_liquidacion_esperada):
            raise ValueError("La liquidacion vigente cambio")

        simulacion = self.simular(id_incapacidad, reglas)
        vigente = self.repo.obtener_liquidacion_vigente(id_incapacidad)
        if (vigente is None or vigente[
                "IdIncapacidadLiquidacion"] != id_liquidacion_esperada):
            raise ValueError("La liquidacion vigente cambio")

        resultado = simulacion["Resultado"]
        simulacion.update({
            "EsReliquidacion": True,
            "IdLiquidacionEsperada": id_liquidacion_esperada,
            "VersionAnterior": vigente["Version"],
            "LiquidacionAnterior": anterior,
            "DiferenciaEmpresa": resultado["ValorEmpresa"] - vigente["ValorEmpresa"],
            "DiferenciaEntidad": resultado["ValorEntidad"] - vigente["ValorEntidad"],
            "ReliquidacionAutorizada": False,
        })
        return simulacion

    def preparar_liquidacion_para_aprobacion(self, id_incapacidad, reglas: Reglas):
        """Prevalidacion de solo lectura; no autoriza la aprobacion.

        La asociacion de eventos y la persistencia quedan pendientes de
        autorizacion. El llamador no debe usar esta vista previa para
        aprobar, encolar ni confirmar una transaccion financiera.
        """
        if type(id_incapacidad) is not int or id_incapacidad <= 0:
            raise ValueError("Identificador de incapacidad invalido")

        preparacion = self.simular(id_incapacidad, reglas)
        preparacion.update({
            "AprobacionFinancieraAutorizada": False,
            "PersistenciaAutorizada": False,
        })
        return preparacion

    def liquidar(self, id_incapacidad, usuario, *, id_evento=None):
        """Prepara y persiste dentro de la transaccion del llamador.

        No cambia el estado, encola, confirma ni ejecuta servicios externos.
        La lista de versiones del repositorio sigue siendo el bloqueo maestro.
        """
        from repositories.incapacidad_liquidacion_repo import (
            VERSIONES_REGLA_AUTORIZADAS,
        )

        version = "INC04-NOMINA-V1"
        if version not in VERSIONES_REGLA_AUTORIZADAS:
            raise ValueError("Liquidacion definitiva deshabilitada hasta validacion integral")
        if type(id_incapacidad) is not int or id_incapacidad <= 0:
            raise ValueError("Identificador de incapacidad invalido")
        if not isinstance(usuario, str) or not usuario.strip():
            raise ValueError("Usuario de liquidacion obligatorio")
        if id_evento is not None and (type(id_evento) is not int or id_evento <= 0):
            raise ValueError("Identificador de evento invalido")

        inicial = self.repo._obtener_incapacidad_activa(id_incapacidad)
        persona = inicial["IdRegistroPersonal"]
        self.repo.bloquear_trabajador(persona)
        incapacidad = self.repo.bloquear_incapacidad(id_incapacidad)
        if incapacidad["IdRegistroPersonal"] != persona:
            raise ValueError("El trabajador de la incapacidad cambio")
        if str(incapacidad["Estado"] or "").strip().upper() != "REGISTRADA":
            raise ValueError("Liquidacion inicial requiere incapacidad registrada")
        if self.repo.obtener_historial_liquidaciones(id_incapacidad):
            raise ValueError("La incapacidad ya tiene historial de liquidacion")

        asociado = incapacidad["IdIncapacidadEvento"]
        if asociado is not None and id_evento is not None and asociado != id_evento:
            raise ValueError("La incapacidad ya pertenece a otro evento")
        if incapacidad["EsProrroga"]:
            if self.obtener_origen(incapacidad["TipoIncapacidad"]) in ("MATERNIDAD", "PATERNIDAD"):
                raise ValueError("Este tipo de licencia no admite prorrogas")
            elegido = asociado if asociado is not None else id_evento
            if elegido is None:
                raise ValueError("Seleccione un evento previo del aplicativo para la prorroga")
        else:
            if id_evento is not None and id_evento != asociado:
                raise ValueError("Una incapacidad inicial requiere su propio evento")
            elegido = asociado

        with self.db.begin_nested():
            if elegido is None:
                fuentes = self.repo.obtener_fuentes(id_incapacidad)
                self.validar_fuentes(fuentes)
                evento = self.repo.crear_evento(
                    persona, fuentes["salario"]["IdVinculacionLaboral"],
                    incapacidad["FechaInicio"], usuario,
                )
                elegido = evento["IdIncapacidadEvento"]
            self.repo.asociar_evento(id_incapacidad, elegido)
            fuentes = self.repo.obtener_fuentes(id_incapacidad)
            self.validar_fuentes(fuentes)
            dias_previos = self.obtener_dias_previos(fuentes)
            actual = fuentes["incapacidad"]
            if actual["EsProrroga"]:
                for previa in self.repo.obtener_incapacidades_evento(elegido):
                    if previa["FechaInicio"] >= actual["FechaInicio"]:
                        continue
                    vigente = self.repo.obtener_liquidacion_vigente(previa["IdIncapacidadTrabajador"])
                    if (vigente is None or vigente["VersionRegla"] not in VERSIONES_REGLA_AUTORIZADAS
                            or vigente["FechaReferenciaSalarial"] != fuentes["FechaReferenciaSalarial"]
                            or vigente["SalarioBasico"] != fuentes["salario"]["SalarioBasico"]
                            or vigente["SalarioMinimo"] != fuentes["minimo"]["SalarioMinimo"]):
                        raise ValueError("Antecedente sin liquidacion autorizada o con base salarial diferente")
            reglas = Reglas(tasa_eps=Decimal("0.6667"), piso_al_50=True,
                            redondeo="TOTAL", version=version)
            resultado = calcular(
                inicio=actual["FechaInicio"], fin=actual["FechaFinal"],
                salario=fuentes["salario"]["SalarioBasico"],
                minimo=fuentes["minimo"]["SalarioMinimo"],
                tipo=actual["TipoIncapacidad"], prorroga=actual["EsProrroga"],
                dias_previos=dias_previos, reglas=reglas,
            )
            self.repo.validar_integridad(actual, resultado)
            return self.repo.guardar_liquidacion(
                id_incapacidad, fuentes, resultado, usuario,
                "Liquidacion inicial por aprobacion de Nomina",
            )

    def reliquidar(self, *args, **kwargs):
        raise ValueError(
            "Reliquidacion definitiva deshabilitada. "
            "Pendiente autorizacion de reglas y politica de correcciones."
        )
