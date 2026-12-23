import base64
import os
import re
from pathlib import Path
from typing import List
from uuid import UUID as UUIDType

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import FileResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from domain.models.aspirante import (
    DocumentacionORM,
    RelacionTipoDocumentacionORM,
)
from domain.models.documento_seguridad import DocumentoSeguridad
from domain.schemas.aspirante import RegistrarDocumentosSeguridadSchema
from domain.schemas.documento_seguridad_schemas import DocumentoSeguridadOut
from infrastructure.db.deps import get_db
from infrastructure.security.role_guard import require_roles_ids


router = APIRouter(
    prefix="/api/documentos-seguridad",
    tags=["documentos seguridad"],
)

UPLOAD_BASE = Path(os.getenv("UPLOAD_DIR", "uploads"))
TIPO_PRUEBAS_CONOCIMIENTO = 21
FORMATOS_PRUEBAS = {
    ".pdf": "application/pdf", ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
    ".tif": "image/tiff", ".tiff": "image/tiff", ".txt": "text/plain",
    ".csv": "text/csv", ".odt": "application/vnd.oasis.opendocument.text",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
    ".odp": "application/vnd.oasis.opendocument.presentation",
}
require_pruebas = require_roles_ids(2)


def _validar_prueba(doc_data):
    nombre = doc_data["Nombre"]
    ext = Path(nombre).suffix.lower()
    if not nombre.strip() or ext not in FORMATOS_PRUEBAS:
        raise HTTPException(status_code=422, detail="Formato de prueba de conocimiento no permitido.")
    try:
        contenido = base64.b64decode(re.sub(r"\s+", "", limpiar_base64(doc_data.get("DocumentoCargado") or "")), validate=True)
        if not contenido or contenido.startswith(b"MZ"):
            raise ValueError("Archivo vacío o ejecutable")
        if ext == ".pdf" and not contenido.startswith(b"%PDF-"):
            raise ValueError("PDF inválido")
    except (ValueError, TypeError) as error:
        raise HTTPException(status_code=422, detail="Contenido de prueba de conocimiento inválido.") from error
    doc_data["DocumentoCargado"] = contenido
    doc_data["Formato"] = FORMATOS_PRUEBAS[ext]



def _safe_ext(filename: str) -> str:
    ext = (Path(filename).suffix or "").lower()
    allowed = {".pdf", ".jpg", ".jpeg", ".png"}
    return ext if ext in allowed else ""


def limpiar_base64(base64_str: str) -> str:
    """
    Elimina el prefijo data:*;base64, si existe.
    Acepta bytes o string.
    """
    if isinstance(base64_str, bytes):
        base64_str = base64_str.decode("utf-8")

    match = re.match(r"^data:.*?;base64,(.*)", base64_str)

    if match:
        return match.group(1)

    return base64_str


def _validar_vinculacion_trabajador(
    db: Session,
    id_registro_personal: int,
    id_vinculacion_laboral: int,
) -> None:
    """
    Valida que la vinculación enviada realmente pertenezca
    al trabajador indicado.
    """
    existe = db.execute(
        text(
            """
            SELECT 1
            FROM public."VinculacionLaboral"
            WHERE "IdVinculacionLaboral" = :id_vinculacion
              AND "IdRegistroPersonal" = :id_registro
            LIMIT 1
            """
        ),
        {
            "id_vinculacion": id_vinculacion_laboral,
            "id_registro": id_registro_personal,
        },
    ).first()

    if not existe:
        raise HTTPException(
            status_code=400,
            detail=(
                "La vinculación laboral indicada no pertenece "
                "al trabajador solicitado."
            ),
        )


def _tiene_vinculaciones_previas(db: Session, id_registro_personal: int) -> bool:
    """Detecta ciclos previos antes de modificar un PDF legacy ambiguo."""
    return db.execute(
        text(
            'SELECT 1 FROM public."VinculacionLaboral" '
            'WHERE "IdRegistroPersonal" = :id_registro_personal LIMIT 1'
        ),
        {"id_registro_personal": id_registro_personal},
    ).first() is not None


def guardar_documentos_seguridad_sin_commit(
    payload: RegistrarDocumentosSeguridadSchema,
    db: Session,
) -> list:
    """Guarda documentos en la transacción del llamador.

    No ejecuta commit ni rollback. El llamador debe confirmar o revertir
    toda la operación. Conserva las validaciones del endpoint de carga.
    """
    id_registro_personal = payload.idRegistroPersonal
    id_vinculacion_laboral = payload.idVinculacionLaboral

    if id_vinculacion_laboral is not None:
        _validar_vinculacion_trabajador(
            db=db,
            id_registro_personal=id_registro_personal,
            id_vinculacion_laboral=id_vinculacion_laboral,
        )

    if any(doc.IdTipoDocumentacion in {21, 67, 68, 73} for doc in payload.documentos_seguridad):
        db.execute(text('SELECT "IdRegistroPersonal" FROM public."RegistroPersonal" WHERE "IdRegistroPersonal" = :id FOR UPDATE'), {"id": id_registro_personal})

    resultado = []

    for doc in payload.documentos_seguridad:
        doc_data = doc.dict()

        query_relacion = (
            db.query(RelacionTipoDocumentacionORM)
            .join(
                DocumentacionORM,
                RelacionTipoDocumentacionORM.IdDocumento
                == DocumentacionORM.IdDocumento,
            )
            .filter(
                RelacionTipoDocumentacionORM.IdRegistroPersonal
                == id_registro_personal,
                DocumentacionORM.IdTipoDocumentacion
                == doc_data["IdTipoDocumentacion"],
            )
        )

        # No reutilizar documentos de otro ciclo cuando el ID es opcional.
        if id_vinculacion_laboral is not None:
            query_relacion = query_relacion.filter(
                RelacionTipoDocumentacionORM.IdVinculacionLaboral
                == id_vinculacion_laboral
            )
        else:
            query_relacion = query_relacion.filter(
                RelacionTipoDocumentacionORM.IdVinculacionLaboral.is_(None)
            )

        if doc_data["IdTipoDocumentacion"] == TIPO_PRUEBAS_CONOCIMIENTO:
            existe_relacion = None
        elif doc_data["IdTipoDocumentacion"] in {67, 68, 73}:
            relaciones = query_relacion.limit(2).all()
            if len(relaciones) > 1:
                raise HTTPException(status_code=409, detail="Existen documentos duplicados para el tipo y ciclo indicado; revise las relaciones antes de actualizar.")
            existe_relacion = relaciones[0] if relaciones else None
        else:
            existe_relacion = query_relacion.first()

        # Un PDF legacy sin ciclo podría ser histórico. Si la persona tiene
        # vinculaciones anteriores, no reemplazarlo sin identificar el ciclo.
        if (
            id_vinculacion_laboral is None
            and doc_data["IdTipoDocumentacion"] in {67, 68, 73}
            and existe_relacion is not None
            and _tiene_vinculaciones_previas(db, id_registro_personal)
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Existe un documento de Selección sin ciclo identificado "
                    "y el trabajador tiene vinculaciones anteriores. "
                    "No se sobrescribió el archivo histórico; revise el ciclo."
                ),
            )

        base64_str = doc_data.get("DocumentoCargado")
        if doc_data["IdTipoDocumentacion"] in {67, 68, 73}:
            try:
                limpio = limpiar_base64(base64_str or "")
                contenido = base64.b64decode(re.sub(r"\s+", "", limpio), validate=True)
                if not contenido.startswith(b"%PDF-"):
                    raise ValueError("PDF inválido")
            except (ValueError, TypeError) as error:
                raise HTTPException(status_code=422, detail="El documento de Selección debe contener un PDF válido.") from error


        if doc_data["IdTipoDocumentacion"] == TIPO_PRUEBAS_CONOCIMIENTO:
            _validar_prueba(doc_data)
            # Reintentos idénticos no crean duplicados en el mismo ciclo.
            repetido = query_relacion.filter(
                DocumentacionORM.Nombre == doc_data["Nombre"],
                DocumentacionORM.DocumentoCargado == doc_data["DocumentoCargado"],
            ).first()
            if repetido is not None:
                resultado.append(db.query(DocumentacionORM).filter(
                    DocumentacionORM.IdDocumento == repetido.IdDocumento
                ).one())
                continue
        elif doc_data["IdTipoDocumentacion"] in {67, 68, 73}:
            doc_data["DocumentoCargado"] = contenido
        elif base64_str:
            try:
                base64_str = limpiar_base64(base64_str)

                doc_data["DocumentoCargado"] = base64.b64decode(
                    base64_str
                )

            except Exception as error:
                print(
                    "Error al procesar DocumentoCargado: "
                    f"{error}"
                )
                doc_data["DocumentoCargado"] = None

        if existe_relacion:
            documento_existente = (
                db.query(DocumentacionORM)
                .filter(
                    DocumentacionORM.IdDocumento
                    == existe_relacion.IdDocumento
                )
                .first()
            )

            if documento_existente:
                documento_existente.DocumentoCargado = (
                    doc_data["DocumentoCargado"]
                )
                documento_existente.Formato = doc_data["Formato"]
                documento_existente.Nombre = doc_data["Nombre"]

                resultado.append(documento_existente)

            continue

        nuevo_doc = DocumentacionORM(
            IdTipoDocumentacion=doc_data["IdTipoDocumentacion"],
            DocumentoCargado=doc_data["DocumentoCargado"],
            Formato=doc_data["Formato"],
            Nombre=doc_data["Nombre"],
        )

        db.add(nuevo_doc)
        db.flush()

        relacion = RelacionTipoDocumentacionORM(
            IdRegistroPersonal=id_registro_personal,
            IdDocumento=nuevo_doc.IdDocumento,
            IdVinculacionLaboral=id_vinculacion_laboral,
        )

        db.add(relacion)
        db.flush()
        resultado.append(nuevo_doc)

    db.flush()
    return resultado


@router.post(
    "/upload",
    status_code=status.HTTP_201_CREATED,
)
async def subir_documento_seguridad(
    payload: RegistrarDocumentosSeguridadSchema,
    db: Session = Depends(get_db),
):
    """
    Guarda documentos de seguridad de Selección.

    Comportamiento:
    - Si llega idVinculacionLaboral:
      trabaja exclusivamente sobre ese ciclo laboral.
    - Si no llega:
      busca por IdRegistroPersonal únicamente documentos sin vinculación.
      No sobrescribe PDFs legados ambiguos si existen ciclos previos.

    Esto protege los documentos de otros ciclos laborales.
    """

    try:
        id_registro_personal = payload.idRegistroPersonal
        id_vinculacion_laboral = payload.idVinculacionLaboral
        resultado = guardar_documentos_seguridad_sin_commit(payload, db)

        db.commit()

        for documento in resultado:
            db.refresh(documento)

        return {
            "ok": True,
            "IdRegistroPersonal": id_registro_personal,
            "IdVinculacionLaboral": id_vinculacion_laboral,
            "nombres": [
                documento.Nombre
                for documento in resultado
            ],
            **({"documentos": [
                {"IdDocumento": documento.IdDocumento, "Nombre": documento.Nombre,
                 "IdTipoDocumentacion": documento.IdTipoDocumentacion}
                for documento in resultado
                if documento.IdTipoDocumentacion == TIPO_PRUEBAS_CONOCIMIENTO
            ]} if any(doc.IdTipoDocumentacion == TIPO_PRUEBAS_CONOCIMIENTO
                      for doc in payload.documentos_seguridad) else {}),
        }

    except HTTPException:
        db.rollback()
        raise

    except Exception as error:
        db.rollback()

        raise HTTPException(
            status_code=500,
            detail=(
                "Error al subir documentos: "
                f"{error}"
            ),
        ) from error


@router.get(
    "/aspirante/{aspirante_id}",
    response_model=List[DocumentoSeguridadOut],
)
def listar_documentos_seguridad(
    aspirante_id: UUIDType,
    db: Session = Depends(get_db),
):
    docs = (
        db.query(DocumentoSeguridad)
        .filter(
            DocumentoSeguridad.aspirante_id
            == aspirante_id
        )
        .order_by(
            DocumentoSeguridad.creado_en.desc()
        )
        .all()
    )

    return docs


@router.delete("/{documento_id}")
def eliminar_documento(
    documento_id: UUIDType,
    db: Session = Depends(get_db),
):
    doc = (
        db.query(DocumentoSeguridad)
        .filter(
            DocumentoSeguridad.id == documento_id
        )
        .first()
    )

    if not doc:
        raise HTTPException(
            status_code=404,
            detail="Documento no existe",
        )

    try:
        path = Path(doc.ruta_archivo)

        if path.exists():
            path.unlink()

    except Exception:
        pass

    db.delete(doc)
    db.commit()

    return {"ok": True}


@router.delete(
    "/registro/{id_registro_personal}/tipo/{id_tipo_documentacion}"
)
def eliminar_documento_seguridad_por_tipo(
    id_registro_personal: int,
    id_tipo_documentacion: int,
    id_vinculacion_laboral: int | None = None,
    db: Session = Depends(get_db),
):
    """
    Elimina un documento de seguridad.

    Si recibe id_vinculacion_laboral:
    elimina únicamente el documento perteneciente a ese ciclo.

    Si no recibe id_vinculacion_laboral:
    solo puede eliminar documentos sin vinculación identificada.
    Un documento legacy ambiguo se bloquea si hay ciclos previos.
    """

    try:
        if id_vinculacion_laboral is not None:
            _validar_vinculacion_trabajador(
                db=db,
                id_registro_personal=id_registro_personal,
                id_vinculacion_laboral=id_vinculacion_laboral,
            )

        query_relacion = (
            db.query(RelacionTipoDocumentacionORM)
            .join(
                DocumentacionORM,
                RelacionTipoDocumentacionORM.IdDocumento
                == DocumentacionORM.IdDocumento,
            )
            .filter(
                RelacionTipoDocumentacionORM.IdRegistroPersonal
                == id_registro_personal,
                DocumentacionORM.IdTipoDocumentacion
                == id_tipo_documentacion,
            )
        )

        # Evitar eliminar documentos explícitamente ligados a otro ciclo.
        if id_vinculacion_laboral is not None:
            query_relacion = query_relacion.filter(
                RelacionTipoDocumentacionORM.IdVinculacionLaboral
                == id_vinculacion_laboral
            )
        else:
            query_relacion = query_relacion.filter(
                RelacionTipoDocumentacionORM.IdVinculacionLaboral.is_(None)
            )

        if id_tipo_documentacion == TIPO_PRUEBAS_CONOCIMIENTO:
            raise HTTPException(status_code=409, detail="Seleccione el IdDocumento de la prueba que desea eliminar.")

        relacion = query_relacion.first()

        if (
            id_vinculacion_laboral is None
            and id_tipo_documentacion in {67, 68, 73}
            and relacion is not None
            and _tiene_vinculaciones_previas(db, id_registro_personal)
        ):
            raise HTTPException(
                status_code=409,
                detail=(
                    "No se eliminó el documento sin ciclo identificado porque "
                    "el trabajador tiene vinculaciones anteriores. "
                    "Revise su ciclo antes de eliminarlo."
                ),
            )

        if not relacion:
            raise HTTPException(
                status_code=404,
                detail=(
                    "No existe documento de seguridad "
                    "para ese tipo, registro y vinculación."
                    if id_vinculacion_laboral is not None
                    else (
                        "No existe documento de seguridad "
                        "para ese tipo y registro."
                    )
                ),
            )

        documento = (
            db.query(DocumentacionORM)
            .filter(
                DocumentacionORM.IdDocumento
                == relacion.IdDocumento
            )
            .first()
        )

        db.delete(relacion)

        if documento:
            db.delete(documento)

        db.commit()

        return {
            "ok": True,
            "IdRegistroPersonal": id_registro_personal,
            "IdVinculacionLaboral": id_vinculacion_laboral,
            "detail": "Documento eliminado correctamente.",
        }

    except HTTPException:
        db.rollback()
        raise

    except Exception as error:
        db.rollback()

        raise HTTPException(
            status_code=500,
            detail=(
                "Error al eliminar documento: "
                f"{error}"
            ),
        ) from error

# Tipos individuales de la carpeta de Contratación.
# Dotación (36) y Otro sí (64) conservan su endpoint existente.
TIPOS_CONTRATACION_INDIVIDUALES = {20, 26, 27, 31, 37, 57, 62, 65, 74}


@router.delete(
    "/registro/{id_registro_personal}/tipo/{id_tipo_documentacion}/documento/{id_documento}"
)
def eliminar_documento_contratacion_exacto(
    id_registro_personal: int,
    id_tipo_documentacion: int,
    id_documento: int,
    id_vinculacion_laboral: int | None = None,
    db: Session = Depends(get_db),
    current=Depends(require_roles_ids(1, 2, 3, 5, 13, 15)),
):
    """Elimina exclusivamente el adjunto seleccionado de Contratación."""
    try:
        if id_tipo_documentacion not in TIPOS_CONTRATACION_INDIVIDUALES:
            raise HTTPException(status_code=400, detail="Tipo documental no habilitado para esta eliminación.")
        # Verificar la identidad real en BD, sin inferir el ciclo por la vista.
        relaciones = (
            db.query(RelacionTipoDocumentacionORM)
            .join(DocumentacionORM, RelacionTipoDocumentacionORM.IdDocumento == DocumentacionORM.IdDocumento)
            .filter(
                RelacionTipoDocumentacionORM.IdRegistroPersonal == id_registro_personal,
                RelacionTipoDocumentacionORM.IdDocumento == id_documento,
                DocumentacionORM.IdTipoDocumentacion == id_tipo_documentacion,
            )
            .with_for_update()
            .limit(2)
            .all()
        )
        if not relaciones:
            raise HTTPException(status_code=404, detail="No existe el documento seleccionado para este trabajador.")
        if len(relaciones) != 1:
            raise HTTPException(status_code=409, detail="La relación documental es ambigua. No se eliminó ningún archivo.")
        relacion = relaciones[0]
        ciclo_doc = relacion.IdVinculacionLaboral
        if id_vinculacion_laboral is not None and ciclo_doc != id_vinculacion_laboral:
            raise HTTPException(status_code=409, detail="El documento no pertenece al ciclo indicado.")

        ultimo_ciclo = db.execute(text("""
            SELECT "IdVinculacionLaboral", "NumeroCiclo", "EstadoVinculacion"
            FROM public."VinculacionLaboral"
            WHERE "IdRegistroPersonal" = :id
            ORDER BY "NumeroCiclo" DESC, "IdVinculacionLaboral" DESC
            LIMIT 1 FOR UPDATE
        """), {"id": id_registro_personal}).mappings().first()
        if ciclo_doc is not None:
            if (
                not ultimo_ciclo
                or ultimo_ciclo["IdVinculacionLaboral"] != ciclo_doc
                or str(ultimo_ciclo["EstadoVinculacion"] or "").strip().upper() not in {"EN_PROCESO", "ACTIVO"}
            ):
                raise HTTPException(status_code=409, detail="No se permite eliminar documentos de ciclos laborales históricos.")
        elif ultimo_ciclo and (
            ultimo_ciclo["NumeroCiclo"] != 1
            or str(ultimo_ciclo["EstadoVinculacion"] or "").strip().upper() not in {"EN_PROCESO", "ACTIVO"}
        ):
            raise HTTPException(status_code=409, detail="El documento sin ciclo identificado puede pertenecer a un histórico. No se eliminó.")

        # No borrar un documento compartido por otra relación.
        referencias = db.query(RelacionTipoDocumentacionORM).filter(
            RelacionTipoDocumentacionORM.IdDocumento == id_documento
        ).count()
        if referencias != 1:
            raise HTTPException(status_code=409, detail="El documento tiene relaciones adicionales. No se eliminó.")

        documento = db.query(DocumentacionORM).filter(
            DocumentacionORM.IdDocumento == id_documento
        ).first()
        if documento is None:
            raise HTTPException(status_code=404, detail="No existe el documento seleccionado.")

        db.delete(relacion)
        db.flush()
        db.delete(documento)
        db.commit()
        return {"ok": True, "IdDocumento": id_documento,
                "IdRegistroPersonal": id_registro_personal,
                "IdVinculacionLaboral": ciclo_doc}
    except HTTPException:
        db.rollback()
        raise
    except Exception as error:
        db.rollback()
        raise HTTPException(status_code=500, detail="No fue posible eliminar el documento seleccionado.") from error


@router.delete("/registro/{id_registro_personal}/pruebas/{id_documento}")
def eliminar_prueba_conocimiento(
    id_registro_personal: int,
    id_documento: int,
    id_vinculacion_laboral: int | None = None,
    db: Session = Depends(get_db),
    current=Depends(require_pruebas),
):
    """Elimina únicamente la prueba indicada, sin afectar otras relaciones."""
    try:
        if id_vinculacion_laboral is not None:
            _validar_vinculacion_trabajador(db, id_registro_personal, id_vinculacion_laboral)
            estado = db.execute(text('''SELECT "EstadoVinculacion" FROM public."VinculacionLaboral"
                WHERE "IdVinculacionLaboral" = :id'''), {"id": id_vinculacion_laboral}).scalar()
            if str(estado or "").upper().strip() not in {"EN_PROCESO", "ACTIVO"}:
                raise HTTPException(status_code=409, detail="El ciclo histórico es de solo consulta.")
        elif _tiene_vinculaciones_previas(db, id_registro_personal):
            raise HTTPException(status_code=409, detail="Debe identificar el ciclo laboral antes de eliminar.")

        documento = db.query(DocumentacionORM).filter(
            DocumentacionORM.IdDocumento == id_documento,
            DocumentacionORM.IdTipoDocumentacion == TIPO_PRUEBAS_CONOCIMIENTO,
        ).with_for_update().first()
        if documento is None:
            raise HTTPException(status_code=404, detail="Prueba no encontrada.")
        relaciones = db.query(RelacionTipoDocumentacionORM).filter(
            RelacionTipoDocumentacionORM.IdDocumento == id_documento,
        ).with_for_update().all()
        propias = [r for r in relaciones if r.IdRegistroPersonal == id_registro_personal
                   and r.IdVinculacionLaboral == id_vinculacion_laboral]
        if len(propias) != 1:
            raise HTTPException(status_code=404 if not propias else 409,
                                detail="No se identificó una relación documental única para el trabajador y ciclo.")
        db.delete(propias[0])
        db.flush()
        if len(relaciones) == 1:
            db.delete(documento)
        db.commit()
        return {"ok": True, "IdDocumento": id_documento}
    except HTTPException:
        db.rollback()
        raise
    except Exception as error:
        db.rollback()
        raise HTTPException(status_code=500, detail="No fue posible eliminar la prueba.") from error
