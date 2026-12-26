"""
Monitor Catawiki -> Discord (Railway).
Alertas: lotes nuevos + MOTOR DE OPORTUNIDADES (rentables, cierre <=24h,
sin reserva o puja baja vs estimacion, marcas reconocidas, estado nuevo).
Links: lote, eBay busqueda y eBay vendidos.
"""
import json, os, re, time, random
from datetime import datetime, timezone, timedelta
try:
    from zoneinfo import ZoneInfo
    MADRID = ZoneInfo("Europe/Madrid")
except Exception:
    MADRID = timezone(timedelta(hours=1))
import requests
from curl_cffi import requests as cffi_requests
from bs4 import BeautifulSoup
from urllib.parse import quote

BASE = "https://www.catawiki.com"
STATE = "/data/state.json" if os.path.isdir("/data") else "state.json"
INTERVALO = int(os.getenv("INTERVALO_SEGUNDOS", "300"))

FEEDS = [
    "https://www.catawiki.com/es/c/299-relojes-de-pulsera-plumas-boligrafos-y-encendedores",
    "https://www.catawiki.com/es/c/714-joyeria-y-piedras-preciosas",
    "https://www.catawiki.com/es/c/721-moda",
    "https://www.catawiki.com/es/x/725411-louis-vuitton-moda-joyeria-y-relojes",
    "https://www.catawiki.com/es/x/725407-hermes-moda-joyeria-y-relojes",
    "https://www.catawiki.com/es/x/725409-cartier-moda-joyeria-y-relojes",
    "https://www.catawiki.com/es/x/1347-relojes-rolex",
    "https://www.catawiki.com/es/x/1331-relojes-omega",
]
MARCAS = ["Rolex", "Omega", "Cartier", "Patek Philippe", "Audemars Piguet",
          "Jaeger-LeCoultre", "IWC", "Breitling", "Tudor", "Vacheron",
          "Louis Vuitton", "Hermès", "Chanel", "Dior", "Gucci", "Prada",
          "Van Cleef", "Tiffany", "Bulgari", "Bvlgari", "Chopard",
          "Air Jordan", "Nike", "Yeezy", "Balenciaga", "Dolce & Gabbana",
          "Versace", "Fendi", "Celine", "Loewe", "Bottega Veneta", "Miu Miu"]
NUEVO_PALABRAS = ["nuevo con etiquetas", "nuevo y sin usar", "nuevo sin usar",
                  "nuevo con caja", "nuevo", "sin usar", "mint", "np"]
UMBRAL = 50
MAX_AVISOS = 8
FIN_HORAS = 24          # ventana de "a punto de acabar"
RATIO_CHOLLO = 0.6      # puja < 60% de la estimacion baja = chollo
PALABRAS = ["certificado", "IGI", "GIA", "PSA", "edición limitada", "limited edition"]

PROXIES = None

# ---------------- utilidades ----------------
def obtener(s, url, reintentos=3):
    for i in range(reintentos):
        try:
            r = s.get(url, timeout=90, proxies=PROXIES)
            if r.status_code in (403, 503):
                print(f"[{r.status_code}] {url} (intento {i+1})")
                time.sleep(15 * (i + 1))
                continue
            r.raise_for_status()
            return r
        except Exception as ex:
            print(f"[red] {url}: {ex}")
            time.sleep(15)
    return None

def cargar():
    if os.path.exists(STATE):
        try:
            return json.load(open(STATE, encoding="utf-8"))
        except Exception:
            return {"lotes": {}}
    return {"lotes": {}}

def guardar(st):
    json.dump(st, open(STATE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

def limpiar(st, dias=14):
    ahora = time.time()
    st["lotes"] = {k: v for k, v in st["lotes"].items()
                   if ahora - v.get("visto", ahora) < dias * 86400}

def _precio(nodo, valor):
    if isinstance(valor, (int, float)) and any("cent" in str(k).lower() for k in nodo):
        return valor / 100.0
    return float(valor or 0)

def _estimacion(nodo):
    """Busca la estimacion del experto en las claves tipicas del JSON."""
    claves = ["estimateFrom", "estimate", "priceEstimateFrom", "estimatedFrom"]
    for c in claves:
        if c in nodo:
            v = nodo[c]
            if isinstance(v, dict):
                v = v.get("amount", v.get("value", 0))
            e = _precio(nodo, v)
            if e > 0:
                return e
    return None

def _walk(node, lots):
    if isinstance(node, dict):
        if ("lotId" in node or "id" in node) and ("title" in node or "currentBid" in node):
            lid = str(node.get("lotId") or node.get("id") or "")
            if lid.isdigit():
                bid = node.get("currentBid")
                amt = _precio(bid, bid.get("amount") if isinstance(bid, dict) else bid)
                lots[lid] = {
                    "titulo": (node.get("title") or f"Lote {lid}")[:250],
                    "puja": amt,
                    "estimacion": _estimacion(node),
                    "imagen": (node.get("imageUrl") or node.get("image") or
                               (node.get("imageUrls") or [None])[0]),
                    "reserva": bool(node.get("noReserve") or node.get("hasReservePrice") is False),
                    "envio": bool(node.get("freeShipping")),
                    "cierre": node.get("closingTime") or node.get("endsAt"),
                }
        for v in node.values():
            _walk(v, lots)
    elif isinstance(node, list):
        for v in node:
            _walk(v, lots)

def extraer_lotes(html):
    soup = BeautifulSoup(html, "lxml")
    lots = {}
    tag = soup.find("script", id="__NEXT_DATA__")
    if tag:
        try:
            _walk(json.loads(tag.string), lots)
        except Exception:
            pass
    if not lots:
        for a in soup.select('a[href*="/es/l/"], a[href*="/l/"]'):
            m = re.search(r"/l/(\d+)-", a.get("href", ""))
            if not m:
                continue
            text = a.get_text(" | ", strip=True)
            price = re.search(r"([\d.,]+)\s*€", text)
            img = a.find("img")
            lots[m.group(1)] = {
                "titulo": (text.split(" | ")[0] if text else f"Lote {m.group(1)}")[:250],
                "puja": float(price.group(1).replace(".", "").replace(",", ".")) if price else 0.0,
                "estimacion": None,
                "imagen": img.get("src") if img else None,
                "reserva": "sin precio de reserva" in text.lower(),
                "envio": "envío gratuito" in text.lower(),
                "cierre": None,
            }
    return lots

# ---------------- motor de oportunidades ----------------
def es_nuevo(titulo):
    t = titulo.lower()
    return any(p in t for p in NUEVO_PALABRAS)

def tiene_marca(titulo):
    t = titulo.lower()
    return any(m.lower() in t for m in MARCAS)

def ebay_links(titulo):
    q = re.sub(r"(sin precio de reserva|no reserve|env[íi]o gratuito|sin usar)", "",
               titulo, flags=re.I).strip()
    q = re.sub(r"\s+", " ", q)
    busqueda = f"https://www.ebay.es/sch/i.html?_nkw={quote(q)}"
    vendidos = f"https://www.ebay.es/sch/i.html?_nkw={quote(q)}&LH_Sold=1&LH_Complete=1"
    return busqueda, vendidos

def puntua_oportunidad(lot):
    """Puntos 0-120. None = no es candidata."""
    t = lot["titulo"]
    score = 0
    if tiene_marca(t):
        score += 30
    else:
        return None
    if lot.get("reserva"):
        score += 25
    ratio = None
    if lot.get("estimacion") and lot.get("puja", 0) > 0:
        ratio = lot["puja"] / lot["estimacion"]
        if ratio <= RATIO_CHOLLO:
            score += 30
        elif ratio <= 0.8:
            score += 15
    if es_nuevo(t):
        score += 20
    if lot.get("envio"):
        score += 10
    if any(p.lower() in t.lower() for p in PALABRAS):
        score += 5
    # filtro de rentabilidad: sin reserva o claramente por debajo de estimacion
    if not (lot.get("reserva") or (ratio is not None and ratio <= 0.8)):
        return None
    if score < 60:
        return None
    return score

def parse_cierre(raw):
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None

def buscar_oportunidades(st, webhook):
    ahora = datetime.now(timezone.utc)
    candidatas = []
    for v in st["lotes"].values():
        if v.get("avisado_oportunidad"):
            continue
        c = parse_cierre(v.get("cierre"))
        if not c:
            continue
        restante_h = (c - ahora).total_seconds() / 3600
        if not (0 < restante_h <= FIN_HORAS):
            continue
        score = puntua_oportunidad(v)
        if score:
            candidatas.append((score, restante_h, v))
    if not candidatas:
        return 0
    candidatas.sort(key=lambda x: -x[0])
    enviadas = 0
    for score, restante_h, lot in candidatas[:MAX_AVISOS]:
        lot["avisado_oportunidad"] = True
        enviar(webhook, [make_embed(lot, "oportunidad", score)])
        enviadas += 1
    guardar(st)
    return enviadas

# ---------------- discord ----------------
def enviar(webhook, embeds):
    for i in range(0, len(embeds), 10):
        r = requests.post(webhook, json={"embeds": embeds[i:i+10],
                                         "username": "Catawiki Monitor"}, timeout=30)
        if r.status_code == 429:
            time.sleep(int(r.headers.get("Retry-After", 3)))
            requests.post(webhook, json={"embeds": embeds[i:i+10]}, timeout=30)

def make_embed(lot, tipo, score=None):
    color = {"abierto": 0x2ecc71, "subida": 0xf1c40f, "cierre": 0xe74c3c,
             "oportunidad": 0xffd700}.get(tipo)
    titulo = f"[{score} pts] {lot['titulo'][:230]}" if score else lot["titulo"][:250]
    e = {"title": titulo, "url": lot["url"], "color": color,
         "footer": {"text": f"Catawiki · {tipo}"}}
    if lot.get("imagen"):
        e["image"] = {"url": lot["imagen"]}
    fields = [{"name": "Puja actual", "value": f"**{lot['puja']:,.0f} €**".replace(",", "."),
               "inline": True}]
    if lot.get("estimacion"):
        fields.append({"name": "Estimación experto",
                       "value": f"{lot['estimacion']:,.0f} €".replace(",", "."), "inline": True})
    if lot.get("reserva"):
        fields.append({"name": "Reserva", "value": "✅ Sin precio de reserva", "inline": True})
    if es_nuevo(lot["titulo"]):
        fields.append({"name": "Estado", "value": "🆕 Nuevo / casi nuevo", "inline": True})
    c = parse_cierre(lot.get("cierre"))
    if c:
        cierra = c.astimezone(MADRID).strftime("%d %b · %H:%M")
        fields.append({"name": "Cierra (España)", "value": f"⏰ {cierra}", "inline": True})
    busqueda, vendidos = ebay_links(lot["titulo"])
    fields.append({"name": "Comparar en eBay",
                   "value": f"[🔎 Buscar]({busqueda}) · [💰 Precios vendidos]({vendidos})",
                   "inline": False})
    e["fields"] = fields
    return e

# ---------------- bucle principal ----------------
def pasada(s, st, webhook):
    primera = len(st["lotes"]) == 0
    ahora = time.time()
    nuevos, subidas, ok = [], [], 0

    for url in FEEDS:
        r = obtener(s, url)
        if r is None:
            continue
        ok += 1
        for lid, lot in extraer_lotes(r.text).items():
            lot["url"] = f"{BASE}/es/l/{lid}"
            prev = st["lotes"].get(lid)
            if prev is None:
                st["lotes"][lid] = {**lot, "visto": ahora,
                                    "score": puntuar_interes(lot)}
                nuevos.append(st["lotes"][lid])
            else:
                if lot["puja"] > (prev.get("puja") or 0) and prev.get("score", 0) >= UMBRAL:
                    subidas.append(((prev.get("puja") or 0), lot))
                for k in ("puja", "titulo", "cierre", "imagen", "estimacion",
                          "reserva", "envio"):
                    if lot.get(k) is not None:
                        st["lotes"][lid][k] = lot[k]
                st["lotes"][lid]["visto"] = ahora
        time.sleep(2)

    if not primera:
        inter = sorted([l for l in nuevos if l["score"] >= UMBRAL],
                       key=lambda l: -l["score"])[:MAX_AVISOS]
        if inter:
            enviar(webhook, [make_embed(l, "abierto", l["score"]) for l in inter])
        if subidas:
            subidas.sort(key=lambda x: -(x[1]["puja"] - x[0]))
            enviar(webhook, [make_embed(l, "subida") for _, l in subidas[:5]])
        n_op = buscar_oportunidades(st, webhook)
        limpiar(st)
        guardar(st)
        print(f"[{datetime.utcnow():%H:%M}] feeds_ok={ok} nuevos={len(nuevos)} "
              f"oportunidades={n_op} siembra={'sí' if primera else 'no'}")
    else:
        limpiar(st)
        guardar(st)
        print(f"[{datetime.utcnow():%H:%M}] SIEMBRA feeds_ok={ok} "
              f"lotes_registrados={len(st['lotes'])}")

def puntuar_interes(lot):
    t = lot["titulo"].lower()
    score = 0
    if tiene_marca(lot["titulo"]):
        score += 30
    if lot.get("reserva"):
        score += 20
    if lot.get("envio"):
        score += 10
    if any(p.lower() in t for p in PALABRAS):
        score += 10
    return score

def main():
    global PROXIES
    webhook = os.environ["DISCORD_WEBHOOK"]
    st = cargar()
    proxy_host = os.getenv("PROXY_HOST")
    if proxy_host:
        _pu = f"http://{os.getenv('PROXY_USER')}:{os.getenv('PROXY_PASSWORD')}@{proxy_host}"
        PROXIES = {"http": _pu, "https": _pu}
        print(f"[proxy] activo: {proxy_host}")
    try:
        _ip = cffi_requests.get("https://api.ipify.org?format=json",
                                proxies=PROXIES, impersonate="chrome", timeout=20)
        print("[ip de salida]", _ip.text)
    except Exception as e:
        print("[ip de salida] no se pudo comprobar:", e)
    s = cffi_requests.Session(impersonate="chrome")
    while True:
        try:
            pasada(s, st, webhook)
        except Exception as ex:
            print(f"[pasada] error: {ex}")
        time.sleep(INTERVALO)

if __name__ == "__main__":
    main()
