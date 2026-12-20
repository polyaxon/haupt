from mock import patch
import pytest

from haupt.background.celeryp.tasks import SchedulerCeleryTasks
from haupt.db.defs import Models
from haupt.db.factories.runs import RunFactory
from haupt.db.queries.runs import STATUS_UPDATE_COLUMNS_DEFER
from haupt.orchestration.scheduler.manager import SchedulingManager
from polyaxon.schemas import (
    ManagedBy,
    V1RunEdgeKind,
    V1RunKind,
    V1RunPending,
    V1Statuses,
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
