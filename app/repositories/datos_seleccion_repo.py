from datetime import datetime, timezone, timedelta

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session
from domain.models.datos_seleccion import DatosSeleccion


class DatosSeleccionRepository:
    def _ciclo(self, db: Session, id_registro_personal: int, guardar=False):
        params = {'id': id_registro_personal}
        persona = db.execute(text('''
            SELECT "IdRegistroPersonal", "FechaIngresoHistorica"
            FROM public."RegistroPersonal" WHERE "IdRegistroPersonal" = :id
        ''' + (' FOR UPDATE' if guardar else '')), params).mappings().first()
        if persona is None:
            raise HTTPException(404, 'Aspirante no encontrado.')
        ciclos = db.execute(text('''
            SELECT "IdVinculacionLaboral", "EstadoVinculacion"
            FROM public."VinculacionLaboral" WHERE "IdRegistroPersonal" = :id
            ORDER BY "NumeroCiclo" DESC, "IdVinculacionLaboral" DESC
        ''' + (' FOR UPDATE' if guardar else '')), params).mappings().all()
        abiertos = [c for c in ciclos if c['EstadoVinculacion'] in ('EN_PROCESO', 'ACTIVO')]
        if len(abiertos) > 1:
            raise HTTPException(409, 'Existe más de una vinculación abierta. Revise el proceso.')
        if abiertos:
            if guardar and abiertos[0]['EstadoVinculacion'] != 'EN_PROCESO':
                raise HTTPException(409, 'La vinculación no está en proceso de selección.')
            return abiertos[0]['IdVinculacionLaboral'], True
        if ciclos:
            if guardar:
                raise HTTPException(409, 'Inicie el ciclo laboral correspondiente antes de guardar.')
            return ciclos[0]['IdVinculacionLaboral'], True
        historico = persona['FechaIngresoHistorica'] is not None or db.execute(text('''
            SELECT EXISTS (SELECT 1 FROM public."ContratacionBasica" WHERE "IdRegistroPersonal" = :id)
                OR EXISTS (SELECT 1 FROM public."RetiroLaboral" WHERE "IdRegistroPersonal" = :id)
        '''), params).scalar()
        if historico and guardar:
            raise HTTPException(409, 'El aspirante tiene histórico laboral. Inicie el reintegro correspondiente.')
        return None, not historico

    def _buscar(self, db, id_registro_personal, ciclo, guardar=False):
        consulta = db.query(DatosSeleccion).filter(
            DatosSeleccion.IdRegistroPersonal == id_registro_personal,
            DatosSeleccion.IdVinculacionLaboral == ciclo,
        )
        filas = (consulta.with_for_update() if guardar else consulta).limit(2).all()
        if len(filas) > 1:
            raise HTTPException(409, 'Hay datos de selección duplicados para este proceso. Solicite revisión.')
        return filas[0] if filas else None

    def _adoptar_borrador_primer_ciclo(self, db: Session, id_persona: int, ciclo: int) -> DatosSeleccion | None:
        """Recupera un único borrador inicial sin tocar ciclos anteriores.

        Debe ejecutarse con RegistroPersonal y sus ciclos ya bloqueados
        por _ciclo(guardar=True), y dentro de la transacción del upsert.
        """
        params = {'id': id_persona, 'ciclo': ciclo}
        permitido = db.execute(text('''
            SELECT 1
            FROM public."VinculacionLaboral" v
            WHERE v."IdRegistroPersonal" = :id
              AND v."IdVinculacionLaboral" = :ciclo
              AND v."NumeroCiclo" = 1
              AND v."TipoVinculacion" = 'NUEVO'
              AND v."EstadoVinculacion" = 'EN_PROCESO'
              AND NOT EXISTS (
                  SELECT 1 FROM public."VinculacionLaboral" x
                  WHERE x."IdRegistroPersonal" = :id
                    AND x."IdVinculacionLaboral" <> :ciclo
              )
              AND NOT EXISTS (
                  SELECT 1 FROM public."RegistroPersonal"
                  WHERE "IdRegistroPersonal" = :id AND "FechaIngresoHistorica" IS NOT NULL
              )
              AND NOT EXISTS (
                  SELECT 1 FROM public."ContratacionBasica" WHERE "IdRegistroPersonal" = :id
              )
              AND NOT EXISTS (
                  SELECT 1 FROM public."RetiroLaboral" WHERE "IdRegistroPersonal" = :id
              )
        '''), params).first()
        if not permitido:
            return None

        # No vincular por fecha ni elegir arbitrariamente entre dos filas.
        filas = db.execute(text('''
            SELECT "IdDatosSeleccion", "IdVinculacionLaboral"
            FROM public."DatosSeleccion"
            WHERE "IdRegistroPersonal" = :id
            ORDER BY "IdDatosSeleccion" FOR UPDATE
        '''), params).mappings().all()
        neutros = [fila for fila in filas if fila['IdVinculacionLaboral'] is None]
        if not filas:
            return None
        if len(filas) != 1 or len(neutros) != 1:
            raise HTTPException(409, 'Datos de selección ambiguos; requiere revisión antes de asociar el ciclo.')

        borrador = self._buscar(db, id_persona, None, guardar=True)
        if borrador is None or borrador.IdDatosSeleccion != neutros[0]['IdDatosSeleccion']:
            raise HTTPException(409, 'Los datos de selección cambiaron. Abra nuevamente el aspirante.')

        # Conservar los contextos previamente guardados; no sobrescribir
        # un contexto que ya esté diligenciado en la vinculación.
        db.execute(text('''
            UPDATE public."VinculacionLaboral" v
            SET "ContextoAcademicoSeleccion" = COALESCE(
                    NULLIF(BTRIM(v."ContextoAcademicoSeleccion"), ''), ds."ContextoAcademicoSeleccion"),
                "ContextoLaboralSeleccion" = COALESCE(
                    NULLIF(BTRIM(v."ContextoLaboralSeleccion"), ''), ds."ContextoLaboralSeleccion")
            FROM public."DatosSeleccion" ds
            WHERE v."IdRegistroPersonal" = :id
              AND v."IdVinculacionLaboral" = :ciclo
              AND ds."IdRegistroPersonal" = :id
              AND ds."IdDatosSeleccion" = :dato
              AND ds."IdVinculacionLaboral" IS NULL
        '''), {**params, 'dato': borrador.IdDatosSeleccion})
        borrador.IdVinculacionLaboral = ciclo
        return borrador

    def get_by_registro_personal(self, db: Session, id_registro_personal: int) -> DatosSeleccion | None:
        ciclo, permitido = self._ciclo(db, id_registro_personal)
        return self._buscar(db, id_registro_personal, ciclo) if permitido else None

    def upsert(self, db: Session, payload: dict) -> DatosSeleccion:
        try:
            id_persona = payload['IdRegistroPersonal']
            ciclo, _ = self._ciclo(db, id_persona, guardar=True)
            solicitado = payload.get('IdVinculacionLaboral')
            if solicitado is not None and solicitado != ciclo:
                raise HTTPException(409, 'El ciclo laboral cambió. Abra nuevamente el aspirante.')
            existente = self._buscar(db, id_persona, ciclo, guardar=True)
            respuesta = payload.get('HaTrabajadoAntesEnLaEmpresa')
            antecedentes = (payload.get('AntecedentesMedicos') or '').strip()
            tipo = str(payload.get('TipoCargo', '')).strip()
            if not isinstance(respuesta, bool) or not antecedentes or tipo not in {'5', '6'}:
                raise HTTPException(422, 'Complete tipo de cargo, antecedentes médicos y respuesta SÍ/NO.')
            valores = dict(TipoCargo=tipo, HaTrabajadoAntesEnLaEmpresa=respuesta,
                           Arl=payload.get('Arl'), AntecedentesMedicos=antecedentes,
                           Medicamentos=payload.get('Medicamentos'),
                           UsuarioActualizacion=payload['UsuarioActualizacion'])
            if existente is None and ciclo is not None:
                existente = self._adoptar_borrador_primer_ciclo(db, id_persona, ciclo)
            if existente is None:
                existente = DatosSeleccion(IdRegistroPersonal=id_persona, IdVinculacionLaboral=ciclo,
                    FechaProceso=datetime.now(timezone(timedelta(hours=-5))).date(), **valores)
            else:
                for campo, valor in valores.items():
                    setattr(existente, campo, valor)
            db.add(existente)
            db.commit()
            db.refresh(existente)
            return existente
        except Exception:
            db.rollback()
            raise
