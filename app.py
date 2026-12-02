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
API_KEY = os.environ.get("API_KEY", "")          # protege las lecturas (opcional)
WRITE_KEY = os.environ.get("WRITE_KEY", "")      # obligatoria para registrar recargas
TZ_EC = timezone(timedelta(hours=-5))

CLIENTE2 = {"waha1.2", "waha1.1", "waha.1", "waha8x", "waha106"}


def ruta_recargas():
    return os.path.join(DATA, "recargas.json")


def leer_recargas():
    try:
        return json.load(open(ruta_recargas()))
    except Exception:
        return []


def guardar_recargas(lista):
    tmp = ruta_recargas() + ".tmp"
    json.dump(lista, open(tmp, "w"), ensure_ascii=False, indent=2)
    os.replace(tmp, ruta_recargas())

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

    recargas_prev = leer_recargas()
    base_sid = {}
    if recargas_prev:
        for r in recargas_prev:
            if r.get("base_sids"):
                base_sid = r["base_sids"]
                break

    for c in api("https://api.twilio.com/2010-04-01/Accounts.json?PageSize=100").get("accounts", []):
        csid, nombre = c["sid"], (c.get("friendly_name") or "sin nombre")
        g = grupos["cliente2" if nombre in CLIENTE2 else "capi"]
        uso = api("https://api.twilio.com/2010-04-01/Accounts/%s/Usage/Records/Monthly.json"
                  "?StartDate=%s&PageSize=100" % (csid, ini.date().isoformat())).get("usage_records", [])
        bruto = round(sum(float(u.get("price") or 0) for u in uso), 4)
        costo = round(max(0.0, bruto - float(base_sid.get(csid, 0) or 0)), 4)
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
            v["costo_pagar"] = round(v["costo_mes"] * MARGEN, 2) if v["costo_mes"] else 0.0
            v["subcuenta"] = nombre
            g["numeros"].append(v)
        g["costo_mes"] += costo
        g["costo_bruto"] = g.get("costo_bruto", 0.0) + bruto
        g["mensajes"] += msgs
        g["subcuentas"].append({"nombre": nombre, "costo_mes": costo, "mensajes": msgs,
                                "numeros": [v["numero"] for v in vols]})

    for g in grupos.values():
        g["costo_mes"] = round(g["costo_mes"], 2)
        g["numeros"].sort(key=lambda x: -x["costo_mes"])
        g["subcuentas"].sort(key=lambda x: -x["costo_mes"])
        g["tanque_sobre_consumo"] = tanque(g["costo_mes"], g["grupo"]) if g["costo_mes"] else None
    # ---- caja compartida: una sola recarga en Twilio sirve para todos ----
    recargas = leer_recargas()
    try:
        saldo_twilio = float(api("https://api.twilio.com/2010-04-01/Accounts/%s/Balance.json" % SID)["balance"])
    except Exception:
        saldo_twilio = None
    cargado = round(sum(float(r.get("monto") or 0) for r in recargas), 2)
    desp = tanque(cargado) if cargado else None
    # Consumo real = lo que falta del saldo cargado (fuente: balance de Twilio)
    if saldo_twilio is not None and cargado:
        consumo_total = round(max(0.0, cargado - saldo_twilio), 2)
    else:
        consumo_total = round(sum(g["costo_mes"] for g in grupos.values()), 2)
    for g in grupos.values():
        base_uso = sum(x.get("costo_bruto", 0.0) for x in grupos.values()) or sum(x["costo_mes"] for x in grupos.values())
        propor = g.get("costo_bruto", 0.0) or g["costo_mes"]
        parte = (propor / base_uso) if base_uso else 0
        g["parte_consumo_pct"] = round(100 * parte, 2)
        g["a_cobrar"] = tanque(round(consumo_total * parte, 2), g["grupo"])["precio_cliente"] if consumo_total and parte else 0.0

    caja = {
        "cargado_a_twilio": cargado,
        "impuestos_de_esa_carga": {"iva": desp["iva"], "salida": desp["salida_divisas"]} if desp else {"iva": 0, "salida": 0},
        "te_costo_la_carga": desp["te_cuesta"] if desp else 0.0,
        "consumo_total": consumo_total,
        "saldo_real_en_twilio": saldo_twilio if saldo_twilio is not None else round(cargado - consumo_total, 2),
        "total_a_cobrar": round(sum(g["a_cobrar"] for g in grupos.values()), 2),
        "recargas": len(recargas),
        "reparto": "el consumo de cada grupo sale de sus subcuentas; los impuestos se recuperan en el precio",
    }

    return {"caja": caja, "actualizado": ahora.strftime("%Y-%m-%d %H:%M"), "desde": ini.date().isoformat(),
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


def autorizado_escritura():
    if not WRITE_KEY:
        return False
    return (request.args.get("key") == WRITE_KEY
            or request.headers.get("X-Api-Key") == WRITE_KEY
            or request.headers.get("X-Write-Key") == WRITE_KEY)


@app.route("/health")
def health():
    return jsonify({"ok": True})


@app.route("/")
def raiz():
    return jsonify({"api": "consumo twilio", "endpoints":
                    ["/api/grupos", "/api/grupo/capi", "/api/grupo/cliente2",
                     "/api/tanque?monto=50"]})


@app.route("/api/grupos")
def grupos():
    if not autorizado():
        return jsonify({"error": "no autorizado"}), 401
    d = datos()
    return jsonify({"actualizado": d["actualizado"],
                    "grupos": {k: vista_publica(g) for k, g in d["grupos"].items()}})


@app.route("/api/grupo/<nombre>")
def grupo(nombre):
    if not autorizado():
        return jsonify({"error": "no autorizado"}), 401
    d = datos(force=request.args.get("force") == "1")
    if nombre not in d["grupos"]:
        return jsonify({"error": "grupo desconocido", "validos": list(d["grupos"])}), 404
    salida = vista_publica(d["grupos"][nombre])
    monto = request.args.get("monto")
    if monto:
        salida["simulacion"] = tanque(monto)
    return jsonify(salida)


def vista_publica(g):
    """Lo que puede ver el cliente: su consumo y lo que le toca pagar. Nada de la caja."""
    return {"grupo": g["grupo"], "nombre": g["nombre"], "mensajes": g["mensajes"],
            "consumo_a_pagar": g["a_cobrar"],
            "numeros": [{"numero": n["numero"], "mensajes": n["enviados"],
                         "fallidos": n["fallidos"], "consumo_a_pagar": n["costo_pagar"]}
                        for n in g["numeros"]]}


@app.route("/api/caja")
def api_caja():
    if not autorizado_escritura():   # la caja es interna: solo con la clave de escritura
        return jsonify({"error": "no autorizado"}), 401
    d = datos(force=request.args.get("force") == "1")
    return jsonify({"caja": d["caja"],
                    "grupos": {k: {"nombre": g["nombre"], "consumo_mes": g["costo_mes"],
                                   "parte_pct": g["parte_consumo_pct"],
                                   "a_cobrar": g["a_cobrar"]} for k, g in d["grupos"].items()},
                    "actualizado": d["actualizado"], "desde": d["desde"]})


@app.route("/api/recarga", methods=["POST"])
def api_recarga():
    if not autorizado_escritura():
        return jsonify({"error": "no autorizado"}), 401
    cuerpo = request.get_json(silent=True) or request.form
    monto = float(cuerpo.get("monto", 0) or 0)
    if monto <= 0:
        return jsonify({"error": "monto inválido"}), 400
    # congelar el consumo acumulado de cada subcuenta: lo que venga después es lo que se cobra
    base_sids = {}
    for c in api("https://api.twilio.com/2010-04-01/Accounts.json?PageSize=100").get("accounts", []):
        inicio = datetime.now(timezone.utc).astimezone(TZ_EC).replace(day=1, hour=0, minute=0,
                                                                    second=0, microsecond=0)
        uso = api("https://api.twilio.com/2010-04-01/Accounts/%s/Usage/Records/Monthly.json"
                  "?StartDate=%s&PageSize=100" % (c["sid"], inicio.date().isoformat())).get("usage_records", [])
        base_sids[c["sid"]] = round(sum(float(u.get("price") or 0) for u in uso), 4)
    lista = leer_recargas()
    lista.append({"fecha": datetime.now(TZ_EC).strftime("%Y-%m-%d %H:%M"),
                  "monto": monto, "nota": cuerpo.get("nota", ""), "base_sids": base_sids})
    guardar_recargas(lista)
    _cache["t"] = 0.0
    return jsonify({"ok": True, "cargado_a_twilio": round(sum(float(r["monto"]) for r in lista), 2)})


@app.route("/api/recarga/anular", methods=["POST"])
def anular_recarga():
    """Quita la última recarga registrada (corrige un monto mal cargado)."""
    if not autorizado_escritura():
        return jsonify({"error": "no autorizado"}), 401
    lista = leer_recargas()
    if not lista:
        return jsonify({"error": "no hay recargas"}), 404
    quitada = lista.pop()
    guardar_recargas(lista)
    _cache["t"] = 0.0
    return jsonify({"ok": True, "anulada": quitada.get("monto"),
                    "cargado_a_twilio": round(sum(float(r["monto"]) for r in lista), 2)})


@app.route("/api/recargas")
def api_recargas():
    if not autorizado():
        return jsonify({"error": "no autorizado"}), 401
    return jsonify({"recargas": leer_recargas()})


@app.route("/api/tanque")
def api_tanque():
    if not autorizado():
        return jsonify({"error": "no autorizado"}), 401
    return jsonify(tanque(request.args.get("monto", "50")))


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
