"""Inventory of the user's local k6 scripts: static, read only, sensitive files never read."""

import yaml

from rtpe_qa import inventory


def test_local_k6_inventory_skips_sensitive_files_and_copies_no_value(tmp_path):
    root = tmp_path / "K6"
    (root / "Flow").mkdir(parents=True)
    (root / "token.txt").write_text("SECRET-TOKEN-VALUE", encoding="utf-8")
    (root / "Flow" / "requestS2SToken-UoM.js").write_text("export default function () { const t = 'SECRET-S2S'; }", encoding="utf-8")
    (root / "Flow" / "read.js").write_text(
        "import http from 'k6/http';\nconst SA = __ENV.SERVICE_ACCOUNT_ID;\n"
        "export default function () { http.get('https://dimension.staging.proscloud.com/api/dimensions'); }\n", encoding="utf-8")
    out = tmp_path / "local-k6.yaml"
    data = inventory.write_local(root, out)
    text = out.read_text(encoding="utf-8")
    assert "SECRET" not in text
    assert set(data["skipped_sensitive"]) == {"token.txt", "Flow/requestS2SToken-UoM.js"}
    entry = yaml.safe_load(text)["entries"]["Flow/read.js"]
    assert entry["ops"] == ["dimension.listDimensions"] and "SERVICE_ACCOUNT_ID" in entry["env"]
    assert entry["tools"] == ["health_check"] and entry["uncovered_by_tools"] == []  # the health check reads the list
