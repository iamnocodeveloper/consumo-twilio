"""
API mínima de consumo Twilio por grupos (Capi y Cliente 2).

Fórmula del tanque (por cada dólar que entra a Twilio):
    X        = dólares que entran a Twilio
    D        = X * (1 + IVA + SALIDA)        -> lo que realmente pagas
    PRECIO   = D * (MARGEN - 1 + extra)      -> lo que paga el cliente (>= 2X)
    Se ajusta a centavos impares (nunca .00 / .25 / .50 / .75).

Endpoints:
    GET /health
    GET /api/grupos                 ambos grupos
    GET /api/grupo/<capi|cliente2>  un grupo  (acepta ?monto=50 para simular)
    GET /api/tanque?monto=50        simula la fórmula
Token opcional: ?key=... o cabecera X-Api-Key (si API_KEY está definido).
"""
import base64
import hashlib
import json
import os
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from flask import Flask, jsonify, request

SID = os.environ["TWILIO_ACCOUNT_SID"]
TOKEN = os.environ["TWILIO_AUTH_TOKEN"]
AUTH = "Basic " + base64.b64encode(f"{SID}:{TOKEN}".encode()).decode()
DATA = os.environ.get("DATA_DIR", "/data")
os.makedirs(DATA, exist_ok=True)

IVA = float(os.environ.get("IVA", "0.16"))                  # impuesto al pago
SALIDA = float(os.environ.get("SALIDA", "0.03"))            # salida de divisas
MARGEN = float(os.environ.get("MARGEN", "2"))               # piso: el doble del saldo
EXTRA_MAX = float(os.environ.get("EXTRA_MAX", "0.15"))      # extra variable arriba del piso
API_KEY = os.environ.get("API_KEY", "")
TZ_EC = timezone(timedelta(hours=-5))

CLIENTE2 = {"waha1.2", "waha1.1", "waha.1", "waha8x", "waha106"}

app = Flask(__name__)
_cache = {"t": 0.0, "d": None}
_lock = threading.Lock()


def api(url):
    r = urllib.request.Request(url)
    r.add_header("Authorization", AUTH)
    return json.loads(urllib.request.urlopen(r, timeout=90).read().decode())


def extra(semilla):
    """Extra variable entre 1% y EXTRA_MAX, estable por monto."""
    h = int(hashlib.sha256(str(semilla).encode()).hexdigest()[:8], 16)
    return 0.01 + (h % 1000) / 1000.0 * (EXTRA_MAX - 0.01)


def tanque(monto, semilla=None):
    """Fórmula completa para un monto que entra a Twilio."""
    x = float(monto)
    iva = round(x * IVA, 2)
    salida = round(x * SALIDA, 2)
    desembolso = round(x + iva + salida, 2)
    e = extra(semilla if semilla is not None else monto)
    precio = x * MARGEN * (1 + e)   # piso: el doble del saldo, más el extra
    centavos = int(round((precio - int(precio)) * 100)) % 100
    if centavos in (0, 25, 50, 75):
        precio += 0.03
    precio = round(precio, 2)
    return {
        "a_twilio": round(x, 2),
        "iva": iva,
        "salida_divisas": salida,
        "te_cuesta": desembolso,
        "extra_pct": round(e * 100, 2),
        "precio_cliente": precio,
        "ganancia": round(precio - desembolso, 2),
        "ganancia_pct": round(100 * (precio - desembolso) / desembolso, 2) if desembolso else 0,
        "veces_sobre_saldo": round(precio / x, 3) if x else 0,
    }


def contar(numero, desde, hasta):
    url = ("https://api.twilio.com/2010-04-01/Accounts/%s/Messages.json"
           "?From=%s&DateSent%%3E=%s&DateSent%%3C=%s&PageSize=1000"
           % (SID, urllib.parse.quote(numero), desde, hasta))
    total, fallidos, p = 0, 0, 0
    while url and p < 12:
        d = api(url)
        for m in d.get("messages", []):
            total += 1
            if m.get("status") in ("failed", "undelivered"):
                fallidos += 1
        nxt = d.get("next_page_uri")
        url = ("https://api.twilio.com" + nxt) if nxt and nxt.startswith("/") else nxt
        p += 1
    return total, fallidos


def recolectar():
    ahora = datetime.now(timezone.utc).astimezone(TZ_EC)
    ini = ahora.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    desde = ini.strftime("%Y-%m-%dT%H:%M:%SZ")
    hasta = ahora.strftime("%Y-%m-%dT%H:%M:%SZ")

    grupos = {"capi": {"grupo": "capi", "nombre": "Capi", "subcuentas": [], "numeros": [],
                       "costo_mes": 0.0, "mensajes": 0},
              "cliente2": {"grupo": "cliente2", "nombre": "Cliente 2", "subcuentas": [],
                           "numeros": [], "costo_mes": 0.0, "mensajes": 0}}

    for c in api("https://api.twilio.com/2010-04-01/Accounts.json?PageSize=100").get("accounts", []):
        csid, nombre = c["sid"], (c.get("friendly_name") or "sin nombre")
        g = grupos["cliente2" if nombre in CLIENTE2 else "capi"]
        uso = api("https://api.twilio.com/2010-04-01/Accounts/%s/Usage/Records/Monthly.json"
                  "?StartDate=%s&PageSize=100" % (csid, ini.date().isoformat())).get("usage_records", [])
        costo = round(sum(float(u.get("price") or 0) for u in uso), 4)
        msgs = sum(int(float(u.get("count") or 0)) for u in uso
                   if u.get("category") in ("channels-messaging",
                                            "channels-whatsapp-template-marketing", "sms", "mms"))
        try:
            nums = api("https://api.twilio.com/2010-04-01/Accounts/%s/IncomingPhoneNumbers.json"
                       "?PageSize=50" % csid).get("incoming_phone_numbers", [])
        except Exception:
            nums = []
        vols = []
        for n in nums:
            tel = n["phone_number"]
            env, fall = contar(tel, desde, hasta)
            vols.append({"numero": tel, "enviados": env, "fallidos": fall})
        total_env = sum(v["enviados"] for v in vols) or 0
        for v in vols:
            parte = (v["enviados"] / total_env) if total_env else (1 / len(vols) if vols else 0)
            v["costo_mes"] = round(costo * parte, 4)
            v["subcuenta"] = nombre
            g["numeros"].append(v)
        g["costo_mes"] += costo
        g["mensajes"] += msgs
        g["subcuentas"].append({"nombre": nombre, "costo_mes": costo, "mensajes": msgs,
                                "numeros": [v["numero"] for v in vols]})

    for g in grupos.values():
        g["costo_mes"] = round(g["costo_mes"], 2)
        g["numeros"].sort(key=lambda x: -x["costo_mes"])
        g["subcuentas"].sort(key=lambda x: -x["costo_mes"])
        g["tanque_sobre_consumo"] = tanque(g["costo_mes"], g["grupo"]) if g["costo_mes"] else None
    return {"actualizado": ahora.strftime("%Y-%m-%d %H:%M"), "desde": ini.date().isoformat(),
            "regla": {"iva": IVA, "salida_divisas": SALIDA, "margen_piso": MARGEN,
                      "extra_max": EXTRA_MAX},
            "grupos": grupos}


def datos(force=False):
    with _lock:
        if force or not _cache["d"] or time.time() - _cache["t"] > 600:
            _cache["d"] = recolectar()
            _cache["t"] = time.time()
        return _cache["d"]


def autorizado():
    if not API_KEY:
        return True
    return request.args.get("key") == API_KEY or request.headers.get("X-Api-Key") == API_KEY


@app.route("/health")
def health():
    return jsonify({"ok": True})


@app.route("/")
def raiz():
    return jsonify({"api": "consumo twilio", "endpoints":
                    ["/api/grupos", "/api/grupo/capi", "/api/grupo/cliente2", "/api/tanque?monto=50"]})


@app.route("/api/grupos")
def grupos():
    if not autorizado():
        return jsonify({"error": "no autorizado"}), 401
    return jsonify(datos())


@app.route("/api/grupo/<nombre>")
def grupo(nombre):
    if not autorizado():
        return jsonify({"error": "no autorizado"}), 401
    d = datos(force=request.args.get("force") == "1")
    if nombre not in d["grupos"]:
        return jsonify({"error": "grupo desconocido", "validos": list(d["grupos"])}), 404
    salida = dict(d["grupos"][nombre])
    monto = request.args.get("monto")
    if monto:
        salida["simulacion"] = tanque(monto)
    return jsonify(salida)


@app.route("/api/tanque")
def api_tanque():
    if not autorizado():
        return jsonify({"error": "no autorizado"}), 401
    return jsonify(tanque(request.args.get("monto", "50")))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
