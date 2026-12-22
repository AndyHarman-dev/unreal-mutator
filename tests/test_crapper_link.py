"""crapper_link finds crapper in a sibling checkout under either folder name."""

from pathlib import Path

import pytest

from mutator import crapper_link


def _fake_checkout(parent: Path, name: str) -> Path:
    package = parent / name / "src" / "crapper"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    return parent / name / "src"


@pytest.mark.parametrize("folder", ["crapper", "unreal-crapper"])
def test_sibling_src_accepts_either_folder_name(tmp_path, monkeypatch, folder):
    expected = _fake_checkout(tmp_path, folder)
    project = tmp_path / "unreal-mutator"
    (project / "src" / "mutator").mkdir(parents=True)
    monkeypatch.setattr(crapper_link, "_project_root", lambda: project)
    assert crapper_link.sibling_src() == expected


def test_sibling_src_is_none_when_no_checkout_exists(tmp_path, monkeypatch):
    project = tmp_path / "unreal-mutator"
    project.mkdir()
    monkeypatch.setattr(crapper_link, "_project_root", lambda: project)
    assert crapper_link.sibling_src() is None
