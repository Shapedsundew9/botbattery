"""Tests for botbattery.project and how the engine and the command use it."""

import tempfile
import unittest
from pathlib import Path

from tests import test_harness_cli as cli_tests
from tests import test_harness_engine as engine_tests
from botbattery.project import Project, ProjectError, load_project
from botbattery.store import State, Store
from botbattery.workspace import git

MODELS = '[models]\ncoder = "c"\nreviewer = "r"\n'


def setUpModule():
    engine_tests.setUpModule()


class LoadTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.repo = Path(folder.name)
        git(self.repo, "init", "--quiet", "--initial-branch=main", "--template=")

    def commit(self, content):
        path = self.repo / ".harness" / "project.toml"
        path.parent.mkdir(exist_ok=True)
        if content is None:
            path.unlink(missing_ok=True)
        else:
            path.write_text(content)
        git(self.repo, "add", "-A")
        git(self.repo, *engine_tests.IDENTITY, "commit", "--quiet", "--allow-empty", "-m", "c")

    def load(self, content):
        self.commit(content)
        return load_project(self.repo, "HEAD")

    def test_defaults(self):
        project = self.load(MODELS)
        self.assertEqual((project.models.coder, project.models.reviewer), ("c", "r"))
        self.assertEqual((project.repairs.checks, project.repairs.review), (1, 1))
        quota = project.quota
        self.assertEqual((quota.five_hour, quota.week, quota.interval_seconds), (20, 10, 600))
        self.assertEqual(quota.plan_limit_rounds, 3)
        self.assertEqual(project.approval, "phase")
        self.assertIsNone(project.accept_token_risk)
        self.assertEqual(project.tests, ["tests/**"])

    def test_values_at_the_bounds(self):
        project = self.load(
            'approval = "package"\n' + MODELS + "[repairs]\nchecks = 0\nreview = 5\n"
            "[quota]\nfive_hour = 0\nweek = 99.9\ninterval_seconds = 86400\n"
        )
        self.assertEqual((project.approval, project.repairs.checks), ("package", 0))
        self.assertEqual((project.quota.five_hour, project.quota.week), (0, 99.9))

    def test_each_bad_value_names_the_file_and_the_key(self):
        cases = {
            "approval": 'approval = "never"\n' + MODELS,
            "tests": "tests = []\n" + MODELS,
            "tests.0": 'tests = ["../x"]\n' + MODELS,
            "accept_token_risk": "accept_token_risk = 1\n" + MODELS,
            "unknown": "unknown = 1\n" + MODELS,
            "models.unknown": MODELS + 'unknown = "x"\n',
            "models.coder": '[models]\nreviewer = "r"\n',
            "models.reviewer": '[models]\ncoder = "c"\nreviewer = ""\n',
            "models": "",
            "repairs.unknown": MODELS + "[repairs]\nunknown = 1\n",
            "repairs.checks": MODELS + "[repairs]\nchecks = 6\n",
            "repairs.review": MODELS + "[repairs]\nreview = -1\n",
            "quota.unknown": MODELS + "[quota]\nunknown = 1\n",
            "quota.five_hour": MODELS + "[quota]\nfive_hour = 100\n",
            "quota.week": MODELS + "[quota]\nweek = nan\n",
            "quota.interval_seconds": MODELS + "[quota]\ninterval_seconds = 59\n",
            "quota.plan_limit_rounds": MODELS + "[quota]\nplan_limit_rounds = 0\n",
        }
        for key, content in cases.items():
            with self.subTest(key):
                with self.assertRaises(ProjectError) as raised:
                    self.load(content)
                self.assertIn(".harness/project.toml", str(raised.exception))
                self.assertIn(f"{key}:", str(raised.exception))
        for content in (MODELS + "[quota]\nfive_hour = -1\n",
                        MODELS + "[quota]\ninterval_seconds = 86401\n",
                        MODELS + "[quota]\ninterval_seconds = 60.5\n",
                        MODELS + "[quota]\nplan_limit_rounds = 101\n",
                        '[models]\ncoder = "a\\nb"\nreviewer = "r"\n', "= broken"):
            with self.subTest(content), self.assertRaisesRegex(ProjectError, "project.toml"):
                self.load(content)

    def test_a_missing_file_and_a_link(self):
        self.commit(None)
        with self.assertRaisesRegex(ProjectError, ".harness/project.toml"):
            load_project(self.repo, "HEAD")
        (self.repo / "real").write_text(MODELS)
        (self.repo / ".harness").mkdir(exist_ok=True)
        (self.repo / ".harness" / "project.toml").symlink_to("../real")
        git(self.repo, "add", "-A")
        git(self.repo, *engine_tests.IDENTITY, "commit", "--quiet", "-m", "link")
        with self.assertRaisesRegex(ProjectError, ".harness/project.toml"):
            load_project(self.repo, "HEAD")

    def test_the_commit_is_read_and_not_the_working_tree(self):
        self.commit(MODELS)
        (self.repo / ".harness" / "project.toml").write_text(MODELS.replace('"c"', '"other"'))
        self.assertEqual(load_project(self.repo, "HEAD").models.coder, "c")

    def test_the_file_of_this_repository_is_valid(self):
        source = Path(__file__).parent.parent / ".harness" / "project.toml"
        project = self.load(source.read_text())
        self.assertIsInstance(project, Project)
        self.assertEqual(project.models.coder, "claude-sonnet-5-6")
        self.assertEqual(project.accept_token_risk, "the worker can read its own token")
        self.assertEqual((project.quota.five_hour, project.quota.week), (20, 10))


class EngineSettingsTests(engine_tests.Case):
    def test_a_project_error_leaves_the_task_as_it_was(self):
        git(self.repo, "rm", "--quiet", ".harness/project.toml")
        git(self.repo, *engine_tests.IDENTITY, "commit", "--quiet", "-m", "gone")
        base = git(self.repo, "rev-parse", "HEAD").decode().strip()
        self.store.add_task(
            "u", title="T", base_commit=base, contract="code", prompt="p",
            branch="botbattery/u", limits={},
        )
        with self.assertRaises(ProjectError):
            self.engine.run_task("u")
        self.assertEqual((self.store.task("u").state, self.store.events("u")), (State.READY, []))
        self.assertEqual(self.quota.calls, [])

    def test_the_coder_model_reaches_the_worker_the_run_and_the_usage(self):
        self.run_task()
        (run,) = self.runs()
        self.assertEqual((self.worker.sessions[0].spec.model, run.model), ("m", "m"))
        rows = self.store._rows("SELECT model FROM usage WHERE run_id = ?", run.id)
        self.assertEqual([row[0] for row in rows], ["m"])

    def test_a_worker_may_not_change_the_project_file_and_the_task_keeps_its_base(self):
        def turn(number, session):
            session.write("work.txt", "bad")
            session.write(
                ".harness/project.toml", engine_tests.PROJECT + "[repairs]\nchecks = 5\n"
            )
            session.submit()

        (self.repo / ".harness" / "project.toml").write_text(
            engine_tests.PROJECT + "[repairs]\nchecks = 5\n"
        )
        git(self.repo, *engine_tests.IDENTITY, "commit", "--quiet", "-am", "later")
        self.assert_refused(self.run_task(turn), ".harness/project.toml")
        self.assertEqual(self.runs()[0].check_repairs, 1)  # the base allows one


class CliSettingsTests(cli_tests.CliCase):
    def test_bad_settings_create_nothing(self):
        self.commit_project("unknown = 1\n" + MODELS)
        code, _, err = self.run_command()
        self.assertEqual(code, 2)
        self.assertIn(".harness/project.toml: unknown", err)
        self.assertFalse(self.data.exists())

    def test_bad_settings_add_no_task_to_an_existing_database(self):
        self.commit_project("unknown = 1\n" + MODELS)
        self.data.mkdir()
        Store.open(self.database).close()
        self.assertEqual(self.run_command()[0], 2)
        with Store.open_readonly(self.database) as store:
            self.assertEqual(store.tasks(), [])

    def test_a_stored_task_keeps_the_settings_of_its_base(self):
        self.worker.turn = lambda number, session: (_ for _ in ()).throw(KeyboardInterrupt)
        self.assertEqual(self.run_command()[0], 130)
        self.commit_project("not = valid\n")
        self.worker.turn = engine_tests.good_turn
        code, out, err = self.run_command()
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(self.worker.sessions[-1].spec.model, "m")

    def test_the_base_of_the_task_file_decides(self):
        base = git(self.repo, "rev-parse", "HEAD").decode().strip()
        self.commit_project("not = valid\n")
        self.task_file.write_text(cli_tests.TASK + f'base = "{base}"\n')
        self.assertEqual(self.run_command()[0], 0)


if __name__ == "__main__":
    unittest.main()
