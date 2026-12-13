#!/usr/bin/env python3
#lti-receiver.py

#URL example https://yourserver.com/cgi-bin/lti-receiver.py?file=/C1-writing-correction-LTI.html

import json
import os
import sys
import time
import random
import string
import traceback
import base64
import hashlib
import hmac
import urllib.parse
from urllib.parse import parse_qs, parse_qsl

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import tareas_store as store          # teachers' tasks (statement + rubric); optional
except ImportError:
    store = None

# ⚙️ GLOBAL CONFIGURATION
DEBUG = False
REDIRECT_URL = '/C1-writing-correction-LTI.html' # Default destination
SESSION_DIR = '/var/secure/lti_sessions'
# Seconds a session file lives without being used. aigrader.py renews it every time the student
# evaluates, so this is the longest a student can leave the activity untouched before the first
# correction (or between two of them) without losing the grade.
SESSION_TIMEOUT = 28800

# LTI Allowed origins
ALLOWED_ORIGINS = [
    'https://youropenedx.com',
    'https://studio.youropenedx.com'
]

# 🔐 LAUNCH SIGNATURE (OAuth 1.0 / HMAC-SHA1, the signature every LTI 1.1 launch carries)
# SIGNATURE_MODE: "off"     = do not check
#                 "log"     = check and write the result to the error log, accept the launch anyway (try this first)
#                 "enforce" = reject launches whose signature is missing or wrong
# SIGNATURE_ENFORCE_FOR: with "log", consumer keys whose launches ARE rejected when the signature is not valid
#                 (e.g. ['sakai_key'] once the log shows sig=ok for all its launches). Others are only logged.
SIGNATURE_MODE = 'log'
SIGNATURE_ENFORCE_FOR = []
ENV_FILE = '/var/secure/aigrader.env'
# consumer key  ->  name of the variable in ENV_FILE that holds its secret (same ones the graders use)
CONSUMER_SECRET_ENV = {
    'openedx_key': 'LTI_OPENEDX_SECRET',
    'moodle_key': 'LTI_MOODLE_SECRET',
    'sakai_key': 'LTI_SAKAI_SECRET',
}
# Public address used to sign, if the server cannot work it out (e.g. 'https://groq.cc.upv.es'). Empty = from the request.
PUBLIC_BASE_URL = ''
# Seconds of difference accepted between oauth_timestamp and the server clock.
SIGNATURE_MAX_SKEW = 900

# 🧑‍🏫 TEACHERS' CONFIGURATOR. Pages (file names) that only a teacher may open, always with a valid signature
# (whatever SIGNATURE_MODE says) and only once per launch (nonce), so a captured launch cannot be replayed.
CONFIG_PAGES = ['configurador.html']
# Pages that show a task chosen by the teacher. Verified launches to them are noted so the configurator can list
# the activities of the course and let the teacher assign a task to each.
TASK_PAGES = ['evaluador-generico.html']
NONCE_DIR = '/var/secure/lti_nonces'

if DEBUG:
    # (cgitb was removed in Python 3.13) Tracebacks go to the web server's error log, never to the browser.
    sys.excepthook = lambda t, e, tb: sys.stderr.write("".join(traceback.format_exception(t, e, tb)))

def ensure_session_dir():
    """Create directory and clean old files."""
    if not os.path.exists(SESSION_DIR):
        try:
            os.makedirs(SESSION_DIR, mode=0o700)
        except:
            pass
    
    # Garbage Collector (clean expired sessions)
    try:
        now = time.time()
        for f in os.listdir(SESSION_DIR):
            f_path = os.path.join(SESSION_DIR, f)
            if os.stat(f_path).st_mtime < (now - SESSION_TIMEOUT):
                os.remove(f_path)
    except:
        pass

def get_safe_redirect_url(params):
    """
    Makes URL only with HOST and file name,
    ignoring any path.
    """
    host = os.environ.get('HTTP_HOST') or os.environ.get('SERVER_NAME', 'localhost')
    
    requested_file = params.get('file', REDIRECT_URL)
    
    # Get only filename (basename) 
    # Gets rid of any / o ../
    safe_filename = os.path.basename(requested_file)
    
    # Clean URL: https://host/filename.html
    return f"https://{host}/{safe_filename}"

def generate_token():
    chars = string.ascii_letters + string.digits
    return ''.join(random.SystemRandom().choice(chars) for _ in range(32))

def save_session(token, lti_params, sig=None):
    ensure_session_dir()
    session_data = {
        'lti_params': lti_params,
        'sig': sig,          # result of the signature check; aigrader.py trusts custom_tarea only if it is 'ok'
        'created_at': int(time.time()),
        'expires_at': int(time.time()) + SESSION_TIMEOUT
    }
    try:
        session_file = os.path.join(SESSION_DIR, token + ".json")
        with open(session_file, 'w') as f:
            json.dump(session_data, f)
        os.chmod(session_file, 0o600)
        return True
    except:
        return False

MAX_POST_BYTES = 1_000_000
_RAW_BODY = None

def read_raw_body():
    """The POST body as text. stdin can only be read once, so it is kept for the signature check."""
    global _RAW_BODY
    if _RAW_BODY is None:
        try:
            length = min(int(os.environ.get('CONTENT_LENGTH') or 0), MAX_POST_BYTES)
        except ValueError:
            length = 0
        _RAW_BODY = sys.stdin.buffer.read(length).decode('utf-8', errors='replace') if length > 0 else ''
    return _RAW_BODY

def read_post_form():
    """Fields of an application/x-www-form-urlencoded POST (what an LTI launch sends), like cgi.FieldStorage did."""
    body = read_raw_body()
    return parse_qs(body) if body else {}

def get_all_params():
    query = parse_qs(os.environ['QUERY_STRING']) if os.environ.get('QUERY_STRING') else {}
    fields = dict(query)
    if os.environ.get('REQUEST_METHOD') == 'POST':
        # Same as cgi.FieldStorage: a key present in both the body and the URL gives a list (body first).
        for key, values in read_post_form().items():
            fields[key] = values + query.get(key, [])
    return {key: values[0] if len(values) == 1 else values for key, values in fields.items()}

def load_secrets():
    """{consumer key: secret} from ENV_FILE (only the variables named in CONSUMER_SECRET_ENV)."""
    values = {}
    try:
        with open(ENV_FILE, 'r') as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith('#') and '=' in line:
                    key, value = line.split('=', 1)
                    values[key.strip()] = value.strip().strip('"').strip("'")
    except OSError:
        pass
    return {ck: values.get(var) or os.environ.get(var, '') for ck, var in CONSUMER_SECRET_ENV.items()}

def _enc(value):
    return urllib.parse.quote(str(value), safe='~')

def launch_url():
    """URL the LMS signed: public scheme+host plus the path of the request (without the query string)."""
    path = (os.environ.get('REQUEST_URI') or '').split('?', 1)[0] or os.environ.get('SCRIPT_NAME', '')
    if PUBLIC_BASE_URL:
        return PUBLIC_BASE_URL.rstrip('/') + path
    proto = os.environ.get('HTTP_X_FORWARDED_PROTO', '').split(',')[0].strip().lower()
    scheme = proto or ('https' if os.environ.get('HTTPS', '').lower() in ('on', '1') else 'http')
    host = os.environ.get('HTTP_HOST') or os.environ.get('SERVER_NAME', 'localhost')
    return f"{scheme}://{host}{path}"

def check_launch_signature(secrets=None, now=None):
    """Returns (status, consumer_key). status: ok | unsigned | unknown_consumer | no_secret | bad_signature | bad_timestamp.

    The signature covers the method, the URL and EVERY parameter (the query string and the POST body, blank
    values included), so it also protects whatever the LMS sends in custom_* fields.
    """
    if os.environ.get('REQUEST_METHOD') != 'POST':
        return 'unsigned', None
    pairs = parse_qsl(read_raw_body(), keep_blank_values=True)
    pairs += parse_qsl(os.environ.get('QUERY_STRING', ''), keep_blank_values=True)
    fields = dict(pairs)
    provided = fields.get('oauth_signature')
    consumer = fields.get('oauth_consumer_key')
    if not provided or not consumer:
        return 'unsigned', consumer
    if fields.get('oauth_signature_method', 'HMAC-SHA1').upper() != 'HMAC-SHA1':
        return 'bad_signature', consumer
    if consumer not in CONSUMER_SECRET_ENV:
        return 'unknown_consumer', consumer
    secret = (secrets if secrets is not None else load_secrets()).get(consumer, '')
    if not secret:
        return 'no_secret', consumer
    try:
        if abs((now if now is not None else time.time()) - int(fields.get('oauth_timestamp', '0'))) > SIGNATURE_MAX_SKEW:
            return 'bad_timestamp', consumer
    except ValueError:
        return 'bad_timestamp', consumer
    encoded = sorted((_enc(k), _enc(v)) for k, v in pairs if k != 'oauth_signature')
    normalized = '&'.join(f"{k}={v}" for k, v in encoded)
    base = '&'.join(['POST', _enc(launch_url()), _enc(normalized)])
    key = (_enc(secret) + '&').encode('utf-8')
    expected = base64.b64encode(hmac.new(key, base.encode('utf-8'), hashlib.sha1).digest()).decode('ascii')
    return ('ok' if hmac.compare_digest(expected, provided) else 'bad_signature'), consumer

def log_launch(status, params):
    """One line for the monitoring/diagnosis, like aigrader.py's log_event. No names, e-mails or ids of people."""
    try:
        fields = [('sig', status), ('mode', SIGNATURE_MODE), ('consumer', params.get('oauth_consumer_key')),
                  ('lms', params.get('tool_consumer_instance_guid')), ('ctx', params.get('context_id')),
                  ('ctx_title', params.get('context_title')), ('link', params.get('resource_link_id')),
                  ('link_title', params.get('resource_link_title')),
                  ('role', 'instructor' if 'instructor' in str(params.get('roles', '')).lower() else None),
                  ('url', launch_url() if status == 'bad_signature' else None)]
        parts = ["[lti-ai-grader]", "event=lti_launch", "ts=" + time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                 "script=lti-receiver.py"]
        for key, value in fields:
            if value:
                parts.append(f"{key}=" + urllib.parse.quote(' '.join(str(value).split())[:300], safe="._-:/,"))
        sys.stderr.write(" ".join(parts) + "\n")
        sys.stderr.flush()
    except Exception:
        pass

def target_name(params):
    """File name of the page the launch is going to (the same one get_safe_redirect_url builds)."""
    return os.path.basename(str(params.get('file') or REDIRECT_URL))

def register_nonce(consumer, nonce):
    """True the first time a (consumer, nonce) is seen, False if it was already used (a replayed launch)."""
    if not nonce:
        return False
    try:
        os.makedirs(NONCE_DIR, mode=0o700, exist_ok=True)
        now = time.time()
        for name in os.listdir(NONCE_DIR):                       # forget the old ones: the timestamp check
            path = os.path.join(NONCE_DIR, name)                 # already rejects launches older than the skew
            if os.stat(path).st_mtime < now - 2 * SIGNATURE_MAX_SKEW:
                os.remove(path)
        name = hashlib.sha256(f"{consumer}\0{nonce}".encode('utf-8')).hexdigest()
        os.close(os.open(os.path.join(NONCE_DIR, name), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        return True
    except OSError:                                               # already used, or cannot protect: do not open
        return False

# Notices shown when a launch is refused. The receiver does not know the user's language, so each one is given
# in Spanish, English and Valencian at once (separated by <br>).
MESSAGES = {
    'signature': ("Firma LTI no válida. Abre la herramienta desde el curso.<br>"
                  "Invalid LTI signature. Open the tool from the course.<br>"
                  "Signatura LTI no vàlida. Obri l'eina des del curs."),
    'teachers': ("Esta herramienta es solo para el profesorado.<br>"
                 "This tool is for teachers only.<br>"
                 "Esta eina és només per al professorat."),
    'replay': ("Este acceso ya se había usado. Vuelve a abrir la herramienta desde el curso.<br>"
               "This launch was already used. Open the tool again from the course.<br>"
               "Este accés ja s'havia usat. Torna a obrir l'eina des del curs."),
}

def config_page_problem(sig_status, params):
    """None if this launch may open the configurator, else a short reason for the teacher."""
    if sig_status != 'ok':
        return MESSAGES['signature']
    if store is None or not store.is_teacher(params.get('roles')):
        return MESSAGES['teachers']
    if not register_nonce(params.get('oauth_consumer_key'), params.get('oauth_nonce')):
        return MESSAGES['replay']
    return None

def js_json(value):
    """JSON that is safe inside a <script> block (no </script>, no line separators)."""
    return (json.dumps(value, ensure_ascii=False).replace('<', '\\u003c').replace('>', '\\u003e')
            .replace('&', '\\u0026').replace('\u2028', '\\u2028').replace('\u2029', '\\u2029'))

def task_for_launch(params, sig_status):
    """What the student's browser may know about the task: its name and statement (NEVER the rubric).

    The task comes from `tarea=` in the launch or from the assignment the teacher made for this activity.
    Returns None if the launch is not verified (nothing is trusted then).
    """
    if store is None or sig_status != 'ok':
        return None
    name, task = store.find_task(params, sig_status)
    if not task:
        return {'name': name, 'missing': True}
    lang = task.get('lang', '')
    return {'name': name, 'enunciado': task.get('enunciado', ''), 'lang': lang if lang in store.LANGS else ''}

def note_activity(params, sig_status):
    """Remember that this activity opened the evaluator (verified launches to TASK_PAGES only)."""
    if store is None or sig_status != 'ok' or target_name(params) not in TASK_PAGES:
        return
    store.record_link(params.get('context_id'), params.get('resource_link_id'), params.get('resource_link_title'),
                      not store.is_teacher(params.get('roles')), params.get('custom_tarea'))

# Texts of the intermediate page shown for a moment while the session is created, in the three languages
STATUS_TEXT = {
    'es': {'lti': '✅ Sesión LTI creada', 'partial': '⚠️ Sesión parcial creada', 'standalone': '❌ Modo independiente',
           'loading': 'Cargando actividad...'},
    'en': {'lti': '✅ LTI session created', 'partial': '⚠️ Partial session created', 'standalone': '❌ Standalone mode',
           'loading': 'Loading activity...'},
    'va': {'lti': '✅ Sessió LTI creada', 'partial': '⚠️ Sessió parcial creada', 'standalone': '❌ Mode independent',
           'loading': 'Carregant activitat...'},
}

def page_language(task=None, accept_language=None):
    """es / en / va: the language the teacher chose for the evaluation, else the browser's (Accept-Language), else en."""
    if isinstance(task, dict) and task.get('lang') in STATUS_TEXT:
        return task['lang']
    if accept_language is None:
        accept_language = os.environ.get('HTTP_ACCEPT_LANGUAGE', '')
    for part in accept_language.split(','):
        code = part.split(';')[0].strip().lower().split('-')[0]
        if code == 'ca':
            code = 'va'
        if code in STATUS_TEXT:
            return code
    return 'en'

def send_headers(allowed_origin, status=None):
    if status:
        print(f"Status: {status}")
    print("Content-Type: text/html; charset=utf-8")
    print(f"Access-Control-Allow-Origin: {allowed_origin}")
    print("Access-Control-Allow-Methods: GET, POST, OPTIONS")
    print("Access-Control-Allow-Headers: Content-Type")
    print("Access-Control-Allow-Credentials: true")
    print()

def reject(allowed_origin, message):
    send_headers(allowed_origin, "403 Forbidden")
    print(f"<html><body><h1>403 Forbidden</h1><p>{message}</p></body></html>")

def validate_origin():
    referer = os.environ.get('HTTP_REFERER', '')
    origin = os.environ.get('HTTP_ORIGIN', '')
    method = os.environ.get('REQUEST_METHOD', 'GET')
    if method == 'GET' and not referer and not origin:
        return True
    for allowed in ALLOWED_ORIGINS:
        if referer.startswith(allowed) or origin == allowed:
            return True
    return False

def validate_lti(params):
    required = ['lis_outcome_service_url', 'lis_result_sourcedid']
    found = [p for p in required if p in params and params[p]]
    return {'is_valid': len(found) >= 2, 'found': found, 'total': len(params)}

def main():
    params = get_all_params()
    redirect_target = get_safe_redirect_url(params)

    origin_header = os.environ.get('HTTP_ORIGIN', '')
    allowed_origin = origin_header if origin_header in ALLOWED_ORIGINS else '*'

    method = os.environ.get('REQUEST_METHOD', 'GET')
    if method == 'OPTIONS':
        send_headers(allowed_origin)
        return

    if method == 'POST' and not validate_origin():
        return reject(allowed_origin, "")

    # Debug info 
    referer = os.environ.get('HTTP_REFERER', 'No disponible')
    remote_addr = os.environ.get('REMOTE_ADDR', 'No disponible')

    # Info page if no parameters
    if method == 'GET' and not os.environ.get('QUERY_STRING'):
        send_headers(allowed_origin)
        print(f"<!DOCTYPE html><html><head><title>Activo</title></head><body><h1>✅ Receptor LTI Activo</h1><p>Destino: {redirect_target}</p></body></html>")
        return

    sig_status = None
    is_config_page = method == 'POST' and target_name(params) in CONFIG_PAGES
    if method == 'POST' and (SIGNATURE_MODE != 'off' or is_config_page):
        sig_status, _ = check_launch_signature()
        log_launch(sig_status, params)
        enforced = SIGNATURE_MODE == 'enforce' or params.get('oauth_consumer_key') in SIGNATURE_ENFORCE_FOR
        if enforced and sig_status != 'ok':
            return reject(allowed_origin, "Invalid LTI signature.")
        if is_config_page:
            problem = config_page_problem(sig_status, params)
            if problem:
                return reject(allowed_origin, problem)

    send_headers(allowed_origin)

    validation = validate_lti(params)
    token = generate_token()
    
    if validation['is_valid']:
        save_session(token, params, sig_status)
        status_class, status_key, delay, mode = 'success', 'lti', 1500, 'lti'
    elif validation['total'] > 0:
        save_session(token, params, sig_status)
        status_class, status_key, delay, mode = 'warning', 'partial', 2000, 'partial'
    else:
        status_class, status_key, delay, mode = 'error', 'standalone', 2000, 'standalone'
        token = None

    debug_css = "" if DEBUG else ".origin-debug { display: none; }"
    task = task_for_launch(params, sig_status) if token else None
    task_js = js_json(task)
    texts = STATUS_TEXT[page_language(task)]
    msg = texts[status_key]
    html_lang = {'va': 'ca'}.get(page_language(task), page_language(task))
    if token:
        note_activity(params, sig_status)

    print(f"""<!DOCTYPE html>
<html lang="{html_lang}">
<head>
    <meta charset="utf-8">
    <style>
        body {{ font-family: Arial; padding: 20px; text-align: center; background: #f5f5f5; }}
        .status-box {{ background: white; padding: 20px; border-radius: 5px; max-width: 600px; margin: 0 auto; box-shadow: 0 2px 5px rgba(0,0,0,0.1); }}
        .success {{ color: #28a745; }} .warning {{ color: #ffc107; }} .error {{ color: #dc3545; }}
        .origin-debug {{ background: #eee; padding: 10px; margin-top: 20px; text-align: left; font-size: 11px; }}
        {debug_css}
    </style>
</head>
<body>
    <div class="status-box">
        <h2 class="{status_class}">{msg}</h2>
        <p>{texts['loading']}</p>
        <div class="origin-debug">Ref: {referer} | IP: {remote_addr}</div>
    </div>

    <script>
        const sessionData = {{
            token: {json.dumps(token)},
            mode: {json.dumps(mode)},
            target: {json.dumps(redirect_target)},
            task: {task_js}
        }};

        if (sessionData.token) {{
            localStorage.setItem('lti_session_token', sessionData.token);
            sessionStorage.setItem('lti_session_token', sessionData.token);
        }}
        // Statement of the task for this launch (never the rubric); one entry per session token, this tab only.
        if (sessionData.token && sessionData.task) {{
            sessionStorage.setItem('lti_task_' + sessionData.token, JSON.stringify(sessionData.task));
        }}
        localStorage.setItem('lti_mode', sessionData.mode);
        
        setTimeout(() => {{
            try {{
                const url = new URL(sessionData.target);
                if (sessionData.token) url.searchParams.set('token', sessionData.token);
                url.searchParams.set('mode', sessionData.mode);
                window.location.href = url.toString();
            }} catch(e) {{
                window.location.href = sessionData.target + "?mode=" + sessionData.mode + (sessionData.token ? "&token=" + sessionData.token : "");
            }}
        }}, {delay});
    </script>
</body>
</html>""")

if __name__ == "__main__":

    main()
