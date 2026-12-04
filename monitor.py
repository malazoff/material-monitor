#!/usr/bin/env python3
"""Watch surplus/recycling marketplaces for rolls of film, paper, cardboard, tape, foil, adhesives
and send new matching ads to Telegram. Run every 15 min via cron.

  python3 monitor.py            # normal run (reads .env next to this file)
  python3 monitor.py --selftest # check matching logic, no network
"""
import os, re, sys, sqlite3, time, html, json
from urllib.parse import urljoin, urldefrag, urlparse, urlencode
from urllib.request import urlopen

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HERE, "seen.db")

# ---------------------------------------------------------------- search terms
KA_TERMS = ["folienrollen", "stretchfolie", "restposten folie", "pe folie rolle", "schrumpffolie",
            "papierrollen", "kraftpapier rolle", "klebeband restposten", "klebeband palette",
            "masking tape", "kartonagen restposten", "wellpappe rolle", "aluminiumfolie rolle", "klebstoff restposten"]
SHOP_TERMS = ["folie", "klebeband", "papierrolle", "karton", "stretchfolie", "aluminiumfolie", "klebstoff"]
AUCTION_TERMS = ["folie", "film", "klebeband", "papierrolle", "karton", "verpackungsmaterial"]


def ka(t): return f"https://www.kleinanzeigen.de/s-{t.replace(' ', '-')}/k0"


# ---------------------------------------------------------------- sites
# item: regex an ad URL must match (cuts menu/footer links). bulk: also require a surplus word (Kleinanzeigen: private ads).
# login: optional; credentials come from .env as <NAME>_USER / <NAME>_PASS (NAME = site name, upper, non-letters -> _).
# shortcut: generic link scraping, not per-site parsers; if a site logs "0 ads", fix its URL/item regex or write a parser.
SITES = [
    {"name": "Kleinanzeigen", "urls": [ka(t) for t in KA_TERMS], "item": r"/s-anzeige/", "bulk": True},
    {"name": "IHK-Recyclingboerse", "item": r"/angebot/[^/]+/\d+",
     "urls": ["https://www.ihk-recyclingboerse.de/angebot/kunststoffe/",
              "https://www.ihk-recyclingboerse.de/angebot/papierpappe/"]},
    {"name": "EUWID", "urls": ["https://www.euwid-recycling.de/recyclingboerse/"],
     "login": {"url": "https://www.euwid-recycling.de/login/"}},
    {"name": "CYRKL", "urls": ["https://www.cyrkl.com/de/marketplace"],
     "login": {"url": "https://www.cyrkl.com/de/login"}},  # check login URL
    {"name": "Recybase", "item": r"_rb\d+", "urls": ["https://plasticker.de/recybase/listaog.php?aog=A"]},
    {"name": "materialrest24", "urls": ["https://www.materialrest24.de/"]},
    {"name": "Restposten24", "urls": [f"https://www.restposten24.de/global/articlesearch.html?search={t}" for t in SHOP_TERMS],
     "login": {"url": "https://www.restposten24.de/"}},  # check login URL
    {"name": "Restposten.de", "item": r"/p/", "urls": [f"https://www.restposten.de/suche-{t}.html" for t in SHOP_TERMS],
     "login": {"url": "https://www.restposten.de/login.php"}},  # check login URL
    {"name": "Troostwijk", "item": r"/l/", "urls": [f"https://www.troostwijkauctions.com/de/search?term={t}" for t in AUCTION_TERMS]},
    {"name": "Surplex", "item": r"/l/", "urls": [f"https://www.surplex.com/de/search?term={t}" for t in AUCTION_TERMS]},
    {"name": "Vavato", "item": r"/l/", "urls": [f"https://www.vavato.com/de/search?term={t}" for t in AUCTION_TERMS]},
    # Insolvency/industrial auctions: newest positions list; keyword filter picks the packaging lots.
    {"name": "NetBid", "item": r"/positions/\d+", "urls": ["https://www.netbid.com/en/positions"]},
    # Factory outlet / Restposten pages, e.g.:
    # {"name": "Fabrik XY", "urls": ["https://www.example-werk.de/restposten"]},
]

# ---------------------------------------------------------------- filters (lowercase substring match)
KEYWORDS = [
    "folie", "stretch", "schrumpf", "polyethylen", "ldpe", "hdpe", "pe-ld", "nylon", "polyamid", "bopp", "film roll",
    "alufolie", "aluminiumfolie", "alu-folie",
    "papierrolle", "papierrollen", "rollenpapier", "kraftpapier", "packpapier", "papier",
    "karton", "kartonage", "wellpappe", "pappe",
    "klebeband", "klebebänder", "klebebaender", "packband", "masking", "kreppband", "doppelseitig",
    "gewebeband", "tesa", "pvc-band", "pp-band", "tape",
    "klebstoff", "kleber", "hotmelt", "schmelzkleber", "leim",
    "jumborolle", "jumbo rolle", "mutterrolle", "großrolle", "grossrolle",
]
BULK = ["restposten", "b-ware", "c-ware", "überproduktion", "ueberproduktion", "lagerbestand", "lagerüberhang",
        "lagerauflösung", "lagerräumung", "produktionsrest", "aussortiert", "charge", "posten", "palette",
        "großmenge", "grossmenge", "konvolut", "sonderposten", "gewerbe", "rollen", "karton à", "insolvenz"]
EXCLUDE = ["suche ", "gesucht", "aufkleber", "tapete", "toilettenpapier", "fotopapier", "portfolio",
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


def matches(text, bulk=False):
    t = text.lower()
    return (any(k in t for k in KEYWORDS) and not any(x in t for x in EXCLUDE)
            and (not bulk or any(b in t for b in BULK)))


def find_price(text):
    m = PRICE_RE.search(text)
    return m.group(0).strip() if m else "—"


def extract(page_url, body, item=None):
    """Yield (url, title, card_text) for ad-like links on the page."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(body, "html.parser")
    host = urlparse(page_url).netloc
    for a in soup.find_all("a", href=True):
        url = urldefrag(urljoin(page_url, a["href"]))[0]
        if urlparse(url).netloc != host or url.rstrip("/") == page_url.rstrip("/"):
            continue
        if item:
            if not re.search(item, url):
                continue
            url = url.split("?")[0]  # tracking params (eBay) would break dedupe
        title = " ".join(a.get_text(" ").split()) or a.get("title", "") or a.get("aria-label", "")
        card = a.find_parent(["article", "li"]) or a.find_parent("div") or a  # the ad card holds the price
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
            # First run for a site: store current ads silently, so you don't get hundreds of old ads.
            first = db.execute("SELECT 1 FROM seen WHERE site=? LIMIT 1", (name,)).fetchone() is None
            ctx = context_for(browser, site)
            ctx.route(re.compile(r"\.(png|jpe?g|gif|webp|svg|woff2?|mp4)(\?|$)"), lambda r: r.abort())
            page = ctx.new_page()
            for url in site["urls"]:
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=45000)
                    body = page.content()
                    for _ in range(15):  # JS sites (Troostwijk, CYRKL...) add ads after load: poll up to 15 s
                        if next(extract(url, body, site.get("item")), None) is not None:
                            break
                        page.wait_for_timeout(1000)
                        body = page.content()
                except Exception as e:
                    print(f"[{name}] ERROR {url}: {str(e).splitlines()[0]}")
                    continue
                ads = new = 0
                for ad_url, title, text in extract(url, body, site.get("item")):
                    ads += 1
                    if not matches(title + " " + text, site.get("bulk")):
                        continue
                    if db.execute("SELECT 1 FROM seen WHERE url=?", (ad_url,)).fetchone():
                        continue
                    new += 1
                    if not first:
                        try:
                            send(name, title, find_price(text), ad_url)
                        except Exception as e:
                            print(f"[{name}] Telegram error: {e}")
                            continue  # not marked seen -> retried next run
                        time.sleep(1)  # Telegram rate limit
                    db.execute("INSERT OR IGNORE INTO seen VALUES (?,?,?)", (ad_url, name, int(time.time())))
                    db.commit()
                print(f"[{name}] {url}: {ads} ads, {new} new matches{' (first run, not sent)' if first else ''}")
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
    print("selftest ok")


if __name__ == "__main__":
    selftest() if "--selftest" in sys.argv else run()
