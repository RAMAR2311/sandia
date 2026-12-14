"""VetCare · fábrica de la aplicación Flask.

Arranque estricto: si faltan ``SECRET_KEY`` o ``DATABASE_URL`` en el entorno la
aplicación se niega a iniciar. Nunca hay credenciales por defecto.
"""

import logging
import os
from datetime import timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path

from dotenv import load_dotenv

# Carga explícita del .env ANTES de leer cualquier variable de entorno.
load_dotenv()

import click  # noqa: E402
from flask import Flask, jsonify, render_template, request, url_for  # noqa: E402
from flask_login import LoginManager  # noqa: E402
from flask_migrate import Migrate  # noqa: E402
from flask_wtf.csrf import CSRFError, CSRFProtect  # noqa: E402
from sqlalchemy import select  # noqa: E402
from werkzeug.exceptions import HTTPException  # noqa: E402
from werkzeug.middleware.proxy_fix import ProxyFix  # noqa: E402

import utils  # noqa: E402
from models import ESPECIES, ROLES, SEXOS, TAMANOS, ConfiguracionSistema, Usuario, db  # noqa: E402

BASE_DIR = Path(__file__).resolve().parent

login_manager = LoginManager()
migrate = Migrate()
csrf = CSRFProtect()


# ---------------------------------------------------------------------------
# Lectura estricta del entorno
# ---------------------------------------------------------------------------


def _requerir_env(nombre: str) -> str:
    valor = os.environ.get(nombre, "").strip()
    if not valor:
        raise RuntimeError(f"Falta {nombre}: defínela en el archivo .env (mira .env.example).")
    return valor


def _env_bool(nombre: str, predeterminado: bool = False) -> bool:
    valor = os.environ.get(nombre)
    if valor is None or valor.strip() == "":
        return predeterminado
    return valor.strip().lower() in ("1", "true", "si", "sí", "yes", "on")


def _env_int(nombre: str, predeterminado: int) -> int:
    valor = os.environ.get(nombre, "").strip()
    try:
        return int(valor) if valor else predeterminado
    except ValueError as exc:
        raise RuntimeError(f"{nombre} debe ser un número entero, no {valor!r}.") from exc


def _detectar_driver_postgres() -> str:
    try:
        import psycopg
        from psycopg import pq
        pq.import_from_libpq()
        return "psycopg"
    except Exception:
        return "psycopg2"


def _normalizar_url_postgres(url: str) -> str:
    """Acepta solo PostgreSQL y selecciona automáticamente el driver disponible (psycopg o psycopg2)."""
    if url.startswith("sqlite:") and _env_bool("ALLOW_SQLITE_LOCAL", False):
        return url

    driver = _detectar_driver_postgres()

    if url.startswith("postgres://"):
        url = f"postgresql+{driver}://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = f"postgresql+{driver}://" + url[len("postgresql://"):]
    elif url.startswith("postgresql+psycopg://") and driver == "psycopg2":
        url = "postgresql+psycopg2://" + url[len("postgresql+psycopg://"):]

    if not (url.startswith("postgresql+psycopg://") or url.startswith("postgresql+psycopg2://")):
        raise RuntimeError(
            "VetCare solo soporta PostgreSQL: DATABASE_URL debe ser una URL de conexión válida a PostgreSQL."
        )

    if _env_bool("ALLOW_SQLITE_LOCAL", False):
        import socket
        from sqlalchemy.engine import make_url
        try:
            parsed = make_url(url)
            host = parsed.host or "127.0.0.1"
            port = int(parsed.port or 5432)
            with socket.create_connection((host, port), timeout=0.6):
                pass
        except Exception:
            sqlite_path = (BASE_DIR / "vetcare_local.db").as_posix()
            return f"sqlite:///{sqlite_path}"

    return url


# ---------------------------------------------------------------------------
# Fábrica
# ---------------------------------------------------------------------------


def create_app(config_override: dict | None = None) -> Flask:
    app = Flask(__name__, static_folder="static", template_folder="templates")

    configuracion = {
        "SECRET_KEY": _requerir_env("SECRET_KEY"),
        "SQLALCHEMY_DATABASE_URI": _requerir_env("DATABASE_URL"),
        "SQLALCHEMY_TRACK_MODIFICATIONS": False,
        "SQLALCHEMY_ENGINE_OPTIONS": {
            "pool_pre_ping": True,
            # Toda sesión SQL trabaja en hora de Bogotá: date(fecha) agrupa por día colombiano.
            "connect_args": {"options": "-c timezone=America/Bogota"},
        },
        "SESSION_COOKIE_HTTPONLY": True,
        "SESSION_COOKIE_SAMESITE": "Lax",
        "SESSION_COOKIE_SECURE": _env_bool("SESSION_COOKIE_SECURE", False),
        "PERMANENT_SESSION_LIFETIME": timedelta(hours=_env_int("SESSION_HOURS", 12)),
        "MAX_CONTENT_LENGTH": _env_int("MAX_UPLOAD_MB", 20) * 1024 * 1024,
        "UPLOAD_FOLDER": str(BASE_DIR / os.environ.get("UPLOAD_FOLDER", "static/uploads")),
        # El token CSRF vive lo mismo que la sesión: un POS abierto horas no debe fallar.
        "WTF_CSRF_TIME_LIMIT": None,
        "NOMBRE_APP": "VetCare",
        "VALOR_MENSUALIDAD_SERVIDOR": os.environ.get("VALOR_MENSUALIDAD_SERVIDOR", "100.000"),
        "PIN_CONFIRMACION_SERVIDOR": os.environ.get("PIN_CONFIRMACION_SERVIDOR", "9876"),
        "FECHA_INICIO_COBRO_SERVIDOR": os.environ.get("FECHA_INICIO_COBRO_SERVIDOR", "2026-10-01"),
        "BACKUP_API_TOKEN": os.environ.get("BACKUP_API_TOKEN", "").strip(),
    }
    if config_override:
        configuracion.update(config_override)
    configuracion["SQLALCHEMY_DATABASE_URI"] = _normalizar_url_postgres(configuracion["SQLALCHEMY_DATABASE_URI"])
    if configuracion["SQLALCHEMY_DATABASE_URI"].startswith("sqlite:"):
        configuracion["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_pre_ping": True}
    app.config.update(configuracion)

    if _env_bool("BEHIND_PROXY", False):
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

    app.jinja_env.trim_blocks = True
    app.jinja_env.lstrip_blocks = True

    _configurar_logging(app)

    db.init_app(app)
    migrate.init_app(app, db, directory=str(BASE_DIR / "migrations"))
    csrf.init_app(app)
    login_manager.init_app(app)
    login_manager.login_view = "auth.login"
    login_manager.login_message = "Inicia sesión para continuar."
    login_manager.login_message_category = "warning"

    @login_manager.user_loader
    def cargar_usuario(usuario_id):
        try:
            return db.session.get(Usuario, int(usuario_id))
        except (TypeError, ValueError):
            return None

    _registrar_blueprints(app)
    _registrar_plantillas(app)
    _registrar_manejadores_errores(app)
    _registrar_comandos(app)

    Path(app.config["UPLOAD_FOLDER"]).mkdir(parents=True, exist_ok=True)

    with app.app_context():
        try:
            from sqlalchemy import text
            db.session.execute(text("ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS permisos_json TEXT DEFAULT '{}'"))
            db.session.execute(text("ALTER TABLE consultas_medicas ADD COLUMN IF NOT EXISTS receta_items_json TEXT"))
            db.session.execute(text("ALTER TABLE examenes_laboratorio ADD COLUMN IF NOT EXISTS fecha_programada TIMESTAMP WITH TIME ZONE"))
            db.session.execute(text("ALTER TABLE examenes_laboratorio ADD COLUMN IF NOT EXISTS observaciones TEXT"))
            db.session.commit()
        except Exception:
            db.session.rollback()

    return app


# ---------------------------------------------------------------------------
# Piezas de la fábrica
# ---------------------------------------------------------------------------


def _configurar_logging(app: Flask) -> None:
    nivel = getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO)
    app.logger.setLevel(nivel)
    ruta = os.environ.get("LOG_FILE", "").strip()
    if ruta and not app.testing:
        archivo = BASE_DIR / ruta
        archivo.parent.mkdir(parents=True, exist_ok=True)
        manejador = RotatingFileHandler(archivo, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8")
        manejador.setLevel(nivel)
        manejador.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(module)s] %(message)s"))
        app.logger.addHandler(manejador)


def _registrar_blueprints(app: Flask) -> None:
    from routes.admin import bp as admin_bp
    from routes.agenda import bp as agenda_bp
    from routes.api import bp as api_bp
    from routes.gastos import bp as gastos_bp
    from routes.auth import bp as auth_bp
    from routes.dashboard import bp as dashboard_bp
    from routes.historias import bp as historias_bp
    from routes.inventario import bp as inventario_bp
    from routes.mascotas import bp as mascotas_bp
    from routes.pos import bp as pos_bp
    from routes.reportes import bp as reportes_bp
    from routes.spa import bp as spa_bp
    from routes.tutores import bp as tutores_bp
    from routes.consentimientos import bp_consentimientos, guardar_firma_publica
    from routes.certificados import bp_certificados
    from routes.servidor import bp as servidor_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(dashboard_bp)
    app.register_blueprint(tutores_bp)
    app.register_blueprint(mascotas_bp)
    app.register_blueprint(historias_bp)
    app.register_blueprint(bp_consentimientos)
    app.register_blueprint(bp_certificados)
    app.register_blueprint(inventario_bp)
    app.register_blueprint(pos_bp)
    app.register_blueprint(spa_bp)
    app.register_blueprint(reportes_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(agenda_bp)
    app.register_blueprint(gastos_bp)
    app.register_blueprint(api_bp)
    app.register_blueprint(servidor_bp)
    csrf.exempt(servidor_bp)
    csrf.exempt(guardar_firma_publica)



def _registrar_plantillas(app: Flask) -> None:
    from routes.dashboard import modulos_para

    app.jinja_env.filters["cop"] = utils.formato_cop
    app.jinja_env.filters["fecha"] = utils.formato_fecha
    app.jinja_env.filters["fecha_hora"] = lambda valor: utils.formato_fecha(valor, con_hora=True)
    app.jinja_env.filters["hora"] = utils.formato_hora
    app.jinja_env.filters["fecha_larga"] = utils.fecha_larga
    app.jinja_env.filters["kg"] = utils.formato_kg
    app.jinja_env.filters["fecha_iso"] = lambda v: v.strftime("%Y-%m-%d") if (v and hasattr(v, "strftime")) else (str(v) if v else "")
    app.jinja_env.filters["fecha_hora_iso"] = lambda v: v.strftime("%Y-%m-%dT%H:%M") if (v and hasattr(v, "strftime")) else (str(v) if v else "")

    def foto_mascota(mascota, mini=True):
        """URL de la foto (o miniatura) de una mascota; ``None`` si no tiene."""
        if not getattr(mascota, "foto", None):
            return None
        nombre = f"{utils.PREFIJO_MINIATURA}{mascota.foto}" if mini else mascota.foto
        return url_for("static", filename=f"uploads/mascotas/{nombre}")

    app.jinja_env.globals["foto_mascota"] = foto_mascota

    def static_url(nombre_archivo: str) -> str:
        """URL de un archivo estático con versión por fecha de modificación (evita caché vieja)."""
        ruta = Path(app.static_folder) / nombre_archivo
        try:
            version = int(ruta.stat().st_mtime)
        except OSError:
            version = 0
        return url_for("static", filename=nombre_archivo, v=version)

    app.jinja_env.globals["static_url"] = static_url

    @app.context_processor
    def inyectar_globales():
        from flask_login import current_user

        try:
            clinica = ConfiguracionSistema.datos_clinica()
        except Exception:  # la página de error debe renderizar aunque la base falle
            db.session.rollback()
            app.logger.exception("No se pudo leer la configuración de la clínica")
            clinica = {"nombre": "Sandía", "subtitulo": "Medicina y Spa Veterinario"}
        rol = current_user.rol if current_user.is_authenticated else None
        return {
            "clinica": clinica,
            "ahora": utils.obtener_hora_bogota(),
            "ROLES": ROLES,
            "ESPECIES": ESPECIES,
            "SEXOS": SEXOS,
            "TAMANOS": TAMANOS,
            "modulos_menu": modulos_para(rol, usuario=current_user) if (current_user and current_user.is_authenticated) else [],
        }

    @app.context_processor
    def inyectar_pago_servidor():
        pago = calcular_estado_pago_servidor(app)
        return {"pago_servidor": pago}

    @app.before_request
    def verificar_licencia_servidor():
        # Excluir modo pruebas y recursos estáticos/pago
        if app.config.get("TESTING"):
            return None
        if request.endpoint in ("static", "servidor.confirmar_pago", "auth.logout"):
            return None
        if request.path.startswith("/static/") or request.path.startswith("/servidor/"):
            return None

        pago = calcular_estado_pago_servidor(app)
        if pago and pago.get("estado") == "vencido":
            return render_template("servidor/bloqueo_licencia.html", pago_servidor=pago), 402


def calcular_estado_pago_servidor(app: Flask) -> dict | None:
    """Calcula el estado de la mensualidad del servidor Zenic según el calendario y pagos en BD."""
    import urllib.parse
    from datetime import date
    from itsdangerous import URLSafeTimedSerializer
    from models import ServerPayment

    try:
        ahora = utils.obtener_hora_bogota()
        anio_actual = ahora.year
        mes_actual = ahora.month
        dia_actual = ahora.day

        MESES_NOMBRES = [
            "Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio",
            "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre"
        ]
        mes_nombre = MESES_NOMBRES[mes_actual - 1] if 1 <= mes_actual <= 12 else str(mes_actual)

        # Fecha de inicio del cobro (1 de Octubre de 2026 / Vencimiento 15 de Octubre)
        inicio_str = app.config.get("FECHA_INICIO_COBRO_SERVIDOR", "2026-10-01")
        try:
            partes = [int(p) for p in inicio_str.split("-")]
            fecha_inicio = date(partes[0], partes[1], partes[2] if len(partes) > 2 else 1)
        except Exception:
            fecha_inicio = date(2026, 10, 1)

        fecha_hoy = date(anio_actual, mes_actual, dia_actual)
        monto = app.config.get("VALOR_MENSUALIDAD_SERVIDOR", "100.000")

        # Si aún no llegamos a la fecha de inicio del cobro (ej. Septiembre 2026)
        if fecha_hoy < fecha_inicio:
            serializer = URLSafeTimedSerializer(app.config["SECRET_KEY"])
            token = serializer.dumps({"anio": fecha_inicio.year, "mes": fecha_inicio.month}, salt="server-payment-salt")
            try:
                confirmar_url = url_for("servidor.confirmar_pago", token=token, _external=True)
            except Exception:
                confirmar_url = f"/servidor/confirmar-pago?token={token}"
            mensaje_wa = (
                f"Hola, adjunto el comprobante de pago de la mensualidad del servidor Zenic (${monto} COP) para {MESES_NOMBRES[fecha_inicio.month - 1]} {fecha_inicio.year}.\n\n"
                f"Para confirmar mi pago en el sistema con 1 solo clic, toca aquí:\n{confirmar_url}"
            )
            whatsapp_url = f"https://wa.me/573115643557?text={urllib.parse.quote(mensaje_wa)}"

            return {
                "estado": "al_dia",
                "pagado": True,
                "mes_nombre": MESES_NOMBRES[fecha_inicio.month - 1],
                "mes": fecha_inicio.month,
                "anio": fecha_inicio.year,
                "dia": dia_actual,
                "monto": monto,
                "dias_restantes": 0,
                "dias_gabela": 0,
                "whatsapp_url": whatsapp_url,
                "confirmar_url": confirmar_url,
                "nu_llave": "@QEI910",
                "nequi_num": "3505422186",
            }

        # A partir de la fecha de inicio (Octubre 2026 en adelante)
        # 1. Verificar si existe algún mes anterior que haya quedado impago (deuda histórica)
        cursor_anio = fecha_inicio.year
        cursor_mes = fecha_inicio.month
        meses_anteriores_impagos = []

        while (cursor_anio < anio_actual) or (cursor_anio == anio_actual and cursor_mes < mes_actual):
            pago_historico = ServerPayment.query.filter_by(anio=cursor_anio, mes=cursor_mes, estado="pagado").first()
            if not pago_historico:
                meses_anteriores_impagos.append((cursor_anio, cursor_mes))
            cursor_mes += 1
            if cursor_mes > 12:
                cursor_mes = 1
                cursor_anio += 1

        # Si hay un mes anterior sin pagar, el sistema se bloquea por ese mes pendiente más antiguo
        if meses_anteriores_impagos:
            anio_pendiente, mes_pendiente = meses_anteriores_impagos[0]
            nombre_pendiente = MESES_NOMBRES[mes_pendiente - 1]
            serializer = URLSafeTimedSerializer(app.config["SECRET_KEY"])
            token = serializer.dumps({"anio": anio_pendiente, "mes": mes_pendiente}, salt="server-payment-salt")
            try:
                confirmar_url = url_for("servidor.confirmar_pago", token=token, _external=True)
            except Exception:
                confirmar_url = f"/servidor/confirmar-pago?token={token}"

            mensaje_wa = (
                f"Hola, adjunto el comprobante de pago de la mensualidad vencida del servidor Zenic (${monto} COP) para {nombre_pendiente} {anio_pendiente}.\n\n"
                f"Para confirmar mi pago en el sistema con 1 solo clic, toca aquí:\n{confirmar_url}"
            )
            whatsapp_url = f"https://wa.me/573115643557?text={urllib.parse.quote(mensaje_wa)}"

            return {
                "estado": "vencido",
                "pagado": False,
                "mes_nombre": nombre_pendiente,
                "mes": mes_pendiente,
                "anio": anio_pendiente,
                "dia": dia_actual,
                "monto": monto,
                "dias_restantes": 0,
                "dias_gabela": 0,
                "whatsapp_url": whatsapp_url,
                "confirmar_url": confirmar_url,
                "nu_llave": "@QEI910",
                "nequi_num": "3505422186",
            }

        # 2. Evaluación del mes actual
        pago_db = ServerPayment.query.filter_by(anio=anio_actual, mes=mes_actual, estado="pagado").first()

        serializer = URLSafeTimedSerializer(app.config["SECRET_KEY"])
        token = serializer.dumps({"anio": anio_actual, "mes": mes_actual}, salt="server-payment-salt")

        try:
            confirmar_url = url_for("servidor.confirmar_pago", token=token, _external=True)
        except Exception:
            confirmar_url = f"/servidor/confirmar-pago?token={token}"

        mensaje_wa = (
            f"Hola, adjunto el comprobante de pago de la mensualidad del servidor Zenic (${monto} COP) para {mes_nombre} {anio_actual}.\n\n"
            f"Para confirmar mi pago en el sistema con 1 solo clic, toca aquí:\n{confirmar_url}"
        )
        whatsapp_url = f"https://wa.me/573115643557?text={urllib.parse.quote(mensaje_wa)}"

        if pago_db:
            estado = "pagado"
            dias_restantes = 0
            dias_gabela = 0
        else:
            if 1 <= dia_actual <= 6:
                estado = "al_dia"
                dias_restantes = 15 - dia_actual
                dias_gabela = 5
            elif 7 <= dia_actual <= 14:
                estado = "preventivo"
                dias_restantes = 15 - dia_actual
                dias_gabela = 5
            elif dia_actual == 15:
                estado = "hoy"
                dias_restantes = 0
                dias_gabela = 5
            elif 16 <= dia_actual <= 20:
                estado = "gabela"
                dias_restantes = 0
                dias_gabela = 20 - dia_actual + 1
            else:  # Día 21 en adelante (gabela de 5 días agotada)
                estado = "vencido"
                dias_restantes = 0
                dias_gabela = 0

        return {
            "estado": estado,
            "pagado": (estado == "pagado"),
            "mes_nombre": mes_nombre,
            "mes": mes_actual,
            "anio": anio_actual,
            "dia": dia_actual,
            "monto": monto,
            "dias_restantes": dias_restantes,
            "dias_gabela": dias_gabela,
            "whatsapp_url": whatsapp_url,
            "confirmar_url": confirmar_url,
            "nu_llave": "@QEI910",
            "nequi_num": "3505422186",
        }
    except Exception:
        app.logger.warning("No se pudo calcular el estado de pago del servidor", exc_info=True)
        return None




def _quiere_json() -> bool:
    return request.path.startswith("/api/") or request.is_json or request.accept_mimetypes.best == "application/json"


def _registrar_manejadores_errores(app: Flask) -> None:
    @app.errorhandler(CSRFError)
    def csrf_invalido(error):
        app.logger.warning("CSRF inválido en %s: %s", request.path, error.description)
        if _quiere_json():
            return jsonify(error="Sesión expirada o token inválido. Recarga la página."), 400
        return render_template(
            "errores/400.html",
            descripcion="El formulario expiró o el token de seguridad no es válido. Recarga la página e inténtalo de nuevo.",
        ), 400

    @app.errorhandler(HTTPException)
    def error_http(error):
        # 403, 404, 405, 429... se muestran tal cual, con su propia página.
        if _quiere_json():
            return jsonify(error=error.description, codigo=error.code), error.code
        plantilla = f"errores/{error.code}.html"
        if error.code not in (400, 403, 404, 429, 500):
            plantilla = "errores/generico.html"
        return render_template(plantilla, error=error), error.code

    @app.errorhandler(Exception)
    def error_no_controlado(error):
        # Regla de oro: una transacción fallida en PostgreSQL queda envenenada
        # hasta que alguien hace ROLLBACK explícito.
        db.session.rollback()
        app.logger.exception("Error no controlado en %s", request.path)
        if app.debug:
            # En desarrollo conviene ver el depurador / traza exacta.
            raise error
        if _quiere_json():
            return jsonify(error="Error interno del servidor."), 500
        return render_template("errores/500.html"), 500


def _registrar_comandos(app: Flask) -> None:
    @app.cli.command("crear-admin")
    @click.option("--nombre", prompt="Nombre completo")
    @click.option("--email", prompt="Correo electrónico")
    @click.option("--password", prompt="Contraseña", hide_input=True, confirmation_prompt=True)
    def crear_admin(nombre, email, password):
        """Crea un usuario administrador de forma interactiva."""
        from forms import LONGITUD_MINIMA_PASSWORD

        email = email.strip().lower()
        if "@" not in email or "." not in email.split("@")[-1]:
            raise click.ClickException("El correo no es válido.")
        if len(password) < LONGITUD_MINIMA_PASSWORD:
            raise click.ClickException(f"La contraseña debe tener al menos {LONGITUD_MINIMA_PASSWORD} caracteres.")
        try:
            existente = db.session.execute(select(Usuario).filter_by(email=email)).scalar_one_or_none()
            if existente is not None:
                raise click.ClickException(f"Ya existe un usuario con el correo {email}.")
            usuario = Usuario(nombre=nombre.strip(), email=email, rol="admin", activo=True)
            usuario.establecer_password(password)
            db.session.add(usuario)
            db.session.commit()
        except click.ClickException:
            db.session.rollback()
            raise
        except Exception as exc:
            db.session.rollback()
            raise click.ClickException(f"No se pudo crear el administrador: {exc}") from exc
        click.echo(f"Administrador {usuario.email} creado correctamente.")

    @app.cli.command("sembrar-datos")
    def comando_sembrar_datos():
        """Siembra datos de prueba realistas en todos los módulos de la aplicación."""
        from sembrar import sembrar
        sembrar()

    from commands import backup_cli
    app.cli.add_command(backup_cli)


def _asegurar_postgres() -> None:
    """Verifica si PostgreSQL responde en el puerto 5432; si no, lo inicia automáticamente."""
    import socket
    import subprocess
    import time

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.6)
    try:
        s.connect(("127.0.0.1", 5432))
        s.close()
    except Exception:
        pg_ctl = r"C:\Users\jhond\pgsql\bin\pg_ctl.exe"
        pg_data = r"C:\Program Files\PostgreSQL\17\data"
        pg_log = r"C:\Users\jhond\pgsql\logfile.log"
        if os.path.exists(pg_ctl) and os.path.exists(pg_data):
            print("Iniciando servicio de base de datos PostgreSQL...")
            subprocess.Popen([pg_ctl, "-D", pg_data, "-l", pg_log, "start"])
            time.sleep(2)


if __name__ == "__main__":
    _asegurar_postgres()

    app = create_app()
    app.run(host="127.0.0.1", port=5000, debug=True)

