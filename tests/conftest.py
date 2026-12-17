# -*- coding: utf-8 -*-
"""Shared pytest fixtures keeping Vault clean and external runtime isolated."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.dont_write_bytecode = True


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Isolate external runtime data and optional project output dir in tmp_path."""
    data_dir = tmp_path / "runtime_data"
    project_dir = tmp_path / "vault_project"
    project_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("QQ_DIGEST_DATA_DIR", str(data_dir))
    monkeypatch.setenv("QQ_DIGEST_PROJECT_ROOT", str(project_dir))
    return {"data_dir": data_dir, "project_dir": project_dir}
