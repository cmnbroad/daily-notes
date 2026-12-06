#!/usr/bin/env python3
"""
Daily Notes Emailer
Picks a random date-keyed entry from Apple Notes "Daily Archive" and sends it as HTML email.
"""
import gzip
import html
import json
import logging
import os
import random
import re
import smtplib
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(SCRIPT_DIR, 'config.json')
LOG_PATH = os.path.join(SCRIPT_DIR, 'emailer.log')
MAX_PLAIN_CHARS = 3000

logging.basicConfig(
    filename=LOG_PATH, level=logging.INFO,
    format='%(asctime)s %(levelname)s %(message)s'
)
log = logging.getLogger(__name__)

# Matches dates like: 09/01/2026 | Sep 1, 2026 | September 1, 2026 | 2026-09-01
# with optional day-of-week prefix and optional trailing colon/space
DATE_TEXT_RE = re.compile(
    r'^(?:(?:Mon(?:day)?|Tue(?:sday)?|Wed(?:nesday)?|Thu(?:rsday)?|'
    r'Fri(?:day)?|Sat(?:urday)?|Sun(?:day)?)[,\s]+)?'
    r'(?:\d{1,2}/\d{1,2}/\d{2,4}'
    r'|(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|'
    r'Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|'
    r'Dec(?:ember)?)\.?\s+\d{1,2}(?:st|nd|rd|th)?[,\s]+\d{4}'
    r'|\d{4}-\d{2}-\d{2})',
    re.IGNORECASE
)


# ---------------------------------------------------------------------------
# Apple Notes access
#
# Notes' AppleScript `body` drops block-quote and indent formatting, so notes
# are read from Notes' local database instead. Each note body is a gzipped
# protobuf holding the plain text plus "attribute runs" that style it.
# ---------------------------------------------------------------------------

NOTES_DB = os.path.expanduser(
    '~/Library/Group Containers/group.com.apple.notes/NoteStore.sqlite')

# ParagraphStyle.style_type values used by Notes
STYLE_TITLE, STYLE_HEADING, STYLE_SUBHEADING, STYLE_MONOSPACED = 0, 1, 2, 4
STYLE_BULLET, STYLE_DASH, STYLE_NUMBERED, STYLE_CHECKLIST = 100, 101, 102, 103
LIST_STYLES = (STYLE_BULLET, STYLE_DASH, STYLE_NUMBERED, STYLE_CHECKLIST)

OBJECT_CHAR = '￼'  # placeholder for attachments (images, tables, tags)
INDENT_EM = 2
QUOTE_STYLE = 'border-left: 3px solid #ccc; padding-left: .8em; color: #555;'


def _db_connect():
    try:
        con = sqlite3.connect(f'file:{NOTES_DB}?mode=ro', uri=True)
        con.execute('SELECT 1 FROM ZICNOTEDATA LIMIT 1')  # fails here if access is denied
        return con
    except sqlite3.OperationalError as e:
        raise RuntimeError(
            f'cannot open {NOTES_DB} ({e}); grant Full Disk Access to '
            f'{sys.executable} in System Settings > Privacy & Security') from e


def get_note_list():
    """Return [(note_pk, title)] for notes in "Daily Archive" and its sub-folders."""
    with closing(_db_connect()) as con:
        rows = con.execute('''
            SELECT n.Z_PK, n.ZTITLE1
            FROM ZICCLOUDSYNCINGOBJECT n
            JOIN ZICCLOUDSYNCINGOBJECT f ON n.ZFOLDER = f.Z_PK
            LEFT JOIN ZICCLOUDSYNCINGOBJECT p ON f.ZPARENT = p.Z_PK
            WHERE (f.ZTITLE2 = 'Daily Archive' OR p.ZTITLE2 = 'Daily Archive')
              AND n.ZNOTEDATA IS NOT NULL
              AND COALESCE(n.ZMARKEDFORDELETION, 0) = 0
              AND COALESCE(n.ZISPASSWORDPROTECTED, 0) = 0
        ''').fetchall()
    if not rows:
        raise RuntimeError('no notes found in a "Daily Archive" folder')
    return [(pk, title or '') for pk, title in rows]


def get_note_body(note_pk):
    """Return the note as HTML: a flat sequence of <div>, <ul> and <ol> blocks."""
    with closing(_db_connect()) as con:
        row = con.execute(
            'SELECT ZDATA FROM ZICNOTEDATA WHERE ZNOTE = ?', (note_pk,)).fetchone()
    if not row or not row[0]:
        return ''
    text, runs = parse_note_data(row[0])
    return note_to_html(text, runs)


def _varint(buf, i):
    result = shift = 0
    while True:
        b = buf[i]
        i += 1
        result |= (b & 0x7f) << shift
        shift += 7
        if not b & 0x80:
            return result, i


def _pb_fields(buf):
    """Decode one protobuf message into a {field_number: [values]} dict."""
    out = {}
    i = 0
    while i < len(buf):
        key, i = _varint(buf, i)
        field, wire = key >> 3, key & 7
        if wire == 0:
            val, i = _varint(buf, i)
        elif wire == 2:
            n, i = _varint(buf, i)
            val, i = buf[i:i + n], i + n
        elif wire == 1:
            val, i = buf[i:i + 8], i + 8
        elif wire == 5:
            val, i = buf[i:i + 4], i + 4
        else:
            raise ValueError(f'unsupported protobuf wire type {wire}')
        out.setdefault(field, []).append(val)
    return out


def parse_note_data(data):
    """
    Decode a ZICNOTEDATA.ZDATA blob into (text, runs).
    Each run is a dict of attributes covering the next `length` UTF-16 units.
    """
    store = _pb_fields(gzip.decompress(data))
    note = _pb_fields(_pb_fields(store[2][0])[3][0])
    text = note[2][0].decode('utf-8')
    runs = []
    for raw in note.get(5, []):
        r = _pb_fields(raw)
        ps = _pb_fields(r[2][0]) if 2 in r else {}
        checklist = _pb_fields(ps[5][0]) if 5 in ps else {}
        runs.append({
            'length': r[1][0],
            'style': ps.get(1, [None])[0],
            'indent': ps.get(4, [0])[0],
            'quote': bool(ps.get(8, [0])[0]),
            'checked': bool(checklist.get(2, [0])[0]),
            'weight': r.get(5, [0])[0],  # 1 bold, 2 italic, 3 bold italic
            'underline': bool(r.get(6, [0])[0]),
            'strike': bool(r.get(7, [0])[0]),
            'link': r[9][0].decode('utf-8') if 9 in r else None,
        })
    return text, runs


def _paragraphs(text, runs):
    """
    Split styled text into paragraphs: [(paragraph_attrs, [(chunk, attrs)])].
    Notes stores a paragraph's style on the run holding its closing newline.
    """
    u16 = text.encode('utf-16-le')
    pos = 0
    paras, current = [], []
    for run in runs:
        chunk = u16[pos * 2:(pos + run['length']) * 2].decode('utf-16-le')
        pos += run['length']
        *closed, rest = chunk.split('\n')
        for piece in closed:
            current.append((piece, run))
            paras.append((run, current))
            current = []
        if rest:
            current.append((rest, run))
    if current:
        paras.append((current[-1][1], current))
    return paras


def _inline_html(chunks):
    # Merge neighbouring chunks that share formatting so tags aren't repeated
    merged = []
    for chunk, a in chunks:
        fmt = (a['weight'], a['underline'], a['strike'], a['link'])
        if merged and merged[-1][2] == fmt:
            merged[-1][0] += chunk
        else:
            merged.append([chunk, a, fmt])
    out = []
    for chunk, a, _ in merged:
        s = chunk.replace(OBJECT_CHAR, '')
        if not s:
            continue
        s = html.escape(s, quote=False).replace(' ', '<br>')
        if a['weight'] in (2, 3):
            s = f'<i>{s}</i>'
        if a['weight'] in (1, 3):
            s = f'<b>{s}</b>'
        if a['underline']:
            s = f'<u>{s}</u>'
        if a['strike']:
            s = f'<s>{s}</s>'
        if a['link']:
            s = f'<a href="{html.escape(a["link"])}">{s}</a>'
        out.append(s)
    return ''.join(out)


def _block_style(attrs, in_list=False):
    style = ''
    if attrs['indent'] and not in_list:  # list indent is shown by nesting
        style += f'margin-left: {attrs["indent"] * INDENT_EM}em; '
    if attrs['quote']:
        style += QUOTE_STYLE
    return f' style="{style.strip()}"' if style else ''


def _paragraph_html(attrs, inner):
    style = attrs['style']
    if style == STYLE_TITLE:
        inner = f'<b style="font-size: 1.4em">{inner}</b>'
    elif style == STYLE_HEADING:
        inner = f'<b style="font-size: 1.2em">{inner}</b>'
    elif style == STYLE_SUBHEADING:
        inner = f'<b>{inner}</b>'
    elif style == STYLE_MONOSPACED:
        inner = f'<tt>{inner}</tt>'
    return f'<div{_block_style(attrs)}>{inner or "<br>"}</div>'


def _list_html(items):
    """Render consecutive list paragraphs as one (possibly nested) list block."""
    out, stack = [], []
    for attrs, inner in items:
        level = attrs['indent']
        tag = 'ol' if attrs['style'] == STYLE_NUMBERED else 'ul'
        while len(stack) > level + 1:
            out.append(f'</li></{stack.pop()}>')
        if len(stack) == level + 1 and stack[-1] != tag:
            out.append(f'</li></{stack.pop()}>')
        if len(stack) == level + 1:
            out.append('</li>')
        while len(stack) < level + 1:
            cls = ' class="Apple-dash-list"' if attrs['style'] == STYLE_DASH else ''
            out.append(f'<{tag}{cls}>')
            stack.append(tag)
        if attrs['style'] == STYLE_CHECKLIST:
            inner = ('&#9745; ' if attrs['checked'] else '&#9744; ') + inner
        out.append(f'<li{_block_style(attrs, in_list=True)}>{inner}')
    while stack:
        out.append(f'</li></{stack.pop()}>')
    return ''.join(out)


def note_to_html(text, runs):
    blocks, list_items = [], []
    for attrs, chunks in _paragraphs(text, runs):
        inner = _inline_html(chunks)
        if attrs['style'] in LIST_STYLES:
            list_items.append((attrs, inner))
            continue
        if list_items:
            blocks.append(_list_html(list_items))
            list_items = []
        blocks.append(_paragraph_html(attrs, inner))
    if list_items:
        blocks.append(_list_html(list_items))
    return '\n'.join(blocks)


# ---------------------------------------------------------------------------
# HTML parsing: split note body into date-keyed sections
# ---------------------------------------------------------------------------

def _div_text(div_html):
    """Extract plain text from a single div's HTML."""
    inner = re.sub(r'^<div[^>]*>', '', div_html, count=1, flags=re.IGNORECASE)
    inner = re.sub(r'</div>\s*$', '', inner, flags=re.IGNORECASE)
    text = re.sub(r'<[^>]+>', '', inner)
    return html.unescape(text).strip()


def _split_top_level_elements(body):
    """
    Yield (raw_html_block) for each top-level element in the note body.
    Handles <div> (possibly with inline tags inside) and <ul>/<ol> blocks.
    Apple Notes HTML is a flat sequence of <div> and <ul>/<ol> blocks.
    """
    # Extract content between <body> and </body>
    m = re.search(r'<body[^>]*>(.*?)</body>', body, re.DOTALL | re.IGNORECASE)
    content = m.group(1) if m else body

    pos = 0
    block_re = re.compile(r'<(div|ul|ol)(?:\s[^>]*)?>', re.IGNORECASE)

    while pos < len(content):
        m = block_re.search(content, pos)
        if not m:
            break
        tag = m.group(1).lower()
        close_tag = f'</{tag}>'

        if tag == 'div':
            # Divs don't nest in note bodies: the first </div> closes it
            end = content.find(close_tag, m.end())
            block_end = end + len(close_tag)
        else:
            # Lists may nest: find the matching close tag
            end, depth = -1, 1
            for t in re.finditer(r'<(/?)(?:ul|ol)\b[^>]*>', content[m.end():], re.IGNORECASE):
                depth += -1 if t.group(1) else 1
                if depth == 0:
                    end = m.end() + t.start()
                    block_end = m.end() + t.end()
                    break
        if end == -1:
            pos = m.end()
            continue

        block = content[m.start(): block_end]
        yield block
        pos = block_end


def find_date_sections(note_body):
    """
    Return a list of dicts: {'date': str, 'blocks': [raw_html, ...]}
    Each section starts with the date-header div and includes all subsequent
    blocks up to (but not including) the next date-header.
    """
    sections = []
    current = None

    for block in _split_top_level_elements(note_body):
        # Only check div blocks for date headers
        if block.lstrip().lower().startswith('<div'):
            text = _div_text(block)
            if DATE_TEXT_RE.match(text):
                if current is not None:
                    sections.append(current)
                # Clean up the date text: remove trailing colon
                date_label = text.rstrip(':').strip()
                current = {'date': date_label, 'blocks': [block]}
                continue

        if current is not None:
            current['blocks'].append(block)

    if current is not None:
        sections.append(current)

    return sections


# ---------------------------------------------------------------------------
# Trim section to MAX_PLAIN_CHARS
# ---------------------------------------------------------------------------

def _plain_len(raw_html):
    return len(html.unescape(re.sub(r'<[^>]+>', '', raw_html)))


def trim_section(section, max_chars=MAX_PLAIN_CHARS):
    """Return section blocks trimmed so total plain-text chars <= max_chars."""
    total = 0
    kept = []
    for block in section['blocks']:
        plen = _plain_len(block)
        if total + plen > max_chars:
            if not kept:
                kept.append(block)  # always keep at least the date header
            break
        kept.append(block)
        total += plen
    return kept


# ---------------------------------------------------------------------------
# Render HTML email
# ---------------------------------------------------------------------------

def render_email_html(section, note_title, blocks):
    date_str = html.escape(section['date'])
    source = html.escape(note_title)
    now = datetime.now()
    today = f"{now.strftime('%B')} {now.day}, {now.year}"

    # Build the inner HTML from the blocks, skipping the date header div itself
    inner = '\n'.join(blocks[1:])  # first block is the date header

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<style>
  body {{
    font-family: Georgia, serif;
    max-width: 660px;
    margin: 36px auto;
    color: #222;
    line-height: 1.75;
    padding: 0 24px;
  }}
  h2 {{
    font-size: 1.25em;
    color: #444;
    font-weight: normal;
    border-bottom: 1px solid #ddd;
    padding-bottom: .4em;
    margin-bottom: .3em;
  }}
  .source {{
    font-size: .8em;
    color: #aaa;
    margin-bottom: 1.6em;
  }}
  div {{ margin: 0; padding: 0; }}
  ul, ol {{ margin: .5em 0 1em 1.5em; padding: 0; }}
  li {{ margin-bottom: .3em; }}
  footer {{
    margin-top: 2em;
    font-size: .75em;
    color: #bbb;
    border-top: 1px solid #eee;
    padding-top: 1em;
  }}
</style>
</head>
<body>
  <h2>{date_str}</h2>
  <div class="source">From: {source}</div>
  {inner}
  <footer>Daily Archive &middot; {today}</footer>
</body>
</html>"""


# ---------------------------------------------------------------------------
# Email sending
# ---------------------------------------------------------------------------

def send_email(subject, html_body, cfg):
    msg = MIMEMultipart('alternative')
    msg['Subject'] = subject
    msg['From'] = cfg['sender_email']
    msg['To'] = cfg['recipient_email']
    msg.attach(MIMEText(html_body, 'html'))
    with smtplib.SMTP_SSL('smtp.gmail.com', 465) as srv:
        srv.login(cfg['sender_email'], cfg['app_password'])
        srv.send_message(msg)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(dry_run=False):
    log.info('run start')

    if not os.path.exists(CONFIG_PATH):
        sys.exit(f'No config at {CONFIG_PATH} — run install.sh first')
    with open(CONFIG_PATH) as f:
        cfg = json.load(f)

    notes = get_note_list()
    if not notes:
        sys.exit('No notes found in Daily Archive folder')
    log.info('%d notes available', len(notes))

    # Exclude the non-monthly "Reading Notes" etc. by trying all notes shuffled
    random.shuffle(notes)
    for note_id, note_title in notes:
        body = get_note_body(note_id)
        sections = find_date_sections(body)
        if not sections:
            log.info('no date sections in "%s", skipping', note_title)
            continue

        section = random.choice(sections)
        blocks = trim_section(section)
        email_html = render_email_html(section, note_title, blocks)
        subject = f"Daily Note · {section['date']}"

        if dry_run:
            print(f"Subject: {subject}")
            print(f"Note: {note_title}  ({len(sections)} sections)")
            print(f"Section date: {section['date']}")
            print(f"Blocks kept: {len(blocks)}/{len(section['blocks'])}")
            print("--- HTML ---")
            print(email_html[:800])
            return

        send_email(subject, email_html, cfg)
        log.info('sent: %s', subject)
        print(f"Sent: {subject}")
        return

    sys.exit('No date sections found in any note in Daily Archive')


if __name__ == '__main__':
    dry_run = '--dry-run' in sys.argv
    try:
        main(dry_run=dry_run)
    except Exception as e:
        log.exception('fatal error: %s', e)
        raise
