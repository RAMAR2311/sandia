"""Modelos SQLAlchemy de VetCare.

Convenciones:
- Tablas en plural y snake_case.
- Dinero en ``Numeric(12, 2)`` (Decimal), nunca float.
- Fechas con zona (``DateTime(timezone=True)``) generadas con ``obtener_hora_bogota``.
- Roles y estados como ``String`` validados en Python, no como ENUM nativo de
  PostgreSQL (cada valor nuevo exigiría un ``ALTER TYPE`` en migración).
"""

import hashlib
import json
import uuid
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from flask import g, has_app_context, has_request_context, url_for
from flask_login import UserMixin
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import MetaData, func, select, text
from sqlalchemy.orm import validates
from werkzeug.security import check_password_hash, generate_password_hash

from utils import (
    edad_texto,
    enlace_whatsapp,
    generar_enlace_google_calendar,
    hoy_bogota,
    normalizar_texto,
    normalizar_whatsapp,
    obtener_hora_bogota,
)

def _generar_url_segura(endpoint: str, **values) -> str:
    """Genera URL absoluta o relativa sin fallar si está fuera de contexto web."""
    try:
        if has_request_context():
            return url_for(endpoint, _external=True, **values)
        if has_app_context():
            try:
                return url_for(endpoint, _external=True, **values)
            except Exception:
                return url_for(endpoint, _external=False, **values)
    except Exception:
        pass
    if endpoint == "static":
        filename = values.get("filename", "")
        return f"/static/{filename}" if filename else "/"
    elif endpoint == "historias.consulta_documento_publico":
        return f"/historias/consulta/{values.get('id')}/documento"
    elif endpoint == "historias.receta_documento_publico":
        return f"/historias/consulta/{values.get('id')}/receta/documento"
    elif endpoint == "historias.receta_pdf":
        return f"/historias/consulta/{values.get('id')}/receta/pdf"
    elif endpoint == "pos.venta_pdf":
        return f"/pos/venta/{values.get('id')}/pdf"
    elif endpoint in ("spa.cita_spa_pdf", "spa.cita_pdf"):
        return f"/spa/cita/{values.get('id')}/pdf"
    elif endpoint == "consentimientos.vista_firma_publica":
        return f"/consentimientos/firmar/{values.get('token')}"
    elif endpoint == "consentimientos.documento_publico":
        return f"/consentimientos/{values.get('id')}/documento"
    elif endpoint == "historias.control_ics":
        return f"/historias/control/{values.get('id')}/calendario.ics"
    elif endpoint == "certificados.vista_verificacion_publica":
        return f"/certificados/verificar/{values.get('token')}"
    elif endpoint == "certificados.certificado_pdf":
        return f"/certificados/{values.get('id')}/pdf"
    return "/"


# Nombres predecibles para índices y restricciones (facilita las migraciones).
CONVENCION_NOMBRES = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

db = SQLAlchemy(metadata=MetaData(naming_convention=CONVENCION_NOMBRES))


class BaseModel(db.Model):
    """Clase base abstracta para todos los modelos de VetCare.

    Proporciona soporte de inicialización con kwargs para analizadores
    estáticos (PyLance/Pyright).
    """

    __abstract__ = True

    def __init__(self, **kwargs):
        super().__init__(**kwargs)


# ---------------------------------------------------------------------------
# Roles
# ---------------------------------------------------------------------------

ROLES = {
    "admin": "Administrador",
    "veterinario": "Veterinario/a",
    "auxiliar": "Auxiliar",
    "groomer": "Groomer",
    "cajero": "Cajero/a",
    "recepcion": "Recepción",
}
ROLES_TODOS = tuple(ROLES.keys())

PERMISOS_SISTEMA = [
    {
        "categoria": "Ventas & Facturación",
        "icono": "bi-cart-check-fill",
        "color": "#16a34a",
        "modulos": [
            {"clave": "pos", "nombre": "Punto de Venta (POS)", "descripcion": "Terminal de cobro rápido, facturación y medios de pago"},
            {"clave": "caja", "nombre": "Gestión de Caja", "descripcion": "Apertura, arqueo y cierre del turno de caja"},
        ]
    },
    {
        "categoria": "Clínica & Pacientes",
        "icono": "bi-journal-medical",
        "color": "#dc2626",
        "modulos": [
            {"clave": "historias", "nombre": "Historias Clínicas", "descripcion": "Consultas SOAP, diagnósticos, recetas y evolución"},
            {"clave": "controles", "nombre": "Consultas y Controles", "descripcion": "Seguimiento médico y controles agendados"},
            {"clave": "mascotas", "nombre": "Mascotas (Pacientes)", "descripcion": "Fichas de pacientes, línea de tiempo y pesos"},
            {"clave": "tutores", "nombre": "Tutores (Clientes)", "descripcion": "Directorio de propietarios y contacto por WhatsApp"},
            {"clave": "agenda", "nombre": "Agenda Médica", "descripcion": "Programación de consultas, vacunación y cirugías"},
            {"clave": "consentimientos", "nombre": "Consentimientos", "descripcion": "Emisión médico-legal y firmas electrónicas"},
            {"clave": "certificados", "nombre": "Certificados de Salud", "descripcion": "Certificados nacionales y de viaje"},
        ]
    },
    {
        "categoria": "Estética & Peluquería",
        "icono": "bi-scissors",
        "color": "#0d9488",
        "modulos": [
            {"clave": "spa", "nombre": "Spa & Grooming", "descripcion": "Turnos de peluquería, fotos Antes/Después y avisos de recogida"},
        ]
    },
    {
        "categoria": "Inventario & Stock",
        "icono": "bi-box-seam-fill",
        "color": "#2563eb",
        "modulos": [
            {"clave": "inventario", "nombre": "Inventario y Productos", "descripcion": "Productos, variantes, stock, lotes y kardex"},
        ]
    },
    {
        "categoria": "Finanzas & Reportes (Avanzado)",
        "icono": "bi-graph-up-arrow",
        "color": "#7c3aed",
        "modulos": [
            {"clave": "reportes", "nombre": "Reportes & Métricas", "descripcion": "Métricas financieras, rendimiento y ventas ejecutivas"},
            {"clave": "gastos", "nombre": "Registro de Gastos", "descripcion": "Gastos operativos de la clínica"},
            {"clave": "cuentas_por_pagar", "nombre": "Cuentas por Pagar", "descripcion": "Control de créditos y facturas de proveedores"},
            {"clave": "proveedores", "nombre": "Proveedores", "descripcion": "Directorio de proveedores y compras"},
        ]
    }
]

PERMISOS_DEFECTO_POR_ROL = {
    "admin": [m["clave"] for cat in PERMISOS_SISTEMA for m in cat["modulos"]],
    "veterinario": ["historias", "controles", "mascotas", "tutores", "agenda", "consentimientos", "certificados"],
    "auxiliar": ["pos", "caja", "mascotas", "tutores", "agenda", "spa", "consentimientos", "inventario"],
    "cajero": ["pos", "caja", "mascotas", "tutores", "inventario"],
    "groomer": ["spa", "mascotas", "tutores"],
    "recepcion": ["mascotas", "tutores", "agenda", "consentimientos", "pos", "caja", "spa"]
}


class Usuario(UserMixin, BaseModel):
    __tablename__ = "usuarios"

    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    telefono = db.Column(db.String(20))
    password_hash = db.Column(db.String(255), nullable=False)
    rol = db.Column(db.String(20), nullable=False)
    tarjeta_profesional = db.Column(db.String(50))
    titulo_profesional = db.Column(db.String(150), default="Médica veterinaria")
    especialidad = db.Column(db.String(150), default="Dpl. Dermatología de pequeñas especies")
    firma_digital = db.Column(db.String(255))
    permisos_json = db.Column(db.Text, nullable=True, default="{}")
    activo = db.Column(db.Boolean, nullable=False, default=True)
    fecha_registro = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)
    ultimo_acceso = db.Column(db.DateTime(timezone=True))

    def __init__(self, **kwargs):
        super().__init__(**kwargs)

    @validates("rol")
    def _validar_rol(self, _clave, valor):
        if valor not in ROLES:
            raise ValueError(f"Rol inválido: {valor!r}")
        return valor

    @validates("email")
    def _normalizar_email(self, _clave, valor):
        return (valor or "").strip().lower()

    # Flask-Login consulta ``is_active`` antes de permitir el inicio de sesión.
    @property
    def is_active(self):
        return bool(self.activo)

    def establecer_password(self, password: str) -> None:
        self.password_hash = generate_password_hash(password)

    def verificar_password(self, password: str) -> bool:
        return check_password_hash(self.password_hash, password or "")

    @property
    def permisos(self) -> dict:
        if not self.permisos_json:
            return {}
        try:
            val = json.loads(self.permisos_json)
            return val if isinstance(val, dict) else {}
        except Exception:
            return {}

    @permisos.setter
    def permisos(self, valor) -> None:
        if isinstance(valor, dict):
            self.permisos_json = json.dumps(valor)
        elif isinstance(valor, (list, set)):
            self.permisos_json = json.dumps({k: True for k in valor})
        elif isinstance(valor, str):
            self.permisos_json = valor
        else:
            self.permisos_json = "{}"

    def tiene_permiso(self, clave_modulo: str) -> bool:
        """Determina si el usuario tiene permiso para un módulo específico.
        1. Administrador siempre tiene acceso a todo.
        2. Si tiene configuración explícita en permisos_json, se respeta ese valor.
        3. Si no hay configuración explícita, se evalúan los permisos por defecto de su rol.
        """
        if self.es_admin:
            return True
        perms = self.permisos
        if perms and clave_modulo in perms:
            return bool(perms[clave_modulo])
        return clave_modulo in PERMISOS_DEFECTO_POR_ROL.get(self.rol, [])

    def contar_permisos_activos(self) -> int:
        if self.es_admin:
            return sum(len(cat["modulos"]) for cat in PERMISOS_SISTEMA)
        perms = self.permisos
        if perms:
            return sum(1 for v in perms.values() if v)
        return len(PERMISOS_DEFECTO_POR_ROL.get(self.rol, []))

    def tiene_rol(self, *roles) -> bool:
        return self.rol in roles

    @property
    def es_admin(self) -> bool:
        return self.rol == "admin"

    @property
    def rol_etiqueta(self) -> str:
        return ROLES.get(self.rol, self.rol)

    @property
    def url_firma(self) -> str | None:
        """Devuelve la URL pública o ruta a la firma digital si existe."""
        if not self.firma_digital:
            return None
        if self.firma_digital.startswith("data:") or self.firma_digital.startswith("/") or self.firma_digital.startswith("http://") or self.firma_digital.startswith("https://"):
            return self.firma_digital
        return f"/static/uploads/firmas/{self.firma_digital}"

    @property
    def texto_profesional_completo(self) -> str:
        partes = [self.nombre]
        if self.titulo_profesional:
            partes.append(self.titulo_profesional)
        if self.tarjeta_profesional:
            partes.append(f"T.P. {self.tarjeta_profesional}")
        if self.especialidad:
            partes.append(self.especialidad)
        return " · ".join(partes)

    def __repr__(self):
        return f"<Usuario {self.email} ({self.rol})>"


# ---------------------------------------------------------------------------
# Configuración del sistema (clave-valor tipado)
# ---------------------------------------------------------------------------

# Claves que existen desde la primera migración. ``models.py`` las usa como
# valor por defecto si la fila no existe; la migración inicial las siembra.
CONFIGURACION_INICIAL = [
    # (clave, valor, tipo, descripción, grupo)
    ("clinica_nombre", "Sandía", "str", "Nombre de la clínica", "clinica"),
    ("clinica_subtitulo", "Medicina y Spa Veterinario", "str", "Subtítulo o eslogan", "clinica"),
    ("clinica_nit", "", "str", "NIT", "clinica"),
    ("clinica_direccion", "", "str", "Dirección", "clinica"),
    ("clinica_ciudad", "", "str", "Ciudad", "clinica"),
    ("clinica_telefono", "", "str", "Teléfono fijo o celular", "clinica"),
    ("clinica_whatsapp", "", "str", "WhatsApp (solo dígitos, con indicativo 57)", "clinica"),
    ("clinica_email", "", "str", "Correo electrónico", "clinica"),
    ("medico_principal_nombre", "Dra. Daniela Pulido", "str", "Nombre del médico veterinario principal", "medico"),
    ("medico_principal_titulo", "Médica veterinaria", "str", "Título profesional (ej. Médica veterinaria)", "medico"),
    ("medico_principal_tp", "53214", "str", "Tarjeta profesional (T.P.)", "medico"),
    ("medico_principal_especialidad", "Dpl. Dermatología de pequeñas especies", "str", "Especialidad / Diplomado", "medico"),
    ("medico_principal_firma", "", "str", "Nombre de archivo o firma digitalizada", "medico"),
    ("descontar_stock_ventas", "true", "bool", "Descontar inventario automáticamente al registrar una venta", "ventas"),
]

GRUPOS_CONFIGURACION = {
    "clinica": "Datos de la clínica",
    "medico": "Médico Veterinario Principal & Firma",
    "ventas": "Ventas e inventario",
}


class ConfiguracionSistema(BaseModel):
    __tablename__ = "configuracion_sistema"

    TIPOS = ("bool", "int", "decimal", "str")

    id = db.Column(db.Integer, primary_key=True)
    clave = db.Column(db.String(80), unique=True, nullable=False)
    valor = db.Column(db.Text)
    tipo = db.Column(db.String(10), nullable=False, default="str")
    descripcion = db.Column(db.String(255))
    grupo = db.Column(db.String(40), nullable=False, default="general")
    actualizado_por_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))
    fecha_actualizacion = db.Column(db.DateTime(timezone=True))

    actualizado_por = db.relationship("Usuario", foreign_keys=[actualizado_por_id])

    @validates("tipo")
    def _validar_tipo(self, _clave, valor):
        if valor not in self.TIPOS:
            raise ValueError(f"Tipo de configuración inválido: {valor!r}")
        return valor

    # -- conversión de tipos ------------------------------------------------

    @staticmethod
    def convertir(valor, tipo):
        """Convierte el texto almacenado al tipo Python correspondiente."""
        if valor is None:
            return None
        if tipo == "bool":
            return str(valor).strip().lower() in ("1", "true", "si", "sí", "verdadero", "on")
        if tipo == "int":
            try:
                return int(str(valor).strip())
            except ValueError:
                return 0
        if tipo == "decimal":
            try:
                return Decimal(str(valor).strip())
            except InvalidOperation:
                return Decimal("0")
        return str(valor)

    @staticmethod
    def a_texto(valor, tipo):
        """Serializa un valor Python al texto que se guarda en la tabla."""
        if valor is None:
            return ""
        if tipo == "bool":
            return "true" if valor else "false"
        return str(valor)

    @property
    def valor_tipado(self):
        return self.convertir(self.valor, self.tipo)

    # -- acceso con caché por petición -------------------------------------

    @classmethod
    def _cache(cls):
        """Carga todas las filas una sola vez por petición (o contexto de app)."""
        if not has_app_context():
            try:
                return {fila.clave: fila for fila in db.session.execute(select(cls)).scalars()}
            except Exception:
                return {}
        cache = getattr(g, "_configuracion_cache", None)
        if cache is None:
            try:
                cache = {fila.clave: fila for fila in db.session.execute(select(cls)).scalars()}
            except Exception:
                cache = {}
            g._configuracion_cache = cache
        return cache

    @classmethod
    def invalidar_cache(cls):
        if has_app_context():
            g.pop("_configuracion_cache", None)

    @classmethod
    def obtener(cls, clave, predeterminado=None):
        """Devuelve el valor tipado de ``clave``; si no existe, el valor inicial."""
        fila = cls._cache().get(clave)
        if fila is not None:
            return fila.valor_tipado
        for clave_inicial, valor, tipo, _descripcion, _grupo in CONFIGURACION_INICIAL:
            if clave_inicial == clave:
                return cls.convertir(valor, tipo)
        return predeterminado

    @classmethod
    def establecer(cls, clave, valor, usuario=None):
        """Guarda ``valor`` en ``clave`` (crea la fila si no existe). No hace commit."""
        fila = cls._cache().get(clave)
        if fila is None:
            fila = db.session.execute(select(cls).filter_by(clave=clave)).scalar_one_or_none()
        if fila is None:
            definicion = next((d for d in CONFIGURACION_INICIAL if d[0] == clave), None)
            if definicion is None:
                raise KeyError(f"Clave de configuración desconocida: {clave}")
            fila = cls(clave=clave, tipo=definicion[2], descripcion=definicion[3], grupo=definicion[4])
            db.session.add(fila)
        fila.valor = cls.a_texto(valor, fila.tipo)
        fila.fecha_actualizacion = obtener_hora_bogota()
        fila.actualizado_por_id = usuario.id if usuario is not None else None
        cls._cache()[clave] = fila
        return fila

    @classmethod
    def listar(cls):
        """Todas las claves conocidas, con su fila real o una fila virtual por defecto."""
        cache = cls._cache()
        resultado = []
        for clave, valor, tipo, descripcion, grupo in CONFIGURACION_INICIAL:
            fila = cache.get(clave)
            if fila is None:
                fila = cls(clave=clave, valor=valor, tipo=tipo, descripcion=descripcion, grupo=grupo)
            resultado.append(fila)
        return resultado

    @classmethod
    def datos_clinica(cls):
        """Diccionario con los datos de la clínica y médico principal para plantillas e impresos."""
        firma_archivo = cls.obtener("medico_principal_firma") or ""
        url_firma = None
        if firma_archivo:
            if firma_archivo.startswith("data:") or firma_archivo.startswith("/") or firma_archivo.startswith("http://") or firma_archivo.startswith("https://"):
                url_firma = firma_archivo
            else:
                url_firma = f"/static/uploads/firmas/{firma_archivo}"

        return {
            "nombre": cls.obtener("clinica_nombre"),
            "subtitulo": cls.obtener("clinica_subtitulo"),
            "nit": cls.obtener("clinica_nit"),
            "direccion": cls.obtener("clinica_direccion"),
            "ciudad": cls.obtener("clinica_ciudad"),
            "telefono": cls.obtener("clinica_telefono"),
            "whatsapp": cls.obtener("clinica_whatsapp"),
            "email": cls.obtener("clinica_email"),
            "doctora_nombre": cls.obtener("medico_principal_nombre", "Dra. Daniela Pulido"),
            "doctora_titulo": cls.obtener("medico_principal_titulo", "Médica veterinaria"),
            "doctora_tp": cls.obtener("medico_principal_tp", "53214"),
            "doctora_especialidad": cls.obtener("medico_principal_especialidad", "Dpl. Dermatología de pequeñas especies"),
            "doctora_firma": firma_archivo,
            "doctora_firma_url": url_firma,
        }

    def __repr__(self):
        return f"<Configuracion {self.clave}={self.valor!r}>"


# ---------------------------------------------------------------------------
# Límite de intentos de inicio de sesión
# ---------------------------------------------------------------------------


class IntentoLogin(BaseModel):
    __tablename__ = "intentos_login"
    __table_args__ = (db.Index("ix_intentos_login_ip_fecha", "ip", "fecha"),)

    LIMITE_INTENTOS = 5
    VENTANA_MINUTOS = 15

    id = db.Column(db.Integer, primary_key=True)
    ip = db.Column(db.String(45), nullable=False)
    email = db.Column(db.String(120))
    exitoso = db.Column(db.Boolean, nullable=False, default=False)
    fecha = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)

    @classmethod
    def fallidos_recientes(cls, ip: str) -> int:
        desde = obtener_hora_bogota() - timedelta(minutes=cls.VENTANA_MINUTOS)
        consulta = select(func.count(cls.id)).where(cls.ip == ip, cls.exitoso.is_(False), cls.fecha >= desde)
        return db.session.execute(consulta).scalar_one()

    @classmethod
    def bloqueado(cls, ip: str) -> bool:
        return cls.fallidos_recientes(ip) >= cls.LIMITE_INTENTOS

    @classmethod
    def registrar(cls, ip: str, email: str, exitoso: bool):
        """Agrega el intento a la sesión (sin commit)."""
        intento = cls(ip=ip, email=(email or "")[:120], exitoso=exitoso, fecha=obtener_hora_bogota())
        db.session.add(intento)
        return intento

    @classmethod
    def limpiar_antiguos(cls, dias: int = 1) -> None:
        """Borra intentos de más de ``dias`` días para que la tabla no crezca sin control."""
        limite = obtener_hora_bogota() - timedelta(days=dias)
        db.session.execute(db.delete(cls).where(cls.fecha < limite))


# ---------------------------------------------------------------------------
# Trazabilidad y control de importaciones masivas
# ---------------------------------------------------------------------------


class LoteImportacion(BaseModel):
    __tablename__ = "lotes_importacion"
    __table_args__ = (
        db.Index("ix_lotes_importacion_tipo", "tipo"),
        db.Index("ix_lotes_importacion_fecha", "fecha"),
    )

    id = db.Column(db.Integer, primary_key=True)
    uuid = db.Column(db.String(36), unique=True, nullable=False, default=lambda: str(uuid.uuid4()))
    tipo = db.Column(db.String(30), nullable=False)  # 'tutores', 'mascotas', 'historias'
    nombre_archivo = db.Column(db.String(255))
    creados = db.Column(db.Integer, nullable=False, default=0)
    actualizados = db.Column(db.Integer, nullable=False, default=0)
    fecha = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)
    usuario_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))
    revertido = db.Column(db.Boolean, nullable=False, default=False)
    fecha_reversion = db.Column(db.DateTime(timezone=True))
    usuario_reversion_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))

    usuario = db.relationship("Usuario", foreign_keys=[usuario_id])
    usuario_reversion = db.relationship("Usuario", foreign_keys=[usuario_reversion_id])

    def __repr__(self):
        return f"<LoteImportacion {self.id} tipo={self.tipo} uuid={self.uuid}>"


# ---------------------------------------------------------------------------
# Catálogos de mascotas
# ---------------------------------------------------------------------------

ESPECIES = {
    "canino": "Canino",
    "felino": "Felino",
    "ave": "Ave",
    "roedor": "Roedor",
    "otro": "Otro",
}
ESPECIE_EMOJIS = {"canino": "🐶", "felino": "🐱", "ave": "🐦", "roedor": "🐹", "otro": "🐾"}
SEXOS = {"macho": "Macho", "hembra": "Hembra", "desconocido": "No determinado"}
TAMANOS = {"pequeno": "Pequeño", "mediano": "Mediano", "grande": "Grande", "gigante": "Gigante"}
TIPOS_DOCUMENTO = {
    "CC": "Cédula de ciudadanía",
    "CE": "Cédula de extranjería",
    "TI": "Tarjeta de identidad",
    "PA": "Pasaporte",
    "PPT": "Permiso por protección temporal",
    "NIT": "NIT",
    "OTRO": "Otro",
}


class Raza(BaseModel):
    __tablename__ = "razas"
    __table_args__ = (db.UniqueConstraint("especie", "nombre", name="uq_razas_especie_nombre"),)

    id = db.Column(db.Integer, primary_key=True)
    especie = db.Column(db.String(20), nullable=False)
    nombre = db.Column(db.String(80), nullable=False)
    activo = db.Column(db.Boolean, nullable=False, default=True)

    @validates("especie")
    def _validar_especie(self, _clave, valor):
        if valor not in ESPECIES:
            raise ValueError(f"Especie inválida: {valor!r}")
        return valor

    @validates("nombre")
    def _limpiar_nombre(self, _clave, valor):
        return " ".join((valor or "").split())

    @property
    def especie_etiqueta(self):
        return ESPECIES.get(self.especie, self.especie)

    def __repr__(self):
        return f"<Raza {self.especie}:{self.nombre}>"


# ---------------------------------------------------------------------------
# Tutores (dueños de las mascotas)
# ---------------------------------------------------------------------------


class Tutor(BaseModel):
    __tablename__ = "tutores"
    __table_args__ = (
        db.Index("ix_tutores_nombre_busqueda", "nombre_busqueda"),
        # Único solo cuando hay documento: muchos tutores se registran sin él.
        db.Index(
            "ix_tutores_numero_documento",
            "numero_documento",
            unique=True,
            postgresql_where=text("numero_documento IS NOT NULL"),
        ),
    )

    id = db.Column(db.Integer, primary_key=True)
    tipo_documento = db.Column(db.String(5))
    numero_documento = db.Column(db.String(30))
    nombre_completo = db.Column(db.String(150), nullable=False)
    nombre_busqueda = db.Column(db.String(150), nullable=False, default="")
    telefono = db.Column(db.String(20))
    whatsapp = db.Column(db.String(20))
    email = db.Column(db.String(120))
    direccion = db.Column(db.String(200))
    barrio = db.Column(db.String(100))
    notas = db.Column(db.Text)
    acepta_recordatorios = db.Column(db.Boolean, nullable=False, default=True)
    creado_por_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))
    fecha_registro = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)
    activo = db.Column(db.Boolean, nullable=False, default=True)
    lote_importacion = db.Column(db.String(64), index=True)
    id_externo = db.Column(db.String(50), index=True)

    creado_por = db.relationship("Usuario", foreign_keys=[creado_por_id])
    mascotas = db.relationship("Mascota", back_populates="tutor", order_by="Mascota.nombre")
    consentimientos = db.relationship(
        "ConsentimientoEmitido", back_populates="tutor", order_by="ConsentimientoEmitido.creado_en.desc()"
    )

    @validates("nombre_completo")
    def _indexar_nombre(self, _clave, valor):
        valor = " ".join((valor or "").split())
        self.nombre_busqueda = normalizar_texto(valor)
        return valor

    @validates("tipo_documento")
    def _validar_tipo_documento(self, _clave, valor):
        valor = (valor or "").strip().upper() or None
        if valor is not None and valor not in TIPOS_DOCUMENTO:
            raise ValueError(f"Tipo de documento inválido: {valor!r}")
        return valor

    @validates("numero_documento", "telefono", "email", "direccion", "barrio")
    def _limpiar_texto(self, clave, valor):
        valor = (valor or "").strip() or None
        if clave == "email" and valor:
            valor = valor.lower()
        return valor

    @validates("whatsapp")
    def _normalizar_whatsapp(self, _clave, valor):
        return normalizar_whatsapp(valor) or None

    @property
    def documento_texto(self) -> str:
        if not self.numero_documento:
            return ""
        return f"{self.tipo_documento or ''} {self.numero_documento}".strip()

    @property
    def whatsapp_efectivo(self) -> str:
        """WhatsApp registrado o, en su defecto, el teléfono si parece celular."""
        return self.whatsapp or normalizar_whatsapp(self.telefono or "")

    def enlace_whatsapp(self, mensaje: str = "") -> str:
        return enlace_whatsapp(self.whatsapp_efectivo, mensaje)

    @property
    def mascotas_activas(self):
        return [m for m in self.mascotas if m.activo]

    def __repr__(self):
        return f"<Tutor {self.id} {self.nombre_completo}>"


# ---------------------------------------------------------------------------
# Mascotas
# ---------------------------------------------------------------------------


class Mascota(BaseModel):
    __tablename__ = "mascotas"
    __table_args__ = (
        db.Index("ix_mascotas_nombre_busqueda", "nombre_busqueda"),
        db.Index("ix_mascotas_microchip", "microchip", unique=True, postgresql_where=text("microchip IS NOT NULL")),
    )

    id = db.Column(db.Integer, primary_key=True)
    tutor_id = db.Column(db.Integer, db.ForeignKey("tutores.id"), nullable=False, index=True)
    nombre = db.Column(db.String(80), nullable=False)
    nombre_busqueda = db.Column(db.String(80), nullable=False, default="")
    especie = db.Column(db.String(20), nullable=False)
    raza_id = db.Column(db.Integer, db.ForeignKey("razas.id"))
    sexo = db.Column(db.String(12), nullable=False, default="desconocido")
    fecha_nacimiento = db.Column(db.Date)
    fecha_nacimiento_estimada = db.Column(db.Boolean, nullable=False, default=False)
    color = db.Column(db.String(60))
    senas_particulares = db.Column(db.Text)
    microchip = db.Column(db.String(30))
    esterilizado = db.Column(db.Boolean, nullable=False, default=False)
    tamano = db.Column(db.String(10))
    alergias = db.Column(db.Text)
    condiciones_preexistentes = db.Column(db.Text)
    alimentacion = db.Column(db.String(255))
    foto = db.Column(db.String(255))
    activo = db.Column(db.Boolean, nullable=False, default=True)
    fallecido = db.Column(db.Boolean, nullable=False, default=False)
    fecha_fallecimiento = db.Column(db.Date)
    creado_por_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))
    fecha_registro = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)
    lote_importacion = db.Column(db.String(64), index=True)
    id_externo = db.Column(db.String(50), index=True)

    tutor = db.relationship("Tutor", back_populates="mascotas")
    raza = db.relationship("Raza")
    creado_por = db.relationship("Usuario", foreign_keys=[creado_por_id])
    registros_peso = db.relationship(
        "RegistroPeso", back_populates="mascota", order_by="RegistroPeso.fecha", cascade="all, delete-orphan"
    )
    consentimientos = db.relationship(
        "ConsentimientoEmitido",
        back_populates="mascota",
        order_by="ConsentimientoEmitido.creado_en.desc()",
        cascade="all, delete-orphan",
    )
    notas_clinicas = db.relationship(
        "NotaClinica",
        back_populates="mascota",
        order_by="NotaClinica.fecha.desc()",
        cascade="all, delete-orphan",
    )

    @validates("nombre")
    def _indexar_nombre(self, _clave, valor):
        valor = " ".join((valor or "").split())
        self.nombre_busqueda = normalizar_texto(valor)
        return valor

    @validates("especie")
    def _validar_especie(self, _clave, valor):
        if valor not in ESPECIES:
            raise ValueError(f"Especie inválida: {valor!r}")
        return valor

    @validates("sexo")
    def _validar_sexo(self, _clave, valor):
        valor = valor or "desconocido"
        if valor not in SEXOS:
            raise ValueError(f"Sexo inválido: {valor!r}")
        return valor

    @validates("tamano")
    def _validar_tamano(self, _clave, valor):
        valor = valor or None
        if valor is not None and valor not in TAMANOS:
            raise ValueError(f"Tamaño inválido: {valor!r}")
        return valor

    @validates("microchip", "color")
    def _limpiar_texto(self, _clave, valor):
        return (valor or "").strip() or None

    # -- presentación -------------------------------------------------------

    @property
    def especie_etiqueta(self):
        return ESPECIES.get(self.especie, self.especie)

    @property
    def especie_emoji(self):
        return ESPECIE_EMOJIS.get(self.especie, "🐾")

    @property
    def sexo_etiqueta(self):
        return SEXOS.get(self.sexo, self.sexo)

    @property
    def tamano_etiqueta(self):
        return TAMANOS.get(self.tamano, "") if self.tamano else ""

    @property
    def edad(self) -> str:
        """``"2 años 3 meses"`` o ``"≈ 2 años"`` si la fecha es estimada."""
        texto = edad_texto(self.fecha_nacimiento)
        if texto and self.fecha_nacimiento_estimada:
            return f"≈ {texto}"
        return texto

    @property
    def peso_actual(self):
        return self.registros_peso[-1] if self.registros_peso else None

    @peso_actual.setter
    def peso_actual(self, valor):
        if valor is not None:
            reg = RegistroPeso(mascota=self, peso_kg=valor, fecha=obtener_hora_bogota())
            db.session.add(reg)

    @property
    def estado_texto(self) -> str:
        if self.fallecido:
            return "Fallecido"
        return "Activo" if self.activo else "Inactivo"

    def __repr__(self):
        return f"<Mascota {self.id} {self.nombre}>"


class RegistroPeso(BaseModel):
    __tablename__ = "registros_peso"

    id = db.Column(db.Integer, primary_key=True)
    mascota_id = db.Column(db.Integer, db.ForeignKey("mascotas.id"), nullable=False, index=True)
    peso_kg = db.Column(db.Numeric(6, 2), nullable=False)
    fecha = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)
    registrado_por_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))

    mascota = db.relationship("Mascota", back_populates="registros_peso")
    registrado_por = db.relationship("Usuario", foreign_keys=[registrado_por_id])

    def __str__(self):
        return f"{self.peso_kg}"

    def __float__(self):
        return float(self.peso_kg)

    def __repr__(self):
        return f"<RegistroPeso {self.mascota_id} {self.peso_kg} kg>"


# ---------------------------------------------------------------------------
# Inventario y Tienda
# ---------------------------------------------------------------------------

CATEGORIAS_PRODUCTO = {
    "alimento": "Alimento",
    "medicamento": "Medicamento",
    "accesorio": "Accesorio",
    "juguete": "Juguete",
    "servicio": "Servicio",
    "higiene": "Higiene / Estética",
    "otro": "Otro",
}

TIPOS_PRODUCTO = {
    "producto": "Producto físico",
    "servicio": "Servicio",
}

TIPOS_MOVIMIENTO = {
    "entrada": "Entrada por compra",
    "salida": "Salida manual",
    "ajuste_positivo": "Ajuste positivo (+)",
    "ajuste_negativo": "Ajuste negativo (-)",
    "venta": "Venta POS",
    "devolucion": "Devolución",
    "inicial": "Inventario inicial",
}

UNIDADES_MEDIDA = {
    "unidad": "Unidad (un)",
    "kg": "Kilogramo (kg)",
    "g": "Gramo (g)",
    "ml": "Mililitro (ml)",
    "l": "Litro (l)",
    "frasco": "Frasco",
    "caja": "Caja",
    "tableta": "Tableta / Pastilla",
    "ampolla": "Ampolla",
    "bulto": "Bulto / Saco",
    "dosis": "Dosis",
}


class Proveedor(BaseModel):
    __tablename__ = "proveedores"

    id = db.Column(db.Integer, primary_key=True)
    nit = db.Column(db.String(30))
    nombre = db.Column(db.String(120), nullable=False)
    nombre_busqueda = db.Column(db.String(120), nullable=False, default="")
    contacto = db.Column(db.String(100))
    telefono = db.Column(db.String(20))
    email = db.Column(db.String(120))
    direccion = db.Column(db.String(200))
    ciudad = db.Column(db.String(80))
    notas = db.Column(db.Text)
    activo = db.Column(db.Boolean, nullable=False, default=True)
    fecha_registro = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)

    productos = db.relationship("Producto", back_populates="proveedor")

    @validates("nombre")
    def _indexar_nombre(self, _clave, valor):
        valor = " ".join((valor or "").split())
        self.nombre_busqueda = normalizar_texto(valor)
        return valor

    @validates("nit", "telefono", "email", "contacto", "direccion", "ciudad")
    def _limpiar_texto(self, clave, valor):
        valor = (valor or "").strip() or None
        if clave == "email" and valor:
            valor = valor.lower()
        return valor

    def __repr__(self):
        return f"<Proveedor {self.id} {self.nombre}>"


class Producto(BaseModel):
    __tablename__ = "productos"
    __table_args__ = (
        db.Index("ix_productos_sku", "sku", unique=True),
        db.Index("ix_productos_codigo_barras", "codigo_barras", unique=True, postgresql_where=text("codigo_barras IS NOT NULL")),
        db.Index("ix_productos_nombre_busqueda", "nombre_busqueda"),
    )

    id = db.Column(db.Integer, primary_key=True)
    sku = db.Column(db.String(40), nullable=False)
    codigo_barras = db.Column(db.String(50))
    nombre = db.Column(db.String(150), nullable=False)
    nombre_busqueda = db.Column(db.String(150), nullable=False, default="")
    descripcion = db.Column(db.Text)
    categoria = db.Column(db.String(30), nullable=False, default="otro")
    tipo = db.Column(db.String(20), nullable=False, default="producto")
    requiere_receta = db.Column(db.Boolean, nullable=False, default=False)
    unidad_medida = db.Column(db.String(30), nullable=False, default="unidad")
    precio_costo = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    precio_minimo = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    precio_sugerido = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    cantidad_stock = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    stock_minimo = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    imagen = db.Column(db.String(255))
    proveedor_id = db.Column(db.Integer, db.ForeignKey("proveedores.id"))
    controla_lote = db.Column(db.Boolean, nullable=False, default=False)
    activo = db.Column(db.Boolean, nullable=False, default=True)
    creado_por_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))
    fecha_registro = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)

    proveedor = db.relationship("Proveedor", back_populates="productos")
    creado_por = db.relationship("Usuario", foreign_keys=[creado_por_id])
    variantes = db.relationship("VarianteProducto", back_populates="producto", order_by="VarianteProducto.id", cascade="all, delete-orphan")
    lotes = db.relationship("Lote", back_populates="producto", order_by="Lote.fecha_vencimiento", cascade="all, delete-orphan")
    movimientos = db.relationship("MovimientoStock", back_populates="producto", order_by="MovimientoStock.fecha.desc()", cascade="all, delete-orphan")

    @validates("nombre")
    def _indexar_nombre(self, _clave, valor):
        valor = " ".join((valor or "").split())
        self.nombre_busqueda = normalizar_texto(valor)
        return valor

    @validates("sku")
    def _limpiar_sku(self, _clave, valor):
        return (valor or "").strip().upper()

    @validates("codigo_barras")
    def _limpiar_codigo_barras(self, _clave, valor):
        return (valor or "").strip() or None

    @validates("categoria")
    def _validar_categoria(self, _clave, valor):
        valor = valor or "otro"
        if valor not in CATEGORIAS_PRODUCTO:
            raise ValueError(f"Categoría inválida: {valor!r}")
        return valor

    @validates("tipo")
    def _validar_tipo(self, _clave, valor):
        valor = valor or "producto"
        if valor not in TIPOS_PRODUCTO:
            raise ValueError(f"Tipo de producto inválido: {valor!r}")
        return valor

    @property
    def categoria_etiqueta(self):
        return CATEGORIAS_PRODUCTO.get(self.categoria, self.categoria)

    @property
    def tiene_variantes(self) -> bool:
        return len([v for v in self.variantes if v.activo]) > 0

    @property
    def stock_total(self) -> Decimal:
        if self.tiene_variantes:
            return sum((v.cantidad_stock for v in self.variantes if v.activo), Decimal("0"))
        return self.cantidad_stock

    @property
    def stock_bajo(self) -> bool:
        if self.tipo == "servicio":
            return False
        return self.stock_total <= self.stock_minimo

    @property
    def lotes_disponibles(self):
        """Lotes activos con cantidad > 0 no vencidos, ordenados FEFO."""
        hoy = hoy_bogota()
        return [l for l in self.lotes if l.cantidad_disponible > 0 and l.fecha_vencimiento >= hoy]

    def __repr__(self):
        return f"<Producto {self.id} {self.sku} {self.nombre}>"


class VarianteProducto(BaseModel):
    __tablename__ = "variantes_producto"
    __table_args__ = (
        db.Index("ix_variantes_sku", "sku", unique=True, postgresql_where=text("sku IS NOT NULL")),
        db.Index("ix_variantes_codigo_barras", "codigo_barras", unique=True, postgresql_where=text("codigo_barras IS NOT NULL")),
    )

    id = db.Column(db.Integer, primary_key=True)
    producto_id = db.Column(db.Integer, db.ForeignKey("productos.id"), nullable=False, index=True)
    nombre_variante = db.Column(db.String(100), nullable=False)
    sku = db.Column(db.String(40))
    codigo_barras = db.Column(db.String(50))
    precio_costo = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    precio_minimo = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    precio_sugerido = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    cantidad_stock = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    stock_minimo = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    activo = db.Column(db.Boolean, nullable=False, default=True)

    producto = db.relationship("Producto", back_populates="variantes")

    @validates("sku")
    def _limpiar_sku(self, _clave, valor):
        return (valor or "").strip().upper() or None

    @validates("codigo_barras")
    def _limpiar_codigo(self, _clave, valor):
        return (valor or "").strip() or None

    @property
    def stock_bajo(self) -> bool:
        return self.cantidad_stock <= self.stock_minimo

    def __repr__(self):
        return f"<VarianteProducto {self.id} {self.nombre_variante}>"


class Lote(BaseModel):
    __tablename__ = "lotes"
    __table_args__ = (
        db.Index("ix_lotes_producto_vencimiento", "producto_id", "fecha_vencimiento"),
    )

    id = db.Column(db.Integer, primary_key=True)
    producto_id = db.Column(db.Integer, db.ForeignKey("productos.id"), nullable=False, index=True)
    variante_id = db.Column(db.Integer, db.ForeignKey("variantes_producto.id"))
    numero_lote = db.Column(db.String(60), nullable=False)
    fecha_vencimiento = db.Column(db.Date, nullable=False)
    cantidad_inicial = db.Column(db.Numeric(12, 2), nullable=False)
    cantidad_disponible = db.Column(db.Numeric(12, 2), nullable=False)
    proveedor_id = db.Column(db.Integer, db.ForeignKey("proveedores.id"))
    creado_por_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))
    fecha_ingreso = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)

    producto = db.relationship("Producto", back_populates="lotes")
    variante = db.relationship("VarianteProducto")
    proveedor = db.relationship("Proveedor")
    creado_por = db.relationship("Usuario", foreign_keys=[creado_por_id])

    @property
    def vencido(self) -> bool:
        return self.fecha_vencimiento < hoy_bogota()

    @property
    def dias_para_vencer(self) -> int:
        return (self.fecha_vencimiento - hoy_bogota()).days

    def __repr__(self):
        return f"<Lote {self.id} {self.numero_lote} vence {self.fecha_vencimiento}>"


class MovimientoStock(BaseModel):
    __tablename__ = "movimientos_stock"
    __table_args__ = (
        db.Index("ix_movimientos_producto_fecha", "producto_id", "fecha"),
    )

    id = db.Column(db.Integer, primary_key=True)
    producto_id = db.Column(db.Integer, db.ForeignKey("productos.id"), nullable=False, index=True)
    variante_id = db.Column(db.Integer, db.ForeignKey("variantes_producto.id"))
    lote_id = db.Column(db.Integer, db.ForeignKey("lotes.id"))
    usuario_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"), nullable=False)
    tipo_movimiento = db.Column(db.String(30), nullable=False)
    cantidad = db.Column(db.Numeric(12, 2), nullable=False)
    stock_anterior = db.Column(db.Numeric(12, 2), nullable=False)
    stock_nuevo = db.Column(db.Numeric(12, 2), nullable=False)
    motivo = db.Column(db.Text)
    referencia = db.Column(db.String(100))
    fecha = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)

    producto = db.relationship("Producto", back_populates="movimientos")
    variante = db.relationship("VarianteProducto")
    lote = db.relationship("Lote")
    usuario = db.relationship("Usuario", foreign_keys=[usuario_id])

    @property
    def tipo_etiqueta(self):
        return TIPOS_MOVIMIENTO.get(self.tipo_movimiento, self.tipo_movimiento)

    def __repr__(self):
        return f"<MovimientoStock {self.id} {self.tipo_movimiento} {self.cantidad}>"


# ---------------------------------------------------------------------------
# Fase 4: Punto de Venta (POS) y Caja
# ---------------------------------------------------------------------------

METODOS_PAGO = {
    "efectivo": "Efectivo",
    "nequi": "Nequi",
    "bancolombia": "Bancolombia / Llave",
    "daviplata": "Daviplata",
    "tarjeta_debito": "Tarjeta Débito",
    "tarjeta_credito": "Tarjeta Crédito",
    "transferencia": "Transferencia Bancaria",
}

ESTADOS_VENTA = {
    "completada": "Completada",
    "anulada": "Anulada",
}

ESTADOS_APROBACION_PRECIO = {
    "pendiente": "Pendiente",
    "aprobado": "Aprobado",
    "rechazado": "Rechazado",
    "utilizada": "Utilizada",
    "cancelada": "Cancelada",
}


class AprobacionPrecio(BaseModel):
    """Solicitud de excepción cuando un cajero intenta vender bajo el precio mínimo.

    El cajero no puede completar la venta hasta que un admin apruebe (con el
    precio solicitado o una contraoferta) o rechace la solicitud. Una vez usada
    en una venta, queda marcada ``utilizada`` y no puede reutilizarse.
    """

    __tablename__ = "aprobaciones_precio"
    __table_args__ = (
        db.Index("ix_aprobaciones_precio_estado", "estado"),
    )

    id = db.Column(db.Integer, primary_key=True)
    solicitante_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"), nullable=False)
    producto_id = db.Column(db.Integer, db.ForeignKey("productos.id"), nullable=False)
    variante_id = db.Column(db.Integer, db.ForeignKey("variantes_producto.id"))
    descripcion = db.Column(db.String(180), nullable=False)

    precio_original = db.Column(db.Numeric(12, 2), nullable=False)  # precio_minimo vigente al solicitar
    precio_solicitado = db.Column(db.Numeric(12, 2), nullable=False)  # lo que el cajero quiere cobrar
    precio_aprobado = db.Column(db.Numeric(12, 2))  # lo que el admin autoriza (puede ser una contraoferta)

    estado = db.Column(db.String(20), nullable=False, default="pendiente")
    admin_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))
    motivo = db.Column(db.Text)
    motivo_rechazo = db.Column(db.Text)

    fecha_solicitud = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)
    fecha_resolucion = db.Column(db.DateTime(timezone=True))
    venta_id = db.Column(db.Integer, db.ForeignKey("ventas.id"))

    solicitante = db.relationship("Usuario", foreign_keys=[solicitante_id])
    admin = db.relationship("Usuario", foreign_keys=[admin_id])
    producto = db.relationship("Producto")
    variante = db.relationship("VarianteProducto")
    venta = db.relationship("Venta")

    @validates("estado")
    def _validar_estado(self, _clave, valor):
        if valor not in ESTADOS_APROBACION_PRECIO:
            raise ValueError(f"Estado de aprobación inválido: {valor!r}")
        return valor

    @property
    def estado_etiqueta(self):
        return ESTADOS_APROBACION_PRECIO.get(self.estado, self.estado)

    def __repr__(self):
        return f"<AprobacionPrecio {self.id} {self.descripcion} estado={self.estado}>"


class TurnoCaja(BaseModel):
    __tablename__ = "turnos_caja"

    id = db.Column(db.Integer, primary_key=True)
    usuario_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"), nullable=False, index=True)
    monto_apertura = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    monto_cierre_esperado = db.Column(db.Numeric(12, 2))
    monto_cierre_real = db.Column(db.Numeric(12, 2))
    diferencia = db.Column(db.Numeric(12, 2))
    estado = db.Column(db.String(20), nullable=False, default="abierta")
    fecha_apertura = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)
    fecha_cierre = db.Column(db.DateTime(timezone=True))
    notas_apertura = db.Column(db.Text)
    notas_cierre = db.Column(db.Text)

    usuario = db.relationship("Usuario", foreign_keys=[usuario_id])
    ventas = db.relationship("Venta", back_populates="turno_caja", lazy="dynamic")

    def __init__(self, **kwargs):
        super().__init__(**kwargs)

    @property
    def esta_abierta(self) -> bool:
        return self.estado == "abierta"

    def __repr__(self):
        return f"<TurnoCaja {self.id} usuario={self.usuario_id} estado={self.estado}>"


class Venta(BaseModel):
    __tablename__ = "ventas"
    __table_args__ = (
        db.Index("ix_ventas_numero_factura", "numero_factura", unique=True),
        db.Index("ix_ventas_fecha", "fecha_venta"),
    )

    id = db.Column(db.Integer, primary_key=True)
    numero_factura = db.Column(db.String(40), nullable=False)
    turno_caja_id = db.Column(db.Integer, db.ForeignKey("turnos_caja.id"), nullable=False, index=True)
    tutor_id = db.Column(db.Integer, db.ForeignKey("tutores.id"), index=True)
    mascota_id = db.Column(db.Integer, db.ForeignKey("mascotas.id"), index=True)
    usuario_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"), nullable=False, index=True)

    subtotal = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    descuento_monto = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    impuesto_monto = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    total = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal("0.00"))

    estado = db.Column(db.String(20), nullable=False, default="completada")
    motivo_anulacion = db.Column(db.Text)
    anulada_por_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))
    fecha_venta = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)
    fecha_anulacion = db.Column(db.DateTime(timezone=True))

    turno_caja = db.relationship("TurnoCaja", back_populates="ventas")
    tutor = db.relationship("Tutor")
    mascota = db.relationship("Mascota")
    usuario = db.relationship("Usuario", foreign_keys=[usuario_id])
    anulada_por = db.relationship("Usuario", foreign_keys=[anulada_por_id])
    detalles = db.relationship("DetalleVenta", back_populates="venta", cascade="all, delete-orphan")
    pagos = db.relationship("PagoVenta", back_populates="venta", cascade="all, delete-orphan")

    @property
    def estado_etiqueta(self):
        return ESTADOS_VENTA.get(self.estado, self.estado)

    @property
    def mensaje_whatsapp(self) -> str:
        """Mensaje pre-redactado con el documento oficial de factura para enviar por WhatsApp."""
        nombre_tutor = self.tutor.nombre_completo if self.tutor else "Estimado/a cliente"
        nombre_mascota = f" (Mascota: {self.mascota.nombre})" if self.mascota else ""
        total_str = f"${int(self.total):,}".replace(",", ".")
        fecha_str = self.fecha_venta.strftime('%d/%m/%Y %I:%M %p') if hasattr(self.fecha_venta, 'strftime') else str(self.fecha_venta)
        url_factura = _generar_url_segura("pos.venta_pdf", id=self.id)

        return (
            f"🐾 *Sandía · Medicina & Spa Veterinario* 🍉\n"
            f"🧾 *COMPROBANTE OFICIAL DE PAGO #{self.numero_factura}*\n\n"
            f"Hola *{nombre_tutor}*{nombre_mascota},\n"
            f"Te compartimos el comprobante de pago oficial de tu visita ({fecha_str}).\n\n"
            f"💰 *TOTAL PAGADO:* {total_str}\n\n"
            f"📄 *Descargar Factura Oficial en PDF:*\n"
            f"👉 {url_factura}\n\n"
            f"¡Muchas gracias por tu visita y por confiar en nosotros! 🐾❤️\n"
            f"_Sandía Medicina & Spa Veterinario_"
        )

    @property
    def enlace_whatsapp(self) -> str:
        if not self.tutor:
            return ""
        tel = self.tutor.whatsapp or self.tutor.telefono
        if not tel:
            return ""
        return enlace_whatsapp(tel, self.mensaje_whatsapp)

    def __repr__(self):
        return f"<Venta {self.id} {self.numero_factura} total={self.total}>"


class DetalleVenta(BaseModel):
    __tablename__ = "detalles_venta"

    id = db.Column(db.Integer, primary_key=True)
    venta_id = db.Column(db.Integer, db.ForeignKey("ventas.id"), nullable=False, index=True)
    producto_id = db.Column(db.Integer, db.ForeignKey("productos.id"))
    variante_id = db.Column(db.Integer, db.ForeignKey("variantes_producto.id"))
    lote_id = db.Column(db.Integer, db.ForeignKey("lotes.id"))

    descripcion = db.Column(db.String(180), nullable=False)
    tipo_item = db.Column(db.String(20), nullable=False, default="producto")
    cantidad = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal("1.00"))
    precio_unitario = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    subtotal = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    descuento = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    total_linea = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal("0.00"))

    venta = db.relationship("Venta", back_populates="detalles")
    producto = db.relationship("Producto")
    variante = db.relationship("VarianteProducto")
    lote = db.relationship("Lote")

    def __repr__(self):
        return f"<DetalleVenta {self.id} {self.descripcion} qty={self.cantidad}>"


class PagoVenta(BaseModel):
    __tablename__ = "pagos_venta"

    id = db.Column(db.Integer, primary_key=True)
    venta_id = db.Column(db.Integer, db.ForeignKey("ventas.id"), nullable=False, index=True)
    metodo_pago = db.Column(db.String(30), nullable=False)
    monto = db.Column(db.Numeric(12, 2), nullable=False)
    referencia_transaccion = db.Column(db.String(100))
    fecha_pago = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)

    venta = db.relationship("Venta", back_populates="pagos")

    @property
    def metodo_etiqueta(self):
        return METODOS_PAGO.get(self.metodo_pago, self.metodo_pago)

    def __repr__(self):
        return f"<PagoVenta {self.id} {self.metodo_pago} monto={self.monto}>"


# ---------------------------------------------------------------------------
# Fase 5: Spa & Peluquería de Mascotas (Grooming)
# ---------------------------------------------------------------------------

ESTADOS_SPA = {
    "programada": "Programada",
    "en_proceso": "En proceso de grooming",
    "listo_recogida": "¡Listo para recogida!",
    "entregado": "Entregado a tutor",
    "cancelada": "Cancelada",
}


class ServicioSpa(BaseModel):
    __tablename__ = "servicios_spa"

    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(120), nullable=False)
    descripcion = db.Column(db.Text)
    duracion_minutos = db.Column(db.Integer, nullable=False, default=60)
    precio_sugerido = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    especie = db.Column(db.String(20))
    tamano_mascota = db.Column(db.String(20))
    activo = db.Column(db.Boolean, nullable=False, default=True)

    def __repr__(self):
        return f"<ServicioSpa {self.id} {self.nombre}>"


class CitaSpa(BaseModel):
    __tablename__ = "citas_spa"
    __table_args__ = (
        db.Index("ix_citas_spa_fecha", "fecha_hora"),
        db.Index("ix_citas_spa_estado", "estado"),
    )

    id = db.Column(db.Integer, primary_key=True)
    mascota_id = db.Column(db.Integer, db.ForeignKey("mascotas.id"), nullable=False, index=True)
    tutor_id = db.Column(db.Integer, db.ForeignKey("tutores.id"), nullable=False, index=True)
    groomer_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"), index=True)
    servicio_spa_id = db.Column(db.Integer, db.ForeignKey("servicios_spa.id"), nullable=False)

    fecha_hora = db.Column(db.DateTime(timezone=True), nullable=False)
    duracion_minutos = db.Column(db.Integer, nullable=False, default=60)
    estado = db.Column(db.String(20), nullable=False, default="programada")

    precio_personalizado = db.Column(db.Numeric(10, 2), nullable=True)
    recargo_adicional = db.Column(db.Numeric(10, 2), nullable=False, default=Decimal("0.00"))
    concepto_adicional = db.Column(db.String(255), nullable=True)
    items_adicionales_json = db.Column(db.Text, nullable=True)

    notas_ingreso = db.Column(db.Text)
    notas_salida = db.Column(db.Text)
    foto_ingreso = db.Column(db.String(255))
    foto_salida = db.Column(db.String(255))
    notificado_whatsapp = db.Column(db.Boolean, nullable=False, default=False)
    fecha_listo = db.Column(db.DateTime(timezone=True))
    venta_id = db.Column(db.Integer, db.ForeignKey("ventas.id"))

    creado_por_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))
    fecha_registro = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)

    mascota = db.relationship("Mascota")
    tutor = db.relationship("Tutor")
    groomer = db.relationship("Usuario", foreign_keys=[groomer_id])
    servicio_spa = db.relationship("ServicioSpa")
    venta = db.relationship("Venta")
    creado_por = db.relationship("Usuario", foreign_keys=[creado_por_id])

    @property
    def url_foto_ingreso(self) -> str | None:
        if not self.foto_ingreso:
            return None
        return url_for("static", filename=f"uploads/spa/{self.foto_ingreso}")

    @property
    def url_mini_ingreso(self) -> str | None:
        if not self.foto_ingreso:
            return None
        return url_for("static", filename=f"uploads/spa/mini_{self.foto_ingreso}")

    @property
    def url_foto_salida(self) -> str | None:
        if not self.foto_salida:
            return None
        return url_for("static", filename=f"uploads/spa/{self.foto_salida}")

    @property
    def url_mini_salida(self) -> str | None:
        if not self.foto_salida:
            return None
        return url_for("static", filename=f"uploads/spa/mini_{self.foto_salida}")

    @property
    def tiene_fotos(self) -> bool:
        return bool(self.foto_ingreso or self.foto_salida)

    @property
    def estado_etiqueta(self):
        return ESTADOS_SPA.get(self.estado, self.estado)

    @property
    def precio_base_efectivo(self) -> Decimal:
        if self.precio_personalizado is not None:
            return Decimal(str(self.precio_personalizado))
        if self.servicio_spa and self.servicio_spa.precio_sugerido is not None:
            return Decimal(str(self.servicio_spa.precio_sugerido))
        return Decimal("0.00")

    @property
    def lista_adicionales(self) -> list[dict]:
        """Devuelve la lista de servicios/recargos adicionales [ { 'nombre': str, 'precio': float } ]."""
        import json
        resultado = []
        if self.items_adicionales_json:
            try:
                items = json.loads(self.items_adicionales_json)
                if isinstance(items, list):
                    for it in items:
                        if isinstance(it, dict) and it.get("nombre"):
                            try:
                                precio = float(it.get("precio", 0) or 0)
                            except (ValueError, TypeError):
                                precio = 0.0
                            resultado.append({
                                "nombre": str(it["nombre"]).strip(),
                                "precio": precio
                            })
                    if resultado:
                        return resultado
            except Exception:
                pass

        if self.recargo_adicional and float(self.recargo_adicional) > 0:
            nombre = self.concepto_adicional.strip() if self.concepto_adicional else "Recargo / Desenrede"
            resultado.append({
                "nombre": nombre,
                "precio": float(self.recargo_adicional)
            })
        return resultado

    @property
    def total_adicionales(self) -> Decimal:
        total = Decimal("0.00")
        for it in self.lista_adicionales:
            total += Decimal(str(it.get("precio", 0)))
        return total

    @property
    def precio_total_estimado(self) -> Decimal:
        return self.precio_base_efectivo + self.total_adicionales

    @property
    def mensaje_whatsapp(self) -> str:
        """Mensaje pre-redactado de aviso de finalización de grooming con desglose de cobro y documento."""
        nombre_tutor = self.tutor.nombre_completo if self.tutor else "Estimado/a cliente"
        nombre_mascota = self.mascota.nombre if self.mascota else "su mascota"
        nombre_servicio = self.servicio_spa.nombre if self.servicio_spa else "Spa"
        url_doc = _generar_url_segura("spa.cita_spa_pdf", id=self.id)
        clinica_nombre = ConfiguracionSistema.obtener("clinica_nombre", "Sandía · Medicina & Spa Veterinario")

        observaciones = ""
        if self.notas_salida:
            observaciones += f"✂️ *Observaciones de Entrega / Recomendaciones:*\n_{self.notas_salida.strip()}_\n\n"
        elif self.notas_ingreso:
            observaciones += f"📝 *Observaciones de Ingreso:*\n_{self.notas_ingreso.strip()}_\n\n"

        # Desglose claro de valor a pagar (Servicio base + Adicionales / Desenrede = Total)
        desglose_valores = ""
        adicionales = self.lista_adicionales
        if adicionales:
            desglose_valores += "💵 *Detalle de Cobro:*\n"
            desglose_valores += f"• {nombre_servicio}: ${self.precio_base_efectivo:,.0f}\n"
            for ad in adicionales:
                desglose_valores += f"• {ad.get('nombre', 'Adicional')}: ${float(ad.get('precio', 0)):,.0f}\n"
            desglose_valores += f"👉 *Total a Cancelar: ${self.precio_total_estimado:,.0f}*\n\n"
        elif self.precio_total_estimado > 0:
            desglose_valores += f"💵 *Valor a Cancelar:* ${self.precio_total_estimado:,.0f}\n\n"

        return (
            f"🐾 *{clinica_nombre}* ✂️🧼\n"
            f"✨ *¡{nombre_mascota} ESTÁ LISTO/A PARA RECOGIDA!*\n\n"
            f"Hola *{nombre_tutor}*,\n"
            f"Te informamos que *{nombre_mascota}* ha terminado su servicio de *{nombre_servicio}* y ya está listo/a y hermoso/a para su recogida.\n\n"
            f"{desglose_valores}"
            f"{observaciones}"
            f"📄 *Descargar Certificado de Spa en PDF:*\n"
            f"👉 {url_doc}\n\n"
            f"¡Te esperamos pronto! 🐾❤️\n"
            f"_{clinica_nombre}_"
        )

    @property
    def enlace_whatsapp(self) -> str | None:
        if not self.tutor or not self.tutor.whatsapp_efectivo:
            return None
        return enlace_whatsapp(self.tutor.whatsapp_efectivo, self.mensaje_whatsapp)


    def __repr__(self):
        return f"<CitaSpa {self.id} mascota={self.mascota_id} estado={self.estado}>"


# ---------------------------------------------------------------------------
# Fase 6: Historias Clínicas, Vacunación y Desparasitación
# ---------------------------------------------------------------------------


class ConsultaMedica(BaseModel):
    __tablename__ = "consultas_medicas"
    __table_args__ = (
        db.Index("ix_consultas_medicas_mascota_fecha", "mascota_id", "fecha_hora"),
    )

    id = db.Column(db.Integer, primary_key=True)
    mascota_id = db.Column(db.Integer, db.ForeignKey("mascotas.id"), nullable=False, index=True)
    tutor_id = db.Column(db.Integer, db.ForeignKey("tutores.id"), nullable=False, index=True)
    veterinario_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"), nullable=False)
    fecha_hora = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)

    # SOAP
    motivo_consulta = db.Column(db.String(255), nullable=False)
    anamnesis = db.Column(db.Text)  # Subjetivo (S)
    alimentacion = db.Column(db.String(255))  # Dieta reportada en esta consulta
    desparasitacion_producto = db.Column(db.String(150))
    desparasitacion_fecha = db.Column(db.Date)
    vacunacion_producto = db.Column(db.String(150))
    vacunacion_fecha = db.Column(db.Date)

    # Examen físico / Constantes vitales (Objetivo - O)
    peso_kg = db.Column(db.Numeric(6, 2))
    temperatura_c = db.Column(db.Numeric(4, 1))
    frecuencia_cardiaca = db.Column(db.Integer)
    frecuencia_respiratoria = db.Column(db.String(50))
    tllc_segundos = db.Column(db.Integer)
    mucosas = db.Column(db.String(50))
    condicion_corporal = db.Column(db.String(20))
    examen_sistemas = db.Column(db.Text)  # Hallazgos de examen físico por sistemas

    diagnostico = db.Column(db.Text, nullable=False)  # Avalúo / Diagnóstico (A)
    plan_tratamiento = db.Column(db.Text, nullable=False)  # Plan / Tratamiento (P)
    receta_medica = db.Column(db.Text)
    receta_items_json = db.Column(db.Text)  # Estructura JSON: [{"medicamento": "...", "uso": "..."}, ...]
    observaciones = db.Column(db.Text)

    venta_id = db.Column(db.Integer, db.ForeignKey("ventas.id"))
    creado_por_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))
    fecha_registro = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)
    lote_importacion = db.Column(db.String(64), index=True)

    mascota = db.relationship("Mascota", backref=db.backref("consultas", order_by="desc(ConsultaMedica.fecha_hora)"))
    tutor = db.relationship("Tutor")
    veterinario = db.relationship("Usuario", foreign_keys=[veterinario_id])
    creado_por = db.relationship("Usuario", foreign_keys=[creado_por_id])
    venta = db.relationship("Venta")
    enmiendas = db.relationship(
        "EnmiendaConsulta", back_populates="consulta", order_by="EnmiendaConsulta.fecha", cascade="all, delete-orphan"
    )

    @property
    def mensaje_whatsapp(self) -> str:
        nombre_tutor = self.tutor.nombre_completo if self.tutor else "Estimado/a cliente"
        nombre_mascota = self.mascota.nombre if self.mascota else "su mascota"
        fecha_str = self.fecha_hora.strftime("%d/%m/%Y") if hasattr(self.fecha_hora, "strftime") else str(self.fecha_hora)
        url_doc = _generar_url_segura("historias.consulta_documento_publico", id=self.id)

        msg = f"🐾 *Sandía · Medicina & Spa Veterinario* 🍉\n"
        msg += f"📋 *INFORME MÉDICO OFICIAL & RECETA (SOAP)*\n\n"
        msg += f"Hola *{nombre_tutor}*, te compartimos el documento oficial correspondiente a la consulta de *{nombre_mascota}* ({fecha_str}).\n\n"
        msg += f"• *Diagnóstico:* {self.diagnostico}\n"
        if self.controles_asociados:
            ultimo_control = self.controles_asociados[0]
            if ultimo_control.fecha_proximo_control:
                f_prox_str = ultimo_control.fecha_proximo_control.strftime("%d/%m/%Y %I:%M %p")
                msg += f"\n🗓️ *PRÓXIMO CONTROL PROGRAMADO:*\n📅 *{f_prox_str}*"
                if ultimo_control.motivo:
                    msg += f" ({ultimo_control.motivo})"
                msg += "\n\n"
                link_gcal = ultimo_control.enlace_google_calendar
                link_ical = ultimo_control.enlace_apple_calendar
                if link_gcal:
                    msg += f"👉 *Agendar en Google Calendar:*\n{link_gcal}\n\n"
                if link_ical:
                    msg += f"👉 *Agendar en Apple Calendar (.ics):*\n{link_ical}\n\n"
        msg += f"📄 *Ver / Descargar Documento Oficial en PDF:*\n"
        msg += f"👉 {url_doc}\n\n"
        msg += f"¡Muchas gracias por confiar en nosotros! 🐾❤️\n"
        msg += f"_Sandía Medicina & Spa Veterinario_"
        return msg

    @property
    def enlace_whatsapp(self) -> str | None:
        if not self.tutor or not self.tutor.whatsapp_efectivo:
            return None
        return enlace_whatsapp(self.tutor.whatsapp_efectivo, self.mensaje_whatsapp)

    @property
    def mensaje_whatsapp_receta(self) -> str:
        nombre_tutor = self.tutor.nombre_completo if self.tutor else "Estimado/a tutor(a)"
        nombre_mascota = self.mascota.nombre if self.mascota else "su mascota"
        fecha_str = self.fecha_hora.strftime("%d/%m/%Y") if hasattr(self.fecha_hora, "strftime") else str(self.fecha_hora)
        url_receta = _generar_url_segura("historias.receta_documento_publico", id=self.id)
        clinica_nombre = ConfiguracionSistema.obtener("clinica_nombre", "Sandía · Medicina & Spa Veterinario")

        msg = f"🐾 *{clinica_nombre}* 🍉\n"
        msg += f"💊 *FÓRMULA MÉDICA VETERINARIA (Rx) #{self.id:04d}*\n\n"
        msg += f"Hola *{nombre_tutor}*, te compartimos la fórmula médica oficial de *{nombre_mascota}* ({fecha_str}):\n\n"
        items = self.items_receta
        if items:
            romanos = ["I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII", "XIII", "XIV", "XV"]
            lineas_wa = []
            for idx, it in enumerate(items):
                med = (it.get("medicamento") or "").strip()
                uso = (it.get("uso") or "").strip()
                if not med and not uso:
                    continue
                pref = romanos[idx] if idx < len(romanos) else str(idx + 1)
                if uso:
                    lineas_wa.append(f"*{pref}. {med}*\n   _USO:_ {uso}")
                else:
                    lineas_wa.append(f"*{pref}. {med}*")
            if lineas_wa:
                msg += "📋 *Tratamiento Prescrito:*\n" + "\n\n".join(lineas_wa) + "\n\n"
            recom = self.recomendaciones_receta
            if recom:
                msg += f"📌 *Recomendaciones:*\n{recom}\n\n"
        elif self.receta_medica:
            msg += f"📋 *Tratamiento Prescrito:*\n{self.receta_medica.strip()}\n\n"
        elif self.recomendaciones_receta:
            msg += f"📌 *Recomendaciones:*\n{self.recomendaciones_receta}\n\n"
        elif self.plan_tratamiento:
            msg += f"📋 *Plan de Tratamiento:*\n{self.plan_tratamiento.strip()}\n\n"

        if self.controles_asociados:
            ultimo_control = self.controles_asociados[0]
            if ultimo_control.fecha_proximo_control:
                f_prox_str = ultimo_control.fecha_proximo_control.strftime("%d/%m/%Y %I:%M %p")
                msg += f"🗓️ *PRÓXIMO CONTROL:* {f_prox_str}\n\n"

        msg += f"📄 *Ver y Descargar Fórmula Oficial en PDF:*\n"
        msg += f"👉 {url_receta}\n\n"
        msg += f"¡Deseamos una pronta recuperación para {nombre_mascota}! 🐾❤️\n"
        msg += f"_{clinica_nombre}_"
        return msg

    @property
    def enlace_whatsapp_receta(self) -> str | None:
        if not self.tutor or not self.tutor.whatsapp_efectivo:
            return None
        return enlace_whatsapp(self.tutor.whatsapp_efectivo, self.mensaje_whatsapp_receta)

    @property
    def items_receta(self) -> list[dict]:
        """Devuelve la lista estructurada de medicamentos [{medicamento, uso}, ...].
        Si existe receta_items_json, lo parsea directamente.
        Si no, parsea con retrocompatibilidad el texto plano de receta_medica."""
        if self.receta_items_json:
            try:
                import json
                data = json.loads(self.receta_items_json)
                if isinstance(data, list):
                    return [item for item in data if isinstance(item, dict) and (item.get("medicamento") or item.get("uso"))]
                if isinstance(data, dict):
                    items = data.get("items", [])
                    if isinstance(items, list):
                        return [item for item in items if isinstance(item, dict) and (item.get("medicamento") or item.get("uso"))]
            except Exception:
                pass

        if not self.receta_medica:
            return []

        # Retrocompatibilidad para fórmulas guardadas como texto plano
        import re
        texto = self.receta_medica.strip()
        # Si tiene bloque final de Recomendaciones generado previamente, separarlo
        partes_rec = re.split(r'\n\s*Recomendaciones\s*:\s*\n', texto, maxsplit=1)
        cuerpo = partes_rec[0].strip()
        if not cuerpo:
            return []
        bloques = re.split(r'\n\s*(?:[IVXLCDM]{1,6}\.|\d+[\.\)])\s+', '\n' + cuerpo)
        items = []
        for b in bloques:
            b = b.strip()
            if not b:
                continue
            partes_uso = re.split(r'(?i)\b(?:uso|dosis|posologia|posología|indicaciones)\s*:\s*', b, maxsplit=1)
            if len(partes_uso) == 2:
                items.append({
                    "medicamento": partes_uso[0].strip(),
                    "uso": partes_uso[1].strip()
                })
            else:
                items.append({
                    "medicamento": b,
                    "uso": ""
                })
        return items if items else [{"medicamento": cuerpo, "uso": ""}]

    @property
    def recomendaciones_receta(self) -> str:
        """Devuelve las recomendaciones generales de la fórmula si existen."""
        if self.receta_items_json:
            try:
                import json
                data = json.loads(self.receta_items_json)
                if isinstance(data, dict):
                    return str(data.get("recomendaciones") or "").strip()
                return ""
            except Exception:
                pass
        if self.receta_medica:
            import re
            partes_rec = re.split(r'\n\s*Recomendaciones\s*:\s*\n', self.receta_medica.strip(), maxsplit=1)
            if len(partes_rec) == 2:
                return partes_rec[1].strip()
        return ""

    @property
    def tiene_receta(self) -> bool:
        """Indica si la consulta tiene fórmula médica (ítems, texto o recomendaciones de fórmula)."""
        if self.receta_medica and self.receta_medica.strip():
            return True
        if self.items_receta:
            return True
        if self.recomendaciones_receta:
            return True
        return False


    @property
    def sistemas_evaluados(self) -> dict | None:
        """Devuelve el diccionario de sistemas estructurado si examen_sistemas es JSON valido."""
        if not self.examen_sistemas:
            return None
        try:
            import json
            data = json.loads(self.examen_sistemas)
            if isinstance(data, dict) and "sistemas" in data and isinstance(data["sistemas"], dict):
                return data["sistemas"]
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        return None

    @property
    def resumen_sistemas(self) -> dict:
        """Devuelve un resumen con conteos de sistemas normales y anormales."""
        sistemas = self.sistemas_evaluados
        if not sistemas:
            return {"total": 0, "normales": 0, "anormales": 0, "anormales_lista": []}
        normales = sum(1 for s in sistemas.values() if isinstance(s, dict) and s.get("estado") == "normal")
        anormales = [s.get("nombre") or k for k, s in sistemas.items() if isinstance(s, dict) and s.get("estado") == "anormal"]
        return {
            "total": len(sistemas),
            "normales": normales,
            "anormales": len(anormales),
            "anormales_lista": anormales,
        }

    def __repr__(self):
        return f"<ConsultaMedica {self.id} mascota={self.mascota_id} fecha={self.fecha_hora}>"


class EnmiendaConsulta(BaseModel):
    """Corrección de una consulta ya firmada: la consulta original nunca se
    edita ni se borra (rule 8); toda corrección queda registrada aparte,
    con autor y fecha, y se muestra anexada al final del reporte."""

    __tablename__ = "enmiendas_consulta"

    id = db.Column(db.Integer, primary_key=True)
    consulta_id = db.Column(db.Integer, db.ForeignKey("consultas_medicas.id"), nullable=False, index=True)
    autor_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"), nullable=False)
    texto = db.Column(db.Text, nullable=False)
    fecha = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)

    consulta = db.relationship("ConsultaMedica", back_populates="enmiendas")
    autor = db.relationship("Usuario", foreign_keys=[autor_id])

    def __repr__(self):
        return f"<EnmiendaConsulta {self.id} consulta={self.consulta_id}>"


CATEGORIAS_NOTA_CLINICA = {
    "seguimiento": "Seguimiento General",
    "remision": "Remisión Externa",
    "contacto_tutor": "Contacto / Llamada Tutor",
    "cancelacion": "Cancelación / Inasistencia",
    "alerta": "Alerta / Advertencia Médica",
    "otro": "Otra Novedad",
}


class NotaClinica(BaseModel):
    """Novedad o comentario clínico puntual del paciente (llamadas, cancelaciones, remisiones, seguimiento)."""

    __tablename__ = "notas_clinicas"
    __table_args__ = (
        db.Index("ix_notas_clinicas_mascota_fecha", "mascota_id", "fecha"),
    )

    id = db.Column(db.Integer, primary_key=True)
    mascota_id = db.Column(db.Integer, db.ForeignKey("mascotas.id"), nullable=False, index=True)
    autor_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"), nullable=False)
    categoria = db.Column(db.String(40), nullable=False, default="seguimiento")
    texto = db.Column(db.Text, nullable=False)
    fecha = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)

    mascota = db.relationship("Mascota", back_populates="notas_clinicas")
    autor = db.relationship("Usuario", foreign_keys=[autor_id])

    @property
    def categoria_etiqueta(self):
        return CATEGORIAS_NOTA_CLINICA.get(self.categoria, self.categoria.capitalize())

    @property
    def badge_color(self):
        mapa = {
            "remision": "info",
            "cancelacion": "danger",
            "alerta": "warning",
            "contacto_tutor": "success",
            "seguimiento": "primary",
        }
        return mapa.get(self.categoria, "secondary")

    @property
    def icono(self):
        mapa = {
            "remision": "bi-send-check",
            "cancelacion": "bi-calendar-x",
            "alerta": "bi-exclamation-triangle",
            "contacto_tutor": "bi-telephone-outbound",
            "seguimiento": "bi-journal-text",
        }
        return mapa.get(self.categoria, "bi-chat-left-text")

    def __repr__(self):
        return f"<NotaClinica {self.id} mascota={self.mascota_id} cat={self.categoria}>"


class ControlMedico(BaseModel):
    """Registro de control clínico y evolución médica de un paciente."""

    __tablename__ = "controles_medicos"

    id = db.Column(db.Integer, primary_key=True)
    mascota_id = db.Column(db.Integer, db.ForeignKey("mascotas.id"), nullable=False, index=True)
    tutor_id = db.Column(db.Integer, db.ForeignKey("tutores.id"), nullable=False, index=True)
    veterinario_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"), nullable=False)
    consulta_origen_id = db.Column(db.Integer, db.ForeignKey("consultas_medicas.id"), nullable=True, index=True)

    fecha_hora = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)
    motivo = db.Column(db.String(255), nullable=True)  # Motivo, tipo o nombre del control (ej. Control postquirúrgico)
    peso_kg = db.Column(db.Numeric(6, 2), nullable=True)
    temperatura_c = db.Column(db.Numeric(4, 1), nullable=True)

    avances = db.Column(db.Text, nullable=False)  # Comentarios de evolución y avances del paciente
    diagnostico = db.Column(db.Text, nullable=True)  # Diagnóstico / Re-evaluación médica
    plan_terapeutico = db.Column(db.Text, nullable=False)  # Plan terapéutico y recomendaciones
    medicamento = db.Column(db.Text, nullable=True)  # Medicamento / Prescripción formulada
    observaciones = db.Column(db.Text, nullable=True)

    fecha_proximo_control = db.Column(db.DateTime(timezone=True), nullable=True)

    creado_por_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))
    fecha_registro = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)

    mascota = db.relationship("Mascota", backref=db.backref("controles", order_by="desc(ControlMedico.fecha_hora)"))
    tutor = db.relationship("Tutor")
    veterinario = db.relationship("Usuario", foreign_keys=[veterinario_id])
    creado_por = db.relationship("Usuario", foreign_keys=[creado_por_id])
    consulta_origen = db.relationship(
        "ConsultaMedica", foreign_keys=[consulta_origen_id], backref=db.backref("controles_asociados", order_by="desc(ControlMedico.fecha_hora)")
    )

    @property
    def enlace_google_calendar(self) -> str | None:
        if not self.fecha_proximo_control:
            return None
        clinica_nombre = ConfiguracionSistema.obtener("clinica_nombre", "Sandía Medicina & Spa Veterinario")
        clinica_dir = ConfiguracionSistema.obtener("clinica_direccion", "")
        motivo_txt = f" ({self.motivo})" if self.motivo else ""
        titulo = f"🐾 Próximo Control{motivo_txt} - {self.mascota.nombre if self.mascota else 'Mascota'}"
        desc = f"Cita de seguimiento médico en {clinica_nombre}.\nPaciente: {self.mascota.nombre if self.mascota else ''}\nMotivo: {self.motivo or 'Control médico'}\nIndicaciones: {self.plan_terapeutico}"
        return generar_enlace_google_calendar(
            titulo=titulo,
            fecha_inicio=self.fecha_proximo_control,
            duracion_minutos=30,
            descripcion=desc,
            ubicacion=clinica_dir,
        )

    @property
    def enlace_apple_calendar(self) -> str | None:
        if not self.fecha_proximo_control:
            return None
        return _generar_url_segura("historias.control_ics", id=self.id)

    @property
    def mensaje_whatsapp(self) -> str:
        nombre_tutor = self.tutor.nombre_completo if self.tutor else "Estimado/a tutor(a)"
        nombre_mascota = self.mascota.nombre if self.mascota else "su mascota"
        fecha_str = self.fecha_hora.strftime("%d/%m/%Y") if hasattr(self.fecha_hora, "strftime") else str(self.fecha_hora)
        clinica_nombre = ConfiguracionSistema.obtener("clinica_nombre", "Sandía · Medicina & Spa Veterinario")

        msg = f"🐾 *{clinica_nombre}* 🍉\n"
        if self.motivo:
            msg += f"📋 *INFORME DE CONTROL: {self.motivo.upper()}*\n\n"
        else:
            msg += f"📋 *INFORME DE CONTROL MÉDICO & EVOLUCIÓN*\n\n"

        msg += f"Hola *{nombre_tutor}*, te compartimos el reporte del control médico de *{nombre_mascota}* ({fecha_str}):\n\n"
        if self.motivo:
            msg += f"• *Tipo/Motivo:* {self.motivo}\n"
        msg += f"• *Evolución / Avances:* {self.avances}\n"
        if self.diagnostico:
            msg += f"• *Diagnóstico:* {self.diagnostico}\n"
        msg += f"• *Plan Terapéutico:* {self.plan_terapeutico}\n"
        if self.medicamento:
            msg += f"\n💊 *FÓRMULA / MEDICAMENTOS:*\n{self.medicamento}\n"

        if self.fecha_proximo_control:
            f_prox_str = self.fecha_proximo_control.strftime("%d/%m/%Y %I:%M %p") if hasattr(self.fecha_proximo_control, "strftime") else str(self.fecha_proximo_control)
            msg += f"\n🗓️ *PRÓXIMO CONTROL PROGRAMADO:*\n📅 *{f_prox_str}*\n\n"

            link_gcal = self.enlace_google_calendar
            link_ical = self.enlace_apple_calendar
            if link_gcal:
                msg += f"👉 *Agendar en Google Calendar:*\n{link_gcal}\n\n"
            if link_ical:
                msg += f"👉 *Agendar en iPhone / Apple Calendar (.ics):*\n{link_ical}\n\n"

        msg += f"¡Muchas gracias por confiar en nosotros! 🐾❤️\n"
        msg += f"_{clinica_nombre}_"
        return msg

    @property
    def estado_proximo_control(self) -> str:
        """Devuelve 'vencido', 'hoy', 'manana' o 'proximo'."""
        if not self.fecha_proximo_control:
            return "sin_fecha"
        hoy = hoy_bogota()
        fecha_d = self.fecha_proximo_control.date() if hasattr(self.fecha_proximo_control, "date") else self.fecha_proximo_control
        if fecha_d < hoy:
            return "vencido"
        elif fecha_d == hoy:
            return "hoy"
        elif fecha_d == hoy + timedelta(days=1):
            return "manana"
        else:
            return "proximo"

    @property
    def etiqueta_proximo_control(self) -> str:
        if not self.fecha_proximo_control:
            return ""
        est = self.estado_proximo_control
        f_str = self.fecha_proximo_control.strftime("%d/%m/%Y") if hasattr(self.fecha_proximo_control, "strftime") else str(self.fecha_proximo_control)
        hora_str = self.fecha_proximo_control.strftime("%I:%M %p") if hasattr(self.fecha_proximo_control, "strftime") else ""
        if est == "vencido":
            return f"Vencido {f_str}"
        elif est == "hoy":
            return f"Hoy {hora_str}"
        elif est == "manana":
            return f"Mañana {hora_str}"
        else:
            dias_dif = (self.fecha_proximo_control.date() - hoy_bogota()).days
            return f"En {dias_dif}d ({f_str})"

    @property
    def mensaje_whatsapp_recordatorio(self) -> str:
        nombre_tutor = self.tutor.nombre_completo if self.tutor else "Estimado/a tutor(a)"
        nombre_mascota = self.mascota.nombre if self.mascota else "su mascota"
        clinica_nombre = ConfiguracionSistema.obtener("clinica_nombre", "Sandía · Medicina & Spa Veterinario")
        clinica_dir = ConfiguracionSistema.obtener("clinica_direccion", "")
        f_prox_str = self.fecha_proximo_control.strftime("%d/%m/%Y %I:%M %p") if hasattr(self.fecha_proximo_control, "strftime") else str(self.fecha_proximo_control)

        msg = f"🐾 *{clinica_nombre}* 🍉\n"
        msg += f"🗓️ *RECORDATORIO DE CONTROL MÉDICO*\n\n"
        msg += f"Hola *{nombre_tutor}*, te recordamos que *{nombre_mascota}* tiene programada su cita de seguimiento médico:\n\n"
        msg += f"📅 *Fecha y Hora:* {f_prox_str}\n"
        if self.motivo:
            msg += f"🩺 *Motivo:* {self.motivo}\n"
        if clinica_dir:
            msg += f"📍 *Sede:* {clinica_dir}\n"
        msg += "\n"

        link_gcal = self.enlace_google_calendar
        link_ical = self.enlace_apple_calendar
        if link_gcal:
            msg += f"👉 *Agendar en Google Calendar:*\n{link_gcal}\n\n"
        if link_ical:
            msg += f"👉 *Agendar en iPhone / Apple Calendar (.ics):*\n{link_ical}\n\n"

        msg += f"¡Te esperamos con mucho gusto! 🐾❤️\n"
        msg += f"_{clinica_nombre}_"
        return msg

    @property
    def enlace_whatsapp(self) -> str | None:
        if not self.tutor or not self.tutor.whatsapp_efectivo:
            return None
        return enlace_whatsapp(self.tutor.whatsapp_efectivo, self.mensaje_whatsapp)

    @property
    def enlace_whatsapp_recordatorio(self) -> str | None:
        if not self.tutor or not self.tutor.whatsapp_efectivo or not self.fecha_proximo_control:
            return None
        return enlace_whatsapp(self.tutor.whatsapp_efectivo, self.mensaje_whatsapp_recordatorio)

    def __repr__(self):
        return f"<ControlMedico {self.id} mascota={self.mascota_id} fecha={self.fecha_hora}>"



class VacunaMascota(BaseModel):
    __tablename__ = "vacunas_mascotas"
    __table_args__ = (
        db.Index("ix_vacunas_mascotas_mascota_proxima", "mascota_id", "fecha_proxima"),
    )

    id = db.Column(db.Integer, primary_key=True)
    mascota_id = db.Column(db.Integer, db.ForeignKey("mascotas.id"), nullable=False, index=True)
    tutor_id = db.Column(db.Integer, db.ForeignKey("tutores.id"), nullable=False, index=True)
    veterinario_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))

    nombre_vacuna = db.Column(db.String(120), nullable=False)
    lote = db.Column(db.String(60))
    laboratorio = db.Column(db.String(100))
    dosis = db.Column(db.String(50), default="1.0 mL")
    fecha_aplicacion = db.Column(db.Date, nullable=False)
    fecha_proxima = db.Column(db.Date, nullable=False)
    observaciones = db.Column(db.Text)

    creado_por_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))
    fecha_registro = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)

    mascota = db.relationship("Mascota", backref=db.backref("vacunas", order_by="desc(VacunaMascota.fecha_aplicacion)"))
    tutor = db.relationship("Tutor")
    veterinario = db.relationship("Usuario", foreign_keys=[veterinario_id])
    creado_por = db.relationship("Usuario", foreign_keys=[creado_por_id])

    @property
    def estado_vencimiento(self) -> str:
        """Devuelve 'al_dia', 'proxima_vencer' (<= 15 días), o 'vencida'."""
        hoy = hoy_bogota()
        if self.fecha_proxima < hoy:
            return "vencida"
        elif (self.fecha_proxima - hoy).days <= 15:
            return "proxima_vencer"
        return "al_dia"

    @property
    def mensaje_whatsapp(self) -> str:
        """Mensaje pre-redactado de recordatorio de vacunación."""
        nombre_tutor = self.tutor.nombre_completo if self.tutor else "Estimado/a cliente"
        nombre_mascota = self.mascota.nombre if self.mascota else "su mascota"
        clinica_nombre = ConfiguracionSistema.obtener("clinica_nombre", "Sandía")
        return (
            f"Hola {nombre_tutor}, te recordamos desde {clinica_nombre} que a {nombre_mascota} le corresponde "
            f"la vacuna {self.nombre_vacuna} ({self.fecha_proxima.strftime('%d/%m/%Y')}). "
            "Agenda cuando puedas. 🐾💉"
        )

    @property
    def enlace_whatsapp(self) -> str | None:
        if not self.tutor or not self.tutor.whatsapp_efectivo:
            return None
        return enlace_whatsapp(self.tutor.whatsapp_efectivo, self.mensaje_whatsapp)

    def __repr__(self):
        return f"<VacunaMascota {self.id} mascota={self.mascota_id} vacuna={self.nombre_vacuna!r}>"


class DesparasitacionMascota(BaseModel):
    __tablename__ = "desparasitaciones_mascotas"
    __table_args__ = (
        db.Index("ix_desparasitaciones_mascotas_mascota", "mascota_id", "fecha_aplicacion"),
    )

    id = db.Column(db.Integer, primary_key=True)
    mascota_id = db.Column(db.Integer, db.ForeignKey("mascotas.id"), nullable=False, index=True)
    tutor_id = db.Column(db.Integer, db.ForeignKey("tutores.id"), nullable=False, index=True)
    veterinario_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))

    producto = db.Column(db.String(120), nullable=False)
    tipo = db.Column(db.String(20), nullable=False, default="interna")  # interna, externa, mixta
    dosis = db.Column(db.String(50))
    peso_kg = db.Column(db.Numeric(6, 2))
    fecha_aplicacion = db.Column(db.Date, nullable=False)
    fecha_proxima = db.Column(db.Date)
    observaciones = db.Column(db.Text)

    creado_por_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))
    fecha_registro = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)

    mascota = db.relationship("Mascota", backref=db.backref("desparasitaciones", order_by="desc(DesparasitacionMascota.fecha_aplicacion)"))
    tutor = db.relationship("Tutor")
    veterinario = db.relationship("Usuario", foreign_keys=[veterinario_id])
    creado_por = db.relationship("Usuario", foreign_keys=[creado_por_id])

    @property
    def estado_vencimiento(self) -> str:
        if not self.fecha_proxima:
            return "al_dia"
        hoy = hoy_bogota()
        if self.fecha_proxima < hoy:
            return "vencida"
        elif (self.fecha_proxima - hoy).days <= 15:
            return "proxima_vencer"
        return "al_dia"

    @property
    def mensaje_whatsapp(self) -> str:
        nombre_tutor = self.tutor.nombre_completo if self.tutor else "Estimado/a cliente"
        nombre_mascota = self.mascota.nombre if self.mascota else "su mascota"
        proxima_str = self.fecha_proxima.strftime("%d/%m/%Y") if self.fecha_proxima and hasattr(self.fecha_proxima, "strftime") else "próximamente"
        clinica_nombre = ConfiguracionSistema.obtener("clinica_nombre", "Sandía")
        return (
            f"Hola {nombre_tutor}, te enviamos el registro de desparasitación de {nombre_mascota}:\n"
            f"• Producto: {self.producto} ({self.tipo.capitalize()})\n"
            f"• Próxima dosis: {proxima_str}\n"
            f"¡Gracias por cuidar la salud de tu mascota con {clinica_nombre}! 🐾"
        )

    @property
    def enlace_whatsapp(self) -> str | None:
        if not self.tutor or not self.tutor.whatsapp_efectivo:
            return None
        return enlace_whatsapp(self.tutor.whatsapp_efectivo, self.mensaje_whatsapp)

    def __repr__(self):
        return f"<DesparasitacionMascota {self.id} mascota={self.mascota_id} producto={self.producto!r}>"






# ---------------------------------------------------------------------------
# Agenda médica general y Servicios de Salud
# ---------------------------------------------------------------------------

CATEGORIAS_SERVICIO_SALUD = {
    "consulta": "Consulta Médica",
    "vacunacion": "Vacunación & Inmunización",
    "desparasitacion": "Desparasitación",
    "procedimiento": "Procedimiento / Curación",
    "cirugia": "Cirugía & Quirófano",
    "laboratorio": "Exámenes & Laboratorio",
    "imagenologia": "Ecografía & Rayos X",
    "certificado": "Certificados & Documentos",
    "control": "Control & Seguimiento",
    "otro": "Otro Servicio de Salud",
}


class ServicioSalud(BaseModel):
    """Catálogo independiente de servicios médicos y asistenciales de salud.
    No requiere inventario ni stock físico."""

    __tablename__ = "servicios_salud"

    id = db.Column(db.Integer, primary_key=True)
    nombre = db.Column(db.String(120), nullable=False)
    categoria = db.Column(db.String(30), nullable=False, default="consulta")
    descripcion = db.Column(db.Text)
    duracion_minutos = db.Column(db.Integer, nullable=False, default=30)
    precio_sugerido = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    especie = db.Column(db.String(20))
    activo = db.Column(db.Boolean, nullable=False, default=True)

    creado_por_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))
    fecha_registro = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)

    creado_por = db.relationship("Usuario", foreign_keys=[creado_por_id])

    @property
    def categoria_etiqueta(self):
        return CATEGORIAS_SERVICIO_SALUD.get(self.categoria, self.categoria.capitalize())

    def __repr__(self):
        return f"<ServicioSalud {self.id} {self.nombre}>"


TIPOS_CITA = {
    "consulta": "Consulta",
    "vacunacion": "Vacunación",
    "cirugia": "Cirugía",
    "control": "Control",
    "examen": "Examen / Laboratorio",
    "otro": "Otro",
}

ESTADOS_CITA = {
    "programada": "Programada",
    "confirmada": "Confirmada",
    "en_atencion": "En atención",
    "cumplida": "Cumplida",
    "no_asistio": "No asistió",
    "cancelada": "Cancelada",
}


class Cita(BaseModel):
    """Agenda médica general: consultas, vacunación, cirugía y controles.
    Es independiente de ``CitaSpa`` (agenda de grooming)."""

    __tablename__ = "citas"
    __table_args__ = (
        db.Index("ix_citas_fecha_hora", "fecha_hora"),
        db.Index("ix_citas_estado", "estado"),
    )

    id = db.Column(db.Integer, primary_key=True)
    mascota_id = db.Column(db.Integer, db.ForeignKey("mascotas.id"), nullable=False, index=True)
    tutor_id = db.Column(db.Integer, db.ForeignKey("tutores.id"), nullable=False, index=True)
    profesional_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"), index=True)
    servicio_salud_id = db.Column(db.Integer, db.ForeignKey("servicios_salud.id"), nullable=True)

    tipo = db.Column(db.String(20), nullable=False, default="consulta")
    fecha_hora = db.Column(db.DateTime(timezone=True), nullable=False)
    duracion_minutos = db.Column(db.Integer, nullable=False, default=30)
    estado = db.Column(db.String(20), nullable=False, default="programada")
    motivo = db.Column(db.String(255))
    notas = db.Column(db.Text)
    recordatorio_enviado = db.Column(db.Boolean, nullable=False, default=False)

    creado_por_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))
    fecha_registro = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)

    mascota = db.relationship("Mascota")
    tutor = db.relationship("Tutor")
    profesional = db.relationship("Usuario", foreign_keys=[profesional_id])
    servicio_salud = db.relationship("ServicioSalud")
    creado_por = db.relationship("Usuario", foreign_keys=[creado_por_id])

    @validates("tipo")
    def _validar_tipo(self, _clave, valor):
        valor = valor or "consulta"
        if valor not in TIPOS_CITA:
            raise ValueError(f"Tipo de cita inválido: {valor!r}")
        return valor

    @validates("estado")
    def _validar_estado(self, _clave, valor):
        valor = valor or "programada"
        if valor not in ESTADOS_CITA:
            raise ValueError(f"Estado de cita inválido: {valor!r}")
        return valor

    @property
    def tipo_etiqueta(self):
        return TIPOS_CITA.get(self.tipo, self.tipo)

    @property
    def estado_etiqueta(self):
        return ESTADOS_CITA.get(self.estado, self.estado)

    @property
    def mensaje_whatsapp(self) -> str:
        nombre_tutor = self.tutor.nombre_completo if self.tutor else "Estimado/a cliente"
        nombre_mascota = self.mascota.nombre if self.mascota else "su mascota"
        return (
            f"¡Hola {nombre_tutor}! 👋🍉 Te recordamos con mucho cariño desde *Sandía Medicina & Spa Veterinario* la cita de *{nombre_mascota}* "
            f"({self.tipo_etiqueta}) programada para el {self.fecha_hora.strftime('%d/%m/%Y')} a las "
            f"{self.fecha_hora.strftime('%I:%M %p')}. ¡Te esperamos! 🐾✨"
        )

    @property
    def enlace_whatsapp(self) -> str | None:
        if not self.tutor or not self.tutor.whatsapp_efectivo:
            return None
        return enlace_whatsapp(self.tutor.whatsapp_efectivo, self.mensaje_whatsapp)

    def __repr__(self):
        return f"<Cita {self.id} {self.tipo} {self.fecha_hora}>"


# ---------------------------------------------------------------------------
# Hospitalización
# ---------------------------------------------------------------------------

ESTADOS_HOSPITALIZACION = {
    "activa": "Activa",
    "alta": "De alta",
    "fallecido": "Fallecido",
    "remitido": "Remitido",
}


class Hospitalizacion(BaseModel):
    __tablename__ = "hospitalizaciones"
    __table_args__ = (db.Index("ix_hospitalizaciones_estado", "estado"),)

    id = db.Column(db.Integer, primary_key=True)
    mascota_id = db.Column(db.Integer, db.ForeignKey("mascotas.id"), nullable=False, index=True)
    tutor_id = db.Column(db.Integer, db.ForeignKey("tutores.id"), nullable=False)
    veterinario_responsable_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))

    fecha_ingreso = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)
    fecha_egreso = db.Column(db.DateTime(timezone=True))
    motivo = db.Column(db.Text, nullable=False)
    diagnostico = db.Column(db.Text)
    jaula = db.Column(db.String(30))
    estado = db.Column(db.String(20), nullable=False, default="activa")
    costo_dia = db.Column(db.Numeric(12, 2), nullable=False, default=Decimal("0.00"))
    venta_id = db.Column(db.Integer, db.ForeignKey("ventas.id"))

    creado_por_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))
    fecha_registro = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)

    mascota = db.relationship("Mascota")
    tutor = db.relationship("Tutor")
    veterinario_responsable = db.relationship("Usuario", foreign_keys=[veterinario_responsable_id])
    creado_por = db.relationship("Usuario", foreign_keys=[creado_por_id])
    venta = db.relationship("Venta")
    evoluciones = db.relationship(
        "EvolucionHospitalaria", back_populates="hospitalizacion",
        order_by="desc(EvolucionHospitalaria.fecha_hora)", cascade="all, delete-orphan",
    )

    @validates("estado")
    def _validar_estado(self, _clave, valor):
        valor = valor or "activa"
        if valor not in ESTADOS_HOSPITALIZACION:
            raise ValueError(f"Estado de hospitalización inválido: {valor!r}")
        return valor

    @property
    def estado_etiqueta(self):
        return ESTADOS_HOSPITALIZACION.get(self.estado, self.estado)

    @property
    def dias_hospitalizado(self) -> int:
        fin = self.fecha_egreso or obtener_hora_bogota()
        return max(1, (fin.date() - self.fecha_ingreso.date()).days + 1)

    @property
    def costo_estimado(self):
        return self.costo_dia * self.dias_hospitalizado

    def __repr__(self):
        return f"<Hospitalizacion {self.id} mascota={self.mascota_id} estado={self.estado}>"


class EvolucionHospitalaria(BaseModel):
    __tablename__ = "evoluciones_hospitalarias"

    id = db.Column(db.Integer, primary_key=True)
    hospitalizacion_id = db.Column(db.Integer, db.ForeignKey("hospitalizaciones.id"), nullable=False, index=True)
    usuario_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"), nullable=False)
    fecha_hora = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)
    constantes = db.Column(db.Text)
    tratamiento_aplicado = db.Column(db.Text)
    observaciones = db.Column(db.Text)
    alimentacion = db.Column(db.String(120))
    eliminaciones = db.Column(db.String(120))

    hospitalizacion = db.relationship("Hospitalizacion", back_populates="evoluciones")
    usuario = db.relationship("Usuario", foreign_keys=[usuario_id])

    def __repr__(self):
        return f"<EvolucionHospitalaria {self.id} hosp={self.hospitalizacion_id}>"


# ---------------------------------------------------------------------------
# Cirugías
# ---------------------------------------------------------------------------


class Cirugia(BaseModel):
    __tablename__ = "cirugias"

    id = db.Column(db.Integer, primary_key=True)
    mascota_id = db.Column(db.Integer, db.ForeignKey("mascotas.id"), nullable=False, index=True)
    tutor_id = db.Column(db.Integer, db.ForeignKey("tutores.id"), nullable=False)
    veterinario_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"), nullable=False)

    tipo_procedimiento = db.Column(db.String(150), nullable=False)
    fecha = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)
    consentimiento_firmado = db.Column(db.Boolean, nullable=False, default=False)
    archivo_consentimiento = db.Column(db.String(255))
    notas_prequirurgicas = db.Column(db.Text)
    protocolo_anestesico = db.Column(db.Text)
    notas_postquirurgicas = db.Column(db.Text)
    venta_id = db.Column(db.Integer, db.ForeignKey("ventas.id"))

    creado_por_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))
    fecha_registro = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)

    mascota = db.relationship("Mascota")
    tutor = db.relationship("Tutor")
    veterinario = db.relationship("Usuario", foreign_keys=[veterinario_id])
    creado_por = db.relationship("Usuario", foreign_keys=[creado_por_id])
    venta = db.relationship("Venta")

    def __repr__(self):
        return f"<Cirugia {self.id} {self.tipo_procedimiento!r} mascota={self.mascota_id}>"


# ---------------------------------------------------------------------------
# Exámenes de laboratorio
# ---------------------------------------------------------------------------

CATEGORIAS_EXAMEN = {
    "laboratorio": "Examen de Laboratorio",
    "radiografia": "Radiografía (Rayos X)",
    "ecografia": "Ecografía / Ultrasonido",
    "cardiologia": "Reporte Cardiológico",
    "otro": "Otra Ayuda Diagnóstica",
}

ESTADOS_EXAMEN = {
    "solicitado": "Solicitado",
    "en_proceso": "En proceso",
    "con_resultado": "Con resultado",
}


class ExamenLaboratorio(BaseModel):
    __tablename__ = "examenes_laboratorio"
    __table_args__ = (
        db.Index("ix_examenes_laboratorio_estado", "estado"),
        db.Index("ix_examenes_laboratorio_categoria", "categoria"),
    )

    id = db.Column(db.Integer, primary_key=True)
    mascota_id = db.Column(db.Integer, db.ForeignKey("mascotas.id"), nullable=False, index=True)
    consulta_id = db.Column(db.Integer, db.ForeignKey("consultas_medicas.id"))
    solicitado_por_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))

    categoria = db.Column(db.String(50), default="laboratorio", nullable=False)
    tipo_examen = db.Column(db.String(150), nullable=False)
    fecha_toma = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)
    fecha_programada = db.Column(db.DateTime(timezone=True), nullable=True)
    laboratorio_externo = db.Column(db.String(150))
    archivo_resultado = db.Column(db.String(255))
    interpretacion = db.Column(db.Text)
    observaciones = db.Column(db.Text)
    estado = db.Column(db.String(20), nullable=False, default="solicitado")

    fecha_registro = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)

    mascota = db.relationship("Mascota")
    consulta = db.relationship(
        "ConsultaMedica",
        backref=db.backref("examenes_asociados", order_by="ExamenLaboratorio.id.asc()"),
    )
    solicitado_por = db.relationship("Usuario", foreign_keys=[solicitado_por_id])

    @validates("estado")
    def _validar_estado(self, _clave, valor):
        valor = valor or "solicitado"
        if valor not in ESTADOS_EXAMEN:
            raise ValueError(f"Estado de examen inválido: {valor!r}")
        return valor

    @property
    def estado_etiqueta(self):
        return ESTADOS_EXAMEN.get(self.estado, self.estado)

    @property
    def categoria_etiqueta(self):
        return CATEGORIAS_EXAMEN.get(self.categoria or "laboratorio", "Examen")

    @property
    def icono_categoria(self):
        cat = self.categoria or "laboratorio"
        if cat == "radiografia":
            return "bi-film"
        elif cat == "ecografia":
            return "bi-soundwave"
        elif cat == "cardiologia":
            return "bi-heart-pulse"
        elif cat == "laboratorio":
            return "bi-clipboard2-pulse"
        return "bi-file-earmark-medical"

    @property
    def color_categoria(self):
        cat = self.categoria or "laboratorio"
        if cat == "radiografia":
            return "warning"
        elif cat == "ecografia":
            return "info"
        elif cat == "cardiologia":
            return "danger"
        elif cat == "laboratorio":
            return "primary"
        return "secondary"

    @property
    def es_imagen(self) -> bool:
        if not self.archivo_resultado:
            return False
        ext = self.archivo_resultado.rsplit(".", 1)[-1].lower() if "." in self.archivo_resultado else ""
        return ext in ("jpg", "jpeg", "png", "webp", "gif")

    @property
    def es_pdf(self) -> bool:
        if not self.archivo_resultado:
            return False
        return self.archivo_resultado.lower().endswith(".pdf")

    @property
    def fecha_efectiva(self):
        """Devuelve fecha_programada si existe, de lo contrario fecha_toma."""
        return self.fecha_programada or self.fecha_toma

    @property
    def estado_proximo_examen(self) -> str:
        """Devuelve 'vencido', 'hoy', 'manana', 'proximo' o 'sin_fecha'."""
        f = self.fecha_programada
        if not f:
            return "sin_fecha"
        hoy = hoy_bogota()
        fecha_d = f.date() if hasattr(f, "date") else f
        if fecha_d < hoy:
            return "vencido"
        elif fecha_d == hoy:
            return "hoy"
        elif fecha_d == hoy + timedelta(days=1):
            return "manana"
        else:
            return "proximo"

    @property
    def etiqueta_proximo_examen(self) -> str:
        if not self.fecha_programada:
            return ""
        est = self.estado_proximo_examen
        f_str = self.fecha_programada.strftime("%d/%m/%Y") if hasattr(self.fecha_programada, "strftime") else str(self.fecha_programada)
        hora_str = self.fecha_programada.strftime("%I:%M %p") if hasattr(self.fecha_programada, "strftime") else ""
        if est == "vencido":
            return f"Vencido {f_str}"
        elif est == "hoy":
            return f"Hoy {hora_str}"
        elif est == "manana":
            return f"Mañana {hora_str}"
        else:
            dias_dif = (self.fecha_programada.date() - hoy_bogota()).days
            return f"En {dias_dif}d ({f_str})"

    @property
    def enlace_google_calendar(self) -> str | None:
        if not self.fecha_programada:
            return None
        clinica_nombre = ConfiguracionSistema.obtener("clinica_nombre", "Sandía Medicina & Spa Veterinario")
        clinica_dir = ConfiguracionSistema.obtener("clinica_direccion", "")
        titulo = f"🔬 Examen ({self.tipo_examen}) - {self.mascota.nombre if self.mascota else 'Mascota'}"
        desc = f"Examen clínico programado en {clinica_nombre}.\nPaciente: {self.mascota.nombre if self.mascota else ''}\nExamen: {self.tipo_examen}\nNotas: {self.observaciones or ''}"
        return generar_enlace_google_calendar(
            titulo=titulo,
            fecha_inicio=self.fecha_programada,
            duracion_minutos=30,
            descripcion=desc,
            ubicacion=clinica_dir,
        )

    @property
    def mensaje_whatsapp_recordatorio(self) -> str:
        nombre_tutor = self.mascota.tutor.nombre_completo if (self.mascota and self.mascota.tutor) else "Estimado/a tutor(a)"
        nombre_mascota = self.mascota.nombre if self.mascota else "su mascota"
        clinica_nombre = ConfiguracionSistema.obtener("clinica_nombre", "Sandía · Medicina & Spa Veterinario")
        clinica_dir = ConfiguracionSistema.obtener("clinica_direccion", "")
        f_prox_str = self.fecha_programada.strftime("%d/%m/%Y %I:%M %p") if hasattr(self.fecha_programada, "strftime") else str(self.fecha_programada)

        msg = f"🐾 *{clinica_nombre}* 🍉\n"
        msg += f"🔬 *RECORDATORIO DE EXAMEN MÉDICO / AYUDA DIAGNÓSTICA*\n\n"
        msg += f"Hola *{nombre_tutor}*, te recordamos que *{nombre_mascota}* tiene programado su examen médico:\n\n"
        msg += f"📋 *Examen / Estudio:* {self.tipo_examen}\n"
        msg += f"📅 *Fecha y Hora:* {f_prox_str}\n"
        if self.observaciones:
            msg += f"📝 *Indicaciones previas:* {self.observaciones}\n"
        if clinica_dir:
            msg += f"📍 *Sede:* {clinica_dir}\n"
        msg += "\n"

        link_gcal = self.enlace_google_calendar
        if link_gcal:
            msg += f"👉 *Agendar en Google Calendar:*\n{link_gcal}\n\n"

        msg += f"¡Te esperamos con {nombre_mascota}! 🐾✨\n"
        msg += f"_{clinica_nombre}_"
        return msg

    @property
    def enlace_whatsapp_recordatorio(self) -> str | None:
        tutor = self.mascota.tutor if self.mascota else None
        if not tutor or not tutor.whatsapp_efectivo or not self.fecha_programada:
            return None
        return enlace_whatsapp(tutor.whatsapp_efectivo, self.mensaje_whatsapp_recordatorio)

    def __repr__(self):
        return f"<ExamenLaboratorio {self.id} {self.tipo_examen!r} categoria={self.categoria} estado={self.estado}>"


# ---------------------------------------------------------------------------
# Gastos
# ---------------------------------------------------------------------------

TIPOS_GASTO = {"diario": "Gasto diario", "indirecto": "Costo indirecto"}
CATEGORIAS_GASTO = {
    "arriendo": "Arriendo",
    "servicios_publicos": "Servicios públicos",
    "nomina": "Nómina",
    "insumos": "Insumos",
    "mantenimiento": "Mantenimiento",
    "transporte": "Transporte",
    "marketing": "Marketing",
    "impuestos": "Impuestos",
    "otro": "Otro",
}


class Gasto(BaseModel):
    __tablename__ = "gastos"
    __table_args__ = (db.Index("ix_gastos_fecha", "fecha_gasto"),)

    id = db.Column(db.Integer, primary_key=True)
    usuario_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"), nullable=False)
    tipo_gasto = db.Column(db.String(20), nullable=False, default="diario")
    categoria = db.Column(db.String(30), nullable=False, default="otro")
    descripcion = db.Column(db.String(255), nullable=False)
    monto = db.Column(db.Numeric(12, 2), nullable=False)
    fecha_gasto = db.Column(db.Date, nullable=False, default=hoy_bogota)
    comprobante = db.Column(db.String(255))

    fecha_registro = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)

    usuario = db.relationship("Usuario", foreign_keys=[usuario_id])

    @validates("tipo_gasto")
    def _validar_tipo(self, _clave, valor):
        valor = valor or "diario"
        if valor not in TIPOS_GASTO:
            raise ValueError(f"Tipo de gasto inválido: {valor!r}")
        return valor

    @validates("categoria")
    def _validar_categoria(self, _clave, valor):
        valor = valor or "otro"
        if valor not in CATEGORIAS_GASTO:
            raise ValueError(f"Categoría de gasto inválida: {valor!r}")
        return valor

    @property
    def categoria_etiqueta(self):
        return CATEGORIAS_GASTO.get(self.categoria, self.categoria)

    @property
    def tipo_etiqueta(self):
        return TIPOS_GASTO.get(self.tipo_gasto, self.tipo_gasto)

    def __repr__(self):
        return f"<Gasto {self.id} {self.descripcion!r} {self.monto}>"


# ---------------------------------------------------------------------------
# Compras a crédito a proveedores
# ---------------------------------------------------------------------------

ESTADOS_FACTURA_PROVEEDOR = {"pendiente": "Pendiente", "pagada": "Pagada", "vencida": "Vencida", "anulada": "Anulada"}


class FacturaProveedor(BaseModel):
    __tablename__ = "facturas_proveedor"
    __table_args__ = (db.Index("ix_facturas_proveedor_estado", "estado"),)

    id = db.Column(db.Integer, primary_key=True)
    proveedor_id = db.Column(db.Integer, db.ForeignKey("proveedores.id"), nullable=False, index=True)
    numero_factura = db.Column(db.String(60), nullable=False)
    fecha_factura = db.Column(db.Date, nullable=False, default=hoy_bogota)
    fecha_vencimiento = db.Column(db.Date)
    monto_total = db.Column(db.Numeric(12, 2), nullable=False)
    estado = db.Column(db.String(20), nullable=False, default="pendiente")
    notas = db.Column(db.Text)
    archivo = db.Column(db.String(255))

    creado_por_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))
    fecha_registro = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)

    proveedor = db.relationship("Proveedor")
    creado_por = db.relationship("Usuario", foreign_keys=[creado_por_id])
    pagos = db.relationship(
        "PagoProveedor", back_populates="factura", order_by="PagoProveedor.fecha_pago", cascade="all, delete-orphan"
    )

    @validates("estado")
    def _validar_estado(self, _clave, valor):
        valor = valor or "pendiente"
        if valor not in ESTADOS_FACTURA_PROVEEDOR:
            raise ValueError(f"Estado de factura inválido: {valor!r}")
        return valor

    @property
    def estado_etiqueta(self):
        return ESTADOS_FACTURA_PROVEEDOR.get(self.estado, self.estado)

    @property
    def total_abonado(self):
        return sum((p.monto for p in self.pagos), Decimal("0.00"))

    @property
    def saldo_pendiente(self):
        return self.monto_total - self.total_abonado

    def __repr__(self):
        return f"<FacturaProveedor {self.id} {self.numero_factura} saldo={self.saldo_pendiente}>"


class PagoProveedor(BaseModel):
    __tablename__ = "pagos_proveedor"

    id = db.Column(db.Integer, primary_key=True)
    factura_id = db.Column(db.Integer, db.ForeignKey("facturas_proveedor.id"), nullable=False, index=True)
    usuario_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))
    monto = db.Column(db.Numeric(12, 2), nullable=False)
    metodo_pago = db.Column(db.String(30), nullable=False, default="transferencia")
    fecha_pago = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)
    notas = db.Column(db.Text)

    factura = db.relationship("FacturaProveedor", back_populates="pagos")
    usuario = db.relationship("Usuario", foreign_keys=[usuario_id])

    def __repr__(self):
        return f"<PagoProveedor {self.id} factura={self.factura_id} monto={self.monto}>"


# ---------------------------------------------------------------------------
# Cartera de tutores con crédito
# ---------------------------------------------------------------------------

ESTADOS_FACTURA_TUTOR = {"pendiente": "Pendiente", "pagada": "Pagada", "anulada": "Anulada"}


class CuentaTutor(BaseModel):
    """Factura a crédito de un tutor (fía) con sus abonos. Distinta de una
    ``Venta`` de contado; se usa para clientes con crédito autorizado."""

    __tablename__ = "cuentas_tutor"
    __table_args__ = (db.Index("ix_cuentas_tutor_estado", "estado"),)

    id = db.Column(db.Integer, primary_key=True)
    tutor_id = db.Column(db.Integer, db.ForeignKey("tutores.id"), nullable=False, index=True)
    venta_id = db.Column(db.Integer, db.ForeignKey("ventas.id"))
    descripcion = db.Column(db.String(255), nullable=False)
    monto_total = db.Column(db.Numeric(12, 2), nullable=False)
    estado = db.Column(db.String(20), nullable=False, default="pendiente")
    fecha_factura = db.Column(db.Date, nullable=False, default=hoy_bogota)
    fecha_vencimiento = db.Column(db.Date)

    creado_por_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))
    fecha_registro = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)

    tutor = db.relationship("Tutor")
    venta = db.relationship("Venta")
    creado_por = db.relationship("Usuario", foreign_keys=[creado_por_id])
    abonos = db.relationship(
        "AbonoCuentaTutor", back_populates="cuenta", order_by="AbonoCuentaTutor.fecha_pago", cascade="all, delete-orphan"
    )

    @validates("estado")
    def _validar_estado(self, _clave, valor):
        valor = valor or "pendiente"
        if valor not in ESTADOS_FACTURA_TUTOR:
            raise ValueError(f"Estado de cuenta inválido: {valor!r}")
        return valor

    @property
    def estado_etiqueta(self):
        return ESTADOS_FACTURA_TUTOR.get(self.estado, self.estado)

    @property
    def total_abonado(self):
        return sum((a.monto for a in self.abonos), Decimal("0.00"))

    @property
    def saldo_pendiente(self):
        return self.monto_total - self.total_abonado

    def __repr__(self):
        return f"<CuentaTutor {self.id} tutor={self.tutor_id} saldo={self.saldo_pendiente}>"


class AbonoCuentaTutor(BaseModel):
    __tablename__ = "abonos_cuenta_tutor"

    id = db.Column(db.Integer, primary_key=True)
    cuenta_id = db.Column(db.Integer, db.ForeignKey("cuentas_tutor.id"), nullable=False, index=True)
    usuario_id = db.Column(db.Integer, db.ForeignKey("usuarios.id"))
    monto = db.Column(db.Numeric(12, 2), nullable=False)
    metodo_pago = db.Column(db.String(30), nullable=False, default="efectivo")
    fecha_pago = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)
    notas = db.Column(db.Text)

    cuenta = db.relationship("CuentaTutor", back_populates="abonos")
    usuario = db.relationship("Usuario", foreign_keys=[usuario_id])

    def __repr__(self):
        return f"<AbonoCuentaTutor {self.id} cuenta={self.cuenta_id} monto={self.monto}>"


# ---------------------------------------------------------------------------
# Consentimientos Informados Digitales
# ---------------------------------------------------------------------------

TIPOS_CONSENTIMIENTO = {
    "eutanasia": "Eutanasia Humanitaria",
    "anestesia": "Anestesia y Sedación",
    "quirurgico": "Acto Quirúrgico",
    "hospitalizacion": "Hospitalización y Cuidados Críticos",
    "alta_voluntaria": "Declinación de Servicios / Alta Voluntaria",
    "personalizado": "Consentimiento Personalizado",
}

ESTADOS_CONSENTIMIENTO = {
    "borrador": "Borrador",
    "pendiente_firma": "Pendiente de firma",
    "firmado": "Firmado",
    "rechazado": "Rechazado",
    "anulado": "Anulado",
}

DESTINOS_CUERPO = {
    "cremacion_individual": "Cremación Individual (con cenizas)",
    "cremacion_comun": "Cremación Comunitaria",
    "biologico": "Disposición Biológica Normativa",
    "retiro_tutor": "Retiro por el Tutor",
}

CLASIFICACIONES_ASA = {
    "I": "ASA I - Paciente sano",
    "II": "ASA II - Enfermedad sistémica leve",
    "III": "ASA III - Enfermedad sistémica grave",
    "IV": "ASA IV - Enfermedad sistémica grave con amenaza vital",
    "V": "ASA V - Paciente moribundo",
    "E": "Sufijo E - Procedimiento de Emergencia",
}


class PlantillaConsentimiento(BaseModel):
    __tablename__ = "plantillas_consentimientos"

    id = db.Column(db.Integer, primary_key=True)
    codigo = db.Column(db.String(50), unique=True, nullable=False, index=True)
    tipo = db.Column(db.String(40), nullable=False, index=True)
    titulo = db.Column(db.String(150), nullable=False)
    descripcion_corta = db.Column(db.String(255))
    contenido_template = db.Column(db.Text, nullable=False)
    es_sistema = db.Column(db.Boolean, nullable=False, default=False)
    activo = db.Column(db.Boolean, nullable=False, default=True)
    version = db.Column(db.Integer, nullable=False, default=1)
    creado_en = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)
    actualizado_en = db.Column(db.DateTime(timezone=True), default=obtener_hora_bogota, onupdate=obtener_hora_bogota)

    consentimientos = db.relationship("ConsentimientoEmitido", back_populates="plantilla")

    @property
    def tipo_etiqueta(self) -> str:
        return TIPOS_CONSENTIMIENTO.get(self.tipo, self.tipo)

    @classmethod
    def asegurar_plantillas_base(cls):
        """Garantiza que las 5 plantillas médico-legales predeterminadas existan en la base de datos."""
        plantillas_predeterminadas = [
            {
                "codigo": "EUTANASIA_V1",
                "tipo": "eutanasia",
                "titulo": "Consentimiento Informado para Eutanasia Humanitaria",
                "descripcion_corta": "Autorización para cese indoloro de funciones vitales y disposición de restos",
                "contenido_template": """CONSENTIMIENTO INFORMADO PARA EUTANASIA HUMANITARIA Y DESTINO DE RESTOS

En la ciudad de {{nombre_clinica}}, a las {{fecha_hora}}, yo, {{nombre_tutor}}, identificado(a) con documento de identidad No. {{documento_tutor}}, domiciliado(a) en {{direccion_tutor}}, teléfono {{telefono_tutor}} y correo electrónico {{email_tutor}}, en mi calidad de tutor(a) legal y responsable directo(a) del paciente que responde al nombre de {{nombre_paciente}}:

DATOS DEL PACIENTE:
• Especie: {{especie}} | Raza: {{raza}} | Sexo: {{sexo}} | Edad: {{edad}} | Peso: {{peso}} kg | Microchip: {{id_microchip}}

DECLARO LIBRE, CONSCIENTE Y VOLUNTARIAMENTE:
1. DIAGNÓSTICO Y CONDICIÓN MÉDICA: Que el Médico Veterinario tratante, Dr.(a) {{nombre_veterinario}}, con Tarjeta Profesional No. {{tarjeta_profesional}}, me ha explicado de manera clara, detallada y comprensible el diagnóstico/motivo: "{{diagnostico_motivo}}", evidenciando que mi mascota presenta un cuadro clínico incompatible con una calidad de vida digna, cursando con dolor o sufrimiento no mitigable.

2. AUTORIZACIÓN DEL ACTO MÉDICO: Otorgo mi autorización expresa e irrevocable al equipo médico de {{nombre_clinica}} para realizar el procedimiento de EUTANASIA HUMANITARIA bajo protocolos éticos, mediante sedación profunda previa seguida de sobredosis anestésica para garantizar el cese indoloro de sus funciones vitales.

3. EXONERACIÓN DE RESPONSABILIDAD: Certifico que el paciente no ha mordido a ninguna persona o animal en los últimos 15 días calendario. Exonero plenamente a {{nombre_clinica}} y al equipo veterinario de cualquier responsabilidad legal o patrimonial derivada de este procedimiento.

4. DISPOSICIÓN DEL RESTO DEL CUERPO:
Autorizo la disposición de los restos mortales conforme a la normativa sanitaria y la opción pactada con el centro veterinario.""",
                "es_sistema": True,
                "activo": True,
                "version": 1,
            },
            {
                "codigo": "ANESTESIA_V1",
                "tipo": "anestesia",
                "titulo": "Consentimiento Informado para Anestesia y Sedación",
                "descripcion_corta": "Autorización de sedación, evaluación prequirúrgica y manejo de emergencias",
                "contenido_template": """CONSENTIMIENTO INFORMADO PARA PROCEDIMIENTOS ANESTÉSICOS Y SEDACIÓN

DATOS GENERALES:
• Clínica: {{nombre_clinica}} | Fecha y Hora: {{fecha_hora}}
• Médico Veterinario: Dr.(a) {{nombre_veterinario}} (T.P. {{tarjeta_profesional}})
• Tutor: {{nombre_tutor}} (Doc: {{documento_tutor}}, Tel: {{telefono_tutor}})
• Paciente: {{nombre_paciente}} | Especie: {{especie}} | Raza: {{raza}} | Edad: {{edad}} | Peso: {{peso}} kg

Por medio del presente documento, autorizo la administración de sedación, anestesia regional o anestesia general a mi mascota para la realización de: "{{diagnostico_motivo}}".

CLÁUSULAS INFORMATIVAS Y DE CONSENTIMIENTO:
1. RIESGO INHERENTE: Se me ha informado que todo procedimiento que requiera anestesia o sedación conlleva un riesgo inherente de complicaciones impredecibles (hipotensión, bradicardia, arritmias, shock, reacciones farmacológicas adversas, paro cardiorrespiratorio e incluso la muerte), aun cuando se utilicen los fármacos más seguros y monitorización continua.

2. EXÁMENES PREANESTÉSICOS: Reconozco la importancia crítica de los análisis de laboratorio y cardiológicos previos para mitigar riesgos, los cuales he aportado o autorizado según indicación médica.

3. AYUNO PREVIO: Certifico haber cumplido rigurosamente con el tiempo de ayuno sólido y líquido indicado por el médico veterinario.

4. AUTORIZACIÓN DE EMERGENCIAS: En caso de presentarse una contingencia durante el acto anestésico, autorizo al equipo médico a administrar fármacos de soporte vital y maniobras de estabilización pertinentes.""",
                "es_sistema": True,
                "activo": True,
                "version": 1,
            },
            {
                "codigo": "QUIRURGICO_V1",
                "tipo": "quirurgico",
                "titulo": "Consentimiento Informado para Procedimiento Quirúrgico",
                "descripcion_corta": "Autorización de cirugía, riesgos inherentes y cuidados postoperatorios",
                "contenido_template": """CONSENTIMIENTO INFORMADO PARA ACTO QUIRÚRGICO

En las instalaciones de {{nombre_clinica}}, a las {{fecha_hora}}:
Yo, {{nombre_tutor}}, con documento de identidad {{documento_tutor}}, AUTORIZO la intervención quirúrgica de mi mascota {{nombre_paciente}} (Especie: {{especie}}, Raza: {{raza}}, Sexo: {{sexo}}, Edad: {{edad}}, Peso: {{peso}} kg).

PROCEDIMIENTO QUIRÚRGICO PROGRAMADO:
• Procedimiento: {{diagnostico_motivo}}
• Cirujano Responsable: Dr.(a) {{nombre_veterinario}} | T.P. {{tarjeta_profesional}}

MANIFIESTO Y ACEPTO QUE:
1. INFORMACIÓN RECIBIDA: El cirujano veterinario me ha explicado con claridad la técnica quirúrgica, los objetivos terapéuticos y los pronósticos esperados.

2. RIESGOS Y COMPLICACIONES: Comprendo que toda cirugía conlleva riesgos potenciales tales como hemorragias, infección del sitio quirúrgico, dehiscencia de suturas, seromas o intolerancia a implantes.

3. HALLAZGOS INTRAOPERATORIOS: Autorizo al cirujano a modificar la técnica o extender la intervención si durante el acto quirúrgico se presentan hallazgos o emergencias imprevistas que comprometan la salud del paciente.

4. CUIDADOS POSTOPERATORIOS: Me comprometo a cumplir estrictamente el tratamiento analgésico y antibiótico prescrito, mantener el collar isabelino o body de protección, guardar reposo y acudir a las revisiones y retiro de puntos.""",
                "es_sistema": True,
                "activo": True,
                "version": 1,
            },
            {
                "codigo": "HOSPITALIZACION_V1",
                "tipo": "hospitalizacion",
                "titulo": "Consentimiento para Hospitalización y Directiva de RCP",
                "descripcion_corta": "Admisión hospitalaria, medicación supervisada y directiva de Reanimación Cardiopulmonar",
                "contenido_template": """CONTRATO DE ADMISIÓN Y CONSENTIMIENTO PARA HOSPITALIZACIÓN / CUIDADOS CRÍTICOS

• Centro Veterinario: {{nombre_clinica}} | Fecha de Ingreso: {{fecha_hora}}
• Tutor Responsable: {{nombre_tutor}} | Identificación: {{documento_tutor}} | Tel: {{telefono_tutor}}
• Paciente: {{nombre_paciente}} | Especie: {{especie}} | Raza: {{raza}} | Peso: {{peso}} kg
• Diagnóstico / Motivo de Admisión: {{diagnostico_motivo}}
• Veterinario Tratante: Dr.(a) {{nombre_veterinario}} | T.P. {{tarjeta_profesional}}

TÉRMINOS Y CONDICIONES:
1. PLAN TERAPÉUTICO Y MONITOREO: Autorizo la hospitalización de mi mascota para fluidoterapia intravenosa, fármacos inyectables, toma de muestras diagnósticas, curaciones y monitorización médica continua.

2. EVOLUCIÓN DINÁMICA: Entiendo que los pacientes pueden descompensarse súbitamente a pesar de los cuidados instaurados y que los costos pueden variar de acuerdo a la respuesta médica y requerimiento de insumos o exámenes complementarios.

3. DIRECTIVA ANTICIPADA DE REANIMACIÓN CARDIOPULMONAR (RCP):
En caso de que el paciente presente un Paro Cardiorrespiratorio, manifiesto mi voluntad conforme a lo registrado en este documento (Autoriza RCP / Orden de No Reanimar - DNR).

4. COMUNICACIÓN: Me comprometo a mantener mi línea telefónica {{telefono_tutor}} disponible para decisiones médicas de urgencia.""",
                "es_sistema": True,
                "activo": True,
                "version": 1,
            },
            {
                "codigo": "ALTA_VOLUNTARIA_V1",
                "tipo": "alta_voluntaria",
                "titulo": "Acta de Declinación Médica y Alta Voluntaria",
                "descripcion_corta": "Constancia de rechazo de tratamiento o retiro contra criterio médico profesional",
                "contenido_template": """ACTA DE DECLINACIÓN DE SERVICIOS MÉDICOS / ALTA CONTRA CONSEJO VETERINARIO

• Lugar y Fecha: {{nombre_clinica}}, a las {{fecha_hora}}
• Médico Veterinario: Dr.(a) {{nombre_veterinario}} (T.P. {{tarjeta_profesional}})
• Tutor Responsable: {{nombre_tutor}} | Documento: {{documento_tutor}} | Teléfono: {{telefono_tutor}}
• Paciente: {{nombre_paciente}} | Especie: {{especie}} | Raza: {{raza}} | Edad: {{edad}} | Peso: {{peso}} kg

CONSTANCIA DE DECLINACIÓN EXPRESA:
Por medio de la presente acta, hago constar que he decidido voluntariamente:
• Rechazar la realización de pruebas diagnósticas, hospitalización, cirugía o tratamiento médico recomendado: "{{diagnostico_motivo}}".
• O solicitar el retiro inmediato (Alta Voluntaria) de mi mascota del centro veterinario contra el consejo médico.

ASUNCIÓN TOTAL DE RIESGOS:
1. El Médico Veterinario me ha advertido con claridad los riesgos inminentes de interrumpir la atención médica, incluyendo el agravamiento severo, sufrimiento, secuelas irreversibles o la muerte del paciente {{nombre_paciente}}.

2. Asumo total y plena responsabilidad por las consecuencias médicas o fatales derivadas de mi decisión.

3. Exonero de manera absoluta a {{nombre_clinica}} y a su equipo profesional de cualquier reclamo legal o patrimonial por el desenlace del paciente a partir de la firma de este documento.""",
                "es_sistema": True,
                "activo": True,
                "version": 1,
            },
        ]
        creados = 0
        for p in plantillas_predeterminadas:
            existente = db.session.execute(
                select(PlantillaConsentimiento).where(PlantillaConsentimiento.codigo == p["codigo"])
            ).scalar_one_or_none()
            if not existente:
                nueva = PlantillaConsentimiento(**p)
                db.session.add(nueva)
                creados += 1
            elif not existente.activo:
                existente.activo = True
        if creados > 0 or db.session.dirty:
            db.session.commit()

    def __repr__(self):
        return f"<PlantillaConsentimiento {self.codigo} ({self.tipo})>"


class ConsentimientoEmitido(BaseModel):
    __tablename__ = "consentimientos_emitidos"

    id = db.Column(db.Integer, primary_key=True)
    token_publico = db.Column(
        db.String(64), unique=True, nullable=False, index=True, default=lambda: uuid.uuid4().hex
    )
    plantilla_id = db.Column(db.Integer, db.ForeignKey("plantillas_consentimientos.id", ondelete="SET NULL"))
    mascota_id = db.Column(db.Integer, db.ForeignKey("mascotas.id", ondelete="RESTRICT"), nullable=False, index=True)
    tutor_id = db.Column(db.Integer, db.ForeignKey("tutores.id", ondelete="RESTRICT"), nullable=False, index=True)
    veterinario_id = db.Column(db.Integer, db.ForeignKey("usuarios.id", ondelete="RESTRICT"), nullable=False)
    consulta_id = db.Column(db.Integer, db.ForeignKey("consultas_medicas.id", ondelete="SET NULL"))

    tipo = db.Column(db.String(40), nullable=False)
    titulo = db.Column(db.String(180), nullable=False)
    contenido_final = db.Column(db.Text, nullable=False)

    diagnostico_motivo = db.Column(db.String(255))
    procedimiento_propuesto = db.Column(db.String(255))
    clasificacion_asa = db.Column(db.String(10))
    autoriza_rcp = db.Column(db.Boolean)
    destino_cuerpo = db.Column(db.String(50))
    datos_adicionales = db.Column(db.JSON)

    estado = db.Column(db.String(25), nullable=False, default="pendiente_firma", index=True)
    creado_en = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)
    expira_en = db.Column(db.DateTime(timezone=True))

    plantilla = db.relationship("PlantillaConsentimiento", back_populates="consentimientos")
    mascota = db.relationship("Mascota", back_populates="consentimientos")
    tutor = db.relationship("Tutor", back_populates="consentimientos")
    veterinario = db.relationship("Usuario", foreign_keys=[veterinario_id])
    consulta = db.relationship("ConsultaMedica", foreign_keys=[consulta_id])
    firma = db.relationship(
        "FirmaConsentimiento", uselist=False, back_populates="consentimiento", cascade="all, delete-orphan"
    )

    @property
    def tipo_etiqueta(self) -> str:
        return TIPOS_CONSENTIMIENTO.get(self.tipo, self.tipo)

    @property
    def estado_etiqueta(self) -> str:
        return ESTADOS_CONSENTIMIENTO.get(self.estado, self.estado)

    @property
    def esta_firmado(self) -> bool:
        return self.estado == "firmado" and self.firma is not None

    def calcular_hash_integridad(self) -> str:
        """Genera hash SHA-256 inmutable de los datos del documento."""
        cadena = f"{self.id}|{self.token_publico}|{self.tutor_id}|{self.mascota_id}|{self.contenido_final}"
        return hashlib.sha256(cadena.encode("utf-8")).hexdigest()

    def url_firma_publica(self) -> str:
        return _generar_url_segura("consentimientos.vista_firma_publica", token=self.token_publico)

    def url_documento(self) -> str:
        return _generar_url_segura("consentimientos.documento_publico", id=self.id)

    def enlace_whatsapp(self) -> str:
        url_firma = self.url_firma_publica()
        mensaje = (
            f"Hola {self.tutor.nombre_completo}, desde *Sandía · Medicina y Spa Veterinario* "
            f"le compartimos el *{self.titulo}* para su paciente *{self.mascota.nombre}*.\n\n"
            f"Por favor ingrese al siguiente enlace para leer y firmar digitalmente desde su teléfono:\n"
            f"{url_firma}\n\nMuchas gracias."
        )
        return self.tutor.enlace_whatsapp(mensaje)

    def __repr__(self):
        return f"<ConsentimientoEmitido {self.id} {self.tipo} estado={self.estado}>"


class FirmaConsentimiento(BaseModel):
    __tablename__ = "firmas_consentimientos"

    id = db.Column(db.Integer, primary_key=True)
    consentimiento_id = db.Column(
        db.Integer, db.ForeignKey("consentimientos_emitidos.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    nombre_firmante = db.Column(db.String(150), nullable=False)
    documento_firmante = db.Column(db.String(30), nullable=False)
    parentesco_o_calidad = db.Column(db.String(50), nullable=False, default="Propietario / Tutor Legal")
    trazo_firma_png = db.Column(db.Text, nullable=False)
    ip_origen = db.Column(db.String(45))
    user_agent = db.Column(db.String(255))
    canal_firma = db.Column(db.String(30), nullable=False, default="presencial")
    firmado_en = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)
    hash_documento_sha256 = db.Column(db.String(64), nullable=False)

    consentimiento = db.relationship("ConsentimientoEmitido", back_populates="firma")

    def __repr__(self):
        return f"<FirmaConsentimiento {self.id} doc={self.documento_firmante} consent={self.consentimiento_id}>"


# ---------------------------------------------------------------------------
# Certificados Nacionales de Salud Animal / Viajes
# ---------------------------------------------------------------------------

FINALIDADES_CERTIFICADO = {
    "viaje_nacional": "Viaje Nacional (Aéreo / Terrestre)",
    "viaje_internacional": "Viaje Internacional / Exportación",
    "tramite_ica": "Trámite Sanitario ICA",
    "convivencia": "Convivencia / Escolar / Residencia",
    "otro": "Otro Trámite Médico Legal",
}

ESTADOS_CERTIFICADO = {
    "vigente": "Vigente",
    "vencido": "Vencido",
    "anulado": "Anulado",
}


class CertificadoSaludAnimal(BaseModel):
    __tablename__ = "certificados_salud"

    id = db.Column(db.Integer, primary_key=True)
    consecutivo = db.Column(db.String(30), unique=True, nullable=False, index=True)
    token_verificacion = db.Column(
        db.String(64), unique=True, nullable=False, index=True, default=lambda: uuid.uuid4().hex
    )

    mascota_id = db.Column(db.Integer, db.ForeignKey("mascotas.id", ondelete="RESTRICT"), nullable=False, index=True)
    tutor_id = db.Column(db.Integer, db.ForeignKey("tutores.id", ondelete="RESTRICT"), nullable=False, index=True)
    veterinario_id = db.Column(db.Integer, db.ForeignKey("usuarios.id", ondelete="RESTRICT"), nullable=False)
    consulta_id = db.Column(db.Integer, db.ForeignKey("consultas_medicas.id", ondelete="SET NULL"))

    finalidad = db.Column(db.String(50), nullable=False, default="viaje_nacional")
    ciudad_origen = db.Column(db.String(100), default="Bogotá D.C.")
    ciudad_destino = db.Column(db.String(100))
    pais_destino = db.Column(db.String(100), default="Colombia")

    peso_kg = db.Column(db.Numeric(6, 2), nullable=False)
    temperatura_c = db.Column(db.Numeric(4, 1))
    frecuencia_cardiaca = db.Column(db.Integer)
    frecuencia_respiratoria = db.Column(db.Integer)

    dictamen_texto = db.Column(db.Text, nullable=False)
    apto_para_viajar = db.Column(db.Boolean, default=True, nullable=False)
    observaciones = db.Column(db.Text)

    datos_vacunacion = db.Column(db.JSON, nullable=False)
    datos_desparasitacion = db.Column(db.JSON, nullable=False)

    estado = db.Column(db.String(20), default="vigente", nullable=False, index=True)
    dias_vigencia = db.Column(db.Integer, default=5, nullable=False)
    fecha_emision = db.Column(db.DateTime(timezone=True), default=obtener_hora_bogota, nullable=False)
    fecha_vencimiento = db.Column(db.Date, nullable=False)
    hash_integridad_sha256 = db.Column(db.String(64), nullable=False)

    mascota = db.relationship("Mascota", backref=db.backref("certificados_salud", order_by="desc(CertificadoSaludAnimal.fecha_emision)"))
    tutor = db.relationship("Tutor")
    veterinario = db.relationship("Usuario", foreign_keys=[veterinario_id])
    consulta = db.relationship("ConsultaMedica", foreign_keys=[consulta_id])

    @property
    def finalidad_etiqueta(self) -> str:
        return FINALIDADES_CERTIFICADO.get(self.finalidad, self.finalidad)

    @property
    def estado_efectivo(self) -> str:
        if self.estado == "anulado":
            return "anulado"
        if self.fecha_vencimiento < hoy_bogota():
            return "vencido"
        return "vigente"

    @property
    def esta_vigente(self) -> bool:
        return self.estado_efectivo == "vigente"

    def calcular_hash_integridad(self) -> str:
        cadena = f"{self.id}|{self.consecutivo}|{self.token_verificacion}|{self.mascota_id}|{self.tutor_id}|{self.fecha_vencimiento}"
        return hashlib.sha256(cadena.encode("utf-8")).hexdigest()

    def url_verificacion_publica(self) -> str:
        return _generar_url_segura("certificados.vista_verificacion_publica", token=self.token_verificacion)

    def url_pdf(self) -> str:
        return _generar_url_segura("certificados.certificado_pdf", id=self.id)

    def enlace_whatsapp(self) -> str:
        url_verif = self.url_verificacion_publica()
        url_doc_pdf = self.url_pdf()
        nombre_tutor = self.tutor.nombre_completo if self.tutor else "Estimado/a cliente"
        nombre_mascota = self.mascota.nombre if self.mascota else "su mascota"
        fecha_venc_str = self.fecha_vencimiento.strftime('%d/%m/%Y')
        destino_str = f" con destino a *{self.ciudad_destino}*" if self.ciudad_destino else ""

        mensaje = (
            f"🐾 *Sandía · Medicina & Spa Veterinario* 🍉\n"
            f"📋 *CERTIFICADO MÉDICO DE SALUD ANIMAL / VIAJE*\n\n"
            f"Hola *{nombre_tutor}*, le compartimos el Certificado Oficial No. *{self.consecutivo}* correspondiente a *{nombre_mascota}*{destino_str}.\n\n"
            f"• *Estado:* Apto para viaje (Vigente hasta el {fecha_venc_str})\n"
            f"• *Médico Emisor:* Dr.(a) {self.veterinario.nombre} (T.P. {self.veterinario.tarjeta_profesional or 'En trámite'})\n\n"
            f"📄 *Descargar Certificado en PDF Oficial:*\n{url_doc_pdf}\n\n"
            f"🔍 *Validación Oficial con Código QR para Aerolíneas/Autoridades:*\n{url_verif}\n\n"
            f"¡Buen viaje y muchas gracias por confiar en Sandía! 🐾✈️"
        )
        return self.tutor.enlace_whatsapp(mensaje)

    def __repr__(self):
        return f"<CertificadoSaludAnimal {self.consecutivo} mascota={self.mascota_id}>"


# ---------------------------------------------------------------------------
# Remisiones Clínicas Internas
# ---------------------------------------------------------------------------


class RemisionInterna(BaseModel):
    """Registro de remisión clínica interna dentro del expediente de la mascota.
    Diseñado para consulta rápida de antecedentes, preventivos, dieta y motivo de derivación."""

    __tablename__ = "remisiones_internas"
    __table_args__ = (
        db.Index("ix_remisiones_internas_mascota_fecha", "mascota_id", "fecha_remision"),
    )

    id = db.Column(db.Integer, primary_key=True)
    mascota_id = db.Column(db.Integer, db.ForeignKey("mascotas.id", ondelete="CASCADE"), nullable=False, index=True)
    tutor_id = db.Column(db.Integer, db.ForeignKey("tutores.id", ondelete="RESTRICT"), nullable=False, index=True)
    veterinario_id = db.Column(db.Integer, db.ForeignKey("usuarios.id", ondelete="RESTRICT"), nullable=False)
    creado_por_id = db.Column(db.Integer, db.ForeignKey("usuarios.id", ondelete="SET NULL"))

    fecha_remision = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)

    # 1. Destino y Contacto
    telefono_destino = db.Column(db.String(50))
    direccion_destino = db.Column(db.String(255))
    dieta_marca_tipo = db.Column(db.String(255))

    # 2. Antecedentes Clínicos
    antecedentes_cirugias = db.Column(db.Text)
    antecedentes_enfermedades = db.Column(db.Text)

    # 3. Estatus Preventivo
    desparasitacion_interna_producto = db.Column(db.String(120))
    desparasitacion_interna_fecha = db.Column(db.Date)
    desparasitacion_externa_producto = db.Column(db.String(120))
    desparasitacion_externa_fecha = db.Column(db.Date)
    vacunacion_al_dia = db.Column(db.Boolean, nullable=False, default=True)
    vacunacion_ultima_fecha = db.Column(db.Date)

    # 4. Datos de la Remisión
    especialidad_destino = db.Column(db.String(150), nullable=False)
    centro_medico_destino = db.Column(db.String(180))
    motivo_remision = db.Column(db.Text, nullable=False)
    observaciones_clinicas = db.Column(db.Text)

    # Metadatos
    fecha_registro = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)

    mascota = db.relationship("Mascota", backref=db.backref("remisiones", order_by="desc(RemisionInterna.fecha_remision)"))
    tutor = db.relationship("Tutor")
    veterinario = db.relationship("Usuario", foreign_keys=[veterinario_id])
    creado_por = db.relationship("Usuario", foreign_keys=[creado_por_id])

    @property
    def mensaje_whatsapp(self) -> str:
        nombre_tutor = self.tutor.nombre_completo if self.tutor else "Estimado/a tutor(a)"
        nombre_mascota = self.mascota.nombre if self.mascota else "su mascota"
        fecha_str = self.fecha_remision.strftime("%d/%m/%Y") if hasattr(self.fecha_remision, "strftime") else str(self.fecha_remision)
        clinica_nombre = ConfiguracionSistema.obtener("clinica_nombre", "Sandía · Medicina & Spa Veterinario")

        msg = f"🐾 *{clinica_nombre}* 🍉\n"
        msg += f"📋 *ORDEN DE REMISIÓN MÉDICA / DERIVACIÓN*\n\n"
        msg += f"Hola *{nombre_tutor}*, te compartimos los detalles de la orden de remisión clínica para *{nombre_mascota}* ({fecha_str}):\n\n"
        msg += f"🏥 *Especialidad / Servicio:* {self.especialidad_destino}\n"
        if self.centro_medico_destino:
            msg += f"👨‍⚕️ *Centro / Especialista:* {self.centro_medico_destino}\n"
        if self.telefono_destino:
            msg += f"📞 *Teléfono / Contacto:* {self.telefono_destino}\n"
        if self.direccion_destino:
            msg += f"📍 *Dirección:* {self.direccion_destino}\n"
        msg += f"\n📝 *Motivo de la Remisión:*\n{self.motivo_remision}\n"
        if self.observaciones_clinicas:
            msg += f"\n🔬 *Hallazgos / Observaciones:*\n{self.observaciones_clinicas}\n"
        if self.antecedentes_enfermedades:
            msg += f"\n⚠️ *Antecedentes / Alergias:* {self.antecedentes_enfermedades}\n"

        if self.veterinario:
            tp_str = f" (T.P. {self.veterinario.tarjeta_profesional})" if self.veterinario.tarjeta_profesional else ""
            msg += f"\n👨‍⚕️ *Remitido por:* Dr/a. {self.veterinario.nombre}{tp_str}\n"

        msg += f"\n¡Cualquier duda estamos para servirte! 🐾❤️\n"
        msg += f"_{clinica_nombre}_"
        return msg

    @property
    def enlace_whatsapp(self) -> str | None:
        if not self.tutor or not self.tutor.whatsapp_efectivo:
            return None
        return enlace_whatsapp(self.tutor.whatsapp_efectivo, self.mensaje_whatsapp)

    def to_dict(self) -> dict:
        """Serializa los datos de la remisión para consultas AJAX/modales."""
        return {
            "id": self.id,
            "fecha_remision": self.fecha_remision.strftime("%d/%m/%Y %I:%M %p") if self.fecha_remision else "",
            "fecha_corta": self.fecha_remision.strftime("%d/%m/%Y") if self.fecha_remision else "",
            "especialidad_destino": self.especialidad_destino or "",
            "centro_medico_destino": self.centro_medico_destino or "",
            "telefono_destino": self.telefono_destino or "",
            "direccion_destino": self.direccion_destino or "",
            "motivo_remision": self.motivo_remision or "",
            "observaciones_clinicas": self.observaciones_clinicas or "",
            "dieta_marca_tipo": self.dieta_marca_tipo or "",
            "antecedentes_cirugias": self.antecedentes_cirugias or "Ninguna registrada",
            "antecedentes_enfermedades": self.antecedentes_enfermedades or "Ninguna registrada",
            "desparasitacion_interna": f"{self.desparasitacion_interna_producto or 'N/A'} ({self.desparasitacion_interna_fecha.strftime('%d/%m/%Y') if self.desparasitacion_interna_fecha else 'Sin fecha'})" if (self.desparasitacion_interna_producto or self.desparasitacion_interna_fecha) else "Sin registro",
            "desparasitacion_externa": f"{self.desparasitacion_externa_producto or 'N/A'} ({self.desparasitacion_externa_fecha.strftime('%d/%m/%Y') if self.desparasitacion_externa_fecha else 'Sin fecha'})" if (self.desparasitacion_externa_producto or self.desparasitacion_externa_fecha) else "Sin registro",
            "vacunacion_al_dia": "Al día" if self.vacunacion_al_dia else "Incompleta / Pendiente",
            "vacunacion_ultima_fecha": self.vacunacion_ultima_fecha.strftime("%d/%m/%Y") if self.vacunacion_ultima_fecha else "No registrada",
            "veterinario_nombre": self.veterinario.nombre if self.veterinario else "Médico Veterinario",
            "veterinario_tp": (self.veterinario.tarjeta_profesional or "") if self.veterinario else "",
            "enlace_whatsapp": self.enlace_whatsapp or "",
        }

    def __repr__(self):
        return f"<RemisionInterna {self.id} mascota={self.mascota_id} especialidad={self.especialidad_destino!r}>"


class ServerPayment(db.Model):
    """Registro de pagos y mensualidades del servidor / licencia de software."""

    __tablename__ = "server_payments"

    id = db.Column(db.Integer, primary_key=True)
    anio = db.Column(db.Integer, nullable=False)
    mes = db.Column(db.Integer, nullable=False)
    estado = db.Column(db.String(20), nullable=False, default="pagado")  # 'pagado', 'pendiente'
    fecha_pago = db.Column(db.DateTime(timezone=True), nullable=False, default=obtener_hora_bogota)
    observacion = db.Column(db.String(255), nullable=True)

    __table_args__ = (
        db.UniqueConstraint("anio", "mes", name="uq_server_payments_anio_mes"),
    )

    def __repr__(self):
        return f"<ServerPayment {self.id} {self.mes}/{self.anio} estado={self.estado!r}>"




