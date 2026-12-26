from mock import patch
import pytest

from haupt.background.celeryp.tasks import SchedulerCeleryTasks
from haupt.db.defs import Models
from haupt.db.factories.runs import RunFactory
from haupt.db.queries.runs import STATUS_UPDATE_COLUMNS_DEFER
from haupt.orchestration.scheduler.manager import SchedulingManager
from polyaxon.schemas import (
    ManagedBy,
    V1Operation,
    V1RunEdgeKind,
    V1RunKind,
    V1RunPending,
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
