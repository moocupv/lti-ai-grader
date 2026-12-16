# LTI AI Grader: Deployment & Configuration Instructions

This document provides technical instructions for the deployment and maintenance of the **LTI AI Grader**. This system utilizes a decoupled architecture to leverage a Large Language Model (LLM) to grade tasks and send the grades to a Learning Management System (LMS) using LTI 1.1 via the standard CGI-bin.

The system is highly configurable: it supports different LLM models (Gemini API or OpenAI-compatible APIs), custom grading prompts, HTML templates with multi-language support, and an optional URL for legal terms. It can function as a standalone AI grader or integrated with platforms that support LTI 1.1 (tested with Open edX and Moodle). Every stage includes a debug mode to assist with setup.

---

## 1. Directory Structure and Permission Schema

The security of this application relies on a **"Private/Public" split**. All Python logic resides in `/usr/lib/cgi-bin/` and sensitive data remains in `/var/secure/`, both of which are inaccessible to the web server’s direct file requests.

| Path | File / Purpose | Recommended Permissions |
| :--- | :--- | :--- |
| `/usr/lib/cgi-bin/` | lti-receiver.py (Handshake) | 755 (Owner: root, Group: www-data) |
| `/usr/lib/cgi-bin/` | evaluate-certacles-writing-c1-LTI-conf.py and aigrader.py | 755 (Owner: root, Group: www-data) |
| `/usr/share/nginx/html/` | B2-writing-correction-LTI.html and aigrader.js | 644 (Owner: www-data) |
| `/var/secure/lti_sessions/` | Temporary session tokens (JSON) | 770 (Owner: www-data) |
| `/var/secure/aigrader.env` | API Keys and LTI Secrets | 640 (Owner: root, Group: www-data) |

To install the system, any missing folders must be created with sudo permissions and the correct ownership assigned. A bash script is provided in the repository to automate this.

### Critical Permission Commands
```bash
# Secure the environment file (Only root edits, Nginx reads)
sudo chown root:www-data /var/secure/aigrader.env
sudo chmod 640 /var/secure/aigrader.env

# Allow scripts to manage session tokens in the secure folder
sudo chown www-data:www-data /var/secure/lti_sessions/
sudo chmod 770 /var/secure/lti_sessions/

# Set execution rights for the CGI scripts
sudo chmod +x /usr/lib/cgi-bin/lti-receiver.py
sudo chmod +x /usr/lib/cgi-bin/evaluate-certacles-writing-c1-LTI-conf.py
sudo chmod +x /usr/lib/cgi-bin/aigrader.py
```
---

## 2. Server Configuration (Nginx)

### 2.1 Why two FastCGI pools are used

AI evaluation requests can remain blocked waiting for an LLM response for several minutes. If `lti-receiver.py` shares the same small `fcgiwrap` pool, a burst of simultaneous evaluations can consume every worker and prevent the next LTI activity from loading.

The recommended Nginx deployment therefore uses two independent pools:

| Purpose | Socket | Workers | Timeout |
| :--- | :--- | ---: | ---: |
| AI evaluator scripts (`evaluate-*.py`) | `/run/fcgiwrap.socket` | 16 | 300 s |
| LTI launch receiver (`lti-receiver.py`) | `/run/fcgiwrap-receiver.socket` | 5 | 15 s |

The receiver is lightweight: it stores the launch parameters, creates a session token and redirects the browser. It should normally respond in well under a second. The longer timeout belongs only to evaluator scripts, where reasoning models can legitimately take more than two minutes.

### 2.2 Install/configure fcgiwrap

Run:

```bash
sudo ./setup_grader_nginx.sh
```

The script installs `fcgiwrap`, configures the main service with 16 workers using a systemd drop-in, and installs the dedicated receiver socket/service from `deploy/systemd/`.

The resulting services are:

```text
/run/fcgiwrap.socket           -> 16 workers -> evaluate-*.py
/run/fcgiwrap-receiver.socket  ->  5 workers -> lti-receiver.py
```

Verify them with:

```bash
pgrep -a fcgiwrap
ss -xl | grep fcgiwrap
systemctl status fcgiwrap --no-pager
systemctl status fcgiwrap-receiver.socket --no-pager
systemctl status fcgiwrap-receiver.service --no-pager
```

The receiver service is socket-activated, so it can initially appear as `inactive (dead)` while `fcgiwrap-receiver.socket` is `active (listening)`. It starts automatically on the first LTI launch.

### 2.3 Nginx configuration

A ready-to-copy configuration is included in:

```text
deploy/nginx/lti-ai-grader-cgi.conf
```

The `limit_req_zone` directives must be in Nginx's `http {}` context (or in a file included from it). The two `location` blocks must be placed inside the HTTPS `server {}` that serves the grader.

```nginx
# http{} context
limit_req_zone $binary_remote_addr zone=mylimit:10m rate=20r/m;
limit_req_zone $binary_remote_addr zone=lti_receiver:10m rate=60r/m;
limit_req_status 429;

# HTTPS server{} context
location = /cgi-bin/lti-receiver.py {
    limit_req zone=lti_receiver burst=20 nodelay;

    fastcgi_buffering off;
    gzip off;

    alias /usr/lib/cgi-bin/lti-receiver.py;
    fastcgi_pass unix:/run/fcgiwrap-receiver.socket;
    include /etc/nginx/fastcgi_params;
    fastcgi_param SCRIPT_FILENAME /usr/lib/cgi-bin/lti-receiver.py;

    fastcgi_read_timeout 15s;
    fastcgi_send_timeout 15s;
    client_max_body_size 2M;

    limit_except GET POST {
        deny all;
    }
}

location /cgi-bin/ {
    limit_req zone=mylimit burst=3 nodelay;

    fastcgi_buffering off;
    gzip off;

    alias /usr/lib/cgi-bin/;
    fastcgi_pass unix:/var/run/fcgiwrap.socket;
    include /etc/nginx/fastcgi_params;
    fastcgi_param SCRIPT_FILENAME $request_filename;

    fastcgi_read_timeout 300s;
    fastcgi_send_timeout 300s;
    client_max_body_size 2M;

    limit_except GET POST {
        deny all;
    }
}
```

The separate rate limit for `lti-receiver.py` is deliberately more permissive so that a legitimate burst of students opening an activity at the same time is accepted while the public endpoint remains protected against abuse. Adjust these values to the expected traffic and network topology; students behind a shared NAT can appear to Nginx under the same source IP.

Validate and reload Nginx:

```bash
sudo nginx -t
sudo systemctl reload nginx
```


## 3. Launch Mechanism (The Entry Point)

The system uses a highly flexible entry point. Instead of hardcoding which exam a student takes, the `lti-receiver.py` script acts as a data collector and session initializer.

**Standard Launch URL Format:**
`https://yourserver.com/cgi-bin/lti-receiver.py?file=/B2-writing-correction-LTI.html`

**How it works:**
* **LTI Parameter Gathering:** The `get_all_params()` function extracts all GET and POST data sent by the LMS (user IDs, outcome URLs, OAuth parameters).
* **Session Initialization:** The script creates a secure JSON file in `/var/secure/lti_sessions/` containing these parameters.
* **Dynamic Redirect:** After creating the session, the script reads the `?file=` parameter and redirects the student's browser to the specific HTML interface.
* **CGI-bin Grading & LTI Return:** The HTML page contains a form that calls the grader configuration script (e.g., `evaluate-certacles-writing-c1-LTI-conf.py`). This script selects the model and prompt, executes the logic via `aigrader.py`, and finally **sends the AI-generated grades after checking the LTI shared secret**. The integrity of the LTI parameters is verified by the LMS at this final stage when the grade is submitted.

---

## 4. Security Audit and Best Practices

### Security Mechanisms included in Configuration:
* **Path Traversal Protection:** Scripts use `os.path.basename()` and strict validation on the `?file=` parameter to ensure only authorized files within the web root are loaded, preventing access to sensitive system files like `/etc/passwd`.
* **Session Integrity:** The evaluation script (`evaluate-certacles-writing-c1-LTI-conf.py`) will **refuse to use LMS parameters** unless it finds a valid token in `/var/secure/lti_sessions/`. This ensures the AI API can only be called after successful LMS connection.
* **CORS & Domain Whitelisting:** `CORS_ALLOWED_ORIGINS` (for the server hosting the html, usually the same) and `LTI_ALLOWED_DOMAINS` (for the lms) restrict communication to trusted servers and LMS platforms.
* **Environment Isolation:** Sensitive keys are loaded from `/var/secure/aigrader.env`, keeping them out of the web-accessible directory and the code.
* **Rate Limiting (Nginx Layer):** Nginx uses separate `limit_req` zones for AI evaluation requests and LTI launches. The default example limits evaluators to 20 requests/minute per source IP with `burst=3`, and the lightweight receiver to 60 requests/minute with `burst=20`. Tune these values for your deployment, especially when many students can share a NAT/proxy address.
* **Debug mode in each section** A debug mode can be activated both in the html and the python scripts to solve setup problems.
---

## 5. Configuration Options

### In the lti-receiver.py:
```
DEBUG = False
REDIRECT_URL = '/B2-writing-correction-LTI.html' # default destination
SESSION_DIR = '/var/secure/lti_sessions'
SESSION_TIMEOUT = 28800   # seconds a session lives unused; aigrader.py renews it on every correction

# LTI allowed domains
ALLOWED_ORIGINS = [
    'https://youropenedx.com',
    'https://studio.youropenedx.com'
]
```
### In the HTML file:
```javascript
title: "C1 Writing",
allowedOrigins: ['[https://youropenedx.es](https://youropenedx.es)', '[https://studio.youropenedx.es](https://studio.youropenedx.es)'],
lang: 'en',
taskHTML: `
    <h2>Instructions</h2>
    <p>Please enter the text of the task description and your solution following the template.</p>
`,
initialValue: "####TASK\n\nTask description text\n\n####ANSWER\n\nYour answer",
placeholder: "Type your text here...",
evaluatorUrl: '/cgi-bin/evaluate-certacles-writing-c1-LTI-conf.py',
privacyUrl: "/evaluator_privacy_policy_Certacles_C1.html",
saveToLms: false, // optional (Open edX): send answer + AI correction back to the LMS, see openedx/README.md
debug: false
```
### In the aigrader.js file:
Variables i18n with the different translations of the text components of the html page and Template with the web page template.

While a correction is being generated, the page shows the elapsed time and a tip (`waitTip` in
`i18n`, in English, Spanish and Valencian): it usually takes one or two minutes, the student can open
the course in another tab and come back later, and must not close or reload the tab. The tip only
holds while the tab stays open (a browser that puts the tab to sleep, or a phone, may cancel the
request), and it says "one or two minutes (up to five)", which matches Nginx’s 300 s evaluator timeout, so adjust `waitTip` if your model is much slower or
faster. If Nginx gives up on the evaluator (HTTP 504, its `fastcgi_read_timeout`) the page shows
`timeoutError` instead of a connection error, and it does the same when the evaluator itself gives up waiting for the AI
(`api_timeout`): the service then answers with `error_code: "ai_timeout"` next to the technical text, and the page replaces that
text, which is in English, with the message in the student's language.

### In the Python (.py) file:
```python
# Load .env file before defining CONFIG
load_env_file("/var/secure/aigrader.env") 

CONFIG = {
    "DEBUG": False,
    "CORS_ALLOWED_ORIGINS": "[https://yourserver.com](https://yourserver.com)", #"[https://mi-lms.com](https://mi-lms.com), [https://otro-dominio.es](https://otro-dominio.es)" or "*" . With the url of the server where the scripts are located is enough.
    "LTI_ALLOWED_DOMAINS": "yourlms.com, canvas.instructure.com",
    "api_key": os.getenv("AI_GRADER_API_KEY_GOOGLE",""),
    #"api_key": os.getenv("AI_GRADER_API_KEY_OPENAI",""),
    "provider": "google", # Options: "google" o "openai"
    "api_url": None,  # Optional for OpenAI compatible APIs (ej. Azure o Proxies). If None, uses the openai url.
    "model_name": "gemini-2.5-flash-lite",
    "api_timeout": 300, # Maximum time in seconds to wait for the LLM API
    "grade_identifier": "FINAL_GRADE", # What parser is going to look for from the llm to get the grade (ej: FINAL_GRADE: 12/15), include its generation in prompt 
    # ✅ LTI secrets (to be included in Moodle or Open EdX configuration)  
    "lti_consumer_secrets": {
        'openedx_key': os.getenv("LTI_OPENEDX_SECRET",""),
        'moodle_key': os.getenv("LTI_MOODLE_SECRET",""),
    },
    "session_dir": '/var/secure/lti_sessions',
    "send_grade_to_lms": True,
    "system_instructions": """
       PROMPT for the LLM
       It is very important that it includes a line that commands the LLM to include a line with the
       text defined in the configuration (in this case FINAL_GRADE: X/5), as the regex expression of
       extract_flexible_grade depends on it to capture the grade and send it to the LMS .
    """
}
```

## 6. Open edX Integration

1.  In the course, go to **Settings > Advanced Settings**.
2.  In **Advanced modules lists**, add `lti_consumer`.
3.  Look for **LTI passports** and add `LTI_KEY_NAME:LTI_SECRET`.
4.  In a unit, select **Advanced** in **Add a new component** and select **LTI Consumer**.
5.  Edit the component:
    * **LTI ID:** Enter the `LTI_KEY_NAME` used in the passport.
    * **LTI URL:** Enter the full URL pointing to `[lti-receiver.py?file=...](https://groq.cc.upv.es/cgi-bin/lti-receiver.py?file=/B2-writing-correction-LTI.html)`.
    * **LTI version:** 1.1/1.2.
    * **Scored:** Set to `True` and define the points possible in **Weight**.

### 6.1 Optional: store the student's answer and the AI correction in the LMS

With `saveToLms: true` in the corrector's HTML, every AI correction (student answer + feedback + grade) is sent back to the Open edX page and saved, accumulating all attempts, in the student's state of a *Custom JavaScript Display and Grading* problem. Instructors can then download it from the Instructor Dashboard, and an optional Excel macro (`openedx/excel/ResumenOpenEdX.bas`) turns the report, of a problem or of a whole section, into one row per correction (student and problem) with the LTI score. It is disabled by default and needs no change on the Python side.

See [`openedx/README.md`](openedx/README.md) for the architecture, setup, configuration and troubleshooting.

## 6.2 Sakai (LTI 1.1/1.2) and returning the answer and the correction with the grade

Sakai works like the other LMS: the activity is launched through `lti-receiver.py` and the grade returns with the
standard Basic Outcomes `replaceResult`. In addition, the Python side can send the **student's answer and the AI
correction** in the `<resultData><text>` element of the same request. Sakai reads it and stores it as the **comment
of the grade** (Gradebook) and as the **feedback of the submission** (when the activity is an LTI assignment).
This is server to server, so it does not depend on the student's browser and does not touch the Open edX
JavaScript mechanism of section 6.1.

Set up:

1. In Sakai, create the external tool (LTI 1.1/1.2) with the URL of `lti-receiver.py?file=...`, a consumer **key**
   and **secret**, and enable sending the grade (*Allow the tool to return a grade*).
2. In `/var/secure/aigrader.env` add the secret (`LTI_SAKAI_SECRET=...`) and in the evaluator's `CONFIG`:

```python
"lti_consumer_secrets": {'openedx_key': ..., 'sakai_key': os.getenv("LTI_SAKAI_SECRET","")},
"LTI_ALLOWED_DOMAINS": "yourlms.com, yoursakai.edu",
"result_data_consumers": ["sakai_key"],   # consumer keys that receive answer + correction ([] = off)
"result_data_format": "html",             # "html" (escaped, with <br />) or "text"
"result_data_max_chars": 20000,           # longer texts are cut with a note (0 = no limit)
"result_data_max_rule": 20,               # separator lines of the correction (─────) are cut to this length (0 = off)
"result_data_markdown": True,             # "html" format: **bold** and "# headings" of the correction become <strong>
```

The consumer key in Sakai must be the same as the key in `lti_consumer_secrets` and `result_data_consumers`.

Behaviour worth knowing:

* Only the listed consumer keys get the text. For any other key the request is byte for byte what it was before.
* The grade has priority: if Sakai refuses the request that carries the text (HTTP error or `imsx_codeMajor=failure`),
  the grade is sent again without it. The monitoring log gets `event=lms_result_data_rejected` (with the cause), and
  `lms_grade_failed` is reported only if the retry fails too.
* Each correction **replaces** the previous comment of that grade (a new attempt overwrites the old one).
* `html` escapes the text, so a student cannot inject markup into the instructor's view. If the comment is shown
  with the literal `<br />` and `&lt;`, switch to `"result_data_format": "text"`.
* Open edX does not need this: keep using section 6.1 there.

---

## 6.3 LTI launch signature and the course/activity in the logs

**Signature.** Every LTI 1.1 launch is signed (OAuth 1.0, HMAC-SHA1) with the secret shared with the LMS.
`lti-receiver.py` can check it, which is what proves that the course, the role and any `custom_*` field
really come from the LMS. Settings at the top of `lti-receiver.py`:

| Setting | Meaning |
|---|---|
| `SIGNATURE_MODE` | `'off'` do not check; `'log'` (default) check, write the result to the log and accept; `'enforce'` reject any launch whose signature is not valid |
| `SIGNATURE_ENFORCE_FOR` | With `'log'`: consumer keys that ARE rejected when invalid, e.g. `['sakai_key']` |
| `CONSUMER_SECRET_ENV` | consumer key -> variable of `/var/secure/aigrader.env` that holds its secret |
| `PUBLIC_BASE_URL` | Only if the signed address cannot be rebuilt from the request (e.g. `'https://your.server'`) |

Recommended: leave `'log'` for a few days, look at the result and then enforce it for the consumers that always give `ok`:

```bash
sudo grep 'event=lti_launch' /var/log/nginx/error.log | grep -o 'sig=[a-z_]*' | sort | uniq -c
```

`ok` is valid; `bad_signature` is a wrong secret, a changed field or a wrong address (check `PUBLIC_BASE_URL`);
`unsigned` has no signature; `no_secret`/`unknown_consumer` mean the consumer is not in `CONSUMER_SECRET_ENV`.

**Course and activity in the logs.** Each launch writes one `event=lti_launch` line and every grader event
(`ai_ok`, `ai_error`, `lms_grade_failed`...) of that session carries:
`consumer`, `lms` (instance guid), `ctx` / `ctx_title` (course), `link` / `link_title` (activity).
Names, e-mails, user ids and student texts are never logged.

```bash
sudo grep 'event=ai_ok' /var/log/nginx/error.log | grep 'ctx=ESP_0_3701'
```

## 6.4 Generic evaluator: statement and rubric written by the teacher (Sakai)

Instead of one grader script per exam (rubric inside its `CONFIG`), a single generic evaluator can serve all the
activities of a course. The teacher writes the **statement** and the **rubric** in a configurator, gives the task a
short name and **assigns it to each activity from the configurator**. The rubric never reaches the student's browser, and
one generic LTI tool (no parameters) serves every exam.

| File | What it does |
|---|---|
| `configurador.html` + `lti-tareas.py` | The teachers' page (es/en/va) and its API (`list`, `get`, `save`, `delete`, `links`, `assign`) |
| `tareas_store.py` | Storage in `/var/secure/tareas` (never in git): one JSON per task and one `.links` file per course with its activities and assignments |
| `evaluador-generico.html` + `evaluate-generico-LTI-conf.py` | The generic evaluator page and its grader (`require_task: True`) |
| `lti-receiver.py` | Checks the launch signature, opens the configurator only for a signed teacher (once per launch) and hands the statement to the page |

**Flow**
1. In the site menu, add the LTI tool `https://yourserver.com/cgi-bin/lti-receiver.py?file=/configurador.html` (same Sakai key and secret). It can be hidden or shown at will: the tasks are stored by course on the server, so they stay, and only a teacher's signed launch opens it.
2. The teacher opens it (*Configurador de evaluaciones*, so it is not confused with the LMS assignments) and creates an evaluation (`examen-b2`, statement, rubric; the form shows an example statement and rubric to start from). A task can also be **duplicated** (button *Duplicar*): it gives an independent copy, to adapt the statement or rubric of another one.
3. In each activity (Assignments, Lessons, the menu, a text box), add the LTI link `https://yourserver.com/cgi-bin/lti-receiver.py?file=/evaluador-generico.html`, **with no custom parameters**. Use the same tool for all of them (Sakai gives every link its own `resource_link_id`, `content:N`).
4. Each activity that is opened (by the teacher, in student view, or by a student) appears in the configurator under *Activities of this course*. The teacher picks the task for each one in a drop-down. Several activities can share one task; renaming a link or a task breaks nothing, because activities are identified by `resource_link_id`. The activities of a course that no longer exist in Sakai are not detected (Sakai does not tell the tool when a link is deleted): the teacher removes them from the list with the *Quitar* button (the evaluations are not touched; if the activity is opened again it is listed again, unassigned).
5. A student opens the activity: the statement is shown, the correction uses the rubric on the server, and the grade goes back to Sakai. An activity with nothing assigned shows "this activity has no statement or correction assigned yet" and nothing is sent to the AI.
6. For practice, use a second tool with *return grades* and *create grade columns* **unchecked**: no grade is sent and no error is logged (`event=lms_grade_skipped`).

The **language of the student's page** (Spanish, English or Valencian, or *automatic* = the student's browser language) is chosen for each evaluation in the configurator, next to its name.

Optional: `tarea=name` in the link's custom parameters still works and wins over the assignment (the activity is listed as "set in the link"). Existing graders and Open edX are unaffected.

**Install**
```bash
sudo install -d -o www-data -g www-data -m 0700 /var/secure/tareas /var/secure/lti_nonces
sudo install -o root -g www-data -m 0755 lti-tareas.py /usr/lib/cgi-bin/
sudo install -o root -g www-data -m 0644 tareas_store.py /usr/lib/cgi-bin/
```
(`deploy/deploy_to_server.sh` does the two `install` commands too.) The configurator's API is quick, so it is better to serve it from the receiver's pool, not from the one that waits for the AI. Next to the `lti-receiver.py` location of section 2.3:
```nginx
location = /cgi-bin/lti-tareas.py {
    alias /usr/lib/cgi-bin/lti-tareas.py;
    fastcgi_pass unix:/run/fcgiwrap-receiver.socket;
    include /etc/nginx/fastcgi_params;
    fastcgi_param SCRIPT_FILENAME /usr/lib/cgi-bin/lti-tareas.py;
    fastcgi_read_timeout 15s;
    client_max_body_size 1M;
    limit_except POST { deny all; }
}
```

**Security rules** (all checked by the tests)
- `custom_tarea`, the course and the role are only trusted if the launch's OAuth signature was verified. Set `SIGNATURE_ENFORCE_FOR = ['sakai_key']` in `lti-receiver.py`. A launch that is not verified gets no task and the generic evaluator does not correct.
- The configurator opens only with a valid signature **and** a teaching role, and each launch can be used once (nonce), so a captured launch cannot be replayed.
- The course always comes from the verified session, never from the request: a teacher only sees and edits the tasks of their course.
- Statement and rubric are never written to the logs. The statement is shown as plain text, never as HTML.
- Without a task (nothing assigned, a name that does not exist, an expired session) the generic evaluator does **not** call the AI and the student gets a message to open the activity again.

Optional: `task_template` in the grader's `CONFIG` chooses where the task goes in the instructions (markers `{instrucciones}`, `{enunciado}`, `{rubrica}`), and `tareas_dir` changes the folder.

## 7. Recommended Deployment from a Local Git Checkout

For production, keep a local checkout of this repository outside the web root, for example:

```bash
cd /opt
sudo git clone https://github.com/moocupv/lti-ai-grader.git
sudo chown -R "$USER":"$USER" /opt/lti-ai-grader
```

The Git checkout is a **deployment source**, not the directory served directly by Nginx. Production files remain in their normal locations:

```text
/opt/lti-ai-grader/       local Git checkout / deployment source
/usr/share/nginx/html/    public HTML, JavaScript and CSS
/usr/lib/cgi-bin/         CGI Python application
/usr/local/sbin/          monitoring scripts
/etc/systemd/system/      systemd services, sockets and timers
/etc/lti-health/          private monitoring/mail configuration
/var/log/lti-health/      monitoring metrics and reports
```

A deployment helper is included at:

```text
deploy/deploy_to_server.sh
```

Normal update workflow:

```bash
cd /opt/lti-ai-grader
git pull
sudo ./deploy/deploy_to_server.sh
```

The deployment script intentionally **does not delete** files from the production directories. It only copies known application files that exist in the checkout. It also never overwrites `/etc/lti-health/mail.env`, so SMTP credentials remain local to the server and outside Git.

The script performs the following actions:

- copies root-level `.html`, `.js` and `.css` files to `/usr/share/nginx/html/`;
- copies `aigrader.py`, `lti-receiver.py` and `evaluate-*.py` to `/usr/lib/cgi-bin/`;
- copies `*-conf.json` evaluator configuration files to `/usr/lib/cgi-bin/` when present;
- installs monitoring scripts from `deploy/monitoring/` into `/usr/local/sbin/`;
- installs monitoring and fcgiwrap systemd units into `/etc/systemd/system/`;
- enables/restarts monitoring timers that are present in the repository;
- enables the dedicated `fcgiwrap-receiver.socket` when its unit is present;
- runs `systemctl daemon-reload` and `nginx -t` as final validation.

The script does **not** automatically modify the active Nginx virtual-host configuration or `/var/secure/aigrader.env`. Those contain deployment-specific settings and secrets and should remain under explicit administrator control.

For the first installation, review the files and server paths before running the deploy helper. For later updates, the `git pull` + deployment-script workflow makes the deployed version reproducible while keeping the Git checkout separate from the live web/CGI directories.

---

## 8. Deployment Checklist
* [ ] Scripts placed in `/usr/lib/cgi-bin/` and made executable.
* [ ] `.html` and `.js` files placed in `/usr/share/nginx/html/`.
* [ ] `/var/secure/aigrader.env` created with valid API keys and LTI secrets.
* [ ] `fcgiwrap` main pool running with 16 workers.
* [ ] Dedicated `fcgiwrap-receiver.socket` enabled and listening.
* [ ] Nginx configured with the dedicated receiver and evaluator `location` blocks.
* [ ] `nginx -t` succeeds and Nginx has been reloaded.
* [ ] LTI component configured in the LMS with matching URL, Key, and Secret.

---


## 9. Concurrency Diagnostics and Load Testing

For classroom or MOOC deployments, the important signal is not only CPU/RAM usage but also whether all evaluator workers are occupied by long-running LLM calls. The dedicated receiver pool should remain responsive even when the evaluator pool is saturated.

Useful live checks:

```bash
# Show both fcgiwrap pools and any evaluator subprocesses
ps -eo pid,ppid,stat,etime,rss,%mem,%cpu,cmd | \
    grep -E 'fcgiwrap|evaluate-|lti-receiver' | grep -v grep

# Check both Unix sockets
ss -xl | grep fcgiwrap

# Watch Nginx for upstream timeouts or rate limiting
sudo tail -f /var/log/nginx/error.log
```

During a load test, an `upstream timed out` for `evaluate-*.py` means an evaluation exceeded the configured FastCGI timeout. An `upstream timed out` for `lti-receiver.py` is more serious because the receiver should be fast; with the isolated receiver pool it should normally remain at zero even when many evaluations are running.

The Python LLM request timeout defaults to 300 seconds (`api_timeout` in the evaluator configuration). Keep it aligned with, or slightly below, Nginx's evaluator `fastcgi_read_timeout` so that one layer does not abort substantially earlier than the other.

---


### Backup AI provider

If the main AI server is down, every grader (Sakai, Open edX, Moodle, generic) can retry the same correction with a
second provider: Gemini or another OpenAI-compatible server. It is configured **once** in `/var/secure/aigrader.env`:

```text
AI_FALLBACK_PROVIDER=google            # google (Gemini) or openai
AI_FALLBACK_API_KEY=...
AI_FALLBACK_MODEL=gemini-2.5-flash
# AI_FALLBACK_API_URL=https://other-server.example.org     # only for an OpenAI-compatible server (not OpenAI itself)
# AI_FALLBACK_TIMEOUT=120                                  # seconds, default 120
```

Without these lines nothing changes. A grader can have its own backup with `"fallback": {...}` in its `CONFIG`
(same keys as the main provider) or turn it off with `"fallback": False`.

The backup is used when the main provider is **down or refuses to serve**: connection errors, 5xx, 402 (no credit),
429 (rate limit), 401/403 (key) or 404 (model). It is **not** used on timeouts (the main one may only be slow and there
is no time left before the web server's 300 s) nor on 400/413/422 (the request itself is wrong).

Logs and reports: the main provider's failure is `event=ai_fallback` and the backup's call carries `fallback=1`. In the
reports, *Provider errors* only counts corrections the student did not get; the line *Main provider failed, backup
provider tried* and the table *MAIN PROVIDER FAILURES* show the rest. The alert still fires when the main provider is
down, as a `WARNING` if the backup is serving the students. Grades from two models can differ slightly.

## 10. Optional Lightweight Production Monitoring

For long-running MOOC installations, the repository includes optional low-overhead monitoring. It tracks evaluator concurrency, socket queues, long-running evaluations, memory/disk/load, Nginx errors, and real LTI usage by activity and evaluator.

The monitor does **not** call the LLM or generate synthetic traffic. Every 30 seconds, a short `systemd` oneshot service reads inexpensive local metrics (`/proc`, `ps`, `ss`, and `df`) and appends one CSV row. Nginx access/error logs remain the authoritative source for exact HTTP failures, timeouts, launches, and corrections.

Install or update it with:

```bash
sudo ./setup_monitoring.sh
```

The installer enables:

```text
lti-health-sample.timer      # sample every 30 seconds
lti-health-daily.timer       # daily report at 00:10
lti-health-weekly.timer      # weekly report every Monday at 08:00
lti-health-ai-watch.timer    # AI provider alert check every 5 minutes
lti-health-watchdog.timer    # health check every 5 minutes
```

Monthly raw metrics are stored in:

```text
/var/log/lti-health/metrics-YYYY-MM.csv
```

Daily and weekly reports are stored in:

```text
/var/log/lti-health/report-YYYY-MM-DD.txt
/var/log/lti-health/weekly-YYYY-Www.txt
```

The daily and weekly reports include a usage table derived from the existing Nginx access logs:

```text
Activity                              Launches Corrections    200    429    499    500    502    503    504  Other
/B2-writing-correction-LTI.html            812         226    220      0      3      0      0      0      3      0
```

They also include correction counts by `evaluate-*.py` script and, for the generic evaluator (where all activities share one script), the tables **BY COURSE AND ACTIVITY** (course, activity, evaluation used, OK / errors / without evaluation) and **BY EVALUATION**, built from the `ctx`, `link` and `tarea` fields of the events. The usage table above groups by page, so the generic evaluator is one row there. Note: the web server cuts long CGI stderr lines, so `aigrader.py` writes the important fields first (`ctx`, `link`, `kind`, `code`, `detail`) and the titles last. Query strings are not copied into reports, so LTI tokens are not retained by the monitoring reports.

The CSV fields are:

```text
timestamp,load1,mem_available_mb,disk_used_pct,evaluators,oldest_evaluator_sec,lti_receivers,fcgi_general,fcgi_receiver,queue_general,queue_receiver
```

The watchdog checks that the sampling and daily timers are active, both fcgiwrap pools are available, the latest sample is fresh, root filesystem usage is below the configured threshold, and yesterday's report exists after 02:00. It only sends a new alert when the detected problem changes, and sends a recovery message when monitoring becomes healthy again.

#### Watchdog alerts: certificate, nginx, memory and load

Besides those checks, the watchdog (every 5 minutes) looks at four things that the other reports only
show afterwards. Two outages are the reason: a certificate that expired and kept the activities
unreachable for almost two days without anyone noticing, and a memory exhaustion caused by building a
Docker image on the same machine.

| Alert | How it is detected | Default |
| :--- | :--- | :--- |
| Certificate about to expire | Connects to the HTTPS port and reads the certificate that is really **served** (not only the file on disk) | One e-mail when fewer than 21 days are left, then one per day when fewer than 7, and one when expired |
| Certificate does not verify | Chain and host name, as seen from the server (`TLS_VERIFY=0` turns it off for a private CA) | Alert |
| File renewed but not served | The certificate on the HTTPS port differs from `CERT_FILE` and the file is older than 10 minutes (nginx was not reloaded) | Alert |
| Nginx not answering | Nothing listens on the port, or no TLS handshake | Alert after 2 consecutive checks (5 minutes apart), so a reload does not trigger it |
| Low memory | `mem_available_mb` in the metrics CSV | Below 300 MB in 4 or more samples within the last 15 minutes |
| High load | `load1` in the metrics CSV | Above 20 in 4 or more samples within the last 15 minutes (`LOAD_ALERT=0` disables it) |

The certificate and nginx checks stay **off until `TLS_HOST` is set** in `/etc/lti-health/mail.env`; the
resource alerts are always on. All the settings, with their defaults, are listed in
`mail.env.example`:

```bash
sudo nano /etc/lti-health/mail.env      # TLS_HOST=yourserver.com and CERT_FILE=/path/to/fullchain.pem
```

An e-mail is sent only when the list of problems changes. Each problem is a fixed sentence, and the
figures (days left, lowest memory, fingerprints) go in a separate "Details" part that is **not**
compared, so a worsening episode does not send a second e-mail. To see what the watchdog would report
now, without sending anything or changing any state (an nginx failure is shown at the first check):

```bash
sudo env LTI_HEALTH_DRYRUN=1 TLS_HOST=yourserver.com CERT_FILE=/path/to/fullchain.pem /usr/local/sbin/lti-health-watchdog.sh
sudo env TLS_HOST=yourserver.com /usr/local/sbin/lti-health-watchdog.sh --tls-summary   # the line shown in the weekly report
```

If nginx listens only on the public address, set `TLS_CONNECT` to it (the default is `127.0.0.1`). The
weekly report has a **TLS CERTIFICATE** section with the date and the days left, so it is visible
without waiting for an alert.

Limits: the watchdog runs on the same machine, so it cannot warn in real time while that machine is hung
(the sampler itself stops), and the alert would arrive once it recovers. The only thing that sees an
outage as a student does is a check from **another machine**; if your institution has an external
monitor (Zabbix, Nagios, Uptime Kuma...), have it watch the HTTPS address and the certificate as well.
Renewing a certificate needs: the new file in place, `nginx -t && sudo systemctl reload nginx`, and a
check of what is served (`openssl s_client -connect yourserver.com:443 -servername yourserver.com`).

### Weekly email configuration

Email is optional. The installer places a template at:

```text
/etc/lti-health/mail.env.example
```

Copy it to the protected configuration file and edit the SMTP values:

```bash
sudo cp /etc/lti-health/mail.env.example /etc/lti-health/mail.env
sudo chmod 600 /etc/lti-health/mail.env
sudo editor /etc/lti-health/mail.env
```

Example:

```text
MAIL_TO=admin@example.org
MAIL_FROM=lti-health@example.org
SMTP_HOST=smtp.example.org
SMTP_PORT=587
SMTP_USER=example-user
SMTP_PASSWORD=change-me
SMTP_STARTTLS=true
SMTP_SSL=false
SMTP_TIMEOUT=20
```

Do not commit `/etc/lti-health/mail.env` or real credentials to Git. The mail sender uses only Python's standard library (`smtplib`), so no additional Python package is required.

The shipped `mail.env.example` leaves `MAIL_TO`, `MAIL_FROM` and `SMTP_HOST` empty: while any of them is empty **nothing is sent** (the reports are still written to `/var/log/lti-health`), so installing the monitoring never produces mail errors. The weekly service ends with an error (visible in `systemctl status`) if mail is configured but the message cannot be sent.

The weekly report covers the previous full ISO week (Monday to Sunday) and is run by `lti-health-weekly.timer` every Monday at 08:00. You can also generate it by hand, including for an older period:

```bash
sudo /usr/local/sbin/lti-health-weekly.sh                        # previous full week
sudo /usr/local/sbin/lti-health-weekly.sh 2026-09-28 2026-10-04  # explicit range
```

Evaluator scripts are recognised by the name prefix `evalua`, so both `evaluate-*.py` and `evalua-*.py` are counted in the reports, in the concurrency samples and in the usage table.

After configuring mail, test the complete weekly report without waiting for Monday:

```bash
sudo systemctl start lti-health-weekly.service
sudo systemctl status lti-health-weekly.service --no-pager
sudo cat "$(ls -1t /var/log/lti-health/weekly-*.txt | head -1)"
```

Useful checks:

```bash
systemctl list-timers --all | grep lti-health
sudo tail /var/log/lti-health/metrics-$(date +%Y-%m).csv
sudo cat "$(ls -1t /var/log/lti-health/report-*.txt | head -1)"
sudo systemctl start lti-health-watchdog.service
sudo journalctl -u lti-health-watchdog.service -n 30 --no-pager
sudo env LTI_HEALTH_DRYRUN=1 TLS_HOST=yourserver.com /usr/local/sbin/lti-health-watchdog.sh   # what it would report now
```

To test the Nginx usage parser for a specific day:

```bash
sudo /usr/local/sbin/lti-health-log-stats.py --start 2026-09-29 --end 2026-09-29
```

### AI provider failures: report section and e-mail alert

The evaluator CGI scripts always answer HTTP 200, even when the AI provider fails (the error is inside the JSON), so the Nginx access log cannot show provider outages. To make them visible, `aigrader.py` writes **one line per AI call** to stderr, which Nginx already keeps in its error log (no extra file or permission is needed):

```text
[lti-ai-grader] event=ai_error ts=2026-10-16T01:53:59+0200 script=evalua-x.py provider=openai model=poligpt-code kind=HTTPError code=500 ms=25 detail=...
```

| Event | Meaning |
| :--- | :--- |
| `ai_ok` | The provider answered (with the response time in `ms`) |
| `ai_error` | The call failed: HTTP error (with the provider's own message), timeout, no connection, malformed answer |
| `no_grade` | The model answered but without the grade line (nothing is sent to the LMS) |
| `lms_grade_failed` | The grade could not be delivered to the LMS. The event carries a `reason`: `url_without_domain` (relative outcome URL, typical of launches from Studio), `no_outcome_url`, `no_session` (the launch session had expired, so the outcome URL was unknown), `url_not_https`, `domain_not_allowed` (with the domain), `no_secret` (with the consumer key), `http_error` (with the code and the LMS message), `unexpected_status`, `lms_reported_failure` (HTTP 200 but the LMS reports failure) or `exception` |
| `session_missing` | A session token was sent but its session file does not exist |
| `cgi_error` | Unexpected error in the grader |

Events never contain the student's text, and API keys or bearer tokens that appear in an error message are masked. The daily and weekly reports get an **AI PROVIDER** section: calls, errors and error rate, grades not delivered to the LMS grouped by reason, errors grouped by cause, a table by evaluator script, response times (median, p95, maximum) and, in the weekly report, a day-by-day table.

`lti-health-ai-watch.timer` runs `lti-health-ai-events.py watch` every 5 minutes. It sends **one** e-mail, with the most recent error, the failures by cause, the evaluators affected and the last successful call, in either of two cases, always within the last **30** minutes: the last **3** AI calls in a row failed (the provider is down), or at least **3** of the last **8** calls failed even with successful calls in between (the provider fails intermittently, which the first rule never sees). It sends **one more** when the provider answers again: at the first successful call after an outage, and, after intermittent failures, once fewer than 3 of the last 8 calls fail (a single lucky success in the middle of failures does not end the alert). After a "recovered" message the failures already reported are not counted again, and nothing is repeated while the problem continues. If the e-mail cannot be sent, the service ends with an error and tries again on the next run. Without SMTP configured nothing is sent, and the message is only saved in `/var/log/lti-health/ai-alert.txt`. The thresholds can be changed in `/etc/lti-health/mail.env`:

```text
AI_ALERT_CONSECUTIVE=3
AI_ALERT_RATE_FAILS=3      # 0 turns the intermittent-failure rule off
AI_ALERT_RATE_OF=8
AI_ALERT_WINDOW_MIN=30
```

This needs the updated `aigrader.py` in `/usr/lib/cgi-bin/` (compare it with your installed copy first, since it may contain local settings). Useful commands:

```bash
sudo /usr/local/sbin/lti-health-ai-events.py report --start 2026-10-12 --end 2026-10-16
sudo /usr/local/sbin/lti-health-ai-events.py watch --dry-run   # shows what it would do, sends nothing
sudo grep 'lti-ai-grader\] event=ai_error' /var/log/nginx/error.log | tail
```

The statistics only cover the period for which Nginx keeps its error log. The reports also show the fcgiwrap pools as "most processes seen" (workers plus one master) and the samples with no process; `fcgiwrap` is socket-activated, so after a reboot a pool is not running until its first request.

Monitoring data older than approximately 400 days is removed by the daily job. Monitoring is optional and can be disabled without affecting the grader:

```bash
sudo systemctl disable --now \
  lti-health-sample.timer \
  lti-health-daily.timer \
  lti-health-weekly.timer \
  lti-health-watchdog.timer
```

---

## 11. Dynamic Task Definition (Advanced Use)

It is possible to dynamically override the task instructions (`taskHTML`) and the `initialValue` template without modifying the shared HTML file. This allows you to **reuse the same LTI tool and exam interface** across different Open edX units while grading entirely different prompts.

To achieve this:
1.  In Open edX, place a **Text component** in the unit immediately **before** the LTI component. Usually the task is defined in this component in html.
2.  In the HTML editor of that text component, include a JavaScript function that overrides the global configuration variables of the grader with the same definition but in plain text.
3.  The repository includes a specific HTML file example demonstrating how to implement this script.

This method enables high scalability, as a single deployment of the evaluator can handle a diverse range of specific writing tasks across an entire course.

## 12. Tests

`tests/test_lti_oauth_signature.py` checks that the OAuth 1.0 signature of the LTI grade passback verifies exactly as Open edX verifies it (same body-hash and HMAC-SHA1 checks as `xblock-lti-consumer`), including secrets and consumer keys with special characters and body hashes that contain `/`:

```bash
pip install oauthlib
python3 -m unittest discover -s tests -v
```

It guards against a bug that made about one grade in three fail: the OAuth parameters were percent-encoded with `urllib.parse.quote()`, which leaves `/` unencoded, so whenever the base64 `oauth_body_hash` contained a `/` Open edX computed a different signature and answered HTTP 500 (`OAuth signature verification has failed`). The grade never reached the gradebook, and the evaluator still showed the correction to the student. In the `lms_grade_failed` events this appears as `reason=http_error code=500`.

`tests/test_watchdog.py` checks the monitoring watchdog against **real certificates** served by a local `openssl s_server`: a healthy server, a certificate with 15, 4 and 0 days left (one e-mail at each stage, not one per run), a renewed file that nginx did not reload, nginx down (only reported after two consecutive checks), a certificate that does not verify, low memory and high load from a synthetic metrics file, the dry-run mode and the weekly report section. It uses a fake mailer and a temporary directory, so nothing is sent. It needs `openssl` and `pip install cryptography`:

```bash
python3 tests/test_watchdog.py
```

`tests/test_session_renewal.py` covers how the LTI session is handled: the session file is read **before** the AI call (so a correction that takes minutes cannot lose it if the receiver's cleanup runs meanwhile), it is renewed every time it is used, a missing or damaged file is reported as `lms_grade_failed` with the reason `no_session`, and a token cannot point outside the session directory. It also checks the receiver's cleanup. It runs with the rest (`python3 -m unittest discover -s tests -v`).

`tests/test_ai_watch.py` covers the e-mail alerts about the AI provider (both rules, recovery, no repeated mail, thresholds, state files from older versions) with a fake mailer, and `tests/test_ai_timeout.py` how `aigrader.py` reports an AI call that exceeded `api_timeout`:

```bash
python3 -m unittest tests.test_ai_watch tests.test_ai_timeout
```
