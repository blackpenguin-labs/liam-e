"""Generate the unsigned liam-e Notes Shortcut. See the Apple Notes setup in README.md."""

import argparse
import plistlib
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

NAME = "liam-e Notes"
IS = 4
HAS_VALUE = 100


def identifier(name):
    # Keep magic variables and control-flow groups stable across builds.
    return str(uuid5(NAMESPACE_URL, f"liam-e/notes/{name}")).upper()


def action(name, *, output=None, **parameters):
    if output is not None:
        parameters["UUID"] = identifier(output)
    return {
        "WFWorkflowActionIdentifier": f"is.workflow.actions.{name}",
        "WFWorkflowActionParameters": parameters,
    }


def attachment(**value):
    return {"WFSerializationType": "WFTextTokenAttachment", "Value": value}


def result(name, **options):
    return attachment(Type="ActionOutput", OutputUUID=identifier(name), OutputName=name, **options)


def token_string(variable):
    return {
        "WFSerializationType": "WFTextTokenString",
        "Value": {"string": "\ufffc", "attachmentsByRange": {"{0, 1}": variable["Value"]}},
    }


def conditional(name, source, condition, yes, no, **parameters):
    group = identifier(name)
    return [
        action(
            "conditional",
            GroupingIdentifier=group,
            WFControlFlowMode=0,
            WFCondition=condition,
            WFInput={"Type": "Variable", "Variable": source},
            **parameters,
        ),
        *yes,
        action("conditional", GroupingIdentifier=group, WFControlFlowMode=1),
        *no,
        action("conditional", GroupingIdentifier=group, WFControlFlowMode=2, output=name),
    ]


def value(key, source, name):
    return action(
        "getvalueforkey", output=name, WFInput=result(source),
        WFGetDictionaryValueType="Value", WFDictionaryKey=key,
    )


def show(message):
    return action("showresult", Text=message)


def write_text(operation, name, **parameters):
    raw = f"{name} raw text"
    plain = f"{name} plain text"
    text_parameter = "WFNoteBody" if operation == "createnote" else "WFInput"
    return [
        value("text", "Data", raw),
        action("detect.text", output=plain, WFInput=result(raw)),
        *conditional(
            f"{name} has text", result(plain), HAS_VALUE,
            [action(operation, **parameters, **{text_parameter: result(plain)})],
            [show("Enter some text. / Gib Text ein.")],
        ),
    ]


def search_notes(name, use_note):
    query = f"{name} query"
    matches = f"{name} matches"
    return [
        value("query", "Data", query),
        *conditional(
            f"{name} has query", result(query), HAS_VALUE,
            [
                action(
                    "filter.notes", output=matches,
                    WFContentItemFilter={
                        "WFSerializationType": "WFContentPredicateTableTemplate",
                        "Value": {
                            "WFActionParameterFilterPrefix": 1,
                            "WFActionParameterFilterTemplates": [
                                {"Property": "Name", "Operator": 99, "Values": {"String": token_string(result(query))}},
                            ],
                        },
                    },
                    WFContentItemSortProperty="Last Modified Date",
                    WFContentItemSortOrder="Latest First",
                    WFContentItemLimitEnabled=True,
                    WFContentItemLimitNumber=1,
                ),
                *conditional(
                    f"{name} found note", result(matches), HAS_VALUE,
                    [
                        action("getitemfromlist", output=f"{name} note", WFInput=result(matches), WFItemSpecifier="First Item"),
                        *use_note,
                    ],
                    [show("No note found. / Keine Notiz gefunden.")],
                ),
            ],
            [show("Enter part of the note title. / Gib einen Teil des Notiztitels ein.")],
        ),
    ]


def workflow():
    # Resolve a single list item and coerce it to the native note type for the Note parameter.
    # The untyped Find Notes output used in #358 still opened the picker on iOS.
    append_note = result("Append note", Aggrandizements=[
        {"Type": "WFCoercionVariableAggrandizement", "CoercionItemClass": "WFNoteContentItem"},
    ])
    note_body = result("Find note", Aggrandizements=[
        {"Type": "WFPropertyVariableAggrandizement", "PropertyName": "Body"},
    ])
    operations = [
        ("create", write_text("createnote", "Create", WFShowComposeSheet=False)),
        ("append", search_notes("Append", write_text("appendnote", "Append", WFNote=append_note))),
        ("find", search_notes("Find", [
            action("detect.text", output="Note text", WFInput=note_body),
            action("setclipboard", WFInput=result("Note text"), WFPasteboardLocalOnly=True),
        ])),
    ]
    dispatch = [show("Choose create, append or find. / Wähle create, append oder find.")]
    for operation, steps in reversed(operations):
        dispatch = conditional(
            f"Run {operation}", result("Operation"), IS, steps, dispatch,
            WFConditionalActionString=operation,
        )
    return {
        "WFWorkflowName": NAME,
        "WFWorkflowClientVersion": "2605.0.5.2",
        "WFWorkflowMinimumClientVersion": 900,
        "WFWorkflowMinimumClientVersionString": "900",
        "WFWorkflowIcon": {"WFWorkflowIconStartColor": 4282601983, "WFWorkflowIconGlyphNumber": 59511},
        "WFWorkflowTypes": ["ActionExtension"],
        "WFWorkflowInputContentItemClasses": ["WFStringContentItem"],
        "WFWorkflowActions": [
            action("detect.text", output="Incoming text", WFInput=attachment(Type="ExtensionInput")),
            *conditional(
                "Request text", result("Incoming text"), HAS_VALUE,
                [action("gettext", WFTextActionText=token_string(result("Incoming text")))],
                [action("ask", WFInputType="Text", WFAskActionPrompt="Notes request (JSON) / Notizen-Anfrage (JSON)")],
            ),
            action("detect.dictionary", output="Request", WFInput=result("Request text")),
            value("action", "Request", "Operation"),
            value("data", "Request", "Data"),
            *dispatch,
            action("exit"),
        ],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="Path for the unsigned .shortcut property list")
    args = parser.parse_args()
    args.output.write_bytes(plistlib.dumps(workflow(), fmt=plistlib.FMT_BINARY))


if __name__ == "__main__":
    main()
