# app/api/routers/auth.py

from datetime import timedelta
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordRequestForm
from pydantic import BaseModel
from sqlalchemy.orm import Session
from sqlalchemy import text, func
from passlib.context import CryptContext

from infrastructure.db.deps import get_db
from domain.models.usuario import Usuario
from domain.models.rol import Rol
from domain.models.usuario_roles import UsuarioRol
from infrastructure.security.jwt_handler import create_access_token
from infrastructure.security.auth_dependencies import get_current_user


router = APIRouter()


# ------------------ Roles ------------------

ROL_ADMIN = 1
ROL_SELECCION = 2
ROL_CONTRATACION = 3
ROL_ASPIRANTE = 4
ROL_SUPER_ADMIN = 5
ROL_OPERACIONES = 6
ROL_TALENTO_HUMANO = 13
ROL_DESARROLLADOR = 15

GLOBAL_ROLES = {
    ROL_ADMIN,
    ROL_SUPER_ADMIN,
    ROL_DESARROLLADOR,
}


def require_roles_ids(*allowed_ids: int):
    allowed_set = set(int(x) for x in allowed_ids)

    def _dep(current=Depends(get_current_user)):
        roles_ids_raw = current.get("roles_ids") or []
        roles_ids = {int(x) for x in roles_ids_raw}

        if roles_ids & GLOBAL_ROLES:
            return current

        if roles_ids & allowed_set:
            return current

        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tienes permisos para este recurso",
        )

    return _dep


# ------------------ Endpoints de prueba ------------------

@router.get("/auth/protegido-dev")
def protegido_dev(
    current=Depends(require_roles_ids(ROL_DESARROLLADOR)),
):
    return {
        "ok": True,
        "msg": "Entraste: rol Desarrollador o Global",
    }


@router.get("/auth/protegido-seleccion")
def protegido_seleccion(
    current=Depends(require_roles_ids(ROL_SELECCION)),
):
    return {
        "ok": True,
        "msg": "Entraste: rol Selección o Global",
    }


# ------------------ Config ------------------

ACCESS_TOKEN_EXPIRE_MINUTES = 360

pwd_context = CryptContext(
    schemes=["pbkdf2_sha256"],
    deprecated="auto",
)


# ------------------ Schemas ------------------

class LoginRequest(BaseModel):
    nombre_usuario: str
    contrasena: str


class TrabajadorLoginRequest(BaseModel):
    numero_identificacion: str


class RegisterRequest(BaseModel):
    nombre_completo: str
    usuario: str
    correo_corporativo: Optional[str] = None
    contrasena: str
    estado: str = "ACTIVO"
    id_rol: int
    id_area_responsable_snc: Optional[int] = None


class AsignarRolRequest(BaseModel):
    id_rol: int


class CambiarPasswordRequest(BaseModel):
    nueva_contrasena: str


class ActualizarUsuarioRequest(BaseModel):
    nombre_completo: str
    usuario: str
    correo_corporativo: Optional[str] = None
    estado: str
    id_rol: int
    permisos: list[str] = []
    id_area_responsable_snc: Optional[int] = None


# ------------------ Helpers ------------------

def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(
    plain_password: str,
    hashed_password: str,
) -> bool:
    return pwd_context.verify(
        plain_password,
        hashed_password,
    )


def _unauthorized():
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Usuario o contraseña incorrectos",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _get_usuario_by_username(
    db: Session,
    username: str,
) -> Optional[Usuario]:
    """
    Busca un usuario manteniendo compatibilidad con los registros históricos.

    Usuarios nuevos:
        Usuario = login individual

    Usuarios históricos:
        NombreUsuario = login actual

    Primero intenta encontrar por Usuario.
    Si no existe, conserva la búsqueda histórica por NombreUsuario.
    """

    username = (username or "").strip()

    if not username:
        return None

    # 1. Se conserva primero la búsqueda exacta para no afectar
    #    usuarios históricos que ya existen con distintas combinaciones
    #    de mayúsculas y minúsculas.
    usuario = (
        db.query(Usuario)
        .filter(Usuario.Usuario == username)
        .first()
    )

    if usuario is not None:
        return usuario

    usuario_historico = (
        db.query(Usuario)
        .filter(Usuario.NombreUsuario == username)
        .first()
    )

    if usuario_historico is not None:
        return usuario_historico

    # 2. Compatibilidad adicional:
    #    si no hubo coincidencia exacta, se permite encontrar el usuario
    #    ignorando mayúsculas/minúsculas únicamente cuando existe una sola
    #    coincidencia. Esto evita escoger arbitrariamente entre cuentas
    #    históricas duplicadas como lorenzo.bonilla / Lorenzo.Bonilla /
    #    LORENZO.BONILLA.
    username_normalizado = username.upper()

    coincidencias = (
        db.query(Usuario)
        .filter(
            func.upper(
                func.coalesce(
                    Usuario.Usuario,
                    Usuario.NombreUsuario,
                )
            ) == username_normalizado
        )
        .all()
    )

    if len(coincidencias) == 1:
        return coincidencias[0]

    return None


def _authenticate_user(
    db: Session,
    username: str,
    password: str,
) -> Usuario:
    usuario = _get_usuario_by_username(
        db,
        username,
    )

    if not usuario:
        _unauthorized()

    # Se normaliza para soportar valores históricos como:
    # ACTIVO, Activo o activo.
    estado = (
        usuario.HashEstado or ""
    ).strip().upper()

    if estado != "ACTIVO":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="El usuario se encuentra inactivo",
        )

    if not verify_password(
        password,
        usuario.Contrasena,
    ):
        _unauthorized()

    return usuario


def _get_roles(
    db: Session,
    id_usuario,
) -> tuple[list[int], list[str]]:
    filas_roles = (
        db.query(
            Rol.IdRol,
            Rol.NombreRol,
        )
        .join(
            UsuarioRol,
            UsuarioRol.IdRol == Rol.IdRol,
        )
        .filter(
            UsuarioRol.IdUsuario == id_usuario,
        )
        .all()
    )

    roles_ids = [
        int(r[0])
        for r in filas_roles
    ]

    roles = [
        r[1]
        for r in filas_roles
    ]

    return roles_ids, roles


def _get_permisos(
    db: Session,
    id_usuario,
) -> list[str]:
    """
    Obtiene los permisos adicionales activos asignados al usuario.
    Los roles continúan manejándose de forma independiente.
    """

    filas = db.execute(
        text(
            """
            SELECT
                p."Codigo"
            FROM "UsuarioPermiso" up
            INNER JOIN "Permiso" p
                ON p."IdPermiso" = up."IdPermiso"
            WHERE up."IdUsuario" = :id_usuario
              AND up."Activo" = TRUE
              AND p."Activo" = TRUE
            ORDER BY p."Codigo";
            """
        ),
        {
            "id_usuario": id_usuario,
        },
    ).all()

    return [
        fila[0]
        for fila in filas
        if fila[0]
    ]


def _get_catalogo_permisos(db: Session) -> list[dict]:
    filas = db.execute(
        text(
            """
            SELECT "IdPermiso", "Codigo", "Nombre", "Descripcion"
            FROM "Permiso"
            WHERE "Activo" = TRUE
            ORDER BY "Nombre", "Codigo";
            """
        )
    ).mappings().all()

    return [
        {
            "id_permiso": int(f["IdPermiso"]),
            "codigo": f["Codigo"],
            "nombre": f["Nombre"],
            "descripcion": f["Descripcion"],
        }
        for f in filas
    ]



def _get_trabajador_para_portal(
    db: Session,
    numero_identificacion: str,
):
    """
    Consulta independiente para el Portal del Trabajador.

    No usa Usuario, UsuarioRoles ni permisos corporativos.
    Solo valida contra RegistroPersonal y la vinculación laboral vigente.

    Un trabajador puede ingresar cuando:
    - su IdEstadoProceso es 25 (Contratado), o
    - existe una VinculacionLaboral con EstadoVinculacion = ACTIVO.

    La EPS se obtiene desde TipoEps.Descripcion.
    """

    numero = (numero_identificacion or "").strip()

    if not numero:
        return None

    row = db.execute(
        text(
            """
            SELECT
                rp."IdRegistroPersonal",
                rp."NumeroIdentificacion",
                rp."Nombres",
                rp."Apellidos",
                rp."IdEstadoProceso",
                rp."IdTipoEps",
                te."Descripcion" AS "Eps",
                vl_actual."IdEmpresaContratante",
                ec."Codigo" AS "CodigoEmpresa",
                ec."Nombre" AS "NombreEmpresa",
                ec."Logo" AS "LogoEmpresa",
                EXISTS (
                    SELECT 1
                    FROM "VinculacionLaboral" vl
                    WHERE vl."IdRegistroPersonal" = rp."IdRegistroPersonal"
                      AND UPPER(
                          COALESCE(vl."EstadoVinculacion", '')
                      ) = 'ACTIVO'
                ) AS "TieneVinculacionActiva"
            FROM "RegistroPersonal" rp
            LEFT JOIN "TipoEps" te
                ON te."IdTipoEps" = rp."IdTipoEps"
            LEFT JOIN LATERAL (
                SELECT
                    vl."IdVinculacionLaboral",
                    vl."IdEmpresaContratante"
                FROM "VinculacionLaboral" vl
                WHERE vl."IdRegistroPersonal" = rp."IdRegistroPersonal"
                  AND UPPER(
                      COALESCE(vl."EstadoVinculacion", '')
                  ) = 'ACTIVO'
                ORDER BY
                    vl."NumeroCiclo" DESC NULLS LAST,
                    vl."IdVinculacionLaboral" DESC
                LIMIT 1
            ) vl_actual
                ON TRUE
            LEFT JOIN "EmpresaContratante" ec
                ON ec."IdEmpresaContratante" = vl_actual."IdEmpresaContratante"
            WHERE rp."NumeroIdentificacion" = :numero
            LIMIT 1;
            """
        ),
        {"numero": numero},
    ).mappings().first()

    return row


def _build_trabajador_token(trabajador) -> str:
    """
    Genera un JWT exclusivo para el Portal del Trabajador.

    Se mantiene separado del token corporativo:
    - no incluye uid de Usuario;
    - no incluye roles corporativos;
    - no incluye permisos corporativos.
    """

    return create_access_token(
        data={
            "sub": str(trabajador["NumeroIdentificacion"]),
            "tipo_acceso": "TRABAJADOR",
            "id_registro_personal": int(
                trabajador["IdRegistroPersonal"]
            ),
        },
        expires_delta=timedelta(
            minutes=ACCESS_TOKEN_EXPIRE_MINUTES
        ),
    )


def _build_roles_and_token(
    usuario: Usuario,
    db: Session,
) -> dict:
    roles_ids, roles = _get_roles(
        db,
        usuario.IdUsuario,
    )

    permisos = _get_permisos(
        db,
        usuario.IdUsuario,
    )

    access_token = create_access_token(
        data={
            "sub": usuario.NombreUsuario,
            "uid": str(usuario.IdUsuario),
            "roles": roles,
            "roles_ids": roles_ids,
            "permisos": permisos,
        },
        expires_delta=timedelta(
            minutes=ACCESS_TOKEN_EXPIRE_MINUTES
        ),
    )

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "usuario": usuario.NombreUsuario,
        "id_usuario": str(usuario.IdUsuario),
        "roles": roles,
        "roles_ids": roles_ids,
        "permisos": permisos,
    }


# ------------------ Auth endpoints ------------------

@router.post("/auth/token")
def token(
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db),
):
    usuario = _authenticate_user(
        db,
        form_data.username,
        form_data.password,
    )

    return _build_roles_and_token(
        usuario,
        db,
    )


@router.post("/auth/login")
def login(
    payload: LoginRequest,
    db: Session = Depends(get_db),
):
    usuario = _authenticate_user(
        db,
        payload.nombre_usuario,
        payload.contrasena,
    )

    data = _build_roles_and_token(
        usuario,
        db,
    )

    data["message"] = "Inicio de sesión exitoso"

    return data



@router.post("/auth/trabajador")
def login_trabajador(
    payload: TrabajadorLoginRequest,
    db: Session = Depends(get_db),
):
    """
    Acceso independiente al Portal del Trabajador.

    Recibe únicamente el número de identificación.
    No modifica ni reutiliza el login corporativo.
    """

    numero = (
        payload.numero_identificacion or ""
    ).strip()

    if not numero:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El número de identificación es obligatorio",
        )

    if not numero.isdigit():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El número de identificación debe contener solo números",
        )

    trabajador = _get_trabajador_para_portal(
        db,
        numero,
    )

    if not trabajador:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                "No encontramos un trabajador asociado "
                "a este número de identificación."
            ),
        )

    estado_contratado = (
        trabajador["IdEstadoProceso"] == 25
    )
    tiene_vinculacion_activa = bool(
        trabajador["TieneVinculacionActiva"]
    )

    if not (
        estado_contratado
        or tiene_vinculacion_activa
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "El trabajador no se encuentra activo "
                "para ingresar al portal."
            ),
        )

    nombres = (
        trabajador["Nombres"] or ""
    ).strip()
    apellidos = (
        trabajador["Apellidos"] or ""
    ).strip()
    nombre_completo = (
        f"{nombres} {apellidos}"
    ).strip()

    access_token = _build_trabajador_token(
        trabajador
    )

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "tipo_acceso": "TRABAJADOR",
        "id_registro_personal": int(
            trabajador["IdRegistroPersonal"]
        ),
        "numero_identificacion": str(
            trabajador["NumeroIdentificacion"]
        ),
        "nombre_completo": nombre_completo,
        "eps": trabajador["Eps"] or "",
        "id_empresa_contratante": (
            int(trabajador["IdEmpresaContratante"])
            if trabajador["IdEmpresaContratante"] is not None
            else None
        ),
        "codigo_empresa": trabajador["CodigoEmpresa"] or "",
        "empresa_contratante": trabajador["NombreEmpresa"] or "",
        "logo_empresa": trabajador["LogoEmpresa"] or "",
        "message": "Ingreso al Portal del Trabajador exitoso",
    }


@router.get("/auth/me")
def me(
    current=Depends(get_current_user),
):
    u = current["usuario"]

    return {
        "usuario": u.NombreUsuario,
        "id_usuario": str(u.IdUsuario),
        "roles": current["roles"],
        "roles_ids": current["roles_ids"],
        "permisos": current.get("permisos") or [],
    }


@router.get("/auth/me-restringido")
def me_restringido(
    current=Depends(
        require_roles_ids(
            ROL_SELECCION,
            ROL_TALENTO_HUMANO,
        )
    ),
):
    u = current["usuario"]

    return {
        "usuario": u.NombreUsuario,
        "id_usuario": str(u.IdUsuario),
        "roles": current["roles"],
        "roles_ids": current["roles_ids"],
        "permisos": current.get("permisos") or [],
    }


# ------------------ Área de trabajo SNC ------------------

def _validar_area_snc(db: Session, id_area: Optional[int]):
    if id_area is None:
        return
    if id_area <= 0:
        raise HTTPException(status_code=400, detail="Selecciona un área de trabajo válida")
    existe = db.execute(text('''
        SELECT 1 FROM public."AreaResponsableSNC"
        WHERE "IdAreaResponsableSNC" = :id_area AND "Activo" = TRUE
    '''), {"id_area": id_area}).scalar()
    if not existe:
        raise HTTPException(status_code=400, detail="El área de trabajo no existe o está inactiva")


def _guardar_area_snc(db: Session, id_usuario, id_area: int):
    # Mantiene la asignación única vigente por usuario. No altera roles ni permisos.
    db.execute(text('''
        INSERT INTO public."UsuarioAreaSNC"
            ("IdUsuario", "IdAreaResponsableSNC", "Activo")
        VALUES (:id_usuario, :id_area, TRUE)
        ON CONFLICT ("IdUsuario") DO UPDATE
        SET "IdAreaResponsableSNC" = EXCLUDED."IdAreaResponsableSNC",
            "Activo" = TRUE
    '''), {"id_usuario": id_usuario, "id_area": id_area})


@router.get("/auth/areas-trabajo-snc")
def listar_areas_trabajo_snc(
    db: Session = Depends(get_db),
    current=Depends(require_roles_ids(ROL_SUPER_ADMIN)),
):
    filas = db.execute(text('''
        SELECT "IdAreaResponsableSNC", "NombreArea"
        FROM public."AreaResponsableSNC"
        WHERE "Activo" = TRUE
        ORDER BY "NombreArea"
    ''')).mappings().all()
    return [
        {"id_area_responsable_snc": int(f["IdAreaResponsableSNC"]),
         "nombre_area": f["NombreArea"]}
        for f in filas
    ]


# ------------------ Users / roles management ------------------

@router.post(
    "/auth/registro-usuario",
    status_code=status.HTTP_201_CREATED,
)
def registrar_usuario(
    payload: RegisterRequest,
    db: Session = Depends(get_db),
    current=Depends(require_roles_ids(ROL_SUPER_ADMIN)),
):
    nombre_completo = (payload.nombre_completo or "").strip().upper()
    login_usuario = (payload.usuario or "").strip().upper()
    correo_corporativo = ((payload.correo_corporativo or "").strip().lower() or None)
    estado_usuario = (payload.estado or "ACTIVO").strip().upper()

    if not nombre_completo:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="El nombre completo es obligatorio")

    if not login_usuario:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="El nombre de usuario es obligatorio")

    if not payload.contrasena:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="La contraseña es obligatoria")

    if len(payload.contrasena) < 8:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="La contraseña debe tener mínimo 8 caracteres")

    if estado_usuario not in {"ACTIVO", "INACTIVO"}:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="El estado debe ser ACTIVO o INACTIVO")

    existente_login = (
        db.query(Usuario)
        .filter(func.upper(Usuario.Usuario) == login_usuario)
        .first()
    )
    if existente_login:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El nombre de usuario ya existe",
        )

    existente_historico = (
        db.query(Usuario)
        .filter(func.upper(Usuario.NombreUsuario) == login_usuario)
        .first()
    )
    if existente_historico:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El nombre de usuario ya existe",
        )

    existente_nombre = (
        db.query(Usuario)
        .filter(func.upper(Usuario.NombreUsuario) == nombre_completo)
        .first()
    )
    if existente_nombre:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Ya existe un usuario registrado con ese nombre completo",
        )

    if correo_corporativo:
        existente_correo = (
            db.query(Usuario)
            .filter(func.lower(Usuario.CorreoCorporativo) == correo_corporativo)
            .first()
        )
        if existente_correo:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="El correo corporativo ya se encuentra registrado",
            )

    rol = db.query(Rol).filter(Rol.IdRol == payload.id_rol).first()
    if not rol:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="El rol especificado no existe")

    _validar_area_snc(db, payload.id_area_responsable_snc)

    usuario_actual = current["usuario"]
    usuario_creador = (
        usuario_actual.Usuario
        or usuario_actual.NombreUsuario
        or "SISTEMA"
    ).strip()[:60]

    nuevo_usuario = Usuario(
        NombreUsuario=nombre_completo,
        Usuario=login_usuario,
        CorreoCorporativo=correo_corporativo,
        Contrasena=hash_password(payload.contrasena),
        HashEstado=estado_usuario,
        UsuarioCreador=usuario_creador,
    )

    try:
        db.add(nuevo_usuario)
        db.flush()

        db.add(
            UsuarioRol(
                IdUsuario=nuevo_usuario.IdUsuario,
                IdRol=rol.IdRol,
            )
        )

        if payload.id_area_responsable_snc is not None:
            _guardar_area_snc(db, nuevo_usuario.IdUsuario, payload.id_area_responsable_snc)

        db.commit()
        db.refresh(nuevo_usuario)

    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Error registrando usuario/rol: {str(e)}",
        )

    return {
        "message": "Usuario registrado correctamente",
        "id_usuario": str(nuevo_usuario.IdUsuario),
        "nombre_completo": nuevo_usuario.NombreUsuario,
        "usuario": nuevo_usuario.Usuario,
        "correo_corporativo": nuevo_usuario.CorreoCorporativo,
        "estado": nuevo_usuario.HashEstado,
        "id_rol": rol.IdRol,
        "nombre_rol": rol.NombreRol,
    }


@router.get(
    "/auth/permisos",
    status_code=status.HTTP_200_OK,
)
def listar_permisos(
    db: Session = Depends(get_db),
    current=Depends(require_roles_ids(ROL_SUPER_ADMIN)),
):
    return _get_catalogo_permisos(db)


@router.get(
    "/auth/usuarios",
    status_code=status.HTTP_200_OK,
)
def listar_usuarios(
    db: Session = Depends(get_db),
    current=Depends(require_roles_ids(ROL_SUPER_ADMIN)),
):
    filas = (
        db.query(
            Usuario.IdUsuario,
            Usuario.NombreUsuario,
            Usuario.Usuario,
            Usuario.CorreoCorporativo,
            Usuario.HashEstado,
            Rol.IdRol,
            Rol.NombreRol,
        )
        .outerjoin(UsuarioRol, UsuarioRol.IdUsuario == Usuario.IdUsuario)
        .outerjoin(Rol, Rol.IdRol == UsuarioRol.IdRol)
        .order_by(Usuario.NombreUsuario.asc(), Usuario.Usuario.asc())
        .all()
    )

    areas_usuario = db.execute(text('''
        SELECT "IdUsuario", "IdAreaResponsableSNC"
        FROM public."UsuarioAreaSNC"
        WHERE "Activo" = TRUE
    ''')).mappings().all()
    area_por_usuario = {str(f["IdUsuario"]): int(f["IdAreaResponsableSNC"]) for f in areas_usuario}

    return [
        {
            "id_usuario": str(fila.IdUsuario),
            "nombre_completo": fila.NombreUsuario,
            "usuario": fila.Usuario or fila.NombreUsuario,
            "correo_corporativo": fila.CorreoCorporativo,
            "estado": (fila.HashEstado or "").strip().upper(),
            "id_rol": fila.IdRol,
            "nombre_rol": fila.NombreRol,
            "permisos": _get_permisos(db, fila.IdUsuario),
            "id_area_responsable_snc": area_por_usuario.get(str(fila.IdUsuario)),
        }
        for fila in filas
    ]


@router.put(
    "/auth/usuario/{id_usuario}",
    status_code=status.HTTP_200_OK,
)
def actualizar_usuario(
    id_usuario: str,
    payload: ActualizarUsuarioRequest,
    db: Session = Depends(get_db),
    current=Depends(require_roles_ids(ROL_SUPER_ADMIN)),
):
    try:
        id_usuario_uuid = uuid.UUID(id_usuario)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="id_usuario no es un UUID válido",
        )

    usuario = db.query(Usuario).filter(Usuario.IdUsuario == id_usuario_uuid).first()
    if not usuario:
        raise HTTPException(status_code=404, detail="El usuario no existe")

    # En ediciones de cuentas historicas no se debe reinterpretar un nombre
    # sin cambios como un intento de crear una cuenta duplicada.
    nombre_recibido = (payload.nombre_completo or "").strip()
    login_recibido = (payload.usuario or "").strip()
    nombre_actual = (usuario.NombreUsuario or "").strip()
    login_actual = (usuario.Usuario or "").strip()

    nombre_cambiado = nombre_recibido.casefold() != nombre_actual.casefold()
    login_cambiado = login_recibido.casefold() != login_actual.casefold()

    # Conservar exactamente el valor historico cuando no se ha cambiado.
    nombre_completo = nombre_recibido.upper() if nombre_cambiado else usuario.NombreUsuario
    login_usuario = login_recibido.upper() if login_cambiado else usuario.Usuario
    correo_corporativo = ((payload.correo_corporativo or "").strip().lower() or None)
    estado_usuario = (payload.estado or "").strip().upper()

    if not nombre_recibido:
        raise HTTPException(status_code=400, detail="El nombre completo es obligatorio")
    if not login_recibido:
        raise HTTPException(status_code=400, detail="El nombre de usuario es obligatorio")
    if estado_usuario not in {"ACTIVO", "INACTIVO"}:
        raise HTTPException(status_code=400, detail="El estado debe ser ACTIVO o INACTIVO")

    rol = db.query(Rol).filter(Rol.IdRol == payload.id_rol).first()
    if not rol:
        raise HTTPException(status_code=400, detail="El rol especificado no existe")

    # Validar unicidad solo cuando el campo realmente se modifica.
    # Se preservan las cuentas historicas ya duplicadas, sin permitir
    # introducir nuevos valores duplicados al editar.
    if login_cambiado:
        if db.query(Usuario).filter(
            Usuario.IdUsuario != usuario.IdUsuario,
            func.upper(Usuario.Usuario) == login_usuario,
        ).first():
            raise HTTPException(status_code=400, detail="El nombre de usuario ya existe")

        if db.query(Usuario).filter(
            Usuario.IdUsuario != usuario.IdUsuario,
            func.upper(Usuario.NombreUsuario) == login_usuario,
        ).first():
            raise HTTPException(status_code=400, detail="El nombre de usuario ya existe")

    if nombre_cambiado and db.query(Usuario).filter(
        Usuario.IdUsuario != usuario.IdUsuario,
        func.upper(Usuario.NombreUsuario) == nombre_completo,
    ).first():
        raise HTTPException(status_code=400, detail="Ya existe un usuario registrado con ese nombre completo")

    # Mantener correos historicos cuando el usuario no los modifica.
    correo_actual = ((usuario.CorreoCorporativo or "").strip().lower() or None)
    if correo_corporativo != correo_actual and correo_corporativo and db.query(Usuario).filter(
        Usuario.IdUsuario != usuario.IdUsuario,
        func.lower(Usuario.CorreoCorporativo) == correo_corporativo,
    ).first():
        raise HTTPException(status_code=400, detail="El correo corporativo ya se encuentra registrado")

    _validar_area_snc(db, payload.id_area_responsable_snc)

    usuario_actual = current["usuario"]
    usuario_actualizacion = (
        usuario_actual.Usuario or usuario_actual.NombreUsuario or "SISTEMA"
    ).strip()[:60]

    usuario.NombreUsuario = nombre_completo
    usuario.Usuario = login_usuario
    usuario.CorreoCorporativo = correo_corporativo
    usuario.HashEstado = estado_usuario
    usuario.UsuarioActualizacion = usuario_actualizacion

    usuario_roles = db.query(UsuarioRol).filter(
        UsuarioRol.IdUsuario == usuario.IdUsuario
    ).all()

    if usuario_roles:
        usuario_roles[0].IdRol = rol.IdRol
        for rol_extra in usuario_roles[1:]:
            db.delete(rol_extra)
    else:
        db.add(UsuarioRol(IdUsuario=usuario.IdUsuario, IdRol=rol.IdRol))

    permisos_solicitados = {
        (codigo or "").strip()
        for codigo in (payload.permisos or [])
        if (codigo or "").strip()
    }

    catalogo_permisos = _get_catalogo_permisos(db)
    permisos_por_codigo = {
        permiso["codigo"]: permiso
        for permiso in catalogo_permisos
    }

    permisos_invalidos = sorted(
        permisos_solicitados - set(permisos_por_codigo.keys())
    )

    if permisos_invalidos:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Los siguientes permisos no existen o están inactivos: "
                + ", ".join(permisos_invalidos)
            ),
        )

    asignaciones_actuales = db.execute(
        text(
            """
            SELECT up."IdUsuarioPermiso", p."Codigo"
            FROM "UsuarioPermiso" up
            INNER JOIN "Permiso" p
                ON p."IdPermiso" = up."IdPermiso"
            WHERE up."IdUsuario" = :id_usuario;
            """
        ),
        {"id_usuario": usuario.IdUsuario},
    ).mappings().all()

    asignaciones_por_codigo = {
        fila["Codigo"]: fila
        for fila in asignaciones_actuales
    }

    for codigo, permiso in permisos_por_codigo.items():
        asignacion = asignaciones_por_codigo.get(codigo)
        debe_estar_activo = codigo in permisos_solicitados

        if asignacion is not None:
            db.execute(
                text(
                    """
                    UPDATE "UsuarioPermiso"
                    SET "Activo" = :activo
                    WHERE "IdUsuarioPermiso" = :id_usuario_permiso;
                    """
                ),
                {
                    "activo": debe_estar_activo,
                    "id_usuario_permiso": asignacion["IdUsuarioPermiso"],
                },
            )
        elif debe_estar_activo:
            db.execute(
                text(
                    """
                    INSERT INTO "UsuarioPermiso" (
                        "IdUsuario",
                        "IdPermiso",
                        "Activo"
                    )
                    VALUES (:id_usuario, :id_permiso, TRUE);
                    """
                ),
                {
                    "id_usuario": usuario.IdUsuario,
                    "id_permiso": permiso["id_permiso"],
                },
            )

    try:
        if payload.id_area_responsable_snc is not None:
            _guardar_area_snc(db, usuario.IdUsuario, payload.id_area_responsable_snc)
        db.commit()
        db.refresh(usuario)
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Error actualizando usuario/rol: {str(e)}")

    return {
        "message": "Usuario actualizado correctamente",
        "id_usuario": str(usuario.IdUsuario),
        "nombre_completo": usuario.NombreUsuario,
        "usuario": usuario.Usuario,
        "correo_corporativo": usuario.CorreoCorporativo,
        "estado": usuario.HashEstado,
        "id_rol": rol.IdRol,
        "nombre_rol": rol.NombreRol,
        "permisos": _get_permisos(db, usuario.IdUsuario),
        "id_area_responsable_snc": payload.id_area_responsable_snc,
    }


@router.put(
    "/auth/usuario/{id_usuario}/rol",
    status_code=status.HTTP_200_OK,
)
def actualizar_rol_usuario(
    id_usuario: str,
    payload: AsignarRolRequest,
    db: Session = Depends(get_db),
    current=Depends(require_roles_ids(ROL_SUPER_ADMIN)),
):
    try:
        id_usuario_uuid = uuid.UUID(
            id_usuario
        )

    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="id_usuario no es un UUID válido",
        )

    usuario = (
        db.query(Usuario)
        .filter(
            Usuario.IdUsuario == id_usuario_uuid
        )
        .first()
    )

    if not usuario:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="El usuario no existe",
        )

    rol = (
        db.query(Rol)
        .filter(
            Rol.IdRol == payload.id_rol
        )
        .first()
    )

    if not rol:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El rol especificado no existe",
        )

    usuario_rol = (
        db.query(UsuarioRol)
        .filter(
            UsuarioRol.IdUsuario
            == usuario.IdUsuario
        )
        .first()
    )

    if usuario_rol:
        usuario_rol.IdRol = rol.IdRol
    else:
        db.add(
            UsuarioRol(
                IdUsuario=usuario.IdUsuario,
                IdRol=rol.IdRol,
            )
        )

    usuario_actual = current["usuario"]
    usuario.UsuarioActualizacion = (
        usuario_actual.Usuario
        or usuario_actual.NombreUsuario
        or "SISTEMA"
    ).strip()[:60]

    db.commit()

    return {
        "message": "Rol asignado/actualizado correctamente",
        "id_usuario": str(usuario.IdUsuario),
        "usuario": usuario.NombreUsuario,
        "id_rol": rol.IdRol,
        "nombre_rol": rol.NombreRol,
    }


@router.put(
    "/auth/usuario/{id_usuario}/password",
    status_code=status.HTTP_200_OK,
)
def cambiar_password_usuario(
    id_usuario: str,
    payload: CambiarPasswordRequest,
    db: Session = Depends(get_db),
    current=Depends(require_roles_ids(ROL_SUPER_ADMIN)),
):
    try:
        id_usuario_uuid = uuid.UUID(
            id_usuario
        )

    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="id_usuario no es un UUID válido",
        )

    usuario = (
        db.query(Usuario)
        .filter(
            Usuario.IdUsuario == id_usuario_uuid
        )
        .first()
    )

    if not usuario:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="El usuario no existe",
        )

    if not payload.nueva_contrasena:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="La nueva contraseña es obligatoria",
        )

    if len(payload.nueva_contrasena) < 8:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="La contraseña debe tener mínimo 8 caracteres",
        )

    usuario.Contrasena = hash_password(
        payload.nueva_contrasena
    )

    usuario_actual = current["usuario"]
    usuario.UsuarioActualizacion = (
        usuario_actual.Usuario
        or usuario_actual.NombreUsuario
        or "SISTEMA"
    ).strip()[:60]

    db.commit()

    return {
        "message": "Contraseña actualizada correctamente",
        "usuario": usuario.NombreUsuario,
        "id_usuario": str(usuario.IdUsuario),
    }


# ------------------ Debug ------------------

@router.get("/auth/debug/db-info")
def debug_db_info(
    db: Session = Depends(get_db),
):
    info = db.execute(
        text(
            """
            SELECT
                current_database() AS db,
                current_user AS usuario,
                current_schema() AS schema,
                current_setting('search_path') AS search_path,
                inet_server_addr() AS server_ip;
            """
        )
    ).mappings().first()

    tipos = db.execute(
        text(
            """
            SELECT
                table_schema,
                table_name,
                column_name,
                data_type
            FROM information_schema.columns
            WHERE table_name IN ('Usuario', 'UsuarioRoles')
              AND column_name = 'IdUsuario'
            ORDER BY table_schema, table_name;
            """
        )
    ).mappings().all()

    return {
        "conexion": dict(info),
        "tipos": [
            dict(r)
            for r in tipos
        ],
    }