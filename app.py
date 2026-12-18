
from flask import Flask, render_template, request, redirect, url_for, session
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash
from datetime import datetime
from pathlib import Path
import random
import string
import sqlite3
import os


# ==========================================================
# CONFIGURACIÓN DE LA APLICACIÓN
# ==========================================================

app = Flask(__name__)
APP_ENV = os.environ.get("APP_ENV", "sandbox").strip().lower()
if APP_ENV not in {"sandbox", "production"}:
    raise RuntimeError("APP_ENV debe ser sandbox o production")
ES_PRODUCCION = APP_ENV == "production"

def variable_obligatoria(nombre):
    valor = os.environ.get(nombre)
    if not valor:
        raise RuntimeError(f"Falta configurar la variable de entorno {nombre}")
    return valor


app.secret_key = variable_obligatoria("SECRET_KEY")
if ES_PRODUCCION and len(app.secret_key) < 32:
    raise RuntimeError("SECRET_KEY de producción debe tener al menos 32 caracteres aleatorios")


# ==========================================================
# CONFIGURACIÓN DE BASE DE DATOS
# ==========================================================

# En Render:
#   DATABASE_URL debe contener la conexión PostgreSQL.
#
# En local:
#   Si DATABASE_URL no existe, se utilizará:
#   instance/fiados.db
#
# Esto permite trabajar localmente con SQLite y en Render
# con PostgreSQL sin cambiar el código.

instance_path = Path(app.instance_path)

instance_path.mkdir(
    parents=True,
    exist_ok=True
)

# Ubicación de la base de datos
if Path("/var/data").is_dir():
    sqlite_path = Path("/var/data/fiados.db")
else:
    sqlite_path = instance_path / "fiados.db"

DATABASE_URL = os.environ.get(
    "DATABASE_URL",
    "sqlite:///" + sqlite_path.as_posix()
)


# ----------------------------------------------------------
# Compatibilidad con URLs antiguas de Render
# ----------------------------------------------------------

if DATABASE_URL.startswith("postgres://"):

    DATABASE_URL = DATABASE_URL.replace(
        "postgres://",
        "postgresql://",
        1
    )


if ES_PRODUCCION and not DATABASE_URL.startswith(("postgresql://", "postgresql+psycopg://", "postgresql+psycopg2://")):
    raise RuntimeError("Producción requiere PostgreSQL persistente, no SQLite")
app.config["SQLALCHEMY_DATABASE_URI"] = DATABASE_URL

app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
if ES_PRODUCCION or os.environ.get("WOMPI_RETURN_URL", "").startswith("https://"):
    app.config["SESSION_COOKIE_SECURE"] = True


db = SQLAlchemy(app)

from sqlalchemy import event
from sqlalchemy.engine import Engine

@event.listens_for(Engine, "connect")
def activar_integridad_sqlite(conexion, _registro):
    if isinstance(conexion, sqlite3.Connection):
        cursor = conexion.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


# ==========================================================
# CONFIGURACIÓN DEL ADMINISTRADOR
# ==========================================================

ADMIN_USUARIO = variable_obligatoria("ADMIN_USUARIO")

ADMIN_PASSWORD = variable_obligatoria("ADMIN_PASSWORD")
if ES_PRODUCCION and len(ADMIN_PASSWORD) < 12:
    raise RuntimeError("ADMIN_PASSWORD de producción debe tener al menos 12 caracteres")


# ==========================================================
# MODELO: USUARIO / CLIENTE
# ==========================================================

class Usuario(db.Model):

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    nombre = db.Column(
        db.String(100),
        nullable=False
    )

    telefono = db.Column(
        db.String(20),
        unique=True,
        nullable=False
    )

    password = db.Column(
        db.String(200),
        nullable=False,
        default=""
    )

    codigo = db.Column(
        db.String(20),
        unique=True,
        nullable=False
    )

    consumos = db.relationship(
        "Consumo",
        backref="usuario",
        lazy=True,
        cascade="all, delete-orphan"
    )


# ==========================================================
# MODELO: PRODUCTO
# ==========================================================

class Producto(db.Model):

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    nombre = db.Column(
        db.String(100),
        nullable=False
    )

    precio = db.Column(
        db.Integer,
        nullable=False
    )


# ==========================================================
# MODELO: CONSUMO
# ==========================================================

class Consumo(db.Model):

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    usuario_id = db.Column(
        db.Integer,
        db.ForeignKey("usuario.id"),
        nullable=False
    )

    total = db.Column(
        db.Integer,
        nullable=False
    )

    fecha = db.Column(
        db.DateTime,
        default=datetime.now,
        nullable=False
    )

    detalles = db.relationship(
        "DetalleConsumo",
        backref="consumo",
        lazy=True,
        cascade="all, delete-orphan"
    )


# ==========================================================
# MODELO: DETALLE DEL CONSUMO
# ==========================================================

class DetalleConsumo(db.Model):

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    consumo_id = db.Column(
        db.Integer,
        db.ForeignKey("consumo.id"),
        nullable=False
    )

    producto_id = db.Column(
        db.Integer,
        db.ForeignKey("producto.id"),
        nullable=False
    )

    cantidad = db.Column(
        db.Integer,
        nullable=False
    )

    subtotal = db.Column(
        db.Integer,
        nullable=False
    )

    producto = db.relationship(
        "Producto",
        backref="detalles"
    )


# ==========================================================
# PAGOS WOMPI — EXCLUSIVAMENTE SANDBOX
# ==========================================================
import hashlib
import hmac
import json
import re
import secrets
from datetime import timezone, timedelta
from urllib.parse import urlencode, quote, urlparse
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

WOMPI_AMBIENTE = "prod" if ES_PRODUCCION else "test"
WOMPI_API = "https://production.wompi.co/v1" if ES_PRODUCCION else "https://sandbox.wompi.co/v1"
WOMPI_CHECKOUT = "https://checkout.wompi.co/p/"

class Pago(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    usuario_id = db.Column(db.Integer, db.ForeignKey("usuario.id", ondelete="RESTRICT"), nullable=False, index=True)
    referencia = db.Column(db.String(100), unique=True, nullable=False)
    transaccion_id = db.Column(db.String(120), unique=True, nullable=True)
    # Una sola orden abierta por cliente. NULL permite conservar órdenes finalizadas.
    orden_activa = db.Column(db.Integer, unique=True, nullable=True)
    monto = db.Column(db.Integer, nullable=False)
    estado = db.Column(db.String(24), nullable=False, default="CREADO")
    ambiente = db.Column(db.String(8), nullable=False, default=WOMPI_AMBIENTE)
    metodo = db.Column(db.String(32), nullable=True)
    fecha = db.Column(db.DateTime, nullable=False)
    expiracion = db.Column(db.DateTime, nullable=False)
    actualizado = db.Column(db.DateTime, nullable=False)
    respaldo_pendiente = db.Column(db.Boolean, nullable=False, default=False)
    usuario = db.relationship("Usuario", backref=db.backref("pagos", lazy=True))
    __table_args__ = (db.CheckConstraint("monto > 0", name="ck_pago_monto_positivo"),)


class EntornoBD(db.Model):
    """Identificador persistente: evita conectar el ambiente equivocado."""
    id = db.Column(db.Integer, primary_key=True)
    ambiente = db.Column(db.String(8), nullable=False)


class PagoIntento(db.Model):
    """Intentos adicionales verificados de una misma referencia.
    Se conserva Pago como orden y primer intento para compatibilidad.
    Un segundo cobro realmente aprobado genera saldo a favor, no se oculta.
    """
    id = db.Column(db.Integer, primary_key=True)
    pago_id = db.Column(db.Integer, db.ForeignKey("pago.id", ondelete="RESTRICT"), nullable=False, index=True)
    transaccion_id = db.Column(db.String(120), nullable=False, unique=True)
    estado = db.Column(db.String(24), nullable=False)
    metodo = db.Column(db.String(32))
    fecha = db.Column(db.DateTime, nullable=False)
    actualizado = db.Column(db.DateTime, nullable=False)
    respaldo_pendiente = db.Column(db.Boolean, nullable=False, default=True)
    orden = db.relationship("Pago", backref="intentos")

    @property
    def monto(self):
        return self.orden.monto

    @property
    def referencia(self):
        return self.orden.referencia

    @property
    def ambiente(self):
        return self.orden.ambiente


def validar_entorno_bd():
    marca = db.session.get(EntornoBD, 1)
    if marca and marca.ambiente != WOMPI_AMBIENTE:
        raise RuntimeError("Base de datos de otro ambiente. Usa un PostgreSQL separado.")
    if Pago.query.filter(Pago.ambiente != WOMPI_AMBIENTE).first():
        raise RuntimeError("Base de datos contiene pagos de otro ambiente.")
    if marca is None:
        if ES_PRODUCCION and (Usuario.query.first() or Consumo.query.first() or Pago.query.first()):
            raise RuntimeError("Producción requiere una BD nueva o una migración verificada.")
        db.session.add(EntornoBD(id=1, ambiente=WOMPI_AMBIENTE))
        db.session.commit()


def ahora_utc():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def wompi_config():
    public = os.environ.get("WOMPI_PUBLIC_KEY", "").strip()
    private = os.environ.get("WOMPI_PRIVATE_KEY", "").strip()
    events = os.environ.get("WOMPI_EVENTS_SECRET", "").strip()
    integrity = os.environ.get("WOMPI_INTEGRITY_SECRET", "").strip()
    if ES_PRODUCCION:
        if os.environ.get("WOMPI_PRODUCTION_ENABLED") != "1" or os.environ.get("WOMPI_SANDBOX_ENABLED") == "1":
            return None
        retorno = urlparse(os.environ.get("WOMPI_RETURN_URL", "").strip())
        if retorno.scheme != "https" or not retorno.hostname or retorno.path != "/pagos/retorno" or retorno.query or retorno.fragment or retorno.username or retorno.password:
            return None
        backup = os.environ.get("BACKUP_URL", "").strip()
        if not backup.startswith("https://script.google.com/macros/s/") or not backup.endswith("/exec") or len(os.environ.get("BACKUP_TOKEN", "").strip()) < 32:
            return None
    elif os.environ.get("WOMPI_SANDBOX_ENABLED") != "1":
        return None
    entorno = WOMPI_AMBIENTE
    prefijos = (f"pub_{entorno}_", f"prv_{entorno}_", f"{entorno}_events_", f"{entorno}_integrity_")
    if not all(valor.startswith(prefijo) and len(valor) > len(prefijo)
               for valor, prefijo in zip((public, private, events, integrity), prefijos)):
        return None
    return {"public": public, "private": private, "events": events, "integrity": integrity}


def nuevos_pagos_habilitados():
    return wompi_config() is not None and os.environ.get("WOMPI_NEW_PAYMENTS_ENABLED", "0" if ES_PRODUCCION else "1") == "1"


def pagos_del_cliente(usuario_id):
    principales = Pago.query.filter_by(usuario_id=usuario_id, ambiente=WOMPI_AMBIENTE).all()
    adicionales = PagoIntento.query.join(Pago).filter(Pago.usuario_id == usuario_id, Pago.ambiente == WOMPI_AMBIENTE).all()
    return sorted(principales + adicionales, key=lambda p: (p.fecha, p.id), reverse=True)


def calcular_cuenta(usuario_id, consumos=None, pagos=None):
    if consumos is None:
        consumos = Consumo.query.filter_by(usuario_id=usuario_id).all()
    if pagos is None:
        pagos = pagos_del_cliente(usuario_id)
    total_consumos = sum(c.total for c in consumos)
    total_pagos = sum(p.monto for p in pagos if p.estado == "APPROVED")
    saldo_neto = total_consumos - total_pagos
    return {
        "total_consumos": total_consumos,
        "total_pagos": total_pagos,
        "deuda_total": max(0, saldo_neto),
        "credito": max(0, -saldo_neto),
    }


def referencia_pago():
    return f"LADYS-{WOMPI_AMBIENTE.upper()}-" + secrets.token_hex(16).upper()


def fecha_expiracion_wompi(pago):
    return pago.expiracion.replace(tzinfo=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def firma_pago(pago, secreto):
    valores = f"{pago.referencia}{pago.monto * 100}COP{fecha_expiracion_wompi(pago)}{secreto}"
    return hashlib.sha256(valores.encode("utf-8")).hexdigest()


def checkout_url(pago, config):
    parametros = {
        "public-key": config["public"],
        "currency": "COP",
        "amount-in-cents": pago.monto * 100,
        "reference": pago.referencia,
        "signature:integrity": firma_pago(
            pago, config["integrity"]
        ),
        "expiration-time": fecha_expiracion_wompi(pago),
    }

    retorno = os.environ.get("WOMPI_RETURN_URL", "").strip()

    if retorno:
        if not retorno.startswith("https://"):
            raise ValueError("URL de retorno inválida")

        parametros["redirect-url"] = retorno

    return WOMPI_CHECKOUT + "?" + urlencode(parametros)

def verificar_firma_evento(evento, secreto):
    # Wompi define las propiedades firmadas para cada evento; no se asume
    # que la referencia, moneda y otros campos estén incluidos en la firma.
    try:
        sig = evento["signature"]
        propiedades = sig["properties"]
        timestamp = evento["timestamp"]
        if (not isinstance(propiedades, list) or not propiedades or len(propiedades) > 60
                or "transaction.id" not in propiedades or type(timestamp) is not int):
            return False
        checksum = sig["checksum"]
        if not isinstance(checksum, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", checksum):
            return False
        partes = []
        for ruta in propiedades:
            if not isinstance(ruta, str) or len(ruta) > 200:
                return False
            valor = evento["data"]
            for segmento in ruta.split("."):
                valor = valor[segmento]
            if isinstance(valor, bool):
                partes.append("true" if valor else "false")
            elif isinstance(valor, (str, int, float)):
                partes.append(str(valor))
            # Una propiedad inesperada no se acepta silenciosamente.
            else:
                return False
        partes.extend((str(timestamp), secreto))
        esperado = hashlib.sha256("".join(partes).encode("utf-8")).hexdigest()
        return hmac.compare_digest(esperado, checksum.lower())
    except (KeyError, TypeError, ValueError, IndexError):
        return False


def consultar_wompi(transaccion_id, config):
    # Identificador no confiable: sólo se usa para realizar una consulta al
    # API fijo del ambiente seleccionado. La llave privada nunca sale de este servidor.
    if not isinstance(transaccion_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", transaccion_id):
        raise ValueError("Identificador inválido")
    solicitud = Request(
        WOMPI_API + "/transactions/" + quote(transaccion_id, safe=""),
        headers={"Authorization": "Bearer " + config["private"], "Accept": "application/json"},
        method="GET",
    )
    class NoRedireccion(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    # Nunca reenvía la credencial privada a una URL de redirección.
    with build_opener(NoRedireccion()).open(solicitud, timeout=10) as respuesta:
        cuerpo = json.loads(respuesta.read(512 * 1024).decode("utf-8"))
    datos = cuerpo.get("data")
    if not isinstance(datos, dict) or datos.get("id") != transaccion_id:
        raise ValueError("Respuesta inválida del API de Wompi")
    return datos


def respaldo_estado_pago(pago_id, modelo=Pago):
    pago = db.session.get(modelo, pago_id)
    if not pago or not pago.respaldo_pendiente:
        return True
    estado_guardado = pago.estado
    db.session.rollback()
    if not guardar_respaldo_drive("estado_pago_wompi_" + estado_guardado.lower()):
        return False
    modelo.query.filter_by(id=pago_id, estado=estado_guardado, respaldo_pendiente=True).update(
        {modelo.respaldo_pendiente: False}, synchronize_session=False
    )
    db.session.commit()
    return True


def conciliar_transaccion(datos, usuario_id=None):
    """Sólo datos autenticados del API; una entrada por transacción real."""
    ref = datos.get("reference")
    txid = datos.get("id")
    estado = datos.get("status")
    centavos = datos.get("amount_in_cents")
    moneda = datos.get("currency")
    metodo = datos.get("payment_method_type")
    if (not isinstance(ref, str) or not isinstance(txid, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,120}", txid)
            or type(centavos) is not int or moneda != "COP"
            or estado not in {"PENDING", "APPROVED", "DECLINED", "ERROR", "VOIDED"}):
        return None, "INVALIDA"
    orden = Pago.query.filter_by(referencia=ref, ambiente=WOMPI_AMBIENTE).first()
    if not orden or (usuario_id is not None and orden.usuario_id != usuario_id):
        return None, "AJENA"
    # Bloqueo del cliente primero; iniciar_pago usa el mismo orden de bloqueo.
    Usuario.query.filter_by(id=orden.usuario_id).with_for_update().one()
    orden = Pago.query.filter_by(id=orden.id).populate_existing().with_for_update().one()
    if centavos != orden.monto * 100 or centavos <= 0:
        return None, "INVALIDA"

    principal = Pago.query.filter_by(transaccion_id=txid).first()
    intento = PagoIntento.query.filter_by(transaccion_id=txid).first()
    if ((principal and principal.id != orden.id) or
            (intento and intento.pago_id != orden.id) or (principal and intento)):
        return None, "CONFLICTO"

    if principal or not orden.transaccion_id:
        pago = orden
        modelo = Pago
    elif intento:
        pago = intento
        modelo = PagoIntento
    else:
        # Wompi puede crear otra transacción al reintentar el mismo checkout.
        # Se registra incluso cuando el primer intento fue rechazado o aprobado.
        pago = PagoIntento(pago_id=orden.id, transaccion_id=txid, estado="CREADO",
                           fecha=ahora_utc(), actualizado=ahora_utc())
        db.session.add(pago)
        modelo = PagoIntento

    permitidos = {
        "CREADO": {"PENDING", "APPROVED", "DECLINED", "ERROR", "VOIDED"},
        "EXPIRADO": {"PENDING", "APPROVED", "DECLINED", "ERROR", "VOIDED"},
        "PENDING": {"APPROVED", "DECLINED", "ERROR", "VOIDED"},
        "DECLINED": {"APPROVED", "VOIDED"},
        "ERROR": {"APPROVED", "VOIDED"},
        "APPROVED": {"VOIDED"},
        "VOIDED": set(),
    }
    if estado != pago.estado and estado in permitidos.get(pago.estado, set()):
        pago.transaccion_id = txid
        pago.estado = estado
        pago.metodo = str(metodo or "")[:32]
        pago.actualizado = ahora_utc()
        pago.respaldo_pendiente = True
        if modelo is Pago and estado != "PENDING":
            pago.orden_activa = None
        if modelo is PagoIntento and estado == "APPROVED":
            app.logger.warning("Wompi: aprobado un intento adicional; revisar historial y saldo a favor.")
    try:
        db.session.flush()
        id_pago = pago.id
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return None, "CONFLICTO"
    try:
        respaldo_estado_pago(id_pago, modelo)
    except Exception as error:
        db.session.rollback()
        app.logger.warning("Respaldo de pago pendiente: %s", type(error).__name__)
    return db.session.get(modelo, id_pago), "OK"


@app.after_request
def cabeceras_privacidad(respuesta):
    if request.endpoint != "static":
        respuesta.headers["Cache-Control"] = "no-store"
        respuesta.headers["Referrer-Policy"] = "no-referrer"
        respuesta.headers["X-Content-Type-Options"] = "nosniff"
        respuesta.headers["X-Frame-Options"] = "DENY"
    return respuesta


def csrf_token():
    if not session.get("_csrf"):
        session["_csrf"] = secrets.token_urlsafe(32)
    return session["_csrf"]


@app.context_processor
def funciones_plantillas():
    return {"csrf_token": csrf_token, "es_produccion": ES_PRODUCCION}


@app.before_request
def validar_csrf():
    # El webhook usa un secreto propio y comprobación por API, no una sesión.
    if request.method == "POST" and request.endpoint != "wompi_eventos":
        recibido = request.form.get("_csrf", "")
        esperado = session.get("_csrf", "")
        if not esperado or not hmac.compare_digest(recibido.encode("utf-8"), esperado.encode("utf-8")):
            return "La sesión o el formulario expiró. Regresa a la página y actualízala.", 400


@app.route("/pagos/iniciar", methods=["POST"])
def iniciar_pago():
    usuario = usuario_actual()
    if not usuario:
        return redirect(url_for("login"))
    config = wompi_config()
    if not config or not nuevos_pagos_habilitados():
        return render_template("pago_resultado.html", mensaje="Pagos en línea aún no configurados. Contacta a la administradora.", pago=None), 503

    Usuario.query.filter_by(id=usuario.id).with_for_update().one()
    pendientes = Pago.query.filter_by(usuario_id=usuario.id, ambiente=WOMPI_AMBIENTE, estado="PENDING").first()
    pendientes = pendientes or PagoIntento.query.join(Pago).filter(
        Pago.usuario_id == usuario.id, Pago.ambiente == WOMPI_AMBIENTE, PagoIntento.estado == "PENDING"
    ).first()
    if pendientes:
        return render_template("pago_resultado.html", mensaje="Existe un pago en proceso. Consulta su estado antes de pagar otra vez.", pago=pendientes)

    # Conserva una orden activa por cliente. Si ya se inició una transacción,
    # no se crea otra hasta conocer su resultado final.
    if calcular_cuenta(usuario.id)["deuda_total"] <= 0:
        return render_template("pago_resultado.html", mensaje="No tienes saldo pendiente.", pago=None)
    activa = Pago.query.filter_by(orden_activa=usuario.id, ambiente=WOMPI_AMBIENTE).first()
    if activa:
        if activa.estado == "PENDING" or activa.transaccion_id:
            return render_template("pago_resultado.html", mensaje="Existe un pago en proceso. Consulta su estado antes de pagar otra vez.", pago=activa)
        if activa.expiracion > ahora_utc():
            try:
                return redirect(checkout_url(activa, config))
            except ValueError:
                return render_template("pago_resultado.html", mensaje="URL de retorno no configurada correctamente.", pago=activa), 503
        # La orden vencida no se puede usar para iniciar un nuevo pago.
        # Se conserva: una confirmación tardía se contabiliza una sola vez.
        Pago.query.filter_by(id=activa.id, estado="CREADO", transaccion_id=None).update(
            {Pago.estado: "EXPIRADO", Pago.orden_activa: None, Pago.actualizado: ahora_utc()},
            synchronize_session=False,
        )
        db.session.flush()

    cuenta = calcular_cuenta(usuario.id)
    monto = cuenta["deuda_total"]
    if monto <= 0:
        return render_template("pago_resultado.html", mensaje="No tienes saldo pendiente.", pago=None)
    fecha = ahora_utc()
    orden = Pago(usuario_id=usuario.id, referencia=referencia_pago(), orden_activa=usuario.id,
                 monto=monto, estado="CREADO", ambiente=WOMPI_AMBIENTE, fecha=fecha,
                 actualizado=fecha, expiracion=fecha + timedelta(minutes=15))
    try:
        db.session.add(orden)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return render_template("pago_resultado.html", mensaje="Ya hay una orden de pago en proceso. Vuelve al panel.", pago=None), 409
    try:
        destino = checkout_url(orden, config)
    except ValueError:
        return render_template("pago_resultado.html", mensaje="No se pudo preparar el pago. Contacta a la administradora.", pago=orden), 503
    return redirect(destino)


@app.route("/pagos/retorno")
def retorno_pago():
    usuario = usuario_actual()
    if not usuario:
        return redirect(url_for("login"))
    return consultar_pago_cliente(usuario.id, request.args.get("id", "").strip())


@app.route("/pagos/consultar", methods=["POST"])
def consultar_pago():
    usuario = usuario_actual()
    if not usuario:
        return redirect(url_for("login"))
    return consultar_pago_cliente(usuario.id, request.form.get("transaccion_id", "").strip())


def consultar_pago_cliente(usuario_id, txid):
    config = wompi_config()
    if not config or not txid:
        return render_template("pago_resultado.html", mensaje="No hay ID de transacción para consultar. El pago se confirmará por el servicio de Wompi.", pago=None)
    try:
        datos = consultar_wompi(txid, config)
        # El ID del navegador no demuestra un pago: la consulta autenticada sí.
        pago, resultado = conciliar_transaccion(datos, usuario_id=usuario_id)
    except Exception as error:
        db.session.rollback()
        app.logger.warning(
            "Wompi: HTTP=%s servidor=%s contenido=%s request_id=%s",
            getattr(error, "code", "N/A"),
            (getattr(error, "headers", None) or {}).get("Server", "-"),
            (getattr(error, "headers", None) or {}).get("Content-Type", "-"),
            (getattr(error, "headers", None) or {}).get("X-Amz-Cf-Id", "-")
        )
        return render_template("pago_resultado.html", mensaje="No se pudo verificar el pago todavía. No pagues otra vez hasta consultar su estado.", pago=None)
    if resultado != "OK":
        return render_template("pago_resultado.html", mensaje="No encontramos un pago válido para tu cuenta con ese identificador.", pago=None), 400
    mensajes = {
        "APPROVED": "Pago confirmado. El saldo ya está actualizado." if ES_PRODUCCION else "Pago de prueba confirmado. El saldo ya está actualizado.",
        "PENDING": "Pago en proceso. Espera la confirmación y no pagues otra vez.",
        "DECLINED": "Pago rechazado. No se descontó ningún saldo.",
        "ERROR": "Pago no completado. No se descontó ningún saldo.",
        "VOIDED": "Pago anulado. El saldo refleja la anulación.",
    }
    return render_template("pago_resultado.html", mensaje=mensajes.get(pago.estado, "Consulta el estado del pago."), pago=pago)


@app.route("/pagos/wompi/eventos", methods=["POST"])
@app.route("/pagos/wompi/eventos-produccion", methods=["POST"])
def wompi_eventos():
    if (request.path.endswith("/eventos-produccion")) != ES_PRODUCCION:
        return {"ok": False}, 400
    config = wompi_config()
    if not config:
        return {"ok": False}, 503
    if request.content_length is not None and request.content_length > 256 * 1024:
        return {"ok": False}, 413
    evento = request.get_json(silent=True)
    if not isinstance(evento, dict) or evento.get("environment") != WOMPI_AMBIENTE:
        return {"ok": False}, 400
    if evento.get("event") != "transaction.updated":
        return {"ok": True}, 200
    if not verificar_firma_evento(evento, config["events"]):
        return {"ok": False}, 401
    try:
        txid = evento["data"]["transaction"]["id"]
        datos = consultar_wompi(txid, config)
        pago, resultado = conciliar_transaccion(datos)
        if resultado == "AJENA":
            # Otras ventas del comercio no pertenecen a esta aplicación.
            return {"ok": True}, 200
        if resultado != "OK":
            app.logger.warning("Evento Wompi no conciliado: %s", resultado)
            return {"ok": False}, 409
        # Si Drive falló, el registro aprobado quedó seguro en la BD;
        # el reintento del evento puede volver a ejecutar sólo el respaldo.
        return ({"ok": False, "respaldo": "pendiente"}, 503) if pago.respaldo_pendiente else ({"ok": True}, 200)
    except Exception as error:
        db.session.rollback()
        app.logger.warning("Evento Wompi pendiente: %s", type(error).__name__)
        return {"ok": False}, 503


# ==========================================================
# RESPALDO AUTOMÁTICO DE FIADOS EN GOOGLE DRIVE
# ==========================================================

def guardar_respaldo_drive(evento):
    """Envía una copia de los saldos, clientes, productos y consumos.
    No incluye contraseñas, hashes ni códigos de acceso.
    Un error en Drive no deshace una operación ya guardada en la BD.
    """
    import json
    from datetime import timezone
    from urllib.request import Request, urlopen

    url = os.environ.get("BACKUP_URL", "").strip()
    token = os.environ.get("BACKUP_TOKEN", "").strip()

    if not url or not token:
        app.logger.warning("Respaldo Drive no configurado (%s).", evento)
        return False

    if not url.startswith("https://script.google.com/macros/s/") or not url.endswith("/exec"):
        app.logger.warning("BACKUP_URL no es una URL de Apps Script válida.")
        return False

    try:
        clientes = []
        for usuario in Usuario.query.order_by(Usuario.id).all():
            consumos = []
            for consumo_item in sorted(usuario.consumos, key=lambda c: c.id):
                detalles = [
                    {
                        "id": d.id,
                        "producto_id": d.producto_id,
                        "cantidad": d.cantidad,
                        "subtotal": d.subtotal
                    }
                    for d in sorted(consumo_item.detalles, key=lambda d: d.id)
                ]
                consumos.append({
                    "id": consumo_item.id,
                    "fecha": consumo_item.fecha.isoformat() if consumo_item.fecha else None,
                    "total": consumo_item.total,
                    "detalles": detalles
                })

            pagos = pagos_del_cliente(usuario.id)
            cuenta = calcular_cuenta(usuario.id, usuario.consumos, pagos)
            clientes.append({
                "id": usuario.id,
                "nombre": usuario.nombre,
                "telefono": usuario.telefono,
                "saldo": cuenta["deuda_total"],
                "credito": cuenta["credito"],
                "total_consumos": cuenta["total_consumos"],
                "total_pagos": cuenta["total_pagos"],
                "consumos": consumos,
                "pagos": [
                    {
                        "id": pago.id,
                        "tipo_registro": "intento_adicional" if isinstance(pago, PagoIntento) else "orden",
                        "referencia": pago.referencia,
                        "transaccion_id": pago.transaccion_id,
                        "monto": pago.monto,
                        "estado": pago.estado,
                        "ambiente": pago.ambiente,
                        "metodo": pago.metodo,
                        "fecha_utc": pago.fecha.isoformat() + "Z",
                        "actualizado_utc": pago.actualizado.isoformat() + "Z"
                    }
                    for pago in pagos
                ]
            })

        productos = [
            {"id": p.id, "nombre": p.nombre, "precio": p.precio}
            for p in Producto.query.order_by(Producto.id).all()
        ]

        respaldo = {
            "version": 3,
            "tipo": "respaldo_fiados_produccion" if ES_PRODUCCION else "respaldo_fiados_sandbox",
            "ambiente_pagos": WOMPI_AMBIENTE,
            "evento": evento,
            "fecha_utc": datetime.now(timezone.utc).isoformat(),
            "cantidad_clientes": len(clientes),
            "saldo_total": sum(c["saldo"] for c in clientes),
            "total_pagos": sum(c["total_pagos"] for c in clientes),
            "total_creditos": sum(c["credito"] for c in clientes),
            "clientes": clientes,
            "productos": productos
        }

        contenido = json.dumps(
            {"token": token, "respaldo": respaldo},
            ensure_ascii=False
        ).encode("utf-8")

        solicitud = Request(
            url,
            data=contenido,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST"
        )

        with urlopen(solicitud, timeout=10) as respuesta:
            resultado = json.loads(respuesta.read().decode("utf-8"))

        if resultado.get("ok") is not True:
            app.logger.warning("Drive rechazó el respaldo (%s).", evento)
            return False

        app.logger.info("Respaldo Drive guardado (%s).", evento)
        return True

    except Exception as error:
        app.logger.warning(
            "Respaldo Drive falló (%s): %s",
            evento, type(error).__name__
        )
        return False


# ==========================================================
# GENERAR CÓDIGO ÚNICO DEL CLIENTE
# ==========================================================

def generar_codigo():

    while True:

        codigo = "EMP-" + "".join(
            secrets.choice(string.ascii_uppercase + string.digits)
            for _ in range(12)
        )

        existe = Usuario.query.filter_by(
            codigo=codigo
        ).first()

        if not existe:
            return codigo


# ==========================================================
# OBTENER USUARIO ACTUAL
# ==========================================================

def usuario_actual():

    if "usuario_id" not in session:

        return None

    usuario = db.session.get(
        Usuario,
        session["usuario_id"]
    )

    if not usuario:

        session.clear()

        return None

    return usuario


# ==========================================================
# VERIFICAR ADMIN
# ==========================================================

def admin_requerido():

    return session.get("admin") is True


# ==========================================================
# REPARAR BASE DE DATOS SQLITE
# ==========================================================

def reparar_base_datos():

    # ------------------------------------------------------
    # IMPORTANTE:
    #
    # Esta función solamente trabaja con SQLite.
    #
    # Si Render está usando PostgreSQL, no intenta abrir
    # /var/data/fiados.db ni ningún archivo SQLite.
    # ------------------------------------------------------

    if not DATABASE_URL.startswith("sqlite"):

        return

    # ------------------------------------------------------
    # Ruta de la base de datos local
    # ------------------------------------------------------
    
    from sqlalchemy.engine import make_url
    archivo = make_url(DATABASE_URL).database
    if not archivo or archivo == ":memory:":
        return
    db_path = Path(archivo)
    if not db_path.is_absolute():
        db_path = instance_path / db_path

    if not db_path.exists():

        return

    # ------------------------------------------------------
    # Conectar con SQLite
    # ------------------------------------------------------

    conexion = sqlite3.connect(
        db_path
    )

    cursor = conexion.cursor()

    # ------------------------------------------------------
    # Verificar que exista la tabla consumo
    # ------------------------------------------------------

    cursor.execute(
        """
        SELECT name
        FROM sqlite_master
        WHERE type='table'
        AND name='consumo'
        """
    )

    tabla_consumo = cursor.fetchone()

    if not tabla_consumo:

        conexion.close()

        return

    # ------------------------------------------------------
    # Revisar columnas de la tabla consumo
    # ------------------------------------------------------

    cursor.execute(
        "PRAGMA table_info(consumo)"
    )

    columnas = [
        fila[1]
        for fila in cursor.fetchall()
    ]

    # ------------------------------------------------------
    # Crear columna fecha si no existe
    # ------------------------------------------------------

    if "fecha" not in columnas:

        cursor.execute(
            """
            ALTER TABLE consumo
            ADD COLUMN fecha DATETIME
            """
        )

    # ------------------------------------------------------
    # Reparar fechas NULL
    # ------------------------------------------------------

    fecha_actual = datetime.now().strftime(
        "%Y-%m-%d %H:%M:%S"
    )

    cursor.execute(
        """
        UPDATE consumo
        SET fecha = ?
        WHERE fecha IS NULL
        """,
        (fecha_actual,)
    )

    conexion.commit()

    conexion.close()


# ==========================================================
# INICIO
# ==========================================================

@app.route("/")
def inicio():

    return render_template(
        "index.html"
    )


# ==========================================================
# REGISTRO DE CLIENTE
# ==========================================================

@app.route(
    "/registro",
    methods=["GET", "POST"]
)
def registro():

    if request.method == "POST":

        nombre = request.form.get(
            "nombre",
            ""
        ).strip()

        telefono = request.form.get(
            "telefono",
            ""
        ).strip()

        password = request.form.get(
            "password",
            ""
        )

        # --------------------------------------------------
        # Validar datos
        # --------------------------------------------------

        if not nombre:

            return "El nombre es obligatorio."

        if not telefono:

            return "El teléfono es obligatorio."

        # --------------------------------------------------
        # Verificar teléfono existente
        # --------------------------------------------------

        usuario_existente = Usuario.query.filter_by(
            telefono=telefono
        ).first()

        if usuario_existente:

            return (
                "Este número de teléfono "
                "ya está registrado."
            )

        # --------------------------------------------------
        # Crear contraseña
        # --------------------------------------------------

        nueva_contraseña = ""

        if password:

            nueva_contraseña = generate_password_hash(
                password
            )

        # --------------------------------------------------
        # Crear cliente
        # --------------------------------------------------

        nuevo_usuario = Usuario(

            nombre=nombre,

            telefono=telefono,

            password=nueva_contraseña,

            codigo=generar_codigo()
        )

        db.session.add(
            nuevo_usuario
        )

        db.session.commit()
        guardar_respaldo_drive("registro_cliente")

        session.clear()
        session["usuario_id"] = nuevo_usuario.id
        return redirect(url_for("registro_exitoso"))

    return render_template(
        "registro.html"
    )


# ==========================================================
# REGISTRO EXITOSO
# ==========================================================

@app.route(
    "/registro-exitoso"
)
def registro_exitoso():
    usuario = usuario_actual()
    if not usuario:
        return redirect(url_for("login"))

    return render_template(
        "registro_exitoso.html",
        usuario=usuario
    )


# ==========================================================
# LOGIN CLIENTE
# ==========================================================

@app.route(
    "/login",
    methods=["GET", "POST"]
)
def login():

    if request.method == "POST":

        telefono = request.form.get(
            "telefono",
            ""
        ).strip()

        password = request.form.get(
            "password",
            ""
        ).strip()

        codigo = request.form.get(
            "codigo",
            ""
        ).strip().upper()

        # ==================================================
        # ENTRAR CON CÓDIGO / LLAVE
        # ==================================================

        if codigo:

            usuario = Usuario.query.filter_by(
                codigo=codigo
            ).first()

            if not usuario:

                return "Código incorrecto."

            # ------------------------------------------------
            # La llave siempre permite entrar.
            # ------------------------------------------------

            session.clear()
            session["usuario_id"] = usuario.id

            return redirect(
                url_for("panel")
            )

        # ==================================================
        # ENTRAR CON TELÉFONO Y CONTRASEÑA
        # ==================================================

        if not telefono:

            return "Debes ingresar tu teléfono."

        usuario = Usuario.query.filter_by(
            telefono=telefono
        ).first()

        if not usuario:

            return (
                "No existe una cuenta "
                "con este número."
            )

        # --------------------------------------------------
        # Verificar que tenga contraseña
        # --------------------------------------------------

        if not usuario.password:

            return (
                "Esta cuenta no tiene contraseña. "
                "Debes ingresar utilizando tu código."
            )

        # --------------------------------------------------
        # Verificar contraseña
        # --------------------------------------------------

        contraseña_correcta = False

        try:

            contraseña_correcta = check_password_hash(
                usuario.password,
                password
            )

        except (ValueError, TypeError):

            # ------------------------------------------------
            # Compatibilidad con contraseñas antiguas
            # guardadas directamente.
            # ------------------------------------------------

            if usuario.password == password:

                contraseña_correcta = True

                usuario.password = generate_password_hash(
                    password
                )

                db.session.commit()

        # --------------------------------------------------
        # Contraseña incorrecta
        # --------------------------------------------------

        if not contraseña_correcta:

            return "Contraseña incorrecta."

        # --------------------------------------------------
        # Iniciar sesión
        # --------------------------------------------------

        session.clear()
        session["usuario_id"] = usuario.id

        return redirect(
            url_for("panel")
        )

    return render_template(
        "login.html"
    )


# ==========================================================
# PANEL DEL CLIENTE
# ==========================================================

@app.route("/panel")
def panel():

    usuario = usuario_actual()

    if not usuario:

        return redirect(
            url_for("login")
        )

    consumos = Consumo.query.filter_by(
        usuario_id=usuario.id
    ).all()

    pagos = pagos_del_cliente(usuario.id)
    cuenta = calcular_cuenta(usuario.id, consumos, pagos)
    deuda_total = cuenta["deuda_total"]

    return render_template(
        "panel.html",
        usuario=usuario,
        deuda_total=deuda_total,
        cuenta=cuenta,
        pagos=pagos,
        wompi_disponible=nuevos_pagos_habilitados()
    )


# ==========================================================
# REGISTRAR CONSUMO
# ==========================================================

@app.route(
    "/consumo",
    methods=["GET", "POST"]
)
def consumo():

    usuario = usuario_actual()

    if not usuario:

        return redirect(
            url_for("login")
        )

    productos = Producto.query.order_by(
        Producto.nombre
    ).all()

    # ======================================================
    # GUARDAR CONSUMO
    # ======================================================

    if request.method == "POST":

        total = 0

        detalles = []

        # --------------------------------------------------
        # Recorrer productos
        # --------------------------------------------------

        for producto in productos:

            try:

                cantidad = int(
                    request.form.get(
                        f"cantidad_{producto.id}",
                        0
                    )
                )

            except (ValueError, TypeError):

                cantidad = 0

            if cantidad > 0:

                subtotal = (
                    producto.precio * cantidad
                )

                total += subtotal

                detalles.append({

                    "producto_id": producto.id,

                    "cantidad": cantidad,

                    "subtotal": subtotal
                })

        # --------------------------------------------------
        # No seleccionó productos
        # --------------------------------------------------

        if not detalles:

            return (
                "Debes seleccionar "
                "al menos un producto."
            )

        # --------------------------------------------------
        # Crear consumo
        # --------------------------------------------------

        nuevo_consumo = Consumo(

            usuario_id=usuario.id,

            total=total,

            fecha=datetime.now()
        )

        db.session.add(
            nuevo_consumo
        )

        db.session.flush()

        # --------------------------------------------------
        # Guardar detalles
        # --------------------------------------------------

        for detalle in detalles:

            nuevo_detalle = DetalleConsumo(

                consumo_id=nuevo_consumo.id,

                producto_id=detalle["producto_id"],

                cantidad=detalle["cantidad"],

                subtotal=detalle["subtotal"]
            )

            db.session.add(
                nuevo_detalle
            )

        db.session.commit()
        guardar_respaldo_drive("registro_consumo")

        return redirect(
            url_for("panel")
        )

    return render_template(
        "consumo.html",
        productos=productos
    )


# ==========================================================
# MIS CONSUMOS
# ==========================================================

@app.route("/mis-consumos")
def mis_consumos():

    usuario = usuario_actual()

    if not usuario:

        return redirect(
            url_for("login")
        )

    consumos = Consumo.query.filter_by(
        usuario_id=usuario.id
    ).order_by(
        Consumo.fecha.desc(),
        Consumo.id.desc()
    ).all()

    # ------------------------------------------------------
    # Reparar fechas NULL
    # ------------------------------------------------------

    fechas_reparadas = False

    for consumo_item in consumos:

        if consumo_item.fecha is None:

            consumo_item.fecha = datetime.now()

            fechas_reparadas = True

    if fechas_reparadas:

        db.session.commit()

    # ------------------------------------------------------
    # Calcular deuda
    # ------------------------------------------------------

    pagos = pagos_del_cliente(usuario.id)
    cuenta = calcular_cuenta(usuario.id, consumos, pagos)
    deuda_total = cuenta["deuda_total"]

    return render_template(
        "mis_consumos.html",
        consumos=consumos,
        deuda_total=deuda_total,
        cuenta=cuenta,
        pagos=pagos
    )


# ==========================================================
# SEPARAR PEDIDO
# ==========================================================

@app.route("/separar")
def separar():

    usuario = usuario_actual()

    if not usuario:

        return redirect(
            url_for("login")
        )

    productos = Producto.query.order_by(
        Producto.nombre
    ).all()

    return render_template(
        "separar.html",
        usuario=usuario,
        productos=productos
    )


# ==========================================================
# LOGIN ADMINISTRADOR
# ==========================================================

@app.route(
    "/admin",
    methods=["GET", "POST"]
)
def admin_login():

    if request.method == "POST":

        usuario = request.form.get(
            "usuario",
            ""
        ).strip()

        password = request.form.get(
            "password",
            ""
        )

        # --------------------------------------------------
        # Verificar administrador
        # --------------------------------------------------

        if (
            usuario == ADMIN_USUARIO
            and password == ADMIN_PASSWORD
        ):

            session.clear()
            session["admin"] = True

            return redirect(
                url_for("admin_panel")
            )

        return (
            "Usuario o contraseña "
            "incorrectos."
        )

    return render_template(
        "admin_login.html"
    )


# ==========================================================
# PANEL ADMINISTRADOR
# ==========================================================

@app.route("/admin/panel")
def admin_panel():

    if not admin_requerido():

        return redirect(
            url_for("admin_login")
        )

    # ------------------------------------------------------
    # Clientes
    # ------------------------------------------------------

    usuarios = Usuario.query.order_by(
        Usuario.id.desc()
    ).all()

    # ------------------------------------------------------
    # Productos
    # ------------------------------------------------------

    productos = Producto.query.order_by(
        Producto.nombre
    ).all()

    # ------------------------------------------------------
    # Consumos
    # ------------------------------------------------------

    consumos = Consumo.query.order_by(
        Consumo.id.desc()
    ).all()

    # ------------------------------------------------------
    # Reparar fechas NULL
    # ------------------------------------------------------

    fechas_reparadas = False

    for consumo_item in consumos:

        if consumo_item.fecha is None:

            consumo_item.fecha = datetime.now()

            fechas_reparadas = True

    if fechas_reparadas:

        db.session.commit()

    # ------------------------------------------------------
    # Total de ventas
    # ------------------------------------------------------

    total_ventas = sum(
        consumo_item.total
        for consumo_item in consumos
    )

    # ------------------------------------------------------
    # Estadísticas
    # ------------------------------------------------------

    total_clientes = len(usuarios)

    total_productos = len(productos)

    total_consumos = len(consumos)
    cuentas = {u.id: calcular_cuenta(u.id) for u in usuarios}
    total_cobrado = sum(c["total_pagos"] for c in cuentas.values())
    total_pendiente = sum(c["deuda_total"] for c in cuentas.values())
    total_credito = sum(c["credito"] for c in cuentas.values())

    return render_template(

        "admin_panel.html",

        usuarios=usuarios,

        productos=productos,

        consumos=consumos,

        total_ventas=total_ventas,

        total_clientes=total_clientes,

        total_productos=total_productos,

        total_consumos=total_consumos,
        cuentas=cuentas,
        total_cobrado=total_cobrado,
        total_pendiente=total_pendiente,
        total_credito=total_credito
    )


# ==========================================================
# VER CLIENTE
# ==========================================================

@app.route(
    "/admin/usuario/<int:usuario_id>"
)
def admin_ver_usuario(usuario_id):

    if not admin_requerido():

        return redirect(
            url_for("admin_login")
        )

    # ------------------------------------------------------
    # Buscar cliente
    # ------------------------------------------------------

    usuario = db.session.get(
        Usuario,
        usuario_id
    )

    if not usuario:

        return (
            "Cliente no encontrado.",
            404
        )

    # ------------------------------------------------------
    # Buscar consumos
    # ------------------------------------------------------

    consumos = Consumo.query.filter_by(
        usuario_id=usuario.id
    ).order_by(
        Consumo.id.desc()
    ).all()

    # ------------------------------------------------------
    # Reparar fechas NULL
    # ------------------------------------------------------

    fechas_reparadas = False

    for consumo_item in consumos:

        if consumo_item.fecha is None:

            consumo_item.fecha = datetime.now()

            fechas_reparadas = True

    if fechas_reparadas:

        db.session.commit()

    # ------------------------------------------------------
    # Calcular deuda
    # ------------------------------------------------------

    pagos = pagos_del_cliente(usuario.id)
    cuenta = calcular_cuenta(usuario.id, consumos, pagos)
    deuda_total = cuenta["deuda_total"]

    return render_template(

        "admin_cliente.html",

        usuario=usuario,

        consumos=consumos,

        deuda_total=deuda_total,
        cuenta=cuenta,
        pagos=pagos
    )


# ==========================================================
# ELIMINAR CONSUMO
# ==========================================================

@app.route(
    "/admin/consumo/eliminar/<int:consumo_id>",
    methods=["POST"]
)
def admin_eliminar_consumo(consumo_id):

    if not admin_requerido():

        return redirect(
            url_for("admin_login")
        )

    # ------------------------------------------------------
    # Buscar consumo
    # ------------------------------------------------------

    consumo = db.session.get(
        Consumo,
        consumo_id
    )

    # ------------------------------------------------------
    # Si existe, eliminarlo
    # ------------------------------------------------------

    if consumo:
        if Pago.query.filter_by(usuario_id=consumo.usuario_id).first():
            return ("No se puede eliminar un consumo de un cliente con historial de órdenes de pago. "
                    "Conserva el historial y revisa cualquier ajuste con la administradora.", 409)

        db.session.delete(
            consumo
        )

        db.session.commit()
        guardar_respaldo_drive("eliminacion_consumo")

    # ------------------------------------------------------
    # Volver al panel administrativo
    # ------------------------------------------------------

    return redirect(
        url_for("admin_panel")
    )


# ==========================================================
# ELIMINAR CLIENTE
# ==========================================================

@app.route(
    "/admin/usuario/eliminar/<int:usuario_id>",
    methods=["POST"]
)
def admin_eliminar_usuario(usuario_id):

    if not admin_requerido():

        return redirect(
            url_for("admin_login")
        )

    # ------------------------------------------------------
    # Buscar usuario
    # ------------------------------------------------------

    usuario = db.session.get(
        Usuario,
        usuario_id
    )

    # ------------------------------------------------------
    # Eliminar usuario
    # ------------------------------------------------------

    if usuario:
        if Pago.query.filter_by(usuario_id=usuario.id).first():
            return ("No se puede eliminar un cliente con historial de pagos. "
                    "Conserva los registros para conciliación.", 409)

        db.session.delete(
            usuario
        )

        db.session.commit()
        guardar_respaldo_drive("eliminacion_cliente")

    return redirect(
        url_for("admin_panel")
    )


# ==========================================================
# AGREGAR PRODUCTO
# ==========================================================

@app.route(
    "/admin/producto/agregar",
    methods=["POST"]
)
def admin_agregar_producto():

    if not admin_requerido():

        return redirect(
            url_for("admin_login")
        )

    nombre = request.form.get(
        "nombre",
        ""
    ).strip()

    try:

        precio = int(
            request.form["precio"]
        )

    except (ValueError, TypeError):

        return "El precio debe ser un número."

    # ------------------------------------------------------
    # Validar nombre
    # ------------------------------------------------------

    if not nombre:

        return (
            "El nombre del producto "
            "es obligatorio."
        )

    # ------------------------------------------------------
    # Validar precio
    # ------------------------------------------------------

    if precio < 0:

        return (
            "El precio no puede "
            "ser negativo."
        )

    # ------------------------------------------------------
    # Crear producto
    # ------------------------------------------------------

    nuevo_producto = Producto(

        nombre=nombre,

        precio=precio
    )

    db.session.add(
        nuevo_producto
    )

    db.session.commit()
    guardar_respaldo_drive("registro_producto")

    return redirect(
        url_for("admin_panel")
    )


# ==========================================================
# ELIMINAR PRODUCTO
# ==========================================================

@app.route(
    "/admin/producto/eliminar/<int:producto_id>",
    methods=["POST"]
)
def admin_eliminar_producto(producto_id):

    if not admin_requerido():

        return redirect(
            url_for("admin_login")
        )

    producto = db.session.get(
        Producto,
        producto_id
    )

    if producto:

        # --------------------------------------------------
        # Verificar si tiene consumos
        # --------------------------------------------------

        detalle = DetalleConsumo.query.filter_by(
            producto_id=producto.id
        ).first()

        if detalle:

            return (
                "No puedes eliminar este "
                "producto porque ya tiene "
                "consumos registrados."
            )

        db.session.delete(
            producto
        )

        db.session.commit()
        guardar_respaldo_drive("eliminacion_producto")

    return redirect(
        url_for("admin_panel")
    )


# ==========================================================
# CERRAR SESIÓN ADMIN
# ==========================================================

@app.route("/admin/logout")
def admin_logout():

    session.pop(
        "admin",
        None
    )

    return redirect(
        url_for("admin_login")
    )


# ==========================================================
# CERRAR SESIÓN CLIENTE
# ==========================================================

@app.route("/logout")
def logout():

    session.clear()

    return redirect(
        url_for("inicio")
    )


# ==========================================================
# CREAR / REPARAR BASE DE DATOS
# ==========================================================

with app.app_context():

    # ------------------------------------------------------
    # Crear tablas
    # ------------------------------------------------------

    db.create_all()

    # ------------------------------------------------------
    # Reparar base de datos
    #
    # Solamente se ejecuta realmente para SQLite.
    # PostgreSQL de Render no se toca aquí.
    # ------------------------------------------------------

    validar_entorno_bd()
    reparar_base_datos()

    # ------------------------------------------------------
    # Productos iniciales
    # ------------------------------------------------------

    if Producto.query.count() == 0:

        productos_iniciales = [

            ("Empanada de hojaldre", 4700),

            ("Arepa con huevo perico", 5700),

            ("Empanada de pollo", 2500),

            ("Empanada de carne", 2400),

            ("Arepa mixta", 5700),

            (
                "Arepa frita rellena con carne molida",
                6500
            ),

            ("Plátano con salchichón", 3800),

            ("Sandwich de pollo", 5000),

            ("Sandwich de atún", 5000),

            (
                "Arepa con torta de molipollo",
                5200
            ),

            ("Panzerotti", 4500),

            ("Pandebonos", 3500),

            ("Rosca", 3500),

            ("Gaseosa", 1300),

            ("Jugo del Valle", 1300),

            ("Tinto grande", 1600),

            ("Tinto pequeño", 800),

            ("Pastel de pollo", 4700),

            ("Pastel de carne", 4700),

            ("Pastel de yuca", 4800),

            ("Burrito de pollo", 11000),

            ("Burrito de carne", 12000),

            ("Salchicarne", 15000),

            ("Salchipollo", 15000),

            ("Empanada de lechona", 4500)
        ]

        for nombre, precio in productos_iniciales:

            producto = Producto(

                nombre=nombre,

                precio=precio
            )

            db.session.add(
                producto
            )

        db.session.commit()


# ==========================================================
# INICIAR SERVIDOR
# ==========================================================

if __name__ == "__main__":

    app.run(
        debug=False
    )