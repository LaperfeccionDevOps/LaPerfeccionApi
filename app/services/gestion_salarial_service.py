
import hashlib
import re
import unicodedata

from collections import Counter
from decimal import Decimal, InvalidOperation
from io import BytesIO

from openpyxl import load_workbook
from sqlalchemy.orm import Session

from repositories.gestion_salarial_repo import GestionSalarialRepo


class GestionSalarialService:

    MAX_ARCHIVO = 20 * 1024 * 1024
    MAX_FILAS = 50000

    COLUMNAS_IDENTIFICACION = {
        "NDOC IDENTIDAD",
        "CEDULA",
        "DOCUMENTO",
        "IDENTIFICACION",
        "NUMERO IDENTIFICACION",
        "NUMERO DE IDENTIFICACION",
        "NUMERO DOCUMENTO",
        "NUMERO DE DOCUMENTO",
        "NRO IDENTIFICACION"
    }

    COLUMNAS_NOMBRE = {
        "NOMBRE",
        "NOMBRES",
        "NOMBRE COMPLETO",
        "NOMBRES Y APELLIDOS",
        "APELLIDOS Y NOMBRES",
        "NOMBRE EMPLEADO",
        "NOMBRE DEL EMPLEADO",
        "NOMBRE TRABAJADOR"
    }

    COLUMNAS_SALARIO = {
        "SALARIO",
        "SUELDO",
        "SALARIO BASICO",
        "SUELDO BASICO",
        "SALARIO MENSUAL",
        "SUELDO MENSUAL"
    }

    COLUMNAS_EMPRESA = {
        "EMPRESA",
        "COMPANIA",
        "EMPRESA CONTRATANTE",
        "RAZON SOCIAL"
    }

    def __init__(self, db: Session):
        self.db = db
        self.repo = GestionSalarialRepo(db)

    @staticmethod
    def normalizar_texto(valor):

        if valor is None:
            return ""

        texto = str(valor).strip().upper()

        texto = unicodedata.normalize("NFD", texto)

        texto = "".join(
            caracter
            for caracter in texto
            if unicodedata.category(caracter) != "Mn"
        )

        texto = re.sub(r"\s+", " ", texto)

        return texto.strip()

    @staticmethod
    def normalizar_identificacion(valor):

        if valor is None or isinstance(valor, bool):
            return ""

        if isinstance(valor, (int, float, Decimal)):

            numero = Decimal(str(valor))

            if (
                not numero.is_finite()
                or numero <= 0
                or numero != numero.to_integral_value()
                or numero >= Decimal("1000000000000000")
            ):
                return ""

            return str(int(numero))

        texto = str(valor).strip().upper()

        # Conserva letras y ceros iniciales.
        # Solo elimina separadores habituales.
        texto = re.sub(r"[\s.\-]", "", texto)

        if not re.fullmatch(r"[A-Z0-9]+", texto):
            return ""

        return texto

    @staticmethod
    def normalizar_salario(valor):

        if valor is None or isinstance(valor, bool):
            raise ValueError("Salario vacio o invalido.")

        try:

            if isinstance(valor, (int, float, Decimal)):
                salario = Decimal(str(valor))

            else:

                texto = str(valor).strip().upper()

                texto = texto.replace("COP", "")
                texto = texto.replace("$", "")
                texto = re.sub(r"\s+", "", texto)

                # Formato colombiano:
                # 1.750.905 o 1.750.905,00

                if re.fullmatch(
                    r"\d{1,3}(\.\d{3})+(,\d{1,2})?",
                    texto
                ):
                    texto = texto.replace(".", "")
                    texto = texto.replace(",", ".")

                elif re.fullmatch(r"\d+,\d{1,2}", texto):
                    texto = texto.replace(",", ".")

                elif not re.fullmatch(
                    r"\d+(\.\d{1,2})?",
                    texto
                ):
                    raise ValueError(
                        "Formato salarial no reconocido."
                    )

                salario = Decimal(texto)

            if not salario.is_finite() or salario <= 0:
                raise ValueError(
                    "El salario debe ser mayor que cero."
                )

            if salario >= Decimal("1000000000000"):
                raise ValueError(
                    "El salario excede el limite permitido."
                )

            if salario != salario.quantize(Decimal("0.01")):
                raise ValueError(
                    "El salario tiene mas de dos decimales."
                )

            return salario.quantize(Decimal("0.01"))

        except InvalidOperation:
            raise ValueError("El salario no es numerico.")

    @classmethod
    def buscar_columna(cls, encabezados, opciones):

        coincidencias = [
            indice
            for indice, encabezado in enumerate(encabezados)
            if cls.normalizar_texto(re.sub(r"[_-]+", " ", str(encabezado or ""))) in opciones
        ]

        if len(coincidencias) > 1:
            raise ValueError(
                "Existen varias columnas para el mismo campo."
            )

        return coincidencias[0] if coincidencias else None

    def detectar_encabezados(self, hoja):

        for numero_fila, fila in enumerate(
            hoja.iter_rows(
                min_row=1,
                max_row=30,
                values_only=True
            ),
            start=1
        ):

            identificacion = self.buscar_columna(
                fila,
                self.COLUMNAS_IDENTIFICACION
            )

            salario = self.buscar_columna(
                fila,
                self.COLUMNAS_SALARIO
            )

            if identificacion is None or salario is None:
                continue

            # Los campos específicos de Sinergy tienen prioridad sobre
            # encabezados genéricos que pueden estar repetidos.
            empresa_codigo = self.buscar_columna(fila, {"COMPANIA"})
            empresa_nombre = self.buscar_columna(fila, {"DESC COMPANIA"})
            empresa = empresa_nombre if empresa_nombre is not None else empresa_codigo
            if empresa is None:
                empresa = self.buscar_columna(fila, self.COLUMNAS_EMPRESA)

            partes_nombre = [
                self.buscar_columna(fila, {campo})
                for campo in ("PNOMBRE", "SNOMBRE", "PAPELLIDO", "SAPELLIDO")
            ]
            nombre = None
            if not any(indice is not None for indice in partes_nombre):
                nombre = self.buscar_columna(fila, self.COLUMNAS_NOMBRE)

            return {
                "fila_encabezado": numero_fila,
                "identificacion": identificacion,
                "nombre": nombre,
                "partes_nombre": partes_nombre,
                "salario": salario,
                "empresa": empresa,
                "empresa_codigo": empresa_codigo,
                "estado_laboral": self.buscar_columna(fila, {"ACTIVO RETIRADO"}),
                "detalle_original": self.buscar_columna(fila,
                    {"IDDETALLEORIGINAL", "ID DETALLE ORIGINAL"}),
            }

        return None

    @staticmethod
    def obtener_valor(fila, indice):

        if indice is None or indice >= len(fila):
            return None

        return fila[indice]

    def leer_maestro(self, contenido: bytes):

        if not contenido:
            raise ValueError("El archivo esta vacio.")

        if len(contenido) > self.MAX_ARCHIVO:
            raise ValueError(
                "El archivo supera el limite de 20 MB."
            )

        hash_archivo = hashlib.sha256(
            contenido
        ).hexdigest()

        libro = load_workbook(
            filename=BytesIO(contenido),
            read_only=True,
            data_only=False
        )

        try:

            hojas_validas = []

            for hoja in libro.worksheets:

                columnas = self.detectar_encabezados(hoja)

                if columnas is not None:
                    hojas_validas.append((hoja, columnas))

            if not hojas_validas:
                raise ValueError(
                    "No se encontraron las columnas de "
                    "identificacion y salario."
                )

            if len(hojas_validas) != 1:
                raise ValueError(
                    "El archivo contiene varias hojas salariales. "
                    "Se requiere identificar la hoja del maestro."
                )

            hoja, columnas = hojas_validas[0]

            if (
                hoja.max_row
                and hoja.max_row > self.MAX_FILAS
            ):
                raise ValueError(
                    "El archivo supera el limite de filas."
                )

            registros = []

            for numero_fila, fila in enumerate(
                hoja.iter_rows(
                    min_row=columnas["fila_encabezado"] + 1,
                    values_only=True
                ),
                start=columnas["fila_encabezado"] + 1
            ):

                if numero_fila > self.MAX_FILAS:
                    raise ValueError(
                        "El archivo supera el limite de filas."
                    )

                if all(
                    valor is None or str(valor).strip() == ""
                    for valor in fila
                ):
                    continue

                identificacion_original = self.obtener_valor(
                    fila,
                    columnas["identificacion"]
                )

                salario_original = self.obtener_valor(
                    fila,
                    columnas["salario"]
                )

                nombre = self.obtener_valor(
                    fila,
                    columnas["nombre"]
                )

                if any(indice is not None for indice in columnas["partes_nombre"]):
                    nombre = " ".join(
                        self.normalizar_texto(self.obtener_valor(fila, indice))
                        for indice in columnas["partes_nombre"]
                    ).strip()

                empresa = self.obtener_valor(
                    fila,
                    columnas["empresa"]
                )

                codigo_empresa = self.normalizar_texto(
                    self.obtener_valor(fila, columnas["empresa_codigo"])
                )
                estado_laboral = self.normalizar_texto(
                    self.obtener_valor(fila, columnas["estado_laboral"])
                )
                if not self.normalizar_texto(empresa):
                    empresa = codigo_empresa

                registro = {
                    "NumeroFilaExcel": numero_fila,
                    "NumeroIdentificacionExcel": (
                        str(identificacion_original)
                        if identificacion_original is not None
                        else None
                    ),
                    "IdentificacionNormalizada": "",
                    "NombreCompletoExcel": (
                        self.normalizar_texto(nombre)
                    ),
                    "EmpresaExcel": (
                        self.normalizar_texto(empresa)
                    ),
                    "CodigoEmpresaExcel": codigo_empresa,
                    "EstadoLaboralExcel": estado_laboral,
                    "SalarioOriginalExcel": (
                        str(salario_original)
                        if salario_original is not None
                        else None
                    ),
                    "SalarioNuevo": None,
                    "Errores": []
                }

                if (
                    isinstance(identificacion_original, str)
                    and identificacion_original.startswith("=")
                ):
                    registro["Errores"].append(
                        "La identificacion contiene una formula."
                    )

                else:

                    registro["IdentificacionNormalizada"] = (
                        self.normalizar_identificacion(
                            identificacion_original
                        )
                    )

                    if not registro["IdentificacionNormalizada"]:
                        registro["Errores"].append(
                            "Numero de identificacion invalido."
                        )

                try:

                    registro["SalarioNuevo"] = (
                        self.normalizar_salario(
                            salario_original
                        )
                    )

                except ValueError as error:

                    registro["Errores"].append(str(error))

                if columnas["estado_laboral"] is not None and estado_laboral not in {"A",
                    "ACTIVO",
                    "ACTIVA"}:
                    registro["Errores"].append(
                        "Condicion laboral no activa o no reconocida en el maestro."
                    )

                referencia = self.obtener_valor(fila, columnas["detalle_original"])
                registro["IdDetalleOriginal"] = None
                if referencia is not None and str(referencia).strip():
                    texto_ref = str(referencia).strip()
                    if (not re.fullmatch(r"[0-9]{1,19}", texto_ref)
                        or not 0 < int(texto_ref) <= 9223372036854775807):
                        registro["Errores"].append("IdDetalleOriginal invalido.")
                    else:
                        registro["IdDetalleOriginal"] = int(texto_ref)

                registros.append(registro)

            if not registros:
                raise ValueError(
                    "El maestro no contiene trabajadores."
                )

            conteo = Counter(
                registro["IdentificacionNormalizada"]
                for registro in registros
                if registro["IdentificacionNormalizada"]
            )

            for registro in registros:

                identificacion = registro[
                    "IdentificacionNormalizada"
                ]

                if identificacion and conteo[identificacion] > 1:
                    registro["Errores"].append(
                        "Identificacion duplicada en el maestro."
                    )

            return {
                "HashArchivo": hash_archivo,
                "Hoja": hoja.title,
                "TotalRegistros": len(registros),
                "Registros": registros
            }

        finally:
            libro.close()

    def conciliar_maestro(self, contenido: bytes):

        maestro = self.leer_maestro(contenido)

        for registro in maestro["Registros"]:

            registro["IdRegistroPersonal"] = None
            registro["IdAsignacionCargoCliente"] = None
            registro["IdVinculacionLaboral"] = None
            registro["IdEmpresaContratante"] = None
            registro["NombreCompletoAplicativo"] = None
            registro["SalarioAnterior"] = None
            registro["Advertencias"] = []
            registro["EstadoPreliminar"] = "PENDIENTE"

            if not registro["IdentificacionNormalizada"]:

                registro["EstadoPreliminar"] = "ERROR"
                continue

            trabajadores = (
                self.repo.buscar_trabajador_por_identificacion(
                    registro["IdentificacionNormalizada"]
                )
            )

            if not trabajadores:

                registro["EstadoPreliminar"] = "ERROR" if registro["Errores"] else "NO_ENCONTRADO"
                continue

            if len(trabajadores) != 1:

                registro["Errores"].append(
                    "Identificacion ambigua en el aplicativo."
                )

                registro["EstadoPreliminar"] = "ERROR"
                continue

            trabajador = trabajadores[0]

            id_persona = trabajador["IdRegistroPersonal"]

            registro["IdRegistroPersonal"] = id_persona

            registro["NombreCompletoAplicativo"] = trabajador[
                "NombreCompleto"
            ]

            if registro["Errores"]:
                registro["EstadoPreliminar"] = "ERROR"
                continue

            nombre_excel = registro["NombreCompletoExcel"]

            nombre_app = self.normalizar_texto(
                trabajador["NombreCompleto"]
            )

            if nombre_excel and nombre_excel != nombre_app:

                registro["Advertencias"].append(
                    "El nombre del maestro difiere del aplicativo."
                )

            asignaciones = (
                self.repo.obtener_asignacion_cargo_cliente(
                    id_persona
                )
            )

            vinculaciones = (
                self.repo.obtener_vinculaciones_activas(
                    id_persona
                )
            )

            if len(asignaciones) > 1 or len(vinculaciones) > 1:

                registro["Errores"].append(
                    "El trabajador tiene fuentes salariales ambiguas."
                )

                registro["EstadoPreliminar"] = "ERROR"
                continue

            asignacion = (
                asignaciones[0] if asignaciones else None
            )

            vinculacion = (
                vinculaciones[0] if vinculaciones else None
            )

            if asignacion:

                registro["IdAsignacionCargoCliente"] = asignacion[
                    "IdAsignacionCargoCliente"
                ]

            if vinculacion:

                registro["IdVinculacionLaboral"] = vinculacion[
                    "IdVinculacionLaboral"
                ]

                registro["IdEmpresaContratante"] = vinculacion[
                    "IdEmpresaContratante"
                ]

            salario_acc = (
                asignacion["Salario"] if asignacion else None
            )

            salario_vl = (
                vinculacion["Salario"] if vinculacion else None
            )

            if (
                salario_acc is not None
                and salario_vl is not None
                and salario_acc != salario_vl
            ):

                registro["Errores"].append(
                    "Las fuentes salariales tienen valores diferentes."
                )

                registro["EstadoPreliminar"] = "ERROR"
                continue

            registro["SalarioAnterior"] = (
                salario_vl
                if salario_vl is not None
                else salario_acc
            )

            if registro["SalarioAnterior"] is None:

                registro["Advertencias"].append(
                    "El trabajador no tiene salario anterior registrado."
                )

            registro["EstadoPreliminar"] = "COINCIDENTE"

        registros = maestro["Registros"]

        maestro["TotalCoincidentes"] = sum(
            registro["EstadoPreliminar"] == "COINCIDENTE"
            for registro in registros
        )

        maestro["TotalNoEncontrados"] = sum(
            registro["EstadoPreliminar"] == "NO_ENCONTRADO"
            for registro in registros
        )

        maestro["TotalConErrores"] = sum(
            registro["EstadoPreliminar"] == "ERROR"
            for registro in registros
        )

        return maestro


    def preparar_actualizacion(self, contenido: bytes):
        """Simulación de cambios. No escribe ni autoriza una carga."""
        maestro = self.conciliar_maestro(contenido)
        totales = Counter()
        for registro in maestro["Registros"]:
            estado = registro["EstadoPreliminar"]
            motivos = []
            anterior = registro["SalarioAnterior"]
            nuevo = registro["SalarioNuevo"]
            if estado != "COINCIDENTE":
                clasificacion = estado
            else:
                if anterior is None:
                    clasificacion = "SIN_SALARIO_ANTERIOR"
                elif nuevo == anterior:
                    clasificacion = "SIN_CAMBIOS"
                elif nuevo > anterior:
                    clasificacion = "AUMENTO"
                else:
                    clasificacion = "DISMINUCION"
                if registro["IdAsignacionCargoCliente"] is None:
                    motivos.append("Falta asignacion salarial.")
                if anterior is None:
                    motivos.append("No existe salario anterior verificable.")
                if clasificacion == "DISMINUCION":
                    motivos.append("Requiere revision de disminucion salarial.")
                motivos.extend(registro["Advertencias"])
            registro["ClasificacionCambio"] = clasificacion
            registro["ObservacionesAplicacion"] = motivos
            registro["EstadoAplicacionPreliminar"] = "PENDIENTE_VALIDACION"
            totales[clasificacion] += 1
        maestro["ResumenCambios"] = {
            clave: totales[clave] for clave in (
                "SIN_CAMBIOS", "AUMENTO", "DISMINUCION",
                "SIN_SALARIO_ANTERIOR", "NO_ENCONTRADO", "ERROR"
            )
        }
        maestro["PuedeAplicar"] = False
        maestro["ValidacionesPendientes"] = [
            "Conciliar la poblacion laboral completa por identificacion.",
            "Validar fuentes salariales y vigencia salarial.",
        ]
        return maestro

    def validar_aplicacion(
        self, contenido, fecha_vigencia, *, correccion=False
    ):
        from datetime import datetime, timezone, timedelta
        from sqlalchemy import text

        maestro = self.preparar_actualizacion(contenido)
        motivos = []
        if fecha_vigencia > datetime.now(timezone(timedelta(hours=-5))).date():
            motivos.append("La vigencia futura solo permite simulacion.")
        if not correccion and self.repo.existe_carga_aplicada(
            maestro['HashArchivo'], fecha_vigencia
        ):
            motivos.append("Este archivo y vigencia ya fueron aplicados.")
        if not correccion and any(r.get('IdDetalleOriginal') is not None or
               any('IdDetalleOriginal invalido' in e for e in r['Errores'])
               for r in maestro['Registros']):
            motivos.append('El archivo contiene referencias de correccion; requiere el flujo de correcciones.')
        if not correccion and self.repo.buscar_cargas_originales_por_hash(
            maestro['HashArchivo'], fecha_vigencia
        ):
            motivos.append('Ya existe una carga original para este archivo.')
        poblacion = self.repo.obtener_poblacion_minima()
        ids = {r['IdRegistroPersonal'] for r in maestro['Registros'] if r['IdRegistroPersonal'] is not None}
        faltantes = set() if correccion else poblacion - ids
        maestro['TotalFaltantesMaestro'] = len(faltantes)
        for r in maestro['Registros']:
            estado = r['EstadoPreliminar']
            persona = r['IdRegistroPersonal']
            observaciones = list(r['Errores']) + list(r['ObservacionesAplicacion'])
            validacion = 'VALIDADO'
            if estado == 'NO_ENCONTRADO':
                validacion = 'NO_ENCONTRADO'
                observaciones.append('Identificacion no encontrada en el aplicativo.')
            elif estado != 'COINCIDENTE':
                validacion = 'ERROR'
                if any('duplicada en el maestro' in e for e in r['Errores']):
                    validacion = 'DUPLICADO_EXCEL'
                elif not r['IdentificacionNormalizada']:
                    validacion = 'IDENTIFICACION_INVALIDA'
                elif r['SalarioNuevo'] is None:
                    validacion = 'SALARIO_INVALIDO'
                elif any('ambigua en el aplicativo' in e for e in r['Errores']):
                    validacion = 'DUPLICADO_APLICATIVO'
            elif persona not in poblacion:
                validacion = 'NO_ELEGIBLE'
                observaciones.append('Trabajador fuera de la poblacion laboral elegible.')
            elif not r['IdAsignacionCargoCliente']:
                validacion = 'SIN_ASIGNACION'
            elif r['SalarioAnterior'] is None or not Decimal(str(r['SalarioAnterior'])).is_finite() or r['SalarioAnterior'] <= 0:
                validacion = 'ERROR'
                observaciones.append('Salario anterior no verificable.')
            elif r['ClasificacionCambio'] == 'DISMINUCION':
                validacion = 'ERROR'
            elif not correccion and self.repo.existe_trabajador_aplicado(
                persona, fecha_vigencia
            ):
                validacion = 'ERROR'
                observaciones.append('Trabajador ya procesado para esta vigencia; no se repetira la escritura.')
            else:
                historial = self.repo.obtener_historial_salarial(persona)
                if historial:
                    ultimo = historial[0]
                    if (ultimo['FechaHasta'] is not None or ultimo['FechaDesde'] > fecha_vigencia
                        or ultimo['SalarioBasico'] != r['SalarioAnterior']
                        or (ultimo['FechaDesde'] == fecha_vigencia and ultimo['SalarioBasico'] != r['SalarioNuevo'])):
                        validacion = 'ERROR'
                        observaciones.append('Historial salarial incompatible con la vigencia o el salario actual.')
            r['EstadoValidacion'] = validacion
            r['Observacion'] = '; '.join(dict.fromkeys(observaciones))
            r['EstadoAplicacionPreliminar'] = 'LISTO' if validacion == 'VALIDADO' else 'PENDIENTE_VALIDACION'

        personas = Counter(r['IdRegistroPersonal'] for r in maestro['Registros'] if r['IdRegistroPersonal'] is not None)
        for r in maestro['Registros']:
            if r['IdRegistroPersonal'] is not None and personas[r['IdRegistroPersonal']] > 1:
                r['EstadoValidacion'] = 'DUPLICADO_EXCEL'
                r['EstadoAplicacionPreliminar'] = 'PENDIENTE_VALIDACION'
                r['Observacion'] += '; Varias filas corresponden al mismo trabajador.'

        # Los faltantes se guardan como detalles separados, sin inventar salario nuevo.
        maestro['FaltantesMaestro'] = []
        if faltantes:
            filas = self.db.execute(text('''SELECT "IdRegistroPersonal", "NumeroIdentificacion",
                TRIM(CONCAT_WS(' ', "Nombres", "Apellidos")) AS "NombreCompleto"
                FROM public."RegistroPersonal" WHERE "IdRegistroPersonal" = ANY(:ids)
                ORDER BY "IdRegistroPersonal"'''), {'ids': sorted(faltantes)}).mappings().all()
            for f in filas:
                maestro['FaltantesMaestro'].append(dict(
                    IdRegistroPersonal=f['IdRegistroPersonal'],
                    NumeroIdentificacionExcel=f['NumeroIdentificacion'],
                    NombreCompletoAplicativo=f['NombreCompleto'],
                    EstadoValidacion='FALTANTE_MAESTRO',
                    Observacion='Trabajador elegible ausente del maestro.'))
        validos = sum(r['EstadoValidacion'] == 'VALIDADO' for r in maestro['Registros'])
        maestro['TotalListos'] = validos
        maestro['TotalPendientes'] = maestro['TotalRegistros'] - validos + len(faltantes)
        maestro['ValidacionesPendientes'] = motivos
        maestro['PuedeAplicar'] = not motivos and validos > 0
        maestro['PuedeRegistrarCarga'] = not motivos
        return maestro

    @staticmethod
    def _marcar_ya_procesado(registro):
        # Estado informativo: estas filas nunca se guardan ni se aplican.
        registro["EstadoCorreccion"] = "YA_PROCESADO"
        registro["EstadoAplicacionPreliminar"] = "OMITIDO"
        registro["EstadoValidacion"] = "YA_PROCESADO"
        registro["Observacion"] = (
            "Registro ya procesado o solucionado en esta carga. "
            "El salario vigente no sera modificado."
        )

    def validar_correccion(self, id_carga_original, contenido):
        """Simula correcciones de un maestro existente, sin escrituras."""
        carga = self.repo.obtener_carga(id_carga_original)
        if not carga or carga["TipoCarga"] != "ORIGINAL":
            raise ValueError("La carga original no existe.")
        if carga["Estado"] not in {
            "CON_INCONSISTENCIAS", "APLICADA_PARCIALMENTE", "APLICADA"
        }:
            raise ValueError("La carga original no admite correcciones.")

        fecha = carga["FechaVigencia"]
        maestro = self.validar_aplicacion(
            contenido, fecha, correccion=True
        )
        pendientes = self.repo.obtener_pendientes_carga(id_carga_original)
        por_id = {
            d["IdCargaMaestroSalarialDetalle"]: d for d in pendientes
        }
        originales = self.repo.obtener_detalle_carga(id_carga_original)
        originales_por_id = {
            d["IdCargaMaestroSalarialDetalle"]: d for d in originales
        }
        cerrados_por_identificacion = {}
        for detalle in originales:
            if detalle["IdCargaMaestroSalarialDetalle"] in por_id:
                continue
            identificacion = self.normalizar_identificacion(
                detalle["NumeroIdentificacionExcel"]
            )
            if identificacion:
                cerrados_por_identificacion.setdefault(
                    identificacion, []
                ).append(detalle)
        referencias = Counter(
            r["IdDetalleOriginal"] for r in maestro["Registros"]
            if r.get("IdDetalleOriginal") is not None
        )
        for registro in maestro["Registros"]:
            persona = registro["IdRegistroPersonal"]
            referencia = registro.get("IdDetalleOriginal")
            registro["IdsDetallesResolucion"] = []
            registro["EstadoCorreccion"] = "PENDIENTE"
            motivo = None
            objetivo = por_id.get(referencia)
            aplicaciones = (
                self.repo.obtener_aplicaciones_trabajador(persona, fecha)
                if persona is not None else []
            )
            if registro["Errores"]:
                motivo = "La fila contiene errores de origen."
            elif referencia is not None and referencias[referencia] > 1:
                motivo = "Referencia original repetida en el Excel."
            elif referencia is not None and referencia not in originales_por_id:
                motivo = "Referencia ajena a la carga original."
            elif referencia is not None and objetivo is None:
                cerrado = originales_por_id[referencia]
                if cerrado["IdRegistroPersonal"] not in {None, persona}:
                    motivo = "La referencia corresponde a otro trabajador."
                elif cerrado["IdRegistroPersonal"] is None and not (
                    any(
                        a["IdCargaOriginal"] == id_carga_original
                        and a["IdCargaMaestroSalarialDetalle"]
                        == cerrado["IdDetalleResolucion"]
                        for a in aplicaciones
                    )
                    or self.normalizar_identificacion(
                        cerrado["NumeroIdentificacionExcel"]
                    ) == registro["IdentificacionNormalizada"]
                ):
                    motivo = "La referencia solucionada no corresponde a la fila."
                else:
                    self._marcar_ya_procesado(registro)
                    continue
            elif referencia is None and not any(
                (
                    persona is not None
                    and d["IdRegistroPersonal"] == persona
                )
                or (
                    self.normalizar_identificacion(
                        d["NumeroIdentificacionExcel"]
                    ) == registro["IdentificacionNormalizada"]
                )
                for d in pendientes
            ) and len(cerrados_por_identificacion.get(
                registro["IdentificacionNormalizada"], []
            )) == 1:
                cerrado = cerrados_por_identificacion[
                    registro["IdentificacionNormalizada"]
                ][0]
                if cerrado["IdRegistroPersonal"] in {None, persona}:
                    self._marcar_ya_procesado(registro)
                    continue
                motivo = "La identificacion original corresponde a otro trabajador."
            elif objetivo and objetivo["IdRegistroPersonal"] not in {
                None, persona
            }:
                motivo = "La referencia corresponde a otro trabajador."
            elif aplicaciones:
                misma_carga = all(
                    a["IdCargaMaestroSalarial"] == id_carga_original
                    or a["IdCargaOriginal"] == id_carga_original
                    for a in aplicaciones
                )
                if (
                    referencia is None and len(aplicaciones) == 1
                    and misma_carga
                    and aplicaciones[0]["SalarioNuevo"]
                    == registro["SalarioNuevo"]
                    and registro["EstadoValidacion"] == "VALIDADO"
                ):
                    self._marcar_ya_procesado(registro)
                    continue
                motivo = "Ya existe una aplicacion para esta vigencia."
            elif registro["EstadoValidacion"] != "VALIDADO":
                motivo = "La fila no supera la validacion salarial."
            else:
                candidatos = [
                    d for d in pendientes
                    if d["IdRegistroPersonal"] == persona
                    or (
                        d["IdRegistroPersonal"] is None
                        and self.normalizar_identificacion(
                            d["NumeroIdentificacionExcel"]
                        ) == registro["IdentificacionNormalizada"]
                    )
                ]
                if objetivo is None:
                    if len(candidatos) == 1:
                        objetivo = candidatos[0]
                    else:
                        motivo = "Se requiere una referencia original explicita."
                if objetivo is not None and motivo is None:
                    registro["IdDetalleOriginal"] = objetivo[
                        "IdCargaMaestroSalarialDetalle"
                    ]
                    registro["IdsDetallesResolucion"] = [
                        registro["IdDetalleOriginal"]
                    ]
                    # Solo asociar faltantes inequívocos del mismo trabajador.
                    for d in candidatos:
                        detalle = d["IdCargaMaestroSalarialDetalle"]
                        if (
                            detalle != registro["IdDetalleOriginal"]
                            and d["EstadoValidacion"] == "FALTANTE_MAESTRO"
                            and d["IdRegistroPersonal"] == persona
                        ):
                            registro["IdsDetallesResolucion"].append(detalle)
                    registro["EstadoCorreccion"] = "LISTO"
            if motivo:
                registro["EstadoCorreccion"] = "PENDIENTE"
                registro["EstadoAplicacionPreliminar"] = "PENDIENTE_VALIDACION"
                registro["EstadoValidacion"] = "ERROR"
                registro["Observacion"] = "; ".join(
                    filter(None, [registro["Observacion"], motivo])
                )

        usos = Counter(
            detalle for r in maestro["Registros"]
            for detalle in r["IdsDetallesResolucion"]
        )
        for registro in maestro["Registros"]:
            if any(usos[d] > 1 for d in registro["IdsDetallesResolucion"]):
                registro["EstadoCorreccion"] = "PENDIENTE"
                registro["EstadoValidacion"] = "ERROR"
                registro["EstadoAplicacionPreliminar"] = "PENDIENTE_VALIDACION"
                registro["IdsDetallesResolucion"] = []
                registro["Observacion"] += "; Resolucion ambigua entre filas."

        estados = Counter(r["EstadoCorreccion"] for r in maestro["Registros"])
        maestro["TotalConErrores"] = sum(
            r["EstadoCorreccion"] == "PENDIENTE"
            and r["EstadoPreliminar"] != "NO_ENCONTRADO"
            for r in maestro["Registros"]
        )
        maestro["TotalNoEncontrados"] = sum(
            r["EstadoCorreccion"] == "PENDIENTE"
            and r["EstadoPreliminar"] == "NO_ENCONTRADO"
            for r in maestro["Registros"]
        )
        if self.repo.existe_carga_aplicada(maestro["HashArchivo"], fecha):
            maestro["ValidacionesPendientes"].append(
                "El archivo ya fue aplicado para esta vigencia."
            )
        maestro.update(
            IdCargaOriginal=id_carga_original,
            FechaVigencia=fecha,
            TotalListos=estados["LISTO"],
            TotalYaProcesados=estados["YA_PROCESADO"],
            TotalPendientes=estados["PENDIENTE"],
            TotalPendientesOriginal=len(pendientes),
            PuedeAplicar=(
                not maestro["ValidacionesPendientes"] and estados["LISTO"] > 0
            ),
            PuedeRegistrarCarga=(
                not maestro["ValidacionesPendientes"] and estados["LISTO"] > 0
            ),
        )
        return maestro

    def aplicar_maestro(self, contenido, nombre_archivo, fecha_vigencia, usuario):
        try:
            self.repo.bloquear_fuentes_salariales()
            maestro = self.validar_aplicacion(contenido, fecha_vigencia)
            if not maestro['PuedeRegistrarCarga']:
                self.db.rollback()
                return {'success': False, 'resultado': maestro}
            carga = self.repo.crear_carga(nombre_archivo, maestro['HashArchivo'], fecha_vigencia,
                                         'AMBAS', usuario, maestro['TotalRegistros'])
            id_carga = carga['IdCargaMaestroSalarial']
            actualizados = 0
            validos = []
            for r in maestro['Registros'] + maestro['FaltantesMaestro']:
                id_detalle = self.repo.guardar_detalle_carga(id_carga,
                    r)['IdCargaMaestroSalarialDetalle']
                if r['EstadoValidacion'] != 'VALIDADO':
                    continue
                persona = r['IdRegistroPersonal']
                nuevo = r['SalarioNuevo']
                acc = self.repo.obtener_asignacion_cargo_cliente(persona)[0]
                vinculaciones = self.repo.obtener_vinculaciones_activas(persona)
                vl = vinculaciones[0] if vinculaciones else None
                cambio = acc['Salario'] != nuevo or (vl is not None and vl['Salario'] != nuevo)
                if acc['Salario'] != nuevo:
                    self.repo.actualizar_salario_asignacion(acc['IdAsignacionCargoCliente'],
                        persona,
                        acc['Salario'],
                        nuevo,
                        usuario)
                if vl is not None and vl['Salario'] != nuevo:
                    self.repo.actualizar_salario_vinculacion(vl['IdVinculacionLaboral'],
                        persona,
                        vl['IdEmpresaContratante'],
                        vl['Salario'],
                        nuevo,
                        usuario)
                historial = self.repo.obtener_historial_vigente_bloqueado(persona)
                if historial is None or historial['SalarioBasico'] != nuevo:
                    if historial:
                        self.repo.cerrar_historial_salarial(historial['IdHistorialSalario'],
                            persona,
                            fecha_vigencia)
                    self.repo.registrar_historial_salarial(persona, r['IdVinculacionLaboral'], nuevo,
                        fecha_vigencia, 'MAESTRO_SINERGY', f'Carga salarial {id_carga}', usuario)
                self.repo.finalizar_detalle(id_detalle,
                    'ACTUALIZADO' if cambio else 'SIN_CAMBIOS')
                actualizados += int(cambio)
                validos.append(r)
            for r in validos:
                persona = r['IdRegistroPersonal']
                nuevo = r['SalarioNuevo']
                acc = self.repo.obtener_asignacion_cargo_cliente(persona)
                vl = self.repo.obtener_vinculaciones_activas(persona)
                hs = self.repo.obtener_salario_por_fecha(persona, fecha_vigencia)
                if len(acc) != 1 or acc[0]['Salario'] != nuevo or len(vl) > 1 or any(v['Salario'] != nuevo for v in vl) or len(hs) != 1 or hs[0]['SalarioBasico'] != nuevo:
                    raise ValueError('La verificacion salarial final no coincide.')
            resumen = dict(TotalCoincidentes=maestro['TotalCoincidentes'],
                TotalNoEncontrados=maestro['TotalNoEncontrados'],
                TotalFaltantesMaestro=maestro['TotalFaltantesMaestro'],
                TotalDuplicados=sum(r['EstadoValidacion'] in {'DUPLICADO_EXCEL','DUPLICADO_APLICATIVO'} for r in maestro['Registros']),
                TotalConErrores=sum(r['EstadoValidacion'] not in {'VALIDADO','NO_ENCONTRADO'} for r in maestro['Registros']),
                TotalActualizados=actualizados, TotalSinCambios=len(validos)-actualizados,
                TotalPendientes=maestro['TotalPendientes'])
            resultado = self.repo.finalizar_carga_parcial(id_carga, resumen, usuario)
            self.db.commit()
            return {'success': bool(validos),
                'carga_registrada': True,
                'resultado': resultado}
        except Exception:
            self.db.rollback()
            raise


    def aplicar_correccion(self, id_carga_original, contenido, nombre_archivo, usuario):
        """Aplica las filas validas y consolida el maestro en una transaccion."""
        try:
            self.repo.bloquear_fuentes_salariales()
            original = self.repo.bloquear_carga(id_carga_original)
            maestro = self.validar_correccion(id_carga_original, contenido)
            if not maestro["PuedeAplicar"]:
                self.db.rollback()
                return {"success": False, "carga_registrada": False, "resultado": maestro}

            fecha = original["FechaVigencia"]
            if self.repo.existe_carga_aplicada(maestro["HashArchivo"], fecha):
                maestro["ValidacionesPendientes"].append(
                    "El archivo ya fue aplicado para esta vigencia."
                )
                self.db.rollback()
                return {"success": False, "carga_registrada": False, "resultado": maestro}

            filas = [
                r for r in maestro["Registros"]
                if r["EstadoCorreccion"] != "YA_PROCESADO"
            ]
            carga = self.repo.crear_carga(
                nombre_archivo, maestro["HashArchivo"], fecha,
                original["AlcanceEmpresa"], usuario, len(filas),
                tipo_carga="CORRECCION", id_carga_original=id_carga_original,
            )
            id_carga = carga["IdCargaMaestroSalarial"]
            actualizados = 0
            resoluciones = []
            for r in filas:
                listo = r["EstadoCorreccion"] == "LISTO"
                detalle = dict(r)
                if not listo:
                    # Una referencia ajena o invalida no debe crear una FK.
                    detalle["IdDetalleOriginal"] = None
                else:
                    for referencia in sorted(r["IdsDetallesResolucion"]):
                        self.repo.bloquear_detalle_original(
                            id_carga_original, referencia
                        )
                id_detalle = self.repo.guardar_detalle_carga(
                    id_carga, detalle
                )["IdCargaMaestroSalarialDetalle"]
                if not listo:
                    continue
                persona = r["IdRegistroPersonal"]
                if self.repo.existe_trabajador_aplicado(persona, fecha):
                    raise ValueError("Trabajador ya procesado para esta vigencia.")
                nuevo = r["SalarioNuevo"]
                asignaciones = self.repo.obtener_asignacion_cargo_cliente(persona)
                vinculaciones = self.repo.obtener_vinculaciones_activas(persona)
                if len(asignaciones) != 1 or len(vinculaciones) > 1:
                    raise ValueError("Fuentes salariales ambiguas.")
                acc = asignaciones[0]
                vl = vinculaciones[0] if vinculaciones else None
                cambio = acc["Salario"] != nuevo or (
                    vl is not None and vl["Salario"] != nuevo
                )
                if acc["Salario"] != nuevo:
                    self.repo.actualizar_salario_asignacion(
                        acc["IdAsignacionCargoCliente"], persona,
                        acc["Salario"], nuevo, usuario,
                    )
                if vl is not None and vl["Salario"] != nuevo:
                    self.repo.actualizar_salario_vinculacion(
                        vl["IdVinculacionLaboral"], persona,
                        vl["IdEmpresaContratante"], vl["Salario"], nuevo, usuario,
                    )
                historial = self.repo.obtener_historial_vigente_bloqueado(persona)
                if historial is None or historial["SalarioBasico"] != nuevo:
                    if historial:
                        self.repo.cerrar_historial_salarial(
                            historial["IdHistorialSalario"], persona, fecha
                        )
                    self.repo.registrar_historial_salarial(
                        persona, r["IdVinculacionLaboral"], nuevo, fecha,
                        "MAESTRO_SINERGY", f"Correccion salarial {id_carga}", usuario,
                    )
                self.repo.finalizar_detalle(
                    id_detalle, "ACTUALIZADO" if cambio else "SIN_CAMBIOS"
                )
                actualizados += int(cambio)
                acc = self.repo.obtener_asignacion_cargo_cliente(persona)
                vl = self.repo.obtener_vinculaciones_activas(persona)
                hs = self.repo.obtener_salario_por_fecha(persona, fecha)
                if (
                    len(acc) != 1 or acc[0]["Salario"] != nuevo
                    or len(vl) > 1 or any(v["Salario"] != nuevo for v in vl)
                    or len(hs) != 1 or hs[0]["SalarioBasico"] != nuevo
                ):
                    raise ValueError("La verificacion salarial final no coincide.")
                resoluciones.append((id_detalle, r["IdsDetallesResolucion"]))

            resumen = dict(
                TotalCoincidentes=sum(r["EstadoPreliminar"] == "COINCIDENTE" for r in filas),
                TotalNoEncontrados=sum(r["EstadoPreliminar"] == "NO_ENCONTRADO" for r in filas),
                TotalFaltantesMaestro=0,
                TotalDuplicados=sum(any("duplicada" in e for e in r["Errores"]) for r in filas),
                TotalConErrores=len(filas) - len(resoluciones),
                TotalActualizados=actualizados,
                TotalSinCambios=len(resoluciones) - actualizados,
                TotalPendientes=len(filas) - len(resoluciones),
            )
            resultado = self.repo.finalizar_carga_parcial(id_carga, resumen, usuario)
            for id_detalle, referencias in resoluciones:
                for referencia in referencias:
                    self.repo.vincular_resolucion(
                        id_carga_original, referencia, id_detalle
                    )
            consolidado = self.repo.consolidar_carga_original(id_carga_original, usuario)
            if consolidado["TotalPendientes"] != len(
                self.repo.obtener_pendientes_carga(id_carga_original)
            ):
                raise ValueError("El total de pendientes no coincide con el maestro.")
            self.db.commit()
            return {
                "success": True, "carga_registrada": True,
                "resultado": resultado, "carga_original": consolidado,
                "TotalYaProcesados": maestro["TotalYaProcesados"],
            }
        except Exception:
            self.db.rollback()
            raise


    # GS-10: consulta y actualización individual, sin crear cargas Excel.
    def buscar_trabajadores_individual(self, consulta, limite=30):
        from sqlalchemy import text
        consulta = consulta.strip()
        if not 2 <= len(consulta) <= 150 or not 1 <= limite <= 50:
            raise ValueError("Consulta o límite inválido.")
        filas = self.db.execute(text("""
            SELECT rp."IdRegistroPersonal", rp."NumeroIdentificacion",
                   TRIM(CONCAT_WS(' ', rp."Nombres", rp."Apellidos")) AS "NombreCompleto",
                   rp."IdEstadoProceso"
            FROM public."RegistroPersonal" rp
            WHERE (rp."IdEstadoProceso" = 25 OR EXISTS (
                SELECT 1 FROM public."HistorialSalarioTrabajador" hs
                WHERE hs."IdRegistroPersonal" = rp."IdRegistroPersonal"
            ) OR EXISTS (
                SELECT 1 FROM public."VinculacionLaboral" vl
                WHERE vl."IdRegistroPersonal" = rp."IdRegistroPersonal"
                  AND vl."EstadoVinculacion" = 'ACTIVO'
            )) AND (
                STRPOS(LOWER(rp."NumeroIdentificacion"), LOWER(:q)) > 0
                OR STRPOS(LOWER(CONCAT_WS(' ', rp."Nombres", rp."Apellidos")), LOWER(:q)) > 0
            )
            ORDER BY CASE WHEN rp."NumeroIdentificacion" = :q THEN 0 ELSE 1 END,
                     "NombreCompleto", rp."IdRegistroPersonal"
            LIMIT :limite
        """), {"q": consulta, "limite": limite}).mappings().all()
        return [dict(f) for f in filas]

    def consultar_trabajador_individual(self, persona):
        from sqlalchemy import text
        fila = self.db.execute(text("""
            SELECT "IdRegistroPersonal", "NumeroIdentificacion", "IdEstadoProceso",
                   TRIM(CONCAT_WS(' ', "Nombres", "Apellidos")) AS "NombreCompleto"
            FROM public."RegistroPersonal" WHERE "IdRegistroPersonal" = :id
        """), {"id": persona}).mappings().first()
        if fila is None:
            raise LookupError("Trabajador no encontrado.")
        acc = self.repo.obtener_asignacion_cargo_cliente(persona)
        vl = self.repo.obtener_vinculaciones_activas(persona)
        historial = self.repo.obtener_historial_salarial(persona)
        motivos = []
        if persona not in self.repo.obtener_poblacion_minima():
            motivos.append("Trabajador fuera de la población laboral elegible.")
        if len(acc) != 1 or len(vl) > 1:
            motivos.append("Fuentes salariales ausentes o ambiguas.")
        anterior = acc[0]["Salario"] if len(acc) == 1 else None
        try:
            anterior = self.normalizar_salario(anterior)
        except ValueError:
            anterior = None
            motivos.append("Salario anterior no verificable.")
        if len(vl) == 1 and vl[0]["Salario"] is not None and vl[0]["Salario"] != anterior:
            motivos.append("Las fuentes salariales tienen valores diferentes.")
        identificacion = self.normalizar_identificacion(fila["NumeroIdentificacion"])
        if not identificacion or len(self.repo.buscar_trabajador_por_identificacion(identificacion)) != 1:
            motivos.append("Identificación inválida o ambigua.")
        return {"trabajador": dict(fila), "SalarioActual": anterior,
                "asignaciones": acc, "vinculaciones": vl, "historial": historial,
                "PuedeActualizar": not motivos, "Motivos": motivos}

    def _preparar_individual(self, persona, salario, fecha, motivo, salario_esperado):
        from datetime import datetime, timezone, timedelta
        from sqlalchemy import text
        nuevo = self.normalizar_salario(salario)
        esperado = self.normalizar_salario(salario_esperado)
        motivo = motivo.strip()
        if not motivo or len(motivo) > 1000:
            raise ValueError("El motivo es obligatorio (máximo 1000 caracteres).")
        datos = self.consultar_trabajador_individual(persona)
        motivos = list(datos["Motivos"])
        anterior = datos["SalarioActual"]
        vl = datos["vinculaciones"]
        ciclo = vl[0] if len(vl) == 1 else None
        historial = datos["historial"]
        if anterior != esperado:
            motivos.append("El salario cambió desde la consulta. Actualice la información.")
        if anterior is not None and nuevo < anterior:
            motivos.append("La disminución salarial requiere revisión.")
        if fecha > datetime.now(timezone(timedelta(hours=-5))).date():
            motivos.append("La vigencia futura solo permite simulación.")
        if ciclo and (ciclo["FechaIngreso"] is None or fecha < ciclo["FechaIngreso"]):
            motivos.append("Fecha incompatible con el ingreso del ciclo activo.")
        pendiente = self.db.execute(text("""SELECT EXISTS (
            SELECT 1 FROM public."VinculacionLaboral"
            WHERE "IdRegistroPersonal" = :id AND "EstadoVinculacion" = 'EN_PROCESO'
        )"""), {"id": persona}).scalar()
        if pendiente:
            motivos.append("Existe una vinculación en proceso; requiere revisión.")
        if historial:
            ultimo = historial[0]
            id_ciclo = ciclo["IdVinculacionLaboral"] if ciclo else None
            if (ultimo["FechaHasta"] is not None or ultimo["FechaDesde"] > fecha
                or ultimo["SalarioBasico"] != anterior
                or ultimo["IdVinculacionLaboral"] != id_ciclo
                or (ultimo["FechaDesde"] == fecha and nuevo != anterior)):
                motivos.append("Historial salarial incompatible con la vigencia o el ciclo actual.")
        if self.repo.existe_trabajador_aplicado(persona, fecha) and nuevo != anterior:
            motivos.append("Ya existe una carga aplicada para esta vigencia.")
        return {**datos, "SalarioNuevo": nuevo, "FechaVigencia": fecha,
                "MotivoCambio": motivo, "PuedeActualizar": not motivos,
                "Motivos": motivos, "CambioSalario": anterior != nuevo,
                "CreaHistorial": not historial or anterior != nuevo}

    def validar_individual(self, persona, salario, fecha, motivo, salario_esperado):
        return self._preparar_individual(persona, salario, fecha, motivo, salario_esperado)

    def aplicar_individual(self, persona, salario, fecha, motivo, salario_esperado, usuario):
        try:
            # Mismo bloqueo que las cargas masivas: serializa las fuentes compartidas.
            self.repo.bloquear_fuentes_salariales()
            if not self.repo.bloquear_trabajador(persona):
                raise LookupError("Trabajador no encontrado.")
            datos = self._preparar_individual(persona, salario, fecha, motivo, salario_esperado)
            if not datos["PuedeActualizar"]:
                raise ValueError("; ".join(datos["Motivos"]))
            nuevo = datos["SalarioNuevo"]
            acc = datos["asignaciones"][0]
            vl = datos["vinculaciones"]
            ciclo = vl[0] if vl else None
            id_ciclo = ciclo["IdVinculacionLaboral"] if ciclo else None
            abierto = self.repo.obtener_historial_vigente_bloqueado(persona)
            if acc["Salario"] != nuevo:
                self.repo.actualizar_salario_asignacion(acc["IdAsignacionCargoCliente"], persona, acc["Salario"], nuevo, usuario)
            if ciclo and ciclo["Salario"] != nuevo:
                self.repo.actualizar_salario_vinculacion(id_ciclo, persona, ciclo["IdEmpresaContratante"], ciclo["Salario"], nuevo, usuario)
            if abierto is None or abierto["SalarioBasico"] != nuevo:
                if abierto:
                    self.repo.cerrar_historial_salarial(abierto["IdHistorialSalario"], persona, fecha)
                self.repo.registrar_historial_salarial(persona, id_ciclo, nuevo, fecha,
                    "ACTUALIZACION_INDIVIDUAL", datos["MotivoCambio"], usuario)
            acc_final = self.repo.obtener_asignacion_cargo_cliente(persona)
            vl_final = self.repo.obtener_vinculaciones_activas(persona)
            hs = self.repo.obtener_salario_por_fecha(persona, fecha)
            if (len(acc_final) != 1 or acc_final[0]["Salario"] != nuevo
                or len(vl_final) != len(vl) or any(v["Salario"] != nuevo for v in vl_final)
                or len(hs) != 1 or hs[0]["SalarioBasico"] != nuevo
                or hs[0]["IdVinculacionLaboral"] != id_ciclo):
                raise ValueError("La verificación salarial final no coincide.")
            resultado = self.consultar_trabajador_individual(persona)
            self.db.commit()
            return {"success": True, "CambioSalario": datos["CambioSalario"],
                    "CreaHistorial": datos["CreaHistorial"], "resultado": resultado}
        except Exception:
            self.db.rollback()
            raise
