from mock import patch
import pytest

from haupt.background.celeryp.tasks import SchedulerCeleryTasks
from haupt.db.defs import Models
from haupt.db.factories.runs import RunFactory
from haupt.db.managers.statuses import new_run_status
from haupt.db.queries.runs import STATUS_UPDATE_COLUMNS_DEFER
from haupt.orchestration import operations
from haupt.orchestration.scheduler.manager import SchedulingManager
from polyaxon._constants.metadata import META_RECOMPILE
from polyaxon.schemas import (
    ManagedBy,
    V1CompiledOperation,
    V1FailureEarlyStopping,
    V1MatrixKind,
    V1Operation,
    V1RunEdgeKind,
    V1RunKind,
    V1RunPending,
    V1StatusCondition,
    V1Statuses,
    V1TriggerPolicy,
)
from tests.test_background.case import BaseTest


@pytest.mark.background_mark
class TestRunsCheckPipeline(BaseTest):
    def _run(self, **kwargs):
        # Managed runs need a specification (`run_created` signal)
        values = {
            "project": self.project,
            "user": self.user,
            "managed_by": ManagedBy.AGENT,
            "raw_content": "test",
        }
        values.update(kwargs)
        return RunFactory(**values)

    def _pipeline(self):
        return self._run(
            kind=V1RunKind.DAG, runtime=V1RunKind.DAG, status=V1Statuses.RUNNING
        )

    def _set_status(self, run, status):
        new_run_status(run, V1StatusCondition.get_condition(type=status, status=True))

    def test_checks_dont_load_the_specification(self):
        pipeline = self._pipeline()
        with self.assertNumQueries(1):
            run = SchedulingManager.get_run(
                run_id=pipeline.id, defer=STATUS_UPDATE_COLUMNS_DEFER
            )
            assert run.is_executable_dag is False
            assert run.status == V1Statuses.RUNNING
            # Saving a final status reads these
            assert run.managed_by == ManagedBy.AGENT
            assert run.pipeline_id is None
        assert {"content", "raw_content", "inputs", "outputs", "params"} <= (
            run.get_deferred_fields()
        )

    def test_a_pending_downstream_run_keeps_its_pipeline_open(self):
        pipeline = self._pipeline()
        done = self._run(pipeline=pipeline, status=V1Statuses.SUCCEEDED)
        waiting = self._run(
            pipeline=pipeline,
            status=V1Statuses.CREATED,
            pending=V1RunPending.APPROVAL,
        )
        Models.RunEdge.objects.create(
            upstream=done, downstream=waiting, kind=V1RunEdgeKind.DAG
        )
        with patch("haupt.common.workers.send") as send:
            SchedulingManager.runs_notify_done(run_id=done.id)
        # Not prepared before its approval, nor is its pipeline checked as done
        assert [(c.args[0], c.kwargs["kwargs"]) for c in send.call_args_list] == [
            (
                SchedulerCeleryTasks.RUNS_CHECK_EARLY_STOPPING,
                {"run_id": pipeline.id},
            )
        ]

    def test_allowed_failures_in_final_status(self):
        failed, succeeded = V1Statuses.FAILED, V1Statuses.SUCCEEDED
        allowed = {"allow_failure": True}
        for kind, runtime in (
            (V1RunKind.DAG, V1RunKind.DAG),
            (V1RunKind.MATRIX, V1MatrixKind.GRID),
        ):
            for status, meta, expected, message in (
                (succeeded, {}, succeeded, "allowed failures: 1"),
                (failed, {}, failed, "failed operations: 1"),
                (failed, allowed, failed, "failed operations: 2"),
                (V1Statuses.STOPPED, {}, V1Statuses.STOPPED, "stopped"),
                (V1Statuses.SKIPPED, {}, failed, "failed operations: 1"),
            ):
                with self.subTest(kind=kind, status=status, meta=meta):
                    parent = self._run(
                        kind=kind, runtime=runtime, status=V1Statuses.RUNNING
                    )
                    child = self._run(pipeline=parent, status=failed, meta_info=allowed)
                    self._run(pipeline=parent, status=status, meta_info=meta)
                    SchedulingManager.runs_check_pipeline(parent.id)
                    parent.refresh_from_db()
                    child.refresh_from_db()
                    assert child.status == failed
                    assert parent.status == expected
                    assert message in parent.get_last_condition()["message"]

    def test_failed_sweep_needs_a_success_at_each_level(self):
        for sibling in (False, True):
            with self.subTest(sibling=sibling):
                dag = self._pipeline()
                sweep = self._run(
                    pipeline=dag,
                    kind=V1RunKind.MATRIX,
                    status=V1Statuses.RUNNING,
                    meta_info={"allow_failure": True},
                )
                self._run(
                    pipeline=sweep,
                    kind=V1RunKind.JOB,
                    runtime=V1RunKind.TUNER,
                    status=V1Statuses.SUCCEEDED,
                )
                self._run(
                    pipeline=sweep,
                    status=V1Statuses.FAILED,
                    meta_info={"allow_failure": True},
                )
                if sibling:
                    self._run(pipeline=dag, status=V1Statuses.SUCCEEDED)
                SchedulingManager.runs_check_pipeline(sweep.id)
                sweep.refresh_from_db()
                assert sweep.status == V1Statuses.FAILED
                SchedulingManager.runs_check_pipeline(dag.id)
                dag.refresh_from_db()
                assert dag.status == (
                    V1Statuses.SUCCEEDED if sibling else V1Statuses.FAILED
                )

    @patch("haupt.common.workers.send")
    def test_allowed_failure_waits_for_a_successful_retry(self, _):
        dag = self._pipeline()
        child = operations.init_and_save_run(
            project_id=self.project.id,
            user_id=self.user.id,
            pipeline_id=dag.id,
            op_spec={
                "allowFailure": True,
                "termination": {"maxRetries": 1},
                "run": {"kind": "job", "container": {"image": "busybox"}},
            },
        )
        assert V1CompiledOperation.read(child.content).termination.max_retries == 1
        self._set_status(child, V1Statuses.RETRYING)
        SchedulingManager.runs_check_pipeline(dag.id)
        dag.refresh_from_db()
        assert dag.status == V1Statuses.RUNNING

        self._set_status(child, V1Statuses.SUCCEEDED)
        SchedulingManager.runs_check_pipeline(dag.id)
        dag.refresh_from_db()
        assert dag.status == V1Statuses.SUCCEEDED
        assert "allowed failures" not in dag.get_last_condition()["message"]

    @patch("haupt.common.workers.send")
    def test_resume_keeps_the_original_failure_policy(self, _):
        job = {"kind": "job", "container": {"image": "busybox"}}
        for allowed, content, meta in (
            (True, None, {}),
            (True, {"allowFailure": False}, {}),
            (False, {"allowFailure": True, "run": job}, {META_RECOMPILE: True}),
        ):
            with self.subTest(allowed=allowed, content=content):
                dag = self._pipeline()
                self._run(pipeline=dag, status=V1Statuses.SUCCEEDED)
                child = operations.init_and_save_run(
                    project_id=self.project.id,
                    user_id=self.user.id,
                    pipeline_id=dag.id,
                    op_spec={"allowFailure": allowed, "run": job},
                )
                self._set_status(child, V1Statuses.FAILED)
                operations.resume_run(run=child, content=content, meta_info=meta)
                SchedulingManager.runs_check_pipeline(dag.id)
                dag.refresh_from_db()
                assert dag.status == V1Statuses.RUNNING

                self._set_status(child, V1Statuses.FAILED)
                SchedulingManager.runs_check_pipeline(dag.id)
                dag.refresh_from_db()
                child.refresh_from_db()
                assert child.meta_info.get("allow_failure", False) is allowed
                if allowed:
                    assert dag.status == V1Statuses.SUCCEEDED
                    assert "allowed failures: 1" in dag.get_last_condition()["message"]
                else:
                    assert dag.status == V1Statuses.FAILED

    def test_failure_limit_counts_allowed_failures_only_in_sweeps(self):
        limit = [V1FailureEarlyStopping(percent=50)]
        for kind in (V1RunKind.DAG, V1RunKind.MATRIX):
            with self.subTest(kind=kind):
                parent = self._run(kind=kind)
                self._run(
                    pipeline=parent,
                    controller=parent,
                    status=V1Statuses.FAILED,
                    meta_info={"allow_failure": True},
                )
                other = self._run(
                    pipeline=parent, controller=parent, status=V1Statuses.RUNNING
                )
                check = SchedulingManager._check_failure_early_stopping
                assert check(parent, limit) == (kind == V1RunKind.MATRIX)
                other.status = V1Statuses.FAILED
                other.save(update_fields=["status"])
                assert check(parent, limit)

    def test_allowed_failure_matches_both_success_and_failure_triggers(self):
        dag = self._pipeline()
        train = self._run(
            pipeline=dag, status=V1Statuses.FAILED, meta_info={"allow_failure": True}
        )
        other = self._run(pipeline=dag, status=V1Statuses.RUNNING)
        child = self._run(pipeline=dag, status=V1Statuses.CREATED)
        for upstream in (train, other):
            Models.RunEdge.objects.create(
                upstream=upstream, downstream=child, kind=V1RunEdgeKind.DAG
            )

        def check(trigger=None):
            return SchedulingManager._check_upstream_trigger(
                child, V1Operation(trigger=trigger)
            )

        assert check(V1TriggerPolicy.ONE_SUCCEEDED) == (False, False)
        assert check(V1TriggerPolicy.ONE_FAILED) == (True, True)
        assert check() == (False, False)
        other.status = V1Statuses.FAILED
        for meta in (
            {},
            {"allow_failure": False},
            {"allow_failure": None},
            {"allow_failure": True},
        ):
            with self.subTest(meta=meta):
                other.meta_info = meta
                other.save(update_fields=["status", "meta_info"])
                assert check() == (True, meta.get("allow_failure") is True)
                assert check(V1TriggerPolicy.ONE_SUCCEEDED) == (True, True)
                assert check(V1TriggerPolicy.ALL_FAILED) == (True, True)

    def test_one_trigger_completion_order(self):
        failed, succeeded = V1Statuses.FAILED, V1Statuses.SUCCEEDED
        for trigger, match, miss in (
            (V1TriggerPolicy.ONE_FAILED, failed, succeeded),
            (V1TriggerPolicy.ONE_SUCCEEDED, succeeded, failed),
        ):
            for first, second in (
                (match, miss),
                (miss, match),
                (match, match),
                (miss, miss),
            ):
                with self.subTest(trigger=trigger, first=first, second=second):
                    self._check_completion_order(trigger, first, second, match)

    def _check_completion_order(self, trigger, first, second, match):
        pipeline = self._pipeline()
        a = self._run(pipeline=pipeline, status=first)
        b = self._run(pipeline=pipeline, status=V1Statuses.RUNNING)
        child = self._run(
            pipeline=pipeline,
            status=V1Statuses.CREATED,
            raw_content=V1Operation(trigger=trigger).to_source_json(),
        )
        for upstream in (a, b):
            Models.RunEdge.objects.create(
                upstream=upstream, downstream=child, kind=V1RunEdgeKind.DAG
            )

        prepared = []

        def dispatch(task_name, kwargs=None, **_):
            if task_name == SchedulerCeleryTasks.RUNS_PREPARE:
                prepared.append(kwargs["run_id"])
                SchedulingManager.runs_prepare(**kwargs, start=False)

        with (
            patch("haupt.common.workers.send", dispatch),
            patch.object(SchedulingManager, "_resolve", return_value=(None, None)),
        ):
            SchedulingManager.runs_notify_done(run_id=a.id)
            child.refresh_from_db()
            assert child.status == (
                V1Statuses.COMPILED if first == match else V1Statuses.CREATED
            )

            b.status = second
            b.save(update_fields=["status"])
            SchedulingManager.runs_notify_done(run_id=b.id)
            child.refresh_from_db()
            if match in (first, second):
                assert prepared == [child.id]
                assert child.status == V1Statuses.COMPILED
            else:
                assert prepared == []
                assert child.status == V1Statuses.UPSTREAM_FAILED
