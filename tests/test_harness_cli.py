"""Tests for botbattery.cli and botbattery.config."""

import contextlib
import io
import os
import shutil
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from tests import test_harness_engine as engine_tests
from botbattery import cli
from botbattery.cli import main
from botbattery.config import Config, ConfigError, load_config
from botbattery.store import State, Store, Verdict, request_cancel
from botbattery.worker import StopReason, TurnResult
from botbattery.workspace import Workspace, WorkspaceError, git

TASK = """id = "t"
title = "Title"
contract = "code"
prompt = "Do it."
"""


def setUpModule():
    engine_tests.setUpModule()


class CliCase(engine_tests.Case):
    """The engine tests' repository, with no database yet, and a task file outside it."""

    def setUp(self):
        super().setUp()
        self.store.close()
        self.store = None
        shutil.rmtree(self.data)
        self.task_file = self.repo.parent / "task.toml"
        self.task_file.write_text(TASK)
        self.config = self.repo.parent / "config.toml"
        self.enter = contextlib.chdir(self.repo)
        self.enter.__enter__()
        self.addCleanup(self.enter.__exit__, None, None, None)

    def add_task(self, **limits):
        if self.data.exists():
            super().add_task(**limits)

    def command(self, *argv, **replaced):
        """Run the command and return its exit code, output and errors."""
        arguments = {
            "kinds": {"claude": cli.Kind(lambda *_: self.worker, self.quota)},
            "sleep": self.sleep,
            "build_check_runner": lambda config, run_id: self.runner,
            "stop_containers": self.stopped.append,
            "config_path": self.config,
        } | replaced
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main([str(argument) for argument in argv], **arguments)
        return code, out.getvalue(), err.getvalue()

    def commit_project(self, content):
        (self.repo / ".harness" / "project.toml").write_text(content)
        git(self.repo, "add", ".harness/project.toml")
        git(self.repo, *engine_tests.IDENTITY, "commit", "--quiet", "-m", "settings")

    def run_command(self, *more, **replaced):
        return self.command("run", self.task_file, *more, **replaced)

    def state(self):
        with Store.open_readonly(self.database) as store:
            return store.task("t").state


class RunTests(CliCase):
    def test_accepted_prints_states_branch_and_commit_and_is_not_run_again(self):
        code, out, err = self.run_command()
        self.assertEqual((code, err), (0, ""))
        commit = git(self.repo, "rev-parse", "botbattery/t").decode().strip()
        for text in ("t: preparing", "t: working", "t: checking", "t: committing",
                     f"branch botbattery/t, commit {commit}"):
            self.assertIn(text, out)
        code, out, _ = self.run_command()
        self.assertEqual(code, 0)
        self.assertIn("is not run again", out)
        self.assertIn("new id", out)
        self.assertEqual(len(self.worker.sessions), 1)

    def test_a_moved_head_does_not_make_it_another_task(self):
        self.run_command()
        git(self.repo, *engine_tests.IDENTITY, "commit", "--quiet", "--allow-empty", "-m", "on")
        self.assertEqual(self.run_command()[0], 0)

    def test_other_content_under_the_same_id_is_an_error(self):
        self.run_command()
        self.task_file.write_text(TASK.replace("Do it.", "Do else."))
        code, _, err = self.run_command()
        self.assertEqual(code, 2)
        self.assertIn("other content", err)

    def test_rejected_says_why_and_where_the_work_is(self):
        def turn(number, session):
            session.write("work.txt", "bad")
            session.submit()

        self.worker.turn = turn
        code, out, _ = self.run_command()
        self.assertEqual(code, 3)
        self.assertIn("waiting for a human: still not right", out)
        self.assertIn("refs/harness/rejected/run-", out)
        code, out, _ = self.run_command()
        self.assertEqual(code, 3)
        self.assertIn("--retry", out)

    def test_interrupted_then_waiting_for_a_human_then_retry(self):
        self.runner.statuses += [engine_tests.CheckStatus.ERROR] * 3
        codes = [self.run_command()[0] for _ in range(3)]
        self.assertEqual(codes, [1, 1, 3])
        code, out, _ = self.run_command()
        self.assertEqual(code, 3)
        self.assertIn("--retry", out)
        self.assertEqual(len(self.worker.sessions), 3)
        self.assertEqual(self.run_command("--retry")[0], 0)

    def test_a_stopped_run_is_recovered_and_started_again(self):
        def stop(number, session):
            raise KeyboardInterrupt

        self.worker.turn = stop
        code, _, err = self.run_command()
        self.assertEqual(code, 130)
        self.assertEqual(self.state(), State.WORKING)
        self.worker.turn = engine_tests.good_turn
        code, out, _ = self.run_command()
        self.assertEqual(code, 0)
        self.assertIn("recovery: t: recovered run", out)

    def test_cancelled_exits_1(self):
        def turn(number, session):
            request_cancel(self.database, "t")
            return TurnResult(StopReason.CANCELLED)

        self.worker.turn = turn
        code, out, _ = self.run_command()
        self.assertEqual(code, 1)
        self.assertIn("cancelled:", out)


class FinalTaskTests(CliCase):
    def test_a_final_task_needs_no_settings_and_no_worker(self):
        git(self.repo, "rm", "--quiet", ".harness/project.toml")
        git(self.repo, *engine_tests.IDENTITY, "commit", "--quiet", "-m", "no settings")
        base = git(self.repo, "rev-parse", "HEAD").decode().strip()
        self.data.mkdir()
        with Store.open(self.database) as store:
            store.add_task(
                "t", title="Title", base_commit=base, contract="code", prompt="Do it.",
                branch="botbattery/t", limits={},
            )
            store.transition("t", State.READY, State.CANCELLED, "by hand")
        build_worker = mock.Mock()
        kinds = {"claude": cli.Kind(build_worker, self.quota)}
        code, out, err = self.run_command(kinds=kinds)
        self.assertEqual((code, err), (1, ""))
        self.assertIn("cancelled: by hand", out)
        self.assertIn("is not run again", out)
        self.task_file.write_text(TASK.replace("Do it.", "Do else."))
        code, _, err = self.run_command(kinds=kinds)
        self.assertEqual(code, 2)
        self.assertIn("other content", err)
        build_worker.assert_not_called()


class RefusalTests(CliCase):
    def test_without_the_accepted_risk_nothing_is_created(self):
        for content in (None, 'accept_token_risk = "yes"\n'):
            with self.subTest(content):
                if content:
                    self.commit_project(content + engine_tests.PROJECT)
                arguments = ["run", str(self.task_file)]
                err = io.StringIO()
                with contextlib.redirect_stderr(err), mock.patch(
                    "botbattery.adapters.claude.ClaudeContainerWorker"
                ) as built:
                    code = main(arguments, config_path=self.config)
                self.assertEqual(code, 2)
                built.assert_not_called()
                for text in ("Q-5", "docs/vision/phase1-decisions.md", "read its own token"):
                    self.assertIn(text, err.getvalue())
                self.assertEqual(err.getvalue().count("\n"), 1)
                self.assertIn(".harness/project.toml", err.getvalue())
                self.assertFalse(self.data.exists())
                self.assertEqual(git(self.repo, "for-each-ref").count(b"\n"), 1)

    def test_without_a_usable_token_nothing_is_created(self):
        self.commit_project(
            'accept_token_risk = "the worker can read its own token"\n' + engine_tests.PROJECT
        )
        for value in ("", "made-up value"):
            with self.subTest(value), mock.patch("botbattery.containers.run_docker") as docker, \
                    mock.patch.dict(os.environ, {"BOTBATTERY_WORKER_TOKEN": value}):
                code, out, err = self.run_command(kinds=cli.KINDS)
                self.assertEqual(code, 2)
                self.assertIn("BOTBATTERY_WORKER_TOKEN", err)
                self.assertNotIn("made-up", out + err)
                self.assertFalse(self.data.exists())
                self.assertEqual(self.stopped, [])
                docker.assert_not_called()

    def test_a_second_harness_exits_4(self):
        self.data.mkdir()
        with Store.open(self.database), mock.patch.object(cli, "LOCK_WAIT", 0):
            code, _, err = self.run_command()
        self.assertEqual(code, 4)
        self.assertIn("another harness", err)

    def test_a_lock_held_for_a_moment_is_waited_for(self):
        self.data.mkdir()
        holder = Store.open(self.database)
        self.addCleanup(holder.close)
        # Only the command's own clock: `subprocess` sleeps too while it waits for Git.
        clock = SimpleNamespace(monotonic=time.monotonic, sleep=lambda _: holder.close())
        with mock.patch.object(cli, "time", clock):
            self.assertEqual(self.run_command()[0], 0)

    def test_a_linked_worktree_is_refused_by_every_command(self):
        other = self.repo.parent / "linked"
        git(self.repo, "worktree", "add", "--quiet", str(other), "-b", "side")
        with contextlib.chdir(other):
            for command in (["run", self.task_file], ["status"], ["cancel", "t"]):
                with self.subTest(command[0]):
                    code, _, err = self.command(*command)
                    self.assertEqual(code, 2)
                    self.assertIn("run it in the main checkout", err)
        self.assertFalse((other / ".botbattery").exists())
        self.assertEqual(self.worker.sessions, [])

    def test_a_task_whose_run_cannot_be_recovered_exits_2_and_others_run(self):
        with mock.patch.object(Workspace, "commit", side_effect=WorkspaceError("disk full")):
            self.assertEqual(self.run_command()[0], 2)
            code, out, err = self.run_command()
            self.assertEqual(code, 2)
            self.assertIn("could not be recovered: disk full", err)
        other = self.repo.parent / "other.toml"
        other.write_text(TASK.replace('id = "t"', 'id = "u"'))
        with mock.patch.object(Workspace, "reopen", side_effect=WorkspaceError("disk full")):
            code, out, err = self.command("run", other)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("recovery: t: run run-", out)

    def test_usage_and_setup_errors_exit_2_with_one_line(self):
        self.assertEqual(self.command("frobnicate")[0], 2)
        self.assertEqual(self.command("--help")[0], 0)
        code, _, err = self.command("run", self.repo.parent / "absent.toml")
        self.assertEqual((code, err.count("\n")), (2, 1))
        self.config.write_text("colour = 1\n")
        code, _, err = self.run_command()
        self.assertEqual(code, 2)
        self.assertIn("colour", err)
        self.config.write_text("")
        (self.repo / ".gitignore").write_text("*.log\n")
        code, _, err = self.run_command()
        self.assertEqual((code, err.count("\n")), (2, 1))
        self.assertIn("does not ignore .botbattery/", err)
        self.assertFalse(self.data.exists())

    def test_an_error_never_shows_the_token_or_a_traceback(self):
        self.worker.secrets = lambda: ["s3cret"]
        self.worker.start = mock.Mock(side_effect=ValueError("bad s3cret\nTraceback"))
        code, out, err = self.run_command()
        self.assertEqual(code, 2)
        self.assertNotIn("s3cret", out + err)
        self.assertEqual(err, "botbattery: bad [redacted] Traceback\n")


class StatusTests(CliCase):
    def test_no_database_is_no_error_and_creates_nothing(self):
        self.assertEqual(self.command("status")[:2], (0, "no tasks\n"))
        self.assertFalse(self.data.exists())

    def test_it_works_while_a_run_is_going_on(self):
        seen = []

        def turn(number, session):
            seen.append(self.command("status"))
            engine_tests.good_turn(number, session)

        self.worker.turn = turn
        self.run_command()
        ((code, out, _),) = seen
        self.assertEqual(code, 0)
        self.assertIn("t working 1 0 0 ", out)
        self.assertIn("t accepted 2 4 30 ", self.command("status")[1])

    def test_no_control_characters_from_the_worker_are_printed(self):
        def turn(number, session):
            session.submit(engine_tests.submission([], "blocked", "no\x1b[31m\r\nway\x07"))

        self.worker.turn = turn
        outputs = [self.run_command()[1], self.command("status")[1]]
        for out in outputs:
            self.assertIn("blocked: no way", out)
            self.assertEqual([c for c in out if ord(c) < 32 and c != "\n"], [])
        self.assertEqual(outputs[1].count("\n"), 2)


class CancelTests(CliCase):
    def make_task(self):
        self.data.mkdir()
        with Store.open(self.database) as store:
            store.add_task(
                "t", title="Title", base_commit=self.base, contract="code", prompt="p",
                branch="botbattery/t", limits={},
            )

    def test_a_task_that_is_not_running_is_cancelled_directly(self):
        self.make_task()
        code, out, _ = self.command("cancel", "t")
        self.assertEqual((code, self.state()), (0, State.CANCELLED))
        self.assertIn("is cancelled", out)
        self.assertIn("nothing to cancel", self.command("cancel", "t")[1])

    def test_a_running_harness_is_asked(self):
        self.make_task()
        with Store.open(self.database) as store:
            code, out, _ = self.command("cancel", "t")
            self.assertEqual(code, 0)
            self.assertIn("running harness will act on it", out)
            self.assertTrue(store.cancel_requested("t"))

    def test_a_committing_task_is_too_late(self):
        self.make_task()
        with Store.open(self.database) as store:
            store.start_run("t")
            for before, after in [("preparing", "working"), ("working", "checking"),
                                  ("checking", "reviewing"), ("reviewing", "committing")]:
                store.transition("t", State(before), State(after), "x")
            self.assertIn("too late", self.command("cancel", "t")[1])
            self.assertFalse(store.cancel_requested("t"))
        self.assertIn("too late", self.command("cancel", "t")[1])

    def test_an_unknown_task_is_an_error(self):
        self.assertEqual(self.command("cancel", "t")[0], 2)
        self.make_task()
        self.assertEqual(self.command("cancel", "other")[0], 2)


class VersionTests(unittest.TestCase):
    def run_version(self, *argv, version=None, error=None):
        patch = mock.patch(
            "importlib.metadata.version", return_value=version, side_effect=error,
        )
        out, err = io.StringIO(), io.StringIO()
        with patch as lookup, contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(list(argv), config_path=mock.sentinel.absent)
        return code, out.getvalue(), err.getvalue(), lookup

    def test_prints_the_installed_version_and_exits_0(self):
        code, out, err, lookup = self.run_version("--version", version="1.2.3")
        self.assertEqual((code, out, err), (0, "botbattery 1.2.3\n", ""))
        lookup.assert_called_once_with("botbattery")

    def test_without_an_installed_package_it_says_so_and_exits_2(self):
        from importlib.metadata import PackageNotFoundError

        code, out, err, _ = self.run_version(
            "--version", error=PackageNotFoundError("botbattery"),
        )
        self.assertEqual((code, out), (2, ""))
        self.assertEqual(err.count("\n"), 1)
        self.assertIn("botbattery", err)
        self.assertIn("not installed", err)

    def test_the_version_is_not_looked_up_for_other_commands(self):
        with mock.patch("importlib.metadata.version") as lookup:
            cli._parser()
            self.assertEqual(main(["--help"], config_path=mock.sentinel.absent), 0)
        lookup.assert_not_called()


class ConfigTests(CliCase):
    def test_defaults_and_values(self):
        self.assertEqual(load_config(self.config), Config())
        self.assertEqual(Config().image, "botbattery-worker")
        self.config.write_text('image = "other"\n')
        self.assertEqual(load_config(self.config).image, "other")

    def test_bad_files_are_refused(self):
        for content in ("model = 1\n", "unknown = 1\n", "= broken"):
            with self.subTest(content):
                self.config.write_text(content)
                with self.assertRaises(ConfigError):
                    load_config(self.config)

    def test_a_key_that_moved_is_refused_with_a_hint(self):
        for content in ('model = "m"\n', 'accept_token_risk = "x"\n'):
            with self.subTest(content):
                self.config.write_text(content)
                with self.assertRaisesRegex(ConfigError, "moved to .harness/project.toml"):
                    load_config(self.config)


class KindsTests(CliCase):
    """The coder's worker is of the kind `alpha`, the reviewer's of `beta`."""

    def setUp(self):
        super().setUp()
        self.commit_project(engine_tests.TWO_KINDS)
        self.beta = engine_tests.Worker()
        self.built = []  # the kinds, in the order they were built

    def two_kinds(self):
        def kind(name, worker):
            def build(config, project, data):
                self.built.append(name)
                return worker

            return cli.Kind(build, self.quota)

        return {"alpha": kind("alpha", self.worker), "beta": kind("beta", self.beta)}

    def test_two_kinds_from_the_task_file_to_the_commit(self):
        code, out, err = self.run_command(kinds=self.two_kinds())
        self.assertEqual((code, err), (0, ""), out)
        self.assertIn("accepted: branch botbattery/t", out)
        self.assertEqual(git(self.repo, "show", "botbattery/t:work.txt"), b"good")
        self.assertEqual(self.built, ["alpha", "beta"])
        self.assertEqual((len(self.worker.sessions), len(self.beta.reviews)), (1, 1))

    def unknown(self, content, name):
        self.commit_project(content)
        code, _, err = self.run_command(kinds=self.two_kinds())
        self.assertEqual(code, 2)
        self.assertIn(f"workers.{name}: unknown kind 'gamma', known are: alpha, beta", err)
        self.assertEqual(self.built, [])
        self.assertFalse(self.data.exists())

    def test_an_unknown_kind_of_a_role(self):
        self.unknown(engine_tests.TWO_KINDS.replace('"beta"', '"gamma"'), "judge")

    def test_an_unknown_kind_of_a_worker_without_a_role(self):
        extra = '[workers.extra]\nkind = "gamma"\nmodel = "x"\n'
        self.unknown(engine_tests.TWO_KINDS + extra, "extra")

    def test_a_kind_without_a_role_is_not_built(self):
        self.commit_project(
            engine_tests.TWO_KINDS.replace('reviewer = "judge"', 'reviewer = "writer"')
        )
        self.assertEqual(self.run_command(kinds=self.two_kinds())[0], 0)
        self.assertEqual(self.built, ["alpha"])

    def test_both_roles_of_one_kind_build_it_once(self):
        self.commit_project(engine_tests.TWO_KINDS.replace('"beta"', '"alpha"'))
        self.assertEqual(self.run_command(kinds=self.two_kinds())[0], 0)
        self.assertEqual(self.built, ["alpha"])

    def test_the_secrets_of_all_workers_are_removed_from_everything(self):
        self.worker.secrets = lambda: ["alpha-secret"]
        self.beta.secrets = lambda: ["beta-secret"]

        def turn(number, session):
            session.write("work.txt", "good")
            session.submit(engine_tests.submission(summary="alpha-secret and beta-secret"))

        self.worker.turn = turn
        code, out, err = self.run_command(kinds=self.two_kinds())
        self.assertEqual(code, 0, err)
        kept = [p.read_bytes() for p in self.data.rglob("*") if p.is_file()]
        kept += [(out + err).encode(), git(self.repo, "log", "--all", "--format=%B")]
        self.assertIn(b"[redacted] and [redacted]", kept[-1])
        for content in kept:
            self.assertNotIn(b"alpha-secret", content)
            self.assertNotIn(b"beta-secret", content)

    def test_a_worker_without_secrets(self):
        self.assertFalse(hasattr(self.beta, "secrets"))
        self.worker.secrets = lambda: ["alpha-secret"]
        self.assertEqual(self.run_command(kinds=self.two_kinds())[0], 0)

    def test_other_kinds_need_no_accepted_risk(self):
        self.assertNotIn("accept_token_risk", engine_tests.TWO_KINDS)
        self.assertEqual(self.run_command(kinds=self.two_kinds())[0], 0)

    def test_a_claude_worker_in_a_role_is_refused_without_the_accepted_risk(self):
        self.commit_project(engine_tests.TWO_KINDS.replace('"alpha"', '"claude"'))
        kinds = dict(cli.KINDS) | {"beta": self.two_kinds()["beta"]}
        with mock.patch("botbattery.adapters.claude.ClaudeContainerWorker") as built:
            code, _, err = self.run_command(kinds=kinds)
        self.assertEqual(code, 2)
        self.assertIn("Q-5", err)
        built.assert_not_called()
        self.assertFalse(self.data.exists())


class TaskWorkerTests(CliCase):
    """`alpha` fills `roles.coder`, `beta` the reviewer; the task names `extra`."""

    def setUp(self):
        super().setUp()
        self.commit_project(
            engine_tests.TWO_KINDS
            + '[workers.extra]\nkind = "beta"\nmodel = "x-model"\n'
        )
        self.task_file.write_text(TASK + 'worker = "extra"\n')
        self.beta = engine_tests.Worker()
        self.built = []

    def kinds(self):
        def kind(name, worker):
            def build(config, project, data):
                self.built.append(name)
                return worker

            return cli.Kind(build, self.quota)

        return {"alpha": kind("alpha", self.worker), "beta": kind("beta", self.beta)}

    def test_run_ends_in_a_commit_and_the_unused_kind_is_not_built(self):
        code, out, err = self.run_command(kinds=self.kinds())
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(git(self.repo, "show", "botbattery/t:work.txt"), b"good")
        self.assertEqual(self.built, ["beta"])
        self.assertEqual([s.spec.model for s in self.beta.sessions], ["x-model"])
        self.assertEqual(self.worker.sessions, [])

    def test_an_unknown_name_creates_nothing(self):
        self.task_file.write_text(TASK + 'worker = "nobody"\n')
        code, _, err = self.run_command(kinds=self.kinds())
        self.assertEqual(code, 2)
        self.assertIn(
            "the task names the worker 'nobody', but .harness/project.toml has none of that "
            "name", err,
        )
        self.assertEqual(self.built, [])
        self.assertFalse(self.data.exists())

    def test_a_rerun_keeps_the_worker_with_the_given_model(self):
        self.assertEqual(self.run_command(kinds=self.kinds())[0], 0)
        self.built.clear()
        code, out, err = self.command("rerun", "t", "--coder", "other", kinds=self.kinds())
        self.assertEqual((code, err), (0, ""), out)
        with Store.open_readonly(self.database) as store:
            rerun = store.task("t-rerun-1")
        self.assertEqual((rerun.worker, rerun.coder_model), ("extra", "other"))
        self.assertEqual([s.spec.model for s in self.beta.sessions], ["x-model", "other"])
        self.assertEqual(self.built, ["beta"])


SCRIPT_CODER = (
    '[workers.measure]\nkind = "python"\nscript = "a.txt"\n'
    '[workers.judge]\nkind = "beta"\nmodel = "b"\n'
    '[roles]\ncoder = "measure"\nreviewer = "judge"\n'
)


class ScriptCommandTests(CliCase):
    def setUp(self):
        super().setUp()
        self.judge = engine_tests.Worker()
        self.built = []
        self.worker.turn = lambda number, session: (
            engine_tests.good_turn(number, session)
            or TurnResult(StopReason.FINISHED, None, turns=1)
        )

    def kinds(self):
        def kind(name, worker, *args, **kwargs):
            def build(config, project, data):
                self.built.append(name)
                return worker

            return cli.Kind(build, *args, **kwargs)

        return {
            "python": kind("python", self.worker, None, runs_scripts=True),
            "beta": kind("beta", self.judge, self.quota),
        }

    def refused(self, settings, message):
        self.commit_project(settings)
        code, _, err = self.run_command(kinds=self.kinds())
        self.assertEqual(code, 2)
        self.assertIn(message, err)
        self.assertEqual(self.built, [])
        self.assertFalse(self.data.exists())

    def test_a_model_for_a_kind_that_runs_scripts(self):
        self.refused(
            SCRIPT_CODER + '[workers.x]\nkind = "python"\nmodel = "m"\n',
            "workers.x: the kind 'python' needs a script, not a model",
        )

    def test_a_script_for_a_kind_that_needs_a_model(self):
        self.refused(
            SCRIPT_CODER + '[workers.x]\nkind = "beta"\nscript = "a.txt"\n',
            "workers.x: the kind 'beta' needs a model, not a script",
        )

    def test_a_script_runs_with_a_reviewer_and_no_token(self):
        self.commit_project(SCRIPT_CODER)
        with mock.patch.dict(os.environ):
            os.environ.pop("BOTBATTERY_WORKER_TOKEN", None)
            code, out, err = self.run_command(kinds=self.kinds())
        self.assertEqual((code, err), (0, ""), out)
        self.assertEqual(sorted(self.built), ["beta", "python"])
        self.assertEqual(len(self.judge.reviews), 1)

    def test_a_rerun_of_a_scripts_task_is_refused_and_adds_no_task(self):
        self.commit_project(SCRIPT_CODER)
        self.assertEqual(self.run_command(kinds=self.kinds())[0], 0)
        code, _, err = self.command("rerun", "t", "--coder", "other", kinds=self.kinds())
        self.assertEqual(code, 2)
        self.assertIn("t is done by a script, which has no model to change", err)
        with Store.open_readonly(self.database) as store:
            self.assertEqual([task.id for task in store.tasks()], ["t"])


class VersionRecordTests(CliCase):
    def test_run_records_the_version_that_it_read_once_before_the_store(self):
        def read():
            self.assertFalse(self.database.exists())
            return "9+test"

        with mock.patch.object(cli, "code_version", side_effect=read) as version:
            self.assertEqual(self.run_command()[0], 0)
        version.assert_called_once_with()
        with Store.open_readonly(self.database) as store:
            self.assertEqual([run.botbattery for run in store.runs("t")], ["9+test"] * 2)


class ScriptRecordTests(CliCase):
    def make(self, script="s.py", model=None, review=False):
        self.data.mkdir()
        with Store.open(self.database) as store:
            store.add_task("t", title="T", base_commit=self.base, contract="code",
                           prompt="p", branch="botbattery/t", limits={})
            run = store.start_run("t", script=script, model=model, kind="k")
            store.transition("t", State.PREPARING, State.WORKING, "r")
            if script is None:
                self.use(store, run)
            if review:
                store.transition("t", State.WORKING, State.CHECKING, "r")
                store.transition("t", State.CHECKING, State.REVIEWING, "r")
                judge = store.start_review(run, model="j")
                self.use(store, judge)
                store.end_review(judge, Verdict.ACCEPTED, "done")

    def use(self, store, run):
        store.add_usage(run, turn=1, input_tokens=10, output_tokens=5, cache_read=0,
                        cache_write=0, model="m", cost=0.5)

    def tokens(self):
        code, out, err = self.command("status")
        self.assertEqual((code, err), (0, ""))
        return out.splitlines()[1].split()[4]

    def test_status_of_a_script_alone(self):
        self.make()
        self.assertEqual(self.tokens(), "none")

    def test_status_of_a_script_with_a_reviewer(self):
        self.make(review=True)
        self.assertEqual(self.tokens(), "15")

    def test_status_of_an_old_run_without_a_recorded_model(self):
        self.make(script=None)
        self.assertEqual(self.tokens(), "15")

    def test_import_runs_passes_over_a_scripts_run(self):
        self.make()
        with Store.open(self.database) as store:
            scripted = store.runs("t")[0].id
            store.end_run(scripted, Verdict.INTERRUPTED, "r")
            store.add_task("u", title="U", base_commit=self.base, contract="code",
                           prompt="p", branch="botbattery/u", limits={})
            agent = store.start_run("u", model="m", kind="k")
            store.transition("u", State.PREPARING, State.WORKING, "r")
            store.end_run(agent, Verdict.INTERRUPTED, "r")
        kinds = {"k": cli.Kind(None, None, read_run=lambda *_: ([], []))}
        code, out, err = self.command("import", "--runs", kinds=kinds)
        self.assertEqual((code, err), (0, ""))
        self.assertNotIn(scripted, out)
        self.assertIn("imported 1 runs", out)

    def test_explain_when_only_scripts_have_run(self):
        self.make()
        with Store.open(self.database) as store:
            store.end_run(store.runs("t")[0].id, Verdict.INTERRUPTED, "r")
        code, out, err = self.command("explain")
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(out.startswith("Scripts\n"), out)


if __name__ == "__main__":
    unittest.main()
