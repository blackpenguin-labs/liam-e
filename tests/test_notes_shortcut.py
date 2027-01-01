"""Check the unsigned Shortcut artifact without needing macOS or iOS."""

import plistlib
import re
import subprocess
import sys
from pathlib import Path

import pytest

GENERATOR = Path(__file__).resolve().parents[1] / "tools" / "generate_notes_shortcut.py"


def generate(path):
    subprocess.run([sys.executable, GENERATOR, path], check=True)
    return path.read_bytes()


@pytest.fixture
def shortcut(tmp_path):
    content = generate(tmp_path / "liam-e Notes.shortcut")
    return content, plistlib.loads(content)


def kind(step):
    return step["WFWorkflowActionIdentifier"].removeprefix("is.workflow.actions.")


def params(step):
    return step["WFWorkflowActionParameters"]


def branches(actions, start):
    group = params(actions[start])["GroupingIdentifier"]
    _, otherwise, end = [
        index for index, step in enumerate(actions)
        if params(step).get("GroupingIdentifier") == group
    ]
    assert [params(actions[i])["WFControlFlowMode"] for i in (start, otherwise, end)] == [0, 1, 2]
    return actions[start + 1:otherwise], actions[otherwise + 1:end]


def assert_output(variable, producer, *, options=None):
    assert variable["WFSerializationType"] == "WFTextTokenAttachment"
    value = variable["Value"]
    assert value["Type"] == "ActionOutput"
    assert value["OutputUUID"] == params(producer)["UUID"]
    assert value.get("Aggrandizements") == options


def test_generated_shortcut_is_reproducible_and_has_no_private_configuration(shortcut, tmp_path):
    content, definition = shortcut
    assert content == generate(tmp_path / "second.shortcut")
    assert definition["WFWorkflowName"] == "liam-e Notes"
    assert definition["WFWorkflowInputContentItemClasses"] == ["WFStringContentItem"]
    # Skip the XML declaration and Apple's standard plist DTD URL.
    payload = plistlib.dumps(definition, fmt=plistlib.FMT_XML).decode().split("<plist", 1)[1]
    assert not re.search(
        r"secret|password|credential|api[-_ ]?key|request[-_ ]?token|account|icloud|"
        r"https?://|@|\b(?:\d{1,3}\.){3}\d{1,3}\b",
        payload,
        re.I,
    )
    assert "WFNoteGroup" not in payload  # No folder identifier or device-specific note is embedded.


def test_dispatch_and_create_wiring(shortcut):
    actions = shortcut[1]["WFWorkflowActions"]
    assert [kind(step) for step in actions[:9]] == [
        "detect.text", "conditional", "gettext", "conditional", "ask", "conditional",
        "detect.dictionary", "getvalueforkey", "getvalueforkey",
    ]
    assert params(actions[0])["WFInput"] == {
        "WFSerializationType": "WFTextTokenAttachment", "Value": {"Type": "ExtensionInput"},
    }
    assert_output(params(actions[6])["WFInput"], actions[5])
    for step, key in zip(actions[7:9], ("action", "data"), strict=True):
        assert params(step)["WFDictionaryKey"] == key
        assert_output(params(step)["WFInput"], actions[6])

    for operation in ("create", "append", "find"):
        start = next(i for i, step in enumerate(actions) if params(step).get("WFConditionalActionString") == operation)
        assert params(actions[start])["WFCondition"] == 4
        assert_output(params(actions[start])["WFInput"]["Variable"], actions[7])

    create, _ = branches(actions, 9)
    assert [kind(step) for step in create[:4]] == ["getvalueforkey", "detect.text", "conditional", "createnote"]
    assert_output(params(create[0])["WFInput"], actions[8])
    assert_output(params(create[1])["WFInput"], create[0])
    assert_output(params(create[3])["WFNoteBody"], create[1])
    assert params(create[3])["WFShowComposeSheet"] is False
    assert kind(actions[-1]) == "exit"


@pytest.mark.parametrize("operation", ["append", "find"])
def test_search_uses_one_typed_note_and_keeps_side_effects_inside_match_branch(shortcut, operation):
    actions = shortcut[1]["WFWorkflowActions"]
    start = next(i for i, step in enumerate(actions) if params(step).get("WFConditionalActionString") == operation)
    search, _ = branches(actions, start)
    assert [kind(step) for step in search[:5]] == ["getvalueforkey", "conditional", "filter.notes", "conditional", "getitemfromlist"]
    assert params(search[0])["WFDictionaryKey"] == "query"
    assert_output(params(search[0])["WFInput"], actions[8])
    assert params(search[1])["WFCondition"] == 100
    assert_output(params(search[1])["WFInput"]["Variable"], search[0])
    _, empty_query = branches(search, 1)
    assert [kind(step) for step in empty_query] == ["showresult"]

    notes = params(search[2])
    assert notes["WFContentItemSortProperty"] == "Last Modified Date"
    assert notes["WFContentItemSortOrder"] == "Latest First"
    assert notes["WFContentItemLimitEnabled"] is True
    assert notes["WFContentItemLimitNumber"] == 1
    rule, = notes["WFContentItemFilter"]["Value"]["WFActionParameterFilterTemplates"]
    assert rule["Property"] == "Name"
    assert rule["Operator"] == 99
    string = rule["Values"]["String"]
    assert string["WFSerializationType"] == "WFTextTokenString"
    assert string["Value"]["attachmentsByRange"]["{0, 1}"]["OutputUUID"] == params(search[0])["UUID"]
    assert params(search[3])["WFCondition"] == 100
    assert_output(params(search[3])["WFInput"]["Variable"], search[2])
    matched, missing = branches(search, 3)
    assert [kind(step) for step in missing] == ["showresult"]
    assert params(missing[0])["Text"] == "No note found. / Keine Notiz gefunden."

    assert params(matched[0])["WFItemSpecifier"] == "First Item"
    assert_output(params(matched[0])["WFInput"], search[2])
    if operation == "append":
        assert [kind(step) for step in matched[:5]] == ["getitemfromlist", "getvalueforkey", "detect.text", "conditional", "appendnote"]
        assert_output(params(matched[2])["WFInput"], matched[1])
        assert_output(params(matched[4])["WFInput"], matched[2])
        assert_output(params(matched[4])["WFNote"], matched[0], options=[
            {"Type": "WFCoercionVariableAggrandizement", "CoercionItemClass": "WFNoteContentItem"},
        ])
    else:
        assert [kind(step) for step in matched] == ["getitemfromlist", "detect.text", "setclipboard"]
        assert_output(params(matched[1])["WFInput"], matched[0], options=[
            {"Type": "WFPropertyVariableAggrandizement", "PropertyName": "Body"},
        ])
        assert_output(params(matched[2])["WFInput"], matched[1])
