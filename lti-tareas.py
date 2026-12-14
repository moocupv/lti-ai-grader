#!/usr/bin/env python3
# lti-tareas.py  -  API of the teachers' configurator (configurador.html).
#
# POST (JSON):  {"action": "list" | "get" | "save" | "delete" | "links" | "assign" | "forget", "token": "<session>",
#                "name": "...", "enunciado": "...", "rubrica": "...", "lang": "" | "es" | "en" | "va", "link": "content:N"}
#   links   the activities of the course that have opened the evaluator (and the task assigned to each one)
#   assign  {"link": "content:N", "name": "task" | null}  says which task an activity uses
#   forget  {"link": "content:N"}  removes an activity from the list (and its assignment)
#
# Who may use it: only a session created by lti-receiver.py from a launch whose OAuth signature was
# verified ("sig": "ok") and whose role is a teaching role. The course always comes from that session,
# never from the request, so a teacher can only touch the tasks of the course the LMS signed.
import json
import os
import sys
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tareas_store as store

MAX_BODY = 200_000


def log_event(event, **fields):
    try:
        parts = ["[lti-ai-grader]", f"event={event}", "ts=" + time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                 "script=lti-tareas.py"]
        for key, value in fields.items():
            if value not in (None, ""):
                parts.append(f"{key}=" + urllib.parse.quote(" ".join(str(value).split())[:300], safe="._-:/,"))
        sys.stderr.write(" ".join(parts) + "\n")
        sys.stderr.flush()
    except Exception:
        pass


def reply(payload, status=200):
    sys.stdout.write(f"Status: {status}\n" if status != 200 else "")
    sys.stdout.write("Content-Type: application/json; charset=utf-8\nCache-Control: no-store\n\n")
    sys.stdout.write(json.dumps(payload, ensure_ascii=False))
    sys.stdout.flush()


def handle(data, session_dir=None, tareas_dir=None):
    """Pure function used by main() and by the tests. Returns (status, payload)."""
    session = store.read_session(data.get('token'), session_dir, renew=True)
    params = (session or {}).get('lti_params') or {}
    ctx = params.get('context_id')
    ctx_log = {'ctx': ctx, 'consumer': params.get('oauth_consumer_key')}
    if not session or not ctx:
        return 401, {'success': False, 'error': 'no_session'}
    if session.get('sig') != 'ok':
        log_event("task_denied", reason="not_verified", **ctx_log)
        return 403, {'success': False, 'error': 'not_verified'}
    if not store.is_teacher(params.get('roles')):
        log_event("task_denied", reason="not_teacher", **ctx_log)
        return 403, {'success': False, 'error': 'not_teacher'}

    action, name = data.get('action'), data.get('name')
    if action == 'list':
        return 200, {'success': True, 'context_title': params.get('context_title', ''),
                      'tareas': store.list_for_context(ctx, tareas_dir)}
    if action == 'get':
        task = store.load(ctx, name, tareas_dir)
        if not task:
            return 404, {'success': False, 'error': 'not_found'}
        return 200, {'success': True, 'name': name, 'enunciado': task.get('enunciado', ''),
                     'rubrica': task.get('rubrica', ''), 'lang': task.get('lang', ''), 'usage': store.usage(ctx, name, tareas_dir)}
    if action == 'save':
        ok, reason = store.save(ctx, name, data.get('enunciado'), data.get('rubrica'), tareas_dir,
                                context_title=params.get('context_title'), lang=data.get('lang') or '')
        if not ok:
            return 400, {'success': False, 'error': reason}
        log_event("task_saved", name=name, **ctx_log)          # never the texts
        return 200, {'success': True}
    if action == 'links':
        return 200, {'success': True, 'links': store.links(ctx, tareas_dir)}
    if action == 'assign':
        target = data.get('name') or None
        ok, reason = store.assign(ctx, data.get('link'), target, tareas_dir)
        if not ok:
            return (404 if reason in ('not_found', 'unknown_link') else 400), {'success': False, 'error': reason}
        log_event("task_assigned", name=target, link=data.get('link'), **ctx_log)
        return 200, {'success': True}
    if action == 'forget':
        if not store.forget_link(ctx, data.get('link'), tareas_dir):
            return 404, {'success': False, 'error': 'unknown_link'}
        log_event("link_forgotten", link=data.get('link'), **ctx_log)
        return 200, {'success': True}
    if action == 'delete':
        if not store.delete(ctx, name, tareas_dir):
            return 404, {'success': False, 'error': 'not_found'}
        log_event("task_deleted", name=name, **ctx_log)
        return 200, {'success': True}
    return 400, {'success': False, 'error': 'bad_action'}


def main():
    if os.environ.get('REQUEST_METHOD') != 'POST':
        return reply({'success': False, 'error': 'post_only'}, 405)
    try:
        length = min(int(os.environ.get('CONTENT_LENGTH') or 0), MAX_BODY)
        data = json.loads(sys.stdin.read(length) or '{}')
        if not isinstance(data, dict):
            raise ValueError
    except ValueError:
        return reply({'success': False, 'error': 'bad_request'}, 400)
    status, payload = handle(data)
    reply(payload, status)


if __name__ == "__main__":
    main()
