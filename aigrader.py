#!/usr/bin/python3
# -*- coding: utf-8 -*-

import json
import socket
import sys
import os
import time
import traceback
import urllib.request
import urllib.parse
import urllib.error
import re
import hashlib
import hmac
import base64
import uuid
import io
from urllib.parse import urlparse
from xml.sax.saxutils import escape as xml_escape

# Enforce UTF-8 to prevent formatting errors with long rubrics.
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8')

def setup_environment(debug_mode):
    if debug_mode:
        # (cgitb was removed in Python 3.13) Tracebacks go to the web server's error log, never to the browser.
        sys.excepthook = lambda t, e, tb: sys.stderr.write("".join(traceback.format_exception(t, e, tb)))
    else:
        sys.tracebacklimit = 0

def log_debug(message, config):
    if config.get("DEBUG"):
        sys.stderr.write(f"[DEBUG] {message}\n")

def _clean_for_log(text):
    """Single line, no secrets (API keys in URLs, bearer tokens)."""
    text = re.sub(r"(?i)\b(key|api_key|token|access_token)=[^&\s\"']+", r"\1=***", str(text))
    text = re.sub(r"(?i)bearer\s+\S+", "Bearer ***", text)
    return re.sub(r"\s+", " ", text).strip()

# Where the request comes from (course and activity in the LMS). Filled once the LTI session is read; every
# line written afterwards carries it. Only identifiers of the course/activity: never names or e-mails of
# people and never the student's text.
_LOG_CONTEXT = {}
_LOG_CONTEXT_FIELDS = (("consumer", "oauth_consumer_key"), ("lms", "tool_consumer_instance_guid"),
                       ("ctx", "context_id"), ("ctx_title", "context_title"),
                       ("link", "resource_link_id"), ("link_title", "resource_link_title"))

def set_log_context(lti_params):
    """Remember course/activity data from the LTI launch so log_event adds it to each line."""
    _LOG_CONTEXT.clear()
    if isinstance(lti_params, dict):
        for log_key, param in _LOG_CONTEXT_FIELDS:
            value = lti_params.get(param)
            if isinstance(value, str) and value.strip():
                _LOG_CONTEXT[log_key] = value

# Order of the fields in a line. The web server cuts each CGI stderr message when it is long (the cut falls in
# the middle of the line), so what the monitoring needs most goes first and the long, least useful fields
# (the course and activity titles, percent-encoded) go last. Fields not listed come before the titles.
_LOG_FIELD_ORDER = ("ctx", "link", "reason", "tarea", "kind", "code", "ms", "fallback", "detail", "to", "provider", "model",
                    "consumer", "lms")
_LOG_LAST = ("ctx_title", "link_title")
_LOG_MAX_LEN = {"detail": 90}

def log_event(event, **fields):
    """Write ONE line per notable event to stderr, for the monitoring scripts.

    The web server keeps CGI stderr in its error log, so no extra file or permission is needed.
    Format:  [lti-ai-grader] event=ai_error ts=... script=... key=value ...
    Values are percent-encoded (no spaces or quotes) so a line is easy to parse.
    It never includes the student's text, and it must never break the grader.
    """
    try:
        parts = ["[lti-ai-grader]", f"event={event}",
                 "ts=" + time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                 "script=" + os.path.basename(sys.argv[0])]
        merged = {**_LOG_CONTEXT, **fields}
        first = [k for k in _LOG_FIELD_ORDER if k in merged]
        last = [k for k in _LOG_LAST if k in merged]
        middle = [k for k in merged if k not in first and k not in last]
        for key in first + middle + last:
            value = merged[key]
            if value is None or value == "":
                continue
            parts.append(f"{key}=" + urllib.parse.quote(_clean_for_log(value)[:_LOG_MAX_LEN.get(key, 300)],
                                                        safe="._-:/,"))
        sys.stderr.write(" ".join(parts) + "\n")
        sys.stderr.flush()
    except Exception:
        pass

def _provider_error_message(body):
    """Pull the human-readable message out of an API error body (JSON), else the raw text."""
    try:
        data = json.loads(body)
        err = data.get("error", data) if isinstance(data, dict) else data
        if isinstance(err, dict):
            return err.get("message") or json.dumps(err)
        return str(err)
    except Exception:
        return body

def is_safe_url(url, allowed_domains_str):
    try:
        if not url:
            return False, "URL vacía"
        parsed_url = urlparse(url)
        if parsed_url.scheme != 'https':
            return False, "Only HTTPS connections"
        allowed_list = [d.strip().lower() for d in allowed_domains_str.split(",") if d.strip()]
        domain = (parsed_url.hostname or parsed_url.netloc).lower()
        if any(domain == d or domain.endswith('.' + d) for d in allowed_list):
            return True, url
        return False, f"Non authorised domain: {domain}"
    except Exception as e:
        sys.stderr.write(f"[DEBUG is_safe_url ERROR] {type(e).__name__}: {str(e)}\n")
        return False, "Error in URL processing"

def extract_flexible_grade(text, grade_identifier):
    try:
        pattern = rf"{re.escape(grade_identifier)}[:\s]*([\d.]+)\s*/\s*([\d.]+)"
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return float(match.group(1)), float(match.group(2))
    except Exception:
        pass
    return None, None

def _oauth_escape(value):
    """Percent-encoding de OAuth 1.0 (RFC 5849, apartado 3.6): solo A-Z a-z 0-9 - . _ ~ quedan sin codificar.
    urllib.parse.quote() por defecto deja sin codificar la '/' (safe='/'); un oauth_body_hash en base64
    que la contenga (34 % de las veces) producia una firma distinta de la que calcula Open edX."""
    return urllib.parse.quote(str(value), safe="")

def _outcome_url_problem(url):
    """Why was the outcome URL rejected? -> (reason, domain). Never raises."""
    try:
        if not url:
            return "no_outcome_url", None
        parsed = urlparse(url)
        if not parsed.hostname:
            return "url_without_domain", None      # relative URL, typical of launches from Studio
        if parsed.scheme != "https":
            return "url_not_https", parsed.hostname
        return "domain_not_allowed", parsed.hostname
    except Exception:
        return "url_invalid", None

# Characters that are not allowed in an XML 1.0 document (control characters except tab, LF and CR).
_XML_INVALID_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")

def split_task_answer(student_input):
    """The page sends '####TASK ... ####ANSWER ...'. Returns (task, answer); same split as aigrader.js."""
    marker = "####ANSWER"
    idx = student_input.find(marker)
    if idx == -1:
        return "", student_input.strip()
    return student_input[:idx].replace("####TASK", "").strip(), student_input[idx + len(marker):].strip()

def _escape_html(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def _markdown_to_html(escaped):
    """**bold** and '# heading' lines of the (already HTML-escaped) correction -> <strong>. Nothing else."""
    escaped = re.sub(r"(?m)^#{1,6}[ \t]+(.+?)[ \t]*$", lambda m: "**" + m.group(1).replace("**", "") + "**", escaped)
    return re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"<strong>\1</strong>", escaped)

def build_result_text(student_input, feedback, config):
    """Text for <resultData><text>: the student's answer and the AI correction. Never raises.

    LTI 1.1 outcomes only define a score; <resultData> is the optional extension that carries text. Sakai
    stores it as the comment of the grade (Gradebook) / the feedback of the submission (Assignments).
    result_data_format: "html" (default) escapes < > & and turns line breaks into <br />, safe where the LMS
    shows the comment as HTML; "text" sends it as it is.  result_data_max_chars cuts it (with a visible note).
    result_data_max_rule (default 20) shortens the separator lines of the correction (runs of ─ - = _ longer than
    that); 0 leaves them as they are.  In "html" format the correction's **bold** and '# headings' become
    <strong> (result_data_markdown: False turns that off). The student's answer is never modified.
    """
    try:
        def clean(value):
            return _XML_INVALID_CHARS.sub("", str(value).replace("\r\n", "\n").replace("\r", "\n"))

        _task, answer = split_task_answer(student_input)
        labels = (config.get("result_data_answer_label", "STUDENT ANSWER"),
                  config.get("result_data_feedback_label", "AI CORRECTION"))
        correction = clean(feedback).strip()
        rule = int(config.get("result_data_max_rule", 20))
        if rule > 0:
            # The model draws separators with 40+ characters (e.g. "──────"): too wide for a comment box.
            correction = re.sub(r"([─━═—=_\-])\1{%d,}" % rule, lambda m: m.group(1) * rule, correction)
        head = f"=== {labels[0]} ===\n{clean(answer)}\n\n=== {labels[1]} ===\n"
        text = head + correction
        limit = int(config.get("result_data_max_chars", 20000))
        if limit > 0 and len(text) > limit:
            text = text[:limit].rstrip() + "\n[...] (truncated)"
        if config.get("result_data_format", "html") == "html":
            cut = min(len(head), len(text))           # what comes after it is the model's correction
            first, second = _escape_html(text[:cut]), _escape_html(text[cut:])
            if config.get("result_data_markdown", True):
                second = _markdown_to_html(second)
            text = (first + second).replace("\n", "<br />\n")
        return text
    except Exception as e:
        log_event("result_data_build_failed", kind=type(e).__name__, detail=str(e))
        return None

def _build_replace_result_xml(result_sourcedid, score_normalized, result_text=None):
    data = ""
    if result_text:
        # Plain escaped text (not CDATA): every XML reader returns it, whereas some skip CDATA sections.
        data = "<resultData><text>" + xml_escape(result_text) + "</text></resultData>"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<imsx_POXEnvelopeRequest xmlns="http://www.imsglobal.org/services/ltiv1p1/xsd/imsoms_v1p0">
  <imsx_POXHeader><imsx_POXRequestHeaderInfo><imsx_version>V1.0</imsx_version>
  <imsx_messageIdentifier>{uuid.uuid4()}</imsx_messageIdentifier></imsx_POXRequestHeaderInfo></imsx_POXHeader>
  <imsx_POXBody><replaceResultRequest><resultRecord>
  <sourcedGUID><sourcedId>{result_sourcedid}</sourcedId></sourcedGUID>
  <result><resultScore><language>en</language><textString>{float(score_normalized):.4f}</textString></resultScore>{data}</result>
  </resultRecord></replaceResultRequest></imsx_POXBody></imsx_POXEnvelopeRequest>"""

def _post_replace_result(final_url, result_sourcedid, consumer_key, secret, score_normalized, result_text, config):
    """One signed replaceResult POST. Returns (delivered, problem).

    delivered: HTTP 200 (the historical return value of send_grade_to_lti).
    problem:   None, or the fields for log_event("lms_grade_failed", ...) when something went wrong
               (including HTTP 200 with imsx_codeMajor=failure). It does not log by itself.
    """
    try:
        xml_body = _build_replace_result_xml(result_sourcedid, score_normalized, result_text)
        log_debug(f"replaceResult -> resultData={'yes' if result_text else 'no'}, {len(xml_body)} bytes, "
                  f"sourcedid_has_colons={':::' in str(result_sourcedid)}", config)

        body_hash = base64.b64encode(hashlib.sha1(xml_body.encode('utf-8')).digest()).decode('utf-8')
        oauth_params = {
            'oauth_body_hash': body_hash,
            'oauth_consumer_key': consumer_key,
            'oauth_nonce': uuid.uuid4().hex,
            'oauth_signature_method': 'HMAC-SHA1',
            'oauth_timestamp': str(int(time.time())),
            'oauth_version': '1.0',
        }
        encoded_url = _oauth_escape(final_url)
        sorted_params = '&'.join([f"{_oauth_escape(k)}={_oauth_escape(v)}" for k, v in sorted(oauth_params.items())])
        base_string = f"POST&{encoded_url}&{_oauth_escape(sorted_params)}"
        signing_key = f"{_oauth_escape(secret)}&".encode('utf-8')
        signature = base64.b64encode(hmac.new(signing_key, base_string.encode('utf-8'), hashlib.sha1).digest()).decode('utf-8')
        oauth_params['oauth_signature'] = signature
        auth_header = 'OAuth ' + ', '.join([f'{k}="{_oauth_escape(v)}"' for k, v in oauth_params.items()])

        req = urllib.request.Request(
            final_url,
            data=xml_body.encode('utf-8'),
            headers={'Content-Type': 'application/xml', 'Authorization': auth_header}
        )

        with urllib.request.urlopen(req, timeout=15) as response:
            res_code = response.getcode()
            res_body = response.read().decode('utf-8', errors='ignore')
            log_debug(f"Respuesta del LMS -> Code: {res_code}, Body: {res_body}", config)
            problem = None
            if res_code != 200:
                problem = {"reason": "unexpected_status", "code": res_code}
            elif re.search(r"<imsx_codeMajor>\s*failure", res_body, re.IGNORECASE):
                # LTI Basic Outcomes: HTTP 200 can still carry "failure". The return value is unchanged.
                description = re.search(r"<imsx_description>(.*?)</imsx_description>", res_body, re.IGNORECASE | re.DOTALL)
                problem = {"reason": "lms_reported_failure", "detail": description.group(1) if description else ""}
            return res_code == 200, problem

    except urllib.error.HTTPError as e:
        err_body = e.read().decode('utf-8', errors='ignore') if e.fp else ""
        log_debug(f"HTTPError al conectar con el LMS -> {e.code} {e.reason}: {err_body}", config)
        return False, {"reason": "http_error", "code": e.code, "detail": err_body}
    except Exception as e:
        log_debug(f"Excepcion en send_grade_to_lti -> {type(e).__name__}: {str(e)}", config)
        return False, {"reason": "exception", "kind": type(e).__name__, "detail": str(e)}

def send_grade_to_lti(outcome_url, result_sourcedid, consumer_key, score_normalized, config, result_text=None):
    """Sends the grade with LTI 1.1/1.2 Basic Outcomes (replaceResult). Returns True when the LMS answered HTTP 200.

    result_text (optional) travels in <resultData><text>. The grade is the priority: if the LMS refuses the
    request that carries the text, it is sent again with the score only (event lms_result_data_rejected).
    """
    try:
        log_debug(f"Iniciando envio de nota LTI a: {outcome_url}", config)

        is_safe, final_url = is_safe_url(outcome_url, config.get("LTI_ALLOWED_DOMAINS", ""))
        if not is_safe:
            log_debug(f"URL rechazada por is_safe_url. Permitidos: {config.get('LTI_ALLOWED_DOMAINS')}", config)
            reason, domain = _outcome_url_problem(outcome_url)
            log_event("lms_grade_failed", reason=reason, domain=domain)
            return False

        secret = config.get("lti_consumer_secrets", {}).get(consumer_key)
        if not secret:
            log_debug(f"No hay secret configurado para consumer_key: '{consumer_key}'", config)
            log_event("lms_grade_failed", reason="no_secret", consumer_key=consumer_key)
            return False

        delivered, problem = _post_replace_result(final_url, result_sourcedid, consumer_key, secret,
                                                  score_normalized, result_text, config)
        if problem and result_text:
            cause = {k: v for k, v in problem.items() if k != "reason"}
            log_event("lms_result_data_rejected", cause=problem["reason"], **cause)
            delivered, problem = _post_replace_result(final_url, result_sourcedid, consumer_key, secret,
                                                      score_normalized, None, config)
        if problem:
            log_event("lms_grade_failed", **problem)
        return delivered

    except Exception as e:
        log_debug(f"Excepcion en send_grade_to_lti -> {type(e).__name__}: {str(e)}", config)
        log_event("lms_grade_failed", reason="exception", kind=type(e).__name__, detail=str(e))
        return False

def _is_timeout(error):
    """True when the AI call ended because the provider did not answer in time (api_timeout)."""
    if isinstance(error, urllib.error.HTTPError):
        return False                                    # the provider answered, with an error
    if isinstance(error, (socket.timeout, TimeoutError)):
        return True
    if isinstance(getattr(error, "reason", None), (socket.timeout, TimeoutError)):   # URLError wrapping it
        return True
    return "timed out" in str(error).lower()


def _build_ai_request(student_input, cfg):
    """(url, headers, body, provider) for one AI provider: openai (OpenAI or any compatible server) or google."""
    provider = cfg.get("provider", "openai").lower()
    if provider == "openai":
        url = cfg.get("api_url", "https://api.openai.com").rstrip('/')
        if "/chat/completions" not in url:
            url += "/v1/chat/completions"
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {cfg['api_key']}"}
        body = {
            "model": cfg["model_name"],
            "messages": [
                {"role": "system", "content": cfg["system_instructions"]},
                {"role": "user", "content": f"Student Text:\n{student_input}"}
            ],
            "temperature": 0.2
        }
    else:  # Google
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{cfg['model_name']}:generateContent?key={cfg['api_key']}"
        headers = {'Content-Type': 'application/json'}
        body = {"contents": [{"parts": [{"text": f"{cfg['system_instructions']}\n\nStudent Text:\n{student_input}"}]}]}
    return url, headers, body, provider

def _ai_attempt(student_input, cfg):
    """One call to one provider. Returns (feedback, None, ms) or (None, exception, ms). Writes no log."""
    started = time.monotonic()
    try:
        url, headers, body, provider = _build_ai_request(student_input, cfg)
        req = urllib.request.Request(url, data=json.dumps(body).encode('utf-8'), headers=headers, method='POST')
        with urllib.request.urlopen(req, timeout=cfg.get("api_timeout", 300)) as response:
            res = json.loads(response.read().decode('utf-8'))
        if provider == "openai":
            feedback = res['choices'][0]['message']['content']
        else:
            feedback = res['candidates'][0]['content']['parts'][0]['text']
        if not feedback:
            raise ValueError("empty answer from the AI provider")      # e.g. blocked by a content filter
        return feedback, None, int((time.monotonic() - started) * 1000)
    except Exception as e:
        return None, e, int((time.monotonic() - started) * 1000)

def _ai_error_detail(e):
    detail = ""
    if isinstance(e, urllib.error.HTTPError):
        try:
            detail = _provider_error_message(e.read().decode("utf-8", "replace"))
        except Exception:
            detail = ""
    return detail or str(e)

def _should_fallback(error):
    """Use the backup provider when the main one is DOWN or refuses to serve (connection errors, 5xx, no credit,
    rate limit, bad key, missing model...). Not for timeouts (the main one may just be slow and there is no time
    left) and not for 400/413/422, where the request itself is wrong and the backup would refuse it too."""
    if _is_timeout(error):
        return False
    if isinstance(error, urllib.error.HTTPError):
        return error.code not in (400, 413, 422)
    return True

def fallback_config(config):
    """Settings of the backup provider, or None. A grader can set CONFIG["fallback"] = {...} (its own backup) or
    False (none). Otherwise it is read from the environment file, so it is configured once for every grader:
    AI_FALLBACK_PROVIDER (openai | google), AI_FALLBACK_API_KEY, AI_FALLBACK_MODEL and, for an OpenAI-compatible
    server other than OpenAI itself, AI_FALLBACK_API_URL. AI_FALLBACK_TIMEOUT (seconds, default 120) is optional."""
    fb = config.get("fallback")
    if fb is False:
        return None
    if isinstance(fb, dict):
        cfg = dict(fb)
    else:
        env = os.environ
        cfg = {"provider": env.get("AI_FALLBACK_PROVIDER", ""), "api_key": env.get("AI_FALLBACK_API_KEY", ""),
               "model_name": env.get("AI_FALLBACK_MODEL", ""), "api_url": env.get("AI_FALLBACK_API_URL", "")}
        if env.get("AI_FALLBACK_TIMEOUT", "").isdigit():
            cfg["api_timeout"] = int(env["AI_FALLBACK_TIMEOUT"])
    if not (cfg.get("provider") and cfg.get("api_key") and cfg.get("model_name")):
        return None
    if not cfg.get("api_url"):
        cfg.pop("api_url", None)                                   # OpenAI itself: its default address
    cfg.setdefault("api_timeout", 120)
    cfg["system_instructions"] = config["system_instructions"]     # the same instructions (and task) as the main call
    return cfg

def call_ai_api(student_input, config):
    provider = config.get("provider", "openai").lower()
    feedback, error, ms = _ai_attempt(student_input, config)
    if error is None:
        log_event("ai_ok", provider=provider, model=config.get("model_name"), ms=ms)
        return {'success': True, 'feedback': feedback}

    backup = fallback_config(config) if _should_fallback(error) else None
    if backup:
        # The main provider failed: say so (the health report and alerts need it) and try the backup.
        err_code = getattr(error, "code", None)
        log_event("ai_fallback", provider=provider, model=config.get("model_name"), kind=type(error).__name__,
                  code=err_code, ms=ms, detail=_ai_error_detail(error),
                  to=backup["provider"].lower() + "/" + str(backup["model_name"]))
        provider, config, ms_total = backup["provider"].lower(), backup, ms
        feedback, error, ms = _ai_attempt(student_input, backup)
        if error is None:
            log_event("ai_ok", provider=provider, model=backup.get("model_name"), ms=ms, fallback=1)
            return {'success': True, 'feedback': feedback}

    log_event("ai_error", provider=provider, model=config.get("model_name"), kind=type(error).__name__,
              code=getattr(error, "code", None), ms=ms, detail=_ai_error_detail(error),
              fallback=1 if backup else None)
    failure = {'success': False, 'error': str(error)}
    if _is_timeout(error):
        failure['error_code'] = 'ai_timeout'          # lets the page show a clear message instead of the raw text
    return failure

def load_lti_session(session_token, config):
    """Reads the LTI session saved by lti-receiver.py and renews it. Returns (lti_params, found).

    The session file holds the outcome URL and the result id needed to return the grade to the LMS. The
    receiver deletes any session that has not been modified for SESSION_TIMEOUT, so:
    * it is read BEFORE the AI call: a correction can take minutes and the file could expire meanwhile;
    * its modification time is refreshed, so a student who keeps working keeps the session alive.
    A missing, unreadable or damaged file counts as "not found" (the correction is still returned).
    """
    session_dir = config.get("session_dir")
    if not session_token or not session_dir:
        return {}, False
    base = os.path.abspath(session_dir)
    session_path = os.path.normpath(os.path.join(base, f"{session_token}.json"))
    if not session_path.startswith(base + os.sep):      # the token must not point outside the directory
        return {}, False
    try:
        with open(session_path, 'r') as f:
            session_data = json.load(f)
    except (OSError, ValueError):
        return {}, False
    try:
        os.utime(session_path, None)
    except OSError:
        pass
    lti_params = session_data.get('lti_params', {}) if isinstance(session_data, dict) else {}
    if isinstance(session_data, dict):
        lti_params = dict(lti_params, _sig=session_data.get('sig'))      # result of the launch signature check
    return lti_params, True

try:
    import tareas_store                      # teachers' tasks (statement + rubric), see lti-tareas.py
except ImportError:                          # the grader keeps working without it, just without tasks
    tareas_store = None

DEFAULT_TASK_TEMPLATE = (
    "{instrucciones}\n\n"
    "=== ENUNCIADO DE LA TAREA ===\n{enunciado}\n\n"
    "=== RÚBRICA DE EVALUACIÓN ===\n{rubrica}"
)

def load_task(lti_params, config):
    """(name, task) of the teacher's task for this launch: `name` is None if no task is named or assigned,
    `task` is None if it does not exist. Only for a launch whose OAuth signature was verified by lti-receiver.py
    ("_sig" == "ok"): otherwise anyone could post a launch that names any task. The rubric is read here, on the
    server, and never sent to the browser."""
    if tareas_store is None or not isinstance(lti_params, dict):
        return None, None
    return tareas_store.find_task(lti_params, lti_params.get('_sig'), config.get("tareas_dir"))

def config_with_task(config, task):
    """A copy of the config whose system_instructions include the task. {instrucciones}, {enunciado} and
    {rubrica} of config["task_template"] (default: DEFAULT_TASK_TEMPLATE) are replaced in one pass, so any
    braces in the teacher's text are harmless."""
    template = config.get("task_template") or DEFAULT_TASK_TEMPLATE
    values = {"instrucciones": config.get("system_instructions", ""),
              "enunciado": task.get("enunciado", ""), "rubrica": task.get("rubrica", "")}
    # One pass over the template: text inserted from a value is never searched again for markers.
    text = re.sub(r"\{(instrucciones|enunciado|rubrica)\}", lambda m: str(values[m.group(1)]), template)
    return dict(config, system_instructions=text)

def run(config):
    setup_environment(config.get("DEBUG", False))

    origin = os.environ.get('HTTP_ORIGIN', '')
    allowed_config = config.get("CORS_ALLOWED_ORIGINS", "*")
    header_origin = origin if allowed_config == "*" or origin in [d.strip() for d in allowed_config.split(",")] else "null"

    # Encabezados CGI
    sys.stdout.write("Content-Type: application/json; charset=utf-8\n")
    sys.stdout.write(f"Access-Control-Allow-Origin: {header_origin}\n")
    sys.stdout.write("Access-Control-Allow-Methods: POST, OPTIONS\n")
    sys.stdout.write("Access-Control-Allow-Headers: Content-Type\n\n")
    sys.stdout.flush()

    if os.environ.get('REQUEST_METHOD') == 'OPTIONS':
        return

    try:
        content_length = int(os.environ.get('CONTENT_LENGTH', 0))
        raw_data = sys.stdin.read(content_length)
        data = json.loads(raw_data)

        student_input = data.get('studentInput', '').strip()
        default_value = data.get('defaultValue', '').strip()
        session_token = data.get('session_token') or data.get('token', '')

        # Verificación previa
        clean_input = re.sub(r'\s+', '', student_input)
        clean_default = re.sub(r'\s+', '', default_value)

        if not student_input or clean_input == clean_default:
            sys.stdout.write(json.dumps({
                'success': True,
                'feedback': data.get('emptyErrorMsg', 'Error: Empty submission'),
                'score_info': {'score': 0, 'max': 5},
                'lti_notified': False
            }, ensure_ascii=False))
            return

        lti_params, session_found = load_lti_session(session_token, config)
        set_log_context(lti_params)

        task_name, task = load_task(lti_params, config)
        if config.get("require_task") and not task:
            # Generic grader: without the teacher's task there is no rubric, so nothing is corrected.
            if not session_found:
                reason = "no_session"
            elif lti_params.get('_sig') != 'ok':
                reason = "not_verified"
            elif not task_name:
                reason = "no_assignment"
            else:
                reason = "task_not_found"
            log_event("no_task", reason=reason, tarea=task_name)
            sys.stdout.write(json.dumps({'success': False, 'error': 'No task configured for this activity.',
                                         'error_code': 'no_task'}))
            return
        if task:
            log_event("task_used", tarea=task_name)

        result = call_ai_api(student_input, config_with_task(config, task) if task else config)

        if result.get('success'):
            feedback = result['feedback']
            score, maximum = extract_flexible_grade(feedback, config['grade_identifier'])
            grade_sent = False
            if score is None:
                log_event("no_grade", model=config.get("model_name"))

            if session_token and score is not None:
                if not session_found:
                    log_event("session_missing")
                    if config.get("send_grade_to_lms"):
                        # Counted with the other grades that did not reach the LMS in the health reports.
                        log_event("lms_grade_failed", reason="no_session")
                elif config.get("send_grade_to_lms") and lti_params and not lti_params.get('lis_result_sourcedid'):
                    # Practice: launched from a menu or a page, so the LMS gave nowhere to return a grade.
                    # Not a failure (kept apart from lms_grade_failed in the health reports).
                    log_event("lms_grade_skipped", reason="no_result_sourcedid")
                elif config.get("send_grade_to_lms") and lti_params:
                    consumer_key = lti_params.get('oauth_consumer_key')
                    # Opt-in per consumer key (e.g. Sakai): Open edX and Moodle keep receiving the score only.
                    extra = {}
                    if consumer_key in config.get("result_data_consumers", []):
                        result_text = build_result_text(student_input, feedback, config)
                        if result_text:
                            extra["result_text"] = result_text
                    grade_sent = send_grade_to_lti(
                        lti_params.get('lis_outcome_service_url'),
                        lti_params.get('lis_result_sourcedid'),
                        consumer_key,
                        score/maximum if maximum > 0 else 0,
                        config,
                        **extra
                    )

            sys.stdout.write(json.dumps({
                'success': True, 'feedback': feedback,
                'score_info': {'score': score, 'max': maximum},
                'lti_notified': grade_sent
            }, ensure_ascii=False))
        else:
            answer = {'success': False, 'error': result.get('error')}
            if result.get('error_code'):
                answer['error_code'] = result['error_code']
            sys.stdout.write(json.dumps(answer))

    except Exception as e:
        log_event("cgi_error", kind=type(e).__name__, detail=str(e))
        sys.stdout.write(json.dumps({'success': False, 'error': str(e)}))

    sys.stdout.flush()

