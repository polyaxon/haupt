from unittest.mock import patch

from django.test import TestCase

from haupt.db.factories.projects import ProjectFactory
from haupt.db.factories.runs import RunFactory
from haupt.db.factories.users import UserFactory
from haupt.db.managers.statuses import new_run_status, new_run_stopping_status
from haupt.db.models.runs import Run
from polyaxon.schemas import V1StatusCondition, V1Statuses


class TestStatuses(TestCase):
    def setUp(self):
        super().setUp()
        self.user = UserFactory()
        self.project = ProjectFactory()
        self.run = RunFactory(project=self.project, user=self.user)

    def test_new_failed_status_after_stopping(self):
        new_run_status(
            self.run,
            condition=V1StatusCondition.get_condition(
                type=V1Statuses.STOPPING, status=True, reason="foo"
            ),
        )
        self.run.refresh_from_db()
        assert len(self.run.status_conditions) == 1

        # Same this condition
        new_run_status(
            self.run,
            condition=V1StatusCondition.get_condition(
                type=V1Statuses.SCHEDULED, status=True, reason="foo"
            ),
        )
        self.run.refresh_from_db()
        assert len(self.run.status_conditions) == 1

        # Different condition's message
        new_run_status(
            self.run,
            condition=V1StatusCondition.get_condition(
                type=V1Statuses.FAILED, status=True, reason="foo", message="New message"
            ),
        )
        self.run.refresh_from_db()
        assert len(self.run.status_conditions) == 2

    def test_new_stopped_status_after_stopping(self):
        new_run_status(
            self.run,
            condition=V1StatusCondition.get_condition(
                type=V1Statuses.STOPPING, status=True, reason="foo"
            ),
        )
        self.run.refresh_from_db()
        assert len(self.run.status_conditions) == 1

        # Same this condition
        new_run_status(
            self.run,
            condition=V1StatusCondition.get_condition(
                type=V1Statuses.RUNNING, status=True, reason="foo"
            ),
        )
        self.run.refresh_from_db()
        assert len(self.run.status_conditions) == 1

        # Different condition's message
        new_run_status(
            self.run,
            condition=V1StatusCondition.get_condition(
                type=V1Statuses.STOPPED,
                status=True,
                reason="foo",
                message="New message",
            ),
        )
        self.run.refresh_from_db()
        assert len(self.run.status_conditions) == 2

    def test_new_status_equality(self):
        new_run_status(
            self.run,
            condition=V1StatusCondition.get_condition(
                type=V1Statuses.SCHEDULED, status=True, reason="foo"
            ),
        )
        self.run.refresh_from_db()
        assert len(self.run.status_conditions) == 1

        # Same condition
        new_run_status(
            self.run,
            condition=V1StatusCondition.get_condition(
                type=V1Statuses.SCHEDULED, status=True, reason="foo"
            ),
        )
        self.run.refresh_from_db()
        assert len(self.run.status_conditions) == 1

        # Different condition's message
        new_run_status(
            self.run,
            condition=V1StatusCondition.get_condition(
                type=V1Statuses.SCHEDULED,
                status=True,
                reason="foo",
                message="New message",
            ),
        )
        self.run.refresh_from_db()
        assert len(self.run.status_conditions) == 1

        # New condition
        new_run_status(
            self.run,
            condition=V1StatusCondition.get_condition(
                type=V1Statuses.RUNNING,
                status=True,
                reason="foo",
                message="New message",
            ),
        )
        self.run.refresh_from_db()
        assert len(self.run.status_conditions) == 2

    def test_status_transition(self):
        new_run_status(
            self.run,
            condition=V1StatusCondition.get_condition(
                type=V1Statuses.SCHEDULED, status=True, reason="foo"
            ),
        )
        self.run.refresh_from_db()
        assert len(self.run.status_conditions) == 1

        # New running condition
        new_run_status(
            self.run,
            condition=V1StatusCondition.get_condition(
                type=V1Statuses.RUNNING,
                status=True,
                reason="foo",
                message="New message",
            ),
        )
        self.run.refresh_from_db()
        assert len(self.run.status_conditions) == 2

        # New warning condition
        new_run_status(
            self.run,
            condition=V1StatusCondition.get_condition(
                type=V1Statuses.WARNING,
                status=True,
                reason="foo",
                message="New message",
            ),
        )
        self.run.refresh_from_db()
        assert len(self.run.status_conditions) == 3

        # New running condition
        new_run_status(
            self.run,
            condition=V1StatusCondition.get_condition(
                type=V1Statuses.RUNNING,
                status=True,
                reason="foo",
                message="New message",
            ),
        )
        self.run.refresh_from_db()
        assert len(self.run.status_conditions) == 4

        # New warning condition
        new_run_status(
            self.run,
            condition=V1StatusCondition.get_condition(
                type=V1Statuses.WARNING,
                status=True,
                reason="foo",
                message="New message",
            ),
        )
        self.run.refresh_from_db()
        assert len(self.run.status_conditions) == 5

    def test_new_status_set_start_date(self):
        # No status change
        assert self.run.started_at is None
        new_run_status(
            self.run,
            condition=V1StatusCondition.get_condition(
                type=V1Statuses.CREATED, status=True
            ),
        )
        assert self.run.started_at is None
        assert self.run.finished_at is None
        assert self.run.wait_time is None
        assert self.run.duration is None

        new_run_status(
            self.run,
            condition=V1StatusCondition.get_condition(
                type=V1Statuses.COMPILED, status=True
            ),
        )
        self.run.refresh_from_db()
        assert self.run.started_at is None
        assert self.run.finished_at is None
        assert self.run.wait_time is None
        assert self.run.duration is None

        # Set a running status
        self.run.status = V1Statuses.CREATED
        new_run_status(
            self.run,
            condition=V1StatusCondition.get_condition(
                type=V1Statuses.STARTING, status=True
            ),
        )
        self.run.refresh_from_db()
        assert self.run.started_at is not None
        assert self.run.finished_at is None
        assert self.run.wait_time == round(
            (self.run.started_at - self.run.created_at).total_seconds(), 2
        )
        assert self.run.duration is None
        started_at = self.run.started_at

        self.run.status = V1Statuses.CREATED
        new_run_status(
            self.run,
            condition=V1StatusCondition.get_condition(
                type=V1Statuses.RUNNING, status=True
            ),
        )
        assert self.run.started_at == started_at
        assert self.run.finished_at is None
        assert self.run.wait_time == round(
            (self.run.started_at - self.run.created_at).total_seconds(), 2
        )
        assert self.run.duration is None
        assert len(self.run.status_conditions) == 3

        condition1 = V1StatusCondition.get_condition(
            type=V1Statuses.STOPPED,
            status="True",
            reason="Run is stopped",
            message="zombie error",
        )
        new_run_status(self.run, condition1)
        self.run.refresh_from_db()
        assert self.run.started_at == started_at
        assert self.run.finished_at is not None
        finished_at = self.run.finished_at
        assert self.run.wait_time == round(
            (self.run.started_at - self.run.created_at).total_seconds(), 2
        )
        assert self.run.duration == round(
            (self.run.finished_at - self.run.started_at).total_seconds(), 2
        )
        assert len(self.run.status_conditions) == 4
        assert self.run.status_conditions[3]["type"] == V1Statuses.STOPPED
        assert self.run.status_conditions[3]["message"] == "zombie error"
        assert self.run.status_conditions[3]["reason"] == "Run is stopped"

        condition2 = V1StatusCondition.get_condition(
            type=V1Statuses.FAILED,
            status="True",
            reason="Run failed",
            message="some error",
        )
        new_run_status(self.run, condition2)
        self.run.refresh_from_db()
        assert self.run.started_at == started_at
        assert self.run.finished_at is not None
        finished_at = self.run.finished_at
        assert self.run.wait_time == round(
            (self.run.started_at - self.run.created_at).total_seconds(), 2
        )
        assert self.run.duration == round(
            (self.run.finished_at - self.run.started_at).total_seconds(), 2
        )
        assert len(self.run.status_conditions) == 4
        assert self.run.status_conditions[3]["type"] == V1Statuses.STOPPED
        assert self.run.status_conditions[3]["message"] == "zombie error"
        assert self.run.status_conditions[3]["reason"] == "Run is stopped"

        # Set force
        new_run_status(self.run, condition2, force=True)
        self.run.refresh_from_db()
        assert self.run.started_at == started_at
        assert self.run.finished_at == finished_at
        assert self.run.wait_time == round(
            (self.run.started_at - self.run.created_at).total_seconds(), 2
        )
        assert self.run.duration == round(
            (self.run.finished_at - self.run.started_at).total_seconds(), 2
        )
        assert len(self.run.status_conditions) == 5
        assert self.run.status_conditions[3]["type"] == V1Statuses.STOPPED
        assert self.run.status_conditions[4]["type"] == V1Statuses.FAILED

        # Update the stopped status force
        condition3 = V1StatusCondition.get_condition(
            type=V1Statuses.STOPPED,
            status="True",
            reason="Run failed",
            message="some error",
        )
        new_run_status(self.run, condition3, force=True)
        self.run.refresh_from_db()
        assert self.run.started_at == started_at
        assert self.run.finished_at == finished_at
        assert self.run.wait_time == round(
            (self.run.started_at - self.run.created_at).total_seconds(), 2
        )
        assert self.run.duration == round(
            (self.run.finished_at - self.run.started_at).total_seconds(), 2
        )
        assert len(self.run.status_conditions) == 6
        assert self.run.status_conditions[3]["type"] == V1Statuses.STOPPED
        assert self.run.status_conditions[4]["type"] == V1Statuses.FAILED
        assert self.run.status_conditions[5]["type"] == V1Statuses.STOPPED
        assert self.run.status_conditions[5]["message"] == "some error"
        assert self.run.status_conditions[5]["reason"] == "Run failed"

    @patch("haupt.common.auditor.record")
    def test_stale_copy_keeps_the_stop(self, auditor_record):
        # The scheduler loaded the run before the API stopped it
        stale = Run.objects.get(pk=self.run.pk)
        assert new_run_stopping_status(self.run, message="stop") is True
        self.run.refresh_from_db()
        assert self.run.status == V1Statuses.STOPPED
        conditions = self.run.status_conditions
        auditor_record.reset_mock()

        new_run_status(
            stale,
            condition=V1StatusCondition.get_condition(
                type=V1Statuses.COMPILED, status=True, reason="SchedulerPrepare"
            ),
        )
        # The scheduler's copy sees the stop, so it won't start the run
        assert stale.status == V1Statuses.STOPPED
        assert auditor_record.call_count == 0
        self.run.refresh_from_db()
        assert self.run.status == V1Statuses.STOPPED
        assert self.run.status_conditions == conditions

    @patch("haupt.common.auditor.record")
    def test_stale_copy_keeps_stopping(self, auditor_record):
        new_run_status(
            self.run,
            condition=V1StatusCondition.get_condition(
                type=V1Statuses.RUNNING, status=True, reason="foo"
            ),
        )
        # The agent loaded the run before the API asked to stop it
        stale = Run.objects.get(pk=self.run.pk)
        assert new_run_stopping_status(self.run, message="stop") is True
        self.run.refresh_from_db()
        assert self.run.status == V1Statuses.STOPPING
        conditions = self.run.status_conditions
        auditor_record.reset_mock()

        new_run_status(
            stale,
            condition=V1StatusCondition.get_condition(
                type=V1Statuses.RUNNING, status=True, reason="foo", message="still"
            ),
        )
        assert stale.status == V1Statuses.STOPPING
        assert auditor_record.call_count == 0
        self.run.refresh_from_db()
        assert self.run.status == V1Statuses.STOPPING
        assert self.run.status_conditions == conditions

    def _load_compiled_run(self):
        new_run_status(
            self.run,
            condition=V1StatusCondition.get_condition(
                type=V1Statuses.COMPILED, status=True, reason="SchedulerPrepare"
            ),
        )
        return Run.objects.get(pk=self.run.pk)

    @patch("haupt.common.auditor.record")
    def test_stop_after_scheduling_uses_stopping(self, auditor_record):
        stale = self._load_compiled_run()
        new_run_status(
            self.run,
            condition=V1StatusCondition.get_condition(
                type=V1Statuses.SCHEDULED, status=True, reason="AgentController"
            ),
        )
        auditor_record.reset_mock()

        assert new_run_stopping_status(stale, message="stop") is True
        self.run.refresh_from_db()
        assert self.run.status == V1Statuses.STOPPING
        assert [c["type"] for c in self.run.status_conditions[-2:]] == [
            V1Statuses.SCHEDULED,
            V1Statuses.STOPPING,
        ]
        auditor_record.assert_not_called()

    @patch("haupt.common.auditor.record")
    def test_stop_after_success_is_ignored(self, auditor_record):
        stale = self._load_compiled_run()
        new_run_status(
            self.run,
            condition=V1StatusCondition.get_condition(
                type=V1Statuses.SUCCEEDED, status=True, reason="AgentController"
            ),
        )
        self.run.refresh_from_db()
        conditions = self.run.status_conditions
        auditor_record.reset_mock()

        assert new_run_stopping_status(stale, message="stop") is False
        self.run.refresh_from_db()
        assert self.run.status == V1Statuses.SUCCEEDED
        assert self.run.status_conditions == conditions
        auditor_record.assert_not_called()
