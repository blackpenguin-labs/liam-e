import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
FORMS = ROOT / '.github' / 'ISSUE_TEMPLATE'
EXPECTED = {
    '01-bug.yml': [('observed', True), ('expected', True), ('steps', True), ('version', True), ('area', True), ('acceptance', True)],
    '02-change.yml': [('problem', True), ('proposal', True), ('out-of-scope', False), ('contracts', False), ('acceptance', True), ('verification', True)],
    '03-evaluation.yml': [('question', True), ('current', True), ('candidates', True), ('access', True), ('criteria', True), ('breakdown', False)],
    '04-subtask.yml': [('parent', True), ('prerequisites', True), ('goal', True), ('work', True), ('out-of-scope', True), ('acceptance', True), ('verification', True), ('stop', False)],
}
# Organization agent assignment section (contract: blackpenguin-labs/.github/docs/agent-assignment.md),
# read by the agent-labels workflow; it ends every form.
AGENT_FIELDS = [('agent_harness', True), ('agent_model', False), ('agent_effort', True), ('agent_host', True)]
BRIEF_FIELDS = [(name, False) for name in ('write_areas', 'dependencies', 'blocked', 'work_type', 'risk')]
TASK_FORMS = ('01-bug.yml', '02-change.yml')


def test_issue_forms_keep_field_ids_and_required_flags():
    for name, expected in EXPECTED.items():
        form = yaml.safe_load((FORMS / name).read_text())
        brief = BRIEF_FIELDS if name in TASK_FORMS else []
        assert [(f.get('id'), f.get('validations', {}).get('required', False)) for f in form['body'] if f['type'] != 'markdown'] == expected + brief + AGENT_FIELDS
        assert form['labels'] == (['bug'] if name == '01-bug.yml' else ['enhancement'])


@pytest.mark.parametrize('name', TASK_FORMS)
def test_agent_brief_has_canonical_labels_and_explicit_dropdown_choices(name):
    form = yaml.safe_load((FORMS / name).read_text())
    brief = {field['id']: field for field in form['body'] if field.get('id') in dict(BRIEF_FIELDS)}
    assert [(field['attributes']['label'], field['type']) for field in brief.values()] == [
        ('Write areas', 'textarea'),
        ('Dependencies', 'textarea'),
        ('Blocked', 'dropdown'),
        ('Work type', 'dropdown'),
        ('Risk', 'dropdown'),
    ]
    for field_id, options in [
        ('blocked', ['Yes', 'No']),
        ('work_type', ['Bug fix', 'Change']),
        ('risk', ['Low', 'Elevated', 'High']),
    ]:
        attributes = brief[field_id]['attributes']
        assert attributes['options'] == options
        assert 'default' not in attributes


@pytest.mark.parametrize(
    ('closing', 'extra', 'linked_issues', 'full_delivery', 'expected'),
    [
        ('Closes #12.', '', (12,), True, True),
        ('Closes #12. Closes #13.', '', (12, 13), True, False),
        ('Closes #12.', '', (12, 13), True, False),
        ('Closes #12.', '', (), True, False),
        ('Closes #12.', '', (12,), False, False),
        ('Refs #12', '', (12,), False, False),
        ('Fixes #12', '', (12,), True, False),
        ('Closes #13.', '', (12,), True, False),
        ('Closes #12.', 'Fixes #12', (12,), True, False),
        ('Closes #12.', 'Resolves example/example#13', (12,), True, False),
        ('Closes #12.', 'Fixes https://github.com/example/example/issues/13', (12,), True, False),
    ],
)
def test_automated_pr_requires_a_single_canonical_link_and_full_delivery(
    closing, extra, linked_issues, full_delivery, expected
):
    template = (ROOT / '.github' / 'pull_request_template.md').read_text()
    body = template.replace('\nCloses #\n', f'\n{closing}\n') + extra
    visible = re.sub(r'<!--.*?-->', '', body, flags=re.DOTALL).strip()
    first_line, _, remainder = visible.partition('\n')
    additional_closing = re.search(
        r'\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\s+(?:#\d|\S+#\d|https?://\S+)',
        remainder,
        re.IGNORECASE,
    )
    # The fixture supplies verified link metadata and delivery scope for eligible issue #12.
    eligible_pr = first_line == 'Closes #12.' and not additional_closing and linked_issues == (12,) and full_delivery
    assert eligible_pr is expected


def test_config_keeps_blank_issues_off_and_private_reporting():
    config = yaml.safe_load((FORMS / 'config.yml').read_text())
    assert config['blank_issues_enabled'] is False
    assert config['contact_links'][0]['url'] == 'https://github.com/blackpenguin-labs/liam-e/security/advisories/new'


def test_templates_contain_no_german():
    pattern = re.compile(r'\b(und|nicht|oder|bitte|wird|für|über|ist|Beschreibung|Ergebnis|Fehler)\b', re.IGNORECASE)
    for path in [*FORMS.glob('*.yml'), ROOT / '.github' / 'pull_request_template.md']:
        assert not pattern.search(path.read_text()), str(path)
