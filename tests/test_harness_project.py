"""Tests for botbattery.project and how the engine and the command use it."""

import tempfile
import unittest
from pathlib import Path

from tests import test_harness_cli as cli_tests
from tests import test_harness_engine as engine_tests
from botbattery.contract import ContractError, parse_toml
from botbattery.project import Project, ProjectError, load_project
from botbattery.store import Role, State, Store
from botbattery.workspace import git

MODELS = '[models]\ncoder = "c"\nreviewer = "r"\n'
WRITER = '[workers.writer]\nkind = "claude"\nmodel = "c"\n'
JUDGE = '[workers.judge]\nkind = "other"\nmodel = "r"\n'
ROLES = '[roles]\ncoder = "writer"\nreviewer = "judge"\n'
NEW = WRITER + JUDGE + ROLES


def setUpModule():
    engine_tests.setUpModule()


class ProjectCase(unittest.TestCase):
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


class ForTaskTests(ProjectCase):
    EXTRA = '[workers.extra]\nkind = "third"\nmodel = "x"\n'

    def setUp(self):
        super().setUp()
        self.project = self.load(NEW + self.EXTRA)

    def test_none_gives_the_same_object(self):
        self.assertIs(self.project.for_task(None), self.project)

    def test_a_name_changes_the_coder_and_nothing_else(self):
        declared = self.project.declared()
        other = self.project.for_task("judge")
        self.assertEqual(other.worker(Role.CODER), declared["judge"])
        self.assertEqual(other.kinds(), ["other"])
        self.assertEqual(other.worker(Role.REVIEWER), declared["judge"])
        self.assertEqual(other.declared(), declared)
        self.assertEqual(self.project.worker(Role.CODER), declared["writer"])
        self.assertEqual(self.project.kinds(), ["claude", "other"])

    def test_a_worker_without_a_role_can_be_named(self):
        other = self.project.for_task("extra")
        self.assertEqual(other.worker(Role.CODER).model, "x")
        self.assertEqual(other.worker(Role.REVIEWER).model, "r")
        self.assertEqual(other.kinds(), ["third", "other"])

    def test_the_coders_own_worker_gives_equal_settings(self):
        other = self.project.for_task("writer")
        self.assertEqual(other.worker(Role.CODER), self.project.worker(Role.CODER))
        self.assertEqual(other, self.project)

    def refused(self, project, name):
        with self.assertRaises(ProjectError) as caught:
            project.for_task(name)
        self.assertEqual(
            str(caught.exception),
            f"the task names the worker {name!r}, but .harness/project.toml has none of "
            "that name",
        )

    def test_an_unknown_name(self):
        self.refused(self.project, "nobody")

    def test_the_old_form_has_no_names(self):
        old = self.load(MODELS)
        for name in ("writer", "coder"):
            with self.subTest(name):
                self.refused(old, name)


class LoadTests(ProjectCase):
    def test_defaults(self):
        project = self.load(MODELS)
        coder, reviewer = project.worker(Role.CODER), project.worker(Role.REVIEWER)
        self.assertEqual((coder.model, reviewer.model), ("c", "r"))
        self.assertEqual((project.repairs.checks, project.repairs.review), (1, 1))
        quota = project.quota
        self.assertEqual((coder.five_hour, coder.week, quota.interval_seconds), (20, 10, 600))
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
        worker = project.worker(Role.CODER)
        self.assertEqual((worker.five_hour, worker.week), (0, 99.9))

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
            "roles": "",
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
        self.assertEqual(load_project(self.repo, "HEAD").worker(Role.CODER).model, "c")

    def test_the_file_of_this_repository_is_valid(self):
        source = Path(__file__).parent.parent / ".harness" / "project.toml"
        project = self.load(source.read_text())
        self.assertIsInstance(project, Project)
        worker = project.worker(Role.CODER)
        self.assertEqual(worker.model, "claude-sonnet-5-6")
        self.assertEqual(project.accept_token_risk, "the worker can read its own token")
        self.assertEqual((worker.five_hour, worker.week), (20, 10))


class NewFormTests(ProjectCase):
    def refused(self, content, text):
        with self.assertRaises(ProjectError) as raised:
            self.load(content)
        self.assertIn(".harness/project.toml", str(raised.exception))
        self.assertIn(text, str(raised.exception))

    def values(self, project, role):
        worker = project.worker(role)
        return worker.kind, worker.model, worker.five_hour, worker.week

    def test_all_values(self):
        project = self.load(
            WRITER + "five_hour = 30\nweek = 15.5\n" + JUDGE + ROLES
            + "[quota]\ninterval_seconds = 60\nplan_limit_rounds = 5\n"
        )
        self.assertEqual(self.values(project, Role.CODER), ("claude", "c", 30, 15.5))
        self.assertEqual(self.values(project, Role.REVIEWER), ("other", "r", 20, 10))
        quota = project.quota
        self.assertEqual((quota.interval_seconds, quota.plan_limit_rounds), (60, 5))

    def test_new_form_defaults(self):
        project = self.load(NEW)
        self.assertEqual(self.values(project, Role.CODER), ("claude", "c", 20, 10))
        self.assertEqual(project.quota.interval_seconds, 600)

    def test_the_old_form_gives_claude_workers_with_its_thresholds(self):
        project = self.load(MODELS + "[quota]\nfive_hour = 30\nweek = 15\n")
        self.assertEqual(self.values(project, Role.CODER), ("claude", "c", 30, 15))
        self.assertEqual(self.values(project, Role.REVIEWER), ("claude", "r", 30, 15))

    def test_one_kind(self):
        self.assertEqual(self.load(MODELS).kinds(), ["claude"])

    def test_two_kinds_the_coders_first(self):
        self.assertEqual(self.load(NEW).kinds(), ["claude", "other"])
        swapped = '[roles]\ncoder = "judge"\nreviewer = "writer"\n'
        self.assertEqual(self.load(WRITER + JUDGE + swapped).kinds(), ["other", "claude"])

    def test_a_worker_without_a_role(self):
        both = '[roles]\ncoder = "writer"\nreviewer = "writer"\n'
        project = self.load(WRITER + JUDGE + both)
        self.assertEqual(project.kinds(), ["claude"])
        self.assertEqual(set(project.declared()), {"writer", "judge"})

    def test_models_beside_workers(self):
        self.refused(MODELS + WRITER, "models: cannot stand beside workers and roles")

    def test_models_beside_roles(self):
        self.refused(MODELS + ROLES, "models: cannot stand beside workers and roles")

    def test_neither_models_nor_roles(self):
        self.refused(WRITER, "roles: missing")

    def test_a_coder_that_is_not_there(self):
        self.refused(JUDGE + ROLES, "roles.coder: there is no worker 'writer'")

    def test_a_reviewer_that_is_not_there(self):
        self.refused(WRITER + ROLES, "roles.reviewer: there is no worker 'judge'")

    def test_five_hour_in_the_quota(self):
        self.refused(
            NEW + "[quota]\nfive_hour = 20\n",
            "quota.five_hour: belongs to a worker, in [workers.<name>]",
        )

    def test_week_in_the_quota(self):
        self.refused(
            NEW + "[quota]\nweek = 10\n",
            "quota.week: belongs to a worker, in [workers.<name>]",
        )

    def test_a_worker_without_a_model(self):
        writer = '[workers.writer]\nkind = "claude"\n'
        self.refused(writer + JUDGE + ROLES, "workers.writer: Value error, give either model or script")

    def test_a_worker_without_a_kind(self):
        writer = '[workers.writer]\nmodel = "c"\n'
        self.refused(writer + JUDGE + ROLES, "workers.writer.kind:")

    def test_an_unknown_key_of_a_worker(self):
        self.refused(WRITER + "colour = 1\n" + JUDGE + ROLES, "workers.writer.colour:")

    def test_a_threshold_of_a_worker_out_of_bounds(self):
        self.refused(WRITER + "week = 100\n" + JUDGE + ROLES, "workers.writer.week:")

    def test_a_role_that_is_not_named(self):
        self.refused(WRITER + JUDGE + '[roles]\nreviewer = "judge"\n', "roles.coder:")

    def test_a_workers_name_with_a_capital_letter(self):
        self.refused(NEW + '[workers.Extra]\nkind = "claude"\nmodel = "m"\n', "workers.Extra")


SCRIPT = '[workers.measure]\nkind = "python"\nscript = "tools/measure.py"\n'


class ScriptSettingsTests(unittest.TestCase):
    def parse(self, text):
        return parse_toml(Project, text.encode(), "p")

    def refused(self, text, message):
        with self.assertRaises(ContractError) as caught:
            self.parse(text)
        self.assertIn(message, str(caught.exception))

    def test_a_script_as_coder(self):
        project = self.parse(
            SCRIPT + JUDGE + '[roles]\ncoder = "measure"\nreviewer = "judge"\n'
        )
        coder = project.worker(Role.CODER)
        self.assertEqual((coder.script, coder.model), ("tools/measure.py", None))

    def test_a_script_without_a_role(self):
        self.assertEqual(self.parse(NEW + SCRIPT).declared()["measure"].script, "tools/measure.py")

    def test_both_a_model_and_a_script(self):
        self.refused(NEW + SCRIPT + 'model = "m"\n', "give either model or script")

    def test_a_script_with_five_hour(self):
        self.refused(NEW + SCRIPT + "five_hour = 20\n", "five_hour: a script has no quota")

    def test_a_script_with_week(self):
        self.refused(NEW + SCRIPT + "week = 10\n", "week: a script has no quota")

    def test_a_script_that_is_no_path(self):
        self.refused(NEW + SCRIPT.replace("tools/", "../"), "workers.measure.script:")

    def test_a_script_as_reviewer(self):
        self.refused(
            WRITER + SCRIPT + '[roles]\ncoder = "writer"\nreviewer = "measure"\n',
            "roles.reviewer: a script cannot review",
        )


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
