"""Where data goes: VESTPY_DATA_PATH, then vestpy.toml, then ~/.vestpy."""

from __future__ import annotations

from pathlib import Path

import pytest

import vestpy.paths as paths
from vestpy.paths import ConfigError, data_path


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    (root / "pyproject.toml").touch()
    monkeypatch.setattr(paths, "REPO_ROOT", root)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.delenv("VESTPY_DATA_PATH", raising=False)
    return root


def test_the_default_is_the_home_folder(repo: Path) -> None:
    assert data_path() == repo.parent / "home" / ".vestpy"


def test_the_real_repo_root_is_this_checkout() -> None:
    assert Path(__file__).resolve().parents[1] == paths.REPO_ROOT


def test_a_relative_config_path_is_taken_from_the_config_folder(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (repo / "vestpy.toml").write_text('data_path = "../shared"\n')
    monkeypatch.chdir(tmp_path.parent)
    assert data_path() == repo.parent / "shared"


def test_absolute_and_home_config_paths(repo: Path, tmp_path: Path) -> None:
    (repo / "vestpy.toml").write_text(f'data_path = "{(tmp_path / "abs").as_posix()}"\n')
    assert data_path() == (tmp_path / "abs").resolve()
    (repo / "vestpy.toml").write_text('data_path = "~/vest"\n')
    assert data_path() == (tmp_path / "home" / "vest").resolve()


def test_the_environment_wins_over_the_config(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (repo / "vestpy.toml").write_text('data_path = "configured"\n')
    monkeypatch.setenv("VESTPY_DATA_PATH", str(tmp_path / "env"))
    assert data_path() == (tmp_path / "env").resolve()


def test_a_config_without_data_path_means_the_default(repo: Path) -> None:
    (repo / "vestpy.toml").write_text("# nothing set\n")
    assert data_path() == repo.parent / "home" / ".vestpy"


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ('data_path = "unclosed', "not valid TOML"),
        ("data_path = 5", "non-empty string"),
        ('data_path = " "', "non-empty string"),
        ('datapath = "typo"', "unknown setting datapath"),
    ],
)
def test_a_config_that_cant_be_read_as_meant_is_refused(repo: Path, text: str, why: str) -> None:
    (repo / "vestpy.toml").write_text(text)
    with pytest.raises(ConfigError, match=why):
        data_path()


def test_an_installed_copy_ignores_a_config_beside_it(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (repo / "pyproject.toml").unlink()
    (repo / "vestpy.toml").write_text('data_path = "configured"\n')
    assert data_path() == repo.parent / "home" / ".vestpy"
    monkeypatch.setenv("VESTPY_DATA_PATH", str(tmp_path / "env"))
    assert data_path() == (tmp_path / "env").resolve()


def test_the_example_config_is_the_default(repo: Path) -> None:
    example = Path(__file__).resolve().parents[1] / "vestpy.example.toml"
    (repo / "vestpy.toml").write_text(example.read_text())
    assert data_path() == repo.parent / "home" / ".vestpy"
