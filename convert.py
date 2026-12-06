#!/usr/bin/env python3
"""
ChatGPT Export Reader
Converts your ChatGPT data export into readable, searchable conversations.

Usage:
    1. Export your data from ChatGPT (Settings > Data Controls > Export)
    2. Unzip and find conversations.json
    3. Put this script in the same folder as conversations.json
    4. Run: python convert.py
    5. Open conversations/INDEX.html in your browser
"""

import json
import os
import re
import html
from datetime import datetime
from pathlib import Path
from collections import defaultdict
from urllib.parse import quote

REPO_URL = 'https://github.com/marelucent/chatgpt-export-reader'


def get_project_id(conv):
    """Return the ChatGPT Project id ("g-p-...") a conversation belongs to, or None.

    Chats inside a ChatGPT Project carry the Project's id in
    conversation_template_id (sometimes gizmo_id too). Ordinary chats, and
    chats with custom GPTs ("g-..." without the "p-"), don't.
    Thanks to rschaer, whose fork (github.com/rschaer/chatgpt-export-reader)
    worked out how exports record Projects.
    """
    for key in ('conversation_template_id', 'gizmo_id'):
        value = conv.get(key)
        if isinstance(value, str) and value.startswith('g-p-'):
            return value
    return None


def load_project_names(folder):
    """Read an optional project_names.json from folder: {"g-p-...": "Name", ...}.

    ChatGPT exports don't include Project names, so this lets people add
    their own. Anything missing or malformed is simply ignored.
    """
    path = Path(folder) / 'project_names.json'
    if not path.exists():
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        print(f"Warning: couldn't read {path.name} ({e}); using numbered Project names")
        return {}
    if not isinstance(data, dict):
        print(f"Warning: {path.name} should map Project ids to names; ignoring it")
        return {}
    return {str(k): str(v).strip() for k, v in data.items()
            if isinstance(v, (str, int, float)) and str(v).strip()}


def assign_project_names(conversations, names):
    """Give every Project a display name: the person's own from
    project_names.json, otherwise "Project N", numbered by when it began
    (so the numbers stay the same from one run to the next)."""
    first_seen = {}
    for conv in conversations:
        pid = get_project_id(conv)
        if not pid:
            continue
        t = conv.get('create_time')
        t = float(t) if isinstance(t, (int, float)) else float('inf')
        first_seen[pid] = min(first_seen.get(pid, float('inf')), t)
    ordered = sorted(first_seen, key=lambda pid: (first_seen[pid], pid))
    return {pid: names.get(pid) or f'Project {n}' for n, pid in enumerate(ordered, 1)}


def group_projects(conv_data):
    """Group the index entries by Project, most recently active Project first."""
    groups = defaultdict(list)
    for c in conv_data:
        if c.get('project_id'):
            groups[c['project_id']].append(c)
    projects = []
    for pid, convs in groups.items():
        convs = sorted(convs, key=lambda x: x['date'] or datetime.min, reverse=True)
        dates = [c['date'] for c in convs if c['date']]
        projects.append({
            'id': pid,
            'name': convs[0]['project_name'],
            'conversations': convs,
            'first': min(dates) if dates else None,
            'last': max(dates) if dates else None,
        })
    projects.sort(key=lambda p: (p['last'] or datetime.min, p['id']), reverse=True)
    return projects


def sanitize_filename(title, max_length=50):
    """Create a safe filename from a conversation title."""
    if not title:
        title = "Untitled"
    safe = re.sub(r'[<>:"/\\|?*]', '', title)
    safe = re.sub(r'\s+', ' ', safe).strip()
    if len(safe) > max_length:
        safe = safe[:max_length].rsplit(' ', 1)[0]
    return safe or "Untitled"


def timestamp_to_datetime(ts):
    """Convert Unix timestamp to datetime."""
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(ts)
    except:
        return None


def extract_message_text(message):
    """Extract readable text from a message object."""
    if not message or 'content' not in message:
        return None

    content = message['content']
    content_type = content.get('content_type', '')

    if content_type in ('text', 'multimodal_text'):
        parts = content.get('parts', [])
        text_parts = []
        for part in parts:
            if isinstance(part, str):
                text_parts.append(part)
            elif isinstance(part, dict):
                if part.get('content_type') == 'image_asset_pointer':
                    text_parts.append('[Image]')
                elif 'text' in part:
                    text_parts.append(part['text'])
        return '\n'.join(text_parts) if text_parts else None

    elif content_type == 'code':
        return f"```\n{content.get('text', '')}\n```"

    return None


def build_message_thread(mapping):
    """Build an ordered list of messages from the mapping structure.
    
    Uses iterative traversal to handle deeply nested or circular
    conversation trees without hitting Python's recursion limit.
    """
    if not mapping:
        return []

    # Rebuild the tree from each node's `parent` pointer. Older exports also
    # carried a `children` list on every node; exports from October 2026
    # onwards do not (issue #3), so the parent pointers are the only reliable
    # source. Where a node does still carry `children`, keep any ids from it
    # that the parent pointers missed.
    children_map = defaultdict(list)
    nodes = {}

    for node_id, node in mapping.items():
        nodes[node_id] = node
        parent = node.get('parent')
        if parent:
            children_map[parent].append(node_id)

    for node_id, node in mapping.items():
        for child_id in node.get('children', []) or []:
            if child_id in mapping and child_id not in children_map[node_id]:
                children_map[node_id].append(child_id)

    def node_time(node_id):
        message = nodes.get(node_id, {}).get('message') or {}
        return message.get('create_time') or 0

    # Regenerated replies give a node several children; walk them oldest first.
    for node_id in children_map:
        children_map[node_id].sort(key=node_time)

    # Find the root(s).
    # Normally exactly one node has parent: None. Some export variants have
    # been seen with a "dangling" parent id on the root (a parent that isn't
    # present in the mapping), which would previously make us find no root
    # and silently emit an empty conversation. Treat any node whose parent
    # is missing from the mapping as a root.
    roots = []
    for node_id, node in mapping.items():
        parent = node.get('parent')
        if parent is None or parent not in nodes:
            roots.append(node_id)

    messages = []
    visited = set()

    if not roots:
        # Last resort (e.g. a cycle with no discoverable root): emit all
        # messages in create_time order rather than losing the words.
        timed = []
        for node_id, node in mapping.items():
            message = node.get('message')
            if not message:
                continue
            author = message.get('author', {}).get('role', 'unknown')
            text = extract_message_text(message)
            if text and author in ('user', 'assistant', 'tool'):
                timed.append({
                    'role': author,
                    'text': text,
                    'time': message.get('create_time')
                })
        timed.sort(key=lambda m: m['time'] or 0)
        return timed

    # Iterative depth-first traversal using a stack
    # We push children in reverse order so the first child is processed first
    stack = list(reversed(roots))

    while stack:
        node_id = stack.pop()

        if node_id in visited:
            continue
        visited.add(node_id)

        node = nodes.get(node_id)
        if not node:
            continue

        message = node.get('message')
        if message:
            author = message.get('author', {}).get('role', 'unknown')
            text = extract_message_text(message)
            create_time = message.get('create_time')

            if text and author in ('user', 'assistant', 'tool'):
                messages.append({
                    'role': author,
                    'text': text,
                    'time': create_time
                })

        # Push children in reverse order so first child is popped first.
        # Use the map rebuilt from parent pointers, never the node's own
        # `children` key — newer exports don't have one (issue #3).
        children = children_map.get(node_id, [])
        for child_id in reversed(children):
            if child_id not in visited:
                stack.append(child_id)

    return messages


def conversation_to_markdown(conv, project_name=None):
    """Convert a conversation to Markdown format."""
    title = conv.get('title', 'Untitled Conversation')
    create_time = timestamp_to_datetime(conv.get('create_time'))
    update_time = timestamp_to_datetime(conv.get('update_time'))

    lines = []
    lines.append(f"# {title}")
    lines.append("")

    if project_name:
        lines.append(f"**Project:** {project_name}")
    if create_time:
        lines.append(f"**Created:** {create_time.strftime('%Y-%m-%d %H:%M')}")
    if update_time:
        lines.append(f"**Last Updated:** {update_time.strftime('%Y-%m-%d %H:%M')}")
    lines.append("")
    lines.append("---")
    lines.append("")

    messages = build_message_thread(conv.get('mapping', {}))

    for msg in messages:
        role = msg['role']
        text = msg['text']

        if role == 'user':
            lines.append("## You")
        elif role == 'assistant':
            lines.append("## ChatGPT")
        elif role == 'tool':
            lines.append("## Tool Output")
        else:
            lines.append(f"## {role.title()}")

        lines.append("")
        lines.append(text)
        lines.append("")
        lines.append("---")
        lines.append("")

    return '\n'.join(lines), len(messages)


def get_first_user_message(mapping):
    """Get the first user message as a preview."""
    if not mapping:
        return ''
    for node_id, node in mapping.items():
        message = node.get('message')
        if message and message.get('author', {}).get('role') == 'user':
            text = extract_message_text(message)
            if text:
                return text.replace('\n', ' ').strip()[:150]
    return ''


def count_messages(mapping):
    """Count user and assistant messages."""
    count = 0
    if not mapping:
        return 0
    for node_id, node in mapping.items():
        message = node.get('message')
        if message:
            role = message.get('author', {}).get('role', '')
            if role in ('user', 'assistant'):
                count += 1
    return count


def escape_html(s):
    """Escape HTML special characters."""
    return html.escape(s) if s else ''


def escape_js_string(s):
    """Escape a string for use in JavaScript/HTML attributes."""
    if not s:
        return ''
    return s.replace('\\', '\\\\').replace('"', '&quot;').replace('\n', ' ').replace('\r', '').replace('<', '&lt;').replace('>', '&gt;')


def generate_html_index(conv_data, output_file, projects=None):
    """Generate the searchable HTML index (by month, and by Project if any)."""
    projects = projects or []
    projects_stat = f" |\n        <strong>Projects:</strong> {len(projects)}" if projects else ''
    view_tabs = '''    <div class="view-tabs">
        <button class="view-tab active" data-view="by-month">By month</button>
        <button class="view-tab" data-view="by-project">By Project</button>
    </div>
''' if projects else ''

    by_month = defaultdict(list)
    for c in conv_data:
        by_month[c['month']].append(c)

    for month in by_month:
        by_month[month].sort(key=lambda x: x['date'] or datetime.min, reverse=True)

    html_content = f'''<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>My ChatGPT Conversations</title>
    <style>
        * {{ box-sizing: border-box; }}
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Oxygen, Ubuntu, sans-serif;
            max-width: 900px;
            margin: 0 auto;
            padding: 20px;
            background: #f5f5f5;
            color: #333;
        }}
        h1 {{
            color: #10a37f;
            border-bottom: 3px solid #10a37f;
            padding-bottom: 10px;
        }}
        .stats {{
            background: #fff;
            padding: 15px 20px;
            border-radius: 8px;
            margin-bottom: 20px;
            box-shadow: 0 2px 4px rgba(0,0,0,0.1);
        }}
        .search-box {{
            width: 100%;
            padding: 12px 16px;
            font-size: 16px;
            border: 2px solid #ddd;
            border-radius: 8px;
            margin-bottom: 20px;
        }}
        .search-box:focus {{
            outline: none;
            border-color: #10a37f;
        }}
        .month-section {{
            background: #fff;
            border-radius: 8px;
            margin-bottom: 15px;
            box-shadow: 0 2px 4px rgba(0,0,0,0.1);
            overflow: hidden;
        }}
        .month-header {{
            background: #10a37f;
            color: white;
            padding: 12px 20px;
            font-size: 18px;
            font-weight: 600;
            cursor: pointer;
            display: flex;
            justify-content: space-between;
            align-items: center;
        }}
        .month-header:hover {{ background: #0d8a6a; }}
        .month-header .count {{
            background: rgba(255,255,255,0.2);
            padding: 4px 10px;
            border-radius: 12px;
            font-size: 14px;
        }}
        .month-header .toggle {{ font-size: 14px; }}
        .month-content {{ padding: 0; }}
        .month-content.collapsed {{ display: none; }}
        .conversation {{
            padding: 15px 20px;
            border-bottom: 1px solid #eee;
            transition: background 0.2s;
        }}
        .conversation:last-child {{ border-bottom: none; }}
        .conversation:hover {{ background: #f9f9f9; }}
        .conversation a {{
            color: #10a37f;
            text-decoration: none;
            font-weight: 600;
            font-size: 16px;
        }}
        .conversation a:hover {{ text-decoration: underline; }}
        .conversation .meta {{
            color: #888;
            font-size: 13px;
            margin-top: 4px;
        }}
        .conversation .preview {{
            color: #666;
            font-size: 14px;
            margin-top: 8px;
            font-style: italic;
            line-height: 1.4;
        }}
        .made-with {{
            font-size: 13px;
            color: #888;
            margin: -6px 0 16px;
        }}
        .made-with a {{ color: #10a37f; }}
        .view-tabs {{
            display: flex;
            gap: 8px;
            margin-bottom: 15px;
        }}
        .view-tab {{
            padding: 8px 16px;
            border: 2px solid #10a37f;
            border-radius: 20px;
            background: #fff;
            color: #10a37f;
            font-size: 15px;
            cursor: pointer;
        }}
        .view-tab.active {{ background: #10a37f; color: #fff; }}
        .project-tag {{
            display: inline-block;
            background: #e6f6f1;
            color: #0d8a6a;
            border-radius: 10px;
            padding: 1px 8px;
            font-size: 12px;
            margin-left: 4px;
        }}
        .project-id {{
            font-size: 12px;
            font-weight: normal;
            opacity: 0.8;
            margin-left: 8px;
        }}
        .names-hint {{
            font-size: 13px;
            color: #666;
            background: #fff;
            padding: 12px 16px;
            border-radius: 8px;
            margin: 0 0 15px;
            line-height: 1.5;
        }}
        .names-hint code {{ background: #f0f0f0; padding: 1px 4px; border-radius: 4px; }}
        .rename-btn {{
            margin-left: 10px;
            font-size: 12px;
            padding: 2px 8px;
            border: 1px solid rgba(255,255,255,0.7);
            border-radius: 10px;
            background: transparent;
            color: #fff;
            cursor: pointer;
        }}
        .rename-btn:hover {{ background: rgba(255,255,255,0.2); }}
        .rename-input {{
            font-size: 16px;
            padding: 2px 6px;
            border: none;
            border-radius: 4px;
            width: 260px;
            max-width: 55vw;
        }}
        .save-names {{
            font-size: 13px;
            padding: 2px 10px;
            border: 1px solid #10a37f;
            border-radius: 10px;
            background: #fff;
            color: #10a37f;
            cursor: pointer;
        }}
        .save-names:hover {{ background: #e6f6f1; }}
        .hidden {{ display: none; }}
        .no-results {{
            text-align: center;
            padding: 40px;
            color: #888;
            font-size: 18px;
            background: #fff;
            border-radius: 8px;
        }}
    </style>
</head>
<body>
    <h1>My ChatGPT Conversations</h1>
    <div class="made-with">Made with <a href="{REPO_URL}">ChatGPT Export Reader</a>: free, open source, and everything stays on your own computer.</div>
    <div class="stats">
        <strong>Total Conversations:</strong> {len(conv_data)}{projects_stat} |
        <strong>Showing:</strong> <span id="showing-count">{len(conv_data)}</span>
    </div>

{view_tabs}    <input type="text" class="search-box" id="search" placeholder="Search conversations by title, content or Project...">

    <div id="conversations-container">
    <div id="by-month" class="view">
'''

    def render_conversation(c, show_project):
        date_str = c['date'].strftime('%Y-%m-%d') if c['date'] else 'Unknown'
        title_escaped = escape_html(c['title'])
        preview_escaped = escape_html(c['preview'])
        title_search = escape_js_string(c['title'].lower())
        preview_search = escape_js_string(c['preview'].lower())
        project_search = escape_js_string((c.get('project_name') or '').lower())
        href = f"./{quote(c['filename'])}"
        tag = ''
        if show_project and c.get('project_name'):
            tag = (f' &bull; <span class="project-tag" data-project-id="{escape_html(c["project_id"])}">'
                   f'{escape_html(c["project_name"])}</span>')

        project_id_attr = escape_html(c.get('project_id') or '')
        out = f'''                <div class="conversation" data-title="{title_search}" data-preview="{preview_search}" data-project="{project_search}" data-project-id="{project_id_attr}">
                <a href="{href}">{title_escaped}</a>
                    <div class="meta">{date_str} &bull; {c['message_count']} messages{tag}</div>
'''
        if preview_escaped:
            out += f'''                    <div class="preview">"{preview_escaped}..."</div>
'''
        out += '''                </div>
'''
        return out

    for month in sorted(by_month.keys(), reverse=True):
        convs = by_month[month]
        if month != 'Unknown':
            try:
                month_display = datetime.strptime(month, '%Y-%m').strftime('%B %Y')
            except:
                month_display = month
        else:
            month_display = 'Unknown Date'

        html_content += f'''        <div class="month-section group-section" data-month="{month}">
            <div class="month-header" onclick="toggleMonth(this)">
                <span>{month_display}</span>
                <span><span class="count">{len(convs)} conversations</span> <span class="toggle">▼</span></span>
            </div>
            <div class="month-content">
'''
        for c in convs:
            html_content += render_conversation(c, show_project=True)

        html_content += '''            </div>
        </div>
'''

    html_content += '''    </div>
'''

    if projects:
        html_content += '''    <div id="by-project" class="view hidden">
'''
        unnamed = any(p['name'].startswith('Project ') and p['name'][8:].isdigit() for p in projects)
        lead = "ChatGPT exports don't include Project names, so they're numbered here. " if unnamed else ''
        html_content += f'''        <div class="names-hint">{lead}Click <strong>Rename</strong> on any Project to give it a name; this browser will remember it.
        To keep the names for good, in each conversation's file too, click
        <button class="save-names" onclick="saveNames()">Save names</button>, put the
        <code>project_names.json</code> it downloads beside <code>convert.py</code>, and run it again.</div>
'''
        for p in projects:
            first = p['first'].strftime('%b %Y') if p['first'] else '?'
            last = p['last'].strftime('%b %Y') if p['last'] else '?'
            span = first if first == last else f'{first} – {last}'
            count = len(p['conversations'])
            noun = 'conversation' if count == 1 else 'conversations'
            html_content += f'''        <div class="month-section group-section" data-project-id="{escape_html(p['id'])}">
            <div class="month-header" onclick="toggleMonth(this)">
                <span><span class="project-name" data-project-id="{escape_html(p['id'])}">{escape_html(p['name'])}</span><button class="rename-btn" data-project-id="{escape_html(p['id'])}" onclick="event.stopPropagation(); startRename(this)">Rename</button><span class="project-id">{escape_html(p['id'])}</span></span>
                <span><span class="count">{count} {noun} &bull; {span}</span> <span class="toggle">►</span></span>
            </div>
            <div class="month-content collapsed">
'''
            for c in p['conversations']:
                html_content += render_conversation(c, show_project=False)
            html_content += '''            </div>
        </div>
'''
        html_content += '''    </div>
'''

    # The names the page starts with, for the Rename and Save names buttons.
    # (Escaping "</" stops a name like "</script>" from ending the script early.)
    starting_names = json.dumps({p['id']: p['name'] for p in projects}, ensure_ascii=False)
    starting_names = starting_names.replace('</', '<\\/')
    html_content += f'''    <script>const PROJECT_NAMES = {starting_names};</script>
'''

    html_content += '''    </div>
    <div id="no-results" class="no-results hidden">No conversations found matching your search.</div>

    <script>
        function toggleMonth(header) {
            const content = header.nextElementSibling;
            const toggle = header.querySelector('.toggle');
            content.classList.toggle('collapsed');
            toggle.textContent = content.classList.contains('collapsed') ? '►' : '▼';
        }

        const searchBox = document.getElementById('search');
        const noResults = document.getElementById('no-results');
        const showingCount = document.getElementById('showing-count');
        let currentView = 'by-month';

        function applySearch() {
            const query = searchBox.value.toLowerCase().trim();
            let visibleCount = 0;

            document.querySelectorAll('.group-section').forEach(section => {
                const inView = section.closest('.view').id === currentView;
                let sectionVisible = false;
                section.querySelectorAll('.conversation').forEach(conv => {
                    const title = conv.dataset.title || '';
                    const preview = conv.dataset.preview || '';
                    const project = conv.dataset.project || '';
                    const matches = !query || title.includes(query) || preview.includes(query) || project.includes(query);
                    conv.classList.toggle('hidden', !matches);
                    if (matches) {
                        sectionVisible = true;
                        if (inView) visibleCount++;
                    }
                });
                section.classList.toggle('hidden', !sectionVisible);

                if (query && sectionVisible) {
                    section.querySelector('.month-content').classList.remove('collapsed');
                    section.querySelector('.toggle').textContent = '▼';
                }
            });

            showingCount.textContent = visibleCount;
            noResults.classList.toggle('hidden', visibleCount > 0);
        }

        searchBox.addEventListener('input', applySearch);

        // Project names: renamed on the page, remembered in this browser,
        // and saved as project_names.json when asked.
        const NAMES_KEY = 'chatgpt-export-reader:project-names';
        const baseNames = (typeof PROJECT_NAMES === 'object' && PROJECT_NAMES) || {};
        let localNames = {};
        try {
            localNames = JSON.parse(localStorage.getItem(NAMES_KEY) || '{}') || {};
        } catch (e) {
            localNames = {};
        }

        function nameFor(id) {
            return localNames[id] || baseNames[id] || '';
        }

        function applyNames() {
            Object.keys(baseNames).forEach(id => {
                const name = nameFor(id);
                document.querySelectorAll('.project-name[data-project-id="' + id + '"], .project-tag[data-project-id="' + id + '"]')
                    .forEach(el => { if (!el.querySelector('input')) el.textContent = name; });
                document.querySelectorAll('.conversation[data-project-id="' + id + '"]')
                    .forEach(el => { el.dataset.project = name.toLowerCase(); });
            });
        }

        function storeNames() {
            try {
                localStorage.setItem(NAMES_KEY, JSON.stringify(localNames));
            } catch (e) {
                // Private windows can refuse; the names then last until the page is closed.
            }
        }

        function startRename(button) {
            const id = button.dataset.projectId;
            const label = document.querySelector('.project-name[data-project-id="' + id + '"]');
            if (!label || label.querySelector('input')) return;
            const input = document.createElement('input');
            input.className = 'rename-input';
            input.value = nameFor(id);
            label.textContent = '';
            label.appendChild(input);
            input.addEventListener('click', e => e.stopPropagation());
            input.focus();
            input.select();
            let done = false;
            function finish(save) {
                if (done) return;
                done = true;
                const value = input.value.trim();
                if (save) {
                    if (value && value !== baseNames[id]) localNames[id] = value;
                    else if (!value || value === baseNames[id]) delete localNames[id];
                    storeNames();
                }
                label.textContent = nameFor(id);
                applyNames();
                applySearch();
            }
            input.addEventListener('keydown', e => {
                if (e.key === 'Enter') finish(true);
                if (e.key === 'Escape') finish(false);
            });
            input.addEventListener('blur', () => finish(true));
        }

        function saveNames() {
            // Only real names: a plain "Project 3" stays numbered next time.
            const names = {};
            Object.keys(baseNames).forEach(id => {
                const name = nameFor(id);
                if (localNames[id] || !/^Project \\d+$/.test(name)) names[id] = name;
            });
            const blob = new Blob([JSON.stringify(names, null, 2) + '\\n'], {type: 'application/json'});
            const link = document.createElement('a');
            link.href = URL.createObjectURL(blob);
            link.download = 'project_names.json';
            document.body.appendChild(link);
            link.click();
            link.remove();
            setTimeout(() => URL.revokeObjectURL(link.href), 1000);
        }

        applyNames();

        document.querySelectorAll('.view-tab').forEach(tab => {
            tab.addEventListener('click', () => {
                currentView = tab.dataset.view;
                document.querySelectorAll('.view-tab').forEach(t => t.classList.toggle('active', t === tab));
                document.querySelectorAll('.view').forEach(v => v.classList.toggle('hidden', v.id !== currentView));
                applySearch();
            });
        });
    </script>
</body>
</html>
'''

    with open(output_file, 'w', encoding='utf-8') as f:
        f.write(html_content)


def main():
    script_dir = Path(__file__).parent
    output_dir = script_dir / 'conversations'

    input_files = []

    single_file = script_dir / 'conversations.json'
    if single_file.exists():
        input_files = [single_file]
    else:
        index = 0
        while True:
            chunk_file = script_dir / f'conversations-{index:03d}.json'
            if not chunk_file.exists():
                break
            input_files.append(chunk_file)
            index += 1

    if not input_files:
        print("=" * 60)
        print("ERROR: No conversation export file found!")
        print("=" * 60)
        print()
        print("To use this tool:")
        print("1. Go to ChatGPT -> Settings -> Data Controls -> Export")
        print("2. Wait for the email with your download link")
        print("3. Download and unzip the export")
        print("4. Copy conversations.json or conversations-000.json to this folder")
        print("5. Run this script again")
        print()
        return

    print()
    print("=" * 60)
    print("  ChatGPT Export Reader")
    print("=" * 60)
    print()
    if len(input_files) == 1:
        print(f"Reading {input_files[0]}...")
    else:
        print(f"Reading {len(input_files)} chunked conversation files...")
    print("(This may take a moment for large exports)")
    print()

    conversations = []
    for input_file in input_files:
        with open(input_file, 'r', encoding='utf-8') as f:
            file_conversations = json.load(f)
        if isinstance(file_conversations, list):
            conversations.extend(file_conversations)
        else:
            print(f"Warning: Skipping unexpected JSON format in {input_file}")

    print(f"Found {len(conversations)} conversations")

    project_names = assign_project_names(conversations, load_project_names(script_dir))

    output_dir.mkdir(exist_ok=True)

    conv_data = []
    filenames_used = set()
    empty_conversations = 0

    for i, conv in enumerate(conversations):
        title = conv.get('title', 'Untitled')
        create_time = timestamp_to_datetime(conv.get('create_time'))

        date_prefix = create_time.strftime('%Y%m%d') if create_time else '00000000'
        safe_title = sanitize_filename(title)
        filename = f"{date_prefix}_{safe_title}.md"

        # Handle duplicate filenames
        counter = 1
        while filename in filenames_used:
            filename = f"{date_prefix}_{safe_title}_{counter}.md"
            counter += 1
        filenames_used.add(filename)

        filepath = output_dir / filename

        project_id = get_project_id(conv)
        project_name = project_names.get(project_id)

        # Convert and save
        markdown, rendered_count = conversation_to_markdown(conv, project_name)
        if rendered_count == 0 and conv.get('mapping'):
            empty_conversations += 1
        with open(filepath, 'w', encoding='utf-8') as f:
            f.write(markdown)

        preview = get_first_user_message(conv.get('mapping', {}))
        message_count = count_messages(conv.get('mapping', {}))

        conv_data.append({
            'title': title,
            'date': create_time,
            'filename': filename,
            'preview': preview,
            'message_count': message_count,
            'month': create_time.strftime('%Y-%m') if create_time else 'Unknown',
            'project_id': project_id,
            'project_name': project_name,
        })

        if (i + 1) % 100 == 0:
            print(f"  Processed {i + 1}/{len(conversations)}...")

    print()
    print("Creating searchable index...")
    projects = group_projects(conv_data)
    generate_html_index(conv_data, output_dir / 'INDEX.html', projects)

    print()
    print("=" * 60)
    print("  Done!")
    print("=" * 60)
    print()
    if empty_conversations:
        print(f"  WARNING: {empty_conversations} conversation(s) produced no message content")
        print("  (metadata only). If this affects conversations you know have")
        print("  messages, please open an issue at:")
        print("  https://github.com/marelucent/chatgpt-export-reader/issues")
        print("  and mention when you exported your data.")
        print()
    print(f"  Conversations exported: {len(conversations)}")
    if projects:
        in_projects = sum(len(p['conversations']) for p in projects)
        print(f"  ChatGPT Projects found: {len(projects)} ({in_projects} conversations)")
        print("  (See the 'By Project' tab. To give Projects their names,")
        print("  add a project_names.json beside convert.py; the README explains how.)")
    print(f"  Output folder: {output_dir}")
    print()
    print("  To view your conversations:")
    print(f"  Open: {output_dir / 'INDEX.html'}")
    print()
    print("  (Just double-click the file to open it in your browser)")
    print()


if __name__ == '__main__':
    main()
