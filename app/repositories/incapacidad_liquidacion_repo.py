
"""Repositorio de eventos y liquidaciones de incapacidades.

La transaccion pertenece al servicio llamador.
No ejecuta commit ni llamadas a servicios externos.
"""

import json
from decimal import Decimal

from sqlalchemy import text

from repositories.gestion_salarial_repo import GestionSalarialRepo


# Version financiera definida por Nomina; integracion sujeta a pruebas QA.
VERSIONES_REGLA_AUTORIZADAS = frozenset({"INC04-NOMINA-V1"})


class IncapacidadLiquidacionRepo:

    def __init__(self, db):
        self.db = db

    # =====================================================
    # 1. METODOS INTERNOS
    # =====================================================

    def _una_fila(self, consulta, parametros):

        fila = self.db.execute(
            text(consulta),
            parametros
        ).mappings().one_or_none()

        if fila is None:
            raise ValueError(
                "No se encontro el registro esperado"
            )

        return dict(fila)

    # =====================================================
    # 2. CONSULTA DE FUENTES SALARIALES
    # =====================================================

    def _obtener_incapacidad_activa(self, id_incapacidad):

        fila = self.db.execute(
            text("""
                SELECT
                    "IdIncapacidadTrabajador",
                    "IdRegistroPersonal",
                    "FechaInicio",
                    "FechaFinal",
                    "DiasIncapacidad",
                    "Estado",
                    "TipoIncapacidad",
                    "EsProrroga",
                    "IdIncapacidadEvento"
                FROM public."IncapacidadTrabajador"
                WHERE "IdIncapacidadTrabajador" = :id
                  AND "Activo" = TRUE
            """),
            {
                "id": id_incapacidad
            }
        ).mappings().one_or_none()

        if fila is None:
            raise ValueError(
                "Incapacidad activa no encontrada"
            )

        return dict(fila)

    def obtener_fuentes(self, id_incapacidad):

        fila = self._obtener_incapacidad_activa(id_incapacidad)
        return self._obtener_fuentes_incapacidad(fila)

    def _obtener_fuentes_incapacidad(self, fila, evento=None):

        inicio = fila["FechaInicio"]
        fecha = inicio
        persona = fila["IdRegistroPersonal"]
        id_evento = fila["IdIncapacidadEvento"]

        if evento is None and id_evento is not None:
            evento = self.obtener_evento(id_evento)
            if evento is None:
                raise ValueError("Evento de incapacidad no encontrado")

        if evento is not None:
            if (not evento["Activo"]
                    or evento["IdRegistroPersonal"] != persona
                    or (id_evento is not None
                        and evento["IdIncapacidadEvento"] != id_evento)):
                raise ValueError("Evento incompatible con la incapacidad")
            fecha = evento["FechaInicioEvento"]
            if fecha is None or inicio is None or fecha > inicio:
                raise ValueError("Fecha inicial del evento invalida")
            if fila["EsProrroga"]:
                if fecha >= inicio:
                    raise ValueError("La prorroga debe ser posterior al inicio del evento")
            elif fecha != inicio:
                raise ValueError("La incapacidad inicial no coincide con el evento")
        elif fila["EsProrroga"]:
            raise ValueError("La prorroga requiere un evento previo del aplicativo")

        if fecha is None:
            raise ValueError("Fecha de referencia salarial obligatoria")

        salarios = GestionSalarialRepo(
            self.db
        ).obtener_salario_por_fecha(
            fila["IdRegistroPersonal"],
            fecha
        )

        if len(salarios) != 1:
            raise ValueError(
                "No existe una vigencia salarial unica "
                "para la fecha de inicio del evento"
            )

        if evento is not None:
            if salarios[0]["IdVinculacionLaboral"] != evento["IdVinculacionLaboral"]:
                raise ValueError("El salario original no corresponde al ciclo del evento")
            # La vigencia actual solo verifica el ciclo; no aporta el valor salarial.
            if fila["EsProrroga"]:
                vigencias_actuales = GestionSalarialRepo(self.db).obtener_salario_por_fecha(
                    persona, inicio
                )
                if (len(vigencias_actuales) != 1
                        or vigencias_actuales[0]["IdVinculacionLaboral"]
                        != evento["IdVinculacionLaboral"]):
                    raise ValueError("La prorroga no tiene una vigencia del mismo ciclo laboral")

        minimo = self.db.execute(
            text("""
                SELECT
                    "IdParametroSalarioMinimo",
                    "SalarioMinimo"
                FROM public."ParametroSalarioMinimo"
                WHERE :fecha BETWEEN
                    "FechaDesde" AND "FechaHasta"
            """),
            {
                "fecha": fecha
            }
        ).mappings().one_or_none()

        if minimo is None:
            raise ValueError(
                "Salario minimo no parametrizado para la fecha"
            )

        return {
            "incapacidad": dict(fila),
            "salario": salarios[0],
            "minimo": dict(minimo),
            "FechaReferenciaSalarial": fecha
        }

    # =====================================================
    # 3. BLOQUEO DEL TRABAJADOR
    # =====================================================

    def bloquear_trabajador(self, id_registro_personal):

        return GestionSalarialRepo(
            self.db
        ).bloquear_trabajador(
            id_registro_personal
        )

    # =====================================================
    # 4. BLOQUEO DE LA INCAPACIDAD
    # =====================================================

    def bloquear_incapacidad(self, id_incapacidad):

        return self._una_fila(
            """
                SELECT *
                FROM public."IncapacidadTrabajador"
                WHERE "IdIncapacidadTrabajador" = :id
                  AND "Activo" = TRUE
                FOR UPDATE
            """,
            {
                "id": id_incapacidad
            }
        )

    # =====================================================
    # 5. CONSULTAR EVENTO
    # =====================================================

    def obtener_evento(self, id_evento):

        fila = self.db.execute(
            text("""
                SELECT *
                FROM public."IncapacidadEvento"
                WHERE "IdIncapacidadEvento" = :id
            """),
            {
                "id": id_evento
            }
        ).mappings().one_or_none()

        return dict(fila) if fila else None

    # =====================================================
    # 6. BLOQUEAR EVENTO
    # =====================================================

    def bloquear_evento(self, id_evento):

        return self._una_fila(
            """
                SELECT *
                FROM public."IncapacidadEvento"
                WHERE "IdIncapacidadEvento" = :id
                  AND "Activo" = TRUE
                FOR UPDATE
            """,
            {
                "id": id_evento
            }
        )

    # =====================================================
    # 7. CREAR EVENTO
    # =====================================================

    def crear_evento(
        self,
        id_registro_personal,
        id_vinculacion,
        fecha_inicio,
        usuario,
        observacion=None
    ):

        self.bloquear_trabajador(
            id_registro_personal
        )

        if id_vinculacion is not None:

            self._una_fila(
                """
                    SELECT "IdVinculacionLaboral"
                    FROM public."VinculacionLaboral"
                    WHERE "IdVinculacionLaboral" = :vinculacion
                      AND "IdRegistroPersonal" = :persona
                """,
                {
                    "vinculacion": id_vinculacion,
                    "persona": id_registro_personal
                }
            )

        return self._una_fila(
            """
                INSERT INTO public."IncapacidadEvento" (
                    "IdRegistroPersonal",
                    "IdVinculacionLaboral",
                    "FechaInicioEvento",
                    "Observacion",
                    "CreadoPor"
                )
                VALUES (
                    :persona,
                    :vinculacion,
                    :fecha,
                    :observacion,
                    :usuario
                )
                RETURNING *
            """,
            {
                "persona": id_registro_personal,
                "vinculacion": id_vinculacion,
                "fecha": fecha_inicio,
                "observacion": observacion,
                "usuario": usuario
            }
        )

    # =====================================================
    # 8. CONSULTAR INCAPACIDADES DEL EVENTO
    # =====================================================

    def obtener_incapacidades_evento(self, id_evento):

        filas = self.db.execute(
            text("""
                SELECT
                    "IdIncapacidadTrabajador",
                    "IdRegistroPersonal",
                    "IdIncapacidadEvento",
                    "FechaInicio",
                    "FechaFinal",
                    "DiasIncapacidad",
                    "TipoIncapacidad",
                    "EsProrroga",
                    "Diagnostico",
                    "Estado"
                FROM public."IncapacidadTrabajador"
                WHERE "IdIncapacidadEvento" = :evento
                  AND "Activo" = TRUE
                ORDER BY
                    "FechaInicio",
                    "IdIncapacidadTrabajador"
            """),
            {
                "evento": id_evento
            }
        ).mappings().all()

        return [dict(fila) for fila in filas]

    # =====================================================
    # 9. ASOCIAR INCAPACIDAD A EVENTO
    # =====================================================

    def asociar_evento(
        self,
        id_incapacidad,
        id_evento
    ):

        persona = self._obtener_incapacidad_activa(id_incapacidad)[
            "IdRegistroPersonal"
        ]

        self.bloquear_trabajador(persona)

        incapacidad = self.bloquear_incapacidad(
            id_incapacidad
        )

        evento = self.bloquear_evento(
            id_evento
        )

        if incapacidad["IdRegistroPersonal"] != persona:
            raise ValueError(
                "El trabajador de la incapacidad cambio"
            )

        if (
            evento["IdRegistroPersonal"]
            != persona
        ):
            raise ValueError(
                "El evento pertenece a otro trabajador"
            )

        fuentes = self._obtener_fuentes_incapacidad(
            self._obtener_incapacidad_activa(id_incapacidad), evento
        )

        if (
            evento["IdVinculacionLaboral"]
            != fuentes["salario"]["IdVinculacionLaboral"]
        ):
            raise ValueError(
                "El evento no corresponde al ciclo salarial"
            )

        actual = incapacidad["IdIncapacidadEvento"]

        if actual is not None:

            if actual == id_evento:
                return incapacidad

            raise ValueError(
                "La incapacidad ya pertenece a otro evento"
            )

        inicio = incapacidad["FechaInicio"]
        fin = incapacidad["FechaFinal"]

        if inicio < evento["FechaInicioEvento"]:
            raise ValueError(
                "La incapacidad es anterior al evento"
            )

        anteriores = self.obtener_incapacidades_evento(
            id_evento
        )

        if not incapacidad["EsProrroga"]:

            if anteriores:
                raise ValueError(
                    "El evento ya contiene incapacidades"
                )

            if inicio != evento["FechaInicioEvento"]:
                raise ValueError(
                    "La fecha inicial no coincide con el evento"
                )

        else:

            if not anteriores:
                raise ValueError(
                    "La prorroga requiere una incapacidad previa"
                )

            if any(
                fila["FechaFinal"] >= inicio
                for fila in anteriores
            ):
                raise ValueError(
                    "La prorroga se superpone o altera "
                    "la secuencia del evento"
                )

            # Validar toda la secuencia temporal antes de asociar.
            secuencia = sorted(
                anteriores,
                key=lambda fila: (
                    fila["FechaInicio"], fila["IdIncapacidadTrabajador"]
                )
            )
            if secuencia[0]["FechaInicio"] != evento["FechaInicioEvento"]:
                raise ValueError("Inicio del evento inconsistente")

            # Reutilizar la misma politica temporal del servicio de liquidacion.
            # Importacion local para evitar dependencia circular.
            from services.liquidacion_incapacidades_service import (
                LiquidacionIncapacidadesService,
            )
            servicio = LiquidacionIncapacidadesService(self.db)
            origen = servicio.obtener_origen(incapacidad["TipoIncapacidad"])
            if origen in ("MATERNIDAD", "PATERNIDAD"):
                raise ValueError("Este tipo de licencia no admite prorrogas")
            if any(servicio.obtener_origen(fila["TipoIncapacidad"]) != origen
                   for fila in secuencia):
                raise ValueError("El evento contiene origenes de incapacidad incompatibles")

            for previa, siguiente in zip(secuencia, secuencia[1:]):
                servicio.validar_continuidad_fechas(
                    siguiente["FechaInicio"], previa["FechaFinal"], origen
                )

            servicio.validar_continuidad_fechas(
                inicio, secuencia[-1]["FechaFinal"], origen
            )

        # La continuidad clinica sigue pendiente de confirmacion.
        # La secuencia se revalida al guardar la liquidacion.

        return self._una_fila(
            """
                UPDATE public."IncapacidadTrabajador"
                SET
                    "IdIncapacidadEvento" = :evento,
                    "FechaActualizacion" = NOW()
                WHERE "IdIncapacidadTrabajador" = :id
                  AND "IdRegistroPersonal" = :persona
                  AND "IdIncapacidadEvento" IS NULL
                  AND "Activo" = TRUE
                RETURNING *
            """,
            {
                "evento": id_evento,
                "id": id_incapacidad,
                "persona": persona
            }
        )

    # =====================================================
    # 10. CONSULTAR LIQUIDACION VIGENTE
    # =====================================================

    def obtener_liquidacion_vigente(
        self,
        id_incapacidad
    ):

        fila = self.db.execute(
            text("""
                SELECT *
                FROM public."IncapacidadLiquidacion"
                WHERE "IdIncapacidadTrabajador" = :id
                  AND "Vigente" = TRUE
            """),
            {
                "id": id_incapacidad
            }
        ).mappings().one_or_none()

        return dict(fila) if fila else None

    # =====================================================
    # 11. CONSULTAR DETALLE DE LIQUIDACION
    # =====================================================

    def obtener_detalle_liquidacion(
        self,
        id_liquidacion
    ):

        filas = self.db.execute(
            text("""
                SELECT *
                FROM public."IncapacidadLiquidacionDetalle"
                WHERE "IdIncapacidadLiquidacion" = :id
                ORDER BY "Orden"
            """),
            {
                "id": id_liquidacion
            }
        ).mappings().all()

        return [dict(fila) for fila in filas]

    # =====================================================
    # 12. CONSULTAR HISTORIAL DE LIQUIDACIONES
    # =====================================================

    def obtener_historial_liquidaciones(
        self,
        id_incapacidad
    ):

        filas = self.db.execute(
            text("""
                SELECT *
                FROM public."IncapacidadLiquidacion"
                WHERE "IdIncapacidadTrabajador" = :id
                ORDER BY "Version" DESC
            """),
            {
                "id": id_incapacidad
            }
        ).mappings().all()

        return [dict(fila) for fila in filas]

    # =====================================================
    # 13. VALIDAR INTEGRIDAD FINANCIERA
    # =====================================================

    def validar_integridad(
        self,
        incapacidad,
        resultado
    ):

        detalle = resultado["Detalle"]

        if not detalle:
            raise ValueError(
                "La liquidacion no contiene detalle"
            )

        dias = (
            incapacidad["FechaFinal"]
            - incapacidad["FechaInicio"]
        ).days + 1

        if (
            dias != incapacidad["DiasIncapacidad"]
            or dias != resultado["DiasTotales"]
        ):
            raise ValueError(
                "Los dias de la liquidacion no coinciden"
            )

        responsables = {
            "EMPRESA",
            "EPS",
            "ARL",
            "SIN_RECOBRO"
        }

        dias_empresa = 0
        dias_entidad = 0
        dias_sin_recobro = 0

        valor_empresa = Decimal("0")
        valor_entidad = Decimal("0")

        anterior = None

        for orden, tramo in enumerate(detalle, 1):

            responsable = tramo["ResponsablePago"]
            cantidad = tramo["Dias"]
            valor = tramo["ValorTramo"]

            if responsable not in responsables:
                raise ValueError(
                    "Responsable de pago invalido"
                )

            if (
                not isinstance(valor, Decimal)
                or not valor.is_finite()
                or valor < 0
            ):
                raise ValueError(
                    "Valor de tramo invalido"
                )

            if (
                tramo["Orden"] != orden
                or type(cantidad) is not int
                or cantidad <= 0
                or cantidad != (
                    tramo["FechaHasta"]
                    - tramo["FechaDesde"]
                ).days + 1
                or tramo["DiaAcumuladoDesde"] <= 0
                or cantidad != (
                    tramo["DiaAcumuladoHasta"]
                    - tramo["DiaAcumuladoDesde"]
                ) + 1
            ):
                raise ValueError(
                    "Detalle de dias inconsistente"
                )

            if anterior is not None:

                if (
                    (
                        tramo["FechaDesde"]
                        - anterior["FechaHasta"]
                    ).days != 1
                    or tramo["DiaAcumuladoDesde"]
                    != anterior["DiaAcumuladoHasta"] + 1
                ):
                    raise ValueError(
                        "Los tramos no son consecutivos"
                    )

            if responsable == "EMPRESA":

                dias_empresa += cantidad
                valor_empresa += valor

            elif responsable in ("EPS", "ARL"):

                dias_entidad += cantidad
                valor_entidad += valor

            else:

                if (
                    valor != 0
                    or tramo["Porcentaje"] != 0
                    or tramo["ValorDiarioAplicado"] != 0
                ):
                    raise ValueError(
                        "Tramo sin recobro con valor economico"
                    )

                dias_sin_recobro += cantidad

            anterior = tramo

        if (
            detalle[0]["FechaDesde"]
            != incapacidad["FechaInicio"]
            or detalle[-1]["FechaHasta"]
            != incapacidad["FechaFinal"]
        ):
            raise ValueError(
                "Las fechas del detalle no coinciden"
            )

        if (
            dias_empresa != resultado["DiasEmpresa"]
            or dias_entidad != resultado["DiasEntidad"]
            or dias_sin_recobro != resultado["DiasSinRecobro"]
            or dias_empresa + dias_entidad + dias_sin_recobro
            != dias
        ):
            raise ValueError(
                "Distribucion de dias inconsistente"
            )

        if (
            valor_empresa != resultado["ValorEmpresa"]
            or valor_entidad != resultado["ValorEntidad"]
        ):
            raise ValueError(
                "Los valores consolidados no coinciden "
                "con el detalle financiero"
            )

    # =====================================================
    # 14. GUARDAR LIQUIDACION INICIAL
    # =====================================================

    # 11.035: persistencia preliminar; no publica ni aprueba.
    def obtener_ajuste_manual(self, id_incapacidad):
        fila = self.db.execute(text('''
            SELECT * FROM public."IncapacidadLiquidacionAjusteManual"
            WHERE "IdIncapacidadTrabajador" = :id
        '''), {"id": id_incapacidad}).mappings().one_or_none()
        return dict(fila) if fila is not None else None

    def _bloquear_ajuste_preliminar(self, id_incapacidad):
        inicial = self._obtener_incapacidad_activa(id_incapacidad)
        self.bloquear_trabajador(inicial["IdRegistroPersonal"])
        actual = self.bloquear_incapacidad(id_incapacidad)
        if actual["IdRegistroPersonal"] != inicial["IdRegistroPersonal"]:
            raise ValueError("El trabajador de la incapacidad cambio")
        if str(actual["Estado"] or "").strip().upper() != "REGISTRADA":
            raise ValueError("El ajuste requiere una incapacidad registrada")
        if self.obtener_historial_liquidaciones(id_incapacidad):
            raise ValueError("La incapacidad ya tiene historial de liquidacion")
        return actual

    @staticmethod
    def validar_valor_manual(valor):
        if not isinstance(valor, Decimal) or not valor.is_finite():
            raise ValueError("Valor monetario invalido")
        if valor < 0 or valor > Decimal("99999999999999.99"):
            raise ValueError("Valor monetario fuera de rango")
        if valor != valor.quantize(Decimal("0.01")):
            raise ValueError("Se permiten hasta dos decimales")
        return valor

    def guardar_ajuste_manual(self, id_incapacidad, original, empresa, entidad,
                              contexto, usuario):
        # El servicio llamador debe construir original y contexto en servidor,
        # bajo los mismos bloqueos, nunca desde un resultado enviado por el cliente.
        actual = self._bloquear_ajuste_preliminar(id_incapacidad)
        self.validar_integridad(actual, original)
        if original.get("VersionRegla") not in VERSIONES_REGLA_AUTORIZADAS:
            raise ValueError("Regla financiera no autorizada")
        empresa = self.validar_valor_manual(empresa)
        entidad = self.validar_valor_manual(entidad)
        self.validar_valor_manual(empresa + entidad)
        if (not original["DiasEmpresa"] and empresa != 0
                or not original["DiasEntidad"] and entidad != 0):
            raise ValueError("No se permite asignar valores a responsables sin dias")
        if not isinstance(usuario, str) or not usuario.strip() or len(usuario.strip()) > 150:
            raise ValueError("Usuario de ajuste invalido")
        if not isinstance(contexto, dict) or not contexto:
            raise ValueError("Contexto de calculo obligatorio")
        return self._una_fila('''
            INSERT INTO public."IncapacidadLiquidacionAjusteManual" (
                "IdIncapacidadTrabajador", "ValorEmpresaOriginal", "ValorEntidadOriginal",
                "ValorEmpresaManual", "ValorEntidadManual", "ContextoCalculo",
                "CreadoPor", "ActualizadoPor"
            ) VALUES (:id, :original_empresa, :original_entidad, :empresa, :entidad,
                      CAST(:contexto AS jsonb), :usuario, :usuario)
            ON CONFLICT ("IdIncapacidadTrabajador") DO UPDATE SET
                "ValorEmpresaOriginal" = EXCLUDED."ValorEmpresaOriginal",
                "ValorEntidadOriginal" = EXCLUDED."ValorEntidadOriginal",
                "ValorEmpresaManual" = EXCLUDED."ValorEmpresaManual",
                "ValorEntidadManual" = EXCLUDED."ValorEntidadManual",
                "ContextoCalculo" = EXCLUDED."ContextoCalculo",
                "ActualizadoPor" = EXCLUDED."ActualizadoPor",
                "FechaActualizacion" = NOW()
            RETURNING *
        ''', {"id": id_incapacidad,
              "original_empresa": self.validar_valor_manual(original["ValorEmpresa"]),
              "original_entidad": self.validar_valor_manual(original["ValorEntidad"]),
              "empresa": empresa, "entidad": entidad,
              "contexto": json.dumps(contexto, allow_nan=False), "usuario": usuario.strip()})

    def eliminar_ajuste_manual(self, id_incapacidad):
        self._bloquear_ajuste_preliminar(id_incapacidad)
        self.db.execute(text('''
            DELETE FROM public."IncapacidadLiquidacionAjusteManual"
            WHERE "IdIncapacidadTrabajador" = :id
        '''), {"id": id_incapacidad})

    def guardar_liquidacion(
        self, id_incapacidad, fuentes, resultado, usuario, motivo
    ):
        return self._guardar_version(
            id_incapacidad, fuentes, resultado, usuario, motivo
        )

    def guardar_reliquidacion(
        self, id_incapacidad, fuentes, resultado, usuario, motivo,
        *, id_liquidacion_esperada
    ):
        # Preparado para integracion posterior. No autoriza correcciones.
        if type(id_liquidacion_esperada) is not int or id_liquidacion_esperada <= 0:
            raise ValueError("Identificador de liquidacion vigente obligatorio")
        return self._guardar_version(
            id_incapacidad, fuentes, resultado, usuario, motivo,
            id_liquidacion_esperada=id_liquidacion_esperada
        )

    def _guardar_version(
        self, id_incapacidad, fuentes, resultado, usuario, motivo,
        *, id_liquidacion_esperada=None
    ):
        version_regla = resultado.get("VersionRegla")
        if not isinstance(version_regla, str) or not version_regla.strip() or version_regla.strip().upper().startswith("SIMULACION"):
            raise ValueError("No se permite persistir una liquidacion simulada")
        if version_regla not in VERSIONES_REGLA_AUTORIZADAS:
            raise ValueError("Version de reglas financieras no autorizada")

        if id_liquidacion_esperada is not None:
            raise ValueError("Reliquidacion definitiva deshabilitada")

        persona = fuentes["incapacidad"][
            "IdRegistroPersonal"
        ]

        self.bloquear_trabajador(persona)

        incapacidad = self.bloquear_incapacidad(
            id_incapacidad
        )

        if incapacidad["IdRegistroPersonal"] != persona:
            raise ValueError(
                "El trabajador de la incapacidad cambio"
            )

        if incapacidad["IdIncapacidadEvento"] is None:
            raise ValueError(
                "La incapacidad no tiene evento asociado"
            )

        evento = self.bloquear_evento(
            incapacidad["IdIncapacidadEvento"]
        )

        actuales = self.obtener_fuentes(
            id_incapacidad
        )

        if actuales != fuentes:
            raise ValueError(
                "Las fuentes cambiaron durante el calculo"
            )

        referencia = actuales["FechaReferenciaSalarial"]
        if (referencia != evento["FechaInicioEvento"]
                or referencia > incapacidad["FechaInicio"]
                or (incapacidad["EsProrroga"] and referencia == incapacidad["FechaInicio"])
                or (not incapacidad["EsProrroga"] and referencia != incapacidad["FechaInicio"])):
            raise ValueError("Referencia salarial incompatible con el evento")

        salario = actuales["salario"]
        minimo = actuales["minimo"]

        if (
            evento["IdRegistroPersonal"] != persona
            or salario["IdRegistroPersonal"] != persona
            or evento["IdVinculacionLaboral"]
            != salario["IdVinculacionLaboral"]
        ):
            raise ValueError(
                "Evento o salario incompatible con trabajador"
            )

        estado = str(incapacidad["Estado"] or "").strip().upper()
        if id_liquidacion_esperada is None and estado != "REGISTRADA":
            raise ValueError("Liquidacion inicial requiere incapacidad registrada")

        historial = self.obtener_historial_liquidaciones(id_incapacidad)
        version = 1
        if id_liquidacion_esperada is None:
            if historial:
                raise ValueError("La incapacidad ya tiene historial de liquidacion")
        else:
            vigente = self.obtener_liquidacion_vigente(id_incapacidad)
            if not vigente or vigente["IdIncapacidadLiquidacion"] != id_liquidacion_esperada:
                raise ValueError("La liquidacion vigente cambio")
            if str(incapacidad["Estado"] or "").strip().upper() != "APROBADA":
                raise ValueError("Reliquidacion fuera del estado permitido")
            if any(incapacidad.get(c) is not None for c in (
                "NumeroRadicado", "FechaRadicacion", "FechaPago", "ValorPagado"
            )):
                raise ValueError("Reliquidacion con radicacion o pago pendiente de politica")
            corte = self.db.execute(text('''
                SELECT 1 FROM public."CorteSinergyIncapacidadDetalle"
                WHERE "IdIncapacidadTrabajador" = :id AND "Activo" = TRUE
                LIMIT 1
            '''), {"id": id_incapacidad}).first()
            if corte:
                raise ValueError("Reliquidacion de incapacidad exportada no habilitada")
            if any(f["IdIncapacidadTrabajador"] != id_incapacidad
                   and f["FechaInicio"] >= incapacidad["FechaInicio"]
                   for f in self.obtener_incapacidades_evento(evento["IdIncapacidadEvento"])):
                raise ValueError("Reliquidacion con incapacidades posteriores no habilitada")
            version = max(f["Version"] for f in historial) + 1

        if not isinstance(usuario, str) or not usuario.strip():
            raise ValueError(
                "Usuario de liquidacion obligatorio"
            )

        if not isinstance(motivo, str) or not motivo.strip():
            raise ValueError(
                "Motivo de liquidacion obligatorio"
            )

        self.validar_integridad(
            incapacidad,
            resultado
        )

        # Revalidar la secuencia bajo los bloqueos ya adquiridos.
        # Importacion local para evitar dependencia circular al cargar modulos.
        from services.liquidacion_incapacidades_service import (
            LiquidacionIncapacidadesService,
        )
        servicio = LiquidacionIncapacidadesService(self.db)
        servicio.repo = self
        servicio.validar_fuentes(actuales)
        dias_previos = servicio.obtener_dias_previos(actuales)
        if resultado["Detalle"][0]["DiaAcumuladoDesde"] != dias_previos + 1:
            raise ValueError("Dias acumulados incompatibles con el evento")
        # Recalcular con las reglas autorizadas antes de persistir.
        from services.calculo_incapacidades_service import Reglas, calcular
        esperado = calcular(
            inicio=incapacidad["FechaInicio"], fin=incapacidad["FechaFinal"],
            salario=salario["SalarioBasico"], minimo=minimo["SalarioMinimo"],
            tipo=incapacidad["TipoIncapacidad"], prorroga=incapacidad["EsProrroga"],
            dias_previos=dias_previos,
            reglas=Reglas(tasa_eps=Decimal("0.6667"), piso_al_50=True,
                          redondeo="TOTAL", version=version_regla),
        )
        ajuste = self.obtener_ajuste_manual(id_incapacidad)
        esperado = servicio.aplicar_ajuste(actuales, dias_previos, esperado, ajuste)
        if resultado != esperado:
            raise ValueError("Resultado incompatible con las reglas financieras autorizadas")

        with self.db.begin_nested():

            if id_liquidacion_esperada is not None:
                self._una_fila(
                    '''
                    UPDATE public."IncapacidadLiquidacion"
                    SET "Vigente" = FALSE
                    WHERE "IdIncapacidadLiquidacion" = :id
                      AND "IdIncapacidadTrabajador" = :incapacidad
                      AND "Vigente" = TRUE
                    RETURNING "IdIncapacidadLiquidacion"
                    ''',
                    {"id": id_liquidacion_esperada, "incapacidad": id_incapacidad}
                )

            liquidacion = self._una_fila(
                """
                    INSERT INTO public."IncapacidadLiquidacion" (
                        "IdIncapacidadTrabajador",
                        "IdHistorialSalario",
                        "IdParametroSalarioMinimo",
                        "Version",
                        "Vigente",
                        "FechaReferenciaSalarial",
                        "FechaInicio",
                        "FechaFinal",
                        "SalarioBasico",
                        "SalarioMinimo",
                        "FuenteSalario",
                        "DiasTotales",
                        "DiasEmpresa",
                        "DiasEntidad",
                        "DiasSinRecobro",
                        "ValorEmpresa",
                        "ValorEntidad",
                        "VersionRegla",
                        "MotivoLiquidacion",
                        "CreadoPor"
                    )
                    VALUES (
                        :incapacidad,
                        :historial,
                        :parametro,
                        :version,
                        TRUE,
                        :referencia,
                        :inicio,
                        :fin,
                        :salario,
                        :minimo,
                        :fuente,
                        :dias_totales,
                        :dias_empresa,
                        :dias_entidad,
                        :dias_sin_recobro,
                        :valor_empresa,
                        :valor_entidad,
                        :version_regla,
                        :motivo,
                        :usuario
                    )
                    RETURNING *
                """,
                {
                    "incapacidad": id_incapacidad,
                    "version": version,
                    "historial": salario["IdHistorialSalario"],
                    "parametro": minimo["IdParametroSalarioMinimo"],
                    "referencia": referencia,
                    "inicio": incapacidad["FechaInicio"],
                    "fin": incapacidad["FechaFinal"],
                    "salario": salario["SalarioBasico"],
                    "minimo": minimo["SalarioMinimo"],
                    "fuente": salario["FuenteSalario"],
                    "dias_totales": resultado["DiasTotales"],
                    "dias_empresa": resultado["DiasEmpresa"],
                    "dias_entidad": resultado["DiasEntidad"],
                    "dias_sin_recobro": resultado["DiasSinRecobro"],
                    "valor_empresa": resultado["ValorEmpresa"],
                    "valor_entidad": resultado["ValorEntidad"],
                    "version_regla": version_regla,
                    "motivo": motivo,
                    "usuario": usuario
                }
            )

            for tramo in resultado["Detalle"]:

                self._guardar_detalle(
                    liquidacion["IdIncapacidadLiquidacion"],
                    tramo
                )

        return liquidacion

    # =====================================================
    # 15. GUARDAR DETALLE POR TRAMOS
    # =====================================================

    def guardar_detalle(self, *args, **kwargs):
        raise ValueError("El detalle solo se guarda dentro de una liquidacion")

    def _guardar_detalle(
        self,
        id_liquidacion,
        tramo
    ):

        return self._una_fila(
            """
                INSERT INTO public."IncapacidadLiquidacionDetalle" (
                    "IdIncapacidadLiquidacion",
                    "Orden",
                    "FechaDesde",
                    "FechaHasta",
                    "Dias",
                    "DiaAcumuladoDesde",
                    "DiaAcumuladoHasta",
                    "ResponsablePago",
                    "Porcentaje",
                    "SalarioDiario",
                    "SalarioMinimoDiario",
                    "ValorDiarioAplicado",
                    "AplicaPisoMinimo",
                    "ValorTramo",
                    "Observacion"
                )
                VALUES (
                    :liquidacion,
                    :orden,
                    :desde,
                    :hasta,
                    :dias,
                    :acumulado_desde,
                    :acumulado_hasta,
                    :responsable,
                    :porcentaje,
                    :salario_diario,
                    :minimo_diario,
                    :valor_diario,
                    :piso,
                    :valor,
                    :observacion
                )
                RETURNING *
            """,
            {
                "liquidacion": id_liquidacion,
                "orden": tramo["Orden"],
                "desde": tramo["FechaDesde"],
                "hasta": tramo["FechaHasta"],
                "dias": tramo["Dias"],
                "acumulado_desde": tramo["DiaAcumuladoDesde"],
                "acumulado_hasta": tramo["DiaAcumuladoHasta"],
                "responsable": tramo["ResponsablePago"],
                "porcentaje": tramo["Porcentaje"],
                "salario_diario": tramo["SalarioDiario"],
                "minimo_diario": tramo["SalarioMinimoDiario"],
                "valor_diario": tramo["ValorDiarioAplicado"],
                "piso": tramo["AplicaPisoMinimo"],
                "valor": tramo["ValorTramo"],
                "observacion": tramo.get("Observacion")
            }
        )
