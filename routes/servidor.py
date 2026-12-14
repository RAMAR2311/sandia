"""Rutas públicas y administrativas para la gestión de servidor y copias de seguridad del proveedor."""

import hashlib
import hmac

from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, send_file, session, url_for
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.utils import secure_filename

from commands import (
    PREFIJO_ARCHIVO,
    PREFIJO_BACKUP_COMPLETO,
    _directorio_backups,
    generar_respaldo_completo,
    listar_respaldos,
    obtener_estadisticas_respaldo,
)
from forms import SoloCsrfForm
from models import ServerPayment, db
from utils import obtener_hora_bogota

bp = Blueprint("servidor", __name__, url_prefix="/servidor")

MESES_NOMBRES = [
    "Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio",
    "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre"
]

_SESSION_DEV_BACKUP_KEY = "dev_backup_token_sha256"


@bp.route("/confirmar-pago", methods=["GET", "POST"])
def confirmar_pago():
    """Ruta de confirmación de pago protegida por token firmado y PIN de seguridad del proveedor."""
    token = request.args.get("token") or request.form.get("token")
    if not token:
        return render_template(
            "servidor/confirmar_pago.html",
            error_token="No se proporcionó un token de confirmación de pago.",
        ), 400

    serializer = URLSafeTimedSerializer(current_app.config["SECRET_KEY"])
    try:
        data = serializer.loads(token, salt="server-payment-salt")
        anio = int(data.get("anio"))
        mes = int(data.get("mes"))
    except (SignatureExpired, BadSignature, TypeError, ValueError, KeyError):
        return render_template(
            "servidor/confirmar_pago.html",
            error_token="El enlace o token de confirmación es inválido, está corrupto o ha expirado.",
        ), 400

    mes_nombre = MESES_NOMBRES[mes - 1] if 1 <= mes <= 12 else str(mes)
    pago = ServerPayment.query.filter_by(anio=anio, mes=mes, estado="pagado").first()

    # Si ya está registrado como pagado previamente
    if pago and request.method == "GET":
        return render_template(
            "servidor/confirmar_pago.html",
            token=token,
            anio=anio,
            mes=mes,
            mes_nombre=mes_nombre,
            ya_pagado=True,
            pago=pago,
        )

    # Procesamiento del formulario POST con PIN
    if request.method == "POST":
        pin_ingresado = request.form.get("pin", "").strip()
        pin_esperado = str(current_app.config.get("PIN_CONFIRMACION_SERVIDOR", "9876")).strip()

        if pin_ingresado == pin_esperado:
            if not pago:
                pago = ServerPayment(
                    anio=anio,
                    mes=mes,
                    estado="pagado",
                    fecha_pago=obtener_hora_bogota(),
                    observacion="Confirmado con PIN del proveedor vía WhatsApp",
                )
                db.session.add(pago)
            else:
                pago.estado = "pagado"
                pago.fecha_pago = obtener_hora_bogota()
                pago.observacion = "Re-confirmado con PIN del proveedor"
            db.session.commit()

            return render_template(
                "servidor/confirmar_pago.html",
                token=token,
                anio=anio,
                mes=mes,
                mes_nombre=mes_nombre,
                ya_pagado=True,
                recien_confirmado=True,
                pago=pago,
            )
        else:
            error_pin = "🚨 PIN de confirmación incorrecto. Inténtalo nuevamente."
            return render_template(
                "servidor/confirmar_pago.html",
                token=token,
                anio=anio,
                mes=mes,
                mes_nombre=mes_nombre,
                ya_pagado=False,
                error_pin=error_pin,
            ), 422

    return render_template(
        "servidor/confirmar_pago.html",
        token=token,
        anio=anio,
        mes=mes,
        mes_nombre=mes_nombre,
        ya_pagado=False,
    )


# ---------------------------------------------------------------------------
# Respaldo Remoto y Panel Exclusivo de Desarrolladores (protegido por BACKUP_API_TOKEN)
# ---------------------------------------------------------------------------


def _extraer_token_peticion() -> str:
    auth_header = (request.headers.get("Authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    header_tok = (request.headers.get("X-Backup-Token") or "").strip()
    if header_tok:
        return header_tok
    return (request.args.get("token") or "").strip()


def _validar_token_backup():
    """Verifica el token secreto del proveedor en header Authorization/X-Backup-Token o query param."""
    token_esperado = (current_app.config.get("BACKUP_API_TOKEN") or "").strip()
    if not token_esperado:
        return jsonify({"ok": False, "error": "BACKUP_API_TOKEN no está configurado en el servidor."}), 503

    token_recibido = _extraer_token_peticion()
    if not token_recibido or not hmac.compare_digest(
        token_recibido.encode("utf-8"), token_esperado.encode("utf-8")
    ):
        return jsonify({"ok": False, "error": "Token de respaldo inválido o ausente."}), 401

    return None


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _sesion_dev_backup_valida() -> bool:
    token_esperado = (current_app.config.get("BACKUP_API_TOKEN") or "").strip()
    if not token_esperado:
        return False

    token_recibido = _extraer_token_peticion()
    if token_recibido and hmac.compare_digest(token_recibido.encode("utf-8"), token_esperado.encode("utf-8")):
        session[_SESSION_DEV_BACKUP_KEY] = _hash_token(token_esperado)
        return True

    guardado = (session.get(_SESSION_DEV_BACKUP_KEY) or "").strip()
    esperado_hash = _hash_token(token_esperado)
    return bool(guardado) and hmac.compare_digest(guardado.encode("utf-8"), esperado_hash.encode("utf-8"))


def _resolver_archivo_backup(nombre: str):
    """Valida que el archivo pertenezca al directorio de backups y tenga extensión permitida."""
    limpio = secure_filename(nombre)
    if not limpio or limpio != nombre:
        abort(404)
    es_valido = (
        (limpio.startswith(PREFIJO_BACKUP_COMPLETO) and limpio.endswith(".zip"))
        or (limpio.startswith(PREFIJO_ARCHIVO) and limpio.endswith(".sql.gz"))
    )
    if not es_valido:
        abort(404)

    base = _directorio_backups().resolve()
    ruta = (base / limpio).resolve()
    if ruta.parent != base or not ruta.is_file():
        abort(404)
    return ruta


@bp.route("/backups", methods=["GET", "POST"])
def backups_panel():
    """Panel web exclusivo para desarrolladores/proveedores (oculto al cliente)."""
    token_esperado = (current_app.config.get("BACKUP_API_TOKEN") or "").strip()
    if not token_esperado:
        return render_template(
            "servidor/backups.html",
            autenticado=False,
            sin_token_configurado=True,
            error_auth=None,
            stats=None,
            respaldos=[],
            form_csrf=SoloCsrfForm(),
        ), 503

    error_auth = None
    if request.method == "POST":
        form = SoloCsrfForm()
        if not form.validate_on_submit():
            error_auth = "Solicitud inválida (CSRF). Recarga la página."
        else:
            token_ingresado = (request.form.get("token") or "").strip()
            if token_ingresado and hmac.compare_digest(
                token_ingresado.encode("utf-8"), token_esperado.encode("utf-8")
            ):
                session[_SESSION_DEV_BACKUP_KEY] = _hash_token(token_esperado)
                return redirect(url_for("servidor.backups_panel"))
            error_auth = "Token de desarrollador incorrecto."

    if request.args.get("token") and _sesion_dev_backup_valida():
        return redirect(url_for("servidor.backups_panel"))

    if not _sesion_dev_backup_valida():
        return render_template(
            "servidor/backups.html",
            autenticado=False,
            sin_token_configurado=False,
            error_auth=error_auth,
            stats=None,
            respaldos=[],
            form_csrf=SoloCsrfForm(),
        ), 401

    stats = obtener_estadisticas_respaldo()
    respaldos = listar_respaldos()
    return render_template(
        "servidor/backups.html",
        autenticado=True,
        sin_token_configurado=False,
        error_auth=None,
        stats=stats,
        respaldos=respaldos,
        form_csrf=SoloCsrfForm(),
    )


@bp.route("/backups/salir", methods=["POST"])
def backups_salir():
    form = SoloCsrfForm()
    if form.validate_on_submit():
        session.pop(_SESSION_DEV_BACKUP_KEY, None)
        flash("Sesión de panel de desarrollador cerrada.", "info")
    return redirect(url_for("servidor.backups_panel"))


@bp.route("/backups/generar", methods=["POST"])
def backups_generar():
    if not _sesion_dev_backup_valida():
        abort(401)
    form = SoloCsrfForm()
    if not form.validate_on_submit():
        flash("Solicitud inválida (CSRF). Inténtalo de nuevo.", "danger")
        return redirect(url_for("servidor.backups_panel"))

    descargar = request.form.get("descargar") == "1"
    try:
        resultado = generar_respaldo_completo(creado_por="desarrollador_panel", incluir_env=False)
    except Exception as exc:
        current_app.logger.exception("Error al generar respaldo desde panel de desarrollador")
        flash(f"No se pudo generar el respaldo: {exc}", "danger")
        return redirect(url_for("servidor.backups_panel"))

    current_app.logger.info(
        "Respaldo completo %s generado desde panel de desarrollador (motor=%s, archivos=%d)",
        resultado["nombre"],
        resultado["motor_bd"],
        resultado["uploads_archivos"],
    )

    if descargar:
        return send_file(
            resultado["archivo"],
            as_attachment=True,
            download_name=resultado["nombre"],
            mimetype="application/zip",
        )

    tamano_mb = resultado["tamano_bytes"] / (1024 * 1024)
    flash(
        f"Respaldo guardado correctamente: {resultado['nombre']} "
        f"({tamano_mb:.2f} MB · {resultado['uploads_archivos']} archivo(s) adjunto(s)).",
        "success",
    )
    return redirect(url_for("servidor.backups_panel"))


@bp.route("/backups/<nombre>/descargar")
def backups_descargar_archivo(nombre):
    if not _sesion_dev_backup_valida():
        abort(401)
    ruta = _resolver_archivo_backup(nombre)
    mimetype = "application/zip" if ruta.suffix == ".zip" else "application/gzip"
    return send_file(ruta, as_attachment=True, download_name=ruta.name, mimetype=mimetype)


@bp.route("/backups/<nombre>/eliminar", methods=["POST"])
def backups_eliminar_archivo(nombre):
    if not _sesion_dev_backup_valida():
        abort(401)
    form = SoloCsrfForm()
    if not form.validate_on_submit():
        flash("Solicitud inválida (CSRF).", "danger")
        return redirect(url_for("servidor.backups_panel"))

    ruta = _resolver_archivo_backup(nombre)
    try:
        ruta.unlink()
    except OSError as exc:
        current_app.logger.exception("No se pudo eliminar respaldo %s", ruta.name)
        flash(f"No se pudo eliminar la copia: {exc}", "danger")
    else:
        current_app.logger.info("Respaldo %s eliminado desde panel de desarrollador", ruta.name)
        flash(f"Copia '{ruta.name}' eliminada.", "info")
    return redirect(url_for("servidor.backups_panel"))


@bp.route("/backup/estado", methods=["GET"])
def backup_estado():
    """Consulta remota del estado de la BD, archivos y últimas copias del cliente."""
    error = _validar_token_backup()
    if error is not None:
        return error

    stats = obtener_estadisticas_respaldo()
    respaldos = listar_respaldos()[:10]
    ultimo = stats.get("ultimo_backup")
    return jsonify({
        "ok": True,
        "motor_bd": stats["motor_etiqueta"],
        "es_sqlite": stats["es_sqlite"],
        "herramienta_ok": stats["herramienta_ok"],
        "uploads_archivos": stats["uploads_archivos"],
        "uploads_bytes": stats["uploads_bytes"],
        "backups_cantidad": stats["backups_cantidad"],
        "backups_bytes": stats["backups_bytes"],
        "ultimo_backup": {
            "nombre": ultimo["nombre"],
            "fecha": ultimo["fecha"].isoformat(),
            "tamano_bytes": ultimo["tamano_bytes"],
            "motor_bd": ultimo["motor_bd"],
            "uploads_archivos": ultimo["uploads_archivos"],
        } if ultimo else None,
        "respaldos": [
            {
                "nombre": r["nombre"],
                "fecha": r["fecha"].isoformat(),
                "tamano_bytes": r["tamano_bytes"],
                "tipo": r["tipo"],
            }
            for r in respaldos
        ],
    })


@bp.route("/backup/descargar", methods=["GET", "POST"])
def backup_descargar():
    """Genera (o reutiliza si ?usar_ultimo=1) y descarga el paquete .zip completo para el proveedor."""
    error = _validar_token_backup()
    if error is not None:
        return error

    usar_ultimo = request.args.get("usar_ultimo") == "1"
    if usar_ultimo:
        respaldos_zip = [r for r in listar_respaldos() if r["tipo"] == "completo_zip"]
        if respaldos_zip:
            ultimo = respaldos_zip[0]
            current_app.logger.info("Descarga remota de respaldo existente %s por proveedor", ultimo["nombre"])
            return send_file(
                ultimo["ruta"],
                as_attachment=True,
                download_name=ultimo["nombre"],
                mimetype="application/zip",
            )

    try:
        resultado = generar_respaldo_completo(creado_por="proveedor_api", incluir_env=False)
    except Exception as exc:
        current_app.logger.exception("Error generando respaldo remoto para proveedor")
        return jsonify({"ok": False, "error": f"No se pudo generar el respaldo: {exc}"}), 500

    current_app.logger.info(
        "Respaldo completo %s generado y descargado por proveedor API (motor=%s, archivos=%d)",
        resultado["nombre"],
        resultado["motor_bd"],
        resultado["uploads_archivos"],
    )
    return send_file(
        resultado["archivo"],
        as_attachment=True,
        download_name=resultado["nombre"],
        mimetype="application/zip",
    )
