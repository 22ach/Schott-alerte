import json
import os
import re
import time
from collections import Counter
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

# True  = uniquement les annonces à prix fixe (aucune enchère)
# False = prix fixe + enchères qui ont un prix d'achat immédiat
FIXED_PRICE_ONLY = True

REQUIRE_VINTAGE = False      # exiger un indice « vintage » dans le titre
ALLOW_UNKNOWN_SIZE = True    # garder les annonces sans taille dans le titre (à vérifier)

# Mots qui font rejeter l'annonce (matière, état, enfants...)
EXCLUDE = [
    "キッズ", "子供", "レプリカ", "ベスト",
    "ナイロン", "ウール", "デニム", "ダウン", "フリース", "スウェット", "パーカー",
    "ジャンク", "訳あり", "難あり", "ダメージ", "破れ", "ひび割れ", "加水分解", "ボロ",
]
# Il faut au moins un de ces mots (cuir)
LEATHER = [
    "レザー", "革", "ライダース", "ホースハイド", "カウハイド",
    "シープスキン", "ラムスキン", "ステア", "leather",
]
# Il faut au moins un de ces mots si REQUIRE_VINTAGE (en minuscules)
VINTAGE = [
    "ヴィンテージ", "ビンテージ", "vintage", "usa", "米国製", "アメリカ製", "古着",
    "70s", "80s", "90s", "70年代", "80年代", "90年代",
    "ワンスター", "one star", "旧タグ", "旧ロゴ",
]
# Tailles : S, M, L européennes ~ 36 à 42 en tailles US Schott (à vérifier avec les mesures)
OK_LETTERS = {"S", "M", "L"}
BAD_LETTERS = {"XXS", "XS", "XL", "XXL", "LL", "2L", "3L"}
OK_NUMBERS = {36, 38, 40, 42}
BAD_NUMBERS = {34, 44, 46, 48}

# État : codes de Yahoo (déduits de la liste habituelle des états, à vérifier
# en comparant avec une annonce). On accepte jusqu'à « légères traces d'usure ».
CONDITION_LABELS = {
    "NEW": "Neuf",
    "USED10": "Quasi neuf",
    "USED20": "Pas de défaut notable",
    "USED40": "Légères traces d'usure",
    "USED60": "Traces d'usure ou salissures",
    "USED80": "Mauvais état",
}
ACCEPTED_CONDITIONS = {"NEW", "USED10", "USED20", "USED40"}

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

LETTER_RE = re.compile(
    r"(?<![A-Za-z0-9])(XXL|XXS|3L|2L|XL|XS|LL|S|M|L)(?![A-Za-z0-9])"
)
NUMBER_RE = re.compile(
    r"(?<![\d.])(34|36|38|40|42|44|46|48)(?!\d|s\b|S\b|cm|CM|mm|㎝|年|代|%|円|¥)"
)
CONDITION_KEYS = ("conditionName", "condition", "itemCondition", "itemConditionName")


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


def detect_size(title):
    """Renvoie (statut, texte) : 'ok', 'bad' ou 'unknown'."""
    up = title.upper()
    letters = set(LETTER_RE.findall(up))
    numbers = {int(n) for n in NUMBER_RE.findall(title)}
    ok = (letters & OK_LETTERS) | {str(n) for n in numbers & OK_NUMBERS}
    bad = (letters & BAD_LETTERS) | {str(n) for n in numbers & BAD_NUMBERS}
    if ok:
        return "ok", "/".join(sorted(ok))
    if bad:
        return "bad", "/".join(sorted(bad))
    return "unknown", ""


def evaluate(it, rate):
    """Renvoie (raison_du_rejet, infos). Raison = None si l'annonce est retenue."""
    title = str(it.get("title", ""))
    t = title.replace("ベストコンディション", "")
    low = t.lower()

    fixed = bool(it.get("isFixedPrice"))
    buy_now = None if FIXED_PRICE_ONLY else to_int(it.get("buyNowPrice"))
    if not fixed and not buy_now:
        return "format de vente", None
    if "schott" not in low and "ショット" not in t:
        return "marque", None
    if any(w in t for w in EXCLUDE):
        return "mots exclus", None
    if not any(w in low for w in LEATHER):
        return "pas cuir", None
    if REQUIRE_VINTAGE and not any(w in low for w in VINTAGE):
        return "pas vintage", None

    status, size_txt = detect_size(t)
    if status == "bad":
        return "taille", None
    if status == "unknown" and not ALLOW_UNKNOWN_SIZE:
        return "taille", None
    size_note = (
        f"{size_txt} (lue dans le titre)"
        if status == "ok"
        else "non indiquée dans le titre : à vérifier"
    )

    cond = ""
    for key in CONDITION_KEYS:
        v = it.get(key)
        if isinstance(v, str) and v:
            cond = v
            break
    if cond in CONDITION_LABELS:
        if cond not in ACCEPTED_CONDITIONS:
            return "état", None
        cond_note = f"{CONDITION_LABELS[cond]} ({cond})"
    else:
        if "全体的に状態が悪い" in cond or cond.strip() == "傷や汚れあり":
            return "état", None
        cond_note = cond or "non lu : à vérifier sur la fiche"
    if "美品" in t:
        cond_note += " · « 美品 » dans le titre"

    price = buy_now or to_int(it.get("price"))
    if price is None:
        return "prix", None
    total = landed_chf(price, rate)
    if total > BUDGET_CHF:
        return "budget", None

    label = "Achat immédiat" if buy_now else "Prix fixe"
    hits = [w for w in VINTAGE if w in low]
    return None, {
        "vintage": ", ".join(hits),
        "total": total,
        "price": price,
        "label": label,
        "size": size_note,
        "cond": cond_note,
    }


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
        reason, info = evaluate(it, rate)
        if reason is None:
            alerts.append((info["total"], aid, it, info))

    alerts.sort(key=lambda a: a[0])
    if first_run:
        alerts = alerts[:5]  # évite de tout envoyer au premier lancement

    for total, aid, it, info in alerts:
        embed = {
            "title": ("⭐ " if info["vintage"] else "") + str(it.get("title", ""))[:245],
            "url": f"https://buyee.jp/item/yahoo/auction/{aid}",
            "description": (
                f"**Total rendu estimé : {total:.0f} CHF**\n"
                f"{info['label']} : {info['price']:,} ¥  "
                f"(taux : {rate:.0f} ¥ pour 1 CHF)\n"
                f"Vintage : {info['vintage'] or 'aucun indice dans le titre'}\n"
                f"Taille : {info['size']}\n"
                f"État : {info['cond']}\n"
                f"[Annonce Yahoo](https://page.auctions.yahoo.co.jp/jp/auction/{aid})"
            ),
        }
        img = it.get("imageUrl") or it.get("image")
        if isinstance(img, str) and img.startswith("http"):
            embed["thumbnail"] = {"url": img}
        post({"embeds": [embed]})

    if MANUAL:
        counts = Counter(
            evaluate(it, rate)[0] or "retenue" for it in all_items.values()
        )
        detail = ", ".join(f"{k} : {v}" for k, v in counts.most_common())
        sample = next(iter(all_items.values()), {})
        hints = {
            k: v for k, v in sample.items()
            if "cond" in k.lower() or "size" in k.lower()
        }
        post({
            "content": (
                f"✅ Test manuel : {len(all_items)} annonces lues, "
                f"{len(new)} nouvelles, {len(alerts)} alertes, "
                f"{errors} recherche(s) en erreur.\n"
                f"Bilan des filtres (toutes les annonces lues) : {detail}.\n"
                f"Champs état/taille du 1er exemple : "
                f"{json.dumps(hints, ensure_ascii=False)[:400]}"
            )
        })

    seen.update(all_items.keys())
    SEEN_FILE.write_text(json.dumps(sorted(seen)[-5000:]))


if __name__ == "__main__":
    main()
