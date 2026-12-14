"""Store of the tasks (statement + rubric) that teachers write in the configurator, and of the activities that use them.

Everything lives in TAREAS_DIR (outside the web root, never in git):
  <hash>.json    one task: its statement and rubric
  <hash>.links   the activities of ONE course that have opened the generic evaluator (resource_link_id, title,
                 last time, student launches) and, if the teacher assigned one, the task that each one uses

A task belongs to a course: its key is (context_id, name), where context_id comes from a launch whose OAuth signature
was verified, so a teacher of one course can neither read nor overwrite the tasks of another. An activity is
identified by its resource_link_id (Sakai: content:N), which is unique per link and does not change when the teacher
renames the link or the task. A launch may also name the task directly with the custom parameter `tarea=`; that wins.

Used by lti-receiver.py (statement for the student), aigrader.py (rubric for the AI call, server side only) and
lti-tareas.py (the configurator's API). Python standard library only.
"""
import contextlib
import hashlib
import json
import os
import re
import tempfile
import time

try:
    import fcntl
except ImportError:          # not on Linux: no locking, a lost update is harmless here
    fcntl = None

TAREAS_DIR = '/var/secure/tareas'
SESSION_DIR = '/var/secure/lti_sessions'

NAME_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$')
MAX_ENUNCIADO = 20000
MAX_RUBRICA = 40000
MAX_LINKS_PER_COURSE = 500
# Language of the student's page for the task: '' = the browser's language.
LANGS = ('', 'es', 'en', 'va')

TEACHER_ROLES = ('instructor', 'administrator', 'contentdeveloper', 'teachingassistant')


def valid_name(name):
    return isinstance(name, str) and bool(NAME_RE.match(name))


def _hash(*parts):
    # File names are hashes: nothing the teacher (or the LMS) sends can become part of a path.
    return hashlib.sha256("\0".join(str(p) for p in parts).encode('utf-8')).hexdigest()[:40]


def _path(context_id, name, base=None):
    return os.path.join(base or TAREAS_DIR, _hash(context_id, name) + '.json')


def _links_path(context_id, base=None):
    return os.path.join(base or TAREAS_DIR, _hash('links', context_id) + '.links')


def _atomic_write(path, data):
    folder = os.path.dirname(path)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix='.tmp-')
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)               # atomic: a reader never sees half a file


@contextlib.contextmanager
def _locked(path):
    """Exclusive lock while a .links file is read-modified-written (many students may launch at once)."""
    lock = None
    try:
        if fcntl is not None:
            os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
            lock = open(path + '.lock', 'a')
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield
    finally:
        if lock is not None:
            lock.close()


# ---------------------------------------------------------------- tasks

def load(context_id, name, base=None):
    """The task dict, or None if it does not exist (or the name is not valid)."""
    if not context_id or not valid_name(name):
        return None
    try:
        with open(_path(context_id, name, base), 'r', encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get('context_id') != context_id or data.get('name') != name:
        return None
    return data


def save(context_id, name, enunciado, rubrica, base=None, context_title=None, lang=''):
    """Create or replace a task. Returns (True, None) or (False, reason)."""
    if not context_id:
        return False, 'no_context'
    if not valid_name(name):
        return False, 'bad_name'
    enunciado, rubrica = str(enunciado or ''), str(rubrica or '')
    lang = lang or ''
    if lang not in LANGS:
        return False, 'bad_lang'
    if len(enunciado) > MAX_ENUNCIADO:
        return False, 'enunciado_too_long'
    if len(rubrica) > MAX_RUBRICA:
        return False, 'rubrica_too_long'
    try:
        _atomic_write(_path(context_id, name, base),
                      {'context_id': context_id, 'context_title': context_title or '', 'name': name,
                       'enunciado': enunciado, 'rubrica': rubrica, 'lang': lang, 'updated': int(time.time())})
        return True, None
    except OSError:
        return False, 'write_error'


def delete(context_id, name, base=None):
    """Delete a task. The activities that were assigned to it become unassigned."""
    if not context_id or not valid_name(name):
        return False
    try:
        os.remove(_path(context_id, name, base))
    except OSError:
        return False
    path = _links_path(context_id, base)
    try:
        with _locked(path):
            links = _read_links(path)
            changed = False
            for entry in links.values():
                if entry.get('tarea') == name:
                    entry.pop('tarea', None)
                    changed = True
            if changed:
                _atomic_write(path, links)
    except OSError:
        pass
    return True


def list_for_context(context_id, base=None):
    """[{name, updated, activities, ...}] of the tasks of ONE course, by name."""
    folder = base or TAREAS_DIR
    try:
        names = os.listdir(folder)
    except OSError:
        return []
    found = []
    for fname in names:
        if not fname.endswith('.json') or fname.startswith('.'):
            continue
        try:
            with open(os.path.join(folder, fname), 'r', encoding='utf-8') as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get('context_id') == context_id and valid_name(data.get('name')):
            found.append({'name': data['name'], 'updated': data.get('updated', 0),
                          'activities': len(usage(context_id, data['name'], base)),
                          'lang': data.get('lang', '') if data.get('lang', '') in LANGS else '',
                          'enunciado_chars': len(data.get('enunciado', '')),
                          'rubrica_chars': len(data.get('rubrica', ''))})
    return sorted(found, key=lambda t: t['name'].lower())


# ---------------------------------------------------------------- activities (links)

def _read_links(path):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def record_link(context_id, link_id, link_title, student, tarea_param=None, base=None, now=None):
    """Note that the activity `link_id` of the course has opened the evaluator.

    `student` counts the launches of students. `tarea_param` is the task named in the launch (custom_tarea), if any.
    The assignment made by the teacher is kept. Best effort: errors are ignored.
    """
    if not context_id or not link_id:
        return
    link_id = str(link_id)[:200]
    path = _links_path(context_id, base)
    try:
        with _locked(path):
            links = _read_links(path)
            if link_id not in links and len(links) >= MAX_LINKS_PER_COURSE:
                return
            entry = links.get(link_id, {})
            entry['title'] = str(link_title or '')[:200]
            entry['last'] = int(now or time.time())
            entry['n'] = int(entry.get('n', 0)) + (1 if student else 0)
            if valid_name(tarea_param):
                entry['param'] = tarea_param
            links[link_id] = entry
            _atomic_write(path, links)
    except OSError:
        pass


def links(context_id, base=None):
    """[{link, title, last, n, tarea, param}] of the activities seen in the course, most recent first."""
    if not context_id:
        return []
    rows = [{'link': k, 'title': v.get('title', ''), 'last': v.get('last', 0), 'n': v.get('n', 0),
             'tarea': v.get('tarea'), 'param': v.get('param')}
            for k, v in _read_links(_links_path(context_id, base)).items()]
    return sorted(rows, key=lambda r: r['last'], reverse=True)


def assign(context_id, link_id, name, base=None):
    """The teacher says which task an activity uses (name=None: none). Returns (True, None) or (False, reason)."""
    if not context_id:
        return False, 'no_context'
    if name is not None and load(context_id, name, base) is None:
        return False, 'not_found'
    path = _links_path(context_id, base)
    try:
        with _locked(path):
            data = _read_links(path)
            if str(link_id) not in data:
                return False, 'unknown_link'
            if name is None:
                data[str(link_id)].pop('tarea', None)
            else:
                data[str(link_id)]['tarea'] = name
            _atomic_write(path, data)
        return True, None
    except OSError:
        return False, 'write_error'


def forget_link(context_id, link_id, base=None):
    """The teacher removes an activity from the course's list (e.g. it was deleted in the LMS).

    Only the entry and its assignment go; the evaluations are untouched. If the activity still exists and is opened
    again it is listed again, with nothing assigned. Returns True if it was there.
    """
    if not context_id:
        return False
    path = _links_path(context_id, base)
    try:
        with _locked(path):
            data = _read_links(path)
            if str(link_id) not in data:
                return False
            del data[str(link_id)]
            _atomic_write(path, data)
        return True
    except OSError:
        return False


def usage(context_id, name, base=None):
    """The activities that use the task (assigned by the teacher or naming it in the launch), most recent first."""
    return [r for r in links(context_id, base) if name in (r['tarea'], r['param'])]


# ---------------------------------------------------------------- which task a launch uses

def find_task(params, sig, base=None):
    """(name, task) for a launch. `name` is None if the launch names none and none is assigned to its activity;
    `task` is None if that task does not exist. Only a launch whose OAuth signature was verified (sig == 'ok') gets
    anything, because the course and the parameters are trusted only then.

    Priority: custom parameter tarea=  >  assignment made by the teacher for this activity (resource_link_id).
    """
    if sig != 'ok' or not isinstance(params, dict):
        return None, None
    context_id = params.get('context_id')
    name = params.get('custom_tarea')
    if not (isinstance(name, str) and name):
        row = next((r for r in links(context_id, base) if r['link'] == str(params.get('resource_link_id'))), None)
        name = row['tarea'] if row else None
    if not name:
        return None, None
    return name, load(context_id, name, base)


# ---------------------------------------------------------------- roles and sessions

def is_teacher(roles):
    """True if the roles string of a launch has a teaching role (Sakai sends URIs ending in #Instructor)."""
    text = str(roles or '').lower()
    return any(role in text for role in TEACHER_ROLES)


def read_session(token, session_dir=None, renew=False):
    """The session saved by lti-receiver.py as a dict, or None. The token cannot point outside the folder."""
    if not token or not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9]{1,64}', token):
        return None
    path = os.path.join(session_dir or SESSION_DIR, token + '.json')
    try:
        with open(path, 'r') as f:
            data = json.load(f)
        if renew:
            os.utime(path, None)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None
