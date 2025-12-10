# bot_v2.py
import time
import json
import re
from dataclasses import dataclass, field
from typing import List, Dict, Any, Optional, Tuple

import requests
import yaml
from pathlib import Path
from bs4 import BeautifulSoup

# ---------- Constantes & chemins ----------

CONFIG_PATH = Path("config.yaml")
SEEN_IDS_PATH = Path("seen_ids.json")

# Nombre max de messages par recherche et par scan
MAX_MATCHES_PER_SCAN = 5

# Debug des filtres
DEBUG_FILTERS = True

# Mots qui rendent une annonce suspecte (fake/inspi/etc.)
SUSPICIOUS_WORDS = [
    "fake", "fausse", "fauss", "réplique", "replique", "replika",
    "copy", "copie", "inspi", "inspiration", "inspired", "aaa",
]

# Mots qui rendent une annonce “hype”
HYPE_WORDS = [
    "ds", "deadstock", "neuf", "neuve", "neuf avec étiquette",
    "nwt", "nwot", "rare", "limited", "limité", "og box",
]


# ---------- Dataclasses ----------

@dataclass
class SearchConfig:
    name: str
    webhook_url: str
    url: str
    interval: int
    min_price: float
    max_price: float
    must_include: List[str] = field(default_factory=list)
    must_exclude: List[str] = field(default_factory=list)
    sizes: List[str] = field(default_factory=list)

    # Nouveau : mots “préférés” qui boostent l’indice hype
    preferred_keywords: List[str] = field(default_factory=list)


# ---------- Utilitaires de base ----------

def load_config() -> Tuple[List[SearchConfig], int]:
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f)

    global_conf = raw.get("global", {}) or {}
    default_interval = int(global_conf.get("default_interval", 10))

    searches_conf: List[SearchConfig] = []
    for s in raw.get("searches", []):
        searches_conf.append(
            SearchConfig(
                name=s["name"],
                webhook_url=s["webhook_url"],
                url=s["url"],
                interval=int(s.get("interval", default_interval)),
                min_price=float(s.get("min_price", 0)),
                max_price=float(s.get("max_price", 10_000)),
                must_include=[w.lower() for w in s.get("must_include", [])],
                must_exclude=[w.lower() for w in s.get("must_exclude", [])],
                sizes=[w.lower() for w in s.get("sizes", [])],
                preferred_keywords=[w.lower() for w in s.get("preferred_keywords", [])],
            )
        )

    return searches_conf, default_interval


def load_seen_ids() -> Dict[str, List[str]]:
    if SEEN_IDS_PATH.exists():
        with open(SEEN_IDS_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_seen_ids(seen_ids: Dict[str, List[str]]):
    with open(SEEN_IDS_PATH, "w", encoding="utf-8") as f:
        json.dump(seen_ids, f)


# On garde une session HTTP globale pour être plus performant
SESSION: Optional[requests.Session] = None


def get_session() -> requests.Session:
    global SESSION
    if SESSION is None:
        SESSION = requests.Session()
        SESSION.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (X11; Linux x86_64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                )
            }
        )
    return SESSION


def send_discord_message(webhook_url: str, content: str, embeds: Optional[List[Dict[str, Any]]] = None):
    """
    Envoie un message au webhook Discord.
    Gère le rate limit (code 429).
    """
    payload: Dict[str, Any] = {"content": content}
    if embeds:
        payload["embeds"] = embeds

    while True:
        resp = requests.post(webhook_url, json=payload, timeout=10)

        if resp.status_code == 429:
            try:
                data = resp.json()
                retry_after = data.get("retry_after", 1)
            except Exception:
                retry_after = 1

            # parfois en ms
            if retry_after > 10:
                retry_after = retry_after / 1000.0

            print(f"[RATE LIMIT] Discord 429, on attend {retry_after:.2f} seconde(s)...")
            time.sleep(retry_after)
            continue
        if resp.status_code >= 400:
            print("[DISCORD ERROR]", resp.status_code, resp.text)
            resp.raise_for_status()

        break


# ---------- HTTP / Scraping ----------

def fetch_vinted_page(url: str) -> str:
    """
    Récupère le HTML de n’importe quelle page Vinted (liste ou fiche produit).
    Utilise une session HTTP réutilisée (perf).
    """
    print(f"[HTTP] GET {url}")
    session = get_session()
    resp = session.get(url, timeout=15)
    resp.raise_for_status()
    return resp.text


def parse_vinted_listings(html: str) -> List[Dict[str, Any]]:
    """
    Parse la page de résultats Vinted.
    Retourne une liste de dicts : id, url, title_display, price, size, image_url, raw_text.
    """
    soup = BeautifulSoup(html, "html.parser")
    listings: List[Dict[str, Any]] = []
    seen_ids_local = set()

    for card in soup.select("a[href*='/items/']"):
        href = card.get("href") or ""
        if "/items/" not in href:
            continue

        # Normaliser l'URL
        if href.startswith("//"):
            url = "https:" + href
        elif href.startswith("/"):
            url = "https://www.vinted.fr" + href
        else:
            url = href

        # Extraire l'ID
        m = re.search(r"/items/(\d+)", url)
        if not m:
            continue

        item_id = m.group(1)
        if item_id in seen_ids_local:
            continue
        seen_ids_local.add(item_id)

        # Texte brut de la carte (pour filtres & scoring)
        raw_text = card.get_text(" ", strip=True).lower()

        # Titre approx
        title_el = card.select_one("[data-testid='item-title'], h3, h4, .title")
        title = ""
        if title_el:
            title = title_el.get_text(strip=True)

        if not title:
            img_for_title = card.find("img")
            if img_for_title and img_for_title.get("alt"):
                alt = img_for_title["alt"].strip()
                if alt.lower() not in ("pro",):
                    title = alt

        if not title:
            if raw_text:
                title = raw_text[:80]

        title_display = title if title else f"Article {item_id}"

        # Prix approx
        price = 0.0
        m_price = re.search(r"(\d+[.,]?\d*)\s*€", raw_text)
        if m_price:
            s = m_price.group(1).replace(",", ".")
            try:
                price = float(s)
            except ValueError:
                price = 0.0

        # Taille approx
        size_text = ""
        for el in card.find_all(["span", "div"]):
            txt = el.get_text(" ", strip=True)
            if "Taille" in txt or "taille" in txt:
                size_text = txt
                break

        # Image approx
        image_url = ""
        img = card.find("img")
        if img:
            candidate = (
                img.get("src")
                or img.get("data-src")
                or (img.get("data-srcset") or "").split(" ")[0]
            )
            if candidate:
                if candidate.startswith("//"):
                    candidate = "https:" + candidate
                elif candidate.startswith("/"):
                    candidate = "https://www.vinted.fr" + candidate
                image_url = candidate

        listings.append(
            {
                "id": item_id,
                "url": url,
                "title": title_display.lower(),
                "title_display": title_display,
                "price": price,
                "size": size_text,
                "image_url": image_url,
                "raw_text": raw_text,
            }
        )

    return listings


def enrich_listing_with_details(listing: Dict[str, Any]) -> Dict[str, Any]:
    """
    Va sur la page de l'article Vinted pour récupérer :
    - image (og:image)
    - prix (product:price:amount ou regex)
    - taille (texte contenant 'Taille')
    - info de “fraîcheur” si possible (il y a X minutes / heures)
    """
    url = listing.get("url")
    if not url:
        return listing

    try:
        html = fetch_vinted_page(url)
    except Exception as e:
        print(f"[DETAILS] Erreur HTTP pour {url}: {e}")
        return listing

    soup = BeautifulSoup(html, "html.parser")

    # Image via og:image
    og_img = soup.find("meta", property="og:image") or soup.find("meta", attrs={"name": "og:image"})
    if og_img and og_img.get("content"):
        listing["image_url"] = og_img["content"]

    # Prix via meta product:price:amount
    meta_price = soup.find("meta", property="product:price:amount")
    if meta_price and meta_price.get("content"):
        try:
            listing["price"] = float(meta_price["content"].replace(",", "."))
        except ValueError:
            pass
    else:
        full_text = soup.get_text(" ", strip=True).lower()
        m_price = re.search(r"(\d+[.,]?\d*)\s*€", full_text)
        if m_price:
            try:
                listing["price"] = float(m_price.group(1).replace(",", "."))
            except ValueError:
                pass

    # Taille complète
    size_text = listing.get("size") or ""
    if not size_text:
        size_label = soup.find(string=re.compile("Taille", re.IGNORECASE))
        if size_label:
            parent = size_label.parent
            size_text = parent.get_text(" ", strip=True)
            listing["size"] = size_text

    # Fraîcheur : "il y a X min / heures"
    full_text_lower = soup.get_text(" ", strip=True).lower()
    m_age = re.search(r"il y a\s+(\d+)\s*(minute|min|heure|h|heures)", full_text_lower)
    age_str = ""
    if m_age:
        n = int(m_age.group(1))
        unit = m_age.group(2)
        age_str = f"il y a {n} {unit}"
    listing["age_label"] = age_str

    return listing


# ---------- Scoring, filtrage & embeds ----------

def filter_reason(listing: Dict[str, Any], conf: SearchConfig) -> Optional[str]:
    """
    Retourne None si ça passe les filtres, sinon une raison ("price", "include", "exclude", "size").
    """
    price = listing["price"]
    title = listing["title"]
    raw_text = listing.get("raw_text", "")
    haystack = (title + " " + raw_text).lower()
    size_text = (listing.get("size") or "").lower()

    # Filtres prix (si prix trouvé)
    if price != 0.0:
        if price < conf.min_price or price > conf.max_price:
            return "price"

    if conf.must_include and not all(w in haystack for w in conf.must_include):
        return "include"

    if any(w in haystack for w in conf.must_exclude):
        return "exclude"

    if conf.sizes:
        if not any(s in size_text for s in conf.sizes):
            return "size"

    return None


def compute_listing_score(listing: Dict[str, Any], conf: SearchConfig) -> Dict[str, Any]:
    """
    Calcule un score “hype” et un score “suspect” très simples,
    juste pour le fun et donner un côté smart.
    """
    title = listing.get("title", "")
    raw_text = listing.get("raw_text", "")
    haystack = (title + " " + raw_text).lower()

    hype_score = 0
    suspect_score = 0

    # Preferred keywords spécifiques à la recherche
    for w in conf.preferred_keywords:
        if w in haystack:
            hype_score += 2

    # Mots hype génériques
    for w in HYPE_WORDS:
        if w in haystack:
            hype_score += 1

    # Mots suspects
    for w in SUSPICIOUS_WORDS:
        if w in haystack:
            suspect_score += 2

    # Prix très bas -> potentiellement suspect mais aussi bonne affaire
    price = listing.get("price", 0.0) or 0.0
    if price > 0 and price < conf.min_price * 0.5:
        suspect_score += 1
        hype_score += 1  # prix “trop beau pour être vrai”

    listing["hype_score"] = hype_score
    listing["suspect_score"] = suspect_score
    return listing


def build_embed(conf: SearchConfig, listing: Dict[str, Any]) -> Dict[str, Any]:
    """
    Construit un embed Discord pour une annonce.
    """
    title = listing["title_display"]
    price = listing["price"]
    url = listing["url"]
    size_text = listing.get("size") or ""
    image_url = listing.get("image_url") or ""
    age_label = listing.get("age_label") or ""
    hype = listing.get("hype_score", 0)
    suspect = listing.get("suspect_score", 0)

    desc_lines = []
    if price:
        desc_lines.append(f"💰 Prix : **{price:.2f} €**")
    if size_text:
        desc_lines.append(f"📏 {size_text}")
    if age_label:
        desc_lines.append(f"⏱ Mis en ligne : *{age_label}*")

    desc_lines.append(f"🔥 Indice hype : **{hype}/10**")
    desc_lines.append(f"🧪 Risque fake (heuristique) : **{suspect}/10**")

    embed: Dict[str, Any] = {
        "title": title,
        "url": url,
        "description": "\n".join(desc_lines),
    }

    if image_url:
        embed["image"] = {"url": image_url}

    return embed


# ---------- Boucle principale ----------

def main():
    print("[START] Vinted sniper V2 (multi-marques Discord)")

    searches, default_interval = load_config()
    print(f"[CONFIG] {len(searches)} recherches chargées. Interval par défaut = {default_interval}s")

    seen_ids = load_seen_ids()  # dict: search_name -> list of ids
    total_seen = sum(len(v) for v in seen_ids.values())
    print(f"[INIT] seen_ids contient {total_seen} IDs.")

    # Premier run par recherche : on enregistre tout sans envoyer
    first_run_for_search: Dict[str, bool] = {}
    for s in searches:
        first_run_for_search[s.name] = s.name not in seen_ids

    last_run: Dict[str, float] = {s.name: 0.0 for s in searches}

    print("[INFO] Mode warmup sur chaque recherche si jamais vue auparavant.")

    try:
        while True:
            now = time.time()

            for conf in searches:
                # respecter l'intervalle par recherche
                if now - last_run.get(conf.name, 0) < conf.interval:
                    continue

                last_run[conf.name] = now

                print(f"\n[SCAN] {conf.name} -> {conf.url}")
                try:
                    html = fetch_vinted_page(conf.url)
                except Exception as e:
                    print(f"[ERREUR] HTTP sur {conf.url} : {e}")
                    continue

                listings = parse_vinted_listings(html)
                print(f"[INFO] {len(listings)} annonces trouvées pour {conf.name}.")

                if conf.name not in seen_ids:
                    seen_ids[conf.name] = []
                existing_ids = set(seen_ids[conf.name])

                matches_candidates: List[Dict[str, Any]] = []
                skipped_price = skipped_include = skipped_exclude = skipped_size = 0

                is_first_run = first_run_for_search.get(conf.name, False)

                for listing in listings:
                    item_id = listing["id"]

                    if item_id in existing_ids:
                        continue

                    # Warmup : on enregistre sans envoyer
                    if is_first_run:
                        print(f"[WARMUP] {conf.name} -> enregistre {item_id} ({listing['title_display']})")
                        seen_ids[conf.name].append(item_id)
                        existing_ids.add(item_id)
                        continue

                    reason = filter_reason(listing, conf)
                    if reason is None:
                        # Scoring (hype/suspect)
                        listing = compute_listing_score(listing, conf)
                        matches_candidates.append(listing)
                    else:
                        if reason == "price":
                            skipped_price += 1
                        elif reason == "include":
                            skipped_include += 1
                        elif reason == "exclude":
                            skipped_exclude += 1
                        elif reason == "size":
                            skipped_size += 1

                        if DEBUG_FILTERS:
                            print(f"[SKIP:{reason}] {conf.name} -> {item_id} ({listing['title_display']})")

                        seen_ids[conf.name].append(item_id)
                        existing_ids.add(item_id)

                # Fin du warmup pour cette recherche
                if is_first_run:
                    first_run_for_search[conf.name] = False
                    print(f"[WARMUP] Terminé pour {conf.name}.")
                    continue

                # Trier les candidats par hype desc, puis prix croissant
                matches_candidates.sort(
                    key=lambda l: (-l.get("hype_score", 0), l.get("price", 999999))
                )

                selected = matches_candidates[:MAX_MATCHES_PER_SCAN]

                # Enrichissement + envoi groupé
                embeds: List[Dict[str, Any]] = []
                for listing in selected:
                    print(f"[MATCH] {conf.name} -> {listing['id']} ({listing['title_display']})")
                    listing = enrich_listing_with_details(listing)
                    listing = compute_listing_score(listing, conf)  # Recalcule au cas où plus d'infos
                    embed = build_embed(conf, listing)
                    embeds.append(embed)
                    seen_ids[conf.name].append(listing["id"])
                    existing_ids.add(listing["id"])

                matches_this_scan = len(selected)

                print(
                    f"[STATS] {conf.name} -> matchs={matches_this_scan}, "
                    f"skip_prix={skipped_price}, skip_mots={skipped_include}/{skipped_exclude}, "
                    f"skip_taille={skipped_size}"
                )

                if matches_this_scan > 0:
                    header = (
                        f"🆕 **{conf.name}** – {matches_this_scan} nouvelle(s) annonce(s) trouvée(s) !\n"
                        f"(filtrées parmi {len(listings)} résultats – "
                        f"prix: {skipped_price}, mots-clés: {skipped_include}/{skipped_exclude}, "
                        f"taille: {skipped_size})"
                    )
                    send_discord_message(conf.webhook_url, header, embeds)

            save_seen_ids(seen_ids)
            time.sleep(1)

    except KeyboardInterrupt:
        print("Arrêt demandé par l'utilisateur.")
    except Exception as e:
        print(f"[ERREUR] globale : {e}")
        time.sleep(5)


if __name__ == "__main__":
    main()
