"""Sıra Kimde: who has the next move in an open task, and the contact events that mark it.

A task with a `contact`, or one that waits, is on one of two lists: `mine` and `theirs`. A contact
event carries an address, a direction and a time, never a message. It touches `last_contact_at` and
`last_contact_from` of the open tasks with that `contact_ref`; it opens, moves and closes none.
"""
from datetime import date, datetime, timezone
import hashlib
import json
import os
import re

from beyin_v3 import CLOSED_TASK_STATUSES, RETIRED_STATUSES, RevisionConflict, _list_title, _status_word
from beyin_v3_triage import _parse_timestamp, _strip_terminal_controls

try:
    from beyin_v3_files import write_file
except ImportError:  # no beyin_v3_files.py beside this file (interrupted update, rollback)
    def write_file(path, data, **_):
        from beyin_v3_update import atomic
        atomic(path, data)

# As _status_word folds them; the Turkish words come from hand-written notes.
WAITING_STATUSES = frozenset(('waiting', 'bekliyor', 'beklemede'))
EVENT_FIELDS = {'ref', 'from', 'at', 'event_id'}
SEEN_FILE = 'temas.json'
SEEN_LIMIT = 500


def ref_key(value):
    """The address as it is compared: mail without case, phone without separators. None if it is neither."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if value[:7].lower() == 'mailto:':
        mail = value[7:].lower()
        return 'mailto:' + mail if len(mail) <= 254 and re.fullmatch(r'[^\s@<>?,;]+@[^\s@<>?,;]+', mail) else None
    if value[:4].lower() == 'tel:':
        phone = re.sub(r'[\s().-]', '', value[4:])
        return 'tel:' + phone if re.fullmatch(r'\+[1-9][0-9]{6,14}', phone) else None
    return None


def check_ref(value):
    if ref_key(value) is None:
        raise ValueError('contact_ref must be mailto:name@example.com or tel:+ with the country code')


def side(record):
    """'mine', 'theirs', or None for a task on neither list."""
    status, contact = _status_word(record), record.get('contact')
    if status in WAITING_STATUSES:
        return 'theirs'
    if status in CLOSED_TASK_STATUSES | RETIRED_STATUSES or not isinstance(contact, str) or not contact.strip():
        return None
    return 'mine'


def _day(value):
    stamp = _parse_timestamp(value)
    return None if stamp is None else datetime.fromtimestamp(stamp).date()


def turn(record):
    """The fields of one list row. `since_from` says which date `days` counts from: a waiting task
    without a readable `waiting_since` is only known to be untouched since `updated_at`."""
    theirs = side(record) == 'theirs'
    since_from, since = next(((field, day) for field in (('waiting_since', 'updated_at') if theirs else ('updated_at',))
                              if (day := _day(record.get(field))) is not None), (None, None))
    contacted, waiting = _day(record.get('last_contact_at')), _day(record.get('waiting_since'))
    seen = _parse_timestamp(record.get('contact_seen_at'))
    return {
        'contact': record['contact'].strip() if isinstance(record.get('contact'), str) else None,
        'next_action': record['next_action'] if isinstance(record.get('next_action'), str) else None,
        'since': since.isoformat() if since else None, 'since_from': since_from,
        'days': max(0, (date.today() - since).days) if since else None,
        # waiting_since is a day: a contact on that day counts, unless contact_seen_at says it came before the wait.
        'new_contact': (theirs and record.get('last_contact_from') == 'them' and contacted is not None
                        and (seen is None or _parse_timestamp(record['last_contact_at']) > seen)
                        and (waiting is None or contacted >= waiting)),
    }


def sira(store):
    """Both lists, from what `context` may show; the longest wait first, undated last."""
    records = store._records()
    superseded = store._superseded_ids(records)
    eligible, _ = store._eligible('internal', records=[
        record for record in records if record.get('kind') == 'task' and record['id'] not in superseded and side(record)])
    result = {'mine': [], 'theirs': []}
    for record in eligible:
        result[side(record)].append({
            'id': record['id'], 'revision': record['revision'], 'source': record['source'],
            'title': _list_title(record), **turn(record)})
    for rows in result.values():
        rows.sort(key=lambda row: (not row['new_contact'], row['days'] is None, -(row['days'] or 0), row['id']))
    return result


def format_human(result):
    lines = []
    for name, heading in (('mine', 'Sıra sende'), ('theirs', 'Sıra onda')):
        rows = result[name]
        lines.append(f'{heading} ({len(rows)})')
        for row in rows:
            days = row['days']
            if days is None:
                age = 'tarihsiz'
            elif row['since_from'] == 'waiting_since':
                age = f'{days} gündür bekliyor' if days else 'bugün beklemeye başladı'
            else:
                age = 'son güncelleme ' + (f'{days} gün önce' if days else 'bugün')
            parts = [row['contact'], row['title'], age, row['next_action'], 'yeni temas var' if row['new_contact'] else None]
            lines.append('- ' + ' · '.join(_strip_terminal_controls(' '.join(part.split())) for part in parts if part))
    return '\n'.join(lines)


def check_event(event):
    """(address key, sender, moment, event hash) of a valid event; an error never repeats a value."""
    if not isinstance(event, dict) or set(event) != EVENT_FIELDS:
        raise ValueError('contact event takes exactly ref, from, at and event_id')
    key = ref_key(event['ref'])
    if key is None:
        raise ValueError('ref must be mailto:name@example.com or tel:+ with the country code')
    if event['from'] not in ('them', 'me'):
        raise ValueError('from must be them or me')
    if not isinstance(event['event_id'], str) or not 0 < len(event['event_id'].strip()) <= 200:
        raise ValueError('event_id must be text of 1 to 200 characters')
    try:
        moment = datetime.fromisoformat(event['at'])
        if moment.tzinfo is None:
            raise ValueError
        moment = moment.astimezone()
    except (TypeError, ValueError, OverflowError, OSError):
        raise ValueError('at must be an ISO 8601 time with a time zone') from None
    # A clock ahead of this one must not make every later event look old.
    moment = min(moment, datetime.now(timezone.utc).astimezone())
    return key, event['from'], moment, hashlib.sha256(event['event_id'].strip().encode('utf-8', 'surrogatepass')).hexdigest()


def _open_with(engine, source, key):
    """The header of an open note with this address, else None. The address is read from the note: the
    index does not hold it."""
    from beyin_v3_sync import parse
    try:
        raw = engine._path(source, existing=True).read_bytes()
        metadata = parse(raw.decode('utf-8'))[0] if b'contact_ref' in raw else {}
    except (ValueError, OSError, RecursionError):
        return None  # unreadable, or moved or redirected since the last sync
    if ref_key(metadata.get('contact_ref')) == key and _status_word(metadata) not in CLOSED_TASK_STATUSES | RETIRED_STATUSES:
        return metadata
    return None


def _matches(engine, key):
    """(id, revision, time of the last contact) of every open task with this address."""
    with engine.store._connect() as db:
        rows = db.execute("SELECT id, json_extract(payload, '$.source'), json_extract(payload, '$.revision') FROM records "
                          "WHERE json_extract(payload, '$.kind')='task' ORDER BY id").fetchall()
    found = []
    for ident, source, revision in rows:
        metadata = _open_with(engine, source, key)
        if metadata:
            found.append((ident, revision, _parse_timestamp(metadata.get('last_contact_at'))))
    return found


def _unsynced(engine, key):
    """True if a note the index does not know yet is an open task with this address. Known names are not
    opened, nor what the sync scan leaves out by name."""
    from beyin_v3_hygiene import sensitive_excluded
    from beyin_v3_index import exclusions, prune, root_keys
    from beyin_v3_source_paths import scan_skips_dir, scan_skips_file, stamped_copy
    excluded, report = exclusions(engine.state, engine.root)
    with engine.store._connect() as db:
        known = {source for source, in db.execute('SELECT source FROM markdown_sources')}
    for directory, dirs, files in os.walk(engine.root):
        if directory != str(engine.root) and ('.git' in dirs or '.git' in files):
            dirs.clear()  # another repository, as in the sync scan
            continue
        dirs[:] = prune(engine.root, directory, [name for name in dirs if not scan_skips_dir(name, sensitive_excluded)],
                        excluded, report, root_keys(report))
        prefix = os.path.relpath(directory, engine.root).replace(os.sep, '/') + '/'
        for name in files:
            source = (prefix + name).removeprefix('./')
            if source not in known and not scan_skips_file(name) and not stamped_copy(name):
                if (_open_with(engine, source, key) or {}).get('kind') == 'task':
                    return True
    return False


def temas(engine, event):
    """Record one contact. Without a matching task nothing is written anywhere.

    A task that can never take it (`refused`) or cannot now (raised) does not hold back the others."""
    key, sender, moment, digest = check_event(event)
    if _unsynced(engine, key):
        engine.sync()
    found = _matches(engine, key)
    if not found:
        return {'status': 'ok', 'matched': 0}
    path = engine.state / SEEN_FILE
    try:
        seen = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        seen = []
    refused, gone = False, None
    if digest not in seen:
        for attempt in range(3):
            busy = None
            for ident, revision, last in _matches(engine, key):
                if last is None or last < moment.timestamp():
                    try:
                        engine.update_task(ident, revision, {'last_contact_at': moment.isoformat(), 'last_contact_from': sender},
                                           contact=True)
                    except (ValueError, OSError) as exc:
                        if isinstance(exc, FileNotFoundError) or str(exc).startswith(('source missing', 'task not found')):
                            gone = exc  # deleted, or a file-sync service is replacing it
                        elif isinstance(exc, (RevisionConflict, OSError)):  # a hand edit since the last sync, or another writer
                            busy = exc
                        else:  # this note cannot be rewritten: a retry would end the same way
                            refused = True
            if not busy:
                break
            if attempt == 2:
                raise busy
            engine.sync()
        if gone:
            raise gone  # the event comes again; a deleted task matches no more then
        write_file(path, json.dumps([*seen, digest][-SEEN_LIMIT:]).encode('utf-8'), mode=0o600)
    return {'status': 'refused' if refused else 'ok', 'matched': len(found)}
