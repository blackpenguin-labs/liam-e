"""Settings marked WorkspaceSecret read `<NAME>_FILE` files (#254); unmarked settings never do."""

from typing import Annotated

import pytest
from env import BaseEnv, WorkspaceSecret
from env._secret_files import SecretFileError
from pydantic import Field


class Settings(BaseEnv):
    liam_test_secret: Annotated[str | None, WorkspaceSecret()] = None
    liam_test_plain: str | None = None
    liam_test_aliased: Annotated[str | None, WorkspaceSecret()] = Field(None, validation_alias="LIAM_TEST_ALIAS")


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for name in ("LIAM_TEST_SECRET", "LIAM_TEST_PLAIN", "LIAM_TEST_ALIAS", "MISTRAL_SECRETS_ENABLED"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name + "_FILE", raising=False)


def test_file_fills_a_marked_setting(monkeypatch, tmp_path):
    (tmp_path / "secret").write_text("test-only-file\r\n")
    monkeypatch.setenv("LIAM_TEST_SECRET_FILE", str(tmp_path / "secret"))
    assert Settings().liam_test_secret == "test-only-file"


def test_lowercase_variable_and_alias(monkeypatch, tmp_path):
    (tmp_path / "secret").write_text("test-only-alias")
    monkeypatch.setenv("liam_test_alias_file", str(tmp_path / "secret"))
    assert Settings().liam_test_aliased == "test-only-alias"


def test_environment_wins_over_the_file(monkeypatch, tmp_path):
    (tmp_path / "secret").write_text("test-only-file")
    monkeypatch.setenv("LIAM_TEST_SECRET_FILE", str(tmp_path / "secret"))
    monkeypatch.setenv("LIAM_TEST_SECRET", "test-only-env")
    assert Settings().liam_test_secret == "test-only-env"


def test_unmarked_setting_ignores_its_file(monkeypatch, tmp_path):
    (tmp_path / "plain").write_text("test-only-file")
    monkeypatch.setenv("LIAM_TEST_PLAIN_FILE", str(tmp_path / "plain"))
    assert Settings().liam_test_plain is None


def test_empty_file_leaves_the_setting_unset(monkeypatch, tmp_path):
    (tmp_path / "secret").write_text("\n")
    monkeypatch.setenv("LIAM_TEST_SECRET_FILE", str(tmp_path / "secret"))
    assert Settings().liam_test_secret is None


@pytest.mark.parametrize("make", ["missing", "directory", "large", "binary"])
def test_unusable_file_fails_by_name_without_the_value(monkeypatch, tmp_path, make):
    path = tmp_path / "secret"
    if make == "directory":
        path.mkdir()
    elif make == "large":
        path.write_text("test-only-" + "x" * 70_000)
    elif make == "binary":
        path.write_bytes(b"test-only-\xff")
    monkeypatch.setenv("LIAM_TEST_SECRET_FILE", str(path))
    with pytest.raises(SecretFileError) as caught:
        Settings()
    assert "LIAM_TEST_SECRET_FILE" in str(caught.value)
    assert "test-only" not in str(caught.value)
