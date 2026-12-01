"""Tests de Katphi Translator (plugins/translator).

- Elección de modelos como Firefox: versión mayor, sin alfas, mejor arquitectura,
  pivote por el inglés.
- Ajustes y normalización de códigos de idioma.
- Descarga: el SHA-256 se comprueba antes de aceptar un archivo.
- Script de contenido: sintaxis (con node, si está instalado).
"""
import hashlib
import os
import shutil
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN_DIR = os.path.join(ROOT, "plugins", "translator")
if not os.path.isdir(PLUGIN_DIR):  # copia sin plugins (repositorio público)
    pytest.skip("plugin translator no incluido", allow_module_level=True)
if PLUGIN_DIR not in sys.path:
    sys.path.insert(0, PLUGIN_DIR)

import translator_models as M  # noqa: E402


def _rec(src, tgt, ftype, version="3.0", arch="base-memory", name=None, data=b"x"):
    return {
        "sourceLanguage": src, "targetLanguage": tgt, "fileType": ftype, "version": version,
        "architecture": arch, "name": name or f"{ftype}.{src}{tgt}.bin",
        "attachment": {"hash": hashlib.sha256(data + f"{src}{tgt}{ftype}{version}{arch}".encode()).hexdigest(),
                       "size": 1, "location": f"loc/{src}{tgt}{ftype}{version}{arch}.zst"},
    }


def _pair(src, tgt, **kw):
    return [_rec(src, tgt, t, **kw) for t in ("model", "lex", "vocab")]


@pytest.fixture
def reg(tmp_path, monkeypatch, qapp):
    monkeypatch.setattr(M, "data_dir", lambda: _mkdir(tmp_path))
    r = M.ModelRegistry()
    r._wasm = [{"name": "bergamot-translator", "version": "4.0",
                "attachment": {"hash": "a" * 64, "size": 10, "location": "w.zst"}},
               {"name": "bergamot-translator", "version": "3.0",
                "attachment": {"hash": "b" * 64, "size": 10, "location": "w3.zst"}}]
    return r


def _mkdir(p):
    (p / "files").mkdir(parents=True, exist_ok=True)
    return p


def test_version_tuple_orders_prereleases_first():
    assert M._version_tuple("3.0a1") < M._version_tuple("3.0") < M._version_tuple("3.1")
    assert M._version_tuple("basura") is None
    assert M.is_prerelease("3.0a1") and not M.is_prerelease("3.1")


@pytest.mark.parametrize("raw,code", [
    ("en-US", "en"), ("es_ES", "es"), ("zh-TW", "zh-Hant"), ("zh-CN", "zh-Hans"),
    ("zh", "zh-Hans"), ("iw", "he"), ("no", "nb"), ("fil", "tl"), ("", ""),
])
def test_normalize_lang(raw, code):
    assert M.normalize_lang(raw) == code


def test_wasm_uses_firefox_major_version(reg):
    assert reg.wasm_record()["version"] == "4.0"


def test_picks_latest_stable_version_and_skips_alpha(reg):
    reg._models = (_pair("ru", "en", version="3.0", arch="tiny")
                   + _pair("ru", "en", version="3.1", arch="base-memory")
                   + _pair("ru", "en", version="3.2a1", arch="base"))
    files = reg.pair_files("ru", "en")
    assert {r["version"] for r in files.values()} == {"3.1"}
    reg.settings.data["allow_prerelease"] = True
    assert {r["version"] for r in reg.pair_files("ru", "en").values()} == {"3.2a1"}


def test_ignores_other_major_versions(reg):
    reg._models = _pair("en", "es", version="2.1")
    assert reg.pair_files("en", "es") is None


def test_incomplete_pair_is_not_offered(reg):
    reg._models = [_rec("en", "fr", "model"), _rec("en", "fr", "lex")]  # sin vocabulario
    assert reg.pair_files("en", "fr") is None
    reg._models.append(_rec("en", "fr", "srcvocab"))
    reg._models.append(_rec("en", "fr", "trgvocab"))
    assert set(reg.pair_files("en", "fr")) == {"model", "lex", "srcvocab", "trgvocab"}


def test_route_direct_and_pivot(reg):
    reg._models = _pair("en", "es") + _pair("de", "en") + _pair("es", "en")
    assert reg.route("en", "es") == [("en", "es")]
    assert reg.route("de", "es") == [("de", "en"), ("en", "es")]
    assert reg.route("es", "es") is None
    assert reg.route("ja", "es") is None
    assert reg.can_translate("de", "es")
    assert reg.source_languages() == ["de", "en", "es"]


def test_engine_spec_needs_files_on_disk(reg):
    reg._models = _pair("de", "en") + _pair("en", "es")
    assert reg.engine_spec("de", "es") is None
    assert len(reg.missing("de", "es")) == 7  # wasm + 2 x (model, lex, vocab)
    for r in reg.missing("de", "es"):
        reg.file_path(r["attachment"]["hash"]).write_bytes(b"x" * r["attachment"]["size"])
    spec = reg.engine_spec("de", "es")
    assert spec["wasm"] == "a" * 64
    assert [(m["from"], m["to"]) for m in spec["models"]] == [("de", "en"), ("en", "es")]
    assert spec["models"][0]["gemm"] == "int8shiftAlphaAll"
    assert reg.installed_pairs() == [("de", "en"), ("en", "es")]


def test_file_path_rejects_non_hash(reg):
    assert reg.file_path("../../etc/passwd") is None
    assert reg.file_path("A" * 64) is None
    assert reg.file_path("a" * 64) is not None


def test_download_rejects_wrong_hash(reg, monkeypatch):
    rec = _rec("en", "es", "model", data=b"otra cosa")
    rec["attachment"]["size"] = 5

    class Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def raise_for_status(self):
            pass

        def iter_content(self, n):
            yield b"hola!"

    monkeypatch.setattr(reg, "_get", lambda *a, **k: Resp())
    results = []
    reg.download_done.connect(lambda k, ok, err: results.append((ok, err)))
    reg._download_worker("en>es", [rec])
    assert results and results[0][0] is False and "SHA-256" in results[0][1]
    assert not reg.file_path(rec["attachment"]["hash"]).exists()


def test_settings_roundtrip(tmp_path):
    s = M.Settings(tmp_path / "s.json")
    s.toggle_in("always_langs", "fr", True)
    s.toggle_in("always_langs", "de", True)
    s.toggle_in("always_langs", "fr", False)
    s.set("target", "en")
    s2 = M.Settings(tmp_path / "s.json")
    assert s2.get("always_langs") == ["de"] and s2.target_language() == "en"


def test_settings_ignore_bad_types(tmp_path):
    (tmp_path / "s.json").write_text('{"offer": "sí", "never_sites": 3, "target": "fr"}')
    s = M.Settings(tmp_path / "s.json")
    assert s.get("offer") is True and s.get("never_sites") == [] and s.get("target") == "fr"


@pytest.mark.skipif(shutil.which("node") is None, reason="node no instalado")
@pytest.mark.parametrize("name", ["content.js", "engine.js", "translator.worker.js",
                                  "vendor/cld-worker.js"])
def test_js_syntax(name):
    path = os.path.join(PLUGIN_DIR, "web", name)
    subprocess.run(["node", "--check", path], check=True)


def test_cld_worker_has_no_startup_eval():
    # La CSP del motor no permite 'unsafe-eval': el eval() inicial de Emscripten
    # se sustituyó por la expresión equivalente.
    src = open(os.path.join(PLUGIN_DIR, "web", "vendor", "cld-worker.js"), encoding="utf-8").read()
    assert 'c=eval("(function() { try { return Module' not in src


def test_plugin_is_free_and_bundled():
    import plugin_policy
    assert plugin_policy.is_free_plugin("translator")
    for spec in ("katphi_linux.spec", "katphi_windows.spec"):
        assert "'translator'" in open(os.path.join(ROOT, spec), encoding="utf-8").read()
