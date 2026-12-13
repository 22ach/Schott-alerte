import json
import os
import re
import time
from pathlib import Path

import requests

# ====================== RÉGLAGES À ADAPTER ======================
SEARCHES = [
    "ショット ライダース",
    "Schott ライダース",
    "ショット レザージャケット",
    "Schott 革ジャン",
]
MAX_ITEM_YEN = 25000      # prix max de l'objet seul, en yens (filtre large)
BUDGET_CHF = 200          # prix total rendu en Suisse à ne pas dépasser
EXCLUDE = ["キッズ", "子供", "レプリカ", "ベスト"]  # mots à ignorer dans le titre
# True  = uniquement les annonces à prix fixe (aucune enchère)
# False = prix fixe + enchères qui ont un prix d'achat immédiat
FIXED_PRICE_ONLY = True

# Estimations de frais : à corriger avec tes vrais chiffres Buyee
BUYEE_FEE_YEN = 300       # frais de service par article (à vérifier)
DOMESTIC_SHIP_YEN = 800   # envoi au Japon jusqu'à l'entrepôt (variable)
INTL_SHIP_CHF = 40        # transport Japon -> Suisse pour une veste en cuir
VAT = 0.081               # TVA suisse à l'importation
FALLBACK_YEN_PER_CHF = 190  # utilisé seulement si le taux en ligne est inaccessible
# ================================================================

WEBHOOK = os.environ.get("DISCORD_WEBHOOK", "")
MANUAL = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
SEEN_FILE = Path("seen.json")
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "ja,en;q=0.8",
}


def to_int(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return int(v)
    digits = re.sub(r"[^\d]", "", str(v))
    return int(digits) if digits else None


def walk(obj, out):
    """Cherche récursivement les annonces (dictionnaires avec auctionId + title)."""
    if isinstance(obj, dict):
        if "auctionId" in obj and "title" in obj:
            out[str(obj["auctionId"])] = obj
        for v in obj.values():
            walk(v, out)
    elif isinstance(obj, list):
        for v in obj:
            walk(v, out)


def parse_items(html):
    m = re.search(
        r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
        html,
        re.S,
    )
    if not m:
        return {}
    out = {}
    walk(json.loads(m.group(1)), out)
    return out


def fetch(query):
    r = requests.get(
        "https://auctions.yahoo.co.jp/search/search",
        params={
            "p": query,
            "va": query,
            "aucmaxprice": MAX_ITEM_YEN,
            "s1": "new",
            "o1": "d",
            "n": 50,
        },
        headers=HEADERS,
        timeout=30,
    )
    print(f"[{query}] HTTP {r.status_code}")
    if r.status_code != 200:
        return {}, r.status_code
    items = parse_items(r.text)
    print(f"[{query}] {len(items)} annonces lues")
    return items, 200


def yen_per_chf():
    try:
        r = requests.get("https://open.er-api.com/v6/latest/CHF", timeout=15)
        return float(r.json()["rates"]["JPY"])
    except Exception as e:
        print("Taux en ligne indisponible, taux de secours utilisé:", e)
        return FALLBACK_YEN_PER_CHF


def landed_chf(price_yen, rate):
    base = (price_yen + BUYEE_FEE_YEN + DOMESTIC_SHIP_YEN) / rate + INTL_SHIP_CHF
    return base * (1 + VAT)


def post(payload):
    if not WEBHOOK:
        print("DISCORD_WEBHOOK manquant")
        return
    for _ in range(3):
        r = requests.post(WEBHOOK, json=payload, timeout=30)
        if r.status_code == 429:
            time.sleep(float(r.json().get("retry_after", 2)))
            continue
        break
    time.sleep(1)


def main():
    first_run = not SEEN_FILE.exists()
    seen = set(json.loads(SEEN_FILE.read_text())) if not first_run else set()
    rate = yen_per_chf()

    all_items, errors = {}, 0
    for q in SEARCHES:
        items, status = fetch(q)
        if status != 200:
            errors += 1
        all_items.update(items)
        time.sleep(3)

    new = {k: v for k, v in all_items.items() if k not in seen}
    alerts = []
    for aid, it in new.items():
        title = str(it.get("title", ""))
        buy_now = to_int(it.get("buyNowPrice"))
        fixed = bool(it.get("isFixedPrice"))
        if FIXED_PRICE_ONLY:
            buy_now = None
            if not fixed:
                continue  # on ne garde aucune enchère
        elif not buy_now and not fixed:
            continue  # enchère pure, sans prix d'achat immédiat : on ignore
        price = buy_now or to_int(it.get("price"))
        label = "Achat immédiat" if buy_now else "Prix fixe"
        if price is None or any(w in title for w in EXCLUDE):
            continue
        total = landed_chf(price, rate)
        if total <= BUDGET_CHF:
            alerts.append((total, aid, it, price, title, label))

    alerts.sort(key=lambda a: a[0])
    if first_run:
        alerts = alerts[:5]  # évite de tout envoyer au premier lancement

    for total, aid, it, price, title, label in alerts:
        embed = {
            "title": title[:250],
            "url": f"https://buyee.jp/item/yahoo/auction/{aid}",
            "description": (
                f"**Total rendu estimé : {total:.0f} CHF**\n"
                f"{label} : {price:,} ¥  (taux : {rate:.0f} ¥ pour 1 CHF)\n"
                f"Fin : {it.get('endTime', 'voir annonce')}\n"
                f"[Annonce Yahoo](https://page.auctions.yahoo.co.jp/jp/auction/{aid})"
            ),
        }
        img = it.get("imageUrl") or it.get("image")
        if isinstance(img, str) and img.startswith("http"):
            embed["thumbnail"] = {"url": img}
        post({"embeds": [embed]})

    if MANUAL:
        eligible = sum(
            1 for it in all_items.values()
            if it.get("isFixedPrice")
            or (not FIXED_PRICE_ONLY and to_int(it.get("buyNowPrice")))
        )
        post({
            "content": (
                f"✅ Test manuel : {len(all_items)} annonces lues, "
                f"{len(new)} nouvelles, {len(alerts)} alertes, "
                f"{errors} recherche(s) en erreur.\n"
                f"Dont {eligible} correspondant à ton filtre (FIXED_PRICE_ONLY = {FIXED_PRICE_ONLY})."
            )
        })

    seen.update(all_items.keys())
    SEEN_FILE.write_text(json.dumps(sorted(seen)[-5000:]))


if __name__ == "__main__":
    main()
