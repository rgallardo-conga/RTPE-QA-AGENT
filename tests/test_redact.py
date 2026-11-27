from rtpe_qa.redact import redact, redact_body, redact_object, redact_path


def test_redact_short_and_long():
    assert redact(None, "t") == "<t: absent>"
    assert redact("", "t") == "<t: empty>"
    assert redact("short", "t") == "<t>"
    out = redact("abcdefghijklmnopqrstuvwxyz", "t")
    assert out.startswith("<t: abcdef...") and "ghijkl" not in out


def test_redact_path_keeps_only_basename():
    assert redact_path(r"C:\RAFA\pem\Staging\privatekey.pem") == ".../privatekey.pem"
    assert redact_path("/home/me/key.pem") == ".../key.pem"
    assert redact_path(None) == "<no path supplied>"


def test_redact_body_keeps_diagnostics_hides_tokens():
    body = '{"error":"invalid_grant","error_description":"bad","access_token":"abcdefghijklmnopqrstuvwxyz"}'
    out = redact_body(body)
    assert "invalid_grant" in out and "bad" in out
    assert "abcdefghijklmnopqrstuvwxyz" not in out


def test_redact_body_never_echoes_non_json():
    assert redact_body("<html>secret page</html>") == "<non-JSON body withheld, 24 chars>"
    assert redact_body("") == "<empty body>"


def test_redact_object_is_recursive():
    out = redact_object({"a": [{"Client-Secret": "x" * 20}], "ok": 1})
    assert "x" * 20 not in str(out) and out["ok"] == 1
