"""Mapeo ORM Comercial. El DDL se administra mediante scripts SQL, no create_all."""
from sqlalchemy import (Column, Integer, BigInteger, String, Text, Boolean, DateTime, Numeric, Identity, ForeignKey, text)
from sqlalchemy.dialects.postgresql import UUID, JSONB
from infrastructure.db.base import Base
from domain.models.usuario import Usuario  # Registra la tabla referenciada en Base.metadata


class ComercialOrigenLead(Base):
    __tablename__ = "ComercialOrigenLead"

    IdOrigenLead = Column(Integer, Identity(always=False), primary_key=True, nullable=False)
    Codigo = Column(String(60), nullable=False, unique=True)
    Nombre = Column(String(150), nullable=False)
    Activo = Column(Boolean, nullable=False, server_default=text('true'))
    Orden = Column(Integer, nullable=False, server_default=text('0'))
    FechaCreacion = Column(DateTime(timezone=True), nullable=False, server_default=text('now()'))

class ComercialLineaNegocio(Base):
    __tablename__ = "ComercialLineaNegocio"

    IdLineaNegocio = Column(Integer, Identity(always=False), primary_key=True, nullable=False)
    Codigo = Column(String(100), nullable=False, unique=True)
    Nombre = Column(String(250), nullable=False)
    Activo = Column(Boolean, nullable=False, server_default=text('true'))
    Orden = Column(Integer, nullable=False, server_default=text('0'))
    FechaCreacion = Column(DateTime(timezone=True), nullable=False, server_default=text('now()'))

class ComercialEstadoLead(Base):
    __tablename__ = "ComercialEstadoLead"

    IdEstadoLead = Column(Integer, Identity(always=False), primary_key=True, nullable=False)
    Codigo = Column(String(60), nullable=False, unique=True)
    Nombre = Column(String(100), nullable=False)
    Activo = Column(Boolean, nullable=False, server_default=text('true'))
    Orden = Column(Integer, nullable=False, server_default=text('0'))
    EsFinal = Column(Boolean, nullable=False, server_default=text('false'))
    DetieneConteoDias = Column(Boolean, nullable=False, server_default=text('false'))
    FechaCreacion = Column(DateTime(timezone=True), nullable=False, server_default=text('now()'))

class ComercialLead(Base):
    __tablename__ = "ComercialLead"

    IdLead = Column(Integer, Identity(always=False), primary_key=True, nullable=False)
    FechaCreacion = Column(DateTime(timezone=True), nullable=False, server_default=text('now()'))
    IdOrigenLead = Column(Integer, ForeignKey("ComercialOrigenLead.IdOrigenLead", name="FK_ComercialLead_Origen"), nullable=False)
    RazonSocial = Column(String(300), nullable=False)
    Descripcion = Column(Text, nullable=True)
    IdLineaNegocio = Column(Integer, ForeignKey("ComercialLineaNegocio.IdLineaNegocio", name="FK_ComercialLead_LineaNegocio"), nullable=False)
    NombreContacto = Column(String(250), nullable=True)
    TelefonoContacto = Column(String(100), nullable=True)
    CorreoElectronico = Column(String(254), nullable=True)
    Comentarios = Column(Text, nullable=True)
    OportunidadSAP = Column(String(100), nullable=True)
    IdEstadoLead = Column(Integer, ForeignKey("ComercialEstadoLead.IdEstadoLead", name="FK_ComercialLead_Estado"), nullable=False)
    IdUsuarioResponsable = Column(UUID(as_uuid=True), ForeignKey("Usuario.IdUsuario", name="FK_ComercialLead_Responsable"), nullable=False)
    IdUsuarioCreador = Column(UUID(as_uuid=True), ForeignKey("Usuario.IdUsuario", name="FK_ComercialLead_Creador"), nullable=False)
    IdUsuarioActualizacion = Column(UUID(as_uuid=True), ForeignKey("Usuario.IdUsuario", name="FK_ComercialLead_Actualizacion"), nullable=True)
    FechaActualizacion = Column(DateTime(timezone=True), nullable=True)
    FechaDetencionConteo = Column(DateTime(timezone=True), nullable=True)
    FechaCierre = Column(DateTime(timezone=True), nullable=True)

class ComercialLeadSeguimiento(Base):
    __tablename__ = "ComercialLeadSeguimiento"

    IdSeguimiento = Column(Integer, Identity(always=False), primary_key=True, nullable=False)
    IdLead = Column(Integer, ForeignKey("ComercialLead.IdLead", name="FK_ComercialLeadSeguimiento_Lead"), nullable=False)
    FechaSeguimiento = Column(DateTime(timezone=True), nullable=False, server_default=text('now()'))
    IdUsuarioSeguimiento = Column(UUID(as_uuid=True), ForeignKey("Usuario.IdUsuario", name="FK_ComercialLeadSeguimiento_Usuario"), nullable=False)
    Descripcion = Column(Text, nullable=False)

class ComercialLeadCotizacion(Base):
    __tablename__ = "ComercialLeadCotizacion"

    IdCotizacion = Column(Integer, Identity(always=False), primary_key=True, nullable=False)
    IdLead = Column(Integer, ForeignKey("ComercialLead.IdLead", name="FK_ComercialLeadCotizacion_Lead"), nullable=False)
    NumeroOferta = Column(String(100), nullable=False)
    FechaCreacion = Column(DateTime(timezone=True), nullable=False, server_default=text('now()'))
    ValorAntesIVA = Column(Numeric(18, 2), nullable=False)
    Observaciones = Column(Text, nullable=True)
    EstadoCotizacion = Column(String(20), nullable=False, server_default=text("'BORRADOR'::character varying"))
    CorreoDestinatario = Column(String(254), nullable=True)
    IdUsuarioElaboracion = Column(UUID(as_uuid=True), ForeignKey("Usuario.IdUsuario", name="FK_ComercialLeadCotizacion_Elaboracion"), nullable=False)
    IdUsuarioActualizacion = Column(UUID(as_uuid=True), ForeignKey("Usuario.IdUsuario", name="FK_ComercialLeadCotizacion_Actualizacion"), nullable=True)
    FechaActualizacion = Column(DateTime(timezone=True), nullable=True)
    IdUsuarioEnvio = Column(UUID(as_uuid=True), ForeignKey("Usuario.IdUsuario", name="FK_ComercialLeadCotizacion_Envio"), nullable=True)
    FechaEnvio = Column(DateTime(timezone=True), nullable=True)

class ComercialLeadAdjunto(Base):
    __tablename__ = "ComercialLeadAdjunto"

    IdAdjunto = Column(Integer, Identity(always=False), primary_key=True, nullable=False)
    IdLead = Column(Integer, ForeignKey("ComercialLead.IdLead", name="FK_ComercialLeadAdjunto_Lead"), nullable=False)
    NombreOriginal = Column(String(500), nullable=False)
    NombreAlmacenado = Column(String(500), nullable=False)
    RutaArchivo = Column(Text, nullable=False)
    TipoMime = Column(String(255), nullable=False)
    TamanoBytes = Column(BigInteger, nullable=False)
    FechaCarga = Column(DateTime(timezone=True), nullable=False, server_default=text('now()'))
    IdUsuarioCarga = Column(UUID(as_uuid=True), ForeignKey("Usuario.IdUsuario", name="FK_ComercialLeadAdjunto_UsuarioCarga"), nullable=False)
    Activo = Column(Boolean, nullable=False, server_default=text('true'))
    FechaEliminacion = Column(DateTime(timezone=True), nullable=True)
    IdUsuarioEliminacion = Column(UUID(as_uuid=True), ForeignKey("Usuario.IdUsuario", name="FK_ComercialLeadAdjunto_UsuarioEliminacion"), nullable=True)
    MotivoEliminacion = Column(Text, nullable=True)

class ComercialCotizacionAdjunto(Base):
    __tablename__ = "ComercialCotizacionAdjunto"

    IdAdjunto = Column(Integer, Identity(always=False), primary_key=True, nullable=False)
    IdCotizacion = Column(Integer, ForeignKey("ComercialLeadCotizacion.IdCotizacion", name="FK_ComercialCotizacionAdjunto_Cotizacion"), nullable=False)
    NombreOriginal = Column(String(500), nullable=False)
    NombreAlmacenado = Column(String(500), nullable=False)
    RutaArchivo = Column(Text, nullable=False)
    TipoMime = Column(String(255), nullable=False)
    TamanoBytes = Column(BigInteger, nullable=False)
    FechaCarga = Column(DateTime(timezone=True), nullable=False, server_default=text('now()'))
    IdUsuarioCarga = Column(UUID(as_uuid=True), ForeignKey("Usuario.IdUsuario", name="FK_ComercialCotizacionAdjunto_UsuarioCarga"), nullable=False)
    Activo = Column(Boolean, nullable=False, server_default=text('true'))
    FechaEliminacion = Column(DateTime(timezone=True), nullable=True)
    IdUsuarioEliminacion = Column(UUID(as_uuid=True), ForeignKey("Usuario.IdUsuario", name="FK_ComercialCotizacionAdjunto_UsuarioEliminacion"), nullable=True)
    MotivoEliminacion = Column(Text, nullable=True)

class ComercialLeadHistorial(Base):
    __tablename__ = "ComercialLeadHistorial"

    IdHistorial = Column(Integer, Identity(always=False), primary_key=True, nullable=False)
    IdLead = Column(Integer, ForeignKey("ComercialLead.IdLead", name="FK_ComercialLeadHistorial_Lead"), nullable=False)
    FechaEvento = Column(DateTime(timezone=True), nullable=False, server_default=text('now()'))
    IdUsuarioEvento = Column(UUID(as_uuid=True), ForeignKey("Usuario.IdUsuario", name="FK_ComercialLeadHistorial_Usuario"), nullable=False)
    TipoEvento = Column(String(80), nullable=False)
    Descripcion = Column(Text, nullable=False)
    IdEstadoAnterior = Column(Integer, ForeignKey("ComercialEstadoLead.IdEstadoLead", name="FK_ComercialLeadHistorial_EstadoAnterior"), nullable=True)
    IdEstadoNuevo = Column(Integer, ForeignKey("ComercialEstadoLead.IdEstadoLead", name="FK_ComercialLeadHistorial_EstadoNuevo"), nullable=True)
    DatosAnteriores = Column(JSONB(none_as_null=True), nullable=True)
    DatosNuevos = Column(JSONB(none_as_null=True), nullable=True)

class ComercialCotizacionEnvio(Base):
    __tablename__ = "ComercialCotizacionEnvio"

    IdEnvio = Column(Integer, Identity(always=False), primary_key=True, nullable=False)
    IdCotizacion = Column(Integer, ForeignKey("ComercialLeadCotizacion.IdCotizacion", name="FK_ComercialCotizacionEnvio_Cotizacion"), nullable=False)
    FechaIntento = Column(DateTime(timezone=True), nullable=False, server_default=text('now()'))
    IdUsuarioEnvio = Column(UUID(as_uuid=True), ForeignKey("Usuario.IdUsuario", name="FK_ComercialCotizacionEnvio_Usuario"), nullable=False)
    CorreoDestinatario = Column(String(320), nullable=False)
    Asunto = Column(String(500), nullable=False)
    EstadoEnvio = Column(String(30), nullable=False, server_default=text("'PENDIENTE'::character varying"))
    FechaResultado = Column(DateTime(timezone=True), nullable=True)
    MensajeError = Column(Text, nullable=True)
    IdMensajeProveedor = Column(String(500), nullable=True)
