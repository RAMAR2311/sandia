"""Rutas públicas y administrativas para la gestión y confirmación del pago de mensualidad del servidor."""

import hmac

from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, send_file, url_for
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

from commands import generar_respaldo_completo, listar_respaldos, obtener_estadisticas_respaldo
from models import ServerPayment, db
from utils import obtener_hora_bogota

bp = Blueprint("servidor", __name__, url_prefix="/servidor")

MESES_NOMBRES = [
    "Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio",
    "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre"
]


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
# Respaldo Remoto para el Proveedor (protegido por BACKUP_API_TOKEN)
# ---------------------------------------------------------------------------


def _validar_token_backup():
    """Verifica el token secreto del proveedor en header Authorization/X-Backup-Token o query param."""
    token_esperado = (current_app.config.get("BACKUP_API_TOKEN") or "").strip()
    if not token_esperado:
        return jsonify({"ok": False, "error": "BACKUP_API_TOKEN no está configurado en el servidor."}), 503

    auth_header = (request.headers.get("Authorization") or "").strip()
    token_recibido = ""
    if auth_header.lower().startswith("bearer "):
        token_recibido = auth_header[7:].strip()
    if not token_recibido:
        token_recibido = (request.headers.get("X-Backup-Token") or "").strip()
    if not token_recibido:
        token_recibido = (request.args.get("token") or "").strip()

    if not token_recibido or not hmac.compare_digest(
        token_recibido.encode("utf-8"), token_esperado.encode("utf-8")
    ):
        return jsonify({"ok": False, "error": "Token de respaldo inválido o ausente."}), 401

    return None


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
