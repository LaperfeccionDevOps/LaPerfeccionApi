"""Contratos Pydantic V2 del módulo Comercial. Autorización en servicios/routers."""
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

Id = Annotated[int, Field(gt=0, le=2147483647, strict=True)]
Razon = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
Oferta = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Texto = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Correo = Annotated[str, StringConstraints(strip_whitespace=True, max_length=254, pattern=r'^[^\s@]+@[^\s@]+\.[^\s@]+$')]
Valor = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=2, allow_inf_nan=False)]
Estado = Literal['PENDIENTE_COTIZAR','COTIZADO','GANADA','PERDIDA','CANCELADA','NO_COTIZADO']

class Entrada(BaseModel):
    model_config = ConfigDict(extra='forbid')

class Respuesta(BaseModel):
    model_config = ConfigDict(from_attributes=True)

class CatalogoResponse(Respuesta):
    Codigo: str
    Nombre: str
    Activo: bool
    Orden: int
    FechaCreacion: datetime

class ComercialOrigenLeadResponse(CatalogoResponse):
    IdOrigenLead: int

class ComercialLineaNegocioResponse(CatalogoResponse):
    IdLineaNegocio: int

class ComercialEstadoLeadResponse(CatalogoResponse):
    IdEstadoLead: int
    EsFinal: bool
    DetieneConteoDias: bool

class ComercialLeadCreate(Entrada):
    IdOrigenLead: Id
    RazonSocial: Razon
    IdLineaNegocio: Id
    Descripcion: str | None = None
    NombreContacto: str | None = Field(None, max_length=250)
    TelefonoContacto: str | None = Field(None, max_length=100)
    CorreoElectronico: Correo | None = None
    Comentarios: str | None = None
    OportunidadSAP: str | None = Field(None, max_length=100)

    @field_validator('CorreoElectronico', mode='before')
    @classmethod
    def correo_vacio(cls, v):
        return None if isinstance(v, str) and not v.strip() else v

class ComercialLeadUpdate(ComercialLeadCreate):
    IdOrigenLead: Id | None = None
    RazonSocial: Razon | None = None
    IdLineaNegocio: Id | None = None

    @field_validator('IdOrigenLead', 'RazonSocial', 'IdLineaNegocio')
    @classmethod
    def no_anular_obligatorios(cls, v):
        if v is None:
            raise ValueError('El campo no puede ser nulo')
        return v

class ComercialLeadResponse(Respuesta):
    IdLead: int
    FechaCreacion: datetime
    IdOrigenLead: int
    RazonSocial: str
    IdLineaNegocio: int
    Descripcion: str | None
    NombreContacto: str | None
    TelefonoContacto: str | None
    CorreoElectronico: str | None
    Comentarios: str | None
    OportunidadSAP: str | None
    IdEstadoLead: int
    IdUsuarioResponsable: UUID
    IdUsuarioCreador: UUID
    IdUsuarioActualizacion: UUID | None
    FechaActualizacion: datetime | None
    FechaDetencionConteo: datetime | None
    FechaCierre: datetime | None

class ComercialLeadGestionResponse(ComercialLeadResponse):
    DiasGestion: int = Field(ge=1)

class ComercialLeadCreacionResponse(Respuesta):
    IdLead: int
    FechaCreacion: datetime
    RazonSocial: str

class ComercialLeadEstadoUpdate(Entrada):
    # COTIZADO se asigna exclusivamente por envío exitoso.
    CodigoEstado: Literal['GANADA','PERDIDA','CANCELADA','NO_COTIZADO']
    Motivo: Texto
    # Obligatoria únicamente para GANADA; el router valida pertenencia y envío.
    IdCotizacionAceptada: Id | None = None

class ComercialLeadSeguimientoCreate(Entrada):
    Descripcion: Texto

class ComercialLeadSeguimientoResponse(Respuesta):
    IdSeguimiento: int
    IdLead: int
    FechaSeguimiento: datetime
    IdUsuarioSeguimiento: UUID
    Descripcion: str

class ComercialLeadCotizacionCreate(Entrada):
    NumeroOferta: Oferta
    ValorAntesIVA: Valor
    Observaciones: str | None = None

class ComercialLeadCotizacionUpdate(Entrada):
    NumeroOferta: Oferta | None = None
    ValorAntesIVA: Valor | None = None
    Observaciones: str | None = None

    @field_validator('NumeroOferta','ValorAntesIVA')
    @classmethod
    def no_anular_obligatorios(cls, v):
        if v is None:
            raise ValueError('El campo no puede ser nulo')
        return v

class ComercialLeadCotizacionResponse(Respuesta):
    IdCotizacion: int
    IdLead: int
    NumeroOferta: str
    FechaCreacion: datetime
    ValorAntesIVA: Decimal
    Observaciones: str | None
    EstadoCotizacion: Literal['BORRADOR','ENVIADA']
    CorreoDestinatario: str | None
    IdUsuarioElaboracion: UUID
    IdUsuarioActualizacion: UUID | None
    FechaActualizacion: datetime | None
    IdUsuarioEnvio: UUID | None
    FechaEnvio: datetime | None

class ComercialCotizacionEnviar(Entrada):
    # Confirmación del correo heredado; el servicio verifica coincidencia.
    CorreoDestinatario: Correo

class ComercialAdjuntoEliminar(Entrada):
    MotivoEliminacion: Texto

class AdjuntoResponse(Respuesta):
    IdAdjunto: int
    NombreOriginal: str
    TipoMime: str
    TamanoBytes: int
    FechaCarga: datetime
    IdUsuarioCarga: UUID
    Activo: bool
    FechaEliminacion: datetime | None
    IdUsuarioEliminacion: UUID | None
    MotivoEliminacion: str | None

class ComercialLeadAdjuntoResponse(AdjuntoResponse):
    IdLead: int

class ComercialCotizacionAdjuntoResponse(AdjuntoResponse):
    IdCotizacion: int

class ComercialLeadHistorialResponse(Respuesta):
    IdHistorial: int
    IdLead: int
    FechaEvento: datetime
    IdUsuarioEvento: UUID
    TipoEvento: str
    Descripcion: str
    IdEstadoAnterior: int | None
    IdEstadoNuevo: int | None
    DatosAnteriores: dict[str, Any] | None
    DatosNuevos: dict[str, Any] | None

class ComercialCotizacionEnvioResponse(Respuesta):
    IdEnvio: int
    IdCotizacion: int
    FechaIntento: datetime
    IdUsuarioEnvio: UUID
    CorreoDestinatario: str
    Asunto: str
    EstadoEnvio: Literal['PENDIENTE','ENVIADO','FALLIDO','INDETERMINADO']
    FechaResultado: datetime | None
    # No exponer errores internos ni identificadores del proveedor.
