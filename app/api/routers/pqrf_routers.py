"""API de PQRF: operaciones autorizadas en bases de datos configuradas."""

import os
import re
import logging
import mimetypes
import secrets
from pathlib import Path
from urllib.parse import quote
import smtplib
import ssl
from email.message import EmailMessage
from html import escape
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from uuid import UUID
from urllib.parse import urlsplit, unquote

from fastapi import APIRouter, Depends, HTTPException, status, File, Form, UploadFile, Response, BackgroundTasks
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from fastapi.responses import FileResponse

from infrastructure.db.deps import get_db
from infrastructure.security.auth_dependencies import get_current_user


router = APIRouter(prefix="/api/pqrf", tags=["PQRF"])

# Flujo de PQR externas: Calidad conserva el proceso original al delegar.
_PROCESO_CALIDAD_PQRF = 10
_TIPO_RESPUESTA_CALIDAD = "RESPUESTA_A_CALIDAD"
_TIPO_RESPUESTA_CLIENTE = "RESPUESTA_FINAL_CLIENTE"



_logger_pqrf = logging.getLogger(__name__)


def _correo_usuario_pqrf(db: Session, id_usuario: UUID) -> dict:
    # Obtiene destinatario desde la BD
    fila = db.execute(text('''
        SELECT "NombreUsuario" AS nombre, "CorreoCorporativo" AS correo
        FROM public."Usuario" WHERE "IdUsuario" = :id
    '''), {"id": id_usuario}).mappings().first()
    return dict(fila) if fila else {"nombre": "Responsable", "correo": None}


def _enviar_correo_pqrf(
    id_pqrf: int, destinatario: str | None, asunto: str,
    saludo: str, contenido: str, externo: bool = False,
) -> None:
    # Notificación interna existente, tras commit. No utiliza la cola de PQR externas.
    if not destinatario or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", destinatario):
        _logger_pqrf.warning("PQRF %s: correo omitido; destinatario vacío o inválido", id_pqrf)
        return
    # Seleccionar SMTP por la base configurada, sin consultar datos del navegador.
    # No se permite que producción use credenciales de QA o el SMTP de SNC.
    try:
        nombre_bd = unquote(urlsplit(os.getenv("DATABASE_URL", "")).path.lstrip("/"))
    except ValueError:
        nombre_bd = ""
    if nombre_bd == "LA_PERFECCION_QA":
        prefijo = "PQRF_MAIL_QA_"
    elif nombre_bd == "la_perfeccion":
        prefijo = "PQRF_MAIL_PROD_"
    else:
        _logger_pqrf.error("PQRF %s: base SMTP no autorizada; correo omitido", id_pqrf)
        return

    def config(campo: str) -> str:
        return (os.getenv(prefijo + campo) or "").strip()

    host, remitente = config("HOST"), config("FROM")
    usuario, clave = config("USER"), config("PASSWORD")
    if not host or not remitente or bool(usuario) != bool(clave):
        _logger_pqrf.error("PQRF %s: SMTP del entorno incompleto; no se envía correo", id_pqrf)
        return
    try:
        puerto = int(config("PORT") or "587")
        mensaje = EmailMessage()
        mensaje["From"] = remitente
        mensaje["To"] = destinatario
        mensaje["Subject"] = asunto
        encabezado = f"Hola {saludo},\n\n"
        pie = "\n\nAtentamente,\nAseos La Perfección\nEste es un mensaje automático."
        mensaje.set_content(encabezado + contenido + pie)
        # Diseño sobrio, legible en Outlook y Gmail. No altera el contenido funcional.
        asunto_seguro = escape(asunto)
        saludo_seguro = escape(saludo)
        contenido_seguro = escape(contenido).replace("\n", "<br>")
        html = (
            '<!doctype html><html lang="es"><head><meta charset="utf-8"></head>'
            '<body style="margin:0;padding:24px 12px;background:#f3f5f7;'
            'font-family:Arial,Helvetica,sans-serif;color:#263238;">'
            '<table role="presentation" cellpadding="0" cellspacing="0" border="0" '
            'style="width:100%;max-width:600px;margin:0 auto;background:#ffffff;'
            'border:1px solid #e4e9ed;border-collapse:collapse;">'
            '<tr><td style="background:#087654;padding:16px 24px;'
            'color:#ffffff;font-size:15px;font-weight:bold;letter-spacing:.2px;">'
            'ASEOS LA PERFECCIÓN <span style="font-weight:normal;font-size:12px;">'
            '| Gestión de PQRF</span></td></tr>'
            '<tr><td style="padding:26px 24px 20px;">'
            '<p style="margin:0 0 16px;color:#087654;font-size:17px;'
            'font-weight:bold;line-height:1.4;">' + asunto_seguro + '</p>'
            '<p style="margin:0 0 14px;font-size:14px;line-height:1.6;">'
            'Hola ' + saludo_seguro + ',</p>'
            '<div style="font-size:14px;line-height:1.75;color:#334155;">'
            + contenido_seguro + '</div>'
            '<p style="margin:24px 0 0;font-size:13px;line-height:1.6;">'
            'Cordialmente,<br><strong>Aseos La Perfección</strong></p>'
            '</td></tr>'
            '<tr><td style="padding:14px 24px;border-top:1px solid #e4e9ed;'
            'background:#fafbfc;color:#64748b;font-size:11px;line-height:1.5;">'
            'Notificación automática del módulo PQRF. '
            'Por favor, no respondas directamente a este mensaje.'
            '</td></tr></table></body></html>'
        )
        mensaje.add_alternative(html, subtype="html")
        contexto = ssl.create_default_context()
        if puerto == 465:
            with smtplib.SMTP_SSL(host, puerto, timeout=15, context=contexto) as smtp:
                if usuario:
                    smtp.login(usuario, clave)
                smtp.send_message(mensaje)
        else:
            with smtplib.SMTP(host, puerto, timeout=15) as smtp:
                if config("USE_TLS").lower() not in ("false", "0", "no"):
                    smtp.starttls(context=contexto)
                if usuario:
                    smtp.login(usuario, clave)
                smtp.send_message(mensaje)
        _logger_pqrf.info("PQRF %s: SMTP aceptó correo %s; entrega final no confirmada", id_pqrf, "externo" if externo else "interno")
    except (OSError, ValueError, smtplib.SMTPException) as exc:
        _logger_pqrf.error("PQRF %s: error SMTP (%s); sin afectar registro", id_pqrf, type(exc).__name__)
    except Exception as exc:
        _logger_pqrf.error("PQRF %s: error inesperado de correo (%s)", id_pqrf, type(exc).__name__)


def _programar_correo_pqrf(background_tasks: BackgroundTasks, id_pqrf: int, usuario: dict,
                           asunto: str, contenido: str) -> None:
    background_tasks.add_task(_enviar_correo_pqrf, id_pqrf, usuario.get("correo"),
                              asunto, usuario.get("nombre") or "Responsable", contenido)


def _validar_acceso(db: Session, current: dict) -> None:
    """Valida sesión activa y base de datos explícitamente autorizada."""
    nombre_bd = db.execute(text("SELECT current_database()")).scalar_one()
    # Bases permitidas configuradas explícitamente por entorno.
    bases_configuradas = os.getenv("PQRF_BASES_PERMITIDAS", "LA_PERFECCION_QA")
    bases_permitidas = {
        nombre.strip() for nombre in bases_configuradas.split(",") if nombre.strip()
    }
    if nombre_bd not in bases_permitidas:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="PQRF no habilitado para la base de datos configurada.",
        )

    usuario = current.get("usuario") if isinstance(current, dict) else None
    if usuario is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Sesión sin usuario válido.",
        )

    if (getattr(usuario, "HashEstado", None) or "").strip().upper() != "ACTIVO":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="El usuario está inactivo.",
        )


@router.get("/catalogos/tipos")
def listar_tipos(
    db: Session = Depends(get_db),
    current: dict = Depends(get_current_user),
):
    _validar_acceso(db, current)

    filas = db.execute(text("""
        SELECT
            "IdTipoPQRF" AS id,
            "NombreTipo" AS nombre
        FROM public."TipoPQRF"
        WHERE "Activo" = TRUE
        ORDER BY "IdTipoPQRF"
    """)).mappings().all()

    return [dict(fila) for fila in filas]


@router.get("/catalogos/procesos")
def listar_procesos(
    db: Session = Depends(get_db),
    current: dict = Depends(get_current_user),
):
    _validar_acceso(db, current)

    filas = db.execute(text("""
        SELECT
            p."IdProcesoPQRF" AS id,
            p."NombreProceso" AS nombre,
            p."IdCorreoPQRF" AS id_correo_pqrf
        FROM public."ProcesoPQRF" p
        WHERE p."Activo" = TRUE
        ORDER BY "NombreProceso"
    """)).mappings().all()

    return [dict(fila) for fila in filas]


@router.get("/catalogos/correos")
def listar_correos(
    db: Session = Depends(get_db),
    current: dict = Depends(get_current_user),
):
    _validar_acceso(db, current)

    filas = db.execute(text("""
        SELECT
            "IdCorreoPQRF" AS id,
            "Correo" AS correo
        FROM public."CorreoPQRF"
        WHERE "Activo" = TRUE
        ORDER BY "Correo"
    """)).mappings().all()

    return [dict(fila) for fila in filas]


@router.get("/catalogos/clientes")
def listar_clientes(
    buscar: str = "",
    db: Session = Depends(get_db),
    current: dict = Depends(get_current_user),
):
    _validar_acceso(db, current)

    termino = buscar.strip()

    if len(termino) > 100:
        raise HTTPException(
            status_code=422,
            detail="El texto de búsqueda es demasiado largo.",
        )

    filas = db.execute(text("""
        SELECT
            "IdCliente" AS id,
            TRIM(
                REPLACE(
                    REPLACE("Nombre", CHR(13), ' '),
                    CHR(10), ' '
                )
            ) AS nombre
        FROM public."Cliente"
        WHERE "Activo" = TRUE
          AND "Nombre" ILIKE :buscar
        ORDER BY "Nombre", "IdCliente"
    """), {"buscar": f"%{termino}%"}).mappings().all()

    return [dict(fila) for fila in filas]


@router.get("/catalogos/responsables")
def listar_responsables(
    db: Session = Depends(get_db),
    current: dict = Depends(get_current_user),
):
    _validar_acceso(db, current)

    filas = db.execute(text("""
        SELECT
            "IdUsuario" AS id,
            "NombreUsuario" AS nombre,
            "CorreoCorporativo" AS correo
        FROM public."Usuario"
        WHERE UPPER(TRIM(COALESCE("HashEstado", ''))) = 'ACTIVO'
        ORDER BY "NombreUsuario"
    """)).mappings().all()

    return [
        {
            **dict(fila),
            "id": str(fila["id"]),
        }
        for fila in filas
    ]
# Fase 2: registro de PQRF e historial en una sola transacción.
class CrearPQRF(BaseModel):
    fecha_pqrf: date
    id_tipo_pqrf: int = Field(gt=0)
    correo_remitente: str = Field(min_length=3, max_length=180)
    correo_respuesta_cliente: str = Field(min_length=3, max_length=180)
    nombre_remitente: str = Field(min_length=1, max_length=200)
    id_cliente: int = Field(gt=0)
    descripcion_pqrf: str = Field(min_length=1, max_length=20000)
    id_proceso_pqrf: int = Field(gt=0)
    id_correo_pqrf: int = Field(gt=0)
    id_usuario_responsable: UUID | None = None

    @field_validator('fecha_pqrf')
    @classmethod
    def validar_fecha_novedad(cls, valor: date) -> date:
        if valor > datetime.now(timezone(timedelta(hours=-5))).date():
            raise ValueError('La fecha de la novedad no puede ser futura.')
        return valor

    @field_validator('correo_remitente', 'correo_respuesta_cliente', 'nombre_remitente', 'descripcion_pqrf')
    @classmethod
    def no_vacio(cls, valor: str) -> str:
        valor = valor.strip()
        if not valor:
            raise ValueError('Este campo no puede estar vacío.')
        return valor

    @field_validator('correo_remitente', 'correo_respuesta_cliente')
    @classmethod
    def correo_valido(cls, valor: str) -> str:
        if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', valor):
            raise ValueError('Correo electrónico no válido.')
        return valor


def _puede_crear_pqrf(db: Session, usuario_id: UUID) -> bool:
    """Responsables activos y colaboradores expresamente autorizados para crear PQRF."""
    return db.execute(text('''
        SELECT 1
        FROM public."Usuario" u
        WHERE u."IdUsuario" = :usuario
          AND UPPER(TRIM(COALESCE(u."HashEstado", ''))) = 'ACTIVO'
          AND (
              EXISTS (
                  SELECT 1
                  FROM public."ResponsableProcesoPQRF" rp
                  JOIN public."ProcesoPQRF" p
                    ON p."IdProcesoPQRF" = rp."IdProcesoPQRF"
                  WHERE rp."IdUsuarioResponsable" = u."IdUsuario"
                    AND p."Activo" = TRUE
              )
              OR u."IdUsuario" IN (
                  :sandra, :sandra_qa, :derly, :edilma, :diyer, :olga, :alix
              )
              OR u."IdUsuario" = :william
              OR EXISTS (
                  SELECT 1
                  FROM public."UsuarioPermiso" up
                  JOIN public."Permiso" per ON per."IdPermiso" = up."IdPermiso"
                  WHERE up."IdUsuario" = u."IdUsuario"
                    AND up."Activo" = TRUE
                    AND per."Activo" = TRUE
                    AND per."Codigo" = 'PQRF_CREAR'
              )
              OR (
                  u."IdUsuario" IN (:victoria_qa, :victoria_prod)
                  AND EXISTS (
                      SELECT 1
                      FROM public."UsuarioRoles" ur
                      JOIN public."Roles" r ON r."IdRol" = ur."IdRol"
                      WHERE ur."IdUsuario" = u."IdUsuario"
                        AND UPPER(TRIM(r."NombreRol")) = 'COMERCIAL'
                  )
              )
          )
        LIMIT 1
    '''), {
        "usuario": usuario_id,
        "william": UUID("510972b7-94ad-4290-b038-8ff16b8f0bf1"),
        "victoria_qa": UUID("03ade084-3706-4fc2-80b9-fa31698ee356"),
        "victoria_prod": UUID("e4836180-ec91-4c3f-b177-741744824ce3"),
        "sandra": UUID("ae84bc57-9f41-4be0-b66c-cc477af37638"),
        "sandra_qa": UUID("1e964955-2419-4d56-9fd8-a5696d8d2272"),
        "derly": UUID("b37d6662-8ad5-43c1-b289-e52a86de3b97"),
        "edilma": UUID("63813ad7-1878-4816-a4bf-59ba8504dbba"),
        "diyer": UUID("0fbe3a01-a017-42dd-9c40-8acfc28ea72b"),
        "olga": UUID("63b038ce-d2e1-4b89-bb95-07762e1f357d"),
        "alix": UUID("14cdf40b-804d-49c5-8d3c-9432df5b2b2c"),
    }).scalar_one_or_none() is not None


@router.get("/permisos")
def permisos_pqrf(
    db: Session = Depends(get_db),
    current: dict = Depends(get_current_user),
):
    _validar_acceso(db, current)
    return {"puede_crear": _puede_crear_pqrf(db, _usuario_actual_pqrf(current))}


@router.post('', status_code=status.HTTP_201_CREATED)
def registrar_pqrf(
    datos: CrearPQRF,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current: dict = Depends(get_current_user),
):
    _validar_acceso(db, current)
    try:
        id_registrador = UUID(str(current['usuario'].IdUsuario))
    except (KeyError, AttributeError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=401, detail='Sesión sin usuario válido.') from exc

    if not _puede_crear_pqrf(db, id_registrador):
        raise HTTPException(status_code=403, detail="No tiene autorización para registrar nuevas PQRF.")

    catalogos = (
        ('TipoPQRF', 'IdTipoPQRF', datos.id_tipo_pqrf, 'Tipo de PQRF'),
        ('ProcesoPQRF', 'IdProcesoPQRF', datos.id_proceso_pqrf, 'Proceso'),
        ('CorreoPQRF', 'IdCorreoPQRF', datos.id_correo_pqrf, 'Correo destinatario'),
        ('Cliente', 'IdCliente', datos.id_cliente, 'Cliente'),
    )
    for tabla, columna, identificador, etiqueta in catalogos:
        existe = db.execute(
            text(f'SELECT 1 FROM public."{tabla}" WHERE "{columna}" = :id AND "Activo" = TRUE'),
            {'id': identificador},
        ).scalar_one_or_none()
        if existe is None:
            raise HTTPException(status_code=422, detail=f'{etiqueta} no existe o está inactivo.')

    # Validar en el servidor la correspondencia proceso-correo parametrizada.
    # No confiar únicamente en la selección automática del frontend.
    correo_configurado = db.execute(text('''
        SELECT p."IdCorreoPQRF"
        FROM public."ProcesoPQRF" p
        JOIN public."CorreoPQRF" c ON c."IdCorreoPQRF" = p."IdCorreoPQRF"
        WHERE p."IdProcesoPQRF" = :proceso
          AND p."Activo" = TRUE AND c."Activo" = TRUE
    '''), {'proceso': datos.id_proceso_pqrf}).scalar_one_or_none()
    if correo_configurado is None:
        raise HTTPException(status_code=409, detail='El proceso no tiene un correo activo configurado.')
    if datos.id_correo_pqrf != correo_configurado:
        raise HTTPException(status_code=422, detail='El correo destinatario no corresponde al proceso seleccionado.')

    # La asignación inicial se determina exclusivamente por el proceso elegido.
    # No se acepta un responsable arbitrario enviado por el cliente.
    if datos.id_usuario_responsable is not None:
        raise HTTPException(status_code=422, detail='El responsable se asigna automáticamente según el proceso.')
    responsable_proceso = db.execute(text('''
        SELECT r."IdUsuarioResponsable"
        FROM public."ResponsableProcesoPQRF" r
        JOIN public."Usuario" u ON u."IdUsuario" = r."IdUsuarioResponsable"
        WHERE r."IdProcesoPQRF" = :proceso
          AND UPPER(TRIM(COALESCE(u."HashEstado", ''))) = 'ACTIVO'
    '''), {'proceso': datos.id_proceso_pqrf}).scalar_one_or_none()
    # Evita registrar solicitudes sin destino gestionable por error de parametrización.
    if responsable_proceso is None:
        raise HTTPException(status_code=409, detail='El proceso no tiene un responsable activo configurado.')
    # La notificación inicial se dirige al correo elegido manualmente en el formulario.
    # La asignación de gestión continúa correspondiendo al responsable del proceso.
    correo_seleccionado = db.execute(text('''
        SELECT "Correo" FROM public."CorreoPQRF"
        WHERE "IdCorreoPQRF" = :id AND "Activo" = TRUE
    '''), {"id": datos.id_correo_pqrf}).scalar_one_or_none()
    if not correo_seleccionado:
        raise HTTPException(status_code=422, detail="El correo destinatario no existe o está inactivo.")
    destinatario_inicial = {"nombre": "equipo destinatario", "correo": correo_seleccionado}


    try:
        id_pqrf = db.execute(text('''
            INSERT INTO public."PQRF" (
                "IdTipoPQRF", "CorreoRemitente", "CorreoRespuestaCliente", "NombreRemitente",
                "IdCliente", "DescripcionPQRF", "IdProcesoPQRF",
                "IdCorreoPQRF", "IdUsuarioRegistro", "IdUsuarioResponsable", "Estado", "FechaPQRF"
            ) VALUES (
                :tipo, :correo, :correo_respuesta, :nombre, :cliente, :descripcion,
                :proceso, :destinatario, :registrador, :responsable, 'ABIERTA', :fecha_pqrf
            ) RETURNING "IdPQRF"
        '''), {
            'fecha_pqrf': datos.fecha_pqrf,
            'tipo': datos.id_tipo_pqrf,
            'correo': datos.correo_remitente,
            'correo_respuesta': datos.correo_respuesta_cliente,
            'nombre': datos.nombre_remitente,
            'cliente': datos.id_cliente,
            'descripcion': datos.descripcion_pqrf,
            'proceso': datos.id_proceso_pqrf,
            'destinatario': datos.id_correo_pqrf,
            'registrador': id_registrador,
            'responsable': responsable_proceso,
        }).scalar_one()

        db.execute(text('''
            INSERT INTO public."HistorialPQRF" (
                "IdPQRF", "IdUsuario", "TipoMovimiento",
                "EstadoAnterior", "EstadoNuevo", "Observacion"
            ) VALUES (
                :pqrf, :usuario, 'CREACION', NULL, 'ABIERTA',
                'Registro inicial de PQRF'
            )
        '''), {'pqrf': id_pqrf, 'usuario': id_registrador})
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail='Conflicto con una restricción de la base de datos.') from exc
    except Exception:
        db.rollback()
        raise

    _programar_correo_pqrf(
        background_tasks, id_pqrf, destinatario_inicial,
        f"Nueva PQRF registrada - N.º {id_pqrf}",
        f"Se ha registrado la PQRF N.º {id_pqrf}, dirigida a este correo según la selección del formulario.\n"
        "Ingresa al aplicativo La Perfección, módulo PQRF, para consultar el caso.",
    )

    return {
        'id': id_pqrf,
        'estado': 'ABIERTA',
        'id_usuario_responsable': str(responsable_proceso),
        'asignacion_pendiente': False,
        'mensaje': 'PQRF registrada correctamente.',
    }

# Fase 3: consultas personales. El usuario se obtiene únicamente de la sesión.
def _usuario_actual_pqrf(current: dict) -> UUID:
    try:
        return UUID(str(current["usuario"].IdUsuario))
    except (KeyError, AttributeError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=401, detail="Sesión sin usuario válido.") from exc


_CONSULTA_PERSONAL_PQRF = """
    SELECT
        p."IdPQRF" AS id,
        p."FechaPQRF" AS fecha_pqrf,
        p."Estado" AS estado,
        p."NombreRemitente" AS nombre_remitente,
        p."CorreoRemitente" AS correo_remitente,
        p."CorreoRespuestaCliente" AS correo_respuesta_cliente,
        p."DescripcionPQRF" AS descripcion_pqrf,
        p."IdCliente" AS id_cliente,
        p."OrigenPQRF" AS origen_pqrf,
        p."IdTipoPQRF" AS id_tipo_pqrf,
        p."IdProcesoPQRF" AS id_proceso_pqrf,
        p."IdCorreoPQRF" AS id_correo_pqrf,
        p."IdUsuarioRegistro" AS id_usuario_registro,
        p."IdUsuarioResponsable" AS id_usuario_responsable,
  (SELECT MIN(g."FechaGestion") FROM public."GestionPQRF" g
   WHERE g."IdPQRF" = p."IdPQRF") AS fecha_primera_respuesta,
        p."FechaCreacion" AS fecha_creacion,
        p."FechaActualizacion" AS fecha_actualizacion,
        TRIM(REPLACE(REPLACE(COALESCE(c."Nombre", p."NombreClienteExterno"), CHR(13), ' '), CHR(10), ' ')) AS cliente,
        t."NombreTipo" AS tipo_pqrf,
        pr."NombreProceso" AS proceso,
        co."Correo" AS correo_destinatario,
        ur."NombreUsuario" AS usuario_registro,
        ua."NombreUsuario" AS usuario_responsable,
        EXISTS (
            SELECT 1 FROM public."ResponsableProcesoPQRF" rp
            WHERE rp."IdProcesoPQRF" = p."IdProcesoPQRF"
              AND rp."IdUsuarioResponsable" = :usuario
        ) AS es_gerente_proceso,
        (p."Estado" = 'ABIERTA' AND p."IdUsuarioResponsable" = :usuario
         AND EXISTS (SELECT 1 FROM public."ResponsableProcesoPQRF" rp
                     WHERE rp."IdProcesoPQRF" = p."IdProcesoPQRF"
                       AND rp."IdUsuarioResponsable" <> :usuario)) AS puede_rechazar_asignacion
    FROM public."PQRF" p
    LEFT JOIN public."Cliente" c ON c."IdCliente" = p."IdCliente"
    JOIN public."TipoPQRF" t ON t."IdTipoPQRF" = p."IdTipoPQRF"
    JOIN public."ProcesoPQRF" pr ON pr."IdProcesoPQRF" = p."IdProcesoPQRF"
    JOIN public."CorreoPQRF" co ON co."IdCorreoPQRF" = p."IdCorreoPQRF"
    JOIN public."Usuario" ur ON ur."IdUsuario" = p."IdUsuarioRegistro"
    LEFT JOIN public."Usuario" ua ON ua."IdUsuario" = p."IdUsuarioResponsable"
    WHERE p."Activo" = TRUE AND ({filtro})
    ORDER BY p."FechaCreacion" DESC, p."IdPQRF" DESC
    LIMIT :limite OFFSET :desplazamiento
"""


def _consultar_pqrf_personales(
    db: Session, campo: str, usuario: UUID, limite: int, desplazamiento: int
):
    # Lista blanca: nunca se interpolan columnas enviadas por el frontend.
    filtros = {
        "registradas": 'p."IdUsuarioRegistro" = :usuario',
        "asignadas": 'p."IdUsuarioResponsable" = :usuario',
        "delegadas": '''EXISTS (
            SELECT 1 FROM public."HistorialPQRF" hd
            WHERE hd."IdPQRF" = p."IdPQRF"
              AND hd."TipoMovimiento" = 'REASIGNACION'
              AND (hd."IdUsuario" = :usuario
                   OR hd."Observacion" LIKE 'Reasignación administrativa SuperAdmin.%')
        ) AND EXISTS (
            SELECT 1 FROM public."ResponsableProcesoPQRF" rp
            WHERE rp."IdProcesoPQRF" = p."IdProcesoPQRF"
              AND rp."IdUsuarioResponsable" = :usuario
        )''', 
    }
    if campo not in filtros:
        raise ValueError("Tipo de consulta PQRF no permitido.")
    filas = db.execute(
        text(_CONSULTA_PERSONAL_PQRF.format(filtro=filtros[campo])),
        {"usuario": usuario, "limite": limite, "desplazamiento": desplazamiento},
    ).mappings().all()
    return [
        {
            **dict(fila),
            "id_usuario_registro": str(fila["id_usuario_registro"]),
            "id_usuario_responsable": (
                str(fila["id_usuario_responsable"])
                if fila["id_usuario_responsable"] is not None else None
            ),
        }
        for fila in filas
    ]


@router.get("/mis-registradas")
def mis_pqrf_registradas(
    limite: int = 50,
    desplazamiento: int = 0,
    db: Session = Depends(get_db),
    current: dict = Depends(get_current_user),
):
    _validar_acceso(db, current)
    if not 1 <= limite <= 100 or desplazamiento < 0:
        raise HTTPException(status_code=422, detail="Paginación no válida.")
    return _consultar_pqrf_personales(
        db, "registradas", _usuario_actual_pqrf(current), limite, desplazamiento
    )



# Contador personal para el menú lateral. Solo PQRF abiertas y asignadas al usuario autenticado.
@router.get("/pendientes/contador")
def contador_pqrf_pendientes(
    db: Session = Depends(get_db),
    current: dict = Depends(get_current_user),
):
    _validar_acceso(db, current)
    usuario = _usuario_actual_pqrf(current)
    total = db.execute(text("""
        SELECT COUNT(*)
        FROM public."PQRF"
        WHERE "IdUsuarioResponsable" = :usuario
          AND "Estado" = 'ABIERTA'
          AND "Activo" = TRUE
    """), {"usuario": usuario}).scalar_one()
    return {"pendientes": int(total)}


@router.get("/mis-asignadas")
def mis_pqrf_asignadas(
    limite: int = 50,
    desplazamiento: int = 0,
    db: Session = Depends(get_db),
    current: dict = Depends(get_current_user),
):
    _validar_acceso(db, current)
    if not 1 <= limite <= 100 or desplazamiento < 0:
        raise HTTPException(status_code=422, detail="Paginación no válida.")
    return _consultar_pqrf_personales(
        db, "asignadas", _usuario_actual_pqrf(current), limite, desplazamiento
    )

@router.get("/mis-delegadas")
def mis_pqrf_delegadas(
    limite: int = 50,
    desplazamiento: int = 0,
    db: Session = Depends(get_db),
    current: dict = Depends(get_current_user),
):
    _validar_acceso(db, current)
    if not 1 <= limite <= 100 or desplazamiento < 0:
        raise HTTPException(status_code=422, detail="Paginación no válida.")
    return _consultar_pqrf_personales(
        db, "delegadas", _usuario_actual_pqrf(current), limite, desplazamiento
    )


# Fase 3B: reasignación por el gerente configurado del proceso.
class ReasignarPQRF(BaseModel):
    id_usuario_destino: UUID
    motivo: str = Field(min_length=5, max_length=1000)

    @field_validator("motivo")
    @classmethod
    def validar_motivo(cls, valor: str) -> str:
        valor = valor.strip()
        if len(valor) < 5:
            raise ValueError("Indique un motivo de al menos cinco caracteres.")
        return valor


@router.post("/{id_pqrf}/reasignar")
def reasignar_pqrf(
    id_pqrf: int,
    datos: ReasignarPQRF,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current: dict = Depends(get_current_user),
):
    """Solo el gerente del proceso reasigna PQRF abiertas; conserva historial."""
    _validar_acceso(db, current)
    usuario = _usuario_actual_pqrf(current)
    if id_pqrf <= 0:
        raise HTTPException(status_code=422, detail="Identificador de PQRF no válido.")

    try:
        pqrf = db.execute(text('''
            SELECT "Estado" AS estado, "IdProcesoPQRF" AS proceso,
                   "IdUsuarioResponsable" AS responsable
            FROM public."PQRF" WHERE "IdPQRF" = :id AND "Activo" = TRUE FOR UPDATE
        '''), {"id": id_pqrf}).mappings().first()
        if pqrf is None:
            raise HTTPException(status_code=404, detail="PQRF no encontrada.")
        if pqrf["estado"] != "ABIERTA":
            raise HTTPException(status_code=409, detail="Solo se pueden reasignar PQRF ABIERTAS.")

        gerente = db.execute(text('''
            SELECT "IdUsuarioResponsable" FROM public."ResponsableProcesoPQRF"
            WHERE "IdProcesoPQRF" = :proceso
        '''), {"proceso": pqrf["proceso"]}).scalar_one_or_none()
        if gerente is None or gerente != usuario:
            raise HTTPException(status_code=403, detail="Solo el gerente configurado del proceso puede reasignar esta PQRF.")
        if pqrf["responsable"] == datos.id_usuario_destino:
            raise HTTPException(status_code=409, detail="La PQRF ya está asignada a ese usuario.")

        destino = db.execute(text('''
            SELECT "NombreUsuario" AS nombre, "CorreoCorporativo" AS correo FROM public."Usuario"
            WHERE "IdUsuario" = :usuario
              AND UPPER(TRIM(COALESCE("HashEstado", ''))) = 'ACTIVO'
        '''), {"usuario": datos.id_usuario_destino}).mappings().first()
        if destino is None:
            raise HTTPException(status_code=422, detail="El usuario de destino no existe o está inactivo.")

        anterior = None
        if pqrf["responsable"] is not None:
            anterior = db.execute(text('''
                SELECT "NombreUsuario" FROM public."Usuario"
                WHERE "IdUsuario" = :usuario
            '''), {"usuario": pqrf["responsable"]}).scalar_one_or_none()

        db.execute(text('''
            UPDATE public."PQRF"
            SET "IdUsuarioResponsable" = :destino,
                "FechaActualizacion" = CURRENT_TIMESTAMP
            WHERE "IdPQRF" = :id
        '''), {"id": id_pqrf, "destino": datos.id_usuario_destino})

        observacion = (
            f"Reasignación de {anterior or 'SIN RESPONSABLE'} "
            f"a {destino['nombre']}. Motivo: {datos.motivo}"
        )
        db.execute(text('''
            INSERT INTO public."HistorialPQRF" (
                "IdPQRF", "IdUsuario", "TipoMovimiento",
                "EstadoAnterior", "EstadoNuevo", "Observacion"
            ) VALUES (:id, :usuario, 'REASIGNACION', 'ABIERTA', 'ABIERTA', :observacion)
        '''), {"id": id_pqrf, "usuario": usuario, "observacion": observacion})
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Restricción de base de datos al reasignar. Verifique TipoMovimiento.") from exc
    except Exception:
        db.rollback()
        raise

    _programar_correo_pqrf(
        background_tasks, id_pqrf, dict(destino),
        f"PQRF reasignada a tu cargo - N.º {id_pqrf}",
        f"Se te ha reasignado la PQRF N.º {id_pqrf}.\n"
        f"Motivo de la asignación: {datos.motivo}\n"
        "Consulta el caso en el módulo PQRF del aplicativo.",
    )

    return {
        "id": id_pqrf, "estado": "ABIERTA",
        "id_usuario_responsable": str(datos.id_usuario_destino),
        "usuario_responsable": destino["nombre"],
        "mensaje": "PQRF reasignada correctamente.",
    }


# Rechazo de asignación: devolución transaccional al gerente del proceso.
class RechazarAsignacionPQRF(BaseModel):
    motivo: str = Field(min_length=5, max_length=1000)

    @field_validator("motivo")
    @classmethod
    def validar_motivo_rechazo(cls, valor: str) -> str:
        valor = valor.strip()
        if len(valor) < 5:
            raise ValueError("Indique un motivo de al menos cinco caracteres.")
        return valor


@router.post("/{id_pqrf}/rechazar-asignacion")
def rechazar_asignacion_pqrf(
    id_pqrf: int,
    datos: RechazarAsignacionPQRF,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current: dict = Depends(get_current_user),
):
    _validar_acceso(db, current)
    usuario = _usuario_actual_pqrf(current)
    if id_pqrf <= 0:
        raise HTTPException(status_code=422, detail="Identificador de PQRF no válido.")
    try:
        pqrf = db.execute(text('''
            SELECT "Estado" AS estado, "IdProcesoPQRF" AS proceso,
                   "IdUsuarioResponsable" AS responsable
            FROM public."PQRF" WHERE "IdPQRF" = :id AND "Activo" = TRUE FOR UPDATE
        '''), {"id": id_pqrf}).mappings().first()
        if pqrf is None:
            raise HTTPException(status_code=404, detail="PQRF no encontrada.")
        if pqrf["estado"] != "ABIERTA":
            raise HTTPException(status_code=409, detail="Solo se pueden rechazar asignaciones de PQRF ABIERTAS.")
        if pqrf["responsable"] != usuario:
            raise HTTPException(status_code=403, detail="Solo el colaborador actualmente asignado puede rechazar la asignación.")
        gerente = db.execute(text('''
            SELECT r."IdUsuarioResponsable" AS id, u."NombreUsuario" AS nombre,
                   u."CorreoCorporativo" AS correo
            FROM public."ResponsableProcesoPQRF" r
            JOIN public."Usuario" u ON u."IdUsuario" = r."IdUsuarioResponsable"
            WHERE r."IdProcesoPQRF" = :proceso
              AND UPPER(TRIM(COALESCE(u."HashEstado", ''))) = 'ACTIVO'
        '''), {"proceso": pqrf["proceso"]}).mappings().first()
        if gerente is None:
            raise HTTPException(status_code=409, detail="No existe un gerente activo configurado para este proceso.")
        if gerente["id"] == usuario:
            raise HTTPException(status_code=403, detail="El gerente no puede rechazar su propia asignación; debe reasignarla.")
        colaborador = db.execute(text('''
            SELECT "NombreUsuario" FROM public."Usuario" WHERE "IdUsuario" = :usuario
        '''), {"usuario": usuario}).scalar_one_or_none()
        db.execute(text('''
            UPDATE public."PQRF"
            SET "IdUsuarioResponsable" = :gerente, "FechaActualizacion" = CURRENT_TIMESTAMP
            WHERE "IdPQRF" = :id
        '''), {"gerente": gerente["id"], "id": id_pqrf})
        db.execute(text('''
            INSERT INTO public."HistorialPQRF" (
                "IdPQRF", "IdUsuario", "TipoMovimiento", "EstadoAnterior", "EstadoNuevo", "Observacion"
            ) VALUES (:id, :usuario, 'RECHAZO_ASIGNACION', 'ABIERTA', 'ABIERTA', :observacion)
        '''), {
            "id": id_pqrf, "usuario": usuario,
            "observacion": f"Asignación rechazada por {colaborador or 'COLABORADOR'} y devuelta a {gerente['nombre']}. Motivo: {datos.motivo}",
        })
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Restricción de base de datos al rechazar. Verifique TipoMovimiento en QA.") from exc
    except Exception:
        db.rollback()
        raise
    _programar_correo_pqrf(
        background_tasks, id_pqrf, dict(gerente),
        f"Asignación de PQRF rechazada - N.º {id_pqrf}",
        f"La asignación de la PQRF N.º {id_pqrf} fue rechazada por "
        f"{colaborador or 'el colaborador'} y devuelta a tu gestión.\n"
        f"Motivo del rechazo: {datos.motivo}\n"
        "Ingresa al aplicativo para revisar y reasignar el caso.",
    )

    return {
        "id": id_pqrf, "estado": "ABIERTA",
        "id_usuario_responsable": str(gerente["id"]),
        "usuario_responsable": gerente["nombre"],
        "mensaje": "Asignación rechazada y devuelta automáticamente al gerente.",
    }


# Fase 4: respuesta del responsable asignado, con trazabilidad transaccional.
class ResponderPQRF(BaseModel):
    analisis_gestion: str = Field(min_length=1, max_length=20000)
    respuesta_pqrf: str = Field(min_length=1, max_length=20000)
    acciones_realizadas: str | None = Field(default=None, max_length=20000)

    @field_validator("analisis_gestion", "respuesta_pqrf")
    @classmethod
    def validar_texto_obligatorio(cls, valor: str) -> str:
        valor = valor.strip()
        if not valor:
            raise ValueError("Este campo no puede estar vacío.")
        return valor

    @field_validator("acciones_realizadas")
    @classmethod
    def limpiar_acciones(cls, valor: str | None) -> str | None:
        return valor.strip() or None if valor is not None else None


@router.post("/{id_pqrf}/responder")
async def responder_pqrf(
    id_pqrf: int,
    analisis_gestion: str = Form(default=""),
    respuesta_pqrf: str = Form(default=""),
    costo_reclamo: str | None = Form(default=None),
    evidencia: UploadFile | None = File(default=None),
    db: Session = Depends(get_db),
    current: dict = Depends(get_current_user),
):
    _validar_acceso(db, current)
    usuario = _usuario_actual_pqrf(current)
    if id_pqrf <= 0:
        raise HTTPException(status_code=422, detail="Identificador de PQRF no válido.")

    try:
        # Bloqueo de fila para impedir dos respuestas simultáneas.
        pqrf = db.execute(text('''
            SELECT p."Estado" AS estado,
                   p."IdUsuarioResponsable" AS responsable,
                   p."OrigenPQRF" AS origen,
                   p."IdProcesoPQRF" AS proceso,
                   UPPER(TRIM(t."NombreTipo")) AS tipo
            FROM public."PQRF" p
            JOIN public."TipoPQRF" t ON t."IdTipoPQRF" = p."IdTipoPQRF"
            WHERE p."IdPQRF" = :id AND p."Activo" = TRUE
            FOR UPDATE
        '''), {"id": id_pqrf}).mappings().first()

        if pqrf is None:
            raise HTTPException(status_code=404, detail="PQRF no encontrada.")
        if pqrf["responsable"] != usuario:
            raise HTTPException(status_code=403, detail="Solo el responsable asignado puede responder esta PQRF.")
        if pqrf["estado"] != "ABIERTA":
            raise HTTPException(status_code=409, detail="Solo se pueden responder PQRF en estado ABIERTA.")

        tipo = pqrf["tipo"]
        reclamo = tipo == "RECLAMO"
        felicitacion = tipo in ("FELICITACIÓN", "FELICITACION")
        if not analisis_gestion.strip() or not respuesta_pqrf.strip():
            raise HTTPException(status_code=422, detail="El análisis y la respuesta son obligatorios.")
        costo = None
        if reclamo:
            try:
                costo = Decimal(costo_reclamo or "")
                if not costo.is_finite() or costo < 0 or costo != costo.to_integral_value() or costo > Decimal("999999999999.99"):
                    raise ValueError()
            except (InvalidOperation, ValueError):
                raise HTTPException(status_code=422, detail="Indique un costo del reclamo válido en pesos colombianos.")
        if (reclamo or felicitacion) and (evidencia is None or not evidencia.filename):
            raise HTTPException(status_code=422, detail="Debe adjuntar evidencia para reclamos y felicitaciones.")
        contenido = None
        nombre_archivo = None
        tipo_archivo = None
        if evidencia is not None and evidencia.filename:
            nombre_archivo = evidencia.filename.rsplit("/", 1)[-1].rsplit("\\", 1)[-1][:200]
            extension = nombre_archivo.rsplit(".", 1)[-1].lower() if "." in nombre_archivo else ""
            if extension not in {"pdf", "png", "jpg", "jpeg", "doc", "docx"}:
                raise HTTPException(status_code=422, detail="Formato de evidencia no permitido.")
            contenido = await evidencia.read(10 * 1024 * 1024 + 1)
            if not contenido or len(contenido) > 10 * 1024 * 1024:
                raise HTTPException(status_code=422, detail="La evidencia debe tener entre 1 byte y 10 MB.")
            tipo_archivo = {"pdf": "application/pdf", "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "doc": "application/msword", "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}[extension]
        analisis_final = analisis_gestion.strip()
        respuesta_final = respuesta_pqrf.strip()

        id_gestion = db.execute(text('''
            INSERT INTO public."GestionPQRF" (
                "IdPQRF", "IdUsuarioGestion", "AnalisisGestion",
                "RespuestaPQRF", "AccionesRealizadas", "CostoReclamo",
                "EvidenciaNombre", "EvidenciaTipo", "EvidenciaContenido"
            ) VALUES (
                :id, :usuario, :analisis, :respuesta, :acciones, :costo,
                :nombre_archivo, :tipo_archivo, :contenido
            ) RETURNING "IdGestionPQRF"
        '''), {
            "id": id_pqrf,
            "usuario": usuario,
            "analisis": analisis_final,
            "respuesta": respuesta_final,
            "acciones": None,
            "costo": costo,
            "nombre_archivo": nombre_archivo,
            "tipo_archivo": tipo_archivo,
            "contenido": contenido,
        }).scalar_one()

        db.execute(text('''
            UPDATE public."PQRF"
            SET "Estado" = 'RESPONDIDA',
                "FechaActualizacion" = CURRENT_TIMESTAMP
            WHERE "IdPQRF" = :id
        '''), {"id": id_pqrf})

        db.execute(text('''
            INSERT INTO public."HistorialPQRF" (
                "IdPQRF", "IdUsuario", "TipoMovimiento",
                "EstadoAnterior", "EstadoNuevo", "Observacion"
            ) VALUES (
                :id, :usuario, 'RESPUESTA', 'ABIERTA', 'RESPONDIDA',
                'Respuesta registrada por el responsable asignado'
            )
        '''), {"id": id_pqrf, "usuario": usuario})
        # La respuesta externa regresa a Calidad para revisión y cierre.
        # El aviso queda en la cola, no se envía directamente al cliente.
        if pqrf["origen"] == "EXTERNA":
            if pqrf["proceso"] != _PROCESO_CALIDAD_PQRF:
                raise HTTPException(status_code=409, detail="La PQR externa no pertenece al proceso de Calidad.")
            calidad = db.execute(text('''
                SELECT r."IdUsuarioResponsable" AS id, c."Correo" AS correo
                FROM public."ResponsableProcesoPQRF" r
                JOIN public."ProcesoPQRF" p ON p."IdProcesoPQRF" = r."IdProcesoPQRF"
                JOIN public."CorreoPQRF" c ON c."IdCorreoPQRF" = p."IdCorreoPQRF"
                JOIN public."Usuario" u ON u."IdUsuario" = r."IdUsuarioResponsable"
                WHERE r."IdProcesoPQRF" = :proceso AND p."Activo" = TRUE
                  AND c."Activo" = TRUE
                  AND UPPER(TRIM(COALESCE(u."HashEstado", ''))) = 'ACTIVO'
                LIMIT 1
            '''), {"proceso": _PROCESO_CALIDAD_PQRF}).mappings().first()
            if not calidad or not calidad["correo"]:
                raise HTTPException(status_code=409, detail="Calidad no tiene responsable y correo activos.")
            # No cambiar el responsable actual: conserva la trazabilidad de quien respondió.
            # El gerente de Calidad puede ver la respuesta en /mis-delegadas.
            db.execute(text('''
                INSERT INTO public."NotificacionPQRF"
                    ("IdPQRF", "TipoNotificacion", "CorreoDestino", "Asunto", "Cuerpo")
                VALUES (:id, :tipo, :correo, :asunto, :cuerpo)
            '''), {
                "id": id_pqrf, "tipo": _TIPO_RESPUESTA_CALIDAD,
                "correo": calidad["correo"],
                "asunto": f"PQR N.º {id_pqrf} respondida - pendiente revisión de Calidad",
                "cuerpo": (f"La PQR externa N.º {id_pqrf} fue respondida por el área asignada.\n"
                           "Ingrese al aplicativo, revise la gestión y cierre la PQR cuando corresponda."),
            })
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Conflicto con una restricción de la base de datos.") from exc
    except Exception:
        db.rollback()
        raise

    return {
        "id": id_pqrf,
        "id_gestion": id_gestion,
        "estado": "RESPONDIDA",
        "mensaje": "PQRF respondida correctamente.",
    }

# Fase 5: consulta de respuesta, trazabilidad y cierre por quien registró la PQRF.
def _pqrf_visible_para_usuario(db: Session, id_pqrf: int, usuario: UUID):
    if id_pqrf <= 0:
        raise HTTPException(status_code=422, detail="Identificador de PQRF no válido.")
    pqrf = db.execute(text('''
        SELECT "IdPQRF" AS id, "Estado" AS estado,
               "IdUsuarioRegistro" AS registrador,
               "IdUsuarioResponsable" AS responsable
        FROM public."PQRF"
        WHERE "IdPQRF" = :id AND "Activo" = TRUE
    '''), {"id": id_pqrf}).mappings().first()
    if pqrf is None:
        raise HTTPException(status_code=404, detail="PQRF no encontrada.")
    if usuario not in (pqrf["registrador"], pqrf["responsable"]):
        delegado = db.execute(text('''
            SELECT 1
            FROM public."PQRF" p
            JOIN public."ResponsableProcesoPQRF" rp
              ON rp."IdProcesoPQRF" = p."IdProcesoPQRF"
             AND rp."IdUsuarioResponsable" = :usuario
            WHERE p."IdPQRF" = :id
              AND EXISTS (
                SELECT 1 FROM public."HistorialPQRF" h
                WHERE h."IdPQRF" = p."IdPQRF"
                  AND h."TipoMovimiento" = 'REASIGNACION'
                  AND (h."IdUsuario" = :usuario
                       OR h."Observacion" LIKE 'Reasignación administrativa SuperAdmin.%')
              )
        '''), {"id": id_pqrf, "usuario": usuario}).scalar_one_or_none()
        if delegado is None:
            raise HTTPException(status_code=403, detail="No tiene acceso a esta PQRF.")
    return pqrf


# Evidencias iniciales opcionales. Independientes de GestionPQRF y de sus reglas.
# Configurar PQRF_ADJUNTOS_DIR en una carpeta PRIVADA y persistente del servidor.
_PQRF_EXT = {"pdf", "png", "jpg", "jpeg", "gif", "webp", "bmp", "doc", "docx", "xls", "xlsx", "csv", "txt", "ppt", "pptx", "mp3", "wav", "ogg", "m4a", "mp4", "mov", "avi", "webm", "zip"}
_PQRF_MAX_ARCHIVOS = 10
_PQRF_MAX_BYTES = 50 * 1024 * 1024  # Por archivo; evita cargas ilimitadas.
_PQRF_MAX_TOTAL = 100 * 1024 * 1024


def _directorio_adjuntos_pqrf(db: Session) -> Path:
    """Mismo almacenamiento privado usado por SNC, separado por ambiente."""
    nombre_bd = db.execute(text("SELECT current_database()")).scalar_one()
    if nombre_bd == "LA_PERFECCION_QA":
        base = os.getenv("SNC_STORAGE_ROOT_QA") or os.getenv("SNC_STORAGE_ROOT") or "C:/LaPerfeccionStorage/calidad/qa/snc"
        raiz = Path(base).expanduser().resolve().parent / "pqrf"
    else:
        # Solo bases autorizadas por _validar_acceso pueden llegar aquí.
        base = os.getenv("SNC_STORAGE_ROOT_PROD") or "C:/LaPerfeccionStorage/calidad/prod/snc"
        raiz = Path(base).expanduser().resolve().parent / "pqrf"
    raiz.mkdir(parents=True, exist_ok=True)
    return raiz


@router.get("/{id_pqrf}/adjuntos")
def listar_adjuntos_pqrf(id_pqrf: int, db: Session = Depends(get_db), current: dict = Depends(get_current_user)):
    _validar_acceso(db, current)
    _pqrf_visible_para_usuario(db, id_pqrf, _usuario_actual_pqrf(current))
    filas = db.execute(text('''SELECT "IdAdjuntoPQRF" AS id, "NombreOriginal" AS nombre,
        "TipoMime" AS tipo, "TamanoBytes" AS tamano, "FechaCreacion" AS fecha
        FROM public."PQRFAdjunto" WHERE "IdPQRF" = :id AND "Activo" = TRUE
        ORDER BY "IdAdjuntoPQRF"'''), {"id": id_pqrf}).mappings().all()
    return [dict(f) for f in filas]


@router.post("/{id_pqrf}/adjuntos", status_code=201)
async def cargar_adjuntos_pqrf(id_pqrf: int, archivos: list[UploadFile] = File(...),
                              db: Session = Depends(get_db), current: dict = Depends(get_current_user)):
    _validar_acceso(db, current)
    usuario = _usuario_actual_pqrf(current)
    pqrf = _pqrf_visible_para_usuario(db, id_pqrf, usuario)
    if pqrf["registrador"] != usuario or pqrf["estado"] != "ABIERTA":
        raise HTTPException(status_code=403, detail="Solo quien registró la PQRF puede agregar evidencias mientras esté ABIERTA.")
    if not 1 <= len(archivos) <= _PQRF_MAX_ARCHIVOS:
        raise HTTPException(status_code=422, detail="Seleccione entre 1 y 10 archivos por carga.")
    existentes = db.execute(text('''SELECT COUNT(*) FROM public."PQRFAdjunto"
        WHERE "IdPQRF" = :id AND "Activo" = TRUE'''), {"id": id_pqrf}).scalar_one()
    if existentes + len(archivos) > _PQRF_MAX_ARCHIVOS:
        raise HTTPException(status_code=422, detail="La PQRF permite máximo 10 evidencias activas.")
    # Validar TODOS los archivos antes de escribirlos en disco o BD.
    preparados = []
    total = 0
    for archivo in archivos:
        nombre = (archivo.filename or "").replace("\\", "/").split("/")[-1].strip()[:255]
        extension = nombre.rsplit(".", 1)[-1].lower() if "." in nombre else ""
        if not nombre or extension not in _PQRF_EXT:
            raise HTTPException(status_code=422, detail=f"Formato no permitido: {nombre or 'sin nombre'}.")
        contenido = await archivo.read(_PQRF_MAX_BYTES + 1)
        if not contenido or len(contenido) > _PQRF_MAX_BYTES:
            raise HTTPException(status_code=422, detail=f"Archivo vacío o mayor a 50 MB: {nombre}.")
        total += len(contenido)
        if total > _PQRF_MAX_TOTAL:
            raise HTTPException(status_code=422, detail="La carga supera 100 MB en total.")
        preparados.append((nombre, extension, contenido))
    carpeta = _directorio_adjuntos_pqrf(db) / str(id_pqrf)
    carpeta.mkdir(parents=True, exist_ok=True)
    escritos = []
    try:
        for nombre, extension, contenido in preparados:
            almacenado = f"{secrets.token_hex(20)}.{extension}"
            ruta = carpeta / almacenado
            # Exclusivo: no sobrescribe archivos existentes.
            with ruta.open("xb") as destino:
                destino.write(contenido)
            escritos.append(ruta)
            db.execute(text('''INSERT INTO public."PQRFAdjunto"
                ("IdPQRF", "NombreOriginal", "NombreAlmacenado", "RutaArchivo", "TipoMime",
                 "TamanoBytes", "IdUsuarioCarga", "Activo")
                VALUES (:id, :nombre, :almacenado, :ruta, :mime, :tamano, :usuario, TRUE)'''), {
                "id": id_pqrf, "nombre": nombre, "almacenado": almacenado,
                "ruta": str(ruta), "mime": mimetypes.guess_type(nombre)[0] or "application/octet-stream",
                "tamano": len(contenido), "usuario": usuario,
            })
        db.commit()
    except Exception:
        db.rollback()
        for ruta in escritos:
            ruta.unlink(missing_ok=True)
        raise
    return {"id_pqrf": id_pqrf, "archivos_cargados": len(escritos)}


@router.get("/{id_pqrf}/adjuntos/{id_adjunto}/archivo")
def descargar_adjunto_pqrf(id_pqrf: int, id_adjunto: int, db: Session = Depends(get_db),
                          current: dict = Depends(get_current_user)):
    _validar_acceso(db, current)
    _pqrf_visible_para_usuario(db, id_pqrf, _usuario_actual_pqrf(current))
    fila = db.execute(text('''SELECT "NombreOriginal" AS nombre, "RutaArchivo" AS ruta
        FROM public."PQRFAdjunto" WHERE "IdPQRF" = :id AND "IdAdjuntoPQRF" = :adjunto
        AND "Activo" = TRUE'''), {"id": id_pqrf, "adjunto": id_adjunto}).mappings().first()
    if not fila:
        raise HTTPException(status_code=404, detail="Adjunto no encontrado.")
    raiz = _directorio_adjuntos_pqrf(db)
    ruta = Path(fila["ruta"]).resolve()
    if not ruta.is_relative_to(raiz) or not ruta.is_file():
        raise HTTPException(status_code=404, detail="Archivo no disponible.")
    return FileResponse(str(ruta), media_type="application/octet-stream", filename=fila["nombre"])


@router.delete("/{id_pqrf}/adjuntos/{id_adjunto}")
def eliminar_adjunto_pqrf(id_pqrf: int, id_adjunto: int, db: Session = Depends(get_db),
                         current: dict = Depends(get_current_user)):
    _validar_acceso(db, current)
    usuario = _usuario_actual_pqrf(current)
    pqrf = _pqrf_visible_para_usuario(db, id_pqrf, usuario)
    if pqrf["registrador"] != usuario or pqrf["estado"] != "ABIERTA":
        raise HTTPException(status_code=403, detail="Solo el registrador puede quitar adjuntos de una PQRF ABIERTA.")
    resultado = db.execute(text('''UPDATE public."PQRFAdjunto" SET "Activo" = FALSE
        WHERE "IdPQRF" = :id AND "IdAdjuntoPQRF" = :adjunto AND "Activo" = TRUE'''),
        {"id": id_pqrf, "adjunto": id_adjunto})
    if resultado.rowcount == 0:
        db.rollback()
        raise HTTPException(status_code=404, detail="Adjunto no encontrado.")
    db.commit()
    return {"eliminado": True}


@router.get("/{id_pqrf}/respuesta")
def consultar_respuesta_pqrf(
    id_pqrf: int,
    db: Session = Depends(get_db),
    current: dict = Depends(get_current_user),
):
    _validar_acceso(db, current)
    usuario = _usuario_actual_pqrf(current)
    _pqrf_visible_para_usuario(db, id_pqrf, usuario)
    filas = db.execute(text('''
        SELECT g."IdGestionPQRF" AS id_gestion,
               g."IdPQRF" AS id_pqrf,
               g."IdUsuarioGestion" AS id_usuario_gestion,
               u."NombreUsuario" AS usuario_gestion,
               g."AnalisisGestion" AS analisis_gestion,
               g."RespuestaPQRF" AS respuesta_pqrf,
               g."AccionesRealizadas" AS acciones_realizadas,
               g."CostoReclamo" AS costo_reclamo,
               g."EvidenciaNombre" AS nombre_evidencia,
               (g."EvidenciaContenido" IS NOT NULL) AS tiene_evidencia,
               g."FechaGestion" AS fecha_gestion
        FROM public."GestionPQRF" g
        JOIN public."Usuario" u ON u."IdUsuario" = g."IdUsuarioGestion"
        WHERE g."IdPQRF" = :id
        ORDER BY g."FechaGestion" DESC, g."IdGestionPQRF" DESC
    '''), {"id": id_pqrf}).mappings().all()
    return [dict(fila) for fila in filas]


@router.get("/{id_pqrf}/gestiones/{id_gestion}/evidencia")
def descargar_evidencia_pqrf(
    id_pqrf: int, id_gestion: int,
    db: Session = Depends(get_db),
    current: dict = Depends(get_current_user),
):
    _validar_acceso(db, current)
    _pqrf_visible_para_usuario(db, id_pqrf, _usuario_actual_pqrf(current))
    archivo = db.execute(text('''SELECT "EvidenciaNombre" AS nombre,
        "EvidenciaTipo" AS tipo, "EvidenciaContenido" AS contenido
        FROM public."GestionPQRF"
        WHERE "IdPQRF" = :pqrf AND "IdGestionPQRF" = :gestion'''),
        {"pqrf": id_pqrf, "gestion": id_gestion}).mappings().first()
    if not archivo or archivo["contenido"] is None:
        raise HTTPException(status_code=404, detail="Evidencia no encontrada.")
    from urllib.parse import quote
    return Response(content=bytes(archivo["contenido"]), media_type=archivo["tipo"] or "application/octet-stream",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(archivo['nombre'] or 'evidencia')}"})


@router.get("/{id_pqrf}/historial")
def consultar_historial_pqrf(
    id_pqrf: int,
    db: Session = Depends(get_db),
    current: dict = Depends(get_current_user),
):
    _validar_acceso(db, current)
    usuario = _usuario_actual_pqrf(current)
    _pqrf_visible_para_usuario(db, id_pqrf, usuario)
    filas = db.execute(text('''
        SELECT h."IdHistorialPQRF" AS id_historial,
               h."IdPQRF" AS id_pqrf,
               h."IdUsuario" AS id_usuario,
               u."NombreUsuario" AS usuario,
               h."TipoMovimiento" AS tipo_movimiento,
               h."EstadoAnterior" AS estado_anterior,
               h."EstadoNuevo" AS estado_nuevo,
               h."Observacion" AS observacion,
               h."FechaMovimiento" AS fecha_movimiento
        FROM public."HistorialPQRF" h
        JOIN public."Usuario" u ON u."IdUsuario" = h."IdUsuario"
        WHERE h."IdPQRF" = :id
        ORDER BY h."FechaMovimiento" ASC, h."IdHistorialPQRF" ASC
    '''), {"id": id_pqrf}).mappings().all()
    return [dict(fila) for fila in filas]


@router.post("/{id_pqrf}/cerrar")
def cerrar_pqrf(
    id_pqrf: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current: dict = Depends(get_current_user),
):
    _validar_acceso(db, current)
    usuario = _usuario_actual_pqrf(current)
    if id_pqrf <= 0:
        raise HTTPException(status_code=422, detail="Identificador de PQRF no válido.")

    try:
        pqrf = db.execute(text('''
            SELECT p."Estado" AS estado, p."IdUsuarioRegistro" AS registrador,
                   p."OrigenPQRF" AS origen, p."IdProcesoPQRF" AS proceso,
                   p."CorreoRespuestaCliente" AS correo_cliente,
                   p."NombreRemitente" AS nombre_cliente,
                   t."NombreTipo" AS tipo_pqrf
            FROM public."PQRF" p
            JOIN public."TipoPQRF" t ON t."IdTipoPQRF" = p."IdTipoPQRF"
            WHERE p."IdPQRF" = :id AND p."Activo" = TRUE
            FOR UPDATE
        '''), {"id": id_pqrf}).mappings().first()
        if pqrf is None:
            raise HTTPException(status_code=404, detail="PQRF no encontrada.")
        es_externa = pqrf["origen"] == "EXTERNA"
        if es_externa:
            if pqrf["proceso"] != _PROCESO_CALIDAD_PQRF:
                raise HTTPException(status_code=409, detail="La PQR externa no pertenece al proceso de Calidad.")
            autorizado = db.execute(text('''
                SELECT 1 FROM public."ResponsableProcesoPQRF" r
                JOIN public."Usuario" u ON u."IdUsuario" = r."IdUsuarioResponsable"
                WHERE r."IdProcesoPQRF" = :proceso
                  AND r."IdUsuarioResponsable" = :usuario
                  AND UPPER(TRIM(COALESCE(u."HashEstado", ''))) = 'ACTIVO'
                LIMIT 1
            '''), {"proceso": _PROCESO_CALIDAD_PQRF, "usuario": usuario}).scalar_one_or_none()
            if autorizado is None:
                raise HTTPException(status_code=403, detail="Solo el responsable de Calidad puede cerrar PQR externas.")
        elif pqrf["registrador"] != usuario:
            raise HTTPException(status_code=403, detail="Solo el usuario que registró la PQRF puede cerrarla.")
        if pqrf["estado"] != "RESPONDIDA":
            raise HTTPException(
                status_code=409,
                detail="Solo se pueden cerrar PQRF en estado RESPONDIDA.",
            )
        gestion = db.execute(text('''
            SELECT "RespuestaPQRF" AS respuesta
            FROM public."GestionPQRF" WHERE "IdPQRF" = :id
            ORDER BY "FechaGestion" DESC, "IdGestionPQRF" DESC LIMIT 1
        '''), {"id": id_pqrf}).mappings().first()
        if gestion is None:
            raise HTTPException(status_code=409, detail="La PQRF no tiene una respuesta registrada.")

        db.execute(text('''
            UPDATE public."PQRF"
            SET "Estado" = 'CERRADA', "FechaActualizacion" = CURRENT_TIMESTAMP
            WHERE "IdPQRF" = :id
        '''), {"id": id_pqrf})
        db.execute(text('''
            INSERT INTO public."HistorialPQRF" (
                "IdPQRF", "IdUsuario", "TipoMovimiento",
                "EstadoAnterior", "EstadoNuevo", "Observacion"
            ) VALUES (
                :id, :usuario, 'CIERRE', 'RESPONDIDA', 'CERRADA',
                'Cierre de PQRF posterior a la respuesta del responsable'
            )
        '''), {"id": id_pqrf, "usuario": usuario})
        if es_externa:
            # El cierre y la notificación final se confirman en la misma transacción.
            # El despachador de NotificacionPQRF se encargará del SMTP y los reintentos.
            db.execute(text('''
                INSERT INTO public."NotificacionPQRF"
                    ("IdPQRF", "TipoNotificacion", "CorreoDestino", "Asunto", "Cuerpo")
                VALUES (:id, :tipo, :correo, :asunto, :cuerpo)
            '''), {
                "id": id_pqrf, "tipo": _TIPO_RESPUESTA_CLIENTE,
                "correo": pqrf["correo_cliente"],
                "asunto": f"Respuesta final a su {pqrf['tipo_pqrf']} - PQR N.º {id_pqrf}",
                "cuerpo": (f"Estimado(a) {pqrf['nombre_cliente'] or 'cliente'}:\n\n"
                           f"Su solicitud con radicado N.º {id_pqrf} ha sido gestionada y cerrada.\n\n"
                           f"Respuesta final:\n{gestion['respuesta']}\n\nAseos La Perfección"),
            })
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=409, detail="Conflicto con una restricción de la base de datos."
        ) from exc
    except Exception:
        db.rollback()
        raise

    # Únicamente información externa: tipo, radicado y respuesta final.
    if not es_externa:
        background_tasks.add_task(
        _enviar_correo_pqrf, id_pqrf, pqrf["correo_cliente"],
        f"Respuesta final a su {pqrf['tipo_pqrf']} - PQRF N.º {id_pqrf}",
        pqrf["nombre_cliente"] or "Estimado(a) cliente",
        f"Su solicitud {pqrf['tipo_pqrf']} con radicado N.º {id_pqrf} "
        f"ha sido gestionada y cerrada.\n\nRespuesta final:\n{gestion['respuesta']}",
        True,
    )

    return {"id": id_pqrf, "estado": "CERRADA", "mensaje": "PQRF cerrada correctamente."}


# Consultas globales PQRF: SUPERADMIN o permiso activo PQRF_GENERAL_VER.
# Exclusivamente lectura; no modifica autorizaciones ni flujo operativo.
ROL_SUPERADMIN_PQRF = 5


def _pqrf_admin(db: Session, current: dict) -> None:
    _validar_acceso(db, current)
    usuario_id = _usuario_actual_pqrf(current)
    autorizado = db.execute(text('''
        SELECT 1
        FROM public."UsuarioRoles" ur
        JOIN public."Roles" r ON r."IdRol" = ur."IdRol"
        WHERE ur."IdUsuario" = :usuario
          AND r."IdRol" = :rol
        LIMIT 1
    '''), {"usuario": usuario_id, "rol": ROL_SUPERADMIN_PQRF}).scalar_one_or_none()
    if autorizado is not None:
        return

    permiso = db.execute(text('''
        SELECT 1
        FROM public."UsuarioPermiso" up
        JOIN public."Permiso" p ON p."IdPermiso" = up."IdPermiso"
        WHERE up."IdUsuario" = :usuario
          AND up."Activo" = TRUE
          AND p."Activo" = TRUE
          AND p."Codigo" = 'PQRF_GENERAL_VER'
        LIMIT 1
    '''), {"usuario": usuario_id}).scalar_one_or_none()
    if permiso is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tiene permiso para consultar PQRF General.",
        )

# Días calendario inclusivos según la fecha local de Colombia (UTC-5).
# Cuenta el día de registro y el día de primera respuesta, incluidos domingos y festivos.
_ZONA_HORARIA_PQRF = timezone(timedelta(hours=-5))


def _dias_calendario_respuesta(inicio, respuesta) -> int | None:
    if inicio is None or respuesta is None:
        return None

    def fecha_colombia(valor):
        if isinstance(valor, datetime):
            # Los timestamps sin zona se interpretan como hora local de Colombia.
            if valor.tzinfo is None:
                valor = valor.replace(tzinfo=_ZONA_HORARIA_PQRF)
            return valor.astimezone(_ZONA_HORARIA_PQRF).date()
        return valor

    fecha_inicio = fecha_colombia(inicio)
    fecha_respuesta = fecha_colombia(respuesta)
    return max(1, (fecha_respuesta - fecha_inicio).days + 1)


def _anexar_tiempo_respuesta(registro: dict) -> dict:
    registro['dias_respuesta'] = _dias_calendario_respuesta(
        registro.get('fecha_creacion'), registro.get('fecha_primera_respuesta'))
    return registro


@router.get('/general/catalogos/clientes')
def pqrf_general_clientes(
    db: Session = Depends(get_db), current: dict = Depends(get_current_user),
):
    _pqrf_admin(db, current)
    filas = db.execute(text('''SELECT "IdCliente" AS id,
        TRIM(REPLACE(REPLACE("Nombre", CHR(13), ' '), CHR(10), ' ')) AS nombre
        FROM public."Cliente" WHERE "Activo" = TRUE
        ORDER BY "Nombre", "IdCliente"''')).mappings().all()
    return [dict(fila) for fila in filas]


_PQRF_GENERAL_FROM = '''
 FROM public."PQRF" p
 LEFT JOIN public."Cliente" c ON c."IdCliente" = p."IdCliente"
 JOIN public."TipoPQRF" t ON t."IdTipoPQRF" = p."IdTipoPQRF"
 JOIN public."ProcesoPQRF" pr ON pr."IdProcesoPQRF" = p."IdProcesoPQRF"
 JOIN public."CorreoPQRF" co ON co."IdCorreoPQRF" = p."IdCorreoPQRF"
 JOIN public."Usuario" ur ON ur."IdUsuario" = p."IdUsuarioRegistro"
 LEFT JOIN public."Usuario" ua ON ua."IdUsuario" = p."IdUsuarioResponsable"
'''
_PQRF_GENERAL_SELECT = '''p."IdPQRF" AS id, p."FechaPQRF" AS fecha_pqrf,
 p."FechaCreacion" AS fecha_creacion, p."FechaActualizacion" AS fecha_actualizacion,
 (SELECT MIN(g."FechaGestion") FROM public."GestionPQRF" g
  WHERE g."IdPQRF" = p."IdPQRF") AS fecha_primera_respuesta,
 (SELECT MIN(h."FechaMovimiento") FROM public."HistorialPQRF" h
  WHERE h."IdPQRF" = p."IdPQRF" AND h."TipoMovimiento" = 'CIERRE'
    AND h."EstadoNuevo" = 'CERRADA') AS fecha_cierre,
 p."Estado" AS estado, p."Activo" AS activo, p."NombreRemitente" AS nombre_remitente,
 p."CorreoRemitente" AS correo_remitente,
        p."CorreoRespuestaCliente" AS correo_respuesta_cliente, p."DescripcionPQRF" AS descripcion_pqrf,
 p."IdCliente" AS id_cliente, COALESCE(c."Nombre", p."NombreClienteExterno") AS cliente,
  p."OrigenPQRF" AS origen_pqrf,
 p."IdTipoPQRF" AS id_tipo_pqrf, t."NombreTipo" AS tipo_pqrf,
 p."IdProcesoPQRF" AS id_proceso_pqrf, pr."NombreProceso" AS proceso,
 co."Correo" AS correo_destinatario,
 ur."NombreUsuario" AS usuario_registro, ua."NombreUsuario" AS usuario_responsable,
 p."IdUsuarioRegistro" AS id_usuario_registro,
 p."IdUsuarioResponsable" AS id_usuario_responsable'''


def _pqrf_general_filters(busqueda, id_proceso, id_tipo, id_cliente, fecha_desde, fecha_hasta, incluir_inactivas=False, relacion=""):
    parts, params = [], {}
    if len(busqueda) > 150 or (fecha_desde and fecha_hasta and fecha_desde > fecha_hasta):
        raise HTTPException(status_code=422, detail='Filtros inválidos.')
    if relacion not in ('', 'INTERNA', 'EXTERNA'):
        raise HTTPException(status_code=422, detail='Relación inválida.')
    if relacion:
        parts.append('p."OrigenPQRF" = :relacion')
        params['relacion'] = relacion
    if busqueda.strip():
        parts.append('''(CAST(p."IdPQRF" AS TEXT) ILIKE :q OR
          p."NombreRemitente" ILIKE :q OR COALESCE(c."Nombre", p."NombreClienteExterno", '') ILIKE :q OR
          ur."NombreUsuario" ILIKE :q OR COALESCE(ua."NombreUsuario", '') ILIKE :q)''')
        params['q'] = '%' + busqueda.strip() + '%'
    for key, column, value in (
        ('proceso', 'p."IdProcesoPQRF"', id_proceso),
        ('tipo', 'p."IdTipoPQRF"', id_tipo),
        ('cliente', 'p."IdCliente"', id_cliente),
    ):
        if value is not None:
            parts.append(column + ' = :' + key)
            params[key] = value
    if fecha_desde:
        parts.append('p."FechaPQRF" >= :desde')
        params['desde'] = fecha_desde
    if fecha_hasta:
        parts.append('p."FechaPQRF" < CAST(:hasta AS DATE) + INTERVAL \'1 day\'')
        params['hasta'] = fecha_hasta
    if not incluir_inactivas:
        parts.append('p."Activo" = TRUE')
    return ' AND '.join(parts), params


def _pqrf_general_row(row):
    data = dict(row)
    for key in ('id_usuario_registro', 'id_usuario_responsable'):
        if data.get(key) is not None:
            data[key] = str(data[key])
    return _anexar_tiempo_respuesta(data)


@router.get('/general')
def pqrf_general(
    busqueda: str = '', id_proceso: int | None = None,
    id_tipo: int | None = None, id_cliente: int | None = None,
    fecha_desde: date | None = None, fecha_hasta: date | None = None,
    estado: str = '', relacion: str = '', pagina: int = 1, limite: int = 15,
    db: Session = Depends(get_db), current: dict = Depends(get_current_user),
):
    _pqrf_admin(db, current)
    if pagina < 1 or not 1 <= limite <= 100 or (estado and estado not in ('ABIERTA', 'RESPONDIDA', 'CERRADA', 'INHABILITADAS')):
        raise HTTPException(status_code=422, detail='Estado o paginación inválidos.')
    # La bandeja permite consultar inhabilitadas, sin mezclarlas con estados de gestión.
    # La vista general ya exige autorización mediante _pqrf_admin.
    where, params = _pqrf_general_filters(busqueda, id_proceso, id_tipo, id_cliente, fecha_desde, fecha_hasta, incluir_inactivas=True, relacion=relacion)
    if estado == 'INHABILITADAS':
        _pqrf_superadmin(db, current)
        where = (where + ' AND ' if where else '') + 'p."Activo" = FALSE'
    else:
        where = (where + ' AND ' if where else '') + 'p."Activo" = TRUE'
        if estado:
            where += ' AND p."Estado" = :estado'
            params['estado'] = estado
    total = db.execute(text('SELECT COUNT(*) ' + _PQRF_GENERAL_FROM + ' WHERE ' + where), params).scalar_one()
    rows = db.execute(text('SELECT ' + _PQRF_GENERAL_SELECT + _PQRF_GENERAL_FROM +
        ' WHERE ' + where + ' ORDER BY p."FechaCreacion" DESC, p."IdPQRF" DESC LIMIT :limite OFFSET :offset'),
        {**params, 'limite': limite, 'offset': (pagina - 1) * limite}).mappings().all()
    return {'registros': [_pqrf_general_row(r) for r in rows], 'total': total,
            'pagina': pagina, 'paginas': max(1, (total + limite - 1) // limite)}


@router.get('/general/analisis-interactivo')
def pqrf_general_analisis_interactivo(
    busqueda: str = '', id_proceso: int | None = None,
    id_tipo: int | None = None, id_cliente: int | None = None,
    fecha_desde: date | None = None, fecha_hasta: date | None = None,
    relacion: str = '', db: Session = Depends(get_db),
    current: dict = Depends(get_current_user),
):
    """Casos activos únicos para análisis interactivo; sin historial duplicado."""
    _pqrf_admin(db, current)
    where, params = _pqrf_general_filters(
        busqueda, id_proceso, id_tipo, id_cliente, fecha_desde, fecha_hasta,
        relacion=relacion,
    )
    sql = ("SELECT p.\"IdPQRF\" AS id, p.\"FechaCreacion\" AS fecha_creacion, "
           "p.\"FechaPQRF\" AS fecha_pqrf, p.\"Estado\" AS estado, "
           "pr.\"NombreProceso\" AS proceso, "
           "ur.\"NombreUsuario\" AS usuario_registro, "
           "ua.\"NombreUsuario\" AS usuario_responsable, "
           "t.\"NombreTipo\" AS tipo_pqrf, "
           "COALESCE(c.\"Nombre\", p.\"NombreClienteExterno\") AS cliente "
           + _PQRF_GENERAL_FROM + " WHERE " + (where or 'TRUE')
           + ' ORDER BY p."FechaCreacion" DESC, p."IdPQRF" DESC LIMIT 10001')
    filas = db.execute(text(sql), params).mappings().all()
    if len(filas) > 10000:
        raise HTTPException(status_code=422, detail='El análisis supera 10.000 PQRF. Aplique filtros más específicos.')
    return {'registros': [dict(fila) for fila in filas]}


@router.get('/general/indicadores')
def pqrf_general_indicadores(
    busqueda: str = '', id_proceso: int | None = None,
    id_tipo: int | None = None, id_cliente: int | None = None,
    fecha_desde: date | None = None, fecha_hasta: date | None = None, relacion: str = '',
    db: Session = Depends(get_db), current: dict = Depends(get_current_user),
):
    _pqrf_admin(db, current)
    where, params = _pqrf_general_filters(busqueda, id_proceso, id_tipo, id_cliente, fecha_desde, fecha_hasta, relacion=relacion)
    base = _PQRF_GENERAL_FROM + ' WHERE ' + where
    def grouped(column, label, limit=''):
        sql = 'SELECT ' + column + ' AS nombre, COUNT(*) AS total ' + base + ' GROUP BY ' + column + ' ORDER BY total DESC ' + limit
        return [dict(r) for r in db.execute(text(sql), params).mappings().all()]
    estados = grouped('p."Estado"', 'estado')
    counts = {'ABIERTA': 0, 'RESPONDIDA': 0, 'CERRADA': 0}
    counts.update({r['nombre']: r['total'] for r in estados})
    monthly_sql = '''SELECT TO_CHAR(DATE_TRUNC('month', p."FechaPQRF"), 'YYYY-MM') AS mes,
      COUNT(*) AS total,
      COUNT(*) FILTER (WHERE p."Estado" = 'ABIERTA') AS abiertas,
      COUNT(*) FILTER (WHERE p."Estado" = 'RESPONDIDA') AS respondidas,
      COUNT(*) FILTER (WHERE p."Estado" = 'CERRADA') AS cerradas ''' + base + '''
      GROUP BY DATE_TRUNC('month', p."FechaPQRF") ORDER BY DATE_TRUNC('month', p."FechaPQRF")'''
    tiempos = db.execute(text('''SELECT p."FechaCreacion" AS fecha_creacion,
        (SELECT MIN(g."FechaGestion") FROM public."GestionPQRF" g
         WHERE g."IdPQRF" = p."IdPQRF") AS fecha_primera_respuesta
        ''' + base), params).mappings().all()
    dias = [_dias_calendario_respuesta(r['fecha_creacion'], r['fecha_primera_respuesta'])
            for r in tiempos if r['fecha_primera_respuesta'] is not None]
    where_todas, params_todas = _pqrf_general_filters(
        busqueda, id_proceso, id_tipo, id_cliente, fecha_desde, fecha_hasta,
        incluir_inactivas=True, relacion=relacion,
    )
    es_superadmin_indicadores = db.execute(text('SELECT 1 FROM public."UsuarioRoles" WHERE "IdUsuario" = :u AND "IdRol" = :r LIMIT 1'), {'u': _usuario_actual_pqrf(current), 'r': ROL_SUPERADMIN_PQRF}).scalar_one_or_none() is not None
    total_inhabilitadas = db.execute(text(
        'SELECT COUNT(*) ' + _PQRF_GENERAL_FROM + ' WHERE ' +
        (where_todas + ' AND ' if where_todas else '') + 'p."Activo" = FALSE'
    ), params_todas).scalar_one() if es_superadmin_indicadores else 0
    return {'inhabilitadas': int(total_inhabilitadas), 'cantidad_con_respuesta': len(dias),
            'promedio_dias_respuesta': round(sum(dias) / len(dias), 2) if dias else None,
            'promedio_dias_calendario_respuesta': round(sum(dias) / len(dias), 2) if dias else None,
            'total': sum(counts.values()), 'totales': counts,
            'tipos': grouped('t."NombreTipo"', 'tipo'),
            'procesos': grouped('pr."NombreProceso"', 'proceso'),
            'clientes': grouped('COALESCE(c."Nombre", p."NombreClienteExterno")', 'cliente'),
            'mensual': [dict(r) for r in db.execute(text(monthly_sql), params).mappings().all()]}


# Administración de vigencia PQRF: solo SUPERADMIN, independiente del permiso de lectura general.
class MotivoVigenciaPQRF(BaseModel):
    motivo: str = Field(min_length=5, max_length=2000)

    @field_validator("motivo")
    @classmethod
    def validar_motivo(cls, valor: str) -> str:
        valor = valor.strip()
        if len(valor) < 5:
            raise ValueError("El motivo debe tener al menos cinco caracteres.")
        return valor


def _pqrf_superadmin(db: Session, current: dict) -> UUID:
    _validar_acceso(db, current)
    usuario = _usuario_actual_pqrf(current)
    autorizado = db.execute(text('''
        SELECT 1 FROM public."UsuarioRoles"
        WHERE "IdUsuario" = :usuario AND "IdRol" = :rol LIMIT 1
    '''), {"usuario": usuario, "rol": ROL_SUPERADMIN_PQRF}).scalar_one_or_none()
    if autorizado is None:
        raise HTTPException(status_code=403, detail="Esta acción es exclusiva de SuperAdmin.")
    return usuario


# Reasignación administrativa PQRF: exclusiva de SuperAdmin.
# Conserva el proceso y correo originales, incluso en PQR externas.
class ReasignacionAdministrativaPQRF(BaseModel):
    id_usuario_destino: UUID
    id_usuario_responsable_esperado: UUID | None
    fecha_actualizacion_esperada: datetime | None
    correo_destino_esperado: str = Field(min_length=3, max_length=320)
    motivo: str = Field(min_length=5, max_length=1000)

    @field_validator("motivo")
    @classmethod
    def validar_motivo_administrativo(cls, valor: str) -> str:
        valor = valor.strip()
        if len(valor) < 5:
            raise ValueError("Indique un motivo de al menos cinco caracteres.")
        return valor


_PQRF_MARCA_REASIGNACION_ADMIN = "Reasignación administrativa SuperAdmin."


def _pqrf_correo_reasignacion_valido(correo) -> bool:
    return isinstance(correo, str) and bool(
        re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", correo.strip())
    )


@router.get("/general/reasignacion/responsables")
def responsables_reasignacion_administrativa_pqrf(
    db: Session = Depends(get_db), current: dict = Depends(get_current_user),
):
    _pqrf_superadmin(db, current)
    # Mismo catálogo que la reasignación operativa; sin asociaciones inventadas.
    return [
        {
            **fila,
            "correo": (fila.get("correo") or "").strip(),
            "disponible": _pqrf_correo_reasignacion_valido(fila.get("correo")),
        }
        for fila in listar_responsables(db, current)
    ]


def _pqrf_datos_reasignacion_administrativa(
    db: Session, id_pqrf: int, bloquear: bool = False,
):
    if id_pqrf <= 0:
        raise HTTPException(status_code=422, detail="Identificador de PQRF no válido.")
    consulta = '''
        SELECT p."IdPQRF" AS id, p."Estado" AS estado, p."Activo" AS activo,
               p."OrigenPQRF" AS origen_pqrf, p."FechaPQRF" AS fecha_pqrf,
               p."FechaCreacion" AS fecha_creacion,
               p."FechaActualizacion" AS fecha_actualizacion,
               p."DescripcionPQRF" AS descripcion_pqrf,
               p."IdProcesoPQRF" AS id_proceso_pqrf, pr."NombreProceso" AS proceso,
               p."IdCorreoPQRF" AS id_correo_pqrf, co."Correo" AS correo_del_proceso,
               p."IdUsuarioRegistro" AS id_usuario_registro,
               ur."NombreUsuario" AS usuario_registro,
               p."IdUsuarioResponsable" AS id_usuario_responsable,
               ua."NombreUsuario" AS usuario_responsable,
               ua."CorreoCorporativo" AS correo_responsable,
               t."NombreTipo" AS tipo_pqrf,
               p."NombreRemitente" AS nombre_remitente,
               COALESCE(c."Nombre", p."NombreClienteExterno") AS cliente
        FROM public."PQRF" p
        JOIN public."ProcesoPQRF" pr ON pr."IdProcesoPQRF" = p."IdProcesoPQRF"
        JOIN public."CorreoPQRF" co ON co."IdCorreoPQRF" = p."IdCorreoPQRF"
        JOIN public."TipoPQRF" t ON t."IdTipoPQRF" = p."IdTipoPQRF"
        JOIN public."Usuario" ur ON ur."IdUsuario" = p."IdUsuarioRegistro"
        LEFT JOIN public."Usuario" ua ON ua."IdUsuario" = p."IdUsuarioResponsable"
        LEFT JOIN public."Cliente" c ON c."IdCliente" = p."IdCliente"
        WHERE p."IdPQRF" = :id
    '''
    if bloquear:
        consulta += " FOR UPDATE OF p"
    fila = db.execute(text(consulta), {"id": id_pqrf}).mappings().first()
    if fila is None:
        raise HTTPException(status_code=404, detail="PQRF no encontrada.")
    return dict(fila)


def _pqrf_bloqueo_reasignacion_administrativa(db: Session, registro: dict) -> str | None:
    if not registro["activo"]:
        return "La PQRF está inhabilitada."
    if registro["estado"] != "ABIERTA":
        return "Solo se pueden reasignar PQRF ABIERTAS."
    if registro["origen_pqrf"] == "EXTERNA":
        if registro["id_proceso_pqrf"] != _PROCESO_CALIDAD_PQRF:
            return "La PQR externa no pertenece al proceso de Calidad."
        # La respuesta externa ya exige Calidad activa. No trasladar un caso
        # a un destino que no pueda completar el flujo de revisión y cierre.
        calidad = db.execute(text('''
            SELECT r."IdUsuarioResponsable" AS id, c."Correo" AS correo
            FROM public."ResponsableProcesoPQRF" r
            JOIN public."ProcesoPQRF" p ON p."IdProcesoPQRF" = r."IdProcesoPQRF"
            JOIN public."CorreoPQRF" c ON c."IdCorreoPQRF" = p."IdCorreoPQRF"
            JOIN public."Usuario" u ON u."IdUsuario" = r."IdUsuarioResponsable"
            WHERE r."IdProcesoPQRF" = :proceso AND p."Activo" = TRUE
              AND c."Activo" = TRUE
              AND UPPER(TRIM(COALESCE(u."HashEstado", ''))) = 'ACTIVO'
        '''), {"proceso": _PROCESO_CALIDAD_PQRF}).mappings().first()
        if not calidad or not _pqrf_correo_reasignacion_valido(calidad["correo"]):
            return "Calidad no tiene responsable y correo activos. Revise su configuración antes de reasignar la PQR externa."
    return None


@router.get("/general/reasignacion/{id_pqrf}")
def detalle_reasignacion_administrativa_pqrf(
    id_pqrf: int, db: Session = Depends(get_db), current: dict = Depends(get_current_user),
):
    _pqrf_superadmin(db, current)
    registro = _pqrf_datos_reasignacion_administrativa(db, id_pqrf)
    bloqueo = _pqrf_bloqueo_reasignacion_administrativa(db, registro)
    historial = db.execute(text('''
        SELECT h."IdHistorialPQRF" AS id,
               h."TipoMovimiento" AS tipo_movimiento,
               h."EstadoAnterior" AS estado_anterior,
               h."EstadoNuevo" AS estado_nuevo,
               h."Observacion" AS observacion,
               h."FechaMovimiento" AS fecha_movimiento,
               u."NombreUsuario" AS usuario_accion
        FROM public."HistorialPQRF" h
        JOIN public."Usuario" u ON u."IdUsuario" = h."IdUsuario"
        WHERE h."IdPQRF" = :id
          AND h."TipoMovimiento" = 'REASIGNACION'
          AND h."Observacion" LIKE :marca
        ORDER BY h."FechaMovimiento" DESC, h."IdHistorialPQRF" DESC
    '''), {"id": id_pqrf, "marca": _PQRF_MARCA_REASIGNACION_ADMIN + "%"}).mappings().all()
    for llave in ("id_usuario_registro", "id_usuario_responsable"):
        if registro[llave] is not None:
            registro[llave] = str(registro[llave])
    return {
        "registro": registro,
        "puede_reasignar": bloqueo is None,
        "motivo_bloqueo": bloqueo,
        "historial": [dict(h) for h in historial],
    }


@router.patch("/general/reasignacion/{id_pqrf}")
def reasignar_administrativamente_pqrf(
    id_pqrf: int, datos: ReasignacionAdministrativaPQRF,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db), current: dict = Depends(get_current_user),
):
    usuario = _pqrf_superadmin(db, current)
    try:
        registro = _pqrf_datos_reasignacion_administrativa(db, id_pqrf, bloquear=True)
        bloqueo = _pqrf_bloqueo_reasignacion_administrativa(db, registro)
        if bloqueo:
            raise HTTPException(status_code=409, detail=bloqueo)
        if (registro["id_usuario_responsable"] != datos.id_usuario_responsable_esperado
                or registro["fecha_actualizacion"] != datos.fecha_actualizacion_esperada):
            raise HTTPException(status_code=409, detail="La PQRF cambió desde su consulta. Actualice el detalle antes de reasignar.")
        if registro["id_usuario_responsable"] == datos.id_usuario_destino:
            raise HTTPException(status_code=409, detail="La PQRF ya está asignada a ese usuario.")

        destino = db.execute(text('''
            SELECT "NombreUsuario" AS nombre, "CorreoCorporativo" AS correo
            FROM public."Usuario"
            WHERE "IdUsuario" = :id
              AND UPPER(TRIM(COALESCE("HashEstado", ''))) = 'ACTIVO'
            FOR SHARE
        '''), {"id": datos.id_usuario_destino}).mappings().first()
        if destino is None:
            raise HTTPException(status_code=422, detail="El nuevo responsable no existe o está inactivo.")
        destino = dict(destino)
        if not _pqrf_correo_reasignacion_valido(destino["correo"]):
            raise HTTPException(status_code=422, detail="El nuevo responsable no tiene un correo corporativo válido.")
        destino["correo"] = destino["correo"].strip()
        if destino["correo"] != datos.correo_destino_esperado.strip():
            raise HTTPException(status_code=409, detail="El correo del responsable cambió. Actualice el catálogo y revise la reasignación.")

        # ÚNICOS campos modificados. No modificar IdProcesoPQRF, IdCorreoPQRF,
        # origen, estado, registrador, evidencias, respuestas ni datos del cliente.
        db.execute(text('''
            UPDATE public."PQRF"
            SET "IdUsuarioResponsable" = :destino,
                "FechaActualizacion" = CURRENT_TIMESTAMP
            WHERE "IdPQRF" = :id
        '''), {"id": id_pqrf, "destino": datos.id_usuario_destino})
        observacion = (
            f"{_PQRF_MARCA_REASIGNACION_ADMIN}\n"
            f"Responsable anterior: {registro['usuario_responsable'] or 'SIN RESPONSABLE'} "
            f"(ID usuario: {registro['id_usuario_responsable'] or 'SIN USUARIO'}).\n"
            f"Correo anterior: {registro['correo_responsable'] or 'SIN CORREO'}.\n"
            f"Nuevo responsable: {destino['nombre']} (ID usuario: {datos.id_usuario_destino}).\n"
            f"Nuevo correo de notificación: {destino['correo']}.\n"
            f"Proceso original conservado: {registro['proceso']} (ID {registro['id_proceso_pqrf']}).\n"
            f"Motivo: {datos.motivo}"
        )
        db.execute(text('''
            INSERT INTO public."HistorialPQRF" (
                "IdPQRF", "IdUsuario", "TipoMovimiento",
                "EstadoAnterior", "EstadoNuevo", "Observacion"
            ) VALUES (:id, :usuario, 'REASIGNACION', 'ABIERTA', 'ABIERTA', :observacion)
        '''), {"id": id_pqrf, "usuario": usuario, "observacion": observacion})
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Restricción de base de datos al reasignar la PQRF.") from exc
    except Exception:
        db.rollback()
        raise

    # Notificación interna existente, después del commit. No se encola ni se
    # desencadena ningún mensaje externo al cliente por esta reasignación.
    _programar_correo_pqrf(
        background_tasks, id_pqrf, destino,
        f"PQRF reasignada a tu cargo - N.º {id_pqrf}",
        f"SuperAdmin te ha reasignado la PQRF N.º {id_pqrf}.\n"
        "Consulta el caso en el módulo PQRF > PQRF asignadas del aplicativo.",
    )
    return {
        "id": id_pqrf,
        "estado": "ABIERTA",
        "id_usuario_responsable": str(datos.id_usuario_destino),
        "usuario_responsable": destino["nombre"],
        "correo_responsable": destino["correo"],
        "mensaje": "PQRF reasignada correctamente.",
    }


@router.get('/general/administracion/registros')
def administrar_listado_pqrf(
    busqueda: str = '', activo: bool | None = None, limite: int = 50,
    desplazamiento: int = 0, db: Session = Depends(get_db),
    current: dict = Depends(get_current_user),
):
    _pqrf_superadmin(db, current)
    if len(busqueda) > 150 or not 1 <= limite <= 100 or desplazamiento < 0:
        raise HTTPException(status_code=422, detail="Filtros inválidos.")
    where = ['TRUE']
    params = {"limite": limite, "desplazamiento": desplazamiento}
    if busqueda.strip():
        where.append('''(CAST(p."IdPQRF" AS TEXT) ILIKE :buscar OR
            p."NombreRemitente" ILIKE :buscar OR p."DescripcionPQRF" ILIKE :buscar)''')
        params['buscar'] = '%' + busqueda.strip() + '%'
    if activo is not None:
        where.append('p."Activo" = :activo')
        params['activo'] = activo
    condicion = ' AND '.join(where)
    total = db.execute(text('SELECT COUNT(*) FROM public."PQRF" p WHERE ' + condicion), params).scalar_one()
    filas = db.execute(text('''
        SELECT p."IdPQRF" AS id, p."FechaPQRF" AS fecha_pqrf,
               p."Estado" AS estado, p."Activo" AS activo,
               p."OrigenPQRF" AS origen_pqrf, p."NombreRemitente" AS nombre_remitente,
               p."DescripcionPQRF" AS descripcion_pqrf,
               p."FechaCreacion" AS fecha_creacion
        FROM public."PQRF" p WHERE ''' + condicion + '''
        ORDER BY p."FechaCreacion" DESC, p."IdPQRF" DESC
        LIMIT :limite OFFSET :desplazamiento
    '''), params).mappings().all()
    return {"total": int(total), "registros": [dict(f) for f in filas]}


@router.get('/general/administracion/{id_pqrf}')
def administrar_detalle_pqrf(
    id_pqrf: int, db: Session = Depends(get_db), current: dict = Depends(get_current_user),
):
    # Detalle completo, incluso inhabilitado, exclusivo de SuperAdmin.
    _pqrf_superadmin(db, current)
    if id_pqrf <= 0:
        raise HTTPException(status_code=422, detail="Identificador inválido.")
    fila = db.execute(text('SELECT ' + _PQRF_GENERAL_SELECT + _PQRF_GENERAL_FROM +
        ' WHERE p."IdPQRF" = :id'), {"id": id_pqrf}).mappings().first()
    if fila is None:
        raise HTTPException(status_code=404, detail="PQRF no encontrada.")
    historial = db.execute(text('''
        SELECT h."TipoMovimiento" AS tipo_movimiento,
               h."EstadoAnterior" AS estado_anterior, h."EstadoNuevo" AS estado_nuevo,
               h."Observacion" AS observacion, h."FechaMovimiento" AS fecha_movimiento,
               u."NombreUsuario" AS usuario
        FROM public."HistorialPQRF" h
        JOIN public."Usuario" u ON u."IdUsuario" = h."IdUsuario"
        WHERE h."IdPQRF" = :id
        ORDER BY h."FechaMovimiento" DESC, h."IdHistorialPQRF" DESC
    '''), {"id": id_pqrf}).mappings().all()
    return {"pqrf": _pqrf_general_row(fila), "historial": [dict(h) for h in historial]}


def _cambiar_vigencia_pqrf(
    id_pqrf: int, datos: MotivoVigenciaPQRF, activo: bool,
    db: Session, current: dict,
):
    usuario = _pqrf_superadmin(db, current)
    if id_pqrf <= 0:
        raise HTTPException(status_code=422, detail="Identificador inválido.")
    try:
        fila = db.execute(text('''
            SELECT "Estado" AS estado, "Activo" AS activo
            FROM public."PQRF" WHERE "IdPQRF" = :id FOR UPDATE
        '''), {"id": id_pqrf}).mappings().first()
        if fila is None:
            raise HTTPException(status_code=404, detail="PQRF no encontrada.")
        if fila['activo'] == activo:
            raise HTTPException(status_code=409, detail=(
                "La PQRF ya está activa." if activo else "La PQRF ya está inhabilitada."))
        db.execute(text('''
            UPDATE public."PQRF" SET "Activo" = :activo,
                   "FechaActualizacion" = CURRENT_TIMESTAMP
            WHERE "IdPQRF" = :id
        '''), {"id": id_pqrf, "activo": activo})
        db.execute(text('''
            INSERT INTO public."HistorialPQRF"
                ("IdPQRF", "IdUsuario", "TipoMovimiento", "EstadoAnterior",
                 "EstadoNuevo", "Observacion")
            VALUES (:id, :usuario, :tipo, :estado, :estado, :motivo)
        '''), {"id": id_pqrf, "usuario": usuario,
               "tipo": "REACTIVACION" if activo else "INHABILITACION",
               "estado": fila['estado'], "motivo": datos.motivo})
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"id": id_pqrf, "activo": activo, "estado": fila['estado'],
            "mensaje": "PQRF reactivada." if activo else "PQRF inhabilitada."}


@router.patch('/general/administracion/{id_pqrf}/inhabilitar')
def inhabilitar_pqrf(
    id_pqrf: int, datos: MotivoVigenciaPQRF,
    db: Session = Depends(get_db), current: dict = Depends(get_current_user),
):
    return _cambiar_vigencia_pqrf(id_pqrf, datos, False, db, current)


@router.patch('/general/administracion/{id_pqrf}/reactivar')
def reactivar_pqrf(
    id_pqrf: int, datos: MotivoVigenciaPQRF,
    db: Session = Depends(get_db), current: dict = Depends(get_current_user),
):
    return _cambiar_vigencia_pqrf(id_pqrf, datos, True, db, current)


@router.get('/general/{id_pqrf}')
def pqrf_general_detalle(
    id_pqrf: int, db: Session = Depends(get_db),
    current: dict = Depends(get_current_user),
):
    _pqrf_admin(db, current)
    if id_pqrf <= 0:
        raise HTTPException(status_code=422, detail='Identificador inválido.')
    # Solo SuperAdmin puede abrir el detalle de un registro inhabilitado.
    es_superadmin = db.execute(text('''SELECT 1 FROM public."UsuarioRoles"
        WHERE "IdUsuario" = :usuario AND "IdRol" = :rol LIMIT 1'''),
        {'usuario': _usuario_actual_pqrf(current), 'rol': ROL_SUPERADMIN_PQRF}
    ).scalar_one_or_none() is not None
    condicion_activo = '' if es_superadmin else ' AND p."Activo" = TRUE'
    row = db.execute(text('SELECT ' + _PQRF_GENERAL_SELECT + _PQRF_GENERAL_FROM +
        ' WHERE p."IdPQRF" = :id' + condicion_activo), {'id': id_pqrf}).mappings().first()
    if row is None:
        raise HTTPException(status_code=404, detail='PQRF no encontrada.')
    gestiones = db.execute(text('''SELECT g."IdGestionPQRF" AS id_gestion,
      g."AnalisisGestion" AS analisis_gestion, g."RespuestaPQRF" AS respuesta_pqrf,
      g."AccionesRealizadas" AS acciones_realizadas, g."FechaGestion" AS fecha_gestion,
      u."NombreUsuario" AS usuario_gestion
      FROM public."GestionPQRF" g JOIN public."Usuario" u ON u."IdUsuario" = g."IdUsuarioGestion"
      WHERE g."IdPQRF" = :id ORDER BY g."FechaGestion", g."IdGestionPQRF"'''), {'id': id_pqrf}).mappings().all()
    historial = db.execute(text('''SELECT h."IdHistorialPQRF" AS id_historial,
      h."TipoMovimiento" AS tipo_movimiento, h."EstadoAnterior" AS estado_anterior,
      h."EstadoNuevo" AS estado_nuevo, h."Observacion" AS observacion,
      h."FechaMovimiento" AS fecha_movimiento, u."NombreUsuario" AS usuario
      FROM public."HistorialPQRF" h JOIN public."Usuario" u ON u."IdUsuario" = h."IdUsuario"
      WHERE h."IdPQRF" = :id ORDER BY h."FechaMovimiento", h."IdHistorialPQRF"'''), {'id': id_pqrf}).mappings().all()
    return {'pqrf': _pqrf_general_row(row), 'gestiones': [dict(g) for g in gestiones],
            'historial': [dict(h) for h in historial]}
