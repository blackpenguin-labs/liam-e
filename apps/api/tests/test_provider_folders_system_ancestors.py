"""A folder that contains a system folder is as protected as the system folder itself (#440 follow-up)."""

import json
from unittest.mock import AsyncMock

import httpx
import pytest

from api.mail import action_backends, proposals, provider_destinations, provider_folders
from api.mail.provider_folders import graph_folders, imap_listing_entries, imap_mailboxes, imap_mutable_mailboxes
from test_chat_proposals import store  # noqa: F401
from test_destination_rename_delete import FilingImapServer
from test_mail_delete import fake_imap  # noqa: F401
from test_provider_destinations import GraphFake, mock_imap, setup

pytestmark = pytest.mark.anyio


def test_imap_parent_of_a_special_use_mailbox_is_not_mutable():
    listing = [
        b'(\\HasChildren) "/" "Mail"',
        b'(\\HasNoChildren \\Sent) "/" "Mail/Sent"',
        b'(\\HasNoChildren) "/" "Projects"',
        b'(\\HasNoChildren) "/" "Mail2"',
    ]
    assert [wire for _, wire in imap_mutable_mailboxes(listing)] == ["Projects", "Mail2"]
    # Reading and the existence checks still see every selectable mailbox.
    assert [wire for _, wire in imap_mailboxes(listing)] == ["Mail", "Mail/Sent", "Projects", "Mail2"]


def test_imap_grandparent_of_a_system_mailbox_is_not_mutable():
    listing = [
        b'(\\HasChildren) "." "A"',
        b'(\\HasChildren) "." "A.B"',
        b'(\\HasNoChildren \\Trash) "." "A.B.Bin"',
    ]
    assert imap_mutable_mailboxes(listing) == []


def test_imap_mixed_namespaces_use_the_delimiter_of_each_system_mailbox():
    listing = [
        b'(\\HasChildren) "/" "Other"',
        b'(\\HasChildren) "." "Mail"',
        b'(\\HasNoChildren \\Sent) "." "Mail.Sent"',
        b'(\\HasNoChildren) "/" "Other/Plain"',
    ]
    # The first LIST answer uses "/", but Mail.Sent lives in a "." namespace.
    assert [wire for _, wire in imap_mutable_mailboxes(listing)] == ["Other", "Other/Plain"]


def test_imap_list_extension_data_is_not_part_of_the_mailbox_name_for_rename_and_delete():
    listing = [
        b'(\\HasChildren) "/" "Mail" ("CHILDINFO" ("SUBSCRIBED"))',
        b'(\\HasNoChildren \\Sent) "/" "Mail/Sent" ("CHILDINFO" ("SUBSCRIBED"))',
        b'(\\HasNoChildren) "/" Plain ("CHILDINFO" ("SUBSCRIBED"))',
    ]
    assert [wire for _, wire in imap_mutable_mailboxes(listing)] == ["Plain"]


def test_imap_literal_is_the_mailbox_name_only_in_the_name_position_for_rename_and_delete():
    # imaplib answers a line that ends in a literal marker as (line, literal), then the rest of the answer.
    named = [
        (b'(\\HasNoChildren) "/" {5}', b"Plain"), b"",
        b'(\\HasChildren) "/" "Mail"',
        (b'(\\HasNoChildren \\Sent) "/" {9}', b"Mail/Sent"), b"",
    ]
    assert [wire for _, wire in imap_mutable_mailboxes(named)] == ["Plain"]
    # Extension data may follow a literal name as it may follow any other name: imaplib hands it
    # over as the next item. Such an answer is valid, so the other mailboxes stay changeable.
    extended = [
        (b'(\\HasNoChildren) "/" {5}', b"Plain"), b' ("CHILDINFO" ("SUBSCRIBED"))',
        b'(\\HasChildren) "/" "Mail"',
        (b'(\\HasNoChildren \\Sent) "/" {9}', b"Mail/Sent"), b' ("CHILDINFO" ("SUBSCRIBED"))',
        b'(\\HasNoChildren) "/" "Other"',
    ]
    assert [wire for _, wire in imap_mutable_mailboxes(extended)] == ["Plain", "Other"]
    # A literal that is shorter or longer than announced is not the name the server stated.
    assert imap_mutable_mailboxes([(b'(\\HasNoChildren) "/" {9}', b"Plain"), b""]) == []
    # A marker without its literal names nothing.
    assert imap_mutable_mailboxes([b'(\\HasNoChildren) "/" {5}']) == []
    # A literal on a line that names its mailbox otherwise belongs to something else.
    assert imap_mutable_mailboxes([(b'(\\HasNoChildren) "/" Plain{5}', b"Plain"), b""]) == []
    # So does a literal whose line does not end at the marker in the name position.
    assert imap_mutable_mailboxes([(b'(\\HasNoChildren) "/" {5} ("OLDNAME" ({5}', b"Other"), b"))"]) == []


def test_imap_readers_other_than_rename_and_delete_read_a_list_answer_as_before():
    # Every row here is refused for a rename or delete. Reading, moving, duplicate checks and the
    # trash lookup keep the reading they always had: the name runs to the end of the line, a
    # literal replaces it wherever its marker stands, any quoted delimiter is taken as it is and
    # a backslash in a quoted name is dropped.
    rows = {
        b'(\\HasNoChildren) "" "A"': ("", "A"),
        b'(\\HasNoChildren) "//" "B"': ("//", "B"),
        rb'(\HasNoChildren) "/" "C\d"': ("/", "Cd"),
        b'(\\HasNoChildren) "/" E F': ("/", "E F"),
        b'(\\HasNoChildren) "/" "G" H': ("/", '"G" H'),
        b'(\\HasNoChildren) "/" {5}': ("/", "{5}"),
        (b'(\\HasNoChildren) "/" "J" ("OLDNAME" ({1}', b"K"): ("/", "K"),
    }
    for row, (delimiter, name) in rows.items():
        assert imap_mutable_mailboxes([row]) == []
        assert imap_mailboxes([row]) == [(["\\hasnochildren"], name)]
        assert imap_listing_entries([row]) == [(["\\hasnochildren"], delimiter, name, True)]
    # Extension data is told from the name for a rename or delete only.
    row = b'(\\HasNoChildren) "/" "I" ("CHILDINFO" ("SUBSCRIBED"))'
    assert imap_mutable_mailboxes([row]) == [(["\\hasnochildren"], "I")]
    assert imap_mailboxes([row]) == [(["\\hasnochildren"], '"I" ("CHILDINFO" ("SUBSCRIBED"))')]
    assert imap_listing_entries([row]) == [(["\\hasnochildren"], "/", '"I" ("CHILDINFO" ("SUBSCRIBED"))', True)]
    # A name that is empty or not ASCII is no selectable mailbox, and its line stays well formed.
    for row in (b'(\\HasNoChildren) "/" ""', b'(\\HasNoChildren) "/" "Envoy\xc3\xa9s"'):
        assert imap_mutable_mailboxes([row]) == []
        assert imap_mailboxes([row]) == []
        assert imap_listing_entries([row]) == [(["\\hasnochildren"], "/", None, True)]


@pytest.mark.parametrize("uncertain", [
    # A literal inside extension data: read as the name, it would record the sent mailbox as "Other/Old".
    [(b'(\\HasNoChildren \\Sent) "/" "Mail/Sent" ("OLDNAME" ({9}', b"Other/Old"), b"))"],
    # The same after a literal name: the second literal belongs to the extension data.
    [(b'(\\HasNoChildren \\Sent) "/" {9}', b"Mail/Sent"), (b' ("OLDNAME" ({9}', b"Other/Old"), b"))"],
    # What follows a literal name is extension data or nothing.
    [(b'(\\HasNoChildren \\Sent) "/" {9}', b"Mail/Sent"), b" Items"],
    # No closing quote: the line does not parse at all.
    [b'(\\HasNoChildren \\Sent) "/" "Mail/Sent'],
    # Two flags merged into one atom hide the role.
    [b'(\\Sent\\HasNoChildren) "/" "Mail/Sent"'],
    # A name that is not ASCII cannot be compared with the wire names.
    [b'(\\HasNoChildren \\Sent) "/" "Mail/Envoy\xc3\xa9s"'],
    # An unquoted name with a space: where the name ends is a guess.
    [b'(\\HasNoChildren \\Sent) "/" Mail/Sent Items'],
    # A delimiter is one character: an empty or longer one does not say what lies below "Mail".
    [b'(\\HasNoChildren \\Sent) "" "Mail/Sent"'],
    [b'(\\HasNoChildren \\Sent) "//" "Mail/Sent"'],
    [b'(\\HasNoChildren \\Sent) "\xc3\xa9" "Mail/Sent"'],
    # The invalid delimiter may also stand on another line than the system mailbox.
    [b'(\\HasNoChildren \\Sent) "/" "Mail/Sent"', b'(\\HasNoChildren) "" "Other"'],
    # In a quoted name a backslash stands only before a quote or a backslash. Dropped before "S",
    # it would record the sent mailbox as "MailSent" where the delimiter is the backslash.
    [rb'(\HasNoChildren \Sent) "\\" "Mail\Sent"'],
    # Whether the backslash belongs to the name is a guess here too.
    [rb'(\HasNoChildren \Sent) "/" "Mail\/Sent"'],
    # The invalid escape may also stand on another line than the system mailbox.
    [b'(\\HasNoChildren \\Sent) "/" "Mail/Sent"', rb'(\HasNoChildren) "/" "Oth\er"'],
], ids=["literal-in-extension-data", "literal-in-extension-data-after-literal-name",
        "text-after-literal-name", "unparseable", "merged-flags",
        "non-ascii-name", "text-after-name", "empty-delimiter", "multi-character-delimiter",
        "non-ascii-delimiter", "empty-delimiter-on-another-line", "invalid-escape-in-name",
        "escaped-delimiter-in-name", "invalid-escape-on-another-line"])
def test_imap_listing_that_does_not_establish_safety_offers_nothing(uncertain):
    listing = [b'(\\HasChildren) "/" "Mail"', *uncertain, b'(\\HasNoChildren) "/" "Plain"']
    # The uncertain line may be a system mailbox below any parent, so nothing is safe to change.
    assert imap_mutable_mailboxes(listing) == []
    # Reading and the existence checks still see the mailboxes that parse.
    assert {"Mail", "Plain"} <= {wire for _, wire in imap_mailboxes(listing)}


def test_imap_delimiter_is_one_character_or_nil_for_rename_and_delete_only():
    for valid in (b'"/"', b'"."', b'"\\\\"', b"NIL"):
        listing = [b"(\\HasNoChildren) " + valid + b' "Plain"']
        assert [wire for _, wire in imap_mutable_mailboxes(listing)] == ["Plain"]
    for invalid in (b'""', b'"//"', b'"\\/"', b'"\xe9"'):
        listing = [b"(\\HasNoChildren) " + invalid + b' "Plain"']
        assert imap_mutable_mailboxes(listing) == []
        # Reading, moving and the trash lookup do not judge the hierarchy: the line stays well formed.
        assert [wire for _, wire in imap_mailboxes(listing)] == ["Plain"]
        assert [(name, well_formed) for _, _, name, well_formed in imap_listing_entries(listing)] == [
            ("Plain", True)]


def test_imap_quoted_name_escapes_only_a_quote_or_a_backslash_for_rename_and_delete_only():
    listing = [
        rb'(\HasChildren) "\\" "Mail"',
        rb'(\HasNoChildren \Sent) "\\" "Mail\\Sent"',
        rb'(\HasNoChildren) "\\" "Say \"hi\""',
    ]
    # Valid escapes are read: the sent mailbox lies below "Mail", and the other name keeps its quotes.
    assert [wire for _, wire in imap_mutable_mailboxes(listing)] == ['Say "hi"']
    for invalid in (rb'"Pla\in"', rb'"\Plain"'):
        listing = [rb'(\HasNoChildren) "/" ' + invalid]
        assert imap_mutable_mailboxes(listing) == []
        # Reading, moving and the trash lookup read such a name as before: the line stays well formed.
        assert [wire for _, wire in imap_mailboxes(listing)] == ["Plain"]
        assert [(name, well_formed) for _, _, name, well_formed in imap_listing_entries(listing)] == [
            ("Plain", True)]


@pytest.mark.parametrize("nil", [b"NIL", b"nil", b"Nil"])
def test_imap_nil_delimiter_stays_valid_for_a_flat_namespace(nil):
    listing = [
        b"(\\HasNoChildren) " + nil + b' "Flat"',
        b"(\\HasNoChildren \\Sent) " + nil + b' "Sent"',
        b'(\\HasChildren) "/" "Mail"',
        b'(\\HasNoChildren \\Trash) "/" "Mail/Trash"',
        b'(\\HasNoChildren) "/" "Plain"',
    ]
    # NIL is a valid answer in any case, so the listing still establishes which mailboxes are safe to change.
    assert [wire for _, wire in imap_mutable_mailboxes(listing)] == ["Flat", "Plain"]
    # The duplicate check and the checks after a rename or delete list these mailboxes too.
    assert [wire for _, wire in imap_mailboxes(listing)] == ["Flat", "Sent", "Mail", "Mail/Trash", "Plain"]


@pytest.mark.parametrize("system_row_first", [True, False])
def test_imap_mailbox_any_row_marks_as_a_system_mailbox_is_never_mutable(system_row_first):
    # A server may list one mailbox in several rows. The role on any of them counts for the mailbox.
    rows = [b'(\\HasNoChildren \\Archive) "/" "Ablage"', b'(\\HasNoChildren) "/" "Ablage"']
    listing = [
        *(rows if system_row_first else reversed(rows)),
        b'(\\HasChildren) "/" "Mail"',
        b'(\\HasNoChildren) "/" "Mail/Post"',
        b'(\\HasNoChildren \\Sent) "/" "Mail/Post"',
        b'(\\HasNoChildren) "/" "Plain"',
    ]
    assert [wire for _, wire in imap_mutable_mailboxes(listing)] == ["Plain"]


def flat_rows(boxes):
    return [f'() NIL "{name}"'.encode() for name in sorted(boxes)]


def lowercase_flat_rows(boxes):
    # NIL is valid in any case. The checks after the command read these rows too.
    return [f'() nil "{name}"'.encode() for name in sorted(boxes)]


def literal_rows_with_extension_data(boxes):
    # Every name as a literal with extension data after it, in the shape imaplib hands over.
    rows = []
    for name in sorted(boxes):
        rows += [(f'(\\HasNoChildren) "/" {{{len(name)}}}'.encode(), name.encode()), b' ("CHILDINFO" ("SUBSCRIBED"))']
    return rows


@pytest.mark.parametrize("rows", [flat_rows, lowercase_flat_rows, literal_rows_with_extension_data])
async def test_imap_rename_and_delete_against_a_valid_unusual_listing_still_reach_the_provider(
        store, fake_store, monkeypatch, rows):
    server = FilingImapServer()
    server.boxes.update({"Alt", "Weg"})
    server.list = server._untagged_response = lambda *args: ("OK", rows(server.boxes))
    mock_imap(monkeypatch, server)
    row, _ = await setup(fake_store, "imap", "imap_password")
    for name, kind, extra in (("Alt", "rename", {"new_name": "Neu"}), ("Weg", "delete", {"deletes_mail": True})):
        card = await proposals.create_proposal("chat", proposals.Proposal(
            kind=f"provider_destination_{kind}", reason="", items=[],
            provider_destination=provider_destinations.ProviderDestination(
                account_id=row.id, name=name, kind="folder", id=name, action=kind, **extra)))
        confirmed = await proposals.confirm(card.id, selected_ids=[])
        assert proposals.proposal_view(confirmed).result.done == 1
    assert server.renamed == [("Alt", "Neu")] and server.deleted == ["Weg"]


@pytest.mark.parametrize("system_row_first", [True, False])
async def test_imap_confirm_of_a_mailbox_any_row_marks_as_a_system_mailbox_sends_nothing(
        store, fake_store, monkeypatch, system_row_first):
    server = FilingImapServer()
    server.boxes.add("Ablage")

    def listed_twice(*args):
        rows = [f'() "/" "{name}"'.encode() for name in sorted(server.boxes)]
        role = b'(\\HasNoChildren \\Archive) "/" "Ablage"'
        return "OK", [role, *rows] if system_row_first else [*rows, role]

    server.list = server._untagged_response = listed_twice
    mock_imap(monkeypatch, server)
    row, _ = await setup(fake_store, "imap", "imap_password")
    for kind, extra in (("rename", {"new_name": "Neu"}), ("delete", {"deletes_mail": True})):
        card = await proposals.create_proposal("chat", proposals.Proposal(
            kind=f"provider_destination_{kind}", reason="", items=[],
            provider_destination=provider_destinations.ProviderDestination(
                account_id=row.id, name="Ablage", kind="folder", id="Ablage", action=kind, **extra)))
        confirmed = await proposals.confirm(card.id, selected_ids=[])
        assert confirmed.proposal_status == "failed"
        assert proposals.proposal_view(confirmed).result.failed[0].code == "destination_gone"
    # The last check before the command reads the listing the same way.
    backend = action_backends.ImapBackend(row)
    with pytest.raises(LookupError):
        await backend.rename_mailbox("Ablage", "Neu")
    with pytest.raises(LookupError):
        await backend.delete_mailbox("Ablage", deletes_mail=True)
    assert not server.renamed and not server.deleted and "Ablage" in server.boxes


async def test_imap_confirm_of_a_parent_of_a_system_mailbox_sends_nothing(store, fake_store, monkeypatch):
    server = FilingImapServer()
    server.boxes.update({"Zebra", "Mail", "Mail.Sent"})
    server.flags["Mail.Sent"] = r"\HasNoChildren \Sent"

    def mixed_list(*args):
        rows = []
        # The "/" namespace comes first, so its delimiter is the first one in the answer.
        for name in sorted(server.boxes, key=lambda box: (box.startswith("Mail"), box)):
            delimiter = "." if name.startswith("Mail") else "/"
            rows.append(f'({server.flags.get(name, "")}) "{delimiter}" "{name}"'.encode())
        return "OK", rows

    server.list = mixed_list
    server._untagged_response = lambda *args: mixed_list()
    mock_imap(monkeypatch, server)
    row, _ = await setup(fake_store, "imap", "imap_password")
    for kind, extra in (("rename", {"new_name": "Neu"}), ("delete", {"deletes_mail": True})):
        card = await proposals.create_proposal("chat", proposals.Proposal(
            kind=f"provider_destination_{kind}", reason="", items=[],
            provider_destination=provider_destinations.ProviderDestination(
                account_id=row.id, name="Mail", kind="folder", id="Mail", action=kind, **extra)))
        confirmed = await proposals.confirm(card.id, selected_ids=[])
        assert confirmed.proposal_status == "failed"
        assert proposals.proposal_view(confirmed).result.failed[0].code == "destination_gone"
    assert not server.renamed and not server.deleted
    assert "Mail" in server.boxes and "Mail.Sent" in server.boxes


async def test_imap_confirm_uses_the_role_aware_listing_when_plain_list_omits_roles(store, fake_store, monkeypatch):
    server = FilingImapServer()
    server.capabilities = (b"IMAP4rev1", b"UIDPLUS", b"SPECIAL-USE")
    server.boxes.update({"Mail", "Mail/Sent"})
    server.role_flags["Mail/Sent"] = r"\Sent"  # only the role-aware LIST reports it
    mock_imap(monkeypatch, server)
    row, _ = await setup(fake_store, "imap", "imap_password")
    for kind, extra in (("rename", {"new_name": "Neu"}), ("delete", {"deletes_mail": True})):
        card = await proposals.create_proposal("chat", proposals.Proposal(
            kind=f"provider_destination_{kind}", reason="", items=[],
            provider_destination=provider_destinations.ProviderDestination(
                account_id=row.id, name="Mail", kind="folder", id="Mail", action=kind, **extra)))
        confirmed = await proposals.confirm(card.id, selected_ids=[])
        assert confirmed.proposal_status == "failed"
    assert not server.renamed and not server.deleted
    assert {"Mail", "Mail/Sent"} <= server.boxes


async def test_imap_final_rename_and_delete_checks_use_the_role_aware_listing(store, fake_store, monkeypatch):
    server = FilingImapServer()
    server.capabilities = (b"IMAP4rev1", b"UIDPLUS", b"SPECIAL-USE")
    server.boxes.update({"Mail", "Mail/Sent"})
    server.role_flags["Mail/Sent"] = r"\Sent"  # only the role-aware LIST reports it
    mock_imap(monkeypatch, server)
    row, _ = await setup(fake_store, "imap", "imap_password")
    backend = action_backends.ImapBackend(row)
    with pytest.raises(LookupError):
        await backend.rename_mailbox("Mail", "Neu")
    with pytest.raises(LookupError):
        await backend.delete_mailbox("Mail", deletes_mail=True)
    assert not server.renamed and not server.deleted


# What a server sends after "* LIST " for the mailbox "Mail" with the sent mailbox below it. A real
# imaplib connection reads these lines, so the listing has the shape imaplib really hands over.
UNSAFE_LIST_LINES = {
    # The literal is extension data, not the name: read as the name it would record the sent
    # mailbox as "Other/Old" and leave "Mail" changeable.
    "literal-in-extension-data": [
        r'(\HasChildren) "/" "Mail"',
        '(\\HasNoChildren \\Sent) "/" "Mail/Sent" ("OLDNAME" ({9}\r\nOther/Old))',
    ],
    # The same after a literal name: only the first literal is the name.
    "literal-in-extension-data-after-literal-name": [
        r'(\HasChildren) "/" "Mail"',
        '(\\HasNoChildren \\Sent) "/" {9}\r\nMail/Sent ("OLDNAME" ({9}\r\nOther/Old))',
    ],
    # A line that does not parse may be any mailbox, also a system mailbox below "Mail".
    "unparseable": [r'(\HasChildren) "/" "Mail"', r'(\HasNoChildren \Sent) "/" "Mail/Sent'],
    # A delimiter is one character. An empty one names no hierarchy at all, and "//" read
    # literally does not put "Mail/Sent" below "Mail": either way "Mail" would stay changeable.
    "empty-delimiter": [r'(\HasChildren) "/" "Mail"', r'(\HasNoChildren \Sent) "" "Mail/Sent"'],
    "multi-character-delimiter": [r'(\HasChildren) "/" "Mail"', r'(\HasNoChildren \Sent) "//" "Mail/Sent"'],
    # The delimiter is the backslash, and the sent mailbox carries it unescaped. Only a quote or a
    # backslash is written with a backslash: dropped before "S", it would record the sent mailbox
    # as "MailSent", outside "Mail", and leave "Mail" changeable.
    "invalid-escape-in-name": [r'(\HasChildren) "\\" "Mail"', r'(\HasNoChildren \Sent) "\\" "Mail\Sent"'],
}
unsafe_list_lines = pytest.mark.parametrize("lines", list(UNSAFE_LIST_LINES.values()), ids=list(UNSAFE_LIST_LINES))


def provider_changes(server):
    return [rest for rest in server.rests() if rest.upper().startswith(("RENAME", "DELETE"))]


@unsafe_list_lines
@pytest.mark.parametrize("kind,extra", [("rename", {"new_name": "Neu"}), ("delete", {"deletes_mail": True})])
async def test_imap_confirm_against_a_listing_that_establishes_nothing_sends_no_change(
        store, fake_store, fake_imap, lines, kind, extra):
    # Confirmation opens one connection per step; enough are served to let a change through.
    server = fake_imap(list_lines=lines, connections=4)
    row, _ = await setup(fake_store, "imap", "imap_password")
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind=f"provider_destination_{kind}", reason="", items=[],
        provider_destination=provider_destinations.ProviderDestination(
            account_id=row.id, name="Mail", kind="folder", id="Mail", action=kind, **extra)))
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    assert confirmed.proposal_status == "failed"
    assert proposals.proposal_view(confirmed).result.failed[0].code == "destination_gone"
    assert 'LIST "" "*"' in server.rests()
    assert provider_changes(server) == []


@unsafe_list_lines
async def test_imap_final_rename_and_delete_checks_refuse_a_listing_that_establishes_nothing(
        fake_store, fake_imap, lines):
    row, _ = await setup(fake_store, "imap", "imap_password")
    backend = action_backends.ImapBackend(row)
    server = fake_imap(list_lines=lines)
    with pytest.raises(LookupError):
        await backend.rename_mailbox("Mail", "Neu")
    assert 'LIST "" "*"' in server.rests() and provider_changes(server) == []
    server = fake_imap(list_lines=lines)
    with pytest.raises(LookupError):
        await backend.delete_mailbox("Mail", deletes_mail=True)
    assert 'LIST "" "*"' in server.rests() and provider_changes(server) == []


async def test_imap_literal_names_from_a_real_connection_are_read_and_protect_their_parent(fake_store, fake_imap):
    fake_imap(list_lines=[
        '(\\HasNoChildren) "/" {5}\r\nPlain',
        r'(\HasChildren) "/" "Mail"',
        '(\\HasNoChildren \\Sent) "/" {9}\r\nMail/Sent',
    ])
    row, _ = await setup(fake_store, "imap", "imap_password")
    folders = await action_backends.ImapBackend(row).list_folders(mutable_only=True)
    assert [folder.name for folder in folders] == ["Plain"]


# Valid answers a server rarely sends: extension data after a literal name, NIL in lower case, and
# one mailbox in two rows, of which one carries the role.
VALID_UNUSUAL_LIST_LINES = [
    '(\\HasNoChildren) "/" {5}\r\nPlain ("CHILDINFO" ("SUBSCRIBED"))',
    r'(\HasChildren) "/" "Mail"',
    '(\\HasNoChildren \\Sent) "/" {9}\r\nMail/Sent ("CHILDINFO" ("SUBSCRIBED"))',
    r'(\HasNoChildren) nil "Flat"',
    r'(\HasNoChildren) "/" "Ablage"',
    r'(\HasNoChildren \Archive) "/" "Ablage"',
]


async def test_imap_valid_unusual_answers_from_a_real_connection_keep_other_mailboxes_changeable(fake_store, fake_imap):
    fake_imap(list_lines=VALID_UNUSUAL_LIST_LINES)
    row, _ = await setup(fake_store, "imap", "imap_password")
    folders = await action_backends.ImapBackend(row).list_folders(mutable_only=True)
    assert [folder.name for folder in folders] == ["Plain", "Flat"]


@pytest.mark.parametrize("name,kind,extra,sent", [
    ("Plain", "rename", {"new_name": "Neu"}, ['RENAME "Plain" "Neu"']),
    ("Plain", "delete", {"deletes_mail": True}, ['DELETE "Plain"']),
    # The parent of the sent mailbox and the mailbox one row marks as the archive stay protected.
    ("Mail", "rename", {"new_name": "Neu"}, []),
    ("Mail", "delete", {"deletes_mail": True}, []),
    ("Ablage", "rename", {"new_name": "Neu"}, []),
    ("Ablage", "delete", {"deletes_mail": True}, []),
])
async def test_imap_confirm_against_valid_unusual_answers_from_a_real_connection(
        store, fake_store, fake_imap, name, kind, extra, sent):
    server = fake_imap(list_lines=VALID_UNUSUAL_LIST_LINES, connections=4)
    row, _ = await setup(fake_store, "imap", "imap_password")
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind=f"provider_destination_{kind}", reason="", items=[],
        provider_destination=provider_destinations.ProviderDestination(
            account_id=row.id, name=name, kind="folder", id=name, action=kind, **extra)))
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    # The scripted server answers the same listing after the command, so a change that was sent is
    # not confirmed there; what counts here is which command reached the server.
    assert provider_changes(server) == sent
    if not sent:
        assert proposals.proposal_view(confirmed).result.failed[0].code == "destination_gone"


INBOX = {"id": "inbox", "displayName": "Inbox", "childFolderCount": 0, "isHidden": False}
OTHER = {"id": "other", "displayName": "Other", "childFolderCount": 0, "isHidden": False}
SENT = {"id": "sent", "displayName": "Sent", "childFolderCount": 0, "isHidden": True}

# Top holds the hidden well-known sent folder and, next to it, a hidden ordinary folder.
HIDDEN_TREE = {
    "/me/mailFolders": [
        {"id": "top", "displayName": "Top", "childFolderCount": 2, "isHidden": False},
        OTHER,
        {"id": "cache", "displayName": "Cache", "childFolderCount": 1, "isHidden": True},
        # No isHidden in the answer: that does not establish a folder the user sees.
        {"id": "unstated", "displayName": "Unstated", "childFolderCount": 0},
        INBOX,
    ],
    "/me/mailFolders/top/childFolders": [
        SENT,
        {"id": "intern", "displayName": "Intern", "childFolderCount": 0, "isHidden": True},
    ],
    # Not hidden itself, but reached only through a hidden folder.
    "/me/mailFolders/cache/childFolders": [
        {"id": "below", "displayName": "Below", "childFolderCount": 0, "isHidden": False},
    ],
}


def serve_graph(monkeypatch, tree, lookups):
    """A fake Graph: a folder tree by listing path and single folders by well-known name or id.

    It lists hidden folders only when asked for them, answers only the selected properties and
    accepts every change, so a test sees each one that gets through.
    """
    calls = GraphFake()

    def selected(request, item):
        select = request.url.params["$select"].split(",")
        return {key: value for key, value in item.items() if key in select}

    def handle(request):
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, request.url.path, body))
        path = "/me/" + request.url.path.split("/me/")[-1]
        if request.method == "PATCH":
            return httpx.Response(200, json={"id": path.rsplit("/", 1)[-1]} | body)
        if request.method != "GET":
            return httpx.Response(204)
        if path == "/me/mailFolders" or path.endswith("/childFolders"):
            with_hidden = request.url.params.get("includeHiddenFolders") == "true"
            return httpx.Response(200, json={"value": [
                selected(request, item) for item in tree.get(path, []) if with_hidden or not item.get("isHidden")]})
        folder = lookups.get(path.rsplit("/", 1)[-1])
        return httpx.Response(200, json=selected(request, folder)) if folder else httpx.Response(404)

    client = httpx.AsyncClient
    monkeypatch.setattr(action_backends.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(action_backends, "_headers", AsyncMock(return_value={}))
    return calls


@pytest.fixture
def graph_hidden_http(monkeypatch):
    return serve_graph(monkeypatch, HIDDEN_TREE, {
        "inbox": {"id": "inbox", "parentFolderId": "root"}, "msgfolderroot": {"id": "root", "parentFolderId": "above"},
        "sentitems": {"id": "sent", "parentFolderId": "top"}})


async def test_graph_hidden_folders_protect_their_ancestors_and_are_never_offered(graph_hidden_http):
    # Top contains the hidden sent folder. Intern, Cache and Cache/Below are hidden ordinary
    # folders: they are listed to find such ancestors, never to be renamed or deleted.
    assert [folder.name for folder in await graph_folders({}, mutable_only=True)] == ["Other"]
    # Reading and moving never ask for hidden folders.
    assert [folder.name for folder in await graph_folders({})] == ["Top", "Other", "Unstated", "Inbox"]


@pytest.mark.parametrize("target,name", [
    ("intern", "Top/Intern"), ("cache", "Cache"), ("below", "Cache/Below"), ("unstated", "Unstated"), ("top", "Top")])
@pytest.mark.parametrize("kind,extra", [("rename", {"new_name": "Neu"}), ("delete", {"deletes_mail": True})])
async def test_graph_confirm_of_a_hidden_folder_or_the_parent_of_a_hidden_system_folder_sends_nothing(
        store, fake_store, graph_hidden_http, target, name, kind, extra):
    row, _ = await setup(fake_store, "microsoft", "oauth2")
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind=f"provider_destination_{kind}", reason="", items=[],
        provider_destination=provider_destinations.ProviderDestination(
            account_id=row.id, name=name, kind="folder", id=target, action=kind, **extra)))
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    assert confirmed.proposal_status == "failed"
    assert proposals.proposal_view(confirmed).result.failed[0].code == "destination_gone"
    assert graph_hidden_http and all(call[0] == "GET" for call in graph_hidden_http)


async def test_graph_confirm_of_a_visible_folder_next_to_hidden_ones_still_reaches_the_provider(
        store, fake_store, graph_hidden_http):
    row, _ = await setup(fake_store, "microsoft", "oauth2")
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind="provider_destination_delete", reason="", items=[],
        provider_destination=provider_destinations.ProviderDestination(
            account_id=row.id, name="Other", kind="folder", id="other", action="delete", deletes_mail=True)))
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.done == 1
    changes = [call for call in graph_hidden_http if call[0] != "GET"]
    assert len(changes) == 1 and changes[0][0] == "DELETE" and changes[0][1].endswith("/me/mailFolders/other")


def top(**stated):
    return {"id": "top", "displayName": "Top", "isHidden": False} | stated


def unplaced(top_folder, below_top=(), **lookups):
    """A mailbox whose walk does not place the well-known sent folder, which lies below Top."""
    tree = {"/me/mailFolders": [top_folder, OTHER, INBOX], "/me/mailFolders/top/childFolders": list(below_top)}
    return tree, {"inbox": {"id": "inbox", "parentFolderId": "root"}, "msgfolderroot": {"id": "root", "parentFolderId": "above"},
                  "sentitems": {"id": "sent", "parentFolderId": "top"}} | lookups


# Each mailbox leaves open where the sent folder lies, so its parent Top is not established as safe.
UNPLACED = {
    # No count is not a count of zero: the hidden sent folder below Top would never be listed.
    "missing-count": unplaced(top(), [SENT]),
    "null-count": unplaced(top(childFolderCount=None), [SENT]),
    "text-count": unplaced(top(childFolderCount="1"), [SENT]),
    "negative-count": unplaced(top(childFolderCount=-1), [SENT]),
    "boolean-count": unplaced(top(childFolderCount=True), [SENT]),
    # The page below Top leaves out the sent folder, which Graph places below Top.
    "incomplete-page": unplaced(top(childFolderCount=2), [
        {"id": "intern", "displayName": "Intern", "childFolderCount": 0, "isHidden": False}]),
    # The sent folder is nowhere in the walk and Graph does not say what lies above it.
    "parent-not-stated": unplaced(top(childFolderCount=0), sentitems={"id": "sent"}),
    "parent-not-found": unplaced(top(childFolderCount=0), sentitems={"id": "sent", "parentFolderId": "ghost"}),
    "parent-without-an-end": unplaced(top(childFolderCount=0), sentitems={"id": "sent", "parentFolderId": "loop"},
                                      loop={"id": "loop", "parentFolderId": "loop"}),
    # Its parent chain leads into the walked tree, through a folder the walk did not list either.
    "parent-not-listed": unplaced(top(childFolderCount=0), sentitems={"id": "sent", "parentFolderId": "mid"},
                                  mid={"id": "mid", "parentFolderId": "top"}),
    "below-the-root-but-not-listed": unplaced(top(childFolderCount=0), sentitems={"id": "sent", "parentFolderId": "root"}),
    # Without the parent of msgfolderroot no chain can be shown to end outside the walked tree.
    "root-parent-not-stated": unplaced(top(childFolderCount=0), msgfolderroot={"id": "root"},
                                       sentitems={"id": "sent", "parentFolderId": "above"}),
}
unplaced_mailboxes = pytest.mark.parametrize("mailbox", list(UNPLACED.values()), ids=list(UNPLACED))


@unplaced_mailboxes
async def test_graph_walk_that_does_not_place_every_system_folder_offers_nothing(monkeypatch, mailbox):
    calls = serve_graph(monkeypatch, *mailbox)
    assert await graph_folders({}, mutable_only=True) == []
    # A chain without an end is read a bounded number of times.
    assert sum(call[1].endswith("/mailFolders/loop") for call in calls) <= provider_folders._GRAPH_PARENT_CHAIN_LIMIT
    # Reading and moving are unchanged: they still list the folders.
    assert {"Top", "Other", "Inbox"} <= {folder.name for folder in await graph_folders({})}


@unplaced_mailboxes
@pytest.mark.parametrize("target,name", [("top", "Top"), ("other", "Other")])
@pytest.mark.parametrize("kind,extra", [("rename", {"new_name": "Neu"}), ("delete", {"deletes_mail": True})])
async def test_graph_confirm_against_a_walk_that_does_not_place_every_system_folder_sends_no_change(
        store, fake_store, monkeypatch, mailbox, target, name, kind, extra):
    calls = serve_graph(monkeypatch, *mailbox)
    row, _ = await setup(fake_store, "microsoft", "oauth2")
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind=f"provider_destination_{kind}", reason="", items=[],
        provider_destination=provider_destinations.ProviderDestination(
            account_id=row.id, name=name, kind="folder", id=target, action=kind, **extra)))
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    assert confirmed.proposal_status == "failed"
    assert proposals.proposal_view(confirmed).result.failed[0].code == "destination_gone"
    assert calls and not [call for call in calls if call[0] in ("PATCH", "DELETE")]
    assert all(call[0] == "GET" for call in calls)


# Search folders and recoverable items resolve by their well-known names but lie next to
# msgfolderroot, so no walk lists them. Their parent chains end at its parent.
OUTSIDE_THE_WALK = {
    "inbox": {"id": "inbox", "parentFolderId": "root"},
    "sentitems": {"id": "sent", "parentFolderId": "top"},
    "msgfolderroot": {"id": "root", "parentFolderId": "above"},
    "searchfolders": {"id": "finder", "parentFolderId": "above"},
    "recoverableitemsdeletions": {"id": "deletions", "parentFolderId": "recoverable"},
    "recoverable": {"id": "recoverable", "parentFolderId": "above"},
}
PLACED_TREE = {"/me/mailFolders": [top(childFolderCount=1), OTHER, INBOX], "/me/mailFolders/top/childFolders": [SENT]}


async def test_graph_system_folders_outside_the_walked_tree_leave_other_folders_changeable(monkeypatch):
    calls = serve_graph(monkeypatch, PLACED_TREE, OUTSIDE_THE_WALK)
    # Top still contains the hidden sent folder; only Other is safe to change.
    assert [folder.name for folder in await graph_folders({}, mutable_only=True)] == ["Other"]
    # Only the folder above the recoverable items is read on top of the walk.
    assert sum(call[1].endswith("/mailFolders/recoverable") for call in calls) == 1
    assert not any(call[1].endswith(("/mailFolders/above", "/mailFolders/root")) for call in calls)


@pytest.mark.parametrize("kind,extra,method", [
    ("rename", {"new_name": "Neu"}, "PATCH"), ("delete", {"deletes_mail": True}, "DELETE")])
async def test_graph_confirm_next_to_system_folders_outside_the_walked_tree_still_reaches_the_provider(
        store, fake_store, monkeypatch, kind, extra, method):
    calls = serve_graph(monkeypatch, PLACED_TREE, OUTSIDE_THE_WALK)
    row, _ = await setup(fake_store, "microsoft", "oauth2")
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind=f"provider_destination_{kind}", reason="", items=[],
        provider_destination=provider_destinations.ProviderDestination(
            account_id=row.id, name="Other", kind="folder", id="other", action=kind, **extra)))
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.done == 1
    changes = [call for call in calls if call[0] != "GET"]
    assert len(changes) == 1 and changes[0][0] == method and changes[0][1].endswith("/me/mailFolders/other")


VISIBLE_SENT = SENT | {"isHidden": False}


def walked(below_top=(VISIBLE_SENT,), at_top=(), **lookups):
    """A mailbox whose walk lists the well-known sent folder, with what the well-known names answer."""
    tree = {"/me/mailFolders": [top(childFolderCount=len(below_top)), OTHER, INBOX, *at_top],
            "/me/mailFolders/top/childFolders": list(below_top)}
    return tree, {"inbox": {"id": "inbox", "parentFolderId": "root"},
                  "msgfolderroot": {"id": "root", "parentFolderId": "above"}} | lookups


# The walk lists the sent folder in one place, and the answer for its well-known name states
# another parent or none. Either may be the folder a delete would take the sent folder with.
DISAGREEING = {
    # Listed below Top, stated below Other: the walk alone would leave Other changeable.
    "another-folder": walked(sentitems={"id": "sent", "parentFolderId": "other"}),
    "listed-at-the-top-level": walked(below_top=[], at_top=[VISIBLE_SENT],
                                      sentitems={"id": "sent", "parentFolderId": "other"}),
    "stated-at-the-top-level": walked(sentitems={"id": "sent", "parentFolderId": "root"}),
    "unknown-folder": walked(sentitems={"id": "sent", "parentFolderId": "ghost"}),
    # No stated parent is not an agreement.
    "no-parent-stated": walked(sentitems={"id": "sent"}),
    "null-parent": walked(sentitems={"id": "sent", "parentFolderId": None}),
    # Two well-known names resolve to the sent folder. The later answer agrees with the walk, the earlier one does not.
    "two-names-two-parents": walked(drafts={"id": "sent", "parentFolderId": "other"},
                                    sentitems={"id": "sent", "parentFolderId": "top"}),
    # A top-level folder lies below msgfolderroot. Without its id no answer can be compared with the walk.
    "root-not-resolved": walked(msgfolderroot=None, sentitems={"id": "sent", "parentFolderId": "top"}),
    # The walk lists msgfolderroot below Top, so "below msgfolderroot" no longer means the top level.
    "root-listed-by-the-walk": walked(
        below_top=[VISIBLE_SENT, {"id": "root", "displayName": "Root", "childFolderCount": 0, "isHidden": False}],
        msgfolderroot={"id": "root", "parentFolderId": "top"}, sentitems={"id": "sent", "parentFolderId": "top"}),
}
disagreeing_mailboxes = pytest.mark.parametrize("mailbox", list(DISAGREEING.values()), ids=list(DISAGREEING))


@disagreeing_mailboxes
async def test_graph_walk_and_well_known_answer_that_disagree_about_a_parent_offer_nothing(monkeypatch, mailbox):
    serve_graph(monkeypatch, *mailbox)
    assert await graph_folders({}, mutable_only=True) == []
    # Reading and moving are unchanged: they still list the folders.
    assert {"Top", "Other", "Inbox"} <= {folder.name for folder in await graph_folders({})}


@disagreeing_mailboxes
@pytest.mark.parametrize("target,name", [("top", "Top"), ("other", "Other")])
@pytest.mark.parametrize("kind,extra", [("rename", {"new_name": "Neu"}), ("delete", {"deletes_mail": True})])
async def test_graph_confirm_when_walk_and_well_known_answer_disagree_about_a_parent_sends_no_change(
        store, fake_store, monkeypatch, mailbox, target, name, kind, extra):
    calls = serve_graph(monkeypatch, *mailbox)
    row, _ = await setup(fake_store, "microsoft", "oauth2")
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind=f"provider_destination_{kind}", reason="", items=[],
        provider_destination=provider_destinations.ProviderDestination(
            account_id=row.id, name=name, kind="folder", id=target, action=kind, **extra)))
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    assert confirmed.proposal_status == "failed"
    assert proposals.proposal_view(confirmed).result.failed[0].code == "destination_gone"
    assert calls and not [call for call in calls if call[0] in ("PATCH", "DELETE")]
    assert all(call[0] == "GET" for call in calls)


# The same mailboxes with answers that agree with the walk: only the parent of the sent folder is protected.
AGREEING = {
    "one-name": walked(sentitems={"id": "sent", "parentFolderId": "top"}),
    "two-names-one-parent": walked(drafts={"id": "sent", "parentFolderId": "top"},
                                   sentitems={"id": "sent", "parentFolderId": "top"}),
    "listed-at-the-top-level": walked(below_top=[], at_top=[VISIBLE_SENT],
                                      sentitems={"id": "sent", "parentFolderId": "root"}),
}


@pytest.mark.parametrize("mailbox", list(AGREEING.values()), ids=list(AGREEING))
@pytest.mark.parametrize("kind,extra,method", [
    ("rename", {"new_name": "Neu"}, "PATCH"), ("delete", {"deletes_mail": True}, "DELETE")])
async def test_graph_confirm_when_walk_and_well_known_answer_agree_still_reaches_the_provider(
        store, fake_store, monkeypatch, mailbox, kind, extra, method):
    calls = serve_graph(monkeypatch, *mailbox)
    row, _ = await setup(fake_store, "microsoft", "oauth2")
    assert "Other" in {folder.name for folder in await graph_folders({}, mutable_only=True)}
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind=f"provider_destination_{kind}", reason="", items=[],
        provider_destination=provider_destinations.ProviderDestination(
            account_id=row.id, name="Other", kind="folder", id="other", action=kind, **extra)))
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    assert proposals.proposal_view(confirmed).result.done == 1
    changes = [call for call in calls if call[0] != "GET"]
    assert len(changes) == 1 and changes[0][0] == method and changes[0][1].endswith("/me/mailFolders/other")


@pytest.fixture
def graph_nested_http(monkeypatch):
    calls = GraphFake()
    tree = {
        "": [{"id": "top", "displayName": "Top", "childFolderCount": 1, "totalItemCount": 5, "isHidden": False}, INBOX],
        "top": [{"id": "sent", "displayName": "Sent", "childFolderCount": 0, "totalItemCount": 0, "isHidden": False}],
    }
    # Each well-known name answers the folder and the parent the walk lists it under.
    aliases = {"inbox": {"id": "inbox", "parentFolderId": "root"}, "sentitems": {"id": "sent", "parentFolderId": "top"},
               "msgfolderroot": {"id": "root", "parentFolderId": "above"}}

    def handle(request):
        calls.append((request.method, request.url.path, None))
        path = "/me/" + request.url.path.split("/me/")[-1]
        if request.method == "GET" and path == "/me/mailFolders":
            return httpx.Response(200, json={"value": tree[""]})
        if request.method == "GET" and path.endswith("/childFolders"):
            return httpx.Response(200, json={"value": tree.get(path.split("/")[-2], [])})
        if request.method == "GET" and path.startswith("/me/mailFolders/"):
            key = path.rsplit("/", 1)[-1]
            if "totalItemCount" in request.url.params.get("$select", ""):
                return httpx.Response(200, json={"totalItemCount": 5, "childFolderCount": 1})
            return httpx.Response(200, json=aliases[key]) if key in aliases else httpx.Response(404)
        return httpx.Response(204)

    client = httpx.AsyncClient
    monkeypatch.setattr(action_backends.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(action_backends, "_headers", AsyncMock(return_value={}))
    return calls


@pytest.mark.parametrize("kind,extra", [("rename", {"new_name": "Neu"}), ("delete", {"deletes_mail": True})])
async def test_graph_confirm_of_an_ancestor_of_a_well_known_folder_sends_nothing(
        store, fake_store, graph_nested_http, kind, extra):
    row, _ = await setup(fake_store, "microsoft", "oauth2")
    card = await proposals.create_proposal("chat", proposals.Proposal(
        kind=f"provider_destination_{kind}", reason="", items=[],
        provider_destination=provider_destinations.ProviderDestination(
            account_id=row.id, name="Top", kind="folder", id="top", action=kind, **extra)))
    confirmed = await proposals.confirm(card.id, selected_ids=[])
    assert confirmed.proposal_status == "failed"
    assert proposals.proposal_view(confirmed).result.failed[0].code == "destination_gone"
    assert all(call[0] == "GET" for call in graph_nested_http)


async def test_graph_ancestor_of_a_well_known_folder_is_not_mutable(monkeypatch):
    tree = {
        "/me/mailFolders": [{"id": "top", "displayName": "Top", "childFolderCount": 1, "isHidden": False}, OTHER, INBOX],
        "/me/mailFolders/top/childFolders": [
            {"id": "mid", "displayName": "Mid", "childFolderCount": 1, "isHidden": False}],
        "/me/mailFolders/mid/childFolders": [
            {"id": "sent", "displayName": "Sent", "childFolderCount": 0, "isHidden": False}],
    }
    aliases = {"inbox": {"id": "inbox", "parentFolderId": "root"}, "sentitems": {"id": "sent", "parentFolderId": "mid"},
               "msgfolderroot": {"id": "root", "parentFolderId": "above"}}

    def handle(request):
        path = request.url.path.split("/v1.0", 1)[-1]
        if path in tree:
            return httpx.Response(200, json={"value": tree[path]})
        alias = path.rsplit("/", 1)[-1]
        if alias in aliases:
            return httpx.Response(200, json=aliases[alias])
        return httpx.Response(404)

    client = httpx.AsyncClient
    monkeypatch.setattr(provider_folders.httpx, "AsyncClient",
                        lambda **kw: client(transport=httpx.MockTransport(handle), **kw))
    monkeypatch.setattr(provider_folders.providers, "GRAPH_API", "https://graph.example/v1.0")
    names = [folder.name for folder in await graph_folders({}, mutable_only=True)]
    assert names == ["Other"]
    assert len(await graph_folders({})) == 5
