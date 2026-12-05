"""Release-Teil des Aggregators: erzeugt releases.json und applications.json und je Gerät die Applikationen.

Quellen:
  - GitHub-Daten der Applikations-Repos aus der releases.json von update_releases.py (Repos nach app_config.py,
    je Release tag_name, html_url, published_at und die Assets mit browser_download_url und digest)
  - data/openknx-release.json in den Release-Zips; gelesen werden nur Inhaltsverzeichnis und diese eine Datei
    (HTTP-Range), nicht das ganze Zip
  - data/legacy-releases.json für Zips ohne openknx-release.json (eingefroren, von Hand nachgezogen)

Regeln:
  - Ein Eintrag je Zip. Ein Zip, das in legacy-releases.json steht (gleiche url), kommt nur von dort. Ein Zip ohne
    openknx-release.json, das nicht in legacy-releases.json steht, wird weggelassen.
  - Schlüssel der Applikation: application.name der openknx-release.json, sonst der Repo-Name ohne "OAM-".
    Legacy-Einträge werden über ihre appId zugeordnet: Gibt es ein Release mit openknx-release.json, application
    und derselben AppId, gehört der Eintrag zu dessen application.name, sonst bleibt der Schlüssel der Legacy-Datei.
  - applications.json: je Applikation aus releases.json ein Eintrag. Maßgeblich ist ein Release: höchste Version
    unter Label release, gibt es keins, unter allen; bei gleicher Version das spätere published, dann die kleinere
    AppId. Daraus die Stammdaten (application, relatives links.docs wird zur URL auf dessen Tag); ohne application
    nur repo, archived, variants und dessen productName (openknx-release.json ohne application oder Eintrag der
    Legacy-Datei). repo und archived aus GitHub, variants je AppId label, buildSuffixText und translations aus dem
    maßgeblichen Release dieser AppId. productName, buildSuffixText und translations kommen nicht in releases.json.
  - Applikationen je Gerät: { since, last } über alle Releases mit Label release, die ein Binary mit dieser
    deviceId enthalten.
"""
import io
import json
import re
import struct
import urllib.error
import urllib.request
import zipfile
import zlib

UA = {"User-Agent": "OpenKNX-catalog"}
BINARY_FIELDS = ["name", "deviceId", "processor", "featureSet", "upload", "firmware", "ota"]
RELEASE_FIELDS = ["appId", "label", "beta", "version", "built"]
VARIANT_FIELDS = ["buildSuffixText", "translations"]  # je Variante, nur in applications.json
RELEASE_JSON = re.compile(r"(^|/)data/openknx-release\.json$", re.I)
REPO_IN_URL = re.compile(r"^https://github\.com/[^/]+/([^/]+)/")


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


# ---------- Aufbau ----------

def repo_key(repo):
    return repo[4:] if repo.startswith("OAM-") else repo


def version_key(v):
    try:
        return tuple(int(x) for x in v.split("."))
    except (AttributeError, ValueError):
        return None


def massgeblich(liste):
    """Das maßgebliche Release aus [(eintrag, repo, tag, application)]: höchste Version unter Label release,
    sonst unter allen; bei gleicher Version das spätere published, dann die kleinere AppId."""
    kandidaten = [x for x in liste if x[0].get("label") == "release"] or liste

    def rang(x):
        e = x[0]
        try:
            app_id = -int(e.get("appId", ""), 16)
        except ValueError:
            app_id = 0
        return version_key(e.get("version")) or (), e.get("published") or "", app_id

    return max(kandidaten, key=rang)


def _entry(rj, url, digest, page, published):
    e = {k: rj[k] for k in RELEASE_FIELDS if k in rj}
    e["binaries"] = [{k: b[k] for k in BINARY_FIELDS if k in b} for b in rj.get("binaries", [])]
    e["url"] = url
    if digest:
        e["digest"] = digest
    e["page"] = page
    e["published"] = published
    return e


def build(github, legacy, read_zip=read_release_json):
    """Liefert (releases_data, applications_data, hinweise).

    github: data der releases.json von update_releases.py; legacy: data der legacy-releases.json;
    read_zip(url) -> openknx-release.json oder None (None für alle: Zips nicht lesen)."""
    hinweise = []
    legacy_urls = {e["url"] for a in legacy.values() for e in a["releases"]}
    neu = []  # (schlüssel, eintrag, repo, tag, application, productName, Variantenfelder)
    for repo, info in github.items():
        for rel in info.get("releases", []):
            for asset in rel.get("assets", []):
                url = asset.get("browser_download_url", "")
                if not asset.get("name", "").lower().endswith(".zip") or url in legacy_urls:
                    continue
                try:
                    rj = read_zip(url)
                except (OSError, ValueError, zipfile.BadZipFile, urllib.error.URLError) as ex:
                    hinweise.append(f"{repo} {rel.get('tag_name')} {asset['name']}: nicht lesbar ({ex}), ausgelassen")
                    continue
                if rj is None:
                    continue  # ohne openknx-release.json und nicht in legacy-releases.json
                app = rj.get("application")
                key = app["name"] if app and app.get("name") else repo_key(repo)
                e = _entry(rj, url, asset.get("digest"), rel.get("html_url"), rel.get("published_at"))
                neu.append((key, e, repo, rel.get("tag_name"), app, None if app else rj.get("productName"),
                            {k: rj[k] for k in VARIANT_FIELDS if k in rj}))

    # Zuordnung der Legacy-Einträge über die AppId
    app_of_id = {}
    for key, e, _, _, app, _, _ in sorted(neu, key=lambda x: x[1]["published"] or ""):
        if app and "appId" in e:
            app_of_id[e["appId"]] = key
    alle = list(neu)
    for lkey, a in legacy.items():
        for le in a["releases"]:
            m = REPO_IN_URL.match(le["url"])
            e = {k: v for k, v in le.items() if k != "productName" and k not in VARIANT_FIELDS}
            alle.append((app_of_id.get(le.get("appId"), lkey), e, m.group(1) if m else None, None, None,
                         le.get("productName"), {k: le[k] for k in VARIANT_FIELDS if k in le}))

    nach_app = {}
    namen = {}  # id(Eintrag) -> productName aus openknx-release.json ohne application oder aus der Legacy-Datei
    variante = {}  # id(Eintrag) -> buildSuffixText und translations
    for key, e, repo, tag, app, pn, vf in alle:
        nach_app.setdefault(key, []).append((e, repo, tag, app))
        if pn:
            namen[id(e)] = pn
        variante[id(e)] = vf
    releases = {}
    applications = {}
    for key in sorted(nach_app, key=str.lower):
        liste = sorted(nach_app[key], key=lambda x: x[0]["published"] or "", reverse=True)
        releases[key] = {"releases": [e for e, _, _, _ in liste]}
        m_e, repo, tag, app = massgeblich(liste)
        gh = github.get(repo, {})
        repo_url = gh.get("repo_url") or f"https://github.com/OpenKNX/{repo}"
        eintrag = {}
        if app:
            eintrag.update({k: v for k, v in app.items() if k not in ("name", "links")})
        elif id(m_e) in namen:
            eintrag["productName"] = namen[id(m_e)]
        eintrag["repo"] = repo_url
        if "archived" in gh:
            eintrag["archived"] = gh["archived"]
        if app and app.get("links"):
            links = dict(app["links"])
            if "docs" in links and not re.match(r"https?://", links["docs"]):
                links["docs"] = f"{repo_url}/blob/{tag}/{links['docs'].lstrip('/')}"
            eintrag["links"] = links
        je_app_id = {}
        for x in liste:
            if "appId" in x[0]:
                je_app_id.setdefault(x[0]["appId"], []).append(x)
        variants = {}
        for app_id, gruppe in je_app_id.items():
            e = massgeblich(gruppe)[0]
            variants[app_id] = {k: e[k] for k in ("label",) if k in e}
            variants[app_id].update(variante[id(e)])
        eintrag["variants"] = dict(sorted(variants.items()))
        applications[key] = eintrag
    return releases, applications, hinweise


def device_applications(releases, known_ids):
    """{deviceId: {app: {since, last}}} für bekannte Geräte und die Liste unbekannter deviceIds mit Anzahl."""
    spannen = {}
    unbekannt = {}
    for key, a in releases.items():
        for e in a["releases"]:
            for b in e.get("binaries", []):
                did = b.get("deviceId")
                if not did:
                    continue
                if did not in known_ids:
                    unbekannt[did] = unbekannt.get(did, 0) + 1
                    continue
                v = e.get("version")
                if e.get("label") != "release" or version_key(v) is None:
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
