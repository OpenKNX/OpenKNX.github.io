"""Release-Teil des Aggregators: erzeugt applications.json, releases.json und je Gerät die Applikationen.

Quellen:
  - Applikationsliste applications/*.json aus OGM-HardwareConfig (dort geprüft): Stammdaten, Varianten und die Repos,
    die eingesammelt werden
  - GitHub-API je Repo der Liste: archived, bei vollen Einträgen alle Releases (ohne Entwürfe) mit den Zip-Assets
  - data/openknx-release.json in den Release-Zips; gelesen werden nur Inhaltsverzeichnis und diese eine Datei
    (HTTP-Range), nicht das ganze Zip
  - data/legacy-releases.json für Zips ohne openknx-release.json (eingefroren, von Hand nachgezogen)

Regeln:
  - Ein Eintrag je Zip. Ein Zip, das in legacy-releases.json steht (gleiche url), kommt nur von dort. Ein Zip ohne
    openknx-release.json, das nicht in legacy-releases.json steht, wird weggelassen, ebenso eines, dessen
    openknx-release.json nach release/schema.json der Registry ungültig ist (Hinweis).
  - Zuordnung: Ein Zip gehört zu der Applikation seines Repos (bei Legacy-Einträgen das Repo aus der url), in deren
    variants seine appId steht; gibt es keine, wird es mit Hinweis weggelassen. application im Zip zählt nicht.
  - applications.json: je Applikation der Liste ein Eintrag mit name als Schlüssel: der Eintrag ohne Kopf, dazu kind
    aus publisher, repo der Datei, archived aus GitHub; ein relatives links.docs wird zur URL auf den Default-Branch.
    variants: alle AppIds der Liste mit type, dazu buildSuffixText und translations aus dem maßgeblichen Release der
    AppId (höchste Version, dann das spätere published); ein leeres buildSuffixText fehlt (kein Zusatz). Basismodus (catalog basic): variants je AppId leer, keine Releases.
    Reihenfolge: nach der kleinsten AppId, dann nach name.
  - releases.json: je Applikation mit vollem Eintrag ihre Releases, neueste zuerst. notes ist die Beschreibung des
    GitHub-Release (Zeilenenden \n, fehlt, wenn leer), bei Legacy-Einträgen die des Release mit page als html_url.
  - Applikationen je Gerät: { since, last } über alle Releases mit Typ release, die ein Binary mit dieser
    deviceId enthalten.
"""
import io
import json
import os
import re
import struct
import urllib.request
import zipfile
import zlib

UA = {"User-Agent": "OpenKNX-catalog"}
API = "https://api.github.com"
HEAD = ("$schema", "OpenKnxContentType", "OpenKnxFormatVersion")
FIRMWARE_FIELDS = ["name", "deviceId", "processor", "featureSet", "upload", "firmware", "ota"]
RELEASE_FIELDS = ["appId", "type", "beta", "version", "built"]
VARIANT_FIELDS = ["buildSuffixText", "translations"]  # je Variante, nur in applications.json
RELEASE_JSON = re.compile(r"(^|/)data/openknx-release\.json$", re.I)
REPO_IN_URL = re.compile(r"^(https://github\.com/[^/]+/[^/]+)/")


# ---------- Zip per HTTP-Range ----------

def _range(url, start, end=None):
    """Bytes start..end (einschließlich) oder bei start < 0 die letzten -start Bytes; liefert (daten, gesamtgröße).
    Antwortet der Server ohne Range mit der ganzen Datei, ist das Ergebnis (None, datei)."""
    if start < 0:  # GitHub kennt keine Suffix-Range (bytes=-n): erst die Größe, dann das Ende
        body, total = _range(url, 0, 0)
        if body is None:
            return body, total
        return _range(url, max(0, total + start), total - 1)
    req = urllib.request.Request(url, headers={**UA, "Range": f"bytes={start}-{'' if end is None else end}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        body = r.read()
        if r.status == 200:
            return None, body
        total = int(r.headers.get("Content-Range", "/0").rsplit("/", 1)[-1] or 0)
        return body, total


def zip_member(url, pattern, fetch=_range):
    """Inhalt der ersten Datei im Zip, deren Name auf pattern passt, oder None."""
    tail, total = fetch(url, -65557)
    if tail is None:  # ganze Datei erhalten
        z = zipfile.ZipFile(io.BytesIO(total))
        name = next((n for n in z.namelist() if pattern.search(n)), None)
        return z.read(name) if name else None
    eocd = tail.rfind(b"PK\x05\x06")
    if eocd < 0:
        raise ValueError("kein Zip-Inhaltsverzeichnis")
    cd_size, cd_off = struct.unpack_from("<II", tail, eocd + 12)
    tail_start = total - len(tail)
    if cd_off >= tail_start:
        cd = tail[cd_off - tail_start: cd_off - tail_start + cd_size]
    else:
        cd, _ = fetch(url, cd_off, cd_off + cd_size - 1)
    pos = 0
    while pos + 46 <= len(cd) and cd[pos:pos + 4] == b"PK\x01\x02":
        method, = struct.unpack_from("<H", cd, pos + 10)
        csize, = struct.unpack_from("<I", cd, pos + 20)
        nlen, xlen, clen = struct.unpack_from("<HHH", cd, pos + 28)
        loff, = struct.unpack_from("<I", cd, pos + 42)
        # ältere Zips (Compress-Archive) trennen mit "\"; zipfile normalisiert das ebenso
        name = cd[pos + 46: pos + 46 + nlen].decode("utf-8", "replace").replace("\\", "/")
        pos += 46 + nlen + xlen + clen
        if not pattern.search(name):
            continue
        head, _ = fetch(url, loff, loff + 30 + nlen + 1024 + csize)
        lnlen, lxlen = struct.unpack_from("<HH", head, 26)
        start = 30 + lnlen + lxlen
        if len(head) < start + csize:
            head, _ = fetch(url, loff, loff + start + csize - 1)
        data = head[start: start + csize]
        if method == 0:
            return data
        if method == 8:
            return zlib.decompress(data, -15)
        raise ValueError(f"{name}: Kompression {method} nicht unterstützt")
    return None


def read_release_json(url, fetch=_range):
    """openknx-release.json aus dem Zip unter url; None, wenn das Zip keine hat."""
    raw = zip_member(url, RELEASE_JSON, fetch)
    return json.loads(raw.decode("utf-8-sig")) if raw is not None else None


# ---------- Liste und GitHub ----------

def load_registry(appdir):
    """Applikationen aus applications/*.json als [(name, repo, eintrag)], eintrag ohne Kopf."""
    apps = []
    for f in sorted(os.listdir(appdir), key=str.lower):
        if not f.endswith(".json") or f == "schema.json":
            continue
        with open(os.path.join(appdir, f), encoding="utf-8-sig") as fh:
            data = json.load(fh)
        apps.append((data["name"], data["repo"], {k: v for k, v in data.items() if k not in HEAD}))
    return apps


def _api(path, token):
    headers = {**UA, "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with urllib.request.urlopen(urllib.request.Request(API + path, headers=headers), timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch_github(apps, token=None, api=_api):
    """{repo: {archived, releases}} für die Repos der Liste, releases nur bei vollen Einträgen, ohne Entwürfe;
    dazu die Warnungen für nicht erreichbare Repos (die fehlen im Ergebnis)."""
    voll = {repo for _, repo, a in apps if "catalog" not in a}
    github, warnungen = {}, []
    for repo in sorted({repo for _, repo, _ in apps}, key=str.lower):
        path = "/repos/" + repo.split("github.com/", 1)[-1].strip("/")
        try:
            info = {"archived": api(path, token)["archived"]}
            if repo in voll:
                info["releases"] = []
                page = 1
                while True:
                    batch = api(f"{path}/releases?per_page=100&page={page}", token)
                    info["releases"] += [r for r in batch if not r.get("draft")]
                    if len(batch) < 100:
                        break
                    page += 1
        except (OSError, ValueError, KeyError) as ex:  # URLError und HTTPError sind OSError
            warnungen.append(f"{repo} nicht erreichbar ({ex}): ohne archived und ohne Releases von GitHub")
            continue
        github[repo] = info
    return github, warnungen


# ---------- Aufbau ----------

def version_key(v):
    try:
        return tuple(int(x) for x in v.split("."))
    except (AttributeError, ValueError):
        return None


def _notes(body):
    """Release-Notes aus der Beschreibung des GitHub-Release, Zeilenenden \\n; None, wenn leer."""
    text = (body or "").replace("\r\n", "\n").strip()
    return text or None


def _entry(rj, url, digest, page, published, notes=None):
    e = {k: rj[k] for k in RELEASE_FIELDS if k in rj}
    e["firmwares"] = [{k: b[k] for k in FIRMWARE_FIELDS if k in b} for b in rj.get("firmwares", [])]
    e["url"] = url
    if digest:
        e["digest"] = digest
    e["page"] = page
    e["published"] = published
    if notes:
        e["notes"] = notes
    return e


def build(apps, github, legacy, read_zip=read_release_json, check=None):
    """Liefert (releases_data, applications_data, hinweise).

    apps: load_registry(); github: fetch_github(); legacy: data der legacy-releases.json;
    read_zip(url) -> openknx-release.json oder None (None für alle: Zips nicht lesen);
    check(openknx-release.json) -> Liste der Schemafehler (None: keine Prüfung)."""
    hinweise = []
    voll = [(name, repo, a) for name, repo, a in apps if "catalog" not in a]

    def zuordnen(repo, app_id):
        """name der Applikation des Repos mit app_id in variants (bei mehreren die ohne supersededBy) oder None."""
        treffer = [(name, a) for name, r, a in voll if r.lower() == repo.lower() and app_id in a["variants"]]
        treffer.sort(key=lambda x: "supersededBy" in x[1])
        return treffer[0][0] if treffer else None

    nach_app = {name: [] for name, _, _ in voll}
    variante = {}  # id(Eintrag) -> buildSuffixText und translations
    legacy_urls = {e["url"] for a in legacy.values() for e in a["releases"]}
    notes = {rel.get("html_url"): _notes(rel.get("body")) for g in github.values() for rel in g.get("releases", [])}
    for repo in sorted({repo for _, repo, _ in voll}, key=str.lower):
        for rel in github.get(repo, {}).get("releases", []):
            for asset in rel.get("assets", []):
                url = asset.get("browser_download_url", "")
                if not asset.get("name", "").lower().endswith(".zip") or url in legacy_urls:
                    continue
                ort = f"{repo} {rel.get('tag_name')} {asset['name']}"
                try:
                    rj = read_zip(url)
                except (OSError, ValueError, zipfile.BadZipFile) as ex:
                    hinweise.append(f"{ort}: nicht lesbar ({ex}), ausgelassen")
                    continue
                if rj is None:
                    continue  # ohne openknx-release.json und nicht in legacy-releases.json
                fehler = check(rj) if check else []
                if fehler:
                    hinweise.append(f"{ort}: openknx-release.json ungültig nach release/schema.json ({fehler[0]}), ausgelassen")
                    continue
                name = zuordnen(repo, rj.get("appId"))
                if not name:
                    hinweise.append(f"{ort}: AppId {rj.get('appId')} steht bei keiner Applikation des Repos, ausgelassen")
                    continue
                e = _entry(rj, url, asset.get("digest"), rel.get("html_url"), rel.get("published_at"),
                           notes.get(rel.get("html_url")))
                nach_app[name].append(e)
                variante[id(e)] = {k: rj[k] for k in VARIANT_FIELDS if k in rj}

    ohne = {}  # (repo, appId) -> Anzahl Legacy-Einträge ohne Applikation
    for a in legacy.values():
        for le in a["releases"]:
            m = REPO_IN_URL.match(le["url"])
            repo = m.group(1) if m else ""
            name = zuordnen(repo, le.get("appId"))
            if not name:
                ohne[(repo, le.get("appId"))] = ohne.get((repo, le.get("appId")), 0) + 1
                continue
            e = {k: v for k, v in le.items() if k != "productName" and k not in VARIANT_FIELDS}
            if notes.get(le.get("page")):
                e["notes"] = notes[le["page"]]
            nach_app[name].append(e)
            variante[id(e)] = {k: le[k] for k in VARIANT_FIELDS if k in le}
    for (repo, app_id), n in sorted(ohne.items(), key=lambda x: (x[0][0].lower(), str(x[0][1]))):
        hinweise.append(f"legacy-releases.json: {n} Einträge von {repo or '?'} mit AppId {app_id} "
                        "stehen bei keiner Applikation des Repos, ausgelassen")

    releases = {}
    applications = {}
    for name, repo, a in sorted(apps, key=lambda x: x[0].lower()):
        gh = github.get(repo, {})
        eintrag = {}
        for k, v in a.items():
            if k in ("name", "repo", "links", "variants"):
                continue
            eintrag[k] = v
            if k == "publisher":
                eintrag["kind"] = "openknx" if v == "OpenKNX" else "third-party"
        eintrag["repo"] = repo
        if "archived" in gh:
            eintrag["archived"] = gh["archived"]
        if a.get("links"):
            links = dict(a["links"])
            if "docs" in links and not re.match(r"https?://", links["docs"]):
                links["docs"] = f"{repo}/blob/HEAD/{links['docs'].lstrip('/')}"
            eintrag["links"] = links
        if "catalog" not in a:
            liste = sorted(nach_app[name], key=lambda e: e["published"] or "", reverse=True)
            releases[name] = {"releases": liste}
            variants = {}
            for app_id, v in sorted(a["variants"].items()):
                variants[app_id] = {"type": v["type"]}
                gruppe = [e for e in liste if e.get("appId") == app_id]
                if gruppe:
                    m = max(gruppe, key=lambda e: (version_key(e.get("version")) or (), e.get("published") or ""))
                    variants[app_id].update({k: v for k, v in variante[id(m)].items() if v != ""})
            eintrag["variants"] = variants
        else:
            eintrag["variants"] = {app_id: {} for app_id in sorted(a["variants"])}
        applications[name] = eintrag
    applications = dict(sorted(applications.items(),
                               key=lambda x: (min((int(i, 16) for i in x[1]["variants"]), default=1 << 16), x[0].lower())))
    return releases, applications, hinweise


def device_applications(releases, known_ids):
    """{deviceId: {app: {since, last}}} für bekannte Geräte und die Liste unbekannter deviceIds mit Anzahl."""
    spannen = {}
    unbekannt = {}
    for key, a in releases.items():
        for e in a["releases"]:
            for b in e.get("firmwares", []):
                did = b.get("deviceId")
                if not did:
                    continue
                if did not in known_ids:
                    unbekannt[did] = unbekannt.get(did, 0) + 1
                    continue
                v = e.get("version")
                if e.get("type") != "release" or version_key(v) is None:
                    continue
                s = spannen.setdefault(did, {}).setdefault(key, [v, v])
                if version_key(v) < version_key(s[0]):
                    s[0] = v
                if version_key(v) > version_key(s[1]):
                    s[1] = v
    erg = {did: {app: {"since": s[0], "last": s[1]} for app, s in sorted(apps.items(), key=lambda x: x[0].lower())}
           for did, apps in spannen.items()}
    return erg, dict(sorted(unbekannt.items()))


def load_json(src):
    """Datei oder https-URL."""
    if re.match(r"https?://", src):
        with urllib.request.urlopen(urllib.request.Request(src, headers=UA), timeout=60) as r:
            return json.loads(r.read().decode("utf-8-sig"))
    with open(src, encoding="utf-8-sig") as fh:
        return json.load(fh)
