from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


class PerfilZonaSeleccionUpsertRequest(BaseModel):

    model_config = ConfigDict(extra="forbid")

    IdPerfilRQ: Optional[int] = Field(
        default=None,
        gt=0
    )

    IdZonaSeleccion: Optional[int] = Field(
        default=None,
        gt=0
    )

    @model_validator(mode="after")
    def validar_asignacion(self):

        if (
            self.IdPerfilRQ is None
            and self.IdZonaSeleccion is None
        ):
            raise ValueError(
                "Debe seleccionar al menos un perfil o una zona."
            )

        return self


class PerfilZonaSeleccionResponse(BaseModel):

    model_config = ConfigDict(from_attributes=True)

    IdAsignacionPerfilZonaSeleccion: int
    IdRegistroPersonal: int

    IdPerfilRQ: Optional[int] = None
    IdZonaSeleccion: Optional[int] = None

    FechaCreacion: datetime
    FechaActualizacion: datetime
    UsuarioActualizacion: str