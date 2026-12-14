"""Teachers' tasks: store, configurator API (lti-tareas.py), receiver gate/nonces and the rubric in aigrader.py.

Run:   python3 -m unittest discover -s tests -v
"""
import contextlib
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, ROOT)
import tareas_store as store                                    # noqa: E402


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, filename))
    module = importlib.util.module_from_spec(spec)
    saved = sys.stdout
    spec.loader.exec_module(module)
    module._wrapper_keepalive = sys.stdout
    sys.stdout = saved
    return module


TEACHER = "http://purl.imsglobal.org/vocab/lis/v2/membership#Instructor"
LEARNER = "http://purl.imsglobal.org/vocab/lis/v2/membership#Learner"


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tareas = os.path.join(self._tmp.name, "tareas")
        self.sessions = os.path.join(self._tmp.name, "sessions")
        os.makedirs(self.sessions)

    def tearDown(self):
        self._tmp.cleanup()

    def session(self, token, roles=TEACHER, ctx="ESP_0_3701", sig="ok", **extra):
        params = dict({"context_id": ctx, "context_title": "Curso A", "roles": roles, "oauth_consumer_key": "sakai_key",
                       "resource_link_id": "content:9995", "resource_link_title": "Examen final"}, **extra)
        with open(os.path.join(self.sessions, token + ".json"), "w") as f:
            json.dump({"lti_params": params, "sig": sig}, f)


class StoreTest(Base):
    def test_save_load_roundtrip_and_isolation_between_courses(self):
        self.assertEqual(store.save("A", "examen-b2", "Enunciado ñ", "Rúbrica", self.tareas), (True, None))
        task = store.load("A", "examen-b2", self.tareas)
        self.assertEqual((task["enunciado"], task["rubrica"]), ("Enunciado ñ", "Rúbrica"))
        self.assertIsNone(store.load("B", "examen-b2", self.tareas))           # another course
        self.assertEqual([t["name"] for t in store.list_for_context("A", self.tareas)], ["examen-b2"])
        self.assertEqual(store.list_for_context("B", self.tareas), [])

    def test_names_cannot_escape_or_be_odd(self):
        for bad in ("../x", "a/b", "", " x", "x y", ".hidden", "a" * 65, None, 5):
            self.assertFalse(store.valid_name(bad), bad)
            self.assertEqual(store.save("A", bad, "e", "r", self.tareas)[0], False)
        self.assertEqual(os.listdir(self.tareas) if os.path.isdir(self.tareas) else [], [])

    def test_limits_files_are_private_and_replace_is_atomic(self):
        self.assertEqual(store.save("A", "t", "x" * 20001, "", self.tareas), (False, "enunciado_too_long"))
        self.assertEqual(store.save("A", "t", "", "x" * 40001, self.tareas), (False, "rubrica_too_long"))
        store.save("A", "t", "uno", "r", self.tareas)
        store.save("A", "t", "dos", "r", self.tareas)
        self.assertEqual(store.load("A", "t", self.tareas)["enunciado"], "dos")
        files = os.listdir(self.tareas)
        self.assertEqual(len(files), 1)
        self.assertEqual(oct(os.stat(os.path.join(self.tareas, files[0])).st_mode & 0o777), "0o600")

    def test_activities_registry_assignment_and_delete(self):
        store.save("A", "t", "e", "r", self.tareas)
        store.record_link("A", "content:1", "Examen", True, base=self.tareas, now=100)
        store.record_link("A", "content:1", "Examen (renombrado)", True, base=self.tareas, now=200)
        store.record_link("A", "content:2", "Práctica", False, tarea_param="t", base=self.tareas, now=300)
        rows = store.links("A", self.tareas)
        self.assertEqual([(r["link"], r["n"], r["title"]) for r in rows],
                         [("content:2", 0, "Práctica"), ("content:1", 2, "Examen (renombrado)")])   # title follows the LMS
        self.assertEqual(store.links("B", self.tareas), [])                                        # another course
        self.assertEqual(store.assign("A", "content:1", "t", self.tareas), (True, None))
        self.assertEqual(store.assign("A", "content:1", "no-existe", self.tareas), (False, "not_found"))
        self.assertEqual(store.assign("A", "content:99", "t", self.tareas), (False, "unknown_link"))   # never seen
        self.assertEqual(store.assign("B", "content:1", "t", self.tareas)[0], False)                   # not B's task
        self.assertEqual(len(store.usage("A", "t", self.tareas)), 2)       # assigned (1) + named in the launch (2)
        self.assertEqual(store.list_for_context("A", self.tareas)[0]["activities"], 2)
        store.record_link("A", "content:1", "Examen", True, base=self.tareas, now=400)                 # keeps the assignment
        self.assertEqual([r["tarea"] for r in store.links("A", self.tareas) if r["link"] == "content:1"], ["t"])
        store.save("A", "t", "nuevo", "r", self.tareas)                                                 # saving keeps it too
        self.assertEqual(len(store.usage("A", "t", self.tareas)), 2)
        self.assertTrue(store.delete("A", "t", self.tareas))
        self.assertEqual([r["tarea"] for r in store.links("A", self.tareas) if r["link"] == "content:1"], [None])
        self.assertFalse(store.delete("A", "t", self.tareas))
        self.assertEqual(store.assign("A", "content:1", None, self.tareas), (True, None))

    def test_page_language_is_stored_validated_and_sent_to_the_student(self):
        self.assertEqual(store.save("A", "t", "e", "r", self.tareas, lang="va"), (True, None))
        self.assertEqual(store.load("A", "t", self.tareas)["lang"], "va")
        self.assertEqual(store.list_for_context("A", self.tareas)[0]["lang"], "va")
        self.assertEqual(store.save("A", "t", "e", "r", self.tareas, lang="fr"), (False, "bad_lang"))
        self.assertEqual(store.load("A", "t", self.tareas)["lang"], "va")                  # a bad save changes nothing
        self.assertEqual(store.save("A", "u", "e", "r", self.tareas), (True, None))        # default: the browser's language
        self.assertEqual(store.load("A", "u", self.tareas)["lang"], "")

    def test_forget_an_activity(self):
        store.save("A", "t", "e", "r", self.tareas)
        store.record_link("A", "content:1", "Borrada", True, base=self.tareas)
        store.record_link("A", "content:2", "Viva", True, base=self.tareas)
        store.assign("A", "content:1", "t", self.tareas)
        self.assertFalse(store.forget_link("B", "content:1", self.tareas))          # another course cannot
        self.assertTrue(store.forget_link("A", "content:1", self.tareas))
        self.assertFalse(store.forget_link("A", "content:1", self.tareas))          # already gone
        self.assertEqual([r["link"] for r in store.links("A", self.tareas)], ["content:2"])
        self.assertIsNotNone(store.load("A", "t", self.tareas))                      # the evaluation stays
        self.assertEqual(store.find_task({"context_id": "A", "resource_link_id": "content:1"}, "ok", self.tareas), (None, None))
        store.record_link("A", "content:1", "Borrada", True, base=self.tareas)       # opened again: listed, unassigned
        self.assertEqual([r["tarea"] for r in store.links("A", self.tareas) if r["link"] == "content:1"], [None])

    def test_registry_does_not_grow_without_limit(self):
        for i in range(store.MAX_LINKS_PER_COURSE + 20):
            store.record_link("A", f"content:{i}", "x", True, base=self.tareas)
        self.assertEqual(len(store.links("A", self.tareas)), store.MAX_LINKS_PER_COURSE)
    def test_roles(self):
        self.assertTrue(store.is_teacher(TEACHER))
        self.assertTrue(store.is_teacher("Instructor,urn:lti:role:ims/lis/Instructor"))
        self.assertFalse(store.is_teacher(LEARNER))
        self.assertFalse(store.is_teacher("Student,Learner"))
        self.assertFalse(store.is_teacher(None))

    def test_session_token_cannot_point_outside_the_folder(self):
        self.session("abc123")
        self.assertIsNotNone(store.read_session("abc123", self.sessions))
        for bad in ("../abc123", "abc/../abc123", "", None, "a" * 65, "abc 123"):
            self.assertIsNone(store.read_session(bad, self.sessions), bad)

    def test_find_task_priority_and_verification(self):
        store.save("ESP", "param-task", "E1", "R1", self.tareas)
        store.save("ESP", "assigned-task", "E2", "R2", self.tareas)
        store.record_link("ESP", "content:7", "Examen", True, base=self.tareas)
        store.assign("ESP", "content:7", "assigned-task", self.tareas)
        launch = {"context_id": "ESP", "resource_link_id": "content:7"}
        self.assertEqual(store.find_task(launch, "ok", self.tareas)[0], "assigned-task")                 # by activity
        self.assertEqual(store.find_task(dict(launch, custom_tarea="param-task"), "ok", self.tareas)[0], "param-task")   # param wins
        self.assertEqual(store.find_task(dict(launch, resource_link_id="content:8"), "ok", self.tareas), (None, None))
        name, task = store.find_task(dict(launch, custom_tarea="ghost"), "ok", self.tareas)
        self.assertEqual((name, task), ("ghost", None))
        self.assertIsNone(store.find_task(dict(launch, context_id="OTHER"), "ok", self.tareas)[1])      # other course
        for sig in (None, "unsigned", "bad_signature"):
            self.assertEqual(store.find_task(launch, sig, self.tareas), (None, None))


class ApiTest(Base):
    @classmethod
    def setUpClass(cls):
        cls.api = load("lti_tareas_test", "lti-tareas.py")

    def call(self, token, **body):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            status, payload = self.api.handle(dict(body, token=token), self.sessions, self.tareas)
        return status, payload, err.getvalue()

    def test_teacher_can_save_list_get_delete(self):
        self.session("t1")
        self.assertEqual(self.call("t1", action="save", name="ex1", enunciado="E", rubrica="R")[0], 200)
        status, payload, _ = self.call("t1", action="list")
        self.assertEqual((status, [t["name"] for t in payload["tareas"]], payload["context_title"]), (200, ["ex1"], "Curso A"))
        self.assertEqual(self.call("t1", action="get", name="ex1")[1]["rubrica"], "R")
        self.assertEqual(self.call("t1", action="delete", name="ex1")[0], 200)
        self.assertEqual(self.call("t1", action="get", name="ex1")[0], 404)

    def test_student_cannot_use_it(self):
        self.session("s1", roles=LEARNER)
        status, payload, log = self.call("s1", action="save", name="ex1", enunciado="E", rubrica="R")
        self.assertEqual((status, payload["error"]), (403, "not_teacher"))
        self.assertIn("event=task_denied", log)
        self.assertEqual(store.list_for_context("ESP_0_3701", self.tareas), [])

    def test_unverified_or_missing_session_is_refused(self):
        self.session("u1", sig="unsigned")
        self.session("u2", sig=None)
        self.assertEqual(self.call("u1", action="list")[0], 403)
        self.assertEqual(self.call("u2", action="list")[0], 403)
        self.assertEqual(self.call("nope", action="list")[0], 401)
        self.assertEqual(self.call("", action="list")[0], 401)

    def test_the_course_comes_from_the_session_not_from_the_request(self):
        self.session("a", ctx="CURSO_A")
        self.session("b", ctx="CURSO_B")
        self.call("a", action="save", name="ex", enunciado="de A", rubrica="rubrica A")
        self.assertEqual(self.call("b", action="get", name="ex")[0], 404)
        self.assertEqual(self.call("b", action="get", name="ex", context_id="CURSO_A")[0], 404)   # ignored
        self.call("b", action="save", name="ex", enunciado="de B", rubrica="rubrica B", context_id="CURSO_A")
        self.assertEqual(self.call("a", action="get", name="ex")[1]["enunciado"], "de A")
        self.assertEqual(self.call("b", action="get", name="ex")[1]["enunciado"], "de B")

    def test_teacher_assigns_a_task_to_an_activity(self):
        self.session("t1")
        store.record_link("ESP_0_3701", "content:9995", "Examen", True, base=self.tareas)
        self.call("t1", action="save", name="ex1", enunciado="E", rubrica="R")
        status, payload, log = self.call("t1", action="links")
        self.assertEqual((status, [(r["link"], r["tarea"]) for r in payload["links"]]), (200, [("content:9995", None)]))
        self.assertEqual(self.call("t1", action="assign", link="content:9995", name="ex1")[0], 200)
        self.assertIn("event=task_assigned", self.call("t1", action="assign", link="content:9995", name="ex1")[2])
        self.assertEqual(self.call("t1", action="links")[1]["links"][0]["tarea"], "ex1")
        self.assertEqual(self.call("t1", action="assign", link="content:9995", name=None)[0], 200)      # unassign
        self.assertEqual(self.call("t1", action="assign", link="content:0", name="ex1")[1]["error"], "unknown_link")
        self.assertEqual(self.call("t1", action="assign", link="content:9995", name="ghost")[1]["error"], "not_found")

    def test_teacher_forgets_an_activity(self):
        self.session("t1"); self.session("s", roles=LEARNER)
        store.record_link("ESP_0_3701", "content:9", "Vieja", True, base=self.tareas)
        self.assertEqual(self.call("s", action="forget", link="content:9")[0], 403)
        status, _, log = self.call("t1", action="forget", link="content:9")
        self.assertEqual(status, 200)
        self.assertIn("event=link_forgotten", log)
        self.assertEqual(self.call("t1", action="forget", link="content:9")[0], 404)
        self.assertEqual(self.call("t1", action="links")[1]["links"], [])

    def test_assignments_are_private_to_the_course_and_to_teachers(self):
        self.session("a", ctx="CURSO_A")
        self.session("b", ctx="CURSO_B")
        self.session("s", ctx="CURSO_A", roles=LEARNER)
        store.record_link("CURSO_A", "content:1", "X", True, base=self.tareas)
        self.call("a", action="save", name="ex", enunciado="E", rubrica="R")
        self.assertEqual(self.call("b", action="links")[1]["links"], [])
        self.assertEqual(self.call("b", action="assign", link="content:1", name="ex")[0], 404)
        self.assertEqual(self.call("s", action="assign", link="content:1", name="ex")[0], 403)
        self.assertEqual(self.call("s", action="links")[0], 403)

    def test_page_language_through_the_api(self):
        self.session("t1")
        self.assertEqual(self.call("t1", action="save", name="ex", enunciado="E", rubrica="R", lang="en")[0], 200)
        self.assertEqual(self.call("t1", action="get", name="ex")[1]["lang"], "en")
        status, payload, _ = self.call("t1", action="save", name="ex", enunciado="E", rubrica="R", lang="klingon")
        self.assertEqual((status, payload["error"]), (400, "bad_lang"))

    def test_bad_input_and_log_has_no_texts(self):
        self.session("t1")
        self.assertEqual(self.call("t1", action="save", name="../x", enunciado="E", rubrica="R")[1]["error"], "bad_name")
        self.assertEqual(self.call("t1", action="boom")[1]["error"], "bad_action")
        _, _, log = self.call("t1", action="save", name="ex1", enunciado="SECRETO-ENUNCIADO", rubrica="SECRETA-RUBRICA")
        self.assertIn("event=task_saved", log)
        self.assertNotIn("SECRET", log)


class ReceiverTest(Base):
    @classmethod
    def setUpClass(cls):
        cls.r = load("lti_receiver_tareas_test", "lti-receiver.py")

    def setUp(self):
        super().setUp()
        self.r.NONCE_DIR = os.path.join(self._tmp.name, "nonces")
        self.r.store = store
        self._orig_dir = store.TAREAS_DIR
        store.TAREAS_DIR = self.tareas

    def tearDown(self):
        store.TAREAS_DIR = self._orig_dir
        super().tearDown()

    def test_nonce_can_be_used_only_once(self):
        self.assertTrue(self.r.register_nonce("sakai_key", "n1"))
        self.assertFalse(self.r.register_nonce("sakai_key", "n1"))
        self.assertTrue(self.r.register_nonce("sakai_key", "n2"))
        self.assertTrue(self.r.register_nonce("other_key", "n1"))
        self.assertFalse(self.r.register_nonce("sakai_key", ""))

    def test_old_nonces_are_forgotten(self):
        self.r.register_nonce("k", "old")
        path = os.path.join(self.r.NONCE_DIR, os.listdir(self.r.NONCE_DIR)[0])
        os.utime(path, (1, 1))
        self.assertTrue(self.r.register_nonce("k", "new"))
        self.assertFalse(os.path.exists(path))

    def test_configurator_gate(self):
        teacher = {"roles": TEACHER, "oauth_consumer_key": "sakai_key", "oauth_nonce": "z1"}
        self.assertIsNone(self.r.config_page_problem("ok", teacher))
        self.assertIn("already used", self.r.config_page_problem("ok", teacher))             # replay
        self.assertIn("Invalid LTI signature", self.r.config_page_problem("unsigned", dict(teacher, oauth_nonce="z2")))
        self.assertIn("Invalid LTI signature", self.r.config_page_problem("bad_signature", dict(teacher, oauth_nonce="z3")))
        self.assertIn("teachers only", self.r.config_page_problem("ok", dict(teacher, roles=LEARNER, oauth_nonce="z4")))

    def test_student_gets_only_the_statement_never_the_rubric(self):
        store.save("ESP_0_3701", "ex1", "Escribe 200 palabras", "RUBRICA-SECRETA", self.tareas)
        params = {"context_id": "ESP_0_3701", "custom_tarea": "ex1", "roles": LEARNER,
                  "resource_link_id": "content:9995", "resource_link_title": "Examen"}
        task = self.r.task_for_launch(params, "ok")
        self.assertEqual(task, {"name": "ex1", "enunciado": "Escribe 200 palabras", "lang": ""})
        store.save("ESP_0_3701", "ex1", "Escribe 200 palabras", "RUBRICA-SECRETA", self.tareas, lang="va")
        self.assertEqual(self.r.task_for_launch(params, "ok")["lang"], "va")
        self.assertNotIn("RUBRICA-SECRETA", self.r.js_json(task))
        self.assertEqual(self.r.task_for_launch(dict(params, custom_tarea="otra"), "ok"), {"name": "otra", "missing": True})

    def test_activities_are_noted_only_for_verified_launches_to_the_evaluator(self):
        params = {"context_id": "ESP_0_3701", "roles": LEARNER, "resource_link_id": "content:9995",
                  "resource_link_title": "Examen", "file": "/evaluador-generico.html"}
        self.r.note_activity(params, None)                                          # not verified
        self.r.note_activity(dict(params, file="/B2-writing-correction-LTI.html"), "ok")    # another page
        self.assertEqual(store.links("ESP_0_3701", self.tareas), [])
        self.r.note_activity(params, "ok")
        self.r.note_activity(dict(params, roles=TEACHER), "ok")
        (row,) = store.links("ESP_0_3701", self.tareas)
        self.assertEqual((row["link"], row["title"], row["n"]), ("content:9995", "Examen", 1))   # teacher launch does not count
    def test_intermediate_page_language(self):
        pl = self.r.page_language
        self.assertEqual(pl({"lang": "va"}, "en-GB,en;q=0.9"), "va")                 # the teacher's choice wins
        self.assertEqual(pl({"lang": ""}, "es-ES,es;q=0.9"), "es")                   # automatic: the browser's language
        self.assertEqual(pl(None, "ca-ES,ca;q=0.9,es;q=0.8"), "va")                  # Catalan browsers get Valencian
        self.assertEqual(pl(None, "fr-FR,fr;q=0.9,en;q=0.5"), "en")                  # first supported language, in order
        self.assertEqual(pl(None, ""), "en")
        self.assertEqual(pl({"lang": "xx"}, "es"), "es")                             # an unknown value is ignored
        for lang, texts in self.r.STATUS_TEXT.items():
            self.assertEqual(set(texts), {"lti", "partial", "standalone", "loading"}, lang)

    def test_unverified_launch_gets_no_task(self):
        store.save("ESP_0_3701", "ex1", "E", "R", self.tareas)
        params = {"context_id": "ESP_0_3701", "custom_tarea": "ex1"}
        for sig in (None, "unsigned", "bad_signature"):
            self.assertIsNone(self.r.task_for_launch(params, sig))
        # verified but nothing named or assigned: the page is told there is no task
        self.assertEqual(self.r.task_for_launch({"context_id": "ESP_0_3701", "resource_link_id": "content:1"}, "ok"),
                         {"name": None, "missing": True})
    def test_refusal_notices_come_in_the_three_languages(self):
        for key, words in (("signature", ("Firma", "Invalid", "Signatura")), ("teachers", ("profesorado", "teachers", "professorat")),
                           ("replay", ("ya se había", "already used", "ja s'havia"))):
            for word in words:
                self.assertIn(word, self.r.MESSAGES[key])

    def test_js_json_cannot_break_out_of_the_script(self):
        out = self.r.js_json({"enunciado": "</script><script>alert(1)</script>   & <!--"})
        for forbidden in ("</", "<script", "<!--", " "):
            self.assertNotIn(forbidden, out)
        self.assertEqual(json.loads(out)["enunciado"], "</script><script>alert(1)</script>   & <!--")

    def test_target_name(self):
        self.assertEqual(self.r.target_name({"file": "/configurador.html"}), "configurador.html")
        self.assertEqual(self.r.target_name({"file": "/../x/configurador.html"}), "configurador.html")
        self.assertEqual(self.r.target_name({}), os.path.basename(self.r.REDIRECT_URL))


class GraderTaskTest(Base):
    @classmethod
    def setUpClass(cls):
        cls.g = load("aigrader_tareas_test", "aigrader.py")

    def test_rubric_is_added_to_the_instructions_in_one_pass(self):
        config = {"system_instructions": "INSTR {rubrica}"}
        task = {"enunciado": "E {instrucciones}", "rubrica": "R {enunciado}"}
        text = self.g.config_with_task(config, task)["system_instructions"]
        self.assertIn("INSTR {rubrica}", text)            # markers inside the values are not expanded
        self.assertIn("E {instrucciones}", text)
        self.assertIn("R {enunciado}", text)
        self.assertEqual(config["system_instructions"], "INSTR {rubrica}")      # the config is not modified

    def test_custom_template(self):
        config = {"system_instructions": "I", "task_template": "<{instrucciones}|{enunciado}|{rubrica}>"}
        self.assertEqual(self.g.config_with_task(config, {"enunciado": "E", "rubrica": "R"})["system_instructions"], "<I|E|R>")

    def test_load_task_requires_verified_signature(self):
        store.save("ESP", "t", "E", "R", self.tareas)
        config = {"tareas_dir": self.tareas}
        params = {"context_id": "ESP", "custom_tarea": "t", "_sig": "ok"}
        self.assertEqual(self.g.load_task(params, config)[1]["rubrica"], "R")
        for sig in (None, "unsigned", "bad_signature"):
            self.assertEqual(self.g.load_task(dict(params, _sig=sig), config), (None, None))
        self.assertIsNone(self.g.load_task(dict(params, context_id="OTRO"), config)[1])
    def run_grader(self, config, data, session=None):
        """Runs aigrader.run() with a fake AI and returns (answer dict, prompts sent, log text)."""
        prompts, sent = [], []
        g = self.g
        saved = (g.call_ai_api, g.send_grade_to_lti, g.setup_environment)
        g.call_ai_api = lambda text, cfg: (prompts.append(cfg["system_instructions"]),
                                           {"success": True, "feedback": "NOTA_FINAL: 4/5\nbien"})[1]
        g.send_grade_to_lti = lambda *a, **k: (sent.append(a), True)[1]
        g.setup_environment = lambda debug: None
        if session:
            self.session("tok", **session)
        body = json.dumps(dict(data, session_token="tok" if session else ""))
        os.environ.update(REQUEST_METHOD="POST", CONTENT_LENGTH=str(len(body.encode())))
        out, err, stdin = io.StringIO(), io.StringIO(), sys.stdin
        sys.stdin = io.StringIO(body)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                g.run(dict(config, session_dir=self.sessions, tareas_dir=self.tareas, grade_identifier="NOTA_FINAL"))
        finally:
            sys.stdin = stdin
            g.call_ai_api, g.send_grade_to_lti, g.setup_environment = saved
            g.set_log_context({})
        text = out.getvalue()
        return json.loads(text[text.index("{"):]), prompts, sent, err.getvalue()

    def sess(self, **kw):
        base = dict(roles=LEARNER, sig="ok", custom_tarea="ex1", lis_result_sourcedid="sid",
                    lis_outcome_service_url="https://lms/outcomes")
        return dict(base, **kw)

    CONFIG = {"system_instructions": "INSTR", "send_grade_to_lms": True, "require_task": True,
              "lti_consumer_secrets": {"sakai_key": "s"}}

    def test_generic_grader_uses_the_rubric_and_sends_the_grade(self):
        store.save("ESP_0_3701", "ex1", "ENUNCIADO-X", "RUBRICA-X", self.tareas)
        answer, prompts, sent, log = self.run_grader(self.CONFIG, {"studentInput": "mi texto"}, self.sess())
        self.assertTrue(answer["success"])
        self.assertIn("RUBRICA-X", prompts[0])
        self.assertIn("ENUNCIADO-X", prompts[0])
        self.assertEqual(len(sent), 1)
        self.assertNotIn("RUBRICA-X", json.dumps(answer))            # the browser never gets the rubric
        self.assertIn("event=task_used", log)
        self.assertIn("ctx=ESP_0_3701", log)

    def test_fails_closed_without_task(self):
        store.save("ESP_0_3701", "ex1", "E", "R", self.tareas)
        cases = [(None, "no_session"), (self.sess(custom_tarea=None), "no_assignment"),
                 (self.sess(sig="unsigned"), "not_verified"), (self.sess(custom_tarea="otra"), "task_not_found")]
        for session, reason in cases:
            answer, prompts, sent, log = self.run_grader(self.CONFIG, {"studentInput": "mi texto"}, session)
            self.assertEqual((answer["success"], answer["error_code"]), (False, "no_task"), reason)
            self.assertEqual((prompts, sent), ([], []), reason)       # the AI is not called
            self.assertIn(f"reason={reason}", log)

    def test_old_graders_do_not_need_a_task(self):
        config = dict(self.CONFIG, require_task=False)
        answer, prompts, _, _ = self.run_grader(config, {"studentInput": "mi texto"}, None)
        self.assertTrue(answer["success"])
        self.assertEqual(prompts, ["INSTR"])

    def test_task_assigned_to_the_activity_is_used_without_any_parameter(self):
        store.save("ESP_0_3701", "ex1", "ENUNCIADO-Y", "RUBRICA-Y", self.tareas)
        store.record_link("ESP_0_3701", "content:9995", "Examen", True, base=self.tareas)
        store.assign("ESP_0_3701", "content:9995", "ex1", self.tareas)
        session = self.sess(custom_tarea=None, resource_link_id="content:9995")
        answer, prompts, sent, _ = self.run_grader(self.CONFIG, {"studentInput": "mi texto"}, session)
        self.assertTrue(answer["success"])
        self.assertIn("RUBRICA-Y", prompts[0])
        self.assertEqual(len(sent), 1)
    def test_practice_launch_does_not_try_to_send_a_grade(self):
        store.save("ESP_0_3701", "ex1", "E", "R", self.tareas)
        session = self.sess(lis_result_sourcedid=None, roles=LEARNER)
        session.pop("lis_result_sourcedid")
        answer, _, sent, log = self.run_grader(self.CONFIG, {"studentInput": "mi texto"}, session)
        self.assertTrue(answer["success"])
        self.assertEqual(sent, [])
        self.assertIn("event=lms_grade_skipped", log)
        self.assertNotIn("lms_grade_failed", log)


try:
    from oauthlib.oauth1 import Client, SIGNATURE_TYPE_BODY
except ImportError:      # pragma: no cover
    Client = None
import time
import urllib.parse


@unittest.skipIf(Client is None, "oauthlib is not installed (pip install oauthlib)")
class LaunchEndToEndTest(Base):
    """A signed launch goes through lti-receiver.py main() exactly as nginx/fcgiwrap would run it."""
    SECRET = "sakai-secret"

    @classmethod
    def setUpClass(cls):
        cls.r = load("lti_receiver_e2e_test", "lti-receiver.py")

    def setUp(self):
        super().setUp()
        r = self.r
        env_file = os.path.join(self._tmp.name, "aigrader.env")
        with open(env_file, "w") as f:
            f.write(f"LTI_SAKAI_SECRET={self.SECRET}\n")
        self._saved = {k: getattr(r, k) for k in ("ENV_FILE", "SESSION_DIR", "NONCE_DIR", "SIGNATURE_MODE",
                                                  "SIGNATURE_ENFORCE_FOR", "ALLOWED_ORIGINS", "store")}
        r.ENV_FILE, r.SESSION_DIR, r.NONCE_DIR = env_file, self.sessions, os.path.join(self._tmp.name, "nonces")
        r.SIGNATURE_MODE, r.SIGNATURE_ENFORCE_FOR, r.ALLOWED_ORIGINS = "log", ["sakai_key"], ["https://poliformat.upv.es"]
        r.store = store
        self._store_dir, store.TAREAS_DIR = store.TAREAS_DIR, self.tareas
        self._env = dict(os.environ)
        self._stdin = sys.stdin

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(self.r, k, v)
        store.TAREAS_DIR = self._store_dir
        os.environ.clear()
        os.environ.update(self._env)
        sys.stdin = self._stdin
        super().tearDown()

    def launch(self, fields, target="/evaluador-generico.html", secret=None):
        url = "https://tool.example.org/cgi-bin/lti-receiver.py?file=" + target
        client = Client("sakai_key", client_secret=secret or self.SECRET, signature_type=SIGNATURE_TYPE_BODY,
                        timestamp=str(int(time.time())))
        _, _, body = client.sign(url, http_method="POST", body=urllib.parse.urlencode(fields),
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
        return self.send(body, "file=" + target)

    def send(self, body, query):
        data = body.encode()
        os.environ.update(REQUEST_METHOD="POST", CONTENT_LENGTH=str(len(data)), QUERY_STRING=query,
                          REQUEST_URI="/cgi-bin/lti-receiver.py?" + query, HTTP_HOST="tool.example.org",
                          HTTP_X_FORWARDED_PROTO="https", HTTP_REFERER="https://poliformat.upv.es/")
        sys.stdin = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8")
        self.r._RAW_BODY = None
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.r.main()
        return out.getvalue(), err.getvalue()

    def sessions_saved(self):
        files = [f for f in os.listdir(self.sessions) if f.endswith(".json")]
        saved = []
        for f in files:
            with open(os.path.join(self.sessions, f)) as fh:
                saved.append(json.load(fh))
        return saved

    FIELDS = [("context_id", "ESP_0_3701"), ("context_title", "Curso A"), ("resource_link_id", "content:9995"),
              ("resource_link_title", "Examen"), ("roles", LEARNER), ("lis_result_sourcedid", "sid"),
              ("lis_outcome_service_url", "https://lms/outcomes"), ("custom_tarea", "ex1")]

    def test_student_launch_passes_the_statement_but_not_the_rubric(self):
        store.save("ESP_0_3701", "ex1", "Escribe sobre tu ciudad", "RUBRICA-SECRETA", self.tareas)
        out, err = self.launch(self.FIELDS)
        self.assertNotIn("403", out.split("\n\n")[0])
        self.assertIn("Escribe sobre tu ciudad", out)
        self.assertNotIn("RUBRICA-SECRETA", out)
        self.assertIn("sig=ok", err)
        (saved,) = self.sessions_saved()
        self.assertEqual(saved["sig"], "ok")
        self.assertEqual(saved["lti_params"]["custom_tarea"], "ex1")

    def test_forged_student_launch_is_rejected_with_a_real_403(self):
        out, err = self.launch(self.FIELDS, secret="wrong")
        self.assertTrue(out.startswith("Status: 403 Forbidden"))
        self.assertEqual(self.sessions_saved(), [])
        out, _ = self.send(urllib.parse.urlencode(self.FIELDS + [("oauth_consumer_key", "sakai_key")]), "file=/evaluador-generico.html")
        self.assertTrue(out.startswith("Status: 403 Forbidden"))

    def test_configurator_opens_for_a_signed_teacher_once(self):
        fields = [f for f in self.FIELDS if f[0] != "custom_tarea"]
        fields = [(k, TEACHER if k == "roles" else v) for k, v in fields]
        out, _ = self.launch(fields, target="/configurador.html")
        self.assertFalse(out.startswith("Status: 403"))
        (saved,) = self.sessions_saved()
        self.assertEqual(saved["sig"], "ok")
        # The same POST sent again (a captured launch) is refused
        client = Client("sakai_key", client_secret=self.SECRET, signature_type=SIGNATURE_TYPE_BODY,
                        timestamp=str(int(time.time())), nonce="fixed-nonce-1")
        _, _, body = client.sign("https://tool.example.org/cgi-bin/lti-receiver.py?file=/configurador.html",
                                 http_method="POST", body=urllib.parse.urlencode(fields),
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
        first, _ = self.send(body, "file=/configurador.html")
        again, _ = self.send(body, "file=/configurador.html")
        self.assertFalse(first.startswith("Status: 403"))
        self.assertTrue(again.startswith("Status: 403 Forbidden"))
        self.assertIn("already used", again)

    def test_a_student_cannot_open_the_configurator(self):
        out, _ = self.launch([f for f in self.FIELDS if f[0] != "custom_tarea"], target="/configurador.html")
        self.assertTrue(out.startswith("Status: 403 Forbidden"))
        self.assertIn("teachers only", out)

    def test_intermediate_page_is_shown_in_the_language_of_the_evaluation(self):
        store.save("ESP_0_3701", "ex1", "Enunciat", "R", self.tareas, lang="va")
        out, _ = self.launch(self.FIELDS)
        self.assertIn('<html lang="ca">', out)
        self.assertIn("Sessió LTI creada", out)
        self.assertIn("Carregant activitat...", out)

    def test_old_launches_without_tarea_still_work(self):
        out, err = self.launch([f for f in self.FIELDS if f[0] != "custom_tarea"], target="/B2-writing-correction-LTI.html")
        self.assertFalse(out.startswith("Status: 403"))
        self.assertIn("LTI session created", out)

    def test_configurator_flow_end_to_end(self):
        """Teacher launches the configurator, saves a task through the API, a student's launch then gets it."""
        api = load("lti_tareas_e2e", "lti-tareas.py")
        teacher = [(k, TEACHER if k == "roles" else v) for k, v in self.FIELDS if k not in ("custom_tarea", "lis_result_sourcedid")]
        self.launch(teacher, target="/configurador.html")
        token = os.listdir(self.sessions)[0][:-5]
        with contextlib.redirect_stderr(io.StringIO()):
            status, _ = api.handle({"token": token, "action": "save", "name": "ex1", "enunciado": "Enunciado final",
                                    "rubrica": "RUBRICA-FINAL"}, self.sessions, self.tareas)
        self.assertEqual(status, 200)
        out, _ = self.launch(self.FIELDS)
        self.assertIn("Enunciado final", out)
        self.assertNotIn("RUBRICA-FINAL", out)

    def test_assignment_by_activity_end_to_end(self):
        """No tarea= anywhere: the activity is seen, the teacher assigns a task to it, the next student gets it."""
        api = load("lti_tareas_e2e2", "lti-tareas.py")
        no_param = [f for f in self.FIELDS if f[0] != "custom_tarea"]
        out, _ = self.launch(no_param)                                  # first student launch: nothing assigned yet
        self.assertIn("missing", out)
        teacher = [(k, TEACHER if k == "roles" else v) for k, v in no_param if k != "lis_result_sourcedid"]
        self.launch(teacher, target="/configurador.html")
        token = [f for f in os.listdir(self.sessions) if json.load(open(os.path.join(self.sessions, f)))["lti_params"]["roles"] == TEACHER][0][:-5]
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(api.handle({"token": token, "action": "save", "name": "ex1", "enunciado": "Enunciado asignado",
                                         "rubrica": "RUBRICA-ASIGNADA"}, self.sessions, self.tareas)[0], 200)
            links = api.handle({"token": token, "action": "links"}, self.sessions, self.tareas)[1]["links"]
            self.assertEqual([r["link"] for r in links], ["content:9995"])          # the configurator page itself is not listed
            self.assertEqual(api.handle({"token": token, "action": "assign", "link": "content:9995", "name": "ex1"},
                                        self.sessions, self.tareas)[0], 200)
        out, _ = self.launch(no_param)
        self.assertIn("Enunciado asignado", out)
        self.assertNotIn("RUBRICA-ASIGNADA", out)


if __name__ == "__main__":
    unittest.main()
