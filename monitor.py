#!/usr/bin/env python3
"""Watch surplus/recycling marketplaces for rolls of film, paper, cardboard, tape, foil, adhesives
and send new matching ads to Telegram. Run every 2 hours (GitHub Actions or cron).

  python3 monitor.py            # normal run (reads .env next to this file)
  python3 monitor.py --selftest # check matching logic, no network
"""
import os, re, sys, sqlite3, time, html, json
from urllib.parse import urljoin, urldefrag, urlparse, urlencode
from urllib.request import urlopen

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HERE, "seen.db")

# ---------------------------------------------------------------- search terms
# Wholesale buyer: every search pairs a material with a surplus word (Restposten, B-Ware, Überproduktion...).
KA_TERMS = ["folie restposten", "folienrollen b-ware", "folie überproduktion", "stretchfolie palette", "pe folie lagerbestand",
            "klebeband restposten", "klebeband palette", "klebeband b-ware", "masking tape restposten",
            "papierrollen restposten", "kraftpapier restposten", "papier überproduktion",
            "karton restposten", "kartonagen palette", "aluminiumfolie restposten", "klebstoff restposten",
            "produktionsreste folie", "jumborolle"]
SHOP_TERMS = ["folie", "klebeband", "papierrolle", "karton", "stretchfolie", "aluminiumfolie", "klebstoff"]
AUCTION_TERMS = ["folie", "film", "klebeband", "papierrolle", "karton", "verpackungsmaterial"]


def ka(t): return f"https://www.kleinanzeigen.de/s-{t.replace(' ', '-')}/k0"


# ---------------------------------------------------------------- sites
# item: regex an ad URL must match (cuts menu/footer links). bulk: also require a surplus word or big quantity
# (all sites except the B2B recycling boards EUWID/CYRKL/Recybase, where every offer is in tonnes).
# login: optional; credentials come from .env as <NAME>_USER / <NAME>_PASS (NAME = site name, upper, non-letters -> _).
# shortcut: generic link scraping, not per-site parsers; if a site logs "0 ads", fix its URL/item regex or write a parser.
# EUWID search is an AJAX POST; offerType 2 = Angebot only (never Gesuch).
EUWID_JS = """async (term) => {
  const f = [...document.querySelectorAll('form')].find(f => f.action.includes('recyclingsearch') &&
            [...f.elements].some(e => e.name && e.name.endsWith('[recboe-search]')));
  const fd = new FormData(f);
  fd.set('tx_euwidrecyclingexchange_ajax[filterDemand][search]', term);
  fd.set('tx_euwidrecyclingexchange_ajax[filterDemand][offerType]', '2');
  fd.set('tx_euwidrecyclingexchange_ajax[amount]', '50');
  return await (await fetch(f.action, {method: 'POST', body: fd})).text();
}"""

# js: page builds its list with JavaScript, wait for it. title_only: match keywords on the title only (full-text search noise).
SITES = [
    {"name": "Kleinanzeigen", "urls": [ka(t) for t in KA_TERMS], "item": r"/s-anzeige/", "bulk": True},
    {"name": "EUWID", "urls": ["https://www.euwid-recycling.de/recyclingboerse/"], "terms": SHOP_TERMS,
     "post_js": EUWID_JS, "item": r"/recyclingboerse/angebot/"},
    {"name": "CYRKL", "item": r"/materials/[0-9a-f-]{36}", "js": True,
     "urls": ["https://www.cyrkl.com/de/marketplace"]},  # marketplace = offers; Gesuche live on /demands
    {"name": "Recybase", "item": r"_rb\d+", "urls": ["https://plasticker.de/recybase/listaog.php?aog=A"]},  # aog=A: Angebote
    {"name": "materialrest24", "bulk": True, "urls": ["https://www.materialrest24.de/"]},
    {"name": "Restposten24", "item": r"/\d{6,}\?searchtag=", "title_only": True, "js": True, "bulk": True,
     "urls": [f"https://www.restposten24.de/global/articlesearch.html?search={t}" for t in SHOP_TERMS]},
    {"name": "Restposten.de", "item": r"/p/", "bulk": True, "urls": [f"https://www.restposten.de/suche-{t}.html" for t in SHOP_TERMS],
     "login": {"url": "https://www.restposten.de/login.php"}},  # check login URL
    {"name": "Troostwijk", "item": r"/l/", "js": True, "bulk": True,
     "urls": [f"https://www.troostwijkauctions.com/de/search?searchTerm={t}" for t in AUCTION_TERMS]},
    {"name": "Surplex", "item": r"/l/", "js": True, "bulk": True,
     "urls": [f"https://www.surplex.com/de/search?searchTerm={t}" for t in AUCTION_TERMS]},
    {"name": "Vavato", "item": r"/l/", "js": True, "bulk": True,
     "urls": [f"https://www.vavato.com/en/search?searchTerm={t}" for t in AUCTION_TERMS]},
    # Insolvency/industrial auctions: newest positions list; keyword filter picks the packaging lots.
    {"name": "NetBid", "bulk": True, "item": r"/positions/\d+", "urls": ["https://www.netbid.com/en/positions"]},
    # Factory outlet / Restposten pages, e.g.:
    # {"name": "Fabrik XY", "urls": ["https://www.example-werk.de/restposten"]},
]

# ---------------------------------------------------------------- filters (lowercase substring match)
KEYWORDS = [
    "folie", "fólie", "folia", "foil", "paper", "papír", "cardboard", "adhesive", "stretch", "schrumpf", "polyethylen", "ldpe", "hdpe", "pe-ld", "nylon", "polyamid", "bopp", "film roll",
    "alufolie", "aluminiumfolie", "alu-folie",
    "papierrolle", "papierrollen", "rollenpapier", "kraftpapier", "packpapier", "papier",
    "karton", "kartonage", "wellpappe", "pappe",
    "klebeband", "klebebänder", "klebebaender", "packband", "masking", "kreppband", "doppelseitig",
    "gewebeband", "tesa", "pvc-band", "pp-band", "tape",
    "klebstoff", "kleber", "hotmelt", "schmelzkleber", "leim",
    "jumborolle", "jumbo rolle", "mutterrolle", "großrolle", "grossrolle",
]
# Surplus / wholesale signal: one of these words, or a big quantity (BULK_QTY).
BULK = ["restposten", "restbestand", "restmenge", "b-ware", "c-ware", "2. wahl", "zweite wahl", "fehlproduktion", "ausschuss",
        "überproduktion", "ueberproduktion", "überschuss", "überschüsse", "ueberschuss", "lagerbestand", "lagerbestände",
        "überhang", "ueberhang", "lagerauflösung", "lagerräumung", "produktionsrest", "aussortiert", "charge",
        "posten", "palette", "großmenge", "grossmenge", "großhandel", "wiederverkäufer", "konvolut", "insolvenz",
        "jumbo", "mutterrolle", "surplus", "overstock", "stock lot", "excess"]
# (17x) lots, 50+ rolls/cartons, any pallets/tonnes, 100+ pieces/kg/m².
BULK_QTY = re.compile(r"\(\d+\s?x\)|\b([5-9]\d|\d{3,})[.\d]*\s?(rollen|kartons?)\b|\b\d+[.,\d]*\s?(paletten|tonnen?|t)\b"
                      r"|\b\d{3,}[.\d]*\s?(x|stück|stk|kg|m²|qm)\b", re.I)
EXCLUDE = ["suche ", "gesucht", "gesuch", "aufkleber", "tapete", "toilettenpapier", "fotopapier", "portfolio",
           "vakuumierer", "laminiergerät", "displayfolie", "panzerglas", "tönungsfolie", "handy"]

PRICE_RE = re.compile(r"(\d[\d.\s]*(?:,\d{1,2})?\s?(?:€|eur\b)|(?:€|eur)\s?\d[\d.\s]*(?:,\d{1,2})?|VB\b|zu verschenken)", re.I)
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
USER_SEL = ", ".join(f"{s}:visible" for s in ['input[type="email"]', 'input[name*="mail" i]', 'input[name*="user" i]',
                                             'input[name*="login" i]', 'input[id*="mail" i]'])
PASS_SEL = 'input[type="password"]:visible'


def load_env():
    path = os.path.join(HERE, ".env")
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"'))


def slug(name): return re.sub(r"[^A-Z0-9]+", "_", name.upper()).strip("_")


def is_bulk(text):
    t = text.lower()
    return any(b in t for b in BULK) or bool(BULK_QTY.search(t))


def matches(text, bulk=False, bulk_text=None):
    """Material keyword in text, no wanted-ad words; with bulk also a surplus/quantity signal (in bulk_text or text)."""
    t = text.lower()
    return (any(k in t for k in KEYWORDS) and not any(x in t for x in EXCLUDE)
            and (not bulk or is_bulk(bulk_text or text)))


def find_price(text):
    m = PRICE_RE.search(text)
    return m.group(0).strip() if m else "—"


def extract(page_url, body, item=None):
    """Yield (url, title, card_text) for ad-like links on the page."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(body, "html.parser")
    host = urlparse(page_url).netloc
    for a in soup.select("a[href], [data-href]"):  # data-href: clickable cards (EUWID)
        url = urldefrag(urljoin(page_url, a.get("href") or a.get("data-href") or ""))[0]  # <a href=""> exists
        if urlparse(url).netloc != host or url.rstrip("/") == page_url.rstrip("/"):
            continue
        if item:
            if not re.search(item, url):
                continue
            url = url.split("?")[0]  # tracking params (eBay) would break dedupe
        title = " ".join((a.select_one(".title") or a).get_text(" ").split()) or a.get("title", "") or a.get("aria-label", "")
        # the ad card (holds the price); tr = table listings (Recybase)
        card = a if a.name != "a" else a.find_parent(["article", "li", "tr"]) or a.find_parent("div") or a
        text = " ".join(card.get_text(" ").split())[:600]
        if len(title) >= 8:
            yield url, title[:200], text


def send(site, title, price, url):
    msg = f"🆕 <b>{html.escape(site)}</b>\n{html.escape(title)}\n💶 {html.escape(price)}\n{html.escape(url)}"
    data = urlencode({"chat_id": os.environ["TG_CHAT_ID"], "text": msg, "parse_mode": "HTML"}).encode()
    with urlopen(f"https://api.telegram.org/bot{os.environ['TG_TOKEN']}/sendMessage", data, timeout=20) as r:
        if not json.load(r).get("ok"):
            raise RuntimeError("Telegram returned ok=false")


def context_for(browser, site):
    """Browser context; logged in (session cached 24h) when the site has a login and credentials in .env."""
    opts = {"user_agent": UA, "locale": "de-DE"}
    login, key = site.get("login"), slug(site["name"])
    user, pw = os.environ.get(f"{key}_USER"), os.environ.get(f"{key}_PASS")
    if not (login and user and pw):
        return browser.new_context(**opts)
    state = os.path.join(HERE, f"session_{key}.json")
    if os.path.exists(state) and time.time() - os.path.getmtime(state) < 86400:
        return browser.new_context(storage_state=state, **opts)
    ctx = browser.new_context(**opts)
    page = ctx.new_page()
    try:
        page.goto(login["url"], wait_until="domcontentloaded", timeout=45000)
        for txt in ["Alle akzeptieren", "Akzeptieren", "Accept all", "Zustimmen"]:  # cookie banner covers the form
            btn = page.get_by_role("button", name=txt)
            if btn.count():
                btn.first.click(timeout=3000)
                break
        if login.get("open"):  # optional selector of a "Login" button that reveals the form
            page.click(login["open"], timeout=5000)
        page.locator(login.get("user", USER_SEL)).first.fill(user, timeout=10000)
        page.locator(login.get("pass", PASS_SEL)).first.fill(pw)
        submit = page.locator('button[type="submit"]:visible, input[type="submit"]:visible')
        if submit.count():
            submit.first.click()
        else:
            page.locator(login.get("pass", PASS_SEL)).first.press("Enter")
        page.wait_for_timeout(4000)  # let the submit navigate before checking
        page.wait_for_load_state("networkidle", timeout=20000)
        if page.locator(PASS_SEL).count():
            print(f"[{site['name']}] login probably failed (password field still visible) - check URL/credentials")
        else:
            ctx.storage_state(path=state)
            os.chmod(state, 0o600)
            print(f"[{site['name']}] logged in")
    except Exception as e:
        print(f"[{site['name']}] login error: {e}")
    page.close()
    return ctx


def load(page, url, site):
    """Open a list page; one retry (Restposten.de redirects mid-load), then wait for JS-built lists."""
    for attempt in (1, 2):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            break
        except Exception:
            if attempt == 2:
                raise
            page.wait_for_timeout(3000)
    try:
        page.wait_for_load_state("networkidle", timeout=8000 if site.get("js") else 3000)
    except Exception:
        pass  # some pages never go idle (background polling); content is there anyway
    body = page.content()
    for _ in range(15):  # list still empty: poll up to 15 s more
        if next(extract(url, body, site.get("item")), None) is not None:
            break
        page.wait_for_timeout(1000)
        body = page.content()


def run():
    load_env()
    if not os.environ.get("TG_TOKEN") or not os.environ.get("TG_CHAT_ID"):
        sys.exit("Set TG_TOKEN and TG_CHAT_ID in .env")
    from playwright.sync_api import sync_playwright
    db = sqlite3.connect(DB)
    db.execute("CREATE TABLE IF NOT EXISTS seen (url TEXT PRIMARY KEY, site TEXT, ts INTEGER)")
    with sync_playwright() as p:
        browser = p.chromium.launch()
        for site in SITES:
            name = site["name"]
            ctx = context_for(browser, site)
            ctx.route(re.compile(r"\.(png|jpe?g|gif|webp|svg|woff2?|mp4)(\?|$)"), lambda r: r.abort())
            page = ctx.new_page()
            # (page to show, search term for AJAX sites); AJAX sites load their page once and post each term.
            jobs = [(site["urls"][0], t) for t in site["terms"]] if site.get("post_js") else [(u, None) for u in site["urls"]]
            loaded = None
            for url, term in jobs:
                label = f"{url} [{term}]" if term else url
                try:
                    if term is None or loaded != url:
                        load(page, url, site)
                        loaded = url
                    body = page.evaluate(site["post_js"], term) if term else page.content()
                except Exception as e:
                    print(f"[{name}] ERROR {label}: {str(e).splitlines()[0]}")
                    loaded = None
                    continue
                ads = new = 0
                for ad_url, title, text in extract(url, body, site.get("item")):
                    ads += 1
                    full = title + " " + text
                    if not matches(title if site.get("title_only") else full, site.get("bulk"), full):
                        continue
                    if db.execute("SELECT 1 FROM seen WHERE url=?", (ad_url,)).fetchone():
                        continue
                    try:
                        send(name, title, find_price(text), ad_url)
                    except Exception as e:
                        print(f"[{name}] Telegram error: {e}")
                        continue  # not marked seen -> retried next run
                    new += 1
                    time.sleep(1.1)  # Telegram rate limit
                    db.execute("INSERT OR IGNORE INTO seen VALUES (?,?,?)", (ad_url, name, int(time.time())))
                    db.commit()
                print(f"[{name}] {label}: {ads} ads, {new} sent")
                time.sleep(2)  # be polite
            ctx.close()
        browser.close()
    db.close()


def selftest():
    assert matches("10 Rollen Stretchfolie B-Ware", bulk=True)
    assert matches("Restposten Klebeband doppelseitig 50mm", bulk=True)
    assert matches("Jumborolle Kraftpapier Überproduktion")
    assert not matches("Silvercrest Vakuumierer mit Folienrolle")
    assert not matches("Folie für Bastelarbeiten", bulk=True)  # consumer ad, no surplus word
    assert matches("Folie für Bastelarbeiten")                 # fine on B2B boards
    assert not matches("Suche Klebeband")
    assert not matches("Gaming Laptop")
    assert find_price("Folie 25 Rollen 120,50 € VB") == "120,50 €"
    assert find_price("nur Abholung") == "—"
    assert slug("Restposten.de") == "RESTPOSTEN_DE"
    page = ('<li><a href="/s-anzeige/folie-rollen/123?ref=x">PE Folie Rollen Restposten</a><span>45 €</span></li>'
            '<a href="/s-kategorien.html">Folien Kategorie</a><a href="https://x.com/y">PE Folie extern</a>')
    got = list(extract("https://www.kleinanzeigen.de/s-folie/k0", page, r"/s-anzeige/"))
    assert len(got) == 1 and got[0][0].endswith("/123") and find_price(got[0][2]) == "45 €", got
    assert not matches("Gesuch: Stretchfolie Restposten")
    assert list(extract("https://x.de/", '<a href="" data-href="">x</a>')) == []
    assert matches("Maschinen-Dehnfilm Stretchfolie (352x)", bulk=True)
    assert matches("PP Klebeband 48mm, 120 Rollen", bulk=True)
    assert not matches("Klebeband 10 Rollen", bulk=True)             # not wholesale
    assert matches("Stretchfolie", bulk=True, bulk_text="Stretchfolie Lagerüberhang 3 Paletten")
    euwid = ('<div class="company" data-href="/recyclingboerse/angebot/kunststoff/ldpe-folie-1815/"><div class="title">'
             'LDPE-Folie in Ballen</div><a href="#">Merken</a> Angebot</div>')
    got = list(extract("https://www.euwid-recycling.de/recyclingboerse/", euwid, r"/recyclingboerse/angebot/"))
    assert len(got) == 1 and got[0][1] == "LDPE-Folie in Ballen" and matches(got[0][1]), got
    table = ('<table><tr><td><a href="/recybase/PE_Folie_rb1">PE-LD Folie Ballen</a></td><td>0,20 €</td></tr>'
             '<tr><td><a href="/recybase/ABS_rb2">ABS granulated black</a></td><td>1,10 €</td></tr></table>')
    got = [t for _, t, x in extract("https://plasticker.de/recybase/listaog.php", table, r"_rb\d+") if matches(t + " " + x)]
    assert got == ["PE-LD Folie Ballen"], got  # row-level card: ABS row must not inherit "Folie"
    print("selftest ok")


if __name__ == "__main__":
    selftest() if "--selftest" in sys.argv else run()
