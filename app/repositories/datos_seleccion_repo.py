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
