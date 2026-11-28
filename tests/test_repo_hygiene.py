"""Guards for the repo itself: catalogs parse, ids are well formed, and no key material is committed."""

import re
from pathlib import Path

from rtpe_qa import catalog
from rtpe_qa.target import load_service_accounts

UUID = re.compile(r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.I)
ROOT = catalog.root()


def test_all_catalogs_load():
    for name in catalog.CATALOG_FILES:
        assert catalog.load(name) is not None, name


def test_service_account_ids_are_uuids_and_unique():
    accounts = load_service_accounts()
    assert accounts
    ids = [a.id for a in accounts.values()]
    assert all(UUID.match(i) for i in ids), ids
    assert len(ids) == len(set(ids))


def test_ec_accounts_are_qa2_only():
    accounts = load_service_accounts()
    for name in catalog.load("service-accounts")["ec_pool"]["members"]:
        assert accounts[name].realms == ("staging",)


def test_no_key_material_in_repo():
    """Reports under runs/ are scanned too. Only pytest's own scratch (.pytest-tmp: throwaway keys the tests generate)
    is skipped. The message names the file, never its content."""
    marker = "-" * 5 + "BEGIN"  # built from parts so this file does not match itself
    leaks = []
    for path in ROOT.rglob("*"):
        if path.is_file() and path.suffix in {".py", ".yaml", ".md", ".toml", ".json", ".txt", ".pem", ".key"}:
            # package caches inside the repo (rule 8: uv and Playwright write their caches under .tmp/) hold third-party
            # sources, like .venv
            if {".venv", "__pycache__", ".pytest-tmp", ".pytest_cache", "uv-cache", "ms-playwright"} & set(path.parts):
                continue
            if marker in path.read_text(encoding="utf-8", errors="ignore"):
                leaks.append(str(path.relative_to(ROOT)))
    assert not leaks, f"key material in {', '.join(leaks)}"
