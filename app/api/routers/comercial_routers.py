
# app/api/routers/comercial_routers.py

import logging
import os
import secrets
import smtplib
from contextlib import contextmanager
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import make_msgid
from html import escape
from pathlib import Path
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy import func, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from infrastructure.db.deps import get_db
from infrastructure.security.auth_dependencies import get_current_user

from infrastructure.security.comercial_guard import (
    obtener_permisos_comercial,
    require_comercial_acceso,
    require_comercial_consulta,
)

from domain.models.comercial_models import (
    ComercialOrigenLead,
    ComercialLineaNegocio,
    ComercialEstadoLead,
    ComercialLead,
    ComercialLeadHistorial,
    ComercialLeadSeguimiento,
    ComercialLeadCotizacion,
    ComercialCotizacionEnvio,
    ComercialLeadAdjunto,
    ComercialCotizacionAdjunto,
)

from domain.schemas.comercial_schema import (
    ComercialOrigenLeadResponse,
    ComercialLineaNegocioResponse,
    ComercialEstadoLeadResponse,
    ComercialLeadCreate,
    ComercialLeadCreacionResponse,
    ComercialLeadUpdate,
    ComercialLeadGestionResponse,
    ComercialLeadEstadoUpdate,
    ComercialLeadSeguimientoCreate,
    ComercialLeadSeguimientoResponse,
    ComercialLeadCotizacionCreate,
    ComercialLeadCotizacionUpdate,
    ComercialLeadCotizacionResponse,
    ComercialLeadHistorialResponse,
    ComercialLeadAdjuntoResponse,
    ComercialCotizacionAdjuntoResponse,
    ComercialAdjuntoEliminar,
    ComercialCotizacionEnviar,
    ComercialCotizacionEnvioResponse,
)

from domain.models.usuario import Usuario


router = APIRouter(
    prefix="/comercial",
    tags=["Comercial"],
)


# ==========================================================
# 01. CAPACIDADES DEL USUARIO AUTENTICADO
# ==========================================================

@router.get("/permisos", response_model=dict[str, bool])
def consultar_permisos_comercial(
    db: Session = Depends(get_db),
    current=Depends(get_current_user),
):
    return obtener_permisos_comercial(current, db)


# ==========================================================
# 02. CATALOGO DE ORIGENES DE LEADS
# ==========================================================

@router.get(
    "/catalogos/origenes",
    response_model=list[ComercialOrigenLeadResponse],
)
def listar_origenes_lead(
    db: Session = Depends(get_db),
    current=Depends(require_comercial_acceso),
):
    return (
        db.query(ComercialOrigenLead)
        .filter(ComercialOrigenLead.Activo.is_(True))
        .order_by(
            ComercialOrigenLead.Orden.asc(),
            ComercialOrigenLead.IdOrigenLead.asc(),
        )
        .all()
    )


# ==========================================================
# 03. CATALOGO DE LINEAS DE NEGOCIO
# ==========================================================

@router.get(
    "/catalogos/lineas-negocio",
    response_model=list[ComercialLineaNegocioResponse],
)
def listar_lineas_negocio(
    db: Session = Depends(get_db),
    current=Depends(require_comercial_acceso),
):
    return (
        db.query(ComercialLineaNegocio)
        .filter(ComercialLineaNegocio.Activo.is_(True))
        .order_by(
            ComercialLineaNegocio.Orden.asc(),
            ComercialLineaNegocio.IdLineaNegocio.asc(),
        )
        .all()
    )


# ==========================================================
# 04. CATALOGO DE ESTADOS COMERCIALES
# ==========================================================

@router.get(
    "/catalogos/estados",
    response_model=list[ComercialEstadoLeadResponse],
)
def listar_estados_lead(
    db: Session = Depends(get_db),
    current=Depends(require_comercial_consulta),
):
    return (
        db.query(ComercialEstadoLead)
        .filter(ComercialEstadoLead.Activo.is_(True))
        .order_by(
            ComercialEstadoLead.Orden.asc(),
            ComercialEstadoLead.IdEstadoLead.asc(),
        )
        .all()
    )


# ==========================================================
# 05. FUNCIONES INTERNAS DE SEGURIDAD, AUDITORIA Y CONSULTA
# ==========================================================

def _require_crear_lead(
    db: Session = Depends(get_db),
    current=Depends(get_current_user),
):
    # Reutiliza el guard comercial; no concede excepciones a roles globales.
    if not obtener_permisos_comercial(current, db)["puede_crear_lead"]:
        raise HTTPException(403, "No tiene permiso para crear leads.")
    return current


def _require_gestionar(
    db: Session = Depends(get_db),
    current=Depends(get_current_user),
):
    if not obtener_permisos_comercial(current, db)["puede_gestionar"]:
        raise HTTPException(403, "No tiene permiso para gestionar leads.")
    return current


@contextmanager
def _transaccion(db: Session):
    # El registro y su historial se confirman juntos.
    try:
        yield
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(
            500, "No fue posible guardar la operación comercial."
        ) from exc
    except Exception:
        db.rollback()
        raise


def _ahora(db: Session) -> datetime:
    return db.query(func.clock_timestamp()).scalar()


def _validar_catalogo(db, modelo, campo, valor, detalle):
    fila = db.query(modelo).filter(
        campo == valor, modelo.Activo.is_(True)
    ).one_or_none()
    if fila is None:
        raise HTTPException(400, detalle)
    return fila


def _estado_por_codigo(db: Session, codigo: str):
    estado = db.query(ComercialEstadoLead).filter(
        ComercialEstadoLead.Codigo == codigo,
        ComercialEstadoLead.Activo.is_(True),
    ).one_or_none()
    if estado is None:
        raise HTTPException(500, "Estado comercial no configurado.")
    return estado


def _obtener_lead(db: Session, id_lead: int, bloquear: bool = False):
    consulta = db.query(ComercialLead).filter(ComercialLead.IdLead == id_lead)
    if bloquear:
        consulta = consulta.with_for_update()
    lead = consulta.one_or_none()
    if lead is None:
        raise HTTPException(404, "Lead no encontrado.")
    return lead


def _estado_actual(db: Session, lead):
    estado = db.get(ComercialEstadoLead, lead.IdEstadoLead)
    if estado is None:
        raise HTTPException(500, "Estado comercial no configurado.")
    return estado


def _exigir_abierto(db: Session, lead):
    estado = _estado_actual(db, lead)
    if estado.EsFinal:
        raise HTTPException(409, "El lead está cerrado y no admite cambios.")
    return estado


def _actualizar_auditoria(lead, usuario, fecha):
    lead.IdUsuarioActualizacion = usuario.IdUsuario
    lead.FechaActualizacion = fecha


def _historial(db, lead, usuario, tipo, descripcion, fecha,
               anterior=None, nuevo=None, datos_anteriores=None, datos_nuevos=None):
    db.add(ComercialLeadHistorial(
        IdLead=lead.IdLead,
        FechaEvento=fecha,
        IdUsuarioEvento=usuario.IdUsuario,
        TipoEvento=tipo,
        Descripcion=descripcion,
        IdEstadoAnterior=anterior,
        IdEstadoNuevo=nuevo,
        DatosAnteriores=datos_anteriores,
        DatosNuevos=datos_nuevos,
    ))


def _envio_en_control(db, id_cotizacion):
    return db.query(ComercialCotizacionEnvio.IdEnvio).filter(
        ComercialCotizacionEnvio.IdCotizacion == id_cotizacion,
        ComercialCotizacionEnvio.EstadoEnvio.in_(
            ["PENDIENTE", "ENVIADO", "INDETERMINADO"]
        ),
    ).first() is not None


def _envio_pendiente_lead(db, id_lead):
    return db.query(ComercialCotizacionEnvio.IdEnvio).join(
        ComercialLeadCotizacion,
        ComercialLeadCotizacion.IdCotizacion == ComercialCotizacionEnvio.IdCotizacion,
    ).filter(
        ComercialLeadCotizacion.IdLead == id_lead,
        ComercialCotizacionEnvio.EstadoEnvio.in_(["PENDIENTE", "INDETERMINADO"]),
    ).first() is not None


class LeadVistaResponse(ComercialLeadGestionResponse):
    NombreResponsable: str
    NombreCreador: str
    NombreActualizacion: str | None
    CodigoEstado: str
    NombreEstado: str
    NombreOrigen: str
    NombreLineaNegocio: str


# Bogota usa UTC-5; evita depender de tzdata adicional en Windows.
_ZONA_BOGOTA = timezone(timedelta(hours=-5))


def _dias_gestion(lead, ahora):
    inicio = lead.FechaCreacion.astimezone(_ZONA_BOGOTA).date()
    fin = (lead.FechaDetencionConteo or ahora).astimezone(_ZONA_BOGOTA).date()
    return max(1, (fin - inicio).days + 1)


def _vistas_leads(db, leads):
    if not leads:
        return []
    ids_usuario = {
        uid for lead in leads for uid in (
            lead.IdUsuarioResponsable, lead.IdUsuarioCreador,
            lead.IdUsuarioActualizacion,
        ) if uid is not None
    }
    usuarios = dict(db.query(Usuario.IdUsuario, Usuario.NombreUsuario)
                    .filter(Usuario.IdUsuario.in_(ids_usuario)).all())
    estados = {
        e.IdEstadoLead: e for e in db.query(ComercialEstadoLead).filter(
            ComercialEstadoLead.IdEstadoLead.in_({l.IdEstadoLead for l in leads})
        ).all()
    }
    origenes = dict(db.query(ComercialOrigenLead.IdOrigenLead, ComercialOrigenLead.Nombre)
                    .filter(ComercialOrigenLead.IdOrigenLead.in_({l.IdOrigenLead for l in leads})).all())
    lineas = dict(db.query(ComercialLineaNegocio.IdLineaNegocio, ComercialLineaNegocio.Nombre)
                  .filter(ComercialLineaNegocio.IdLineaNegocio.in_({l.IdLineaNegocio for l in leads})).all())
    ahora = _ahora(db)
    return [
        LeadVistaResponse.model_validate({
            **{campo: getattr(l, campo) for campo in ComercialLeadGestionResponse.model_fields
               if campo != "DiasGestion"},
            "DiasGestion": _dias_gestion(l, ahora),
            "NombreResponsable": usuarios[l.IdUsuarioResponsable],
            "NombreCreador": usuarios[l.IdUsuarioCreador],
            "NombreActualizacion": usuarios.get(l.IdUsuarioActualizacion),
            "CodigoEstado": estados[l.IdEstadoLead].Codigo,
            "NombreEstado": estados[l.IdEstadoLead].Nombre,
            "NombreOrigen": origenes[l.IdOrigenLead],
            "NombreLineaNegocio": lineas[l.IdLineaNegocio],
        }) for l in leads
    ]


# ==========================================================
# 06. CREACION, BANDEJA Y DETALLE DE LEADS
# ==========================================================

@router.post("/leads", response_model=ComercialLeadCreacionResponse,
             status_code=status.HTTP_201_CREATED)
def crear_lead(
    payload: ComercialLeadCreate,
    db: Session = Depends(get_db),
    current=Depends(_require_crear_lead),
):
    usuario = current["usuario"]
    with _transaccion(db):
        _validar_catalogo(db, ComercialOrigenLead, ComercialOrigenLead.IdOrigenLead,
                          payload.IdOrigenLead, "Origen inexistente o inactivo.")
        _validar_catalogo(db, ComercialLineaNegocio, ComercialLineaNegocio.IdLineaNegocio,
                          payload.IdLineaNegocio, "Línea de negocio inexistente o inactiva.")
        estado = _estado_por_codigo(db, "PENDIENTE_COTIZAR")
        fecha = _ahora(db)
        lead = ComercialLead(
            **payload.model_dump(),
            IdEstadoLead=estado.IdEstadoLead,
            IdUsuarioCreador=usuario.IdUsuario,
            IdUsuarioResponsable=usuario.IdUsuario,
            FechaCreacion=fecha,
        )
        db.add(lead)
        db.flush()
        _historial(db, lead, usuario, "CREACION", "Registro inicial del lead.",
                   fecha, nuevo=estado.IdEstadoLead, datos_nuevos={
                       "RazonSocial": lead.RazonSocial,
                       "IdOrigenLead": lead.IdOrigenLead,
                       "IdLineaNegocio": lead.IdLineaNegocio,
                       "IdUsuarioResponsable": str(usuario.IdUsuario),
                   })
        respuesta = ComercialLeadCreacionResponse.model_validate(lead)
    return respuesta


@router.get("/leads", response_model=list[LeadVistaResponse])
def listar_leads(
    estado: str | None = None,
    buscar: str | None = Query(None, max_length=300),
    offset: int = Query(0, ge=0),
    limite: int = Query(100, ge=1, le=500),
    db: Session = Depends(get_db),
    current=Depends(require_comercial_consulta),
):
    consulta = db.query(ComercialLead)
    if estado and estado.upper() != "TODOS":
        consulta = consulta.join(
            ComercialEstadoLead,
            ComercialEstadoLead.IdEstadoLead == ComercialLead.IdEstadoLead,
        ).filter(ComercialEstadoLead.Codigo == estado.upper())
    if buscar and buscar.strip():
        consulta = consulta.filter(
            ComercialLead.RazonSocial.icontains(buscar.strip(), autoescape=True)
        )
    leads = consulta.order_by(
        ComercialLead.FechaCreacion.desc(), ComercialLead.IdLead.desc()
    ).offset(offset).limit(limite).all()
    return _vistas_leads(db, leads)


@router.get("/leads/{id_lead}", response_model=LeadVistaResponse)
def consultar_lead(
    id_lead: int,
    db: Session = Depends(get_db),
    current=Depends(require_comercial_consulta),
):
    return _vistas_leads(db, [_obtener_lead(db, id_lead)])[0]


@router.patch("/leads/{id_lead}", response_model=LeadVistaResponse)
def actualizar_lead(
    id_lead: int,
    payload: ComercialLeadUpdate,
    db: Session = Depends(get_db),
    current=Depends(_require_gestionar),
):
    usuario = current["usuario"]
    with _transaccion(db):
        lead = _obtener_lead(db, id_lead, bloquear=True)
        _exigir_abierto(db, lead)
        datos = payload.model_dump(exclude_unset=True)
        if "IdOrigenLead" in datos:
            _validar_catalogo(db, ComercialOrigenLead, ComercialOrigenLead.IdOrigenLead,
                              datos["IdOrigenLead"], "Origen inexistente o inactivo.")
        if "IdLineaNegocio" in datos:
            _validar_catalogo(db, ComercialLineaNegocio, ComercialLineaNegocio.IdLineaNegocio,
                              datos["IdLineaNegocio"], "Línea de negocio inexistente o inactiva.")
        cambios = {k: v for k, v in datos.items() if getattr(lead, k) != v}
        if "CorreoElectronico" in cambios and _envio_pendiente_lead(db, id_lead):
            raise HTTPException(409, "Existe un envío pendiente de conciliación.")
        if cambios:
            anteriores = {k: getattr(lead, k) for k in cambios}
            for campo, valor in cambios.items():
                setattr(lead, campo, valor)
            fecha = _ahora(db)
            _actualizar_auditoria(lead, usuario, fecha)
            _historial(db, lead, usuario, "ACTUALIZACION", "Datos del lead actualizados.",
                       fecha, datos_anteriores=anteriores, datos_nuevos=cambios)
            db.flush()
        respuesta = _vistas_leads(db, [lead])[0]
    return respuesta


# ==========================================================
# 07. ESTADOS Y DETENCION DEL CONTEO
# ==========================================================

@router.patch("/leads/{id_lead}/estado", response_model=LeadVistaResponse)
def cambiar_estado_lead(
    id_lead: int,
    payload: ComercialLeadEstadoUpdate,
    db: Session = Depends(get_db),
    current=Depends(_require_gestionar),
):
    usuario = current["usuario"]
    with _transaccion(db):
        lead = _obtener_lead(db, id_lead, bloquear=True)
        anterior = _exigir_abierto(db, lead)
        if _envio_pendiente_lead(db, id_lead):
            raise HTTPException(409, "Existe un envío pendiente de conciliación.")
        # COTIZADO se asignará únicamente tras envío confirmado.
        permitido = {
            "PENDIENTE_COTIZAR": {"CANCELADA", "NO_COTIZADO", "PERDIDA"},
            "COTIZADO": {"GANADA", "PERDIDA", "CANCELADA"},
        }
        if payload.CodigoEstado not in permitido.get(anterior.Codigo, set()):
            raise HTTPException(409, "Transición de estado no permitida.")
        nuevo = _estado_por_codigo(db, payload.CodigoEstado)
        fecha = _ahora(db)
        lead.IdEstadoLead = nuevo.IdEstadoLead
        if nuevo.DetieneConteoDias and lead.FechaDetencionConteo is None:
            lead.FechaDetencionConteo = fecha
        if nuevo.EsFinal:
            lead.FechaCierre = fecha
        _actualizar_auditoria(lead, usuario, fecha)
        _historial(db, lead, usuario, "CAMBIO_ESTADO", payload.Motivo, fecha,
                   anterior=anterior.IdEstadoLead, nuevo=nuevo.IdEstadoLead)
        db.flush()
        respuesta = _vistas_leads(db, [lead])[0]
    return respuesta


# ==========================================================
# 08. SEGUIMIENTOS E HISTORIAL
# ==========================================================

class SeguimientoVistaResponse(ComercialLeadSeguimientoResponse):
    NombreUsuarioSeguimiento: str


class HistorialVistaResponse(ComercialLeadHistorialResponse):
    NombreUsuarioEvento: str


@router.get("/leads/{id_lead}/seguimientos", response_model=list[SeguimientoVistaResponse])
def listar_seguimientos(
    id_lead: int,
    db: Session = Depends(get_db),
    current=Depends(require_comercial_consulta),
):
    _obtener_lead(db, id_lead)
    filas = db.query(ComercialLeadSeguimiento, Usuario.NombreUsuario).join(
        Usuario, Usuario.IdUsuario == ComercialLeadSeguimiento.IdUsuarioSeguimiento
    ).filter(ComercialLeadSeguimiento.IdLead == id_lead).order_by(
        ComercialLeadSeguimiento.FechaSeguimiento.desc(),
        ComercialLeadSeguimiento.IdSeguimiento.desc(),
    ).all()
    return [SeguimientoVistaResponse(
        **ComercialLeadSeguimientoResponse.model_validate(fila).model_dump(),
        NombreUsuarioSeguimiento=nombre,
    ) for fila, nombre in filas]


@router.post("/leads/{id_lead}/seguimientos", response_model=SeguimientoVistaResponse,
             status_code=status.HTTP_201_CREATED)
def crear_seguimiento(
    id_lead: int,
    payload: ComercialLeadSeguimientoCreate,
    db: Session = Depends(get_db),
    current=Depends(_require_gestionar),
):
    usuario = current["usuario"]
    with _transaccion(db):
        lead = _obtener_lead(db, id_lead, bloquear=True)
        _exigir_abierto(db, lead)
        fecha = _ahora(db)
        seguimiento = ComercialLeadSeguimiento(
            IdLead=id_lead, FechaSeguimiento=fecha,
            IdUsuarioSeguimiento=usuario.IdUsuario,
            Descripcion=payload.Descripcion,
        )
        db.add(seguimiento)
        db.flush()
        _actualizar_auditoria(lead, usuario, fecha)
        _historial(db, lead, usuario, "SEGUIMIENTO", "Seguimiento registrado.",
                   fecha, datos_nuevos={"IdSeguimiento": seguimiento.IdSeguimiento})
        respuesta = SeguimientoVistaResponse(
            **ComercialLeadSeguimientoResponse.model_validate(seguimiento).model_dump(),
            NombreUsuarioSeguimiento=usuario.NombreUsuario,
        )
    return respuesta


@router.get("/leads/{id_lead}/historial", response_model=list[HistorialVistaResponse])
def listar_historial(
    id_lead: int,
    db: Session = Depends(get_db),
    current=Depends(require_comercial_consulta),
):
    _obtener_lead(db, id_lead)
    filas = db.query(ComercialLeadHistorial, Usuario.NombreUsuario).join(
        Usuario, Usuario.IdUsuario == ComercialLeadHistorial.IdUsuarioEvento
    ).filter(ComercialLeadHistorial.IdLead == id_lead).order_by(
        ComercialLeadHistorial.FechaEvento.desc(),
        ComercialLeadHistorial.IdHistorial.desc(),
    ).all()
    return [HistorialVistaResponse(
        **ComercialLeadHistorialResponse.model_validate(fila).model_dump(),
        NombreUsuarioEvento=nombre,
    ) for fila, nombre in filas]


# ==========================================================
# 09. COTIZACIONES INDEPENDIENTES (BORRADORES)
# ==========================================================

class CotizacionVistaResponse(ComercialLeadCotizacionResponse):
    NombreElaboracion: str
    NombreActualizacion: str | None
    NombreEnvio: str | None


def _vista_cotizacion(db, cotizacion, lead):
    ids = {uid for uid in (
        cotizacion.IdUsuarioElaboracion, cotizacion.IdUsuarioActualizacion,
        cotizacion.IdUsuarioEnvio,
    ) if uid is not None}
    nombres = dict(db.query(Usuario.IdUsuario, Usuario.NombreUsuario)
                    .filter(Usuario.IdUsuario.in_(ids)).all())
    datos = ComercialLeadCotizacionResponse.model_validate(cotizacion).model_dump()
    # Para borradores, mostrar el correo vigente del lead sin duplicar su edición.
    if cotizacion.EstadoCotizacion == "BORRADOR":
        datos["CorreoDestinatario"] = lead.CorreoElectronico
    return CotizacionVistaResponse(
        **datos,
        NombreElaboracion=nombres[cotizacion.IdUsuarioElaboracion],
        NombreActualizacion=nombres.get(cotizacion.IdUsuarioActualizacion),
        NombreEnvio=nombres.get(cotizacion.IdUsuarioEnvio),
    )


def _obtener_cotizacion(db, id_lead, id_cotizacion, bloquear=False):
    consulta = db.query(ComercialLeadCotizacion).filter(
        ComercialLeadCotizacion.IdLead == id_lead,
        ComercialLeadCotizacion.IdCotizacion == id_cotizacion,
    )
    if bloquear:
        consulta = consulta.with_for_update()
    cotizacion = consulta.one_or_none()
    if cotizacion is None:
        raise HTTPException(404, "Cotización no encontrada.")
    return cotizacion


@router.get("/leads/{id_lead}/cotizaciones", response_model=list[CotizacionVistaResponse])
def listar_cotizaciones(
    id_lead: int,
    db: Session = Depends(get_db),
    current=Depends(require_comercial_consulta),
):
    lead = _obtener_lead(db, id_lead)
    cotizaciones = db.query(ComercialLeadCotizacion).filter(
        ComercialLeadCotizacion.IdLead == id_lead
    ).order_by(ComercialLeadCotizacion.FechaCreacion.desc(),
               ComercialLeadCotizacion.IdCotizacion.desc()).all()
    return [_vista_cotizacion(db, c, lead) for c in cotizaciones]


@router.get("/leads/{id_lead}/cotizaciones/{id_cotizacion}", response_model=CotizacionVistaResponse)
def consultar_cotizacion(
    id_lead: int,
    id_cotizacion: int,
    db: Session = Depends(get_db),
    current=Depends(require_comercial_consulta),
):
    lead = _obtener_lead(db, id_lead)
    return _vista_cotizacion(db, _obtener_cotizacion(db, id_lead, id_cotizacion), lead)


@router.post("/leads/{id_lead}/cotizaciones", response_model=CotizacionVistaResponse,
             status_code=status.HTTP_201_CREATED)
def crear_cotizacion(
    id_lead: int,
    payload: ComercialLeadCotizacionCreate,
    db: Session = Depends(get_db),
    current=Depends(_require_gestionar),
):
    usuario = current["usuario"]
    with _transaccion(db):
        lead = _obtener_lead(db, id_lead, bloquear=True)
        _exigir_abierto(db, lead)
        fecha = _ahora(db)
        cotizacion = ComercialLeadCotizacion(
            **payload.model_dump(), IdLead=id_lead,
            FechaCreacion=fecha, EstadoCotizacion="BORRADOR",
            IdUsuarioElaboracion=usuario.IdUsuario,
        )
        db.add(cotizacion)
        db.flush()
        _actualizar_auditoria(lead, usuario, fecha)
        _historial(db, lead, usuario, "COTIZACION_BORRADOR",
                   "Cotización guardada como borrador.", fecha,
                   datos_nuevos={"IdCotizacion": cotizacion.IdCotizacion,
                                 "NumeroOferta": cotizacion.NumeroOferta})
        respuesta = _vista_cotizacion(db, cotizacion, lead)
    return respuesta


@router.patch("/leads/{id_lead}/cotizaciones/{id_cotizacion}", response_model=CotizacionVistaResponse)
def actualizar_cotizacion(
    id_lead: int,
    id_cotizacion: int,
    payload: ComercialLeadCotizacionUpdate,
    db: Session = Depends(get_db),
    current=Depends(_require_gestionar),
):
    usuario = current["usuario"]
    with _transaccion(db):
        lead = _obtener_lead(db, id_lead, bloquear=True)
        _exigir_abierto(db, lead)
        cotizacion = _obtener_cotizacion(db, id_lead, id_cotizacion, bloquear=True)
        if cotizacion.EstadoCotizacion != "BORRADOR" or _envio_en_control(db, id_cotizacion):
            raise HTTPException(409, "La cotización enviada o en envío no puede modificarse.")
        datos = payload.model_dump(exclude_unset=True)
        cambios = {k: v for k, v in datos.items() if getattr(cotizacion, k) != v}
        if cambios:
            anteriores = {k: getattr(cotizacion, k) for k in cambios}
            for campo, valor in cambios.items():
                setattr(cotizacion, campo, valor)
            fecha = _ahora(db)
            cotizacion.IdUsuarioActualizacion = usuario.IdUsuario
            cotizacion.FechaActualizacion = fecha
            _actualizar_auditoria(lead, usuario, fecha)
            # Decimal debe serializarse sin pérdida de precisión en JSONB.
            def json_valores(valores):
                return {k: str(v) if k == "ValorAntesIVA" else v for k, v in valores.items()}
            _historial(db, lead, usuario, "COTIZACION_ACTUALIZADA",
                       "Borrador de cotización actualizado.", fecha,
                       datos_anteriores={"IdCotizacion": id_cotizacion, **json_valores(anteriores)},
                       datos_nuevos={"IdCotizacion": id_cotizacion, **json_valores(cambios)})
            db.flush()
        respuesta = _vista_cotizacion(db, cotizacion, lead)
    return respuesta


# ==========================================================
# 10. ALMACENAMIENTO PRIVADO DE COMERCIAL
# ==========================================================

_LOG_COMERCIAL = logging.getLogger(__name__)
_MAX_ADJUNTOS_COMERCIAL = 40
_MAX_ARCHIVO_COMERCIAL = 50 * 1024 * 1024
_MAX_CARGA_COMERCIAL = 150 * 1024 * 1024
# SMTP codifica adjuntos en base64; limite conservador de contenido bruto.
_MAX_CORREO_COMERCIAL = 15 * 1024 * 1024
_BLOQUE_COMERCIAL = 1024 * 1024

# No se autorizan extensiones ejecutables, scripts, HTML, SVG ni extensiones Office con macros.
# Los formatos Office antiguos pueden contener macros; se requiere escaneo antivirus.
_FORMATOS_COMERCIAL = {
    ".pdf": "application/pdf",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".csv": "text/csv",
    ".txt": "text/plain",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".m4a": "audio/mp4",
    ".mp4": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
}
# Los formatos no compatibles con el visor se sirven como descarga.
_PREVISUALIZABLE_COMERCIAL = {
    ".pdf", ".jpg", ".jpeg", ".png", ".webp", ".gif",
    ".mp3", ".wav", ".ogg", ".m4a", ".mp4", ".mov", ".webm",
}


def _ambiente_comercial(db: Session) -> str:
    nombre = db.execute(text("SELECT current_database()")).scalar_one()
    if nombre == "LA_PERFECCION_QA":
        return "QA"
    if str(nombre).lower() == "la_perfeccion":
        return "PROD"
    raise HTTPException(503, "Ambiente de almacenamiento comercial no autorizado.")


def _raiz_comercial(db: Session) -> Path:
    # Mismas variables y estructura que SNC/PQRF, sin escribir en sus carpetas.
    ambiente = _ambiente_comercial(db)
    qa_default = Path("C:/LaPerfeccionStorage/calidad/qa/snc").resolve()
    prod_default = Path("C:/LaPerfeccionStorage/calidad/prod/snc").resolve()
    qa = Path(os.getenv("SNC_STORAGE_ROOT_QA") or os.getenv("SNC_STORAGE_ROOT")
              or qa_default).expanduser().resolve()
    prod = Path(os.getenv("SNC_STORAGE_ROOT_PROD") or prod_default).expanduser().resolve()
    raiz_qa = (qa.parent / "comercial").resolve()
    raiz_prod = (prod.parent / "comercial").resolve()
    if (raiz_qa == raiz_prod or raiz_qa.is_relative_to(raiz_prod)
            or raiz_prod.is_relative_to(raiz_qa)
            or raiz_qa == (prod_default.parent / "comercial").resolve()
            or raiz_prod == (qa_default.parent / "comercial").resolve()):
        raise HTTPException(503, "Las carpetas comerciales QA y PROD no están separadas.")
    raiz = raiz_qa if ambiente == "QA" else raiz_prod
    # No se acepta una redireccion mediante junction/symlink hacia SNC o PQRF.
    base = qa if ambiente == "QA" else prod
    if raiz.parent != base.parent or raiz.name.casefold() != "comercial":
        raise HTTPException(503, "Ruta privada comercial no válida.")
    return raiz


def _carpeta_comercial(db, id_lead, id_cotizacion=None):
    raiz = _raiz_comercial(db)
    relativa = Path(str(id_lead)) / "lead"
    if id_cotizacion is not None:
        relativa = Path(str(id_lead)) / "cotizaciones" / str(id_cotizacion)
    esperada = raiz / relativa
    carpeta = esperada.resolve()
    if carpeta != esperada or not carpeta.is_relative_to(raiz):
        raise HTTPException(503, "Ruta de adjuntos comercial no válida.")
    return carpeta


def _firma_comercial(extension, cabecera):
    # Firmas basicas; no sustituyen un antivirus/escaneo en el servidor.
    if extension == ".pdf":
        return cabecera.startswith(b"%PDF-")
    if extension in (".jpg", ".jpeg"):
        return cabecera.startswith(b"\xff\xd8\xff")
    if extension == ".png":
        return cabecera.startswith(b"\x89PNG\r\n\x1a\n")
    if extension == ".webp":
        return cabecera[:4] == b"RIFF" and cabecera[8:12] == b"WEBP"
    if extension == ".gif":
        return cabecera.startswith((b"GIF87a", b"GIF89a"))
    if extension in (".docx", ".xlsx", ".pptx"):
        return cabecera.startswith(b"PK\x03\x04")
    if extension in (".doc", ".xls", ".ppt"):
        return cabecera.startswith(bytes.fromhex("D0CF11E0A1B11AE1"))
    if extension == ".wav":
        return cabecera[:4] == b"RIFF" and cabecera[8:12] == b"WAVE"
    if extension == ".mp3":
        return cabecera.startswith(b"ID3") or (
            len(cabecera) >= 2 and cabecera[0] == 255 and cabecera[1] & 224 == 224
        )
    if extension == ".ogg":
        return cabecera.startswith(b"OggS")
    if extension in (".mp4", ".m4a", ".mov"):
        return len(cabecera) >= 12 and cabecera[4:8] == b"ftyp"
    if extension == ".webm":
        return cabecera.startswith(bytes.fromhex("1A45DFA3"))
    if extension in (".txt", ".csv"):
        return bool(cabecera) and b"\x00" not in cabecera
    return False


def _nombre_archivo_comercial(archivo):
    nombre = (archivo.filename or "").replace("\\", "/").split("/")[-1].strip()
    if not nombre or len(nombre) > 250 or any(ord(c) < 32 or ord(c) == 127 for c in nombre):
        raise HTTPException(422, "Nombre de archivo no válido.")
    extension = Path(nombre).suffix.lower()
    if extension not in _FORMATOS_COMERCIAL:
        raise HTTPException(422, f"Formato no autorizado: {extension or 'sin extensión'}.")
    return nombre, extension


def _guardar_archivo_comercial(archivo, carpeta, rutas, disponible):
    nombre, extension = _nombre_archivo_comercial(archivo)
    cabecera = archivo.file.read(64)
    if not _firma_comercial(extension, cabecera):
        raise HTTPException(422, f"El contenido de {nombre} no coincide con su formato.")
    archivo.file.seek(0)
    interno = secrets.token_hex(24) + extension
    ruta = carpeta / interno
    tamano = 0
    with ruta.open("xb") as destino:
        rutas.append(ruta)
        while True:
            bloque = archivo.file.read(_BLOQUE_COMERCIAL)
            if not bloque:
                break
            tamano += len(bloque)
            if tamano > _MAX_ARCHIVO_COMERCIAL:
                raise HTTPException(413, "Un archivo supera los 50 MB.")
            if tamano > disponible:
                raise HTTPException(413, "La carga supera los 150 MB.")
            destino.write(bloque)
    if not tamano:
        raise HTTPException(422, "No se permiten archivos vacíos.")
    return {
        "NombreOriginal": nombre, "NombreAlmacenado": interno,
        "RutaArchivo": str(ruta), "TipoMime": _FORMATOS_COMERCIAL[extension],
        "TamanoBytes": tamano,
    }


def _adjuntos_activos(db, modelo, fk, id_padre):
    return db.query(modelo).filter(fk == id_padre, modelo.Activo.is_(True))


def _exigir_borrador_comercial(db, cotizacion):
    if cotizacion.EstadoCotizacion != "BORRADOR" or _envio_en_control(db, cotizacion.IdCotizacion):
        raise HTTPException(409, "No se puede modificar una cotización enviada o en envío.")


def _cargar_adjuntos_comercial(db, current, id_lead, archivos, id_cotizacion=None):
    if not 1 <= len(archivos) <= _MAX_ADJUNTOS_COMERCIAL:
        raise HTTPException(422, "Seleccione entre 1 y 40 archivos.")
    usuario = current["usuario"]
    rutas = []
    confirmar = False
    try:
        with _transaccion(db):
            lead = _obtener_lead(db, id_lead, bloquear=True)
            estado = _exigir_abierto(db, lead)
            permisos = obtener_permisos_comercial(current, db)
            if id_cotizacion is None:
                # El permiso de crear permite adjuntar evidencias al propio lead
                # pendiente, pero no consultar ni administrar el resto de la bandeja.
                if not permisos["puede_gestionar"] and not (
                    permisos["puede_crear_lead"]
                    and lead.IdUsuarioCreador == usuario.IdUsuario
                    and estado.Codigo == "PENDIENTE_COTIZAR"
                    and lead.IdUsuarioActualizacion is None
                ):
                    raise HTTPException(403, "No puede agregar adjuntos a este lead.")
                modelo, fk, padre = ComercialLeadAdjunto, ComercialLeadAdjunto.IdLead, id_lead
                esquema = ComercialLeadAdjuntoResponse
            else:
                if not permisos["puede_gestionar"]:
                    raise HTTPException(403, "No puede gestionar cotizaciones.")
                cotizacion = _obtener_cotizacion(db, id_lead, id_cotizacion, bloquear=True)
                _exigir_borrador_comercial(db, cotizacion)
                modelo, fk, padre = ComercialCotizacionAdjunto, ComercialCotizacionAdjunto.IdCotizacion, id_cotizacion
                esquema = ComercialCotizacionAdjuntoResponse
            existentes = _adjuntos_activos(db, modelo, fk, padre).count()
            if existentes + len(archivos) > _MAX_ADJUNTOS_COMERCIAL:
                raise HTTPException(422, "Máximo 40 documentos activos por registro.")
            carpeta = _carpeta_comercial(db, id_lead, id_cotizacion)
            carpeta.mkdir(parents=True, exist_ok=True)
            # Validar nombres de toda la seleccion antes de iniciar la escritura.
            for archivo in archivos:
                _nombre_archivo_comercial(archivo)
            total = 0
            registros = []
            fecha = _ahora(db)
            for archivo in archivos:
                meta = _guardar_archivo_comercial(
                    archivo, carpeta, rutas, _MAX_CARGA_COMERCIAL - total
                )
                total += meta["TamanoBytes"]
                fila = modelo(**meta, **{fk.key: padre}, IdUsuarioCarga=usuario.IdUsuario,
                              FechaCarga=fecha, Activo=True)
                db.add(fila)
                registros.append(fila)
            db.flush()
            fecha = _ahora(db)
            if permisos["puede_gestionar"]:
                _actualizar_auditoria(lead, usuario, fecha)
            if id_cotizacion is not None:
                cotizacion.IdUsuarioActualizacion = usuario.IdUsuario
                cotizacion.FechaActualizacion = fecha
            _historial(db, lead, usuario, "ADJUNTOS_CARGADOS", "Se agregaron documentos.",
                       fecha, datos_nuevos={"IdCotizacion": id_cotizacion,
                       "IdsAdjuntos": [f.IdAdjunto for f in registros]})
            respuesta = [esquema.model_validate(f) for f in registros]
            # Si falla el commit, su resultado podria ser incierto: conservar
            # archivos para conciliacion en vez de borrar contenido referenciado.
            db.flush()
            confirmar = True
        return respuesta
    except BaseException:
        if not confirmar:
            for ruta in rutas:
                try:
                    ruta.unlink(missing_ok=True)
                except OSError:
                    _LOG_COMERCIAL.exception("No fue posible retirar archivo temporal comercial.")
        else:
            _LOG_COMERCIAL.error("Confirmación de adjuntos comercial incierta; revisar conciliación.")
        raise


def _obtener_adjunto_comercial(db, id_lead, id_adjunto, id_cotizacion=None):
    _obtener_lead(db, id_lead)
    if id_cotizacion is None:
        modelo, fk, padre = ComercialLeadAdjunto, ComercialLeadAdjunto.IdLead, id_lead
    else:
        _obtener_cotizacion(db, id_lead, id_cotizacion)
        modelo, fk, padre = ComercialCotizacionAdjunto, ComercialCotizacionAdjunto.IdCotizacion, id_cotizacion
    adjunto = _adjuntos_activos(db, modelo, fk, padre).filter(
        modelo.IdAdjunto == id_adjunto
    ).one_or_none()
    if adjunto is None:
        raise HTTPException(404, "Adjunto no encontrado.")
    return adjunto


def _ruta_adjunto_comercial(db, adjunto, id_lead, id_cotizacion=None):
    carpeta = _carpeta_comercial(db, id_lead, id_cotizacion)
    interno = adjunto.NombreAlmacenado
    if Path(interno).name != interno or "/" in interno or "\\" in interno:
        raise HTTPException(404, "Archivo no disponible.")
    ruta = (carpeta / interno).resolve()
    if (ruta.parent != carpeta or ruta != (carpeta / interno)
            or Path(adjunto.RutaArchivo).resolve() != ruta
            or not ruta.is_file()):
        raise HTTPException(404, "Archivo no disponible.")
    return ruta


def _responder_adjunto_comercial(db, adjunto, id_lead, id_cotizacion, vista):
    ruta = _ruta_adjunto_comercial(db, adjunto, id_lead, id_cotizacion)
    extension = Path(adjunto.NombreOriginal).suffix.lower()
    inline = vista and extension in _PREVISUALIZABLE_COMERCIAL
    return FileResponse(
        str(ruta),
        filename=adjunto.NombreOriginal,
        media_type=_FORMATOS_COMERCIAL.get(extension, "application/octet-stream")
        if inline else "application/octet-stream",
        content_disposition_type="inline" if inline else "attachment",
        headers={"Cache-Control": "private, no-store",
                 "X-Content-Type-Options": "nosniff",
                 "Content-Security-Policy": "sandbox; default-src 'none'"},
    )


def _eliminar_adjunto_comercial(db, current, id_lead, id_adjunto, motivo, id_cotizacion=None):
    usuario = current["usuario"]
    with _transaccion(db):
        lead = _obtener_lead(db, id_lead, bloquear=True)
        _exigir_abierto(db, lead)
        if id_cotizacion is not None:
            cotizacion = _obtener_cotizacion(db, id_lead, id_cotizacion, bloquear=True)
            _exigir_borrador_comercial(db, cotizacion)
        adjunto = _obtener_adjunto_comercial(db, id_lead, id_adjunto, id_cotizacion)
        fecha = _ahora(db)
        id_usuario = usuario.IdUsuario
        adjunto.Activo = False
        adjunto.FechaEliminacion = fecha
        adjunto.IdUsuarioEliminacion = id_usuario
        adjunto.MotivoEliminacion = motivo
        _actualizar_auditoria(lead, usuario, fecha)
        if id_cotizacion is not None:
            cotizacion.IdUsuarioActualizacion = usuario.IdUsuario
            cotizacion.FechaActualizacion = fecha
        _historial(db, lead, usuario, "ADJUNTO_ELIMINADO", motivo, fecha,
                   datos_nuevos={"IdAdjunto": id_adjunto, "IdCotizacion": id_cotizacion})
    return {"eliminado": True}


# ==========================================================
# 11. ADJUNTOS DEL LEAD Y DE CADA COTIZACION
# ==========================================================

@router.post("/leads/{id_lead}/adjuntos", response_model=list[ComercialLeadAdjuntoResponse],
             status_code=status.HTTP_201_CREATED)
def cargar_adjuntos_lead(
    id_lead: int, archivos: list[UploadFile] = File(...),
    db: Session = Depends(get_db), current=Depends(_require_crear_lead),
):
    return _cargar_adjuntos_comercial(db, current, id_lead, archivos)


@router.get("/leads/{id_lead}/adjuntos", response_model=list[ComercialLeadAdjuntoResponse])
def listar_adjuntos_lead(
    id_lead: int, db: Session = Depends(get_db), current=Depends(require_comercial_consulta),
):
    _obtener_lead(db, id_lead)
    return _adjuntos_activos(db, ComercialLeadAdjunto, ComercialLeadAdjunto.IdLead, id_lead).order_by(
        ComercialLeadAdjunto.IdAdjunto.asc()
    ).all()


@router.get("/leads/{id_lead}/adjuntos/{id_adjunto}/archivo")
def ver_descargar_adjunto_lead(
    id_lead: int, id_adjunto: int, vista: bool = False,
    db: Session = Depends(get_db), current=Depends(require_comercial_consulta),
):
    adjunto = _obtener_adjunto_comercial(db, id_lead, id_adjunto)
    return _responder_adjunto_comercial(db, adjunto, id_lead, None, vista)


@router.delete("/leads/{id_lead}/adjuntos/{id_adjunto}")
def eliminar_adjunto_lead(
    id_lead: int, id_adjunto: int, payload: ComercialAdjuntoEliminar,
    db: Session = Depends(get_db), current=Depends(_require_gestionar),
):
    return _eliminar_adjunto_comercial(db, current, id_lead, id_adjunto, payload.MotivoEliminacion)


@router.post("/leads/{id_lead}/cotizaciones/{id_cotizacion}/adjuntos",
             response_model=list[ComercialCotizacionAdjuntoResponse], status_code=status.HTTP_201_CREATED)
def cargar_adjuntos_cotizacion(
    id_lead: int, id_cotizacion: int, archivos: list[UploadFile] = File(...),
    db: Session = Depends(get_db), current=Depends(_require_gestionar),
):
    return _cargar_adjuntos_comercial(db, current, id_lead, archivos, id_cotizacion)


@router.get("/leads/{id_lead}/cotizaciones/{id_cotizacion}/adjuntos",
            response_model=list[ComercialCotizacionAdjuntoResponse])
def listar_adjuntos_cotizacion(
    id_lead: int, id_cotizacion: int,
    db: Session = Depends(get_db), current=Depends(require_comercial_consulta),
):
    _obtener_lead(db, id_lead)
    _obtener_cotizacion(db, id_lead, id_cotizacion)
    return _adjuntos_activos(db, ComercialCotizacionAdjunto, ComercialCotizacionAdjunto.IdCotizacion,
                            id_cotizacion).order_by(ComercialCotizacionAdjunto.IdAdjunto.asc()).all()


@router.get("/leads/{id_lead}/cotizaciones/{id_cotizacion}/adjuntos/{id_adjunto}/archivo")
def ver_descargar_adjunto_cotizacion(
    id_lead: int, id_cotizacion: int, id_adjunto: int, vista: bool = False,
    db: Session = Depends(get_db), current=Depends(require_comercial_consulta),
):
    adjunto = _obtener_adjunto_comercial(db, id_lead, id_adjunto, id_cotizacion)
    return _responder_adjunto_comercial(db, adjunto, id_lead, id_cotizacion, vista)


@router.delete("/leads/{id_lead}/cotizaciones/{id_cotizacion}/adjuntos/{id_adjunto}")
def eliminar_adjunto_cotizacion(
    id_lead: int, id_cotizacion: int, id_adjunto: int, payload: ComercialAdjuntoEliminar,
    db: Session = Depends(get_db), current=Depends(_require_gestionar),
):
    return _eliminar_adjunto_comercial(db, current, id_lead, id_adjunto,
                                       payload.MotivoEliminacion, id_cotizacion)


# ==========================================================
# 12. ENVIO DE COTIZACION - SMTP COMPARTIDO Y AUDITORIA
# ==========================================================

def _correo_unico_comercial(correo):
    correo = (correo or "").strip()
    try:
        direccion = Address(addr_spec=correo)
        if not direccion.username or not direccion.domain or direccion.addr_spec != correo:
            raise ValueError("Dirección inválida")
    except (ValueError, TypeError, IndexError):
        raise HTTPException(422, "Se requiere una única dirección de correo válida.")
    return correo


def _preparar_mensaje_comercial(db, lead, cotizacion, payload):
    # Importacion local: no conecta con SMTP al iniciar el aplicativo.
    from services.email_service import _obtener_configuracion_smtp

    destinatario = _correo_unico_comercial(lead.CorreoElectronico)
    if _correo_unico_comercial(payload.CorreoDestinatario) != destinatario:
        raise HTTPException(409, "Confirme el correo vigente del lead antes de enviar.")
    if _ambiente_comercial(db) == "QA":
        autorizado = (os.getenv("COMERCIAL_CORREO_QA_DESTINATARIO") or "").strip()
        if not autorizado or destinatario.casefold() != autorizado.casefold():
            raise HTTPException(403, "QA solo puede enviar al destinatario de pruebas autorizado.")
    adjuntos = _adjuntos_activos(
        db, ComercialCotizacionAdjunto, ComercialCotizacionAdjunto.IdCotizacion,
        cotizacion.IdCotizacion,
    ).order_by(ComercialCotizacionAdjunto.IdAdjunto.asc()).all()
    if not adjuntos:
        raise HTTPException(422, "Adjunte al menos un documento de cotización antes de enviar.")
    if sum(a.TamanoBytes for a in adjuntos) > _MAX_CORREO_COMERCIAL:
        raise HTTPException(413, "Los adjuntos de correo superan 15 MB. Reduzca su tamaño.")
    try:
        configuracion = _obtener_configuracion_smtp()
    except (ValueError, TypeError, OSError):
        raise HTTPException(503, "El servicio de correo no está configurado.")
    numero_oferta = " ".join(cotizacion.NumeroOferta.split())
    asunto = "Cotización " + numero_oferta
    mensaje = EmailMessage()
    mensaje["From"] = configuracion["from"]
    mensaje["To"] = destinatario
    mensaje["Subject"] = asunto
    mensaje["Message-ID"] = make_msgid()
    mensaje.set_content(
        "ASEOS LA PERFECCIÓN | Área Comercial\n\n"
        f"Propuesta comercial — {numero_oferta}\n\n"
        "Cordial saludo,\n\n"
        "Agradecemos su interés en nuestros servicios y la oportunidad "
        "de presentar nuestra propuesta comercial.\n\n"
        "Adjuntamos la documentación correspondiente a nuestra oferta para su revisión.\n\n"
        f"Número de oferta: {numero_oferta}\n\n"
        "Quedamos atentos a sus inquietudes y a la oportunidad de acompañarlos "
        "con nuestros servicios.\n\n"
        "Cordialmente,\n"
        "Equipo Comercial\n"
        "Aseos La Perfección"
    )
    # Alternativa HTML institucional, compatible con clientes de correo.
    # No utiliza recursos externos ni incluye datos internos del Lead.
    oferta_html = escape(numero_oferta)
    mensaje.add_alternative(f"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Propuesta comercial</title>
</head>
<body style="margin:0;padding:0;background-color:#f3f5f4;color:#25352f;font-family:Arial,Helvetica,sans-serif;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
       style="width:100%;background-color:#f3f5f4;">
  <tr>
    <td align="center" style="padding:24px 12px;">
      <!--[if mso]><table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0"><tr><td><![endif]-->
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"
             style="max-width:600px;width:100%;background-color:#ffffff;border:1px solid #dce5e0;">
        <tr>
          <td bgcolor="#084c3e" style="padding:28px 28px 24px;background-color:#084c3e;color:#ffffff;">
            <p style="margin:0;font-size:24px;font-weight:bold;line-height:1.3;">ASEOS LA PERFECCIÓN</p>
            <p style="margin:8px 0 0;color:#d1fae5;font-size:15px;line-height:1.5;">Área Comercial</p>
          </td>
        </tr>
        <tr>
          <td style="padding:28px;font-size:15px;line-height:1.65;color:#25352f;">
            <h1 style="margin:0 0 24px;font-size:21px;font-weight:bold;line-height:1.35;color:#084c3e;overflow-wrap:anywhere;word-break:break-word;">Propuesta comercial — {oferta_html}</h1>
            <p style="margin:0 0 16px;">Cordial saludo,</p>
            <p style="margin:0 0 16px;">Agradecemos su interés en nuestros servicios y la oportunidad de presentar nuestra propuesta comercial.</p>
            <p style="margin:0 0 20px;">Adjuntamos la documentación correspondiente a nuestra oferta para su revisión.</p>
            <table role="presentation" width="100%" border="0" cellspacing="0" cellpadding="0"
                   style="width:100%;background-color:#edf8f2;border:1px solid #d0e6da;">
              <tr><td style="padding:16px;">
                <p style="margin:0 0 4px;color:#425c50;font-size:13px;">Número de oferta</p>
                <p style="margin:0;font-size:17px;color:#084c3e;font-weight:bold;overflow-wrap:anywhere;word-break:break-word;">{oferta_html}</p>
              </td></tr>
            </table>
            <p style="margin:24px 0 20px;">Quedamos atentos a sus inquietudes y a la oportunidad de acompañarlos con nuestros servicios.</p>
            <p style="margin:0 0 10px;">Cordialmente,</p>
            <p style="margin:0;font-weight:bold;color:#084c3e;">Equipo Comercial</p>
            <p style="margin:4px 0 0;">Aseos La Perfección</p>
          </td>
        </tr>
        <tr><td bgcolor="#047857" height="4" style="height:4px;line-height:4px;font-size:1px;background-color:#047857;">&nbsp;</td></tr>
      </table>
      <!--[if mso]></td></tr></table><![endif]-->
    </td>
  </tr>
</table>
</body>
</html>
""", subtype="html")
    total = 0
    for adjunto in adjuntos:
        ruta = _ruta_adjunto_comercial(db, adjunto, lead.IdLead, cotizacion.IdCotizacion)
        with ruta.open("rb") as archivo:
            contenido = archivo.read(_MAX_CORREO_COMERCIAL - total + 1)
        total += len(contenido)
        if total > _MAX_CORREO_COMERCIAL or len(contenido) != adjunto.TamanoBytes:
            raise HTTPException(409, "El documento no coincide con la carga registrada o excede el límite.")
        mime = _FORMATOS_COMERCIAL.get(Path(adjunto.NombreOriginal).suffix.lower(),
                                       "application/octet-stream")
        tipo, subtipo = mime.split("/", 1)
        mensaje.add_attachment(contenido, maintype=tipo, subtype=subtipo,
                               filename=adjunto.NombreOriginal)
    return mensaje, configuracion, destinatario, asunto


@router.get("/leads/{id_lead}/cotizaciones/{id_cotizacion}/envios",
            response_model=list[ComercialCotizacionEnvioResponse])
def listar_envios_cotizacion(
    id_lead: int, id_cotizacion: int,
    db: Session = Depends(get_db), current=Depends(require_comercial_consulta),
):
    _obtener_lead(db, id_lead)
    _obtener_cotizacion(db, id_lead, id_cotizacion)
    return db.query(ComercialCotizacionEnvio).filter(
        ComercialCotizacionEnvio.IdCotizacion == id_cotizacion
    ).order_by(ComercialCotizacionEnvio.IdEnvio.desc()).all()


@router.post("/leads/{id_lead}/cotizaciones/{id_cotizacion}/enviar",
             response_model=CotizacionVistaResponse)
def enviar_cotizacion(
    id_lead: int, id_cotizacion: int, payload: ComercialCotizacionEnviar,
    db: Session = Depends(get_db), current=Depends(_require_gestionar),
):
    # Reserva persistente primero, envio SMTP segundo, resultado tercero.
    # No se hace reintento automatico de una entrega incierta.
    from services.email_service import _enviar_mensaje_smtp

    usuario = current["usuario"]
    id_usuario = usuario.IdUsuario
    with _transaccion(db):
        lead = _obtener_lead(db, id_lead, bloquear=True)
        _exigir_abierto(db, lead)
        cotizacion = _obtener_cotizacion(db, id_lead, id_cotizacion, bloquear=True)
        _exigir_borrador_comercial(db, cotizacion)
        if _envio_pendiente_lead(db, id_lead):
            raise HTTPException(409, "Existe un envío pendiente de conciliación en este lead.")
        # Detectar configuracion del estado antes de transmitir al cliente.
        _estado_por_codigo(db, "COTIZADO")
        mensaje, configuracion, destinatario, asunto = _preparar_mensaje_comercial(
            db, lead, cotizacion, payload
        )
        fecha = _ahora(db)
        intento = ComercialCotizacionEnvio(
            IdCotizacion=id_cotizacion, FechaIntento=fecha,
            IdUsuarioEnvio=id_usuario, CorreoDestinatario=destinatario,
            Asunto=asunto, EstadoEnvio="PENDIENTE",
        )
        db.add(intento)
        db.flush()
        id_envio = intento.IdEnvio
        _historial(db, lead, usuario, "COTIZACION_ENVIO_INICIADO", "Envío reservado.", fecha,
                   datos_nuevos={"IdCotizacion": id_cotizacion, "IdEnvio": id_envio,
                                 "MessageId": str(mensaje["Message-ID"])})

    resultado = "ENVIADO"
    error = None
    try:
        _enviar_mensaje_smtp(mensaje=mensaje, configuracion=configuracion)
    except (smtplib.SMTPRecipientsRefused, smtplib.SMTPAuthenticationError) as exc:
        # Rechazo antes de transferir el contenido al destinatario.
        resultado, error = "FALLIDO", type(exc).__name__
    except Exception as exc:
        # Se desconoce si SMTP acepto el mensaje (por ejemplo, desconexion
        # despues de DATA). No habilitar otro envio sin conciliacion.
        resultado, error = "INDETERMINADO", type(exc).__name__

    try:
        with _transaccion(db):
            lead = _obtener_lead(db, id_lead, bloquear=True)
            cotizacion = _obtener_cotizacion(db, id_lead, id_cotizacion, bloquear=True)
            intento = db.query(ComercialCotizacionEnvio).filter(
                ComercialCotizacionEnvio.IdEnvio == id_envio,
                ComercialCotizacionEnvio.IdCotizacion == id_cotizacion,
            ).with_for_update().one()
            if intento.EstadoEnvio != "PENDIENTE":
                raise HTTPException(409, "El intento requiere conciliación.")
            fecha = _ahora(db)
            intento.EstadoEnvio = resultado
            intento.FechaResultado = fecha
            intento.MensajeError = error
            if resultado == "ENVIADO":
                anterior = _estado_actual(db, lead)
                nuevo = _estado_por_codigo(db, "COTIZADO")
                if anterior.EsFinal:
                    raise HTTPException(409, "El estado cambió durante el envío.")
                cotizacion.EstadoCotizacion = "ENVIADA"
                cotizacion.CorreoDestinatario = destinatario
                cotizacion.FechaEnvio = fecha
                cotizacion.IdUsuarioEnvio = id_usuario
                lead.IdEstadoLead = nuevo.IdEstadoLead
                if lead.FechaDetencionConteo is None:
                    lead.FechaDetencionConteo = fecha
                _actualizar_auditoria(lead, usuario, fecha)
                _historial(db, lead, usuario, "COTIZACION_ENVIADA",
                           "El servidor SMTP aceptó la cotización.", fecha,
                           anterior=anterior.IdEstadoLead, nuevo=nuevo.IdEstadoLead,
                           datos_nuevos={"IdCotizacion": id_cotizacion, "IdEnvio": id_envio})
                db.flush()
                respuesta = _vista_cotizacion(db, cotizacion, lead)
            else:
                _historial(db, lead, usuario, "COTIZACION_ENVIO_" + resultado,
                           "El envío no pudo confirmarse.", fecha,
                           datos_nuevos={"IdCotizacion": id_cotizacion, "IdEnvio": id_envio})
    except Exception:
        # Incluso si SMTP acepto el mensaje, no se debe volver a transmitir
        # mientras el intento persistente permanezca en control.
        _LOG_COMERCIAL.exception("Resultado SMTP comercial pendiente de conciliación.")
        raise HTTPException(503, "Resultado del envío pendiente de conciliación. No reintente.") from None

    if resultado == "FALLIDO":
        raise HTTPException(502, "El servidor de correo rechazó el envío. Revise la configuración.")
    if resultado == "INDETERMINADO":
        raise HTTPException(503, "No se pudo confirmar el envío. No reintente hasta conciliar.")
    return respuesta
