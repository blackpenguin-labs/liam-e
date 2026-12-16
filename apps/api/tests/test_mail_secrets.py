"""Account secrets cannot select application credentials."""

import errno
import os

import httpx
import pytest
from unittest.mock import Mock

from api.mail import secrets

# Root ignores file modes, so a test that denies access through ``chmod`` would not deny anything.
_RUNNING_AS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0
_MODE_TESTS_SKIP_REASON = "file modes are not enforced for root"
# Reading through a searchable but unlistable directory needs ``O_PATH`` (see docs/self-hosting.md:
# the profile requires a Linux server, so the platform of the tests normally has it).
_HAS_O_PATH = hasattr(os, "O_PATH")
_O_PATH_SKIP_REASON = "a searchable but unlistable directory needs O_PATH"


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
    swapped = []

    def swap_then_read(fd, key):
        swapped.append(True)
        entry.unlink()
        entry.symlink_to(outside)
        return real_read(fd, key)

    monkeypatch.setattr(secrets, "_read_secret_descriptor", swap_then_read)
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-inside"
    assert swapped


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
@pytest.mark.skipif(_RUNNING_AS_ROOT, reason=_MODE_TESTS_SKIP_REASON)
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
async def test_selfhosted_permission_error_on_the_directory_is_not_found_without_the_environment(selfhosted, monkeypatch):
    """A directory the entry stat may not search gives the sanitized error, never the environment.

    Works for every user, root included: the ``PermissionError`` that an unreadable secrets
    directory causes in the entry stat against the pinned root descriptor is raised from
    that very call, so no file mode has to be enforced.
    """
    monkeypatch.setenv("YAHOO_APP_PASSWORD", "test-only-stale")
    (selfhosted / "yahoo-app-password").write_text("test-only-file")
    real_stat = os.stat
    denied = []

    def denying_stat(path, *args, **kwargs):
        if kwargs.get("dir_fd") is not None and not denied:
            denied.append(True)
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", denying_stat)
    with pytest.raises(secrets.WorkspaceSecretNotFoundError) as caught:
        await secrets.resolve_workspace_secret("yahoo-app-password")
    assert denied
    assert "test-only-stale" not in str(caught.value)


@pytest.mark.anyio
@pytest.mark.skipif(_RUNNING_AS_ROOT, reason=_MODE_TESTS_SKIP_REASON)
async def test_selfhosted_unreadable_entry_is_not_found_without_the_environment(selfhosted, monkeypatch):
    monkeypatch.setenv("YAHOO_APP_PASSWORD", "test-only-stale")
    entry = selfhosted / "yahoo-app-password"
    entry.write_text("test-only-file")
    entry.chmod(0o000)
    with pytest.raises(secrets.WorkspaceSecretNotFoundError) as caught:
        await secrets.resolve_workspace_secret("yahoo-app-password")
    assert "test-only-stale" not in str(caught.value)


@pytest.mark.anyio
async def test_selfhosted_permission_error_on_the_entry_is_not_found_without_the_environment(selfhosted, monkeypatch):
    """An entry that may not be opened gives the sanitized error, never the environment.

    Works for every user, root included: the ``PermissionError`` that an unreadable entry file
    causes in the open of the final component against the held descriptor is raised from
    that very call, so no file mode has to be enforced.
    """
    monkeypatch.setenv("YAHOO_APP_PASSWORD", "test-only-stale")
    (selfhosted / "yahoo-app-password").write_text("test-only-file")
    real_open = os.open
    denied = []

    def denying_open(path, flags, *args, **kwargs):
        if kwargs.get("dir_fd") is not None and os.fspath(path) == "yahoo-app-password" and not denied:
            denied.append(True)
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", denying_open)
    with pytest.raises(secrets.WorkspaceSecretNotFoundError) as caught:
        await secrets.resolve_workspace_secret("yahoo-app-password")
    assert denied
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
    vanished = []

    def vanishing_realpath(path, **kwargs):
        if os.fspath(path) == str(entry):
            vanished.append(True)
            entry.unlink()
        return real_realpath(path, **kwargs)

    monkeypatch.setattr(os.path, "realpath", vanishing_realpath)
    with pytest.raises(secrets.WorkspaceSecretNotFoundError) as caught:
        await secrets.resolve_workspace_secret("yahoo-app-password")
    assert vanished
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
@pytest.mark.skipif(not _HAS_O_PATH, reason=_O_PATH_SKIP_REASON)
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
    assert swapped
    assert "test-only-outside" not in str(caught.value)
    assert "test-only-stale" not in str(caught.value)


@pytest.mark.anyio
async def test_selfhosted_reads_the_flipped_target_when_a_rotation_flips_the_data_link(selfhosted, monkeypatch):
    """A data link that flips during the entry's resolution is followed to the new target."""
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
    assert rotated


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


@pytest.mark.anyio
async def test_selfhosted_a_failing_close_keeps_the_other_descriptors_closed(selfhosted, monkeypatch):
    """One failing close neither keeps the other descriptors open nor loses the checked one.

    The intermediate directory's close fails during a successful lookup: the root and the
    entry descriptors are still closed, and the checked entry descriptor still delivers the
    secret instead of being lost to the cleanup error.
    """
    (selfhosted / "..data").mkdir()
    (selfhosted / "..data" / "yahoo-app-password").write_text("test-only")
    (selfhosted / "yahoo-app-password").symlink_to("..data/yahoo-app-password")
    real_open, real_close, real_fstat = os.open, os.close, os.fstat
    opened, failed = [], []

    def recording_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        opened.append(fd)
        return fd

    def failing_close(fd):
        if fd in opened and not failed:
            failed.append(fd)
            raise OSError("close failed")
        real_close(fd)

    monkeypatch.setattr(os, "open", recording_open)
    monkeypatch.setattr(os, "close", failing_close)
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only"
    assert failed
    for fd in opened:
        if fd == failed[0]:
            continue
        with pytest.raises(OSError):
            real_fstat(fd)
    real_close(failed[0])


@pytest.mark.anyio
async def test_selfhosted_a_failing_close_does_not_lose_the_read_result(selfhosted, monkeypatch):
    """A close that fails after the read does not cost the secret that was already read."""
    (selfhosted / "yahoo-app-password").write_text("test-only")
    real_open, real_close, real_fstat = os.open, os.close, os.fstat
    opened = []

    def recording_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        opened.append(fd)
        return fd

    def failing_close(fd):
        if fd in opened and fd == opened[-1]:
            raise OSError("close failed")
        real_close(fd)

    monkeypatch.setattr(os, "open", recording_open)
    monkeypatch.setattr(os, "close", failing_close)
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only"
    for fd in opened[:-1]:
        with pytest.raises(OSError):
            real_fstat(fd)
    real_close(opened[-1])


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

    The entry is statted against the pinned root descriptor, so a root link that rotates after
    the directory was resolved cannot make the entry look absent and bring a stale environment
    value in — a lookup that stats the entry by path would miss it in the new target.
    """
    monkeypatch.setenv("YAHOO_APP_PASSWORD", "test-only-stale")
    linked, first, second = rotating_root
    (first / "yahoo-app-password").write_text("test-only-inside")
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
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-inside"
    assert rotated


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
    assert rotated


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
    assert rotated
    assert "test-only-stale" not in str(caught.value)


async def test_selfhosted_a_root_link_removed_without_replacement_is_an_error_not_the_environment(selfhosted, rotating_root, monkeypatch):
    """A configured root link that is removed without replacement during the lookup never reaches the environment.

    The entry is absent from the pinned directory, and the configured path no longer leads
    anywhere: that is a change during the lookup, so after the attempts the sanitized error
    remains — a stale environment value is never used.
    """
    monkeypatch.setenv("YAHOO_APP_PASSWORD", "test-only-stale")
    linked, first, second = rotating_root
    monkeypatch.setattr(secrets.selfhost_env, "selfhost_secrets_dir", str(linked))
    real_stat = os.stat
    removed = []

    def removing_stat(path, *args, **kwargs):
        if kwargs.get("dir_fd") is not None and not removed:
            removed.append(True)
            linked.unlink()
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", removing_stat)
    with pytest.raises(secrets.WorkspaceSecretNotFoundError) as caught:
        await secrets.resolve_workspace_secret("yahoo-app-password")
    assert removed
    assert "test-only-stale" not in str(caught.value)


@pytest.mark.anyio
async def test_selfhosted_a_swapped_ancestor_cannot_make_an_outside_file_look_inside(selfhosted, tmp_path_factory, monkeypatch):
    """A directory swapped after the entry's resolution cannot redirect the read outside.

    The ancestor directory is swapped for a link outside right after its descriptor has been
    opened; the remaining components are opened through the held descriptors, so the read
    stays with the inside file — a lookup that follows the path again would reach the outside
    file through the swapped ancestor.
    """
    monkeypatch.setenv("YAHOO_APP_PASSWORD", "test-only-stale")
    outside_dir = tmp_path_factory.mktemp("outside")
    (outside_dir / "other-name").write_text("test-only-outside")
    sub = selfhosted / "sub"
    sub.mkdir()
    (sub / "other-name").write_text("test-only-inside")
    entry = selfhosted / "yahoo-app-password"
    entry.symlink_to("sub/other-name")
    real_open = os.open
    swapped = []

    def swapping_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if kwargs.get("dir_fd") is not None and os.fspath(path) == "sub" and not swapped:
            swapped.append(True)
            sub.rename(selfhosted / "moved-away")
            sub.symlink_to(outside_dir)
        return fd

    monkeypatch.setattr(os, "open", swapping_open)
    assert await secrets.resolve_workspace_secret("yahoo-app-password") == "test-only-inside"
    assert swapped
