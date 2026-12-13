"""The e-mailed report tells the activities of the generic evaluator apart.

With the generic evaluator every activity uses the same script, so the existing "by evaluator script" table
shows one row. `lti-health-ai-events.py report` therefore also prints BY COURSE AND ACTIVITY (course, activity,
the evaluation it used, OK / errors / activities without evaluation) and BY EVALUATION, from the course and activity
fields that aigrader.py writes on every event.

Run:   python3 -m unittest tests.test_report_by_activity -v
"""
import os
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "deploy", "monitoring", "lti-health-ai-events.py")


def line(event, n, ctx="ESP_0_3701", title="ESPACIO%20PRUEBAS", link="content:1", link_title="Tarea%201", extra=""):
    ts = f"2026-11-16T10:{n:02d}:00+0100"
    return ('2026/11/16 10:00:00 [error] 1#1: *7 FastCGI sent in stderr: "[lti-ai-grader] '
            f'event={event} ts={ts} script=evaluate-generico-LTI-conf.py {extra} consumer=sakai_key lms=poliformat.upv.es '
            f'ctx={ctx} ctx_title={title} link={link} link_title={link_title}" while reading response header')


class ReportByActivityTest(unittest.TestCase):
    def report(self, lines):
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "error.log")
            with open(log, "w") as f:
                f.write("\n".join(lines) + "\n")
            out = subprocess.run([sys.executable, SCRIPT, "report", "--start", "2026-11-16", "--end", "2026-11-16",
                                  "--logs", log], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout

    def test_activities_of_the_same_script_are_listed_apart(self):
        text = self.report([
            line("task_used", 1, extra="tarea=examen-b2"), line("ai_ok", 1),
            line("task_used", 2, extra="tarea=examen-b2"), line("ai_ok", 2),
            line("task_used", 3, link="content:2", link_title="Practica%20oral", extra="tarea=debate"),
            line("ai_error", 3, link="content:2", link_title="Practica%20oral", extra="kind=HTTPError code=402 ms=10 detail=x"),
            line("no_task", 4, link="content:3", link_title="Sin%20asignar", extra="reason=no_assignment tarea=None"),
            line("ai_ok", 5, ctx="OTRO", title="Otro%20curso", link="content:9", link_title="Tarea%201"),
        ])
        self.assertIn("BY COURSE AND ACTIVITY", text)
        rows = {l.split("[")[1].split("]")[0]: l for l in text.splitlines() if "[content:" in l}
        self.assertEqual(set(rows), {"content:1", "content:2", "content:3", "content:9"})
        self.assertRegex(rows["content:1"], r"ESPACIO PRUEBAS\s+Tarea 1 \[content:1\]\s+examen-b2\s+2\s+0\s+0")
        self.assertRegex(rows["content:2"], r"Practica oral \[content:2\]\s+debate\s+0\s+1\s+0")
        self.assertRegex(rows["content:3"], r"Sin asignar \[content:3\]\s+-\s+0\s+0\s+1")
        self.assertRegex(rows["content:9"], r"Otro curso\s+Tarea 1 \[content:9\]")     # same title, other course
        self.assertIn("BY EVALUATION", text)
        self.assertRegex(text, r"ESPACIO PRUEBAS\s+examen-b2\s+1\s+2\s+0")

    def test_old_events_without_course_do_not_break_the_report(self):
        old = ('2026/11/16 10:00:00 [error] 1#1: *7 FastCGI sent in stderr: "[lti-ai-grader] event=ai_ok '
               'ts=2026-11-16T10:01:00+0100 script=evaluate-b2.py provider=openai model=m ms=5"')
        text = self.report([old])
        self.assertIn("BY EVALUATOR SCRIPT", text)
        self.assertNotIn("BY COURSE AND ACTIVITY", text)


if __name__ == "__main__":
    unittest.main()
