"""Monitor público Catawiki → Discord. Un worker, sin cuentas ni pujas automáticas."""
import json
import math
import os
import re
import time
from datetime import datetime, timezone
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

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
          "Air Jordan", "Nike", "Yeezy", "Balenciaga"]
PALABRAS = ["certificado", "IGI", "GIA", "nuevo con etiquetas", "NUEVO",
            "edición limitada", "limited edition", "PSA", "sin precio de reserva"]
UMBRAL = 50
MAX_AVISOS = 8
AVISAR_CIERRE_MIN = 120
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
}


def cargar():
    try:
        with open(STATE, encoding="utf-8") as f:
            st = json.load(f)
        if not isinstance(st.get("lotes"), dict):
            raise ValueError("Estado inválido")
        return st
    except FileNotFoundError:
        return {"lotes": {}}


def guardar(st):
    # Nunca reemplazar un estado válido por un fichero a medio escribir.
    with open(STATE + ".tmp", "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(STATE + ".tmp", STATE)


def _precio(bid):
    divisor = 1
    if isinstance(bid, dict):
        if (bid.get("currency") or bid.get("currencyCode") or "EUR") not in ("EUR", "€"):
            return None
        for key in ("amountInCents", "amountCents", "amount_in_cents", "cents"):
            if key in bid:
                bid, divisor = bid[key], 100
                break
        else:
            bid = bid.get("amount", bid.get("value"))
    if isinstance(bid, bool):
        return None
    if isinstance(bid, str):
        bid = "".join(bid.replace("€", "").split())
        if "," in bid:
            bid = bid.replace(".", "").replace(",", ".")
        elif re.fullmatch(r"\d{1,3}(?:\.\d{3})+", bid):
            bid = bid.replace(".", "")
    try:
        amount = float(bid) / divisor
        return amount if math.isfinite(amount) and amount >= 0 else None
    except (ValueError, TypeError, OverflowError):
        return None


def _fecha(value):
    """Solo fechas con zona horaria o tiempo Unix en segundos/milisegundos."""
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)) or str(value).isdigit():
            ts = float(value)
            if ts >= 1e12:
                ts /= 1000
            return datetime.fromtimestamp(ts, timezone.utc).isoformat()
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if dt.tzinfo:
            return dt.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def _imagen(src):
    if isinstance(src, list):
        src = src[0] if src else None
    if isinstance(src, dict):
        src = src.get("url") or src.get("src")
    if isinstance(src, str) and src.startswith(("https://", "http://", "/")):
        url = urljoin(BASE, src)
        if len(url) <= 2048 and urlsplit(url).hostname:
            return url


def _unir(lots, lid, lot):
    """Combina los datos del JSON, las tarjetas HTML y las fuentes coincidentes."""
    if lid not in lots:
        lots[lid] = lot
        return
    prev = lots[lid]
    for key in ("imagen", "cierre", "puja"):
        if prev.get(key) is None:
            prev[key] = lot.get(key)
    for key in ("envio", "reserva"):
        prev[key] = prev[key] or lot[key]
    if prev["titulo"] == f"Lote {lid}":
        prev["titulo"] = lot["titulo"]
    if lot.get("url"):
        prev["url"] = lot["url"]


def _walk(node, lots):
    if isinstance(node, dict):
        lid = str(node.get("lotId") or node.get("lot_id") or node.get("id") or "")
        # Un id y un título también podrían corresponder a una categoría.
        if lid.isdigit() and any(k in node for k in (
                "lotId", "lot_id", "currentBid", "current_bid", "closingTime", "endsAt", "biddingEndTime")):
            title = node.get("title") or node.get("name")
            if isinstance(title, str) and title.strip() and not node.get("isClosed"):
                _unir(lots, lid, {
                    "titulo": title.strip()[:250],
                    "puja": _precio(node.get("currentBid", node.get("current_bid"))),
                    "imagen": _imagen(node.get("imageUrl") or node.get("image") or node.get("imageUrls")),
                    "reserva": node.get("noReserve") is True or node.get("hasReservePrice") is False,
                    "envio": node.get("freeShipping") is True,
                    "cierre": _fecha(node.get("closingTime") or node.get("endsAt")
                                     or node.get("biddingEndTime") or node.get("end_time")),
                })
        for child in node.values():
            _walk(child, lots)
    elif isinstance(node, list):
        for child in node:
            _walk(child, lots)


def extraer_lotes(html):
    soup = BeautifulSoup(html, "lxml")
    lots = {}
    for script in soup.select('script#__NEXT_DATA__, script[type="application/json"]'):
        try:
            _walk(json.loads(script.string or ""), lots)
        except (ValueError, RecursionError):
            continue

    for a in soup.select('a[href*="/l/"]'):
        m = re.search(r"/l/(\d+)(-[^/?#\s]*)?(?=[/?#]|$)", a["href"])
        if not m:
            continue
        lid = m.group(1)
        txt = " ".join(a.stripped_strings)
        if re.search(r"\b(vendido por|subasta finalizada|lote cerrado)\b", txt, re.I):
            lots.pop(lid, None)
            continue
        img = a.find("img")
        title = re.split(r"puja (?:actual|inicial)|quedan? \d|(?:\d[\d.,]*\s*€|€\s*\d)", txt, 1, re.I)[0]
        title = re.sub(r"^(?:env[ií]o gratuito|sin precio de reserva)\s*", "", title, flags=re.I)
        title = title.strip(" |–-") or a.get("title") or (img and img.get("alt")) or f"Lote {lid}"
        price = re.search(r"puja actual\s*:?\s*(?:€\s*([\d.,]+)|([\d.,]+)\s*€)", txt, re.I)
        if not price and not re.search(r"puja inicial|estimaci[oó]n|precio de venta|comprar ahora", txt, re.I):
            price = re.search(r"(?:€\s*([\d.,]+)|([\d.,]+)\s*€)", txt)
        when = a.select_one("time[datetime]")
        _unir(lots, lid, {
            "url": BASE + "/es" + m.group(0),
            "titulo": title[:250],
            "puja": _precio(price.group(1) or price.group(2)) if price else None,
            "imagen": _imagen(img.get("data-src") or img.get("src")) if img else None,
            "reserva": "sin precio de reserva" in txt.lower(),
            "envio": bool(re.search(r"env[ií]o gratuito", txt, re.I)),
            "cierre": _fecha(when["datetime"] if when else a.get("data-end-time")),
        })
    return lots


def puntuar(lot):
    t = lot["titulo"].lower()
    score = 30 if any(m.lower() in t for m in MARCAS) else 0
    if lot.get("reserva"):
        score += 20
    if lot.get("envio"):
        score += 10
    if any(p.lower() in t for p in PALABRAS):
        score += 10
    return score


def make_embed(lot, tipo, score=None):
    color = {"abierto": 0x2ecc71, "subida": 0xf1c40f, "cierre": 0xe74c3c}[tipo]
    titulo = f"[{score} pts] {lot['titulo'][:230]}" if score else lot["titulo"][:250]
    e = {"title": titulo, "url": lot["url"], "color": color,
         "footer": {"text": f"Catawiki · {tipo}"}}
    if lot.get("imagen"):
        e["image"] = {"url": lot["imagen"]}
    amount = lot.get("puja")
    value = "No disponible"
    if amount is not None:
        fmt = f"{amount:,.2f}".removesuffix(".00").translate(str.maketrans(",.", ".,"))
        value = f"**{fmt} €**"
    fields = [{"name": "Puja", "value": value, "inline": True}]
    if lot.get("reserva"):
        fields.append({"name": "Reserva", "value": "Sin precio de reserva", "inline": True})
    if lot.get("envio"):
        fields.append({"name": "Envío", "value": "Gratuito", "inline": True})
    if lot.get("cierre"):
        ts = int(datetime.fromisoformat(lot["cierre"]).timestamp())
        fields.append({"name": "Cierre", "value": f"<t:{ts}:f> · <t:{ts}:R>", "inline": True})
    e["fields"] = fields
    return e


def enviar(webhook, embeds):
    """Un grupo de hasta 8 embeds. Nunca registrar la URL ni el texto de excepciones."""
    payload = {"embeds": embeds, "username": "Catawiki Monitor", "allowed_mentions": {"parse": []}}
    try:
        for attempt in range(2):
            r = requests.post(webhook, params={"wait": "true"}, json=payload,
                              timeout=30, allow_redirects=False)
            if r.status_code == 429 and attempt == 0:
                delay = float(r.headers.get("Retry-After") or r.json().get("retry_after", 3))
                if 0 <= delay <= 60:
                    time.sleep(delay + 0.1)
                    continue
            if 200 <= r.status_code < 300:
                return True
            print(f"[discord] HTTP {r.status_code} grupo pendiente", flush=True)
            return False
    except (requests.RequestException, ValueError, TypeError) as ex:
        print(f"[discord] {type(ex).__name__} grupo pendiente", flush=True)
    return False


def leer_fuentes(s):
    lots = {}
    ok = con_lotes = bloqueos = 0
    for i, url in enumerate(FEEDS):
        if i:
            time.sleep(2)
        try:
            r = s.get(url, timeout=30)
            if r.status_code in (401, 403, 429):
                print(f"[{r.status_code}] {url}", flush=True)
                bloqueos += 1
                if r.status_code == 429:
                    break
                continue
            r.raise_for_status()
            ok += 1
            batch = extraer_lotes(r.text)
            if not batch:
                print(f"[feed] sin lotes {url}", flush=True)
                continue
            con_lotes += 1
            for lid, lot in batch.items():
                _unir(lots, lid, lot)
        except (requests.RequestException, ValueError, TypeError, RecursionError) as ex:
            print(f"[feed] {url} {type(ex).__name__} HTTP={getattr(getattr(ex, 'response', None), 'status_code', '-')}",
                  flush=True)
    return lots, ok, con_lotes, bloqueos


def pasada(s, st, webhook):
    lots, ok, con_lotes, bloqueos = leer_fuentes(s)
    ahora = time.time()
    memoria = st["lotes"]
    primera = not memoria
    nuevos, subidas = [], []
    vencidos = set()
    for lid, lot in lots.items():
        prev = memoria.get(lid)
        lot.setdefault("url", f"{BASE}/es/l/{lid}")
        if prev:
            for k in ("puja", "imagen", "cierre", "avisado_cierre", "pendiente"):
                if lot.get(k) is None and k in prev:
                    lot[k] = prev[k]
        if lot["cierre"] and datetime.fromisoformat(lot["cierre"]).timestamp() <= ahora:
            vencidos.add(lid)
            memoria.pop(lid, None)
            continue
        lot.update(visto=ahora, score=puntuar(lot))
        memoria[lid] = lot
        if not prev:
            nuevos.append(lot)
        elif (prev.get("puja") is not None and lot["puja"] is not None
              and lot["puja"] > prev["puja"] and lot["score"] >= UMBRAL):
            subidas.append((lot["puja"] - prev["puja"], lot))

    for lid, lot in list(memoria.items()):
        if ahora - lot["visto"] >= 14 * 86400:
            del memoria[lid]

    avisos = 0
    if not primera and con_lotes:
        interesantes = sorted((l for l in nuevos if l["score"] >= UMBRAL),
                              key=lambda l: -l["score"])
        for lot in interesantes[:MAX_AVISOS]:
            lot["pendiente"] = "abierto"
        for _, lot in sorted(subidas, key=lambda x: -x[0])[:5]:
            lot.setdefault("pendiente", "subida")

        # Guardar antes de llamar a Discord y confirmar cada grupo por separado.
        guardar(st)
        usados = set()
        activos = [l for lid, l in memoria.items() if lid in lots and l["score"] >= UMBRAL]
        cierres = []
        for lot in memoria.values():
            if lot.get("cierre") and not lot.get("avisado_cierre") and lot["score"] >= UMBRAL:
                restante = datetime.fromisoformat(lot["cierre"]).timestamp() - ahora
                if 0 < restante <= AVISAR_CIERRE_MIN * 60:
                    cierres.append(lot)
        cierres.sort(key=lambda l: l["cierre"])
        for tipo, limite in (("abierto", MAX_AVISOS), ("subida", 5), ("cierre", 5)):
            grupo = cierres if tipo == "cierre" else [l for l in activos if l.get("pendiente") == tipo]
            grupo = [l for l in grupo if l["url"] not in usados][:limite]
            if not grupo:
                continue
            if not enviar(webhook, [make_embed(l, tipo, l["score"] if tipo == "abierto" else None)
                                    for l in grupo]):
                break
            for lot in grupo:
                usados.add(lot["url"])
                if tipo == "cierre":
                    lot["avisado_cierre"] = True
                else:
                    lot.pop("pendiente", None)
            avisos += len(grupo)
            guardar(st)
    else:
        guardar(st)
    activos = [l for lid, l in lots.items() if lid not in vencidos]
    print(f"[{datetime.now(timezone.utc):%H:%M}] feeds_ok={ok} nuevos={len(nuevos)} "
          f"siembra={'sí' if primera and nuevos else 'no'} feeds_con_lotes={con_lotes} "
          f"lotes={len(activos)} con_puja={sum(l['puja'] is not None for l in activos)} "
          f"con_cierre={sum(bool(l['cierre']) for l in activos)} "
          f"interesantes={sum(l['score'] >= UMBRAL for l in activos)} avisos={avisos}", flush=True)
    return bloqueos > 0 and not con_lotes


def main():
    webhook = os.environ["DISCORD_WEBHOOK"].strip()
    if not re.fullmatch(r"https://discord\.com/api/webhooks/\d+/[\w-]+", webhook):
        raise SystemExit("Formato de DISCORD_WEBHOOK incorrecto")
    print(f"[inicio] UTC intervalo={INTERVALO}s estado={STATE} fuentes={len(FEEDS)}", flush=True)
    # Consulta de metadatos de solo lectura, sin mensaje de prueba.
    try:
        r = requests.get(webhook, timeout=15, allow_redirects=False)
        print(f"[discord] consulta HTTP {r.status_code}", flush=True)
    except requests.RequestException as exc:
        print(f"[discord] consulta {type(exc).__name__}", flush=True)
    st = cargar()
    s = requests.Session()
    s.headers.update(HEADERS)
    pausa = INTERVALO
    while True:
        inicio = time.monotonic()
        try:
            bloqueado = pasada(s, st, webhook)
            pausa = min(3600, pausa * 2) if bloqueado else INTERVALO
        except Exception as exc:
            print(f"[pasada] error {type(exc).__name__}", flush=True)
        time.sleep(max(2, pausa - (time.monotonic() - inicio)))


if __name__ == "__main__":
    main()
