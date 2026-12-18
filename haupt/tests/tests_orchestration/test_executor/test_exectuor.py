from mock import MagicMock, patch

from django.test import TestCase

from haupt.background.celeryp.tasks import SchedulerCeleryTasks
from haupt.common import auditor
from haupt.common.events.registry import run as run_events
from haupt.orchestration import executor
from haupt.orchestration.executor.handlers import APIHandler
from polyaxon._constants.metadata import META_UPLOAD_ARTIFACTS
from polyaxon.schemas import ManagedBy, V1RunPending


class States:
    workers = None


class DummyWorkers:
    @staticmethod
    def send(task, **kwargs):
        States.workers = {"task": task}
        States.workers.update(kwargs)


class TestExecutorRecord(TestCase):
    def setUp(self):
        super().setUp()
        from haupt.common.events import auditor_subscriptions  # noqa
        from haupt.orchestration.executor import subscriptions  # noqa

        executor.validate_and_setup()
        auditor.validate_and_setup()
        self.user = MagicMock(id=1)
        self.owner = MagicMock(id=1, name="owner")
        self.project = MagicMock(id=1, owner=self.owner, name="project")

    @patch("haupt.orchestration.executor.service.ExecutorService.record")
    def test_create_run_creation_is_recorded_by_executor(self, executor_record):
        run = MagicMock(project=self.project)
        auditor.record(run_events.RUN_CREATED, instance=run)
        assert executor_record.call_count == 1
        call_args, call_kwargs = executor_record.call_args
        assert call_kwargs["event_type"] == run_events.RUN_CREATED


class TestExecutorHandlers(TestCase):
    def setUp(self):
        super().setUp()
        from haupt.common.events import auditor_subscriptions  # noqa
        from haupt.orchestration.executor import subscriptions  # noqa

        auditor.validate_and_setup()
        self.user = MagicMock(id=1)
        self.owner = MagicMock(id=1, name="owner")
        self.project = MagicMock(id=1, owner=self.owner, name="project")

    def test_create_run_handler_non_managed_run(self):
        States.workers = None
        event = MagicMock(data={"managed_by": ManagedBy.USER})
        APIHandler.handle_run_created(None, event=event)
        assert States.workers is None

    def test_create_run_handler_pipeline_run(self):
        States.workers = None
        data = {"managed_by": ManagedBy.AGENT, "pipeline_id": 1}
        pipeline = MagicMock(is_executable_dag=False)
        event = MagicMock(
            data=data, instance=MagicMock(pipeline_id=1, pipeline=pipeline)
        )
        APIHandler.handle_run_created(None, event=event)
        assert States.workers is None

    def test_create_run_handler_call_child_prepares_on_commit(self):
        States.workers = None
        data = {"managed_by": ManagedBy.AGENT, "pipeline_id": 1}
        pipeline = MagicMock(is_executable_dag=True)
        event = MagicMock(
            data=data,
            instance=MagicMock(
                pipeline_id=1, pipeline=pipeline, meta_info={}, pending=None
            ),
        )
        # Once its caller's edge is saved with it
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            APIHandler.handle_run_created(DummyWorkers, event=event)
            assert States.workers is None
        assert len(callbacks) == 1
        assert States.workers["task"] == SchedulerCeleryTasks.RUNS_PREPARE

    def test_create_run_handler(self):
        States.workers = None
        data = {"id": 1, "managed_by": ManagedBy.AGENT, "pipeline_id": None}
        event = MagicMock(
            data=data,
            instance=MagicMock(meta_info=None, pending=None, pipeline_id=None),
        )
        APIHandler.handle_run_created(DummyWorkers, event=event)
        assert States.workers["task"] == SchedulerCeleryTasks.RUNS_PREPARE

        States.workers = None
        event = MagicMock(
            data=data, instance=MagicMock(meta_info={}, pending=None, pipeline_id=None)
        )
        APIHandler.handle_run_created(DummyWorkers, event=event)
        assert States.workers["task"] == SchedulerCeleryTasks.RUNS_PREPARE

        States.workers = None
        event = MagicMock(
            data=data,
            instance=MagicMock(
                meta_info={"is_approved": False}, pending=V1RunPending.APPROVAL
            ),
        )
        APIHandler.handle_run_created(DummyWorkers, event=event)
        assert States.workers is None

        States.workers = None
        event = MagicMock(
            data=data,
            instance=MagicMock(
                meta_info={"is_approved": False}, pending=V1RunPending.UPLOAD
            ),
        )
        APIHandler.handle_run_created(DummyWorkers, event=event)
        assert States.workers is None

        States.workers = None
        event = MagicMock(
            data=data,
            instance=MagicMock(
                meta_info={"is_approved": False}, pending=V1RunPending.BUILD
            ),
        )
        APIHandler.handle_run_created(DummyWorkers, event=event)
        assert States.workers is None

        States.workers = None
        event = MagicMock(
            data=data,
            instance=MagicMock(
                meta_info={"is_approved": True}, pending=None, pipeline_id=None
            ),
        )
        APIHandler.handle_run_created(DummyWorkers, event=event)
        assert States.workers["task"] == SchedulerCeleryTasks.RUNS_PREPARE

        States.workers = None
        event = MagicMock(
            data=data,
            instance=MagicMock(
                managed_by=ManagedBy.AGENT, pending=None, pipeline_id=None
            ),
        )
        APIHandler.handle_run_created(DummyWorkers, event=event)
        assert States.workers["task"] == SchedulerCeleryTasks.RUNS_PREPARE

        States.workers = None
        event = MagicMock(
            data=data,
            instance=MagicMock(
                managed_by=ManagedBy.CLI, pending=None, pipeline_id=None
            ),
        )
        APIHandler.handle_run_created(DummyWorkers, event=event)
        assert States.workers["task"] == SchedulerCeleryTasks.RUNS_PREPARE

    @patch("haupt.orchestration.executor.handlers.conf.get", return_value=True)
    def test_create_run_handler_upload_is_eager(self, _):
        data = {"id": 1, "managed_by": ManagedBy.AGENT, "pipeline_id": None}
        # A mount (no meta) and `polyaxon run -u` (meta) compile in the request
        for meta_info in [None, {META_UPLOAD_ARTIFACTS: "uploads"}]:
            States.workers = None
            event = MagicMock(
                data=data,
                instance=MagicMock(
                    managed_by=ManagedBy.AGENT,
                    meta_info=meta_info,
                    pending=V1RunPending.UPLOAD,
                    pipeline_id=None,
                    cloning_kind=None,
                ),
            )
            APIHandler.handle_run_created(DummyWorkers, event=event)
            assert States.workers["task"] == SchedulerCeleryTasks.RUNS_PREPARE
            assert States.workers["delay"] is False

        # A run without an upload still goes to the scheduler
        States.workers = None
        event = MagicMock(
            data=data,
            instance=MagicMock(
                managed_by=ManagedBy.AGENT,
                meta_info=None,
                pending=None,
                pipeline_id=None,
                cloning_kind=None,
            ),
        )
        APIHandler.handle_run_created(DummyWorkers, event=event)
        assert States.workers["delay"] is True

    def test_stop_run_handler_managed_run(self):
        States.workers = None
        event = MagicMock(
            data={"id": 1, "managed_by": ManagedBy.AGENT},
            instance=MagicMock(is_matrix=False, is_dag=False, is_schedule=False),
        )
        APIHandler.handle_run_stopped_triggered(DummyWorkers, event=event)
        assert States.workers is None

    def test_skip_run_handler_managed_run(self):
        States.workers = None
        event = MagicMock(
            data={"id": 1, "managed_by": ManagedBy.AGENT},
            instance=MagicMock(is_matrix=False, is_dag=False, is_schedule=False),
        )
        APIHandler.handle_run_skipped_triggered(DummyWorkers, event=event)
        assert States.workers is None
