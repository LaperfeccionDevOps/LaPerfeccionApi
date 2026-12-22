import re

from sqlalchemy import text
from sqlalchemy.orm import Session


class GestionSalarialRepo:

    def __init__(self, db: Session):
        self.db = db

    def buscar_trabajador_por_identificacion(
        self,
        numero_identificacion: str
    ):
        consulta = text("""
            SELECT
                rp."IdRegistroPersonal",
                rp."NumeroIdentificacion",
                rp."Nombres",
                rp."Apellidos",
                TRIM(
                    CONCAT_WS(
                        ' ',
                        rp."Nombres",
                        rp."Apellidos"
                    )
                ) AS "NombreCompleto"
            FROM public."RegistroPersonal" rp
            WHERE REGEXP_REPLACE(UPPER(rp."NumeroIdentificacion"),
                                 '[[:space:].-]', '', 'g') = :identificacion
            ORDER BY rp."IdRegistroPersonal"
        """)

        resultado = self.db.execute(
            consulta,
            {
                "identificacion": re.sub(r"[\s.\-]", "", numero_identificacion.strip().upper())
            }
        ).mappings().all()

        return [dict(fila) for fila in resultado]

    def obtener_asignacion_cargo_cliente(
        self,
        id_registro_personal: int
    ):
        consulta = text("""
            SELECT
                acc."IdAsignacionCargoCliente",
                acc."IdRegistroPersonal",
                acc."Salario",
                acc."FechaActualizacion"
            FROM public."AsignacionCargoCliente" acc
            WHERE acc."IdRegistroPersonal" = :id_registro_personal
            ORDER BY acc."IdAsignacionCargoCliente"
        """)

        resultado = self.db.execute(
            consulta,
            {
                "id_registro_personal": id_registro_personal
            }
        ).mappings().all()

        return [dict(fila) for fila in resultado]

    def obtener_vinculaciones_activas(
        self,
        id_registro_personal: int
    ):
        consulta = text("""
            SELECT
                vl."IdVinculacionLaboral",
                vl."IdRegistroPersonal",
                vl."NumeroCiclo",
                vl."EstadoVinculacion",
                vl."FechaIngreso",
                vl."IdEmpresaContratante",
                vl."Salario",
                vl."FechaActualizacion"
            FROM public."VinculacionLaboral" vl
            WHERE vl."IdRegistroPersonal" = :id_registro_personal
              AND vl."EstadoVinculacion" = 'ACTIVO'
            ORDER BY vl."NumeroCiclo" DESC
        """)

        resultado = self.db.execute(
            consulta,
            {
                "id_registro_personal": id_registro_personal
            }
        ).mappings().all()

        return [dict(fila) for fila in resultado]

    def obtener_historial_salarial(
        self,
        id_registro_personal: int
    ):
        consulta = text("""
            SELECT
                hs."IdHistorialSalario",
                hs."IdRegistroPersonal",
                hs."IdVinculacionLaboral",
                hs."SalarioBasico",
                hs."FechaDesde",
                hs."FechaHasta",
                hs."FuenteSalario",
                hs."MotivoCambio",
                hs."FechaCreacion",
                hs."CreadoPor"
            FROM public."HistorialSalarioTrabajador" hs
            WHERE hs."IdRegistroPersonal" = :id_registro_personal
              AND NOT hs."AnuladoPorRetiro"
            ORDER BY
                hs."FechaDesde" DESC,
                hs."IdHistorialSalario" DESC
        """)

        resultado = self.db.execute(
            consulta,
            {
                "id_registro_personal": id_registro_personal
            }
        ).mappings().all()

        return [dict(fila) for fila in resultado]

    def obtener_salario_por_fecha(
        self,
        id_registro_personal: int,
        fecha
    ):
        consulta = text("""
            SELECT
                hs."IdHistorialSalario",
                hs."IdRegistroPersonal",
                hs."IdVinculacionLaboral",
                hs."SalarioBasico",
                hs."FechaDesde",
                hs."FechaHasta",
                hs."FuenteSalario"
            FROM public."HistorialSalarioTrabajador" hs
            WHERE hs."IdRegistroPersonal" = :id_registro_personal
              AND NOT hs."AnuladoPorRetiro"
              AND hs."FechaDesde" <= :fecha
              AND (
                  hs."FechaHasta" IS NULL
                  OR hs."FechaHasta" >= :fecha
              )
            ORDER BY hs."FechaDesde" DESC
        """)

        resultado = self.db.execute(
            consulta,
            {
                "id_registro_personal": id_registro_personal,
                "fecha": fecha
            }
        ).mappings().all()

        return [dict(fila) for fila in resultado]

    def obtener_carga(
        self,
        id_carga: int
    ):
        consulta = text("""
            SELECT *
            FROM public."CargaMaestroSalarial"
            WHERE "IdCargaMaestroSalarial" = :id_carga
        """)

        resultado = self.db.execute(
            consulta,
            {"id_carga": id_carga}
        ).mappings().first()

        return dict(resultado) if resultado else None

    def obtener_detalle_carga(
        self,
        id_carga: int
    ):
        consulta = text("""
            SELECT *
            FROM public."CargaMaestroSalarialDetalle"
            WHERE "IdCargaMaestroSalarial" = :id_carga
            ORDER BY
                "NumeroFilaExcel" NULLS LAST,
                "IdCargaMaestroSalarialDetalle"
        """)

        resultado = self.db.execute(
            consulta,
            {"id_carga": id_carga}
        ).mappings().all()

        return [dict(fila) for fila in resultado]

    # Operaciones de escritura: la transacción pertenece al servicio.
    # Ningún método de este repositorio ejecuta commit.

    def _ejecutar_una_fila(self, consulta, parametros):
        resultado = self.db.execute(text(consulta), parametros).mappings().one_or_none()
        if resultado is None:
            raise ValueError("La operación no afectó el registro esperado.")
        return dict(resultado)

    def crear_carga(self, nombre_archivo, hash_archivo, fecha_vigencia,
                    alcance_empresa, creado_por, total_registros,
                    tipo_carga="ORIGINAL", id_carga_original=None):
        return self._ejecutar_una_fila('''
            INSERT INTO public."CargaMaestroSalarial" (
                "NombreArchivo", "HashArchivo", "FechaVigencia",
                "AlcanceEmpresa", "CreadoPor", "TotalRegistros",
                "TipoCarga", "IdCargaOriginal"
            ) VALUES (:nombre, :hash, :fecha, :alcance, :usuario, :total, :tipo, :original)
            RETURNING "IdCargaMaestroSalarial", "Estado"
        ''', dict(nombre=nombre_archivo, hash=hash_archivo,
                  fecha=fecha_vigencia, alcance=alcance_empresa,
                  usuario=creado_por, total=total_registros,
                  tipo=tipo_carga, original=id_carga_original))

    def guardar_detalle_carga(self, id_carga, detalle):
        campos = (
            "NumeroFilaExcel", "NumeroIdentificacionExcel", "NombreCompletoExcel",
            "EmpresaExcel", "SalarioOriginalExcel", "IdRegistroPersonal",
            "IdAsignacionCargoCliente", "IdVinculacionLaboral", "IdEmpresaContratante",
            "NombreCompletoAplicativo", "SalarioAnterior", "SalarioNuevo",
            "EstadoValidacion", "Observacion", "IdDetalleOriginal",
        )
        parametros = {campo: detalle.get(campo) for campo in campos}
        parametros["EstadoValidacion"] = detalle["EstadoValidacion"]
        parametros["id_carga"] = id_carga
        columnas = ', '.join(f'"{campo}"' for campo in campos)
        valores = ', '.join(f':{campo}' for campo in campos)
        return self._ejecutar_una_fila(f'''
            INSERT INTO public."CargaMaestroSalarialDetalle"
                ("IdCargaMaestroSalarial", {columnas})
            VALUES (:id_carga, {valores})
            RETURNING "IdCargaMaestroSalarialDetalle"
        ''', parametros)

    def bloquear_carga(self, id_carga):
        return self._ejecutar_una_fila('''
            SELECT * FROM public."CargaMaestroSalarial"
            WHERE "IdCargaMaestroSalarial" = :id
            FOR UPDATE
        ''', {"id": id_carga})

    def bloquear_trabajador(self, id_registro_personal):
        return self._ejecutar_una_fila('''
            SELECT "IdRegistroPersonal", "NumeroIdentificacion"
            FROM public."RegistroPersonal"
            WHERE "IdRegistroPersonal" = :id
            FOR UPDATE
        ''', {"id": id_registro_personal})

    def obtener_historial_vigente_bloqueado(self, id_registro_personal):
        filas = self.db.execute(text('''
            SELECT * FROM public."HistorialSalarioTrabajador"
            WHERE "IdRegistroPersonal" = :id AND "FechaHasta" IS NULL
              AND NOT "AnuladoPorRetiro"
            FOR UPDATE
        '''), {"id": id_registro_personal}).mappings().all()
        if len(filas) > 1:
            raise ValueError("Existe más de un historial salarial abierto.")
        return dict(filas[0]) if filas else None

    def cerrar_historial_salarial(self, id_historial, id_registro_personal, fecha_vigencia):
        return self._ejecutar_una_fila('''
            UPDATE public."HistorialSalarioTrabajador"
            SET "FechaHasta" = CAST(:fecha AS date) - 1
            WHERE "IdHistorialSalario" = :id
              AND "IdRegistroPersonal" = :persona
              AND "FechaHasta" IS NULL AND "FechaDesde" < :fecha
              AND NOT "AnuladoPorRetiro"
            RETURNING "IdHistorialSalario", "FechaHasta"
        ''', dict(id=id_historial, persona=id_registro_personal, fecha=fecha_vigencia))

    def cerrar_historial_por_retiro(
        self, id_registro_personal, id_vinculacion, fecha_retiro, *,
        id_retiro_nomina=None
    ):
        # El llamador mantiene bloqueado RegistroPersonal.
        historial = self.obtener_historial_vigente_bloqueado(id_registro_personal)
        filas = self.obtener_historial_salarial(id_registro_personal)
        if not filas:
            return None
        if fecha_retiro is None:
            raise ValueError("El retiro no tiene fecha efectiva.")

        # Solo Nomina puede regularizar vigencias posteriores a un retiro.
        # Contratacion/reintegros conservan las validaciones originales.
        if id_retiro_nomina is not None and any(
            h["FechaDesde"] > fecha_retiro
            or (h["FechaHasta"] is not None and h["FechaHasta"] > fecha_retiro)
            for h in filas
        ):
            return self._regularizar_vigencias_por_retiro_nomina(
                id_registro_personal, id_vinculacion, fecha_retiro, id_retiro_nomina
            )

        if historial is not None:
            ciclo_historial = historial["IdVinculacionLaboral"]
            if ciclo_historial != id_vinculacion:
                # Solo admitir un historial legacy sin ciclo cuando existe
                # un único ciclo inicial y su fecha acredita la pertenencia.
                compatible = False
                if ciclo_historial is None and id_vinculacion is not None:
                    ciclos = self.db.execute(text('''
                        SELECT "IdVinculacionLaboral", "NumeroCiclo", "FechaIngreso"
                        FROM public."VinculacionLaboral"
                        WHERE "IdRegistroPersonal" = :persona
                        FOR UPDATE
                    '''), {"persona": id_registro_personal}).mappings().all()
                    compatible = (
                        len(ciclos) == 1
                        and ciclos[0]["IdVinculacionLaboral"] == id_vinculacion
                        and ciclos[0]["NumeroCiclo"] == 1
                        and ciclos[0]["FechaIngreso"] is not None
                        and ciclos[0]["FechaIngreso"] <= historial["FechaDesde"]
                    )
                if not compatible:
                    raise ValueError(
                        "El historial salarial abierto no corresponde al ciclo del retiro."
                    )
            if fecha_retiro < historial["FechaDesde"]:
                raise ValueError(
                    "La fecha de retiro es anterior a la vigencia salarial o no existe."
                )

        # No recortar ni borrar vigencias cerradas automáticamente.
        if any(h["FechaHasta"] is not None and h["FechaHasta"] > fecha_retiro
               for h in filas):
            raise ValueError("Existen vigencias salariales cerradas posteriores al retiro.")
        if historial is None:
            return None

        return self._ejecutar_una_fila('''
            UPDATE public."HistorialSalarioTrabajador"
            SET "FechaHasta" = CAST(:fecha AS date)
            WHERE "IdHistorialSalario" = :id
              AND "IdRegistroPersonal" = :persona
              AND "IdVinculacionLaboral" IS NOT DISTINCT FROM :vinculacion
              AND "FechaHasta" IS NULL
              AND NOT "AnuladoPorRetiro"
              AND "FechaDesde" <= :fecha
            RETURNING "IdHistorialSalario", "FechaHasta"
        ''', dict(id=historial["IdHistorialSalario"],
                  persona=id_registro_personal,
                  vinculacion=historial["IdVinculacionLaboral"],
                  fecha=fecha_retiro))

    def _regularizar_vigencias_por_retiro_nomina(self, persona, ciclo, fecha, retiro):
        # El endpoint ya bloqueo RegistroPersonal, RetiroLaboral y el ciclo,
        # y los actualizo dentro de esta MISMA transaccion. No hay commit aqui.
        if ciclo is None:
            raise ValueError("El retiro no identifica el ciclo a regularizar.")
        parametros = dict(persona=persona, ciclo=ciclo, fecha=fecha, retiro=retiro)
        acreditado = self.db.execute(text('''
            SELECT vl."IdVinculacionLaboral", vl."Salario"
            FROM public."VinculacionLaboral" vl
            JOIN public."RetiroLaboral" rl
              ON rl."IdVinculacionLaboral" = vl."IdVinculacionLaboral"
             AND rl."IdRegistroPersonal" = vl."IdRegistroPersonal"
            WHERE rl."IdRetiroLaboral" = :retiro
              AND rl."IdRegistroPersonal" = :persona
              AND rl."EstadoCasoRRLL" = 'CERRADO'
              AND rl."FechaRetiro" = :fecha
              AND vl."IdVinculacionLaboral" = :ciclo
              AND vl."EstadoVinculacion" = 'RETIRADO'
              AND vl."FechaRetiro" = :fecha
              AND vl."FechaIngreso" <= :fecha
            FOR UPDATE OF vl, rl
        '''), parametros).mappings().one_or_none()
        if acreditado is None:
            raise ValueError("No se pudo acreditar el ciclo y la fecha efectiva del retiro.")

        filas = self.db.execute(text('''
            SELECT *
            FROM public."HistorialSalarioTrabajador"
            WHERE "IdRegistroPersonal" = :persona
              AND NOT "AnuladoPorRetiro"
            ORDER BY "FechaDesde", "IdHistorialSalario"
            FOR UPDATE
        '''), {"persona": persona}).mappings().all()
        posteriores = [h for h in filas if h["FechaDesde"] > fecha]
        aplicables = [
            h for h in filas if h["FechaDesde"] <= fecha
            and (h["FechaHasta"] is None or h["FechaHasta"] >= fecha)
        ]
        if len(aplicables) > 1 or any(
            h["IdVinculacionLaboral"] != ciclo for h in posteriores + aplicables
        ):
            raise ValueError(
                "Las vigencias involucradas no corresponden al ciclo del retiro. "
                "No se modifico el historial."
            )
        vigente = aplicables[0] if aplicables else None
        evidencia = None
        if vigente is None:
            # No fabricar un salario: si la primera vigencia del ciclo fue
            # importada despues del retiro, recuperar el salario anterior
            # unicamente del detalle exacto y validado de esa carga.
            if not posteriores or any(
                h["IdVinculacionLaboral"] == ciclo and h["FechaDesde"] <= fecha
                for h in filas
            ):
                raise ValueError(
                    "No existe una vigencia aplicable al retiro ni una carga "
                    "inicial que permita acreditar el salario anterior."
                )
            if acreditado["Salario"] != posteriores[-1]["SalarioBasico"]:
                raise ValueError(
                    "El salario del ciclo no coincide con su ultima vigencia. "
                    "No se puede reconstruir el salario anterior con seguridad."
                )
            evidencia = self._obtener_salario_anterior_carga_retiro(
                posteriores[0], persona, ciclo
            )
            if evidencia is None:
                raise ValueError(
                    "No se pudo acreditar el salario anterior a la carga. "
                    "Se requiere revisar el historial del ciclo."
                )

        # Mantener los IDs, fechas y valores originales: IncapacidadLiquidacion
        # tiene FK al historial. Solo cambia la marca de aplicabilidad y se
        # guarda la auditoria antes/despues dentro de la misma transaccion.
        for h in posteriores:
            self._anular_vigencia_posterior_retiro(h, parametros)

        if vigente is not None:
            if vigente["FechaHasta"] is None or vigente["FechaHasta"] > fecha:
                return self._auditar_y_cerrar_vigencia_retiro(
                    vigente, parametros
                )
            return {"IdHistorialSalario": vigente["IdHistorialSalario"], "FechaHasta": fecha}

        # Primera carga sin historial anterior, con o sin aumento real:
        # acreditar solo el dia del retiro con el salario ANTERIOR registrado
        # en el detalle de carga (no con el nuevo salario ni con una suposicion
        # sobre toda la antiguedad). No modificar ACC/VinculacionLaboral.
        return self._registrar_salario_anterior_retiro(evidencia, parametros)

    def _obtener_salario_anterior_carga_retiro(self, historial, persona, ciclo):
        if historial["FuenteSalario"] != "MAESTRO_SINERGY":
            return None
        filas = self.db.execute(text('''
            SELECT d."IdCargaMaestroSalarialDetalle",
                   d."SalarioAnterior", d."SalarioNuevo",
                   c."IdCargaMaestroSalarial"
            FROM public."CargaMaestroSalarialDetalle" d
            JOIN public."CargaMaestroSalarial" c
              ON c."IdCargaMaestroSalarial" = d."IdCargaMaestroSalarial"
            WHERE d."IdRegistroPersonal" = :persona
              AND d."IdVinculacionLaboral" = :ciclo
              AND d."EstadoValidacion" = 'VALIDADO'
              AND d."EstadoAplicacion" IN ('ACTUALIZADO', 'SIN_CAMBIOS')
              AND d."SalarioAnterior" > 0
              AND d."SalarioAnterior" <> 'NaN'::numeric
              AND d."SalarioAnterior" <= d."SalarioNuevo"
              AND d."SalarioNuevo" = :salario
              AND c."FechaVigencia" = :fecha_desde
              AND c."Estado" IN ('APLICADA', 'APLICADA_PARCIALMENTE')
              AND (
                  :motivo = 'Carga salarial ' || CAST(c."IdCargaMaestroSalarial" AS text)
                  OR :motivo = 'Correccion salarial ' || CAST(c."IdCargaMaestroSalarial" AS text)
              )
              AND (
                  d."EstadoAplicacion" <> 'SIN_CAMBIOS'
                  OR d."SalarioAnterior" = d."SalarioNuevo"
              )
        '''), dict(
            persona=persona, ciclo=ciclo,
            salario=historial["SalarioBasico"],
            fecha_desde=historial["FechaDesde"], motivo=historial["MotivoCambio"]
        )).mappings().all()
        return dict(filas[0]) if len(filas) == 1 else None

    def _anular_vigencia_posterior_retiro(self, historial, parametros):
        # No eliminar el registro ni modificar el salario o fechas originales.
        return self._ejecutar_una_fila('''
            WITH anterior AS (
                SELECT hs.*
                FROM public."HistorialSalarioTrabajador" hs
                WHERE hs."IdHistorialSalario" = :id
                  AND hs."IdRegistroPersonal" = :persona
                  AND hs."IdVinculacionLaboral" = :ciclo
                  AND hs."FechaDesde" > :fecha
                  AND NOT hs."AnuladoPorRetiro"
                FOR UPDATE
            ), anulado AS (
                UPDATE public."HistorialSalarioTrabajador" AS hs
                SET "AnuladoPorRetiro" = true
                FROM anterior a
                WHERE hs."IdHistorialSalario" = a."IdHistorialSalario"
                  AND NOT hs."AnuladoPorRetiro"
                RETURNING hs.*
            )
            INSERT INTO public."HistorialSalarioRetiroAuditoria" (
                "IdRetiroLaboral", "IdRegistroPersonal", "IdVinculacionLaboral",
                "IdHistorialSalario", "FechaRetiro", "Accion", "RegistroAnterior",
                "RegistroPosterior"
            )
            SELECT :retiro, :persona, :ciclo, a."IdHistorialSalario",
                   :fecha, 'ANULAR_POSTERIOR', to_jsonb(a), to_jsonb(n)
            FROM anterior a JOIN anulado n
              ON n."IdHistorialSalario" = a."IdHistorialSalario"
            RETURNING "IdHistorialSalario"
        ''', {**parametros, "id": historial["IdHistorialSalario"]})

    def _auditar_y_cerrar_vigencia_retiro(self, historial, parametros):
        return self._ejecutar_una_fila('''
            WITH anterior AS (
                SELECT hs.*
                FROM public."HistorialSalarioTrabajador" hs
                WHERE hs."IdHistorialSalario" = :id
                  AND hs."IdRegistroPersonal" = :persona
                  AND hs."IdVinculacionLaboral" = :ciclo
                  AND NOT hs."AnuladoPorRetiro"
                  AND hs."FechaDesde" <= :fecha
                  AND (hs."FechaHasta" IS NULL OR hs."FechaHasta" > :fecha)
                FOR UPDATE
            ), cambiado AS (
                UPDATE public."HistorialSalarioTrabajador" AS hs
                SET "FechaHasta" = CAST(:fecha AS date)
                FROM anterior a
                WHERE hs."IdHistorialSalario" = a."IdHistorialSalario"
                RETURNING hs.*
            )
            INSERT INTO public."HistorialSalarioRetiroAuditoria" (
                "IdRetiroLaboral", "IdRegistroPersonal", "IdVinculacionLaboral",
                "IdHistorialSalario", "FechaRetiro", "Accion", "RegistroAnterior",
                "RegistroPosterior"
            )
            SELECT :retiro, :persona, :ciclo, c."IdHistorialSalario",
                   :fecha, 'CERRAR_VIGENCIA', to_jsonb(a), to_jsonb(c)
            FROM anterior a JOIN cambiado c
              ON c."IdHistorialSalario" = a."IdHistorialSalario"
            RETURNING "IdHistorialSalario", "FechaRetiro" AS "FechaHasta"
        ''', {**parametros, "id": historial["IdHistorialSalario"]})

    def _registrar_salario_anterior_retiro(self, evidencia, parametros):
        return self._ejecutar_una_fila('''
            WITH nuevo AS (
                INSERT INTO public."HistorialSalarioTrabajador" (
                    "IdRegistroPersonal", "IdVinculacionLaboral", "SalarioBasico",
                    "FechaDesde", "FechaHasta", "FuenteSalario", "MotivoCambio", "CreadoPor"
                ) VALUES (
                    :persona, :ciclo, :salario, :fecha, :fecha,
                    'REGULARIZACION_RETIRO', :motivo, 'nomina'
                )
                RETURNING *
            )
            INSERT INTO public."HistorialSalarioRetiroAuditoria" (
                "IdRetiroLaboral", "IdRegistroPersonal", "IdVinculacionLaboral",
                "IdHistorialSalario", "FechaRetiro", "Accion",
                "RegistroPosterior", "IdCargaMaestroSalarialDetalle"
            )
            SELECT :retiro, :persona, :ciclo, n."IdHistorialSalario",
                   :fecha, 'RECUPERAR_SALARIO_ANTERIOR', to_jsonb(n), :detalle
            FROM nuevo n
            RETURNING "IdHistorialSalario", "FechaRetiro" AS "FechaHasta"
        ''', {
            **parametros, "salario": evidencia["SalarioAnterior"],
            "detalle": evidencia["IdCargaMaestroSalarialDetalle"],
            "motivo": f'Salario anterior de carga {evidencia["IdCargaMaestroSalarial"]} al retiro'
        })

    def registrar_historial_reintegro(self, persona, ciclo, salario, fecha, usuario):
        # RegistroPersonal bloqueado por Contratación; el ciclo nuevo ya
        # fue activado dentro de la misma transacción.
        ciclos = self.db.execute(text('''
            SELECT "IdVinculacionLaboral", "NumeroCiclo", "EstadoVinculacion",
                   "FechaIngreso", "FechaRetiro"
            FROM public."VinculacionLaboral"
            WHERE "IdRegistroPersonal" = :persona
            ORDER BY "NumeroCiclo" DESC
            FOR UPDATE
        '''), {"persona": persona}).mappings().all()
        anteriores = [v for v in ciclos if v["IdVinculacionLaboral"] != ciclo]
        if (not anteriores or ciclos[0]["IdVinculacionLaboral"] != ciclo
                or anteriores[0]["NumeroCiclo"] != ciclos[0]["NumeroCiclo"] - 1
                or any(v["EstadoVinculacion"] != "RETIRADO" for v in anteriores)):
            raise ValueError("Los ciclos anteriores del reintegro requieren revisión.")
        previo = anteriores[0]
        retiro = previo["FechaRetiro"]
        if retiro is None or fecha <= retiro:
            raise ValueError("La fecha de reintegro debe ser posterior al retiro anterior.")
        filas = self.obtener_historial_salarial(persona)
        if any(h["IdVinculacionLaboral"] == ciclo for h in filas):
            raise ValueError("El nuevo ciclo ya tiene historial salarial; requiere revisión.")
        abierto = self.obtener_historial_vigente_bloqueado(persona)
        if abierto is not None:
            if abierto["IdVinculacionLaboral"] != previo["IdVinculacionLaboral"]:
                # Un historial sin ciclo solo se acredita contra el único
                # ciclo anterior, con fecha de ingreso conocida.
                if not (abierto["IdVinculacionLaboral"] is None
                        and len(anteriores) == 1
                        and previo["NumeroCiclo"] == 1
                        and previo["FechaIngreso"] is not None
                        and previo["FechaIngreso"] <= abierto["FechaDesde"] <= retiro):
                    raise ValueError("Historial abierto anterior al reintegro no acreditado.")
                self.cerrar_historial_por_retiro(persona, None, retiro)
            else:
                self.cerrar_historial_por_retiro(persona, previo["IdVinculacionLaboral"], retiro)
        elif any(h["FechaHasta"] is not None and h["FechaHasta"] > retiro for h in filas):
            raise ValueError("Existen vigencias cerradas posteriores al retiro anterior.")
        return self.registrar_historial_salarial(
            persona, ciclo, salario, fecha, "CONTRATACION",
            "Salario inicial de reintegro", usuario
        )

    def registrar_historial_salarial(self, id_registro_personal, id_vinculacion,
                                     salario, fecha_desde, fuente, motivo, usuario):
        return self._ejecutar_una_fila('''
            INSERT INTO public."HistorialSalarioTrabajador" (
                "IdRegistroPersonal", "IdVinculacionLaboral", "SalarioBasico",
                "FechaDesde", "FuenteSalario", "MotivoCambio", "CreadoPor"
            ) VALUES (:persona, :vinculacion, :salario, :fecha, :fuente, :motivo, :usuario)
            RETURNING "IdHistorialSalario", "SalarioBasico", "FechaDesde"
        ''', dict(persona=id_registro_personal, vinculacion=id_vinculacion,
                  salario=salario, fecha=fecha_desde, fuente=fuente,
                  motivo=motivo, usuario=usuario))

    def actualizar_salario_asignacion(self, id_asignacion, id_registro_personal,
                                     salario_anterior, salario_nuevo, usuario):
        return self._ejecutar_una_fila('''
            UPDATE public."AsignacionCargoCliente"
            SET "Salario" = :nuevo, "FechaActualizacion" = NOW(), "UsuarioActualizacion" = :usuario
            WHERE "IdAsignacionCargoCliente" = :id
              AND "IdRegistroPersonal" = :persona
              AND "Salario" IS NOT DISTINCT FROM :anterior
            RETURNING "IdAsignacionCargoCliente", "Salario"
        ''', dict(id=id_asignacion, persona=id_registro_personal,
                  anterior=salario_anterior, nuevo=salario_nuevo, usuario=usuario))

    def actualizar_salario_vinculacion(self, id_vinculacion, id_registro_personal,
                                      id_empresa, salario_anterior, salario_nuevo, usuario):
        return self._ejecutar_una_fila('''
            UPDATE public."VinculacionLaboral"
            SET "Salario" = :nuevo, "FechaActualizacion" = NOW(), "UsuarioActualizacion" = :usuario
            WHERE "IdVinculacionLaboral" = :id
              AND "IdRegistroPersonal" = :persona
              AND "EstadoVinculacion" = 'ACTIVO'
              AND "Salario" IS NOT DISTINCT FROM :anterior
            RETURNING "IdVinculacionLaboral", "Salario"
        ''', dict(id=id_vinculacion, persona=id_registro_personal,
                  anterior=salario_anterior, nuevo=salario_nuevo, usuario=usuario))

    def listar_cargas(self, limite=50, desplazamiento=0):
        if not 1 <= limite <= 200 or desplazamiento < 0:
            raise ValueError("Paginación inválida.")
        filas = self.db.execute(text('''
            SELECT * FROM public."CargaMaestroSalarial"
            ORDER BY "FechaCreacion" DESC, "IdCargaMaestroSalarial" DESC
            LIMIT :limite OFFSET :desplazamiento
        '''), dict(limite=limite, desplazamiento=desplazamiento)).mappings().all()
        return [dict(fila) for fila in filas]

    def bloquear_fuentes_salariales(self):
        # Evita cambios concurrentes incluso desde otros módulos durante la carga.
        self.db.execute(text('''LOCK TABLE public."RegistroPersonal",
            public."AsignacionCargoCliente", public."VinculacionLaboral",
            public."HistorialSalarioTrabajador", public."CargaMaestroSalarial"
            IN SHARE ROW EXCLUSIVE MODE'''))

    def obtener_poblacion_minima(self):
        filas = self.db.execute(text('''SELECT rp."IdRegistroPersonal"
            FROM public."RegistroPersonal" rp
            WHERE rp."IdEstadoProceso" = 25 OR EXISTS (
                SELECT 1 FROM public."VinculacionLaboral" vl
                WHERE vl."IdRegistroPersonal" = rp."IdRegistroPersonal"
                AND vl."EstadoVinculacion" = 'ACTIVO')''')).scalars().all()
        return set(filas)

    def existe_carga_aplicada(self, hash_archivo, fecha):
        return self.db.execute(text('''SELECT EXISTS (SELECT 1
            FROM public."CargaMaestroSalarial" WHERE "HashArchivo" = :hash
            AND "FechaVigencia" = :fecha AND "Estado" IN ('APLICADA', 'APLICADA_PARCIALMENTE'))'''),
            dict(hash=hash_archivo, fecha=fecha)).scalar_one()

    def finalizar_detalle(self, id_detalle, estado):
        return self._ejecutar_una_fila('''UPDATE public."CargaMaestroSalarialDetalle"
            SET "EstadoAplicacion" = :estado, "FechaAplicacion" = NOW()
            WHERE "IdCargaMaestroSalarialDetalle" = :id AND "EstadoValidacion" = 'VALIDADO'
              AND "EstadoAplicacion" = 'PENDIENTE'
              AND "IdDetalleResolucion" IS NULL
            RETURNING "IdCargaMaestroSalarialDetalle"''', dict(id=id_detalle, estado=estado))

    def finalizar_carga(self, id_carga, total, actualizados, usuario):
        return self._ejecutar_una_fila('''UPDATE public."CargaMaestroSalarial"
            SET "Estado" = 'APLICADA', "TotalCoincidentes" = :total,
                "TotalActualizados" = :actualizados, "TotalSinCambios" = :sin_cambios,
                "FechaAplicacion" = NOW(), "AplicadoPor" = :usuario
            WHERE "IdCargaMaestroSalarial" = :id AND "Estado" = 'CARGADA'
            RETURNING *''', dict(id=id_carga, total=total, actualizados=actualizados,
                                  sin_cambios=total-actualizados, usuario=usuario))


    # GS-07.2: operaciones para cargas parciales y correcciones.
    def obtener_pendientes_carga(self, id_carga):
        filas = self.db.execute(text('''
            SELECT d.*
            FROM public."CargaMaestroSalarialDetalle" d
            WHERE d."IdCargaMaestroSalarial" = :id
              AND d."EstadoAplicacion" NOT IN ('ACTUALIZADO', 'SIN_CAMBIOS')
              AND NOT EXISTS (
                  SELECT 1 FROM public."CargaMaestroSalarialDetalle" c
                  JOIN public."CargaMaestroSalarial" cc
                    ON cc."IdCargaMaestroSalarial" = c."IdCargaMaestroSalarial"
                  JOIN public."CargaMaestroSalarial" co
                    ON co."IdCargaMaestroSalarial" = d."IdCargaMaestroSalarial"
                  WHERE (c."IdDetalleOriginal" = d."IdCargaMaestroSalarialDetalle"
                         OR c."IdCargaMaestroSalarialDetalle" = d."IdDetalleResolucion")
                    AND cc."IdCargaOriginal" = co."IdCargaMaestroSalarial"
                    AND cc."TipoCarga" = 'CORRECCION'
                    AND cc."FechaVigencia" = co."FechaVigencia"
                    AND cc."Estado" IN ('APLICADA', 'APLICADA_PARCIALMENTE')
                    AND c."EstadoAplicacion" IN ('ACTUALIZADO', 'SIN_CAMBIOS')
              )
            ORDER BY d."NumeroFilaExcel" NULLS LAST,
                     d."IdCargaMaestroSalarialDetalle"
        '''), {"id": id_carga}).mappings().all()
        return [dict(fila) for fila in filas]

    def existe_trabajador_aplicado(self, id_registro_personal, fecha_vigencia):
        # Invocar bajo el bloqueo transaccional de fuentes salariales.
        return self.db.execute(text('''
            SELECT EXISTS (
                SELECT 1 FROM public."CargaMaestroSalarialDetalle" d
                JOIN public."CargaMaestroSalarial" c
                  ON c."IdCargaMaestroSalarial" = d."IdCargaMaestroSalarial"
                WHERE d."IdRegistroPersonal" = :persona
                  AND c."FechaVigencia" = :fecha
                  AND d."EstadoAplicacion" IN ('ACTUALIZADO', 'SIN_CAMBIOS')
            )
        '''), dict(persona=id_registro_personal, fecha=fecha_vigencia)).scalar_one()

    def bloquear_detalle_original(self, id_carga_original, id_detalle_original):
        return self._ejecutar_una_fila('''
            SELECT d.* FROM public."CargaMaestroSalarialDetalle" d
            JOIN public."CargaMaestroSalarial" c
              ON c."IdCargaMaestroSalarial" = d."IdCargaMaestroSalarial"
            WHERE c."IdCargaMaestroSalarial" = :carga
              AND c."TipoCarga" = 'ORIGINAL'
              AND d."IdCargaMaestroSalarialDetalle" = :detalle
              AND d."EstadoAplicacion" NOT IN ('ACTUALIZADO', 'SIN_CAMBIOS')
              AND NOT EXISTS (
                  SELECT 1 FROM public."CargaMaestroSalarialDetalle" x
                  JOIN public."CargaMaestroSalarial" cc
                    ON cc."IdCargaMaestroSalarial" = x."IdCargaMaestroSalarial"
                  JOIN public."CargaMaestroSalarial" co
                    ON co."IdCargaMaestroSalarial" = d."IdCargaMaestroSalarial"
                  WHERE (x."IdDetalleOriginal" = d."IdCargaMaestroSalarialDetalle"
                         OR x."IdCargaMaestroSalarialDetalle" = d."IdDetalleResolucion")
                    AND cc."IdCargaOriginal" = co."IdCargaMaestroSalarial"
                    AND cc."TipoCarga" = 'CORRECCION'
                    AND cc."FechaVigencia" = co."FechaVigencia"
                    AND cc."Estado" IN ('APLICADA', 'APLICADA_PARCIALMENTE')
                    AND x."EstadoAplicacion" IN ('ACTUALIZADO', 'SIN_CAMBIOS')
              )
            FOR UPDATE OF d
        ''', dict(carga=id_carga_original, detalle=id_detalle_original))

    def finalizar_carga_parcial(self, id_carga, resumen, usuario):
        campos = ("TotalCoincidentes", "TotalNoEncontrados", "TotalFaltantesMaestro",
                  "TotalDuplicados", "TotalConErrores", "TotalActualizados",
                  "TotalSinCambios", "TotalPendientes")
        parametros = {campo: resumen[campo] for campo in campos}
        procesados = parametros["TotalActualizados"] + parametros["TotalSinCambios"]
        pendientes = parametros["TotalPendientes"]
        estado = ("CON_INCONSISTENCIAS" if not procesados else
                  "APLICADA_PARCIALMENTE" if pendientes else "APLICADA")
        parametros.update(id=id_carga, estado=estado, usuario=usuario,
                          aplicada=bool(procesados))
        asignaciones = ', '.join(f'"{campo}" = :{campo}' for campo in campos)
        return self._ejecutar_una_fila(f'''
            UPDATE public."CargaMaestroSalarial"
            SET {asignaciones}, "Estado" = :estado,
                "FechaAplicacion" = CASE WHEN :aplicada THEN NOW() ELSE NULL END,
                "AplicadoPor" = CASE WHEN :aplicada THEN :usuario ELSE NULL END
            WHERE "IdCargaMaestroSalarial" = :id AND "Estado" = 'CARGADA'
            RETURNING *
        ''', parametros)

    def consolidar_carga_original(self, id_carga_original, usuario):
        # El servicio debe bloquear primero la cabecera original y validar
        # pertenencia, vigencia y unicidad de cada trabajador corregido.
        return self._ejecutar_una_fila('''
            WITH solucionados AS (
                SELECT COUNT(DISTINCT d."IdCargaMaestroSalarialDetalle")::integer AS total
                FROM public."CargaMaestroSalarialDetalle" d
                JOIN public."CargaMaestroSalarialDetalle" x
                  ON (x."IdDetalleOriginal" = d."IdCargaMaestroSalarialDetalle"
                      OR x."IdCargaMaestroSalarialDetalle" = d."IdDetalleResolucion")
                JOIN public."CargaMaestroSalarial" cc
                  ON cc."IdCargaMaestroSalarial" = x."IdCargaMaestroSalarial"
                JOIN public."CargaMaestroSalarial" co
                  ON co."IdCargaMaestroSalarial" = d."IdCargaMaestroSalarial"
                WHERE d."IdCargaMaestroSalarial" = :id
                  AND d."EstadoAplicacion" NOT IN ('ACTUALIZADO', 'SIN_CAMBIOS')
                  AND cc."IdCargaOriginal" = :id
                  AND cc."FechaVigencia" = co."FechaVigencia"
                  AND cc."TipoCarga" = 'CORRECCION'
                  AND cc."Estado" IN ('APLICADA', 'APLICADA_PARCIALMENTE')
                  AND x."EstadoAplicacion" IN ('ACTUALIZADO', 'SIN_CAMBIOS')
            )
            UPDATE public."CargaMaestroSalarial" c
            SET "TotalSolucionados" = s.total,
                "TotalPendientes" = c."TotalRegistros" + c."TotalFaltantesMaestro"
                    - c."TotalActualizados" - c."TotalSinCambios" - s.total,
                "Estado" = CASE WHEN c."TotalRegistros" + c."TotalFaltantesMaestro"
                    = c."TotalActualizados" + c."TotalSinCambios" + s.total
                    THEN 'APLICADA' ELSE 'APLICADA_PARCIALMENTE' END,
                "FechaAplicacion" = COALESCE(c."FechaAplicacion", NOW()),
                "AplicadoPor" = COALESCE(c."AplicadoPor", :usuario)
            FROM solucionados s
            WHERE c."IdCargaMaestroSalarial" = :id AND c."TipoCarga" = 'ORIGINAL'
              AND c."Estado" IN ('CON_INCONSISTENCIAS', 'APLICADA_PARCIALMENTE')
              AND c."TotalActualizados" + c."TotalSinCambios" + s.total > 0
            RETURNING c.*
        ''', dict(id=id_carga_original, usuario=usuario))

    def obtener_aplicaciones_trabajador(self, id_registro_personal, fecha_vigencia):
        # Permite distinguir una recarga idéntica de un salario en conflicto.
        filas = self.db.execute(text('''
            SELECT d."IdCargaMaestroSalarialDetalle", d."IdRegistroPersonal",
                   d."SalarioNuevo", d."EstadoAplicacion",
                   c."IdCargaMaestroSalarial", c."IdCargaOriginal", c."FechaVigencia"
            FROM public."CargaMaestroSalarialDetalle" d
            JOIN public."CargaMaestroSalarial" c
              ON c."IdCargaMaestroSalarial" = d."IdCargaMaestroSalarial"
            WHERE d."IdRegistroPersonal" = :persona
              AND c."FechaVigencia" = :fecha
              AND d."EstadoAplicacion" IN ('ACTUALIZADO', 'SIN_CAMBIOS')
              AND c."Estado" IN ('APLICADA', 'APLICADA_PARCIALMENTE')
            ORDER BY d."IdCargaMaestroSalarialDetalle"
        '''), dict(persona=id_registro_personal, fecha=fecha_vigencia)).mappings().all()
        return [dict(fila) for fila in filas]

    def buscar_cargas_originales_por_hash(self, hash_archivo, fecha_vigencia):
        # Incluye originales sin registros aplicados; no confunde correcciones.
        filas = self.db.execute(text('''
            SELECT * FROM public."CargaMaestroSalarial"
            WHERE "HashArchivo" = :hash AND "FechaVigencia" = :fecha
              AND "TipoCarga" = 'ORIGINAL'
              AND "Estado" IN ('CON_INCONSISTENCIAS', 'APLICADA', 'APLICADA_PARCIALMENTE')
            ORDER BY "IdCargaMaestroSalarial"
        '''), dict(hash=hash_archivo, fecha=fecha_vigencia)).mappings().all()
        return [dict(fila) for fila in filas]

    def vincular_resolucion(self, id_carga_original, id_detalle_original,
                            id_detalle_resolucion):
        # Llamar dentro de la misma transaccion, con cabecera original y
        # fuentes bloqueadas, despues de finalizar la carga de correccion.
        # El servicio debe validar la referencia explicita aportada por Nomina.
        return self._ejecutar_una_fila('''
            UPDATE public."CargaMaestroSalarialDetalle" d
            SET "IdDetalleResolucion" = x."IdCargaMaestroSalarialDetalle"
            FROM public."CargaMaestroSalarialDetalle" x,
                 public."CargaMaestroSalarial" co,
                 public."CargaMaestroSalarial" cc
            WHERE d."IdCargaMaestroSalarialDetalle" = :detalle
              AND d."IdCargaMaestroSalarial" = :original
              AND co."IdCargaMaestroSalarial" = :original
              AND co."TipoCarga" = 'ORIGINAL'
              AND co."Estado" IN ('CON_INCONSISTENCIAS', 'APLICADA_PARCIALMENTE')
              AND d."EstadoAplicacion" = 'PENDIENTE'
              AND d."IdDetalleResolucion" IS NULL
              AND x."IdCargaMaestroSalarialDetalle" = :resolucion
              AND x."EstadoAplicacion" IN ('ACTUALIZADO', 'SIN_CAMBIOS')
              AND x."EstadoValidacion" = 'VALIDADO'
              AND cc."IdCargaMaestroSalarial" = x."IdCargaMaestroSalarial"
              AND cc."TipoCarga" = 'CORRECCION'
              AND cc."IdCargaOriginal" = :original
              AND cc."FechaVigencia" = co."FechaVigencia"
              AND cc."Estado" IN ('APLICADA', 'APLICADA_PARCIALMENTE')
              AND (d."IdRegistroPersonal" = x."IdRegistroPersonal"
                   OR (d."IdRegistroPersonal" IS NULL
                       AND x."IdDetalleOriginal" = d."IdCargaMaestroSalarialDetalle"))
              AND NOT EXISTS (
                  SELECT 1 FROM public."CargaMaestroSalarialDetalle" z
                  WHERE z."IdDetalleOriginal" = d."IdCargaMaestroSalarialDetalle"
                    AND z."EstadoAplicacion" IN ('ACTUALIZADO', 'SIN_CAMBIOS')
                    AND z."IdCargaMaestroSalarialDetalle" <> :resolucion
              )
            RETURNING d.*
        ''', dict(original=id_carga_original, detalle=id_detalle_original,
                  resolucion=id_detalle_resolucion))
