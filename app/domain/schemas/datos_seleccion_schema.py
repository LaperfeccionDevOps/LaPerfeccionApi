from datetime import date, datetime
from typing import Optional, Any
from pydantic import BaseModel, Field, field_validator, model_validator


def _parse_bool(v: Any) -> Optional[bool]:
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v) if v in (0, 1) else None
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("si", "sí", "s", "true", "1", "yes", "y"):
            return True
        if s in ("no", "false", "0", "n"):
            return False
    return None


class DatosSeleccionUpsertRequest(BaseModel):
    IdRegistroPersonal: int
    IdVinculacionLaboral: Optional[int] = Field(default=None, gt=0)
    # La fecha definitiva se determina en el repositorio.
    FechaProceso: Optional[date] = None
    TipoCargo: str = Field(min_length=1, max_length=150)

    # ✅ Aceptamos ambos nombres (uno u otro)
    HaTrabajadoAntesEnLaEmpresa: Optional[bool] = None
    HaTrabajadoAntes: Optional[bool] = None

    Arl: Optional[str] = Field(default=None, max_length=130)
    AntecedentesMedicos: str = Field(min_length=1)
    Medicamentos: Optional[str] = None

    UsuarioActualizacion: str = Field(min_length=1, max_length=120)

    # ✅ Validadores para aceptar SI/NO, true/false, 1/0 sin romper el esquema
    @field_validator("HaTrabajadoAntesEnLaEmpresa", mode="before")
    @classmethod
    def _val_ha_trabajado_empresa(cls, v):
        parsed = _parse_bool(v)
        if v is not None and parsed is None:
            raise ValueError("Seleccione SÍ o NO explícitamente.")
        return parsed

    @field_validator("HaTrabajadoAntes", mode="before")
    @classmethod
    def _val_ha_trabajado_alias(cls, v):
        parsed = _parse_bool(v)
        if v is not None and parsed is None:
            raise ValueError("Seleccione SÍ o NO explícitamente.")
        return parsed


    @field_validator("FechaProceso", mode="before")
    @classmethod
    def _fecha_opcional(cls, v):
        return None if v == "" else v

    @field_validator("TipoCargo", mode="before")
    @classmethod
    def _tipo_cargo(cls, v):
        codigo = str(v).strip()
        if codigo not in {"5", "6"}:
            raise ValueError("Seleccione Administrativo u Operativo.")
        return codigo

    @field_validator("AntecedentesMedicos")
    @classmethod
    def _antecedentes(cls, v):
        if not v.strip():
            raise ValueError("Diligencie los antecedentes médicos.")
        return v.strip()

    @model_validator(mode="after")
    def _respuesta_explicita(self):
        principal = self.HaTrabajadoAntesEnLaEmpresa
        alias = self.HaTrabajadoAntes
        if principal is None and alias is None:
            raise ValueError("Indique si ha trabajado antes en la empresa.")
        if principal is not None and alias is not None and principal != alias:
            raise ValueError("Las respuestas sobre trabajo anterior no coinciden.")
        self.HaTrabajadoAntesEnLaEmpresa = principal if principal is not None else alias
        return self


class DatosSeleccionResponse(BaseModel):
    IdDatosSeleccion: int
    IdRegistroPersonal: int
    IdVinculacionLaboral: Optional[int] = None
    FechaProceso: date
    TipoCargo: str
    HaTrabajadoAntesEnLaEmpresa: bool

    Arl: Optional[str] = None
    AntecedentesMedicos: Optional[str] = None
    Medicamentos: Optional[str] = None

    FechaActualizacion: datetime
    UsuarioActualizacion: str

    class Config:
        from_attributes = True
