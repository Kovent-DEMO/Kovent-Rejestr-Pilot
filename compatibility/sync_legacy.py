import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


TABLES = {
    "metadata", "tblElementy", "tblElementyPola", "tblElementyParametry",
    "tblElementyIzolacja", "tblElementyRamki", "tblGrubosc", "tblIzolacja",
    "tblKlasa", "tblMaterial", "tblParametr", "tblRamki", "tblRysunki",
    "tblWykonanie", "tblWzmocnienia", "tblWykonanieWzmocnienia",
}
DATABASE_LIMIT = 32 * 1024 * 1024
MANIFEST_LIMIT = 8192
REGISTRY_LIMIT = 256 * 1024
SHA = re.compile(r"[0-9a-f]{40}")
SHA256 = re.compile(r"[0-9A-Fa-f]{64}")
DEMO_ALIASES = {"kovent-katalog-demoa": "katalogDEMOA", "kovent-katalog-demob": "katalogDEMOB"}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON zawiera powtórzony klucz.")
        result[key] = value
    return result


def document(data):
    return json.loads(data.decode("utf-8"), object_pairs_hook=unique_object)


def public_read(address, limit):
    request = urllib.request.Request(address, headers={"User-Agent": "Kovent-Pilot-Compatibility"})
    with urllib.request.build_opener(NoRedirect()).open(request, timeout=30) as response:
        announced = response.headers.get("Content-Length")
        if announced is not None and int(announced) > limit:
            raise ValueError("Przekroczony limit rozmiaru.")
        body = response.read(limit + 1)
        if len(body) > limit or (announced is not None and int(announced) != len(body)):
            raise ValueError("Niepełny lub zbyt duży plik.")
        return body


def version(value):
    matched = re.fullmatch(r"([0-9]{4})_(0[1-9]|1[0-2])\.([0-9]{1,16})", value)
    if matched is None:
        raise ValueError("Niepoprawna wersja Legacy.")
    return tuple(map(int, matched.groups()))


def verify_pair(database, manifest_bytes, company):
    if not 0 < len(database) <= DATABASE_LIMIT or not 0 < len(manifest_bytes) <= MANIFEST_LIMIT:
        raise ValueError("Niepoprawny rozmiar pary.")
    manifest = document(manifest_bytes)
    if type(manifest) is not dict or set(manifest) != {"version", "size", "sha256"}:
        raise ValueError("Niezgodny manifest Legacy.")
    published_version = manifest["version"]
    version(published_version)
    sha = hashlib.sha256(database).hexdigest()
    if type(manifest["size"]) is not int or manifest["size"] != len(database):
        raise ValueError("Niezgodny rozmiar w manifeście.")
    if not SHA256.fullmatch(manifest["sha256"]) or manifest["sha256"].lower() != sha:
        raise ValueError("Niezgodny SHA-256.")
    with tempfile.TemporaryDirectory(prefix="kovent-legacy-") as directory:
        path = Path(directory) / "catalog.db"
        path.write_bytes(database)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            remaining = 20_000

            def progress():
                nonlocal remaining
                remaining -= 1
                return remaining <= 0

            db.set_progress_handler(progress, 1000)
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            if db.execute("PRAGMA integrity_check(1)").fetchall() != [("ok",)]:
                raise ValueError("SQLite nie przeszło kontroli integralności.")
            actual = set(db.execute("SELECT type,name FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'"))
            if actual != {("table", table) for table in TABLES}:
                raise ValueError("Niepoprawny schemat SQLite Legacy.")
            if db.execute("SELECT Firma,Wersja FROM metadata LIMIT 2").fetchall() != [(company, published_version)]:
                raise ValueError("Niepoprawna tożsamość firmy lub wersja w SQLite.")
    return published_version, sha


def verified_client(client, organization, registry):
    guid = str(uuid.UUID(client["clientGuid"]))
    if guid != client["clientGuid"] or uuid.UUID(guid).int == 0:
        raise ValueError("Nieprawidłowy ClientGuid.")
    repository = client["repository"].lower()
    alias = client["alias"]
    company = client["catalogCompany"]
    repo_id = client["repositoryId"]
    if DEMO_ALIASES.get(repository) != alias or not isinstance(company, str) or not 0 < len(company) <= 200:
        raise ValueError("Niepoprawny alias lub nazwa firmy.")
    if type(repo_id) is not int or repo_id <= 0 or type(client["enabled"]) is not bool:
        raise ValueError("Nieprawidłowy identyfikator repozytorium lub stan wpisu.")
    expected = {
        "owner": organization.lower(), "repository": repository, "branch": "main", "repositoryId": repo_id,
        "catalogPath": f"legacy/{alias}.db", "manifestPath": f"legacy/version{alias[7:]}.json", "catalogCompany": company,
    }
    results = [entry for entry in registry if entry.get("clientGuid") == guid]
    if len(results) != 1 or any(results[0].get(key) != value for key, value in expected.items()):
        raise ValueError("Przypisanie nie odpowiada centralnemu rejestrowi Legacy v2.")
    return guid, repository, alias, company, repo_id, expected["catalogPath"], expected["manifestPath"]


def destination_paths(root, guid, alias):
    return root / f"{alias}.db", root / f"version{alias[7:]}.json", root / "compatibility" / "state" / f"{guid}.json"


def compatible_copy(root, organization, guid, repository, alias, company, repo_id, catalog_path, manifest_path):
    api = f"https://api.github.com/repos/{organization}/{repository}"
    public = document(public_read(api, REGISTRY_LIMIT))
    if public.get("id") != repo_id or public.get("private") is not False or public.get("archived") is not False:
        raise ValueError("Repozytorium nie odpowiada zatwierdzonej tożsamości.")
    if public.get("full_name", "").lower() != f"{organization}/{repository}".lower():
        raise ValueError("Niezgodna nazwa repozytorium.")
    head = document(public_read(api + "/git/ref/heads/main", REGISTRY_LIMIT))["object"]["sha"]
    if not SHA.fullmatch(head):
        raise ValueError("Niepoprawna rewizja repozytorium.")
    base = f"https://raw.githubusercontent.com/{organization}/{repository}/{head}/"
    manifest = public_read(base + manifest_path, MANIFEST_LIMIT)
    database = public_read(base + catalog_path, DATABASE_LIMIT)
    new_version, new_sha = verify_pair(database, manifest, company)
    db, meta, state = destination_paths(root, guid, alias)
    compare_paths = [db, meta, state]
    if any(path.is_symlink() for path in compare_paths) or any(root not in path.resolve().parents for path in compare_paths):
        raise ValueError("Niedozwolona ścieżka kopii zgodności.")
    if any(path.exists() for path in compare_paths):
        if not all(path.is_file() for path in compare_paths):
            raise ValueError("Zastany komplet centralny jest niepełny.")
        if db.stat().st_size > DATABASE_LIMIT or meta.stat().st_size > MANIFEST_LIMIT or state.stat().st_size > MANIFEST_LIMIT:
            raise ValueError("Zastany komplet centralny przekracza dozwolony rozmiar.")
        old_version, old_sha = verify_pair(db.read_bytes(), meta.read_bytes(), company)
        last = document(state.read_bytes())
        if (last.get("clientGuid"), last.get("repositoryId"), last.get("version"), last.get("sha256")) != (guid, repo_id, old_version, old_sha):
            raise ValueError("Kopia centralna nie odpowiada ostatniemu zatwierdzeniu.")
        if version(new_version) < version(old_version):
            raise ValueError("Próba cofnięcia wersji Legacy.")
        if version(new_version) == version(old_version):
            if new_version != old_version or new_sha != old_sha:
                raise ValueError("Ta sama wersja zawiera inne dane.")
            return f"{alias} {new_version} aktualny", {}
    result = {
        "clientGuid": guid, "repositoryId": repo_id, "version": new_version, "sha256": new_sha,
        "sourceCommit": head, "copiedUtc": datetime.now(timezone.utc).isoformat(),
    }
    return f"{alias} {new_version} {new_sha}", {db: database, meta: manifest, state: json.dumps(result, indent=2).encode("utf-8")}


def git(*args, capture=False):
    return subprocess.run(
        ["git", *args], check=True, text=True, capture_output=capture,
    ).stdout


def main():
    root = Path.cwd().resolve()
    owner, name = os.environ["GITHUB_REPOSITORY"].split("/")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", owner) or name.lower() != "kovent-rejestr-pilot":
        raise ValueError("Synchronizacja przeznaczona wyłącznie dla rejestru pilota.")
    if os.environ.get("GITHUB_REF") != "refs/heads/main":
        raise ValueError("Synchronizacja wymaga domyślnej gałęzi main.")
    if git("remote", "get-url", "origin", capture=True).strip().lower() not in {
        f"https://github.com/{owner}/{name}".lower(), f"https://github.com/{owner}/{name}.git".lower(),
    }:
        raise ValueError("Cel zapisu nie odpowiada rejestrowi pilota.")
    config = document((root / "compatibility" / "map.json").read_bytes())
    if config.get("schema") != 1 or type(config.get("allowWrites")) is not bool:
        raise ValueError("Nieprawidłowa konfiguracja synchronizacji.")
    clients = config["clients"]
    if not isinstance(clients, list) or len(clients) > 2:
        raise ValueError("Nieprawidłowa lista klientów DEMO.")
    if not clients:
        print("Mapa demonstracyjna oczekuje na zatwierdzenie wpisów.")
        return 0
    registry = document((root / "ListaFirm-v2.json").read_bytes())
    if registry.get("registryVersion") != 2 or not isinstance(registry.get("companies"), list):
        raise ValueError("Brak wiarygodnego centralnego rejestru Legacy v2.")
    for field in ("clientGuid", "repository", "repositoryId", "alias", "catalogCompany"):
        if len({str(client[field]).lower() for client in clients}) != len(clients):
            raise ValueError("Dwa wpisy używają tej samej tożsamości lub ścieżki.")
    selected = os.environ.get("PILOT_CLIENT_GUID", "").strip()
    if selected and selected not in {client["clientGuid"] for client in clients}:
        raise ValueError("Wybrany ClientGuid nie występuje w mapie pilota.")
    pending = {}
    report = []
    failed = False
    for client in clients:
        if not client["enabled"] or selected and client["clientGuid"] != selected:
            continue
        try:
            checked = verified_client(client, owner, registry["companies"])
            status, changes = compatible_copy(root, owner, *checked)
            report.append(status)
            pending.update(changes)
        except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as issue:
            failed = True
            report.append(f"Odrzucono {client.get('alias', 'wpis')}: {issue}")
    preview = os.environ.get("PILOT_PREVIEW", "").lower() == "true" or not config["allowWrites"]
    if pending and not preview:
        for path, data in pending.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        git("add", "--", *[str(path.relative_to(root)) for path in pending])
        git("-c", "user.name=Kovent Pilot", "-c", "user.email=kovent-pilot@users.noreply.github.com",
            "commit", "-m", "Zsynchronizuj kopie zgodności Legacy w pilocie")
        git("push", "origin", "HEAD:refs/heads/main")
        report.append("Opublikowano komplet w jednym commicie.")
    elif preview:
        report.append("Podgląd bez zapisu.")
    summary = "\n".join(report)
    print(summary)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as file:
            file.write("\n".join("- " + item for item in report) + "\n")
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
