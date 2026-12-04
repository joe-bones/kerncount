import pytest

from kerncount import settings


def test_a_hand_edited_settings_file_with_a_windows_path_gets_a_readable_error(tmp_path):
    (tmp_path / "settings.toml").write_text('[project]\nraw_dir = "C:\\Users\\lab\\data"\n', encoding="utf-8")
    with pytest.raises(ValueError) as e:
        settings.load(tmp_path)
    msg = str(e.value)
    assert str(tmp_path / "settings.toml") in msg and "line 2" in msg
    assert "forward slashes" in msg  # the likely cause: backslashes in a quoted path


def test_a_valid_settings_file_still_loads(tmp_path):
    (tmp_path / "settings.toml").write_text('[project]\nraw_dir = "C:/Users/lab/data"\n', encoding="utf-8")
    assert settings.load(tmp_path)["project"]["raw_dir"] == "C:/Users/lab/data"


def _keys(d, p=""):
    for k, v in d.items():
        if isinstance(v, dict) and v:
            yield from _keys(v, p + k + ".")
        else:
            yield p + k


def test_new_projects_freeze_every_default():
    """Q15 (decided 2026-12-04): a project keeps the settings it was created with. Every default is written into
    the new project's settings.toml, so a later release that changes a default never changes an existing project
    (the version gate lists the changed defaults as an advisory instead)."""
    import tomllib

    from kerncount import settings
    from kerncount.tumour import config as tumour

    written = set(_keys(tomllib.loads(settings.TEMPLATE.format(raw_dir="x"))))
    assert set(_keys(settings.DEFAULTS)) - written == set()
    written = set(_keys(tomllib.loads(tumour.TEMPLATE.format(raw_dir="x"))))
    assert set(_keys({"tumour": tumour.DEFAULTS})) - written == set()
