"""The settings: defaults, the TOML file, the environment overrides and the errors."""

from pathlib import Path

import pytest

from rabblefish.settings import SettingsError, config_path, load_settings, static_dir


def write_config(env: dict, text: str) -> Path:
    path = config_path(env)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


@pytest.fixture
def env(tmp_path) -> dict:
    """A clean environment: only the XDG directories, in tmp_path."""
    return {"XDG_CONFIG_HOME": str(tmp_path / "config"), "XDG_DATA_HOME": str(tmp_path / "data")}


def test_defaults_with_no_file(env, tmp_path):
    s = load_settings(env)
    assert config_path(env) == tmp_path / "config" / "rabblefish" / "config.toml"
    assert s.asr_endpoint_url == "ws://127.0.0.1:8080"
    assert s.translation_endpoint_url is None
    assert s.translation_url == "http://127.0.0.1:8080"
    assert s.translation_api == "auto"
    assert s.translation_model is None
    assert s.translation_context_segments == 3
    assert s.translation_glossary == ()
    assert s.detect_languages == ("en", "fr")
    assert s.default_target_language == "en"
    assert s.data_dir == tmp_path / "data" / "rabblefish"
    assert (s.host, s.port) == ("127.0.0.1", 8000)
    assert (s.silent_after_s, s.silence_dbfs) == (30.0, -60.0)
    assert s.source("port") == "default"
    assert s.source("translation_endpoint_url") == "derived from asr_endpoint_url"


def test_file_values(env, tmp_path):
    write_config(
        env,
        """
asr_endpoint_url = "wss://gpu.lan:8443/"
translation_endpoint_url = "http://other:9000"
translation_api = "openai"
translation_model = "hy-mt3-1.8b"
translation_context_segments = 5
translation_glossary = ["PipeWire", "Sortformer", "PipeWire"]
detect_languages = ["EN", "de", "fr"]
default_target_language = "es-es"
data_dir = "~/rabblefish-data"
host = "0.0.0.0"
port = 8123
silent_after_s = 10
silence_dbfs = -50.5
""",
    )
    s = load_settings(env)
    assert s.asr_endpoint_url == "wss://gpu.lan:8443"
    assert s.translation_url == "http://other:9000"
    assert s.translation_api == "openai"
    assert s.translation_model == "hy-mt3-1.8b"
    assert s.translation_context_segments == 5
    assert s.translation_glossary == ("PipeWire", "Sortformer")
    assert s.detect_languages == ("en", "de", "fr")
    assert s.default_target_language == "es-ES"
    assert s.data_dir == Path("~/rabblefish-data").expanduser()
    assert (s.host, s.port) == ("0.0.0.0", 8123)
    assert (s.silent_after_s, s.silence_dbfs) == (10.0, -50.5)
    assert s.source("port") == "file"


def test_translation_url_follows_a_wss_asr_url(env):
    write_config(env, 'asr_endpoint_url = "wss://gpu.lan:8443"\n')
    assert load_settings(env).translation_url == "https://gpu.lan:8443"


def test_environment_overrides_the_file(env, tmp_path):
    write_config(env, 'port = 8123\nasr_endpoint_url = "ws://file:1"\ndata_dir = "/from/file"\n')
    env |= {
        "RABBLEFISH_PORT": "9001",
        "RABBLEFISH_ASR_ENDPOINT_URL": "ws://env:2",
        "RABBLEFISH_LANGUAGES": "en, de",
        "RABBLEFISH_DATA_DIR": str(tmp_path / "env-data"),
        "RABBLEFISH_DEFAULT_TARGET_LANGUAGE": "fr",
        "RABBLEFISH_HOST": "::1",
        "RABBLEFISH_SILENT_AFTER_S": "2.5",
        "RABBLEFISH_SILENCE_DBFS": "-40",
        "RABBLEFISH_TRANSLATION_ENDPOINT_URL": "",  # empty: not set
        "RABBLEFISH_TRANSLATION_API": "openai",
        "RABBLEFISH_TRANSLATION_MODEL": "translategemma-4b",
        "RABBLEFISH_TRANSLATION_CONTEXT_SEGMENTS": "2",
        "RABBLEFISH_TRANSLATION_GLOSSARY": "PipeWire, Sortformer",
    }
    s = load_settings(env)
    assert s.port == 9001 and s.source("port") == "env RABBLEFISH_PORT"
    assert s.asr_endpoint_url == "ws://env:2"
    assert s.translation_url == "http://env:2"
    assert s.translation_api == "openai"
    assert s.translation_model == "translategemma-4b"
    assert s.translation_context_segments == 2
    assert s.translation_glossary == ("PipeWire", "Sortformer")
    assert s.detect_languages == ("en", "de")
    assert s.data_dir == tmp_path / "env-data"
    assert s.default_target_language == "fr" and s.host == "::1"
    assert (s.silent_after_s, s.silence_dbfs) == (2.5, -40.0)


def test_flag_overrides_everything(env):
    env["RABBLEFISH_PORT"] = "9001"
    s = load_settings(env).with_overrides(port=9100, host=None)
    assert s.port == 9100 and s.source("port") == "flag"
    assert s.host == "127.0.0.1" and s.source("host") == "default"


def test_bad_toml(env):
    path = write_config(env, "port = \n")
    with pytest.raises(SettingsError, match=f"{path}: not valid TOML"):
        load_settings(env)


def test_unknown_key(env):
    write_config(env, 'asr_url = "ws://x:1"\n')
    with pytest.raises(
        SettingsError, match="unknown key 'asr_url'; the keys are: asr_endpoint_url"
    ):
        load_settings(env)


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ('port = "8000"', "port must be a whole number"),
        ("port = 70000", "port must be a whole number"),
        ('asr_endpoint_url = "http://x:1"', "must start with ws:// or wss://"),
        ('asr_endpoint_url = "ws://"', "include a host"),
        ('asr_endpoint_url = "ws://:8080"', "include a host"),
        ('asr_endpoint_url = "ws://[::1"', "not a valid URL"),
        ('asr_endpoint_url = "ws://bad host:8080"', "include a host"),
        ('asr_endpoint_url = "ws://host:0"', "invalid port"),
        ('asr_endpoint_url = "ws://host:badport"', "invalid port"),
        ('translation_endpoint_url = "ws://x:1"', "must start with http:// or https://"),
        ('translation_endpoint_url = "http://"', "include a host"),
        ('translation_endpoint_url = "http://[::1"', "not a valid URL"),
        ('translation_endpoint_url = "http://bad host:8080"', "include a host"),
        ('translation_endpoint_url = "http://host:0"', "invalid port"),
        ('translation_api = "grpc"', "translation_api must be one of"),
        ('translation_model = ""', "non-empty string"),
        ("translation_context_segments = -1", "from 0 to 10"),
        ("translation_context_segments = 11", "from 0 to 10"),
        ("translation_context_segments = true", "from 0 to 10"),
        ('translation_glossary = "PipeWire"', "list of terms"),
        ("translation_glossary = [123]", "list of terms"),
        ('detect_languages = "en,fr"', "must be a list of language codes"),
        ("detect_languages = []", "at least one language code"),
        ('detect_languages = ["en", "es-ES"]', "unsupported ISO 639-1"),
        ('detect_languages = ["xx"]', "unsupported ISO 639-1"),
        ('default_target_language = "xx"', "not a supported Target language"),
        ('silent_after_s = "long"', "silent_after_s must be a number"),
        ("silent_after_s = 0", "must be more than 0"),
        ("silence_dbfs = 1", "must be 0 or less"),
        ("silence_dbfs = 0.5", "must be 0 or less"),
        ('host = ""', "host must be a non-empty string"),
    ],
)
def test_bad_values_in_the_file(env, line, message):
    write_config(env, line + "\n")
    with pytest.raises(SettingsError, match=message):
        load_settings(env)


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("RABBLEFISH_PORT", "eighty", "environment RABBLEFISH_PORT: port has a bad value"),
        ("RABBLEFISH_SILENCE_DBFS", "loud", "environment RABBLEFISH_SILENCE_DBFS"),
        ("RABBLEFISH_ASR_ENDPOINT_URL", "http://x:1", "environment RABBLEFISH_ASR_ENDPOINT_URL"),
        ("RABBLEFISH_TRANSLATION_API", "grpc", "environment RABBLEFISH_TRANSLATION_API"),
        (
            "RABBLEFISH_TRANSLATION_CONTEXT_SEGMENTS",
            "many",
            "environment RABBLEFISH_TRANSLATION_CONTEXT_SEGMENTS",
        ),
    ],
)
def test_bad_environment_values(env, name, value, message):
    env[name] = value
    with pytest.raises(SettingsError, match=message):
        load_settings(env)


def test_effective_lists_every_key_with_its_source(env):
    write_config(env, "port = 8123\n")
    rows = {k: (v, src) for k, v, src in load_settings(env).effective()}
    assert rows["port"] == (8123, "file")
    assert rows["translation_endpoint_url"] == (
        "http://127.0.0.1:8080",
        "derived from asr_endpoint_url",
    )
    assert rows["translation_api"] == ("auto", "default")
    assert rows["translation_context_segments"] == (3, "default")
    assert "sources" not in rows and len(rows) == 13


def test_static_dir_override_and_checkout(tmp_path):
    assert static_dir({"RABBLEFISH_STATIC_DIR": str(tmp_path)}) == tmp_path
    found = static_dir({})
    # In the checkout (no installed copy in rabblefish/static): frontend/dist if it is built.
    assert found is None or found.name in ("static", "dist")


def test_detect_languages_are_deduplicated_and_zero_dbfs_is_allowed(env):
    write_config(env, 'detect_languages = ["EN", "fr", "en"]\nsilence_dbfs = 0\n')
    s = load_settings(env)
    assert s.detect_languages == ("en", "fr")
    assert s.silence_dbfs == 0.0
