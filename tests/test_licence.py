"""The licence, citations and third-party licences are visible inside kerncount (About panel, `kerncount licence`)."""
import tomllib
from pathlib import Path

from kerncount import cli, licence

REPO = Path(__file__).resolve().parents[1]


def test_licence_file_is_shipped_in_the_wheel_and_found_from_source():
    meta = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert meta["license"] == "MIT" and meta["license-files"] == [licence.FILE]
    text = licence.text()
    assert text is not None and text.startswith("MIT Licence") and licence.REPO_URL in text
    for doi in ("10.1007/978-3-030-00934-2_30", "10.1109/WACV45572.2020.9093435", "10.1109/ISBIC56247.2022.9854534"):
        assert doi in text  # the three StarDist references
        assert any(doi in r for r in licence.STARDIST_REFERENCES)


def test_citation_names_the_version_and_the_github_release():
    c = licence.citation("0.5.2")
    assert "version 0.5.2" in c and licence.REPO_URL in c and "/releases/tag/v0.5.2" in c


def test_installed_libraries_are_listed_with_their_licences():
    pk = {p["name"].lower(): p for p in licence.packages()}
    for name in ("numpy", "scipy", "pandas"):
        assert name in pk and pk[name]["version"] and pk[name]["licence"]
    info = licence.info()
    assert info["licence"] == "MIT" and info["text"] and len(info["stardist"]) == 3


def test_cli_prints_licence_citation_and_libraries(capsys):
    cli.main(["licence"])
    out = capsys.readouterr().out
    assert out.startswith("MIT Licence") and "How to cite this installation" in out and "numpy" in out
    cli.main(["cite", "--no-packages"])
    assert "Libraries installed" not in capsys.readouterr().out
