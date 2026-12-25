"""
Monitor de subastas Catawiki -> Discord (webhook).
Detecta lotes recién abiertos, los puntúa y avisa de los más interesantes.
Después sigue a los ya avisados: subidas de puja y cierre inminente.
"""
import json, os, re, sys, time
from datetime import datetime, timezone
import requests
from bs4 import BeautifulSoup

BASE = "https://www.catawiki.com"
STATE_FILE = "state.json"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "Accept-Language": "es-ES,es;q=0.9",
}

# ---------------- utilidades ----------------
def cargar_state():
    if os.path.exists(STATE_FILE):
        return json.load(open(STATE_FILE, encoding="utf-8"))
    return {"lotes": {}, "historial": {}}

def guardar_state(st):
    json.dump(st, open(STATE_FILE, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

def limpiar_state(st, dias=14):
    """Borra lotes viejos para que state.json no crezca sin fin."""
    ahora = time.time()
    st["lotes"] = {k: v for k, v in st["lotes"].items()
                   if ahora - v.get("visto", ahora) < dias * 86400}

# ---------------- scraping ----------------
def comprobar_acceso(response, contexto):
    if response.status_code in (401, 403, 429):
        raise SystemExit(f"[{contexto}] Catawiki HTTP {response.status_code}; acceso denegado o limitado, monitor detenido.")
    response.raise_for_status()


def sesion():
    s = requests.Session()
    s.headers.update(HEADERS)
    email, pw = os.getenv("CATAWIKI_EMAIL"), os.getenv("CATAWIKI_PASSWORD")
    if email and pw:
        try:
            from bs4 import BeautifulSoup as BS
            r = s.get(f"{BASE}/es/users/sign_in", timeout=30)
            comprobar_acceso(r, "login")
            token = (BS(r.text, "lxml").find("meta", {"name": "csrf-token"}) or {}).get("content")
            if token:
                respuesta = s.post(f"{BASE}/es/users/sign_in",
                       data={"user[email]": email, "user[password]": pw,
                             "authenticity_token": token, "commit": "Iniciar sesión"},
                       timeout=30)
                comprobar_acceso(respuesta, "login")
        except Exception as e:
            print(f"[login] no verificado ({type(e).__name__})")
    return s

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
                "imagen": img.get("src") if img else None,
                "reserva": "sin precio de reserva" in text.lower(),
                "envio": "envío gratuito" in text.lower() or "envio gratuito" in text.lower(),
            }
    return lots

def _walk(node, lots):
    if isinstance(node, dict):
        if ("lotId" in node or "id" in node) and ("title" in node or "currentBid" in node):
            lid = str(node.get("lotId") or node.get("id") or "")
            if lid.isdigit():
                bid = node.get("currentBid")
                if isinstance(bid, dict):
                    amt = bid.get("amount") or 0
                    if isinstance(amt, (int, float)) and amt > 1000:
                        amt /= 100.0
                else:
                    amt = bid or 0
                lots[lid] = {
                    "titulo": (node.get("title") or f"Lote {lid}")[:250],
                    "puja": float(amt or 0),
                    "imagen": (node.get("imageUrl") or node.get("image") or
                               (node.get("imageUrls") or [None])[0]),
                    "reserva": bool(node.get("noReserve") or
                                    node.get("hasReservePrice") is False),
                    "envio": bool(node.get("freeShipping")),
                    "cierre": node.get("closingTime") or node.get("endsAt"),
                }
        for v in node.values():
            _walk(v, lots)
    elif isinstance(node, list):
        for v in node:
            _walk(v, lots)

# ---------------- puntuación de interés ----------------
def puntuar(lot, cfg):
    t = lot["titulo"].lower()
    score = 0
    if any(m.lower() in t for m in cfg["marcas"]):
        score += 30
    if lot.get("reserva"):
        score += 20
    if lot.get("envio"):
        score += 10
    if any(p.lower() in t for p in cfg["palabras_clave"]):
        score += 10
    return score

# ---------------- Discord webhook ----------------
def enviar(webhook, embeds):
    r = requests.post(webhook, json={"embeds": embeds[:10], "username": "Catawiki Monitor"},
                      timeout=30)
    if r.status_code == 429:
        time.sleep(int(r.headers.get("Retry-After", 3)))
        r = requests.post(webhook, json={"embeds": embeds[:10]}, timeout=30)
    if not 200 <= r.status_code < 300:
        raise SystemExit(f"Discord HTTP {r.status_code}: avisos no confirmados.")

def make_embed(lot, tipo, score=None):
    color = {"abierto": 0x2ecc71, "subida": 0xf1c40f, "cierre": 0xe74c3c}.get(tipo, 0x95a5a6)
    e = {"title": lot["titulo"][:250], "url": lot["url"], "color": color,
         "footer": {"text": f"Catawiki · {tipo}"}}
    if score is not None:
        e["title"] = f"[{score} pts] {lot['titulo'][:230]}"
    if lot.get("imagen"):
        e["image"] = {"url": lot["imagen"]}
    fields = [{"name": "Puja", "value": f"**{lot['puja']:,.0f} €**".replace(",", "."), "inline": True}]
    if lot.get("reserva"):
        fields.append({"name": "Reserva", "value": "Sin precio de reserva", "inline": True})
    if lot.get("envio"):
        fields.append({"name": "Envío", "value": "Gratuito", "inline": True})
    if lot.get("cierre"):
        fields.append({"name": "Cierre", "value": str(lot["cierre"])[:16], "inline": True})
    e["fields"] = fields
    return e

# ---------------- main ----------------
def run():
    cfg = json.load(open("config.json", encoding="utf-8"))
    webhook = os.environ.get("DISCORD_WEBHOOK")
    if not webhook:
        raise SystemExit("Falta el secret DISCORD_WEBHOOK.")
    st = cargar_state()
    s = sesion()
    ahora = time.time()
    nuevos, subidas, por_cerrar = [], [], []
    feeds_ok = 0
    lotes_leidos = 0

    for url in cfg["feeds"]:
        try:
            r = s.get(url, timeout=30)
            comprobar_acceso(r, "feed")
        except Exception as ex:
            print(f"[feed] {url}: {type(ex).__name__}")
            continue
        lotes = extraer_lotes(r.text)
        feeds_ok += 1
        lotes_leidos += len(lotes)
        for lid, lot in lotes.items():
            lot["url"] = f"{BASE}/es/l/{lid}"
            prev = st["lotes"].get(lid)
            if prev is None:
                st["lotes"][lid] = {**lot, "visto": ahora, "score": puntuar(lot, cfg)}
                nuevos.append(st["lotes"][lid])
            else:
                lot["score"] = prev.get("score", 0)
                if cfg["avisar_subidas"] and lot["puja"] > (prev.get("puja") or 0) \
                        and lot["score"] >= cfg["umbral_interes"]:
                    subidas.append((prev.get("puja") or 0, lot))
                st["lotes"][lid].update({k: lot.get(k, prev.get(k)) for k in
                                         ("puja", "titulo", "cierre", "imagen")})
                st["lotes"][lid]["visto"] = ahora
        time.sleep(1.5)

    if feeds_ok == 0:
        raise SystemExit("No se pudo leer ninguna categoría; no hay datos verificados.")
    if lotes_leidos == 0:
        raise SystemExit("No se pudieron verificar lotes; revisar el acceso o el formato de la fuente.")
    if feeds_ok < len(cfg["feeds"]):
        print(f"[feed] Cobertura parcial: {feeds_ok}/{len(cfg['feeds'])} categorías.")

    # 1) Lotes recién abiertos, solo los interesantes, ordenados por nota
    interesantes = sorted([l for l in nuevos if l["score"] >= cfg["umbral_interes"]],
                          key=lambda l: -l["score"])[:cfg["max_avisos_por_pasada"]]
    if interesantes:
        enviar(webhook, [make_embed(l, "abierto", l["score"]) for l in interesantes])

    # 2) Subidas de puja en lotes que ya avisamos
    if subidas:
        subidas.sort(key=lambda x: -(x[1]["puja"] - x[0]))
        enviar(webhook, [make_embed(l, "subida") for _, l in subidas[:5]])

    # 3) Cierre inminente (info que Catawiki ponga en el JSON)
    for lid, v in st["lotes"].items():
        c = v.get("cierre")
        if c and not v.get("avisado_cierre"):
            try:
                dt = datetime.fromisoformat(str(c).replace("Z", "+00:00"))
                restante = (dt - datetime.now(timezone.utc)).total_seconds()
                if 0 < restante <= cfg["avisar_cierre_min"] * 60 and v["score"] >= cfg["umbral_interes"]:
                    por_cerrar.append(v)
                    v["avisado_cierre"] = True
            except Exception:
                pass
    if por_cerrar:
        enviar(webhook, [make_embed(l, "cierre") for l in por_cerrar[:5]])

    limpiar_state(st)
    guardar_state(st)
    print(f"OK: {len(nuevos)} nuevos, {len(interesantes)} interesantes avisados, "
          f"{len(subidas)} subidas, {len(por_cerrar)} cierres.")

if __name__ == "__main__":
    run()
