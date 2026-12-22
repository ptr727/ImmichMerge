import json
import os
from pathlib import Path

import pytest

from immich_merge import get_version
from immich_merge.config import (
    RENAMED_SETTINGS,
    Settings,
    SettingsStore,
    load_environment,
    read_old_prefix,
    read_secret,
    write_settings,
)


def test_defaults_file_created(tmp_path: Path) -> None:
    store = SettingsStore(tmp_path / "cfg")
    assert store.get() == Settings()
    on_disk = json.loads((tmp_path / "cfg" / "settings.json").read_text(encoding="utf-8"))
    assert on_disk["dry_run"] is True
    assert on_disk["theme"] == "dark"


def test_atomic_write_leaves_no_temp_file(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    write_settings(path, Settings(merge_chunk_size=10))
    assert json.loads(path.read_text(encoding="utf-8"))["merge_chunk_size"] == 10
    assert [item.name for item in tmp_path.iterdir()] == ["settings.json"]


def test_atomic_write_cleans_up_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(_fd: int) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(OSError, match="disk full"):
        write_settings(tmp_path / "settings.json", Settings())
    assert list(tmp_path.iterdir()) == []


def test_reload_on_mtime_change(tmp_path: Path) -> None:
    store = SettingsStore(tmp_path)
    assert store.get().dry_run is True
    write_settings(store.path, Settings(dry_run=False))
    stat = store.path.stat()
    os.utime(store.path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
    assert store.get().dry_run is False


def test_unreadable_file_keeps_last_good(tmp_path: Path) -> None:
    store = SettingsStore(tmp_path)
    store.get()
    store.path.write_text("not json", encoding="utf-8")
    stat = store.path.stat()
    os.utime(store.path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 5_000_000_000))
    assert store.get() == Settings()


def test_file_secret_wins_and_is_stripped(tmp_path: Path) -> None:
    secret = tmp_path / "key"
    secret.write_text("  from-file \n", encoding="utf-8")
    env = {"IMMICH_API_KEY": "plain", "IMMICH_API_KEY_FILE": str(secret)}
    assert read_secret(env, "IMMICH_API_KEY") == "from-file"


def test_plain_secret_used_when_file_missing(tmp_path: Path) -> None:
    env = {"IMMICH_API_KEY": " plain ", "IMMICH_API_KEY_FILE": str(tmp_path / "absent")}
    assert read_secret(env, "IMMICH_API_KEY") == "plain"


def test_missing_optional_secret_is_none() -> None:
    assert read_secret({}, "IMMICH_ADMIN_API_KEY") is None


def test_environment_defaults_and_repr_hides_secrets() -> None:
    env = load_environment({"IMMICH_URL": "http://immich-server.example.invalid:2283/", "IMMICH_API_KEY": "s3cret"})
    assert env.immich_url == "http://immich-server.example.invalid:2283"
    assert env.port == 8080
    assert env.config_dir == Path("/config")
    assert env.admin_api_key is None
    assert "s3cret" not in repr(env)


def test_port_defaults_and_parses() -> None:
    assert load_environment({}).port == 8080
    assert load_environment({"IMMICHMERGE_PORT": "  "}).port == 8080
    assert load_environment({"IMMICHMERGE_PORT": " 9000 "}).port == 9000
    assert load_environment({"IMMICHMERGE_PORT": "1"}).port == 1
    assert load_environment({"IMMICHMERGE_PORT": "65535"}).port == 65535


@pytest.mark.parametrize("value", ["abc", "0", "-1", "65536", "80.5"])
def test_bad_port_rejected_by_name(value: str) -> None:
    with pytest.raises(ValueError, match="IMMICHMERGE_PORT"):
        load_environment({"IMMICHMERGE_PORT": value})


def test_scan_interval_defaults_and_parses() -> None:
    assert load_environment({}).scan_interval_hours == 6
    assert load_environment({"IMMICHMERGE_SCAN_INTERVAL": "  "}).scan_interval_hours == 6
    assert load_environment({"IMMICHMERGE_SCAN_INTERVAL": " 12 "}).scan_interval_hours == 12
    assert load_environment({"IMMICHMERGE_SCAN_INTERVAL": "0"}).scan_interval_hours == 0
    assert load_environment({"IMMICHMERGE_SCAN_INTERVAL": "168"}).scan_interval_hours == 168


@pytest.mark.parametrize("value", ["abc", "-1", "169", "1.5", "6h"])
def test_bad_scan_interval_rejected_by_name(value: str) -> None:
    with pytest.raises(ValueError, match="IMMICHMERGE_SCAN_INTERVAL"):
        load_environment({"IMMICHMERGE_SCAN_INTERVAL": value})


def test_version_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IMMICHMERGE_VERSION", "9.9.9")
    assert get_version() == "9.9.9"
    monkeypatch.delenv("IMMICHMERGE_VERSION")
    assert get_version()


@pytest.mark.parametrize("cap", [0, -0.1, 1.01, 3.0])
def test_distance_cap_is_bounded_to_the_query_range(cap: float) -> None:
    with pytest.raises(ValueError, match="default_distance_cap"):
        Settings(default_distance_cap=cap)
    assert Settings(default_distance_cap=1.0).default_distance_cap == 1.0


def test_a_hand_edit_past_the_cap_keeps_the_last_good_settings(tmp_path: Path) -> None:
    store = SettingsStore(tmp_path)
    write_settings(store.path, Settings(default_distance_cap=0.4))
    assert store.get().default_distance_cap == 0.4
    store.path.write_text(json.dumps({"default_distance_cap": 3.0}), encoding="utf-8")
    os.utime(store.path, (1, 1))
    assert store.get().default_distance_cap == 0.4
    assert store.error is not None
    assert "default_distance_cap" in store.error


def test_the_machine_learning_url_is_cleaned_and_empty_means_unset() -> None:
    assert load_environment({"IMMICHMERGE_ML_URL": " http://ml.example.invalid:3003/ "}).ml_url == (
        "http://ml.example.invalid:3003"
    )
    assert load_environment({"IMMICHMERGE_ML_URL": "  "}).ml_url is None
    assert load_environment({}).ml_url is None


def test_every_setting_still_applies_under_the_old_prefix() -> None:
    values = {
        "ALLOW_UNTESTED_VERSION": "true",
        "CACHE_DIR": "/old/cache",
        "CONFIG_DIR": "/old/config",
        "ML_URL": "http://ml.example.invalid:3003",
        "PORT": "9000",
        "SCAN_INTERVAL": "12",
        "STATIC_DIR": "/old/static",
    }
    assert set(values) == set(RENAMED_SETTINGS)
    old = load_environment({f"PEOPLEMERGE_{name}": value for name, value in values.items()})
    assert old == load_environment({f"IMMICHMERGE_{name}": value for name, value in values.items()})
    assert (old.port, old.scan_interval_hours, old.allow_untested_version) == (9000, 12, True)
    assert (old.config_dir, old.cache_dir, old.static_dir) == (
        Path("/old/config"),
        Path("/old/cache"),
        Path("/old/static"),
    )
    assert old.ml_url == "http://ml.example.invalid:3003"


def test_an_old_name_warns_with_the_new_one() -> None:
    _, warnings = read_old_prefix({"PEOPLEMERGE_PORT": "9000"})
    assert warnings == [
        "PEOPLEMERGE_PORT is deprecated and stops working in version 0.4. Rename it to IMMICHMERGE_PORT."
    ]


def test_the_new_name_wins_over_the_old_one_and_warns() -> None:
    env = {"PEOPLEMERGE_PORT": "9000", "IMMICHMERGE_PORT": "9001"}
    assert load_environment(env).port == 9001
    _, warnings = read_old_prefix(env)
    assert warnings == ["PEOPLEMERGE_PORT is ignored because IMMICHMERGE_PORT is set. Remove PEOPLEMERGE_PORT."]


def test_a_blank_value_counts_as_not_given_under_either_prefix() -> None:
    assert load_environment({"PEOPLEMERGE_PORT": "9000", "IMMICHMERGE_PORT": " "}).port == 9000
    assert read_old_prefix({"PEOPLEMERGE_PORT": " "}) == ({"PEOPLEMERGE_PORT": " "}, [])


def test_the_new_names_alone_warn_about_nothing() -> None:
    env = {f"IMMICHMERGE_{name}": "1" for name in RENAMED_SETTINGS}
    assert read_old_prefix(env) == (env, [])
