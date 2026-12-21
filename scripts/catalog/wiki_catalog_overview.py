"""Geräteübersichten im Wiki aus dem Gerätekatalog (catalog.openknx.de/devices.json) aktuell halten.

Der Job besitzt auf jeder Übersichtsseite genau die (erste) Gerätetabelle und den Hinweiskasten „automatisch erzeugt“ direkt
darunter; alles andere auf der Seite bleibt unberührt.

    python scripts/catalog/wiki_catalog_overview.py                       # Trockenlauf: Abweichungen Live-Seite ↔ Katalog, schreibt nichts
    python scripts/catalog/wiki_catalog_overview.py --test                # Testseiten (Kopie der Live-Seite + neue Tabelle) anlegen/aktualisieren
    python scripts/catalog/wiki_catalog_overview.py --live --wirklich     # echte Seiten aktualisieren UND veröffentlichen 
    … --nur openknx reg1 up1                                      # Auswahl der Seiten

Zugang: Umgebungsvariablen ATL_TOKEN (+ ATL_EMAIL, sonst Bearer) – so läuft das Skript in der GitHub Action
(.github/workflows/update_device_catalog.yml, Job wiki, Servicekonto „OpenKNX Bot“ mit Scope-Token → API-Gateway).
Lokal ohne diese Variablen: Ordner aus ATL_CREDENTIALS mit atlassian.env (persönliches Token, Site-URL) bzw. mit
--zugang bot atlassian-bot.env (Servicekonto); je Datei die Zeilen ATL_EMAIL=… und ATL_TOKEN=….
Katalog: von catalog.openknx.de oder mit --katalog <Ordner> aus einem Repo-Stand (devices.json + devices/img/<ID>.jpg).
Rückgabewert 0 = alles in Ordnung, 1 = mindestens eine Seite übersprungen oder Warnung.

Nur Geräte mit kind = openknx. Bilder: aus dem Katalog in Originalgröße (Confluence erzeugt die Vorschau selbst, ein Klick
zeigt das große Bild), Metadaten verlustfrei entfernt, Anhang <ID>.jpg; der Kommentar des Anhangs trägt Bild-Hash (?v=…) und
Größe, unveränderte Bilder werden nicht erneut geladen oder hochgeladen.
Testseiten: solange sie reine Entwürfe sind, wird der Entwurf geschrieben; sind sie veröffentlicht, läuft derselbe Weg wie --live.
"""
import argparse, base64, html, io, json, os, re, sys, time, urllib.error, urllib.request, uuid

from PIL import Image

CATALOG = "https://catalog.openknx.de/devices.json"
SITE = "https://openknx.atlassian.net/wiki"
GATEWAY = "https://api.atlassian.com/ex/confluence/0cf0cf6d-161c-4d51-8edf-659d1f18abaa/wiki"   # für Tokens mit Scopes (Servicekonto)
PROBLEMS = []        # übersprungene Seiten und Warnungen → Rückgabewert 1
LOCAL = None         # Ordner eines lokalen Katalogstands (--katalog)
SPACE_ID = "65700"
MESSAGE = "Automatischer Abgleich mit dem OpenKNX-Gerätekatalog"

# key: (Seiten-ID live, Seiten-ID Testseite, platform-Filter)
PAGES = {
    "openknx": ("582549506", "1205764097", None),
    "reg1": ("6258734", "1206911017", "REG1"),
    "up1": ("6553642", "1207468041", "UP1"),
}
# Reihenfolge und Überschriften wie auf den bestehenden Übersichten; leere Gruppen entfallen
GROUPS = [("universal", "Universal- / Logikmodule"), ("gateway", "Gateways und Koppler"), ("sensor", "Sensormodule"),
          ("actuator", "Aktormodule"), ("binary-input", "Binäreingänge"), ("control", "Taster und Bediengeräte"), ("other", "Sonstige")]
OLD = "alte Geräte"
STATUS = ["stable", "beta", "alpha", "deprecated"]   # Reihenfolge innerhalb einer Gruppe, danach Gerätenummer
LOZENGE = {"opensource": ("Green", "OpenKNX"), "kit": ("Yellow", "BAUSATZ"), "pcb": ("Purple", "PCB")}
UA = {"User-Agent": "catalog-wiki-sync"}


def get(url):
    return urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60).read()


def make_req(zugang):
    """REST-Aufruf gegen Confluence bauen: req(method, path relativ zu /wiki, data, headers). Wiederholt bei 429/5xx."""
    tok, mail, gateway = os.environ.get("ATL_TOKEN"), os.environ.get("ATL_EMAIL"), os.environ.get("ATL_GATEWAY", "1") != "0"
    if not tok:
        name = "atlassian-bot.env" if zugang == "bot" else "atlassian.env"
        p = os.path.join(os.environ.get("ATL_CREDENTIALS") or "credentials", name)
        t = open(p, encoding="utf-8").read()
        val = lambda n: (re.search(rf"^{n}=[ \t]*(\S*)", t, re.M) or [None, ""])[1]
        tok, mail, gateway = val("ATL_TOKEN"), val("ATL_EMAIL"), zugang == "bot"
        if not tok:
            raise SystemExit(f"ATL_TOKEN fehlt in {p}")
    base = GATEWAY if gateway else SITE
    auth = "Basic " + base64.b64encode(f"{mail}:{tok}".encode()).decode() if mail else "Bearer " + tok

    def req(method, path, data=None, headers=None):
        h = {"Authorization": auth, "Accept": "application/json"} | (headers or {})
        if isinstance(data, (dict, list)):
            data, h["Content-Type"] = json.dumps(data).encode(), "application/json"
        for attempt in range(6):
            try:
                b = urllib.request.urlopen(urllib.request.Request(base + path, data=data, headers=h, method=method), timeout=120).read()
                return json.loads(b) if b else None
            except urllib.error.HTTPError as e:
                if e.code not in (429, 502, 503, 504) or attempt == 5:
                    raise
                time.sleep(min(120, int(e.headers.get("Retry-After") or 0) or 10 * (attempt + 1)))
    return req


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def wiki_page_id(url):
    """links.wiki (device.openknx.de/<ID> oder direkter Seitenlink) → Confluence-Seiten-ID oder None."""
    if not url:
        return None
    if "/pages/" not in url:
        try:
            urllib.request.build_opener(_NoRedirect).open(urllib.request.Request(url, headers=UA), timeout=30)
            return None
        except urllib.error.HTTPError as e:
            url = e.headers.get("Location") or ""
    part = url.split("/pages/")[-1].split("/")[0].split("?")[0] if "/pages/" in url else ""
    return part if part.isdigit() else None


# ---------- Tabelle erzeugen ----------

def lozenge(colour, title):
    return (f'<ac:structured-macro ac:name="status"><ac:parameter ac:name="colour">{colour}</ac:parameter>'
            f'<ac:parameter ac:name="title">{title}</ac:parameter></ac:structured-macro>')


def tags(d):
    t = [LOZENGE[a] for a in d["availability"] if a in LOZENGE]
    return t[:1] + [("Red", "Deprecated")] if d["status"] == "deprecated" else t


def desc_lines(d):
    return [x.strip() for x in d.get("description", "").split("\n") if x.strip()]


def row(dev_id, d, title, size):
    e = html.escape
    img = (f'<ac:image ac:align="center" ac:layout="center" ac:original-height="{size[1]}" ac:original-width="{size[0]}" '
           f'ac:custom-width="true" ac:width="125"><ri:attachment ri:filename="{dev_id}.jpg" /></ac:image>') if d.get("image") else "<p />"
    name = f"<strong>{e(d['name'])}</strong>"
    if title:
        name = f'<ac:link><ri:page ri:content-title="{e(title)}" /><ac:link-body>{name}</ac:link-body></ac:link>'
    desc = "<br />".join(e(x) for x in desc_lines(d))
    return (f"<tr><td>{img}</td><td><p>{name} ({e(dev_id)})   {' '.join(lozenge(*t) for t in tags(d))} </p>"
            + (f"<p>{desc}</p>" if desc else "") + "</td></tr>")


def plan(devs, platform, titles):
    """Soll-Zeilen der Seite: Liste aus ('#', Überschrift) und (ID, Linktitel, Lozenges, Text, Bilddatei)."""
    devs = {k: v for k, v in devs.items() if platform is None or v.get("platform") == platform}
    out, used = [], set()
    for key, text in GROUPS + [(None, OLD)]:
        sel = [i for i, d in devs.items() if (d["status"] == "deprecated") == (key is None) and (key is None or d["category"] == key)]
        sel.sort(key=lambda i: (STATUS.index(devs[i]["status"]) if devs[i]["status"] in STATUS else len(STATUS),
                                int(devs[i].get("no") or "0xFFFFFF", 16)))   # erst Status, dann Gerätenummer
        if sel:
            out.append(("#", text))
            for i in sel:
                d = devs[i]
                out.append((i, titles.get(i), [t[1] for t in tags(d)], "\n".join(desc_lines(d)), i + ".jpg" if d.get("image") else None))
                used.add(i)
    if set(devs) - used:
        raise SystemExit(f"Geräte ohne Gruppe (unbekannte category): {sorted(set(devs) - used)}")
    return out


def table_rows(devs, platform, titles, sizes):
    rows = []
    for r in plan(devs, platform, titles):
        if r[0] == "#":
            rows.append(f'<tr><td data-highlight-colour="#f4f5f7" colspan="2"><h4><strong>{html.escape(r[1])}</strong></h4></td></tr>')
        else:
            rows.append(row(r[0], devs[r[0]], r[1], sizes.get(r[0])))
    return "".join(rows)


# ---------- vorhandene Seite lesen/ersetzen ----------

TABLE = re.compile(r"(<table\b[^>]*>(?:<colgroup>.*?</colgroup>)?<tbody>)(.*?)(</tbody></table>)", re.S)


def text(x):
    return re.sub(r"[ \u00a0\u200e]+", " ", html.unescape(re.sub(r"<[^>]+>", "", x))).strip()


def parse(storage):
    """Ist-Zeilen der ersten Tabelle, gleiche Form wie plan()."""
    m = TABLE.search(storage)
    if not m:
        raise SystemExit("keine Tabelle auf der Seite gefunden")
    out = []
    for r in re.findall(r"<tr\b.*?</tr>", m.group(2), re.S):
        h = re.search(r"<h4\b[^>]*>(.*?)</h4>", r, re.S)
        if h:
            out.append(("#", text(h.group(1))))
            continue
        cells = re.findall(r"<td\b[^>]*>(.*?)</td>", r, re.S)
        ps = re.findall(r"<p\b[^>]*>(.*?)</p>", cells[-1], re.S) or [""]
        head = re.sub(r"<ac:structured-macro.*?</ac:structured-macro>", "", ps[0], flags=re.S)
        i = re.search(r"\(([^()]+)\)\s*$", text(head))
        t = re.search(r'ri:content-title="([^"]+)"', ps[0])
        f = re.search(r'ri:filename="([^"]+)"', cells[0])
        loz = re.findall(r'<ac:parameter ac:name="title">([^<]*)</ac:parameter>', ps[0])
        desc = "\n".join(text(x) for p in ps[1:] for x in re.split(r"<br\s*/?>", p) if text(x))
        out.append((i.group(1).strip() if i else text(head), html.unescape(t.group(1)) if t else None, loz, desc,
                    html.unescape(f.group(1)) if f else None))
    return out


def replace_table(storage, rows):
    return TABLE.sub(lambda m: m.group(1) + rows + m.group(3), storage, count=1)


NOTE = ('<ac:structured-macro ac:name="info"><ac:rich-text-body><p>Diese Geräteübersicht wird automatisch aus dem '
        '<a href="https://catalog.openknx.de/devices.json">OpenKNX-Gerätekatalog</a> erzeugt. Änderungen bitte in der Geräte-Registry '
        '(<a href="https://github.com/OpenKNX/OGM-HardwareConfig">OGM-HardwareConfig</a>) vornehmen – Änderungen an der Tabelle '
        'auf dieser Seite werden beim nächsten Abgleich überschrieben.</p><p><em>Katalogstand: {stand}</em></p>'
        '</ac:rich-text-body></ac:structured-macro>')


def note(cat):
    """Hinweiskasten mit dem Stand des Katalogs (devices.json `generated`; ändert sich nur, wenn sich Katalogdaten ändern)."""
    g = cat["generated"]
    return NOTE.format(stand=f"{g[:10]} {g[11:16]} UTC")
# Hinweiskasten des Jobs: Info-Makro (oder vom Editor umgewandeltes Panel), das auf den Katalog verlinkt
NOTE_RE = re.compile(r'<ac:structured-macro\b[^>]*ac:name="info"(?:(?!</ac:structured-macro>).)*?catalog\.openknx\.de'
                     r'(?:(?!</ac:structured-macro>).)*</ac:structured-macro>'
                     r'|<ac:adf-extension>(?:(?!</ac:adf-extension>).)*?catalog\.openknx\.de(?:(?!</ac:adf-extension>).)*</ac:adf-extension>', re.S)


def note_text(storage):
    m = NOTE_RE.search(storage)
    return text(re.sub(r"<ac:adf-fallback>.*?</ac:adf-fallback>|<ac:adf-attribute\b.*?</ac:adf-attribute>|<ac:parameter\b.*?</ac:parameter>", "", m.group(0), flags=re.S)) if m else None


def strip_note(storage):
    return NOTE_RE.sub("", storage)


def set_note(storage, new):
    """Hinweiskasten aktualisieren bzw. direkt unter der Gerätetabelle einfügen."""
    if NOTE_RE.search(storage):
        return NOTE_RE.sub(lambda m: new, storage, count=1)
    return TABLE.sub(lambda m: m.group(0) + new, storage, count=1)


def norm(storage):
    """Storage so normalisieren, dass Entwurf und Live vergleichbar sind."""
    s = re.sub(r' (local-id|ac:local-id|ac:macro-id|ac:schema-version|ri:version-at-save)="[^"]*"', "", storage)
    s = re.sub(r'<ac:adf-attribute key="(local-id|containerLevel)">[^<]*</ac:adf-attribute>', "", s)
    s = re.sub(r"<ac:adf-fallback>.*?</ac:adf-fallback>", "", s, flags=re.S)
    s = re.sub(r"(\d+)\.0\b", r"\1", s)
    s = re.sub(r"<ac:structured-macro[^>]*>(?:<ac:parameter[^>]*>[^<]*</ac:parameter>)+</ac:structured-macro>",
               lambda m: "".join(sorted(re.findall(r"<ac:parameter.*?</ac:parameter>", m.group(0)))), s)
    return re.sub(r"\s+", " ", s)


def diff(ist, soll):
    """Lesbare Abweichungen Ist ↔ Soll."""
    out = []
    a = {r[0]: r for r in ist if r[0] != "#"}
    b = {r[0]: r for r in soll if r[0] != "#"}
    for i in a.keys() - b.keys():
        out.append(f"  entfällt: {i} (nicht im Katalog bzw. nicht auf dieser Plattform)")
    for i in b.keys() - a.keys():
        out.append(f"  neu: {i}")
    names = ("", "Link", "Lozenges", "Text", "Bild")
    for i in b.keys() & a.keys():
        for n in range(1, 5):
            x, y = a[i][n], b[i][n]
            if x != y and not (n == 2 and [v.upper() for v in x] == [v.upper() for v in y]):
                out.append(f"  {i}: {names[n]}\n      ist:  {x!r}\n      soll: {y!r}")

    def groups(rows):
        g, cur = {}, None
        for r in rows:
            if r[0] == "#":
                cur = r[1]
                g[cur] = []
            else:
                g.setdefault(cur, []).append(r[0])
        return g
    ga, gb = groups(ist), groups(soll)
    if [k for k in ga if ga[k]] != list(gb) or any(ga.get(k) != v for k, v in gb.items()):
        out.append("  Gruppen/Reihenfolge:\n      ist:  " + "; ".join(f"{k}: {', '.join(v) or '(leer)'}" for k, v in ga.items())
                   + "\n      soll: " + "; ".join(f"{k}: {', '.join(v)}" for k, v in gb.items()))
    return out


# ---------- Bilder ----------

_images = {}


def image(dev_id, d):
    """Katalogbild in Originalgröße, Metadaten verlustfrei entfernt → (Bytes, Breite, Höhe). Je Lauf nur einmal geladen."""
    if dev_id not in _images:
        data = open(os.path.join(LOCAL, "devices", "img", dev_id + ".jpg"), "rb").read() if LOCAL else get(d["image"])
        assert data[:2] == b"\xff\xd8", f"{dev_id}: kein JPEG"
        out, i = [data[:2]], 2
        while True:                      # Segmente bis zum Bilddatenstrom durchgehen, APP1–APP15 (außer Adobe APP14) und COM weglassen
            m = data[i + 1]
            if m == 0xDA:
                out.append(data[i:])
                break
            n = 2 + int.from_bytes(data[i + 2:i + 4], "big")
            if not (m == 0xFE or (0xE1 <= m <= 0xEF and m != 0xEE)):
                out.append(data[i:i + n])
            i += n
        clean = b"".join(out)
        im = Image.open(io.BytesIO(clean))
        left = [k for k in ("exif", "icc_profile", "xmp", "comment") if im.info.get(k)]
        if left:
            raise SystemExit(f"{dev_id}: Metadaten nicht entfernbar: {left}")
        _images[dev_id] = (clean, *im.size)
    return _images[dev_id]


def attachments(req, page, draft):
    """Anhänge der Seite: Dateiname (klein) → Versionskommentar."""
    have, start = {}, 0
    while True:
        r = req("GET", f"/rest/api/content/{page}/child/attachment?{'status=draft&' if draft else ''}limit=100&start={start}&expand=version")
        for x in r["results"]:
            have[x["title"].lower()] = x["version"].get("message") or ""
        if len(r["results"]) < 100:
            return have
        start += 100


def image_state(req, page, devs, ids, draft):
    """→ (Größen je Gerät, Geräte mit neu hochzuladendem Bild). Kommentar am Anhang: 'catalog <hash> <B>x<H>'."""
    have, sizes, todo = attachments(req, page, draft), {}, []
    for i in ids:
        if not devs[i].get("image"):
            continue
        m = re.fullmatch(r"catalog (\S+) (\d+)x(\d+)", have.get((i + ".jpg").lower(), ""))
        if m and m.group(1) == devs[i]["image"].split("?v=")[-1]:
            sizes[i] = (int(m.group(2)), int(m.group(3)))
        else:
            sizes[i] = image(i, devs[i])[1:]
            todo.append(i)
    return sizes, todo


def upload_images(req, page, devs, todo, draft):
    for i in todo:
        data, w, h = image(i, devs[i])
        tag, b = f"catalog {devs[i]['image'].split('?v=')[-1]} {w}x{h}", uuid.uuid4().hex
        body = (f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="{i}.jpg"\r\nContent-Type: image/jpeg\r\n\r\n').encode() \
            + data + (f'\r\n--{b}\r\nContent-Disposition: form-data; name="comment"\r\n\r\n{tag}\r\n'
                      f'--{b}\r\nContent-Disposition: form-data; name="minorEdit"\r\n\r\ntrue\r\n--{b}--\r\n').encode()
        req("PUT", f"/rest/api/content/{page}/child/attachment" + ("?status=draft" if draft else ""), data=body,
            headers={"X-Atlassian-Token": "nocheck", "Content-Type": f"multipart/form-data; boundary={b}"})


# ---------- Ablauf ----------

def sync_page(req, page, devs, platform, titles, new_note, write, source=None, force=False):
    """Seite `page` auf den Katalogstand bringen. source = Seite, deren Body als Vorlage dient (Testseite: die Live-Seite)."""
    live = req("GET", f"/api/v2/pages/{page}?body-format=storage")
    is_draft = live["status"] == "draft"
    base = live["body"]["storage"]["value"]
    if source:
        base = req("GET", f"/api/v2/pages/{source}?body-format=storage")["body"]["storage"]["value"]
    soll = plan(devs, platform, titles)
    cur = live["body"]["storage"]["value"]
    d = diff(parse(cur) if TABLE.search(cur) else [], soll)
    if note_text(cur) != note_text(new_note):
        d.append("  Hinweiskasten „automatisch erzeugt“: " + ("fehlt" if note_text(cur) is None else f"{note_text(cur)[-36:]!r} → {note_text(new_note)[-36:]!r}"))
    rest = lambda x: norm(strip_note(TABLE.sub("", x, count=1)))   # Seite ohne Tabelle und Hinweis (Spaltenbreiten stellt der Editor selbst um)
    ids = [r[0] for r in soll if r[0] != "#"]
    sizes, imgs = image_state(req, page, devs, ids, is_draft)
    if force:      # Probelauf des ganzen Schreibwegs: ein Bild neu hochladen und die Seite auch ohne Abweichung schreiben
        imgs = imgs or ids[:1]
    print(f"\n{live['title']} ({page}, {'Entwurf' if is_draft else 'veröffentlicht v' + str(live['version']['number'])}): "
          f"{len(ids)} Geräte, {len(d)} Abweichungen, {len(imgs)} Bilder neu")
    print("\n".join(d))
    if not write or not (force or d or imgs or (source and rest(base) != rest(cur))):
        return
    if not is_draft:
        try:
            dp = req("GET", f"/api/v2/pages/{page}?get-draft=true&body-format=storage")
            dr = dp["body"]["storage"]["value"]
            if dp["version"]["createdAt"] < live["version"]["createdAt"]:
                dr = cur    # Entwurf seit der letzten Veröffentlichung nicht angefasst: veraltet, keine offenen Änderungen
        except urllib.error.HTTPError as e:   # 404: es gibt keinen Entwurf neben der veröffentlichten Fassung
            if e.code != 404:
                raise
            dr = cur
        if parse(dr) != parse(cur) or note_text(dr) != note_text(cur) or rest(dr) != rest(cur):
            print("  ÜBERSPRUNGEN: Der Entwurf enthält unveröffentlichte Änderungen. Erst veröffentlichen oder verwerfen.")
            PROBLEMS.append(page)
            return
    upload_images(req, page, devs, imgs, is_draft)
    body = set_note(replace_table(base, table_rows(devs, platform, titles, sizes)), new_note)
    v = live["version"]["number"]
    req("PUT", f"/api/v2/pages/{page}", {"id": page, "status": "draft" if is_draft else "current", "title": live["title"],
                                          "body": {"representation": "storage", "value": body},
                                          "version": {"number": v if is_draft else v + 1, "message": MESSAGE}})
    if not is_draft:
        # Der Entwurf im Editor bleibt nach dem REST-Publish auf dem alten Stand stehen → auf den neuen Stand ziehen,
        # sonst sieht der nächste Bearbeiter die alte Tabelle und der nächste Lauf überspringt die Seite.
        try:
            dv = req("GET", f"/api/v2/pages/{page}?get-draft=true")["version"]["number"]
            req("PUT", f"/api/v2/pages/{page}", {"id": page, "status": "draft", "title": live["title"],
                                                  "body": {"representation": "storage", "value": body}, "version": {"number": dv}})
        except urllib.error.HTTPError as e:
            if e.code != 404:
                print(f"  WARNUNG: Entwurf konnte nicht nachgezogen werden (HTTP {e.code}) – Seite im Editor prüfen.")
                PROBLEMS.append(page)
    print(f"  {'Entwurf geschrieben' if is_draft else 'VERÖFFENTLICHT v' + str(v + 1)}: "
          f"https://openknx.atlassian.net/wiki/spaces/OpenKNX/pages/{'edit-v2/' if is_draft else ''}{page}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--test", action="store_true"), ap.add_argument("--live", action="store_true")
    ap.add_argument("--wirklich", action="store_true"), ap.add_argument("--nur", nargs="+", choices=list(PAGES), default=list(PAGES))
    ap.add_argument("--zugang", choices=["nutzer", "bot"], default="nutzer", help="welche Datei in credentials/ (ohne ATL_TOKEN in der Umgebung)")
    ap.add_argument("--katalog", help="Ordner mit devices.json und devices/img/ statt catalog.openknx.de")
    ap.add_argument("--force", action="store_true", help="Schreibweg erzwingen (nur zusammen mit --test)")
    a = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf8")
    global LOCAL
    LOCAL = a.katalog
    req = make_req(a.zugang)
    if a.force and not a.test:
        raise SystemExit("--force nur zusammen mit --test.")

    cat = json.loads(open(os.path.join(LOCAL, "devices.json"), encoding="utf-8").read() if LOCAL else get(CATALOG))
    devs = {k: v for k, v in cat["data"].items() if v.get("kind") == "openknx"}
    titles = {}
    for k, v in devs.items():
        p = wiki_page_id((v.get("links") or {}).get("wiki"))
        if p:
            titles[k] = req("GET", f"/api/v2/pages/{p}")["title"]
    print(f"Katalog {cat['generated']}: {len(devs)} OpenKNX-Geräte, ohne Wiki-Seite: {[k for k in devs if k not in titles]}")
    if a.live and not a.wirklich:
        raise SystemExit("--live veröffentlicht die echten Seiten: nur mit --wirklich.")
    for key in a.nur:
        live_id, test_id, platform = PAGES[key]
        if a.test:
            if not test_id:
                t = req("GET", f"/api/v2/pages/{live_id}")["title"]
                test_id = req("POST", "/api/v2/pages", {"spaceId": SPACE_ID, "status": "draft", "parentId": live_id,
                                                        "title": f"TEST {t} (automatisch aus dem Katalog)",
                                                        "body": {"representation": "storage", "value": "<p>wird erzeugt …</p>"}})["id"]
                print(f"\nNEUE TESTSEITE für {key}: {test_id}  → bitte in PAGES eintragen")
            sync_page(req, test_id, devs, platform, titles, note(cat), True, source=live_id, force=a.force)
        else:
            sync_page(req, live_id, devs, platform, titles, note(cat), a.live)
    if PROBLEMS:
        raise SystemExit(f"\nNicht alles abgeglichen – Seiten: {PROBLEMS}")


if __name__ == "__main__":
    main()
