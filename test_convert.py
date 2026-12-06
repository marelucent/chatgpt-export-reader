"""Quick checks for build_message_thread. Run: python test_convert.py"""
import convert


def msg(role, text, t):
    return {'author': {'role': role}, 'create_time': t,
            'content': {'content_type': 'text', 'parts': [text]}}


def node(nid, parent, message=None, children=None):
    n = {'id': nid, 'parent': parent, 'message': message}
    if children is not None:
        n['children'] = children
    return n


# October 2026 shape (issue #3): no `children` key anywhere, one regenerated
# reply (two children on node 3), and an interrupted empty final message.
new_style = {
    'n1': node('n1', None),
    'n2': node('n2', 'n1', msg('system', '', 1)),
    'n3': node('n3', 'n2', msg('user', 'Hello', 2)),
    'n5': node('n5', 'n3', msg('assistant', 'Second reply (regenerated)', 4)),
    'n4': node('n4', 'n3', msg('assistant', 'First reply', 3)),
    'n6': node('n6', 'n5', msg('user', 'Thanks', 5)),
    'n7': node('n7', 'n6', msg('assistant', '', 6)),
}
got = [(m['role'], m['text']) for m in convert.build_message_thread(new_style)]
assert got == [('user', 'Hello'), ('assistant', 'First reply'),
               ('assistant', 'Second reply (regenerated)'), ('user', 'Thanks')], got

# Pre-October shape: `children` lists present. Must give the same answer.
old_style = {
    'n1': node('n1', None, None, ['n2']),
    'n2': node('n2', 'n1', msg('system', '', 1), ['n3']),
    'n3': node('n3', 'n2', msg('user', 'Hello', 2), ['n4', 'n5']),
    'n4': node('n4', 'n3', msg('assistant', 'First reply', 3), []),
    'n5': node('n5', 'n3', msg('assistant', 'Second reply (regenerated)', 4), ['n6']),
    'n6': node('n6', 'n5', msg('user', 'Thanks', 5), ['n7']),
    'n7': node('n7', 'n6', msg('assistant', '', 6), []),
}
assert [(m['role'], m['text']) for m in convert.build_message_thread(old_style)] == got

print('ok: new-style and old-style trees both render', len(got), 'messages')


# --- ChatGPT Projects -------------------------------------------------------
# Synthetic conversations only: never test against anyone's real export.
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def conv(title, t, template_id=None, gizmo_id=None):
    c = {'title': title, 'create_time': t, 'update_time': t,
         'mapping': {'r': node('r', None),
                     'u': node('u', 'r', msg('user', f'About {title}', t))}}
    if template_id is not None:
        c['conversation_template_id'] = template_id
    if gizmo_id is not None:
        c['gizmo_id'] = gizmo_id
    return c


SPRING, SUMMER, AUTUMN = 1743465600, 1751328000, 1759276800  # Apr, Jul, Oct 2025
chats = [
    conv('Garden plan', SPRING, 'g-p-aaa'),
    conv('Garden harvest', AUTUMN, 'g-p-aaa'),
    conv('Recipe ideas', SUMMER, None, 'g-p-bbb'),     # Project id only in gizmo_id
    conv('Ordinary chat', SUMMER),                      # not in a Project
    conv('Custom GPT chat', SUMMER, 'g-12345'),         # a custom GPT, not a Project
]

assert [convert.get_project_id(c) for c in chats] == ['g-p-aaa', 'g-p-aaa', 'g-p-bbb', None, None]

# Unnamed Projects are numbered by when they began; given names win.
assert convert.assign_project_names(chats, {}) == {'g-p-aaa': 'Project 1', 'g-p-bbb': 'Project 2'}
assert convert.assign_project_names(chats, {'g-p-bbb': 'Kitchen'}) == {'g-p-aaa': 'Project 1', 'g-p-bbb': 'Kitchen'}

# End to end: run convert.py in a scratch folder and look at what it made.
with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    shutil.copy(Path(__file__).with_name('convert.py'), tmp / 'convert.py')
    (tmp / 'conversations.json').write_text(json.dumps(chats), encoding='utf-8')
    (tmp / 'project_names.json').write_text(json.dumps({'g-p-bbb': 'Kitchen'}), encoding='utf-8')
    subprocess.run([sys.executable, 'convert.py'], cwd=tmp, check=True, capture_output=True)

    index = (tmp / 'conversations' / 'INDEX.html').read_text(encoding='utf-8')
    assert 'By Project' in index and 'Kitchen' in index and 'Project 1' in index
    assert '<strong>Projects:</strong> 2' in index
    assert 'github.com/marelucent/chatgpt-export-reader' in index
    assert "don't include Project names" in index   # hint shows while any are unnamed
    assert 'startRename(this)' in index and 'saveNames()' in index
    assert 'const PROJECT_NAMES = {' in index and '"g-p-bbb": "Kitchen"' in index

    mds = {p.name: p.read_text(encoding='utf-8') for p in (tmp / 'conversations').glob('*.md')}
    assert '**Project:** Project 1' in next(t for n, t in mds.items() if 'Garden plan' in n)
    assert '**Project:** Kitchen' in next(t for n, t in mds.items() if 'Recipe ideas' in n)
    assert '**Project:**' not in next(t for n, t in mds.items() if 'Ordinary chat' in n)
    assert '**Project:**' not in next(t for n, t in mds.items() if 'Custom GPT chat' in n)

# An export with no Projects looks exactly as before: no tabs, no hint.
with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    shutil.copy(Path(__file__).with_name('convert.py'), tmp / 'convert.py')
    (tmp / 'conversations.json').write_text(json.dumps([chats[3]]), encoding='utf-8')
    subprocess.run([sys.executable, 'convert.py'], cwd=tmp, check=True, capture_output=True)
    index = (tmp / 'conversations' / 'INDEX.html').read_text(encoding='utf-8')
    assert 'view-tab active' not in index and 'names-hint">' not in index

print('ok: Projects grouped, named, and absent when there are none')
