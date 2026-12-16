"""Account secrets cannot select application credentials."""

import os

import httpx
import pytest
from unittest.mock import Mock

from api.mail import secrets


def answer_with(monkeypatch, status, body=()):
    """Serve every secrets request with one fixed response, without network or a real credential."""
    monkeypatch.setattr(secrets, "mistral_app_token", lambda: "test-token")
    transport = httpx.MockTransport(lambda request: httpx.Response(status, json=list(body)))
    client = httpx.AsyncClient
    monkeypatch.setattr(secrets.httpx, "AsyncClient", lambda **kwargs: client(transport=transport, **kwargs))


def test_validate_secret_name():
    assert secrets.validate_secret_name("Yahoo-App-Password") == "yahoo-app-password"


@pytest.mark.parametrize("name", ["mail_token_encryption_key", "mistral_api_key", "", "../x-app-password", "foo-app-password-x"])
def test_validate_secret_name_rejects(name):
    with pytest.raises(secrets.SecretNameNotAllowedError):
        secrets.validate_secret_name(name)


def test_app_secret_names():
    assert "mail_token_encryption_key" in secrets.app_secret_names()


def test_reserved_matching_name(monkeypatch):
    monkeypatch.setattr(secrets, "app_secret_names", lambda: frozenset({"reserved-app-password"}))
    with pytest.raises(secrets.SecretNameNotAllowedError):
        secrets.validate_secret_name("reserved-app-password")


@pytest.mark.anyio
async def test_resolution_validates_before_http(monkeypatch):
    client = Mock()
    monkeypatch.setattr(secrets.httpx, "AsyncClient", client)
    with pytest.raises(secrets.SecretNameNotAllowedError):
        await secrets.resolve_workspace_secret("mistral_api_key")
    client.assert_not_called()


@pytest.mark.anyio
async def test_resolution_returns_the_named_value(monkeypatch):
    answer_with(monkeypatch, 200, [{"name": "secret:workspace:yahoo-app-password", "value": "test-value"}])
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-value"


@pytest.mark.anyio
async def test_missing_secret_is_not_found(monkeypatch):
    answer_with(monkeypatch, 404)
    with pytest.raises(secrets.WorkspaceSecretNotFoundError):
        await secrets.resolve_workspace_secret("yahoo-app-password")


@pytest.mark.anyio
@pytest.mark.parametrize("status", [401, 403])
async def test_refused_credential_is_not_a_missing_secret(monkeypatch, status):
    answer_with(monkeypatch, status)
    with pytest.raises(secrets.WorkspaceSecretAccessDeniedError):
        await secrets.resolve_workspace_secret("yahoo-app-password")


@pytest.fixture
def selfhosted(monkeypatch, tmp_path):
    """The selfhosted profile with an empty secrets directory and no Studio credential."""
    monkeypatch.setattr(secrets.deployment_env, "deployment_profile", "selfhosted")
    monkeypatch.setattr(secrets.selfhost_env, "selfhost_secrets_dir", str(tmp_path))
    monkeypatch.delenv("YAHOO_APP_PASSWORD", raising=False)
    monkeypatch.setattr(secrets, "mistral_app_token", Mock(side_effect=AssertionError("no Studio call")))
    monkeypatch.setattr(secrets.httpx, "AsyncClient", Mock(side_effect=AssertionError("no Studio call")))
    return tmp_path


@pytest.mark.anyio
async def test_selfhosted_reads_the_file_on_every_use(selfhosted):
    (selfhosted / "yahoo-app-password").write_text("test-only-1\n")
    assert await secrets.resolve_workspace_secret("Yahoo-App-Password") == "test-only-1"
    (selfhosted / "yahoo-app-password").write_text("test-only-2\n")
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-2"


@pytest.mark.anyio
async def test_selfhosted_falls_back_to_the_environment(selfhosted, monkeypatch):
    monkeypatch.setenv("YAHOO_APP_PASSWORD", "test-only-env")
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-env"
    (selfhosted / "yahoo-app-password").write_text("test-only-file")
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-file"


@pytest.mark.anyio
async def test_selfhosted_without_a_directory_uses_the_environment(selfhosted, monkeypatch):
    monkeypatch.setattr(secrets.selfhost_env, "selfhost_secrets_dir", "")
    monkeypatch.setenv("YAHOO_APP_PASSWORD", "test-only-env")
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-env"


@pytest.mark.anyio
@pytest.mark.parametrize("content", [None, "", "\n", "   "])
async def test_selfhosted_missing_or_empty_is_not_found(selfhosted, monkeypatch, content):
    if content is not None:
        (selfhosted / "yahoo-app-password").write_text(content)
        monkeypatch.setenv("YAHOO_APP_PASSWORD", "  ")
    with pytest.raises(secrets.WorkspaceSecretNotFoundError):
        await secrets.resolve_workspace_secret("yahoo-app-password")


@pytest.mark.anyio
@pytest.mark.parametrize("name", ["../yahoo-app-password", "a/yahoo-app-password", "..", "x.y-app-password", "mail_token_encryption_key"])
async def test_selfhosted_refuses_paths_and_app_secrets(selfhosted, name):
    with pytest.raises(secrets.SecretNameNotAllowedError):
        await secrets.resolve_workspace_secret(name)


@pytest.mark.anyio
async def test_selfhosted_refuses_a_link_out_of_the_directory(selfhosted, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "other"
    outside.write_text("test-only-outside")
    (selfhosted / "yahoo-app-password").symlink_to(outside)
    with pytest.raises(secrets.WorkspaceSecretNotFoundError) as caught:
        await secrets.resolve_workspace_secret("yahoo-app-password")
    assert "test-only-outside" not in str(caught.value)


@pytest.mark.anyio
async def test_selfhosted_follows_a_link_inside_the_directory(selfhosted):
    (selfhosted / "..data").mkdir()
    (selfhosted / "..data" / "yahoo-app-password").write_text("test-only-linked")
    (selfhosted / "yahoo-app-password").symlink_to(selfhosted / "..data" / "yahoo-app-password")
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-linked"


@pytest.mark.anyio
async def test_selfhosted_unreadable_file_is_not_found_without_the_value(selfhosted):
    (selfhosted / "yahoo-app-password").mkdir()
    with pytest.raises(secrets.WorkspaceSecretNotFoundError):
        await secrets.resolve_workspace_secret("yahoo-app-password")


@pytest.mark.anyio
async def test_selfhosted_reads_from_the_checked_descriptor_despite_an_entry_swap(selfhosted, tmp_path_factory, monkeypatch):
    """A process that swaps the entry after the check can neither redirect nor block the read.

    The swap happens between the open with its ``fstat`` check and the read — the window the
    two-step lookup left open. Reading from the already checked descriptor makes it harmless.
    """
    entry = selfhosted / "yahoo-app-password"
    entry.write_text("test-only-inside")
    outside = tmp_path_factory.mktemp("outside") / "other"
    outside.write_text("test-only-outside")
    real_read = secrets._read_secret_descriptor

    def swap_then_read(fd, key):
        entry.unlink()
        entry.symlink_to(outside)
        return real_read(fd, key)

    monkeypatch.setattr(secrets, "_read_secret_descriptor", swap_then_read)
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-inside"


@pytest.mark.anyio
async def test_selfhosted_refuses_a_fifo_without_the_environment(selfhosted, monkeypatch):
    monkeypatch.setenv("YAHOO_APP_PASSWORD", "test-only-stale")
    os.mkfifo(selfhosted / "yahoo-app-password")
    with pytest.raises(secrets.WorkspaceSecretNotFoundError) as caught:
        await secrets.resolve_workspace_secret("yahoo-app-password")
    assert "test-only-stale" not in str(caught.value)


@pytest.mark.anyio
async def test_selfhosted_follows_kubernetes_rotation_links(selfhosted):
    """The relative link chain a Kubernetes secret mount rotates keeps working."""
    (selfhosted / "..data_20261216000000.00000000").mkdir()
    (selfhosted / "..data_20261216000000.00000000" / "yahoo-app-password").write_text("test-only-rotated")
    (selfhosted / "..data").symlink_to("..data_20261216000000.00000000")
    (selfhosted / "yahoo-app-password").symlink_to("..data/yahoo-app-password")
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-rotated"


@pytest.mark.anyio
async def test_selfhosted_unreadable_directory_is_not_found_without_the_environment(selfhosted, monkeypatch):
    monkeypatch.setenv("YAHOO_APP_PASSWORD", "test-only-stale")
    (selfhosted / "yahoo-app-password").write_text("test-only-file")
    selfhosted.chmod(0o000)
    try:
        with pytest.raises(secrets.WorkspaceSecretNotFoundError) as caught:
            await secrets.resolve_workspace_secret("yahoo-app-password")
        assert "test-only-stale" not in str(caught.value)
    finally:
        selfhosted.chmod(0o700)


@pytest.mark.anyio
async def test_selfhosted_unreadable_entry_is_not_found_without_the_environment(selfhosted, monkeypatch):
    monkeypatch.setenv("YAHOO_APP_PASSWORD", "test-only-stale")
    entry = selfhosted / "yahoo-app-password"
    entry.write_text("test-only-file")
    entry.chmod(0o000)
    with pytest.raises(secrets.WorkspaceSecretNotFoundError) as caught:
        await secrets.resolve_workspace_secret("yahoo-app-password")
    assert "test-only-stale" not in str(caught.value)


@pytest.mark.anyio
async def test_selfhosted_empty_or_broken_entry_does_not_fall_back_to_the_environment(selfhosted, monkeypatch):
    monkeypatch.setenv("YAHOO_APP_PASSWORD", "test-only-stale")
    entry = selfhosted / "yahoo-app-password"
    entry.write_text("")
    with pytest.raises(secrets.WorkspaceSecretNotFoundError):
        await secrets.resolve_workspace_secret("yahoo-app-password")
    entry.unlink()
    entry.symlink_to("..data/yahoo-app-password")
    with pytest.raises(secrets.WorkspaceSecretNotFoundError):
        await secrets.resolve_workspace_secret("yahoo-app-password")


@pytest.mark.anyio
async def test_selfhosted_symlinked_directory_accepts_absolute_links_to_the_resolved_directory(selfhosted, monkeypatch):
    """A symlinked secrets directory accepts absolute links that name the resolved directory."""
    real = selfhosted / "real-secrets"
    real.mkdir()
    (real / "other-name").write_text("test-only-resolved")
    linked = selfhosted / "linked-secrets"
    linked.symlink_to(real)
    monkeypatch.setattr(secrets.selfhost_env, "selfhost_secrets_dir", str(linked))
    (linked / "yahoo-app-password").symlink_to(real / "other-name")
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-resolved"


@pytest.mark.anyio
async def test_selfhosted_absolute_link_below_the_root_starts_again_at_the_root(selfhosted):
    """An absolute link found in a nested directory resolves from the root, not from the nest."""
    (selfhosted / "..data").mkdir()
    (selfhosted / "..data" / "other-name").write_text("test-only-nested")
    (selfhosted / "sub").mkdir()
    (selfhosted / "sub" / "yahoo-app-password").symlink_to(selfhosted / "..data" / "other-name")
    (selfhosted / "yahoo-app-password").symlink_to("sub/yahoo-app-password")
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-nested"


@pytest.mark.anyio
async def test_selfhosted_follows_relative_links_with_parent_components_that_stay_inside(selfhosted):
    """Relative links with ``..`` keep working as long as they stay inside the directory."""
    (selfhosted / "..data").mkdir()
    (selfhosted / "..data" / "yahoo-app-password").write_text("test-only-up")
    (selfhosted / "sub").mkdir()
    (selfhosted / "sub" / "yahoo-app-password").symlink_to("../..data/yahoo-app-password")
    (selfhosted / "yahoo-app-password").symlink_to("sub/yahoo-app-password")
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-up"


@pytest.mark.anyio
async def test_selfhosted_refuses_relative_links_with_parent_components_that_leave(selfhosted, tmp_path_factory, monkeypatch):
    monkeypatch.setenv("YAHOO_APP_PASSWORD", "test-only-stale")
    outside = tmp_path_factory.mktemp("outside") / "yahoo-app-password"
    outside.write_text("test-only-outside")
    (selfhosted / "sub").mkdir()
    (selfhosted / "sub" / "yahoo-app-password").symlink_to(os.path.relpath(outside, selfhosted / "sub"))
    (selfhosted / "yahoo-app-password").symlink_to("sub/yahoo-app-password")
    with pytest.raises(secrets.WorkspaceSecretNotFoundError) as caught:
        await secrets.resolve_workspace_secret("yahoo-app-password")
    assert "test-only-outside" not in str(caught.value)


@pytest.mark.anyio
async def test_selfhosted_vanishing_link_is_an_error_not_the_environment(selfhosted, monkeypatch):
    """A link that disappears between the entry's stat and its resolution is an error, not absence."""
    monkeypatch.setenv("YAHOO_APP_PASSWORD", "test-only-stale")
    entry = selfhosted / "yahoo-app-password"
    entry.symlink_to("other-name")
    (selfhosted / "other-name").write_text("test-only-inside")
    real_realpath = os.path.realpath

    def vanishing_realpath(path, **kwargs):
        if os.fspath(path) == str(entry):
            entry.unlink()
        return real_realpath(path, **kwargs)

    monkeypatch.setattr(os.path, "realpath", vanishing_realpath)
    with pytest.raises(secrets.WorkspaceSecretNotFoundError) as caught:
        await secrets.resolve_workspace_secret("yahoo-app-password")
    assert "test-only-stale" not in str(caught.value)


@pytest.mark.anyio
async def test_selfhosted_follows_a_link_through_an_alias_directory(selfhosted):
    """A relative link through an alias directory and back up resolves the alias before the parent.

    ``alias/..`` is the parent of the alias target, not of the alias: the same-named file at the
    root is a decoy that only an implementation collapsing ``alias/..`` too early would read.
    """
    (selfhosted / "..data").mkdir()
    (selfhosted / "..data" / "nested").mkdir()
    (selfhosted / "..data" / "other-name").write_text("test-only-alias")
    (selfhosted / "other-name").write_text("test-only-root")
    (selfhosted / "alias").symlink_to("..data/nested")
    (selfhosted / "yahoo-app-password").symlink_to("alias/../other-name")
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-alias"


@pytest.mark.anyio
async def test_selfhosted_follows_a_link_through_an_alias_to_the_directory_itself(selfhosted):
    """A relative link through an alias that points at ``.`` stays readable."""
    (selfhosted / "..data").mkdir()
    (selfhosted / "..data" / "other-name").write_text("test-only-dot-alias")
    (selfhosted / "alias").symlink_to(".")
    (selfhosted / "yahoo-app-password").symlink_to("alias/..data/other-name")
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-dot-alias"


@pytest.mark.anyio
async def test_selfhosted_follows_a_link_target_with_many_components(selfhosted):
    """A link target with many components, including ``.`` and ``..``, stays readable."""
    (selfhosted / "..data").mkdir()
    (selfhosted / "..data" / "sub").mkdir()
    (selfhosted / "..data" / "yahoo-app-password").write_text("test-only-many")
    (selfhosted / "alias").symlink_to("..data")
    (selfhosted / "yahoo-app-password").symlink_to("alias/.././..data/sub/../yahoo-app-password")
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-many"


@pytest.mark.anyio
async def test_selfhosted_reads_through_a_directory_that_cannot_be_listed(selfhosted):
    """A secrets directory that can be searched but not listed still resolves the entry."""
    nested = selfhosted / "..data"
    nested.mkdir()
    (nested / "yahoo-app-password").write_text("test-only-searched")
    nested.chmod(0o111)
    try:
        (selfhosted / "yahoo-app-password").symlink_to("..data/yahoo-app-password")
        assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-searched"
    finally:
        nested.chmod(0o700)


@pytest.mark.anyio
async def test_selfhosted_refuses_a_swap_to_an_outside_file_between_check_and_open(selfhosted, tmp_path_factory, monkeypatch):
    """A swap for a link outside between the regular-file check and the open is refused, without the value."""
    monkeypatch.setenv("YAHOO_APP_PASSWORD", "test-only-stale")
    entry = selfhosted / "yahoo-app-password"
    entry.write_text("test-only-inside")
    outside = tmp_path_factory.mktemp("outside") / "other"
    outside.write_text("test-only-outside")
    real_open = os.open
    swapped = []

    def swapping_open(path, flags, *args, **kwargs):
        by_name = os.fspath(path) == str(entry)
        by_component = kwargs.get("dir_fd") is not None and os.fspath(path) == "yahoo-app-password"
        if (by_name or by_component) and not swapped:
            swapped.append(True)
            entry.unlink()
            entry.symlink_to(outside)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swapping_open)
    with pytest.raises(secrets.WorkspaceSecretNotFoundError) as caught:
        await secrets.resolve_workspace_secret("yahoo-app-password")
    assert "test-only-outside" not in str(caught.value)
    assert "test-only-stale" not in str(caught.value)


@pytest.mark.anyio
async def test_selfhosted_retries_when_a_rotation_flips_the_root_link(selfhosted, monkeypatch):
    """A root link that rotates between the open and the check succeeds on the second try."""
    (selfhosted / "..data_1").mkdir()
    (selfhosted / "..data_1" / "yahoo-app-password").write_text("test-only-rotated-1")
    (selfhosted / "..data_2").mkdir()
    (selfhosted / "..data_2" / "yahoo-app-password").write_text("test-only-rotated-2")
    (selfhosted / "..data").symlink_to("..data_1")
    (selfhosted / "yahoo-app-password").symlink_to("..data/yahoo-app-password")
    real_realpath = os.path.realpath
    rotated = []

    def rotating_realpath(path, **kwargs):
        if path == str(selfhosted / "yahoo-app-password") and not rotated:
            rotated.append(True)
            (selfhosted / "..data").unlink()
            (selfhosted / "..data").symlink_to("..data_2")
        return real_realpath(path, **kwargs)

    monkeypatch.setattr(os.path, "realpath", rotating_realpath)
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-rotated-2"


@pytest.mark.anyio
async def test_selfhosted_closes_the_descriptor_when_the_check_fails(selfhosted, monkeypatch):
    """No descriptor is left open when the fstat check of an opened entry raises."""
    (selfhosted / "yahoo-app-password").write_text("test-only")
    real_fstat, real_open = os.fstat, os.open
    opened_fds = []

    def recording_open(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        opened_fds.append(fd)
        return fd

    def failing_fstat(fd):
        if fd in opened_fds:
            raise OSError("check failed")
        return real_fstat(fd)

    monkeypatch.setattr(os, "open", recording_open)
    monkeypatch.setattr(os, "fstat", failing_fstat)
    with pytest.raises(secrets.WorkspaceSecretNotFoundError):
        await secrets.resolve_workspace_secret("yahoo-app-password")
    assert opened_fds
    for fd in opened_fds:
        with pytest.raises(OSError):
            real_fstat(fd)


@pytest.fixture
def rotating_root(selfhosted):
    """A configured secrets directory that is a rotating link: two real targets and a link to the first."""
    first = selfhosted / "rotation-first"
    first.mkdir()
    second = selfhosted / "rotation-second"
    second.mkdir()
    linked = selfhosted / "linked-secrets"
    linked.symlink_to(first)
    return linked, first, second


@pytest.mark.anyio
async def test_selfhosted_rotated_root_link_is_not_treated_as_absence(selfhosted, rotating_root, monkeypatch):
    """A root link that rotates away between the directory lookup and the entry stat is not absence.

    The old lookup statted the configured directory and then the entry by path; a link that
    rotated in between made the entry look absent, so a stale environment value was used. The
    pinned root descriptor keeps the file of the directory that was resolved.
    """
    monkeypatch.setenv("YAHOO_APP_PASSWORD", "test-only-stale")
    linked, first, second = rotating_root
    (first / "yahoo-app-password").write_text("test-only-inside")
    monkeypatch.setattr(secrets.selfhost_env, "selfhost_secrets_dir", str(linked))
    real_lstat = os.lstat
    rotated = []

    def rotating_lstat(path, *args, **kwargs):
        if os.fspath(path) == str(linked / "yahoo-app-password") and not rotated:
            rotated.append(True)
            linked.unlink()
            linked.symlink_to(second)
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", rotating_lstat)
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-inside"


@pytest.mark.anyio
async def test_selfhosted_reads_the_rotated_target_when_the_root_link_flips_during_the_lookup(selfhosted, rotating_root, monkeypatch):
    """A root link that flips while the pinned descriptor has no entry leads to the new target.

    The entry is statted against the pinned descriptor; the flip is noticed because the
    configured directory no longer leads to that descriptor, and the next attempt reads the
    new target — never the environment.
    """
    monkeypatch.setenv("YAHOO_APP_PASSWORD", "test-only-stale")
    linked, first, second = rotating_root
    (second / "yahoo-app-password").write_text("test-only-rotated")
    monkeypatch.setattr(secrets.selfhost_env, "selfhost_secrets_dir", str(linked))
    real_stat = os.stat
    rotated = []

    def rotating_stat(path, *args, **kwargs):
        if kwargs.get("dir_fd") is not None and not rotated:
            rotated.append(True)
            linked.unlink()
            linked.symlink_to(second)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", rotating_stat)
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-rotated"


@pytest.mark.anyio
async def test_selfhosted_rotated_root_link_without_the_entry_is_an_error_not_the_environment(selfhosted, rotating_root, monkeypatch):
    """A root link that rotates while the entry is missing everywhere never reaches the environment."""
    monkeypatch.setenv("YAHOO_APP_PASSWORD", "test-only-stale")
    linked, first, second = rotating_root
    monkeypatch.setattr(secrets.selfhost_env, "selfhost_secrets_dir", str(linked))
    real_stat = os.stat
    rotated = []

    def rotating_stat(path, *args, **kwargs):
        if kwargs.get("dir_fd") is not None and not rotated:
            rotated.append(True)
            linked.unlink()
            linked.symlink_to(second)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", rotating_stat)
    with pytest.raises(secrets.WorkspaceSecretNotFoundError) as caught:
        await secrets.resolve_workspace_secret("yahoo-app-password")
    assert "test-only-stale" not in str(caught.value)


@pytest.mark.anyio
async def test_selfhosted_a_swapped_ancestor_cannot_make_an_outside_file_look_inside(selfhosted, tmp_path_factory, monkeypatch):
    """A directory swapped after the entry's resolution cannot smuggle an outside file in.

    The entry is opened while ``sub`` leads outside; for the check that follows the path again,
    ``sub`` becomes a real directory inside, and before the final comparison it leads outside
    once more. Opening component by component from pinned descriptors, following no link after
    the one resolution, reads the inside file; a check that walks the path again reads the
    outside file.
    """
    monkeypatch.setenv("YAHOO_APP_PASSWORD", "test-only-stale")
    outside_dir = tmp_path_factory.mktemp("outside")
    (outside_dir / "other-name").write_text("test-only-outside")
    inside = selfhosted / "inside"
    inside.mkdir()
    (inside / "other-name").write_text("test-only-inside")
    sub = selfhosted / "sub"
    sub.symlink_to(outside_dir)
    entry = selfhosted / "yahoo-app-password"
    entry.symlink_to("sub/other-name")
    real_realpath, real_stat = os.path.realpath, os.stat
    swapped = []

    def inside_for_the_resolution(path, **kwargs):
        if os.fspath(path) == str(entry) and not swapped:
            swapped.append("resolved")
            sub.unlink()
            inside.rename(sub)
        return real_realpath(path, **kwargs)

    def outside_for_the_comparison(path, *args, **kwargs):
        if kwargs.get("follow_symlinks") is False and kwargs.get("dir_fd") is None and "resolved" in swapped and "compared" not in swapped:
            swapped.append("compared")
            sub.rename(inside)
            sub.symlink_to(outside_dir)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", inside_for_the_resolution)
    monkeypatch.setattr(os, "stat", outside_for_the_comparison)
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-inside"
