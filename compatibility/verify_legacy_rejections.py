import contextlib
import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

import sync_legacy as sync


CENTRAL = "Kovent-DEMO/Kovent-Rejestr-Pilot"
OWNER = "Kovent-DEMO"
OLD_COMMIT = "81fa3596f977815e5a7a4954c9f11fd50b651e64"


def manifest_for(database, version):
    return json.dumps({"version": version, "size": len(database), "sha256": hashlib.sha256(database).hexdigest()}).encode()


def verify(checkout, old_fixture=None):
    config = sync.document((checkout / "compatibility" / "map.json").read_bytes())
    registry_bytes = (checkout / "ListaFirm-v2.json").read_bytes()
    company = next(item for item in config["clients"] if item["repository"] == "kovent-katalog-demoa")
    guid, repo, alias, _, repo_id, catalog, manifest = sync.verified_client(company, OWNER, sync.document(registry_bytes)["companies"])
    pair = sync.destination_paths(checkout, guid, alias)
    valid_db, valid_manifest, valid_state = (path.read_bytes() for path in pair)
    previous = sync.document(valid_state)
    source_commit = previous["sourceCommit"]
    if not sync.SHA.fullmatch(source_commit):
        raise ValueError("Niepoprawna rewizja ostatniej poprawnej kopii.")
    raw = f"https://raw.githubusercontent.com/{OWNER}/{repo}/"
    old_db = (old_fixture / pair[0].name).read_bytes() if old_fixture else sync.public_read(raw + OLD_COMMIT + "/" + catalog, sync.DATABASE_LIMIT)
    old_manifest = (old_fixture / pair[1].name).read_bytes() if old_fixture else sync.public_read(raw + OLD_COMMIT + "/" + manifest, sync.MANIFEST_LIMIT)
    if sync.version(sync.document(old_manifest)["version"]) >= sync.version(previous["version"]):
        raise ValueError("Brak starszej poprawnej pary wejściowej.")
    api = f"https://api.github.com/repos/{OWNER}/{repo}"
    responses = {
        api: json.dumps({"id": repo_id, "private": False, "archived": False, "full_name": f"{OWNER}/{repo}"}).encode(),
        api + "/git/ref/heads/main": json.dumps({"object": {"sha": source_commit}}).encode(),
    }
    source_db = raw + source_commit + "/" + catalog
    source_manifest = raw + source_commit + "/" + manifest

    def controlled_read(address, limit):
        data = responses[address]
        if len(data) > limit:
            raise AssertionError("Przekroczono limit danych próby.")
        return data

    def allow_git_lookup(*args, capture=False):
        if args != ("remote", "get-url", "origin") or not capture:
            raise AssertionError(f"Niedozwolony zapis Git w próbie: {args}")
        return f"https://github.com/{CENTRAL}.git\n"

    sync.public_read = controlled_read
    sync.git = allow_git_lookup
    with tempfile.TemporaryDirectory(prefix="kovent-legacy-rejections-") as temporary:
        work = Path(temporary)
        saved = sync.destination_paths(work, guid, alias)
        saved[2].parent.mkdir(parents=True)
        for path, data in zip(saved, (valid_db, valid_manifest, valid_state)):
            path.write_bytes(data)
        (work / "ListaFirm-v2.json").write_bytes(registry_bytes)
        control_map = work / "compatibility" / "map.json"
        config["allowWrites"] = True
        os.environ.update(GITHUB_REPOSITORY=CENTRAL, GITHUB_REF="refs/heads/main", PILOT_CLIENT_GUID=guid, PILOT_PREVIEW="false")
        with contextlib.chdir(work):
            def execute(label, database, metadata, status, expected, alias_override=None):
                responses[source_db], responses[source_manifest] = database, metadata
                test_config = json.loads(json.dumps(config))
                if alias_override is not None:
                    next(item for item in test_config["clients"] if item["clientGuid"] == guid)["alias"] = alias_override
                control_map.write_text(json.dumps(test_config), encoding="utf-8")
                report = io.StringIO()
                with contextlib.redirect_stdout(report):
                    result = sync.main()
                text = report.getvalue()
                if result != status or expected not in text:
                    raise AssertionError(f"{label}: {text}")
                if tuple(path.read_bytes() for path in saved) != (valid_db, valid_manifest, valid_state):
                    raise AssertionError(f"{label}: zmieniono ostatnią poprawną kopię.")
                return f"{label}: {text.strip()} · kopia zachowana"

            altered = work / "test-company.db"
            altered.write_bytes(valid_db)
            with contextlib.closing(sqlite3.connect(altered)) as db:
                db.execute("UPDATE metadata SET Firma = ?", ("DEMO-B Wentylacja",))
                db.commit()
            wrong_company = altered.read_bytes()
            broken_db = b"Not a SQLite database."
            same_version = previous["version"]
            return [
                execute("Kontrola poprawnej pary", valid_db, valid_manifest, 0, "aktualny"),
                execute("Uszkodzone SQLite", broken_db, manifest_for(broken_db, same_version), 1, "file is not a database"),
                execute("Niezgodny SHA-256", valid_db, manifest_for(bytes(len(valid_db)), same_version), 1, "Niezgodny SHA-256"),
                execute("Niewłaściwa firma", wrong_company, manifest_for(wrong_company, same_version), 1, "Niepoprawna tożsamość firmy"),
                execute("Niewłaściwy alias", valid_db, valid_manifest, 1, "Niepoprawny alias", "katalogDEMOX"),
                execute("Cofnięcie poprawnej wersji", old_db, old_manifest, 1, "Próba cofnięcia"),
            ]


if __name__ == "__main__":
    if len(sys.argv) not in (1, 3):
        raise SystemExit("Użycie: verify_legacy_rejections.py [kopia-rejestru starsza-para]")
    if len(sys.argv) == 1 and (os.environ.get("GITHUB_REPOSITORY") != CENTRAL or os.environ.get("GITHUB_REF") != "refs/heads/main"):
        raise SystemExit("Test uruchamia się wyłącznie w centralnym repozytorium pilota na main.")
    checkout = Path(sys.argv[1]).resolve() if len(sys.argv) == 3 else Path.cwd()
    fixture = Path(sys.argv[2]).resolve() if len(sys.argv) == 3 else None
    summary = os.environ.pop("GITHUB_STEP_SUMMARY", None)
    report = "\n".join("- " + line for line in verify(checkout, fixture))
    print(report)
    if summary:
        with open(summary, "a", encoding="utf-8") as file:
            file.write(report + "\n")
