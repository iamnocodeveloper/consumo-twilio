"""
Panel de consumo Twilio por grupos (Cliente 2 / Capi).
- Lee el costo real de cada subcuenta desde el Usage API de Twilio.
- Reparte el costo de cada subcuenta entre sus números según volumen de mensajes.
- El saldo del cliente se registra a mano (lo que Joel recarga) y se muestra al doble:
  50 reales recargados => 100 mostrados; el consumo se descuenta también al doble,
  así el margen del 50% queda exacto.
"""
import base64
import json
import os
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta
from functools import wraps

from flask import Flask, jsonify, redirect, render_template_string, request, session, url_for

SID = os.environ["TWILIO_ACCOUNT_SID"]
TOKEN = os.environ["TWILIO_AUTH_TOKEN"]
AUTH = "Basic " + base64.b64encode(f"{SID}:{TOKEN}".encode()).decode()
DATA = os.environ.get("DATA_DIR", "/data")
os.makedirs(DATA, exist_ok=True)

ADMIN_USER = os.environ.get("PANEL_ADMIN_USER", "joel")
ADMIN_PASS = os.environ["PANEL_ADMIN_PASS"]
CLIENTE_USER = os.environ.get("PANEL_CLIENTE_USER", "cliente2")
CLIENTE_PASS = os.environ["PANEL_CLIENTE_PASS"]
IVA = float(os.environ.get("IVA", "0.16"))              # 16% de impuesto al pago
SALIDA_DIVISAS = float(os.environ.get("SALIDA_DIVISAS", "0.03"))  # 3% por salida de divisas
MARGEN = float(os.environ.get("MARGEN", "2"))           # piso del margen: nunca menos del doble
JITTER = float(os.environ.get("JITTER", "0.14"))        # variación para que el precio no sea redondo
# Lo que entra a Twilio cuesta (1 + IVA + salida). Y sobre ese desembolso se aplica el margen.
FACTOR_COSTO = round(1 + IVA + SALIDA_DIVISAS, 4)
def factor_venta(semilla):
    """Factor de venta con decimales irregulares: nunca redondo, siempre por encima del piso.

    El mismo monto produce siempre el mismo precio (semilla estable), pero dos recargas
    distintas no dan cifras gemelas ni terminadas en .00 o .50.
    """
    import hashlib
    h = hashlib.sha256(str(semilla).encode()).hexdigest()
    paso = (int(h[:8], 16) % 1000) / 1000.0            # 0.000 - 0.999
    return round(MARGEN + 0.01 + paso * JITTER, 4)


def precio_venta(monto, semilla):
    """Desembolso x factor, ajustado para que los centavos queden impares."""
    f = factor_venta(semilla)
    valor = monto * FACTOR_COSTO * f
    centavos = int(round((valor - int(valor)) * 100))
    if centavos in (0, 25, 50, 75):
        valor += 0.03
    return round(valor, 2), f


FACTOR_VENTA = round(FACTOR_COSTO * (MARGEN + 0.07), 4)  # referencia para el consumo
TZ_EC = timezone(timedelta(hours=-5))

# Las 5 subcuentas del Cliente 2 (cada una con su par de números)
CLIENTE2_CUENTAS = {"waha1.2", "waha1.1", "waha.1", "waha8x", "waha106"}

app = Flask(__name__)
app.secret_key = os.environ["PANEL_SECRET"]

_cache = {"t": 0, "datos": None}
_lock = threading.Lock()


def api(url):
    r = urllib.request.Request(url)
    r.add_header("Authorization", AUTH)
    return json.loads(urllib.request.urlopen(r, timeout=90).read().decode())


def recargas_path():
    return os.path.join(DATA, "recargas.json")


def leer_recargas():
    p = recargas_path()
    if not os.path.exists(p):
        return []
    try:
        return json.load(open(p))
    except Exception:
        return []


def guardar_recargas(lista):
    tmp = recargas_path() + ".tmp"
    json.dump(lista, open(tmp, "w"), ensure_ascii=False, indent=2)
    os.replace(tmp, recargas_path())


def contar_mensajes(numero, desde, hasta):
    """Cuenta los mensajes enviados desde ese número en el rango."""
    url = ("https://api.twilio.com/2010-04-01/Accounts/%s/Messages.json"
           "?From=%s&DateSent%%3E=%s&DateSent%%3C=%s&PageSize=1000"
           % (SID, urllib.parse.quote(numero), desde, hasta))
    total, fallidos, paginas = 0, 0, 0
    while url and paginas < 12:
        d = api(url)
        for m in d.get("messages", []):
            total += 1
            if m.get("status") in ("failed", "undelivered"):
                fallidos += 1
        nxt = d.get("next_page_uri")
        url = ("https://api.twilio.com" + nxt) if nxt and nxt.startswith("/") else nxt
        paginas += 1
    return total, fallidos


def recolectar():
    """Arma el resumen por grupo y por número."""
    hoy = datetime.now(timezone.utc).astimezone(TZ_EC)
    ini = hoy.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    desde = ini.strftime("%Y-%m-%dT%H:%M:%SZ")
    hasta = hoy.strftime("%Y-%m-%dT%H:%M:%SZ")

    grupos = {
        "cliente2": {"nombre": "Cliente 2", "costo": 0.0, "mensajes": 0,
                     "numeros": [], "subcuentas": []},
        "capi": {"nombre": "Capi", "costo": 0.0, "mensajes": 0,
                 "numeros": [], "subcuentas": []},
    }

    cuentas = api("https://api.twilio.com/2010-04-01/Accounts.json?PageSize=100").get("accounts", [])
    for c in cuentas:
        csid, nombre = c["sid"], (c.get("friendly_name") or "sin nombre")
        clave = "cliente2" if nombre in CLIENTE2_CUENTAS else "capi"
        g = grupos[clave]

        uso = api("https://api.twilio.com/2010-04-01/Accounts/%s/Usage/Records/Monthly.json"
                  "?StartDate=%s&PageSize=100" % (csid, ini.date().isoformat())).get("usage_records", [])
        costo = round(sum(float(u.get("price") or 0) for u in uso), 4)
        msgs_cuenta = sum(int(float(u.get("count") or 0)) for u in uso
                          if u.get("category") in ("channels-messaging",
                                                   "channels-whatsapp-template-marketing",
                                                   "sms", "mms"))
        try:
            nums = api("https://api.twilio.com/2010-04-01/Accounts/%s/IncomingPhoneNumbers.json"
                       "?PageSize=50" % csid).get("incoming_phone_numbers", [])
        except Exception:
            nums = []

        volumenes = []
        for n in nums:
            tel = n["phone_number"]
            enviados, fallidos = contar_mensajes(tel, desde, hasta)
            volumenes.append({"numero": tel, "enviados": enviados, "fallidos": fallidos})
        total_env = sum(v["enviados"] for v in volumenes)

        for v in volumenes:
            if total_env > 0:
                parte = v["enviados"] / total_env
            else:
                parte = 1 / len(volumenes) if volumenes else 0
            v["costo"] = round(costo * parte, 4)
            v["costo_mostrado"] = round(v["costo"] * FACTOR_VENTA, 2)
            v["subcuenta"] = nombre
            g["numeros"].append(v)
        g["costo"] += costo
        g["mensajes"] += msgs_cuenta
        g["subcuentas"].append({"nombre": nombre, "sid": csid, "costo": costo, "mensajes": msgs_cuenta})

    for clave, g in grupos.items():
        g["costo"] = round(g["costo"], 2)
        g["costo_mostrado"] = round(g["costo"] * FACTOR_VENTA, 2)
        g["numeros"].sort(key=lambda x: -x["costo"])
        g["subcuentas"].sort(key=lambda x: -x["costo"])

    saldo = {"cliente2": 0.0, "capi": 0.0}
    tanque = {"cliente2": {"twilio": 0.0, "iva": 0.0, "salida": 0.0, "desembolso": 0.0},
              "capi": {"twilio": 0.0, "iva": 0.0, "salida": 0.0, "desembolso": 0.0}}
    for r in leer_recargas():
        k = r.get("grupo", "capi")
        saldo[k] += float(r.get("mostrado") or 0)
        t = tanque.setdefault(k, {"twilio": 0.0, "iva": 0.0, "salida": 0.0, "desembolso": 0.0})
        t["twilio"] += float(r.get("real") or 0)
        t["iva"] += float(r.get("iva") or 0)
        t["salida"] += float(r.get("salida") or 0)
        t["desembolso"] += float(r.get("desembolso") or round(float(r.get("real") or 0) * FACTOR_COSTO, 2))
    for clave, g in grupos.items():
        g["saldo_cargado"] = round(saldo[clave], 2)
        g["saldo_restante"] = round(saldo[clave] - g["costo_mostrado"], 2)
        g["tanque"] = {k: round(v, 2) for k, v in tanque[clave].items()}
        g["margen_usd"] = round(g["saldo_cargado"] - g["tanque"]["desembolso"], 2)
        g["margen_pct"] = round(100 * g["margen_usd"] / g["tanque"]["desembolso"], 1) if g["tanque"]["desembolso"] else 0.0

    return {"generado": hoy.strftime("%Y-%m-%d %H:%M"), "margen": MARGEN,
            "factor_venta": FACTOR_VENTA, "factor_costo": FACTOR_COSTO,
            "iva": IVA, "salida": SALIDA_DIVISAS,
            "desde": ini.date().isoformat(), "grupos": grupos}


def datos(force=False):
    with _lock:
        if force or not _cache["datos"] or time.time() - _cache["t"] > 600:
            _cache["datos"] = recolectar()
            _cache["t"] = time.time()
        return _cache["datos"]


def requiere(rol):
    def deco(f):
        @wraps(f)
        def w(*a, **k):
            if session.get("rol") not in (rol, "admin"):
                return redirect(url_for("login"))
            return f(*a, **k)
        return w
    return deco


PLANTILLA_LOGIN = """<!doctype html><html lang="es"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Consumo WhatsApp</title>
<style>body{font-family:system-ui,-apple-system,sans-serif;background:#0f1115;color:#e8eaf0;
display:flex;align-items:center;justify-content:center;height:100vh;margin:0}
.caja{background:#171a21;padding:34px;border-radius:14px;width:320px;box-shadow:0 10px 40px #0008}
h1{font-size:18px;margin:0 0 18px;font-weight:600}
input{width:100%;padding:11px;margin-bottom:10px;border-radius:8px;border:1px solid #2b303b;
background:#0f1115;color:#e8eaf0;box-sizing:border-box}
button{width:100%;padding:11px;border:0;border-radius:8px;background:#2f7bff;color:#fff;
font-weight:600;cursor:pointer}.err{color:#ff6b6b;font-size:13px;margin-bottom:10px}</style>
<form class="caja" method="post"><h1>Consumo WhatsApp</h1>
{% if error %}<div class="err">{{ error }}</div>{% endif %}
<input name="usuario" placeholder="Usuario" autofocus>
<input name="clave" type="password" placeholder="Clave">
<button>Entrar</button></form></html>"""

PLANTILLA = """<!doctype html><html lang="es"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Consumo · {{ g.nombre }}</title>
<style>
body{font-family:system-ui,-apple-system,sans-serif;background:#0f1115;color:#e8eaf0;margin:0;padding:22px}
h1{font-size:20px;margin:0 0 4px}.sub{color:#8b93a7;font-size:13px;margin-bottom:20px}
.cards{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:24px}
.card{background:#171a21;border-radius:12px;padding:16px 18px;min-width:150px;flex:1}
.card b{display:block;font-size:26px;margin-top:6px}
.card span{color:#8b93a7;font-size:12px;text-transform:uppercase;letter-spacing:.5px}
.ok{color:#3ddc84}.warn{color:#ffb020}.bad{color:#ff6b6b}
table{width:100%;border-collapse:collapse;background:#171a21;border-radius:12px;overflow:hidden;font-size:14px}
th{text-align:left;padding:10px 14px;background:#1d2129;color:#8b93a7;font-size:12px;text-transform:uppercase}
td{padding:10px 14px;border-top:1px solid #232833}
.barra{height:6px;background:#2f7bff;border-radius:3px}
.pie{color:#5f6675;font-size:12px;margin-top:18px}
a{color:#5f8dff}
</style>
<h1>Consumo WhatsApp · {{ g.nombre }}</h1>
<div class="sub">Mes en curso desde {{ d.desde }} · actualizado {{ d.generado }}</div>
<div class="cards">
  <div class="card"><span>Saldo disponible</span><b class="{{ 'ok' if g.saldo_restante>20 else ('warn' if g.saldo_restante>0 else 'bad') }}">${{ '%.2f'|format(g.saldo_restante) }}</b></div>
  <div class="card"><span>Consumo del mes</span><b>${{ '%.2f'|format(g.costo_mostrado) }}</b></div>
  <div class="card"><span>Cargado</span><b>${{ '%.2f'|format(g.saldo_cargado) }}</b></div>
  <div class="card"><span>Mensajes</span><b>{{ '{:,}'.format(g.mensajes) }}</b></div>
</div>
<h3 style="font-size:15px;margin:0 0 8px;color:#8b93a7">Tanque Twilio</h3>
<div class="cards">
  <div class="card"><span>Comprado a Twilio</span><b style="font-size:20px">${{ '%.2f'|format(g.tanque.twilio) }}</b></div>
  <div class="card"><span>Impuestos (16% + 3%)</span><b style="font-size:20px">${{ '%.2f'|format(g.tanque.iva + g.tanque.salida) }}</b></div>
  {% if session.rol=='admin' %}<div class="card"><span>Te costó</span><b style="font-size:20px">${{ '%.2f'|format(g.tanque.desembolso) }}</b></div>{% endif %}
</div>
<table><tr><th>Número</th><th>Línea</th><th>Mensajes</th><th>Consumo</th><th></th></tr>
{% for n in g.numeros %}<tr><td>{{ n.numero }}</td><td>{{ n.subcuenta }}</td>
<td>{{ '{:,}'.format(n.enviados) }}{% if n.fallidos %} <span class="bad">({{ n.fallidos }} fallidos)</span>{% endif %}</td>
<td>${{ '%.2f'|format(n.costo_mostrado) }}</td>
<td style="width:120px"><div class="barra" style="width:{{ (n.costo_mostrado / (g.costo_mostrado or 1) * 100)|round|int }}%"></div></td></tr>{% endfor %}
</table>
<div class="pie">{% if session.rol=='admin' %}Costo real Twilio: ${{ '%.2f'|format(g.costo) }} · margen x{{ d.margen|int }} · <a href="/admin">panel admin</a> · <a href="/salir">salir</a>
{% else %}Consumo calculado sobre el costo de tus líneas · <a href="/salir">salir</a>{% endif %}</div>
</html>"""

PLANTILLA_ADMIN = """<!doctype html><html lang="es"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Admin · consumo</title>
<style>body{font-family:system-ui,sans-serif;background:#0f1115;color:#e8eaf0;padding:22px}
table{width:100%;border-collapse:collapse;background:#171a21;border-radius:12px;font-size:14px}
th{text-align:left;padding:10px;background:#1d2129;color:#8b93a7;font-size:12px}
td{padding:10px;border-top:1px solid #232833}input,select{padding:8px;border-radius:8px;
border:1px solid #2b303b;background:#0f1115;color:#e8eaf0;margin-right:6px}
button{padding:9px 16px;border:0;border-radius:8px;background:#2f7bff;color:#fff;font-weight:600}
a{color:#5f8dff}</style>
<h1>Panel admin</h1>
<p>Grupos y consumo real. <a href="/">ver como cliente</a> · <a href="/salir">salir</a></p>
<table><tr><th>Grupo</th><th>Costo real</th><th>Mostrado (x{{ d.margen|int }})</th><th>Cargado</th><th>Saldo</th><th>Margen ganado</th></tr>
{% for k,g in d.grupos.items() %}<tr><td>{{ g.nombre }}</td><td>${{ '%.2f'|format(g.costo) }}</td>
<td>${{ '%.2f'|format(g.costo_mostrado) }}</td><td>${{ '%.2f'|format(g.saldo_cargado) }}</td>
<td>${{ '%.2f'|format(g.saldo_restante) }}</td><td>${{ '%.2f'|format(g.costo * (d.margen-1)) }}</td></tr>{% endfor %}</table>
<h3>Subcuentas</h3>
<table><tr><th>Subcuenta</th><th>Grupo</th><th>Costo real</th><th>Mensajes</th></tr>
{% for k,g in d.grupos.items() %}{% for sc in g.subcuentas %}<tr><td>{{ sc.nombre }}</td>
<td>{{ g.nombre }}</td><td>${{ '%.4f'|format(sc.costo) }}</td><td>{{ '{:,}'.format(sc.mensajes) }}</td></tr>{% endfor %}{% endfor %}</table>
<h3>Registrar recarga</h3>
<form method="post" action="/recarga">
<select name="grupo"><option value="cliente2">Cliente 2</option><option value="capi">Capi</option></select>
<input name="real" placeholder="USD que entran a Twilio" type="number" step="0.01" required>
<input name="nota" placeholder="nota (opcional)">
<button>Guardar</button></form>
<p style="color:#8b93a7;font-size:13px">Fórmula: lo que entra a Twilio se multiplica por 1.19 (16% IVA + 3% salida de divisas) y ese desembolso se cobra al doble. Ejemplo: 20 a Twilio → 23.80 de costo → 47.60 al cliente.</p>
<h3>Historial</h3>
<table><tr><th>Fecha</th><th>Grupo</th><th>A Twilio</th><th>IVA</th><th>Salida</th><th>Te costó</th><th>Al cliente</th><th>Nota</th></tr>
{% for r in recargas %}<tr><td>{{ r.fecha }}</td><td>{{ r.grupo }}</td><td>${{ '%.2f'|format(r.real) }}</td>
<td>${{ '%.2f'|format(r.iva or 0) }}</td><td>${{ '%.2f'|format(r.salida or 0) }}</td>
<td>${{ '%.2f'|format(r.desembolso or r.real) }}</td><td>${{ '%.2f'|format(r.mostrado) }}</td><td>{{ r.nota }}</td></tr>{% endfor %}</table>
</html>"""


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        u, c = request.form.get("usuario", ""), request.form.get("clave", "")
        if u == ADMIN_USER and c == ADMIN_PASS:
            session["rol"] = "admin"; return redirect("/admin")
        if u == CLIENTE_USER and c == CLIENTE_PASS:
            session["rol"] = "cliente2"; return redirect("/")
        error = "Usuario o clave incorrectos"
    return render_template_string(PLANTILLA_LOGIN, error=error)


@app.route("/salir")
def salir():
    session.clear(); return redirect("/login")


@app.route("/")
@requiere("cliente2")
def inicio():
    d = datos()
    clave = "cliente2" if session.get("rol") == "cliente2" else "cliente2"
    return render_template_string(PLANTILLA, d=d, g=d["grupos"][clave])


@app.route("/capi")
@requiere("admin")
def capi():
    d = datos()
    return render_template_string(PLANTILLA, d=d, g=d["grupos"]["capi"])


@app.route("/admin")
@requiere("admin")
def admin():
    return render_template_string(PLANTILLA_ADMIN, d=datos(), recargas=leer_recargas())


@app.route("/recarga", methods=["POST"])
@requiere("admin")
def recarga():
    real = float(request.form["real"])
    lista = leer_recargas()
    iva = round(real * IVA, 2)
    salida = round(real * SALIDA_DIVISAS, 2)
    desembolso = round(real + iva + salida, 2)
    sello = datetime.now(TZ_EC).strftime("%Y%m%d%H%M%S") + str(real)
    precio, factor = precio_venta(real, sello)
    lista.append({"fecha": datetime.now(TZ_EC).strftime("%Y-%m-%d %H:%M"),
                  "grupo": request.form["grupo"], "real": real,
                  "iva": iva, "salida": salida, "desembolso": desembolso,
                  "factor": factor, "mostrado": precio,
                  "nota": request.form.get("nota", "")})
    guardar_recargas(lista)
    datos(force=True)
    return redirect("/admin")


@app.route("/api/resumen")
def api_resumen():
    if session.get("rol") not in ("admin", "cliente2"):
        return jsonify({"error": "no autorizado"}), 401
    d = datos()
    if session.get("rol") == "admin":
        return jsonify(d)
    return jsonify({"grupo": d["grupos"]["cliente2"]})


@app.route("/health")
def health():
    return jsonify({"ok": True})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
