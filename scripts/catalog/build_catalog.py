"""Aggregator: erzeugt devices.json, applications.json, releases.json und die Bilder für catalog.openknx.de.

Liest die Gerätedateien und die Applikationsliste aus OGM-HardwareConfig (devices/*.json, applications/*.json, dort
geprüft), die Bilder aus data/devices/img/ (mit check_images.py geprüft), für die Repos der Liste die GitHub-API
(Token aus GITHUB_TOKEN) und die Release-Zips, und schreibt
  <out>/devices.json
  <out>/devices/img/<DEVICE_ID>.jpg      (unverändert kopiert; nicht mehr vorhandene werden entfernt)
  <out>/applications.json, <out>/releases.json   (Release-Teil, siehe releases.py)

Ergänzt gegenüber den Gerätedateien:
  - Dateikopf OpenKnxContentType, OpenKnxFormatVersion, generated, source (auch in applications.json)
  - id als Schlüssel unter data, Geräte aufsteigend nach no
  - kind: openknx, wenn vendor = OpenKNX, sonst third-party
  - ip: true, wenn network lan oder wlan enthält
  - links.wiki: https://device.openknx.de/<id>, wenn die Gerätedatei keinen wiki-Link hat und diese URL erreichbar
    ist (dort ist eine Weiterleitung eingetragen); explizite wiki-Links werden ebenfalls geprüft, aber nur gemeldet
  - image: URL des Bildes, wenn data/devices/img/<id>.jpg existiert, mit ?v=<8 Zeichen SHA-256 des Bildes>; so ändert
    ein neues Bild devices.json, und catalog.openknx.de (update.php) sowie Clients erkennen es
  - applications: je Applikation { since, last } aus releases.json (Releases mit Typ release, die ein Binary für
    das Gerät enthalten)

generated und source ändern sich nur, wenn sich data geändert hat, damit der zeitgesteuerte Lauf keine leeren
Commits erzeugt. Arrays und Objekte nur aus Einzelwerten stehen in einer Zeile (wie in den Gerätedateien).
Unbekannte deviceIds in Releases und nicht erreichbare Repos sind Warnungen (Ausgabe und Job-Summary), kein Abbruch.
Schemas: Eine nach release/schema.json der Registry ungültige openknx-release.json ist ein Hinweis, das Zip fehlt.
Ist legacy-releases.json nach data/legacy-releases.schema.json oder eine der drei Ausgabedateien nach ihrem Schema
in docs/catalog/schema/ ungültig, bricht der Lauf ab, bevor er eine der drei Dateien schreibt.

Aufruf: python scripts/catalog/build_catalog.py --registry <OGM-HardwareConfig> [--images data/devices/img]
        [--out docs/catalog] [--base-url https://catalog.openknx.de] [--no-link-check]
        [--legacy data/legacy-releases.json] [--no-github] [--no-zips]
"""
import argparse
import datetime
import hashlib
import json
import os
import shutil
import subprocess
import urllib.error
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import releases as rel  # noqa: E402

IP_NETWORKS = {"lan", "wlan"}
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ORDER = ["name", "no", "vendor", "maintainer", "kind", "category", "platform", "formFactor", "mcu", "network",
         "ip", "power", "status", "availability", "description", "translations", "links", "image", "applications"]


def link_ok(url):
    """True = erreichbar (Weiterleitungen gefolgt), False = HTTP-Fehler (z. B. 404), None = Netzwerkfehler."""
    req = urllib.request.Request(url, headers={"User-Agent": "OpenKNX-catalog"})
    try:
        with urllib.request.urlopen(req, timeout=30):
            return True
    except urllib.error.HTTPError:
        return False
    except (urllib.error.URLError, OSError):
        return None


def load_validators(registry):
    """Prüfer je Schema: devices, applications, releases (docs/catalog/schema/), legacy
    (data/legacy-releases.schema.json) und release (release/schema.json der Registry, fehlt bei älterem Stand)."""
    from jsonschema import Draft202012Validator
    from referencing import Registry, Resource
    paths = {name: os.path.join(ROOT, "docs", "catalog", "schema", f"{name}.schema.json")
             for name in ("devices", "applications", "releases")}
    paths["legacy"] = os.path.join(ROOT, "data", "legacy-releases.schema.json")
    paths["release"] = os.path.join(registry, "release", "schema.json")
    schemas = {}
    for name, path in paths.items():
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as fh:
                schemas[name] = json.load(fh)
    reg = Registry().with_resources((s["$id"], Resource.from_contents(s)) for s in schemas.values())
    return {name: Draft202012Validator(s, registry=reg) for name, s in schemas.items()}


def schema_errors(validator, doc):
    """Schemafehler als Texte mit Pfad, sortiert."""
    return sorted(f"{'/'.join(map(str, e.absolute_path)) or '(Wurzel)'}: {e.message}" for e in validator.iter_errors(doc))


def registry_sha(path):
    try:
        return subprocess.run(["git", "-C", path, "rev-parse", "HEAD"], capture_output=True, text=True,
                              check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "v1"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--registry", required=True, help="Checkout von OGM-HardwareConfig")
    ap.add_argument("--images", default=os.path.join("data", "devices", "img"))
    ap.add_argument("--out", default=os.path.join("docs", "catalog"))
    ap.add_argument("--base-url", default="https://catalog.openknx.de")
    ap.add_argument("--no-link-check", action="store_true", help="wiki-Links nicht prüfen (offline)")
    ap.add_argument("--legacy", default=os.path.join("data", "legacy-releases.json"))
    ap.add_argument("--no-github", action="store_true", help="GitHub-API nicht abfragen (offline, nur Legacy)")
    ap.add_argument("--no-zips", action="store_true", help="Release-Zips nicht lesen (offline, nur Legacy)")
    args = ap.parse_args()

    devdir = os.path.join(args.registry, "devices")
    outimg = os.path.join(args.out, "devices", "img")
    os.makedirs(outimg, exist_ok=True)

    data = {}
    for f in sorted(os.listdir(devdir), key=str.lower):
        if not f.endswith(".json") or f == "schema.json":
            continue
        with open(os.path.join(devdir, f), encoding="utf-8-sig") as fh:
            dev = json.load(fh)
        dev_id = dev.pop("id")
        dev["kind"] = "openknx" if dev["vendor"] == "OpenKNX" else "third-party"
        dev["ip"] = bool(IP_NETWORKS & set(dev["network"]))
        links = dev.setdefault("links", {})
        if "wiki" in links:
            if not args.no_link_check and link_ok(links["wiki"]) is False:
                print(f"Hinweis: {dev_id}: wiki-Link {links['wiki']} nicht erreichbar")
        else:
            wiki = f"https://device.openknx.de/{dev_id}"
            ok = True if args.no_link_check else link_ok(wiki)
            if ok is None:
                print(f"Warnung: {dev_id}: {wiki} nicht prüfbar (Netzwerk), Link bleibt")
            if ok is False:
                print(f"Hinweis: {dev_id}: {wiki} nicht erreichbar, kein wiki-Link")
            else:
                links["wiki"] = wiki
        if not links:
            del dev["links"]
        img = os.path.join(args.images, dev_id + ".jpg")
        if os.path.isfile(img):
            target = os.path.join(outimg, dev_id + ".jpg")
            with open(img, "rb") as fh:
                content = fh.read()
            if not os.path.isfile(target) or content != open(target, "rb").read():
                shutil.copyfile(img, target)
            dev["image"] = f"{args.base_url}/devices/img/{dev_id}.jpg?v={hashlib.sha256(content).hexdigest()[:8]}"
        data[dev_id] = {k: dev[k] for k in ORDER if k in dev}

    data = dict(sorted(data.items(), key=lambda x: int(x[1]["no"], 16)))

    for f in os.listdir(outimg):
        if os.path.splitext(f)[0] not in data or "image" not in data[os.path.splitext(f)[0]]:
            os.remove(os.path.join(outimg, f))

    # Release-Teil
    appdir = os.path.join(args.registry, "applications")
    if not os.path.isdir(appdir):
        sys.exit(f"{appdir} fehlt: OGM-HardwareConfig ohne Applikationsliste")
    registry_apps = rel.load_registry(appdir)
    github, warnungen = ({}, []) if args.no_github else rel.fetch_github(registry_apps, os.environ.get("GITHUB_TOKEN"))
    validators = load_validators(args.registry)
    legacy = {}
    if os.path.isfile(args.legacy):
        legacy_doc = rel.load_json(args.legacy)
        fehler = schema_errors(validators["legacy"], legacy_doc)
        if fehler:
            sys.exit(f"{args.legacy} ungültig nach data/legacy-releases.schema.json, nichts geschrieben:\n  "
                     + "\n  ".join(fehler[:20]))
        legacy = legacy_doc["data"]
    check = (lambda rj: schema_errors(validators["release"], rj)) if "release" in validators else None
    if check is None:
        print(f"Hinweis: {args.registry}/release/schema.json fehlt, openknx-release.json wird nicht geprüft")
    read_zip = (lambda url: None) if args.no_zips else rel.read_release_json
    rels, apps, hinweise = rel.build(registry_apps, github, legacy, read_zip, check)
    per_device, unbekannt = rel.device_applications(rels, set(data))
    for dev_id, a in per_device.items():
        data[dev_id]["applications"] = a

    warnungen += [f"deviceId {d} nicht in der Registry ({n} Binaries)" for d, n in unbekannt.items()]
    for w in warnungen:
        print(f"Warnung: {w}")
    for h in hinweise:
        print(f"Hinweis: {h}")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary and (warnungen or hinweise):
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("### Katalog\n\n" + "".join(f"- Warnung: {w}\n" for w in warnungen)
                     + "".join(f"- Hinweis: {h}\n" for h in hinweise))

    src = f"https://github.com/OpenKNX/OGM-HardwareConfig/tree/{registry_sha(args.registry)}"
    files = [("devices", "OpenKNX/Devices", data, src + "/devices"),
             ("applications", "OpenKNX/Applications", apps, src + "/applications"),
             ("releases", "OpenKNX/Releases", rels, None)]
    fehler = [f"{name}.json: {f}" for name, content_type, content, source in files
              for f in schema_errors(validators[name], new_doc(content_type, "v1.0.0", content, source))]
    if fehler:
        sys.exit("Ausgabe ungültig nach docs/catalog/schema/, nichts geschrieben:\n  " + "\n  ".join(fehler[:20]))
    for name, content_type, content, source in files:
        write_if_changed(os.path.join(args.out, f"{name}.json"), content_type, "v1.0.0", content, source=source)
    print(f"{len(data)} Geräte ({sum(1 for d in data.values() if 'image' in d)} mit Bild, "
          f"{len(per_device)} mit Applikationen), {len(apps)} Applikationen, "
          f"{sum(len(a['releases']) for a in rels.values())} Releases, Ausgabe in {args.out}")


LINE_WIDTH = 100


def to_json(value, indent=0, used=0):
    """JSON mit zwei Leerzeichen Einrückung; Arrays und Objekte nur aus Einzelwerten stehen in einer Zeile,
    wenn diese höchstens LINE_WIDTH Zeichen lang wird (used: Zeichen davor in der Zeile)."""
    if not isinstance(value, (dict, list)) or not value:
        return json.dumps(value, ensure_ascii=False)
    is_dict = isinstance(value, dict)
    if all(not isinstance(v, (dict, list)) for v in (value.values() if is_dict else value)):
        if is_dict:
            line = "{ " + ", ".join(f"{json.dumps(k, ensure_ascii=False)}: {json.dumps(v, ensure_ascii=False)}"
                                    for k, v in value.items()) + " }"
        else:
            line = "[" + ", ".join(json.dumps(v, ensure_ascii=False) for v in value) + "]"
        if used + len(line) + 1 <= LINE_WIDTH:
            return line
    pad = " " * (indent + 2)
    if is_dict:
        parts = []
        for k, v in value.items():
            head = f"{pad}{json.dumps(k, ensure_ascii=False)}: "
            parts.append(head + to_json(v, indent + 2, len(head)))
    else:
        parts = [pad + to_json(v, indent + 2, len(pad)) for v in value]
    return ("{" if is_dict else "[") + "\n" + ",\n".join(parts) + "\n" + " " * indent + ("}" if is_dict else "]")


def new_doc(content_type, version, data, source=None):
    """Datei mit Kopf, generated = jetzt."""
    doc = {
        "OpenKnxContentType": content_type,
        "OpenKnxFormatVersion": version,
        "generated": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if source:
        doc["source"] = source
    doc["data"] = data
    return doc


def write_if_changed(path, content_type, version, data, source=None):
    """Schreibt die Datei, wenn sich Inhalt oder Format geändert haben; generated und source ändern sich nur mit data."""
    doc = new_doc(content_type, version, data, source)
    del doc["data"]
    old_text = None
    try:
        with open(path, encoding="utf-8") as fh:
            old_text = fh.read()
        old = json.loads(old_text)
        if old.get("data") == data:
            doc["generated"] = old.get("generated", doc["generated"])
            doc.pop("source", None)
            if "source" in old:
                doc["source"] = old["source"]
    except (OSError, ValueError):
        pass
    doc["data"] = data
    text = to_json(doc) + "\n"
    if text == old_text:
        print(f"{os.path.basename(path)} unverändert")
        return
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    print(f"{os.path.basename(path)} geschrieben")


if __name__ == "__main__":
    main()
