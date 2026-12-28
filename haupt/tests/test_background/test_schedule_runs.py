from datetime import datetime, timedelta, timezone
from itertools import product
from mock import patch
import pytest

from django.utils.timezone import now
from rest_framework.exceptions import ValidationError

from haupt.db.managers.live_state import archive_run, delete_in_progress_run
from haupt.db.managers.statuses import (
    bulk_new_run_status,
    new_run_status,
    new_run_stop_status,
)
from haupt.orchestration import operations
from haupt.orchestration.crons.heartbeats import CronsHeartbeatManager
from haupt.orchestration.scheduler.manager import SchedulingManager
from polyaxon import settings as polyaxon_settings
from polyaxon._connections import V1Connection, V1ConnectionKind
from polyaxon._schemas.agent import AgentConfig
from polyaxon.schemas import V1CompiledOperation, V1StatusCondition, V1Statuses
from tests.test_background.case import BaseTest


HOURLY = (
    {"kind": "interval", "frequency": 3600},
    {"kind": "cron", "cron": "0 * * * *"},
)


@pytest.mark.background_mark
class TestScheduleRuns(BaseTest):
    start = datetime(2024, 1, 1, 10, tzinfo=timezone.utc)  # Monday
    hour = timedelta(hours=1)

    def setUp(self):
        super().setUp()
        patcher = patch("haupt.common.workers.send")
        self.send = patcher.start()
        self.addCleanup(patcher.stop)

    def _schedule(self, **schedule):
        return operations.init_and_save_run(
            project_id=self.project.id,
            user_id=self.user.id,
            op_spec={
                "kind": "operation",
                "schedule": {"startAt": self.start.isoformat(), **schedule},
                "component": {
                    "run": {"kind": "job", "container": {"image": "busybox:7"}}
                },
            },
        )

    def _next(self, run):
        spec = V1CompiledOperation.read(run.content)
        if SchedulingManager.RESOLVER._create_operation_schedule(run, spec):
            return run.pipeline_runs.latest("id")
        run.refresh_from_db()
        assert run.status == V1Statuses.SUCCEEDED
        return None

    def _resume(self, run, at, content=None):
        run.refresh_from_db()
        with patch("polyaxon._schemas.lifecycle.now", return_value=at):
            operations.resume_run(run=run, content=content)
        run.refresh_from_db()

    def _set_agent(self):
        agent_config = AgentConfig(
            namespace="schedule-test",
            artifacts_store=V1Connection(name="artifacts", kind=V1ConnectionKind.S3),
        )
        config = patch.object(polyaxon_settings, "AGENT_CONFIG", agent_config)
        config.start()
        self.addCleanup(config.stop)

    def _start(self, run):
        SchedulingManager.runs_prepare(run.id, start=False)
        SchedulingManager.runs_start(run.id)

    def _set_status(self, run, status=V1Statuses.SUCCEEDED):
        new_run_status(run, V1StatusCondition.get_condition(type=status, status=True))

    def _heartbeat(self):
        self.send.reset_mock()
        CronsHeartbeatManager.heartbeat_out_of_sync_schedules()
        return [call[1]["kwargs"]["run_id"] for call in self.send.call_args_list]

    def _overlapping_runs(self, older=V1Statuses.RUNNING):
        run = self._schedule(kind="interval", frequency=3600, dependsOnPast=False)
        first = self._next(run)
        self._set_status(run, V1Statuses.RUNNING)
        self._set_status(first, V1Statuses.COMPILED)
        SchedulingManager.runs_start(first.id)
        self._set_status(first, older)
        return run, run.pipeline_runs.exclude(id=first.id).get()

    def test_waiting_children_do_not_consume_slots_on_resume(self):
        for schedule in HOURLY:
            with self.subTest(schedule=schedule):
                run = self._schedule(**schedule, maxRuns=3)
                self._set_status(self._next(run))
                for minute in (50, 55):
                    assert self._next(run).schedule_at == self.start + self.hour
                    SchedulingManager.runs_stop(run.id)
                    self._resume(run, self.start + timedelta(minutes=minute))

                # The worker is late. Keep 11:00 and catch up normally after that.
                with patch(
                    "haupt.orchestration.scheduler.resolver.now",
                    return_value=self.start + timedelta(hours=1, minutes=5),
                ):
                    second = self._next(run)
                assert second.schedule_at == self.start + self.hour
                self._set_status(second)
                third = self._next(run)
                assert third.schedule_at == self.start + 2 * self.hour
                self._set_status(third)
                assert self._next(run) is None

    def test_latest_resume_skips_only_slots_while_stopped(self):
        for schedule in HOURLY:
            with self.subTest(schedule=schedule):
                run = self._schedule(**schedule)
                first = self._next(run)
                assert first.schedule_at == self.start
                self._set_status(first)
                SchedulingManager.runs_stop(run.id)
                self._resume(run, self.start + timedelta(minutes=5))
                assert self._next(run).schedule_at == self.start + self.hour
                SchedulingManager.runs_stop(run.id)
                self._resume(run, self.start + timedelta(hours=6, minutes=5))
                assert self._next(run).schedule_at == self.start + 7 * self.hour

    def test_restart_skips_backfill_and_resets_max_runs(self):
        for schedule, restart in product(
            HOURLY, (operations.restart_run, operations.copy_run)
        ):
            with self.subTest(schedule=schedule, restart=restart):
                run = self._schedule(**schedule, maxRuns=1)
                original = self._next(run)
                assert original.schedule_at == self.start
                self._set_status(original)
                assert self._next(run) is None

                restart_at = self.start + timedelta(hours=6, minutes=5)
                with patch("django.utils.timezone.now", return_value=restart_at):
                    restarted = restart(run=run)
                restarted.refresh_from_db()
                child = self._next(restarted)
                assert child.schedule_at == self.start + 7 * self.hour
                self._set_status(child)
                assert self._next(restarted) is None

    def test_restarting_a_scheduled_sweep_keeps_allowed_failures(self):
        self._set_agent()
        schedule = operations.init_and_save_run(
            project_id=self.project.id,
            user_id=self.user.id,
            op_spec={
                "schedule": {"kind": "datetime", "startAt": self.start.isoformat()},
                "allowFailure": True,
                "inputs": [{"name": "seed", "type": "int"}],
                "matrix": {
                    "kind": "grid",
                    "params": {"seed": {"kind": "choice", "value": [1, 2]}},
                },
                "run": {"kind": "job", "container": {"image": "busybox"}},
            },
        )
        self._start(schedule)
        occurrence = schedule.pipeline_runs.get()

        def finish_sweep(sweep):
            SchedulingManager.runs_prepare(sweep.id, start=False)
            first, second = sweep.pipeline_runs.all()
            self._set_status(first, V1Statuses.FAILED)
            self._set_status(second, V1Statuses.SUCCEEDED)
            SchedulingManager.runs_check_pipeline(sweep.id)
            sweep.refresh_from_db()
            assert sweep.status == V1Statuses.SUCCEEDED, sweep.status_conditions

        finish_sweep(occurrence)
        finish_sweep(operations.restart_run(run=occurrence))
        finish_sweep(operations.copy_run(run=occurrence))

    def test_resume_on_friday_keeps_mondays_run(self):
        run = self._schedule(kind="cron", cron="0 10 * * 1")
        self._set_status(self._next(run))
        self._next(run)
        SchedulingManager.runs_stop(run.id)
        self._resume(run, self.start + timedelta(days=4))
        assert self._next(run).schedule_at == self.start + timedelta(days=7)

    def test_stopped_active_child_counts_towards_max_runs(self):
        run = self._schedule(kind="interval", frequency=3600, maxRuns=2)
        child = self._next(run)
        new_run_status(
            child, V1StatusCondition.get_condition(type=V1Statuses.RUNNING, status=True)
        )
        SchedulingManager.runs_stop(run.id)
        child.refresh_from_db()
        assert child.status == V1Statuses.STOPPING
        new_run_stop_status(child, message=None)
        SchedulingManager.runs_stop(run.id)
        self._resume(run, self.start + timedelta(minutes=30))
        child.refresh_from_db()
        assert child.status == V1Statuses.STOPPED
        second = self._next(run)
        assert second.schedule_at == self.start + self.hour
        self._set_status(second)
        assert self._next(run) is None

    def test_started_run_stopped_by_the_schedule_counts_towards_max_runs(self):
        run = self._schedule(kind="interval", frequency=3600, maxRuns=1)
        child = self._next(run)
        self._set_status(child, V1Statuses.RUNNING)
        # How a schedule stops a started DAG that has nothing left to run.
        new_run_status(
            child,
            V1StatusCondition.get_condition(
                type=V1Statuses.STOPPED, status=True, reason="PipelineStopping"
            ),
        )
        SchedulingManager.runs_stop(run.id)
        self._resume(run, self.start + timedelta(minutes=30))
        assert self._next(run) is None

    def test_end_at_passes_while_stopped(self):
        end = self.start + self.hour
        run = self._schedule(kind="cron", cron="@hourly", endAt=end.isoformat())
        with patch(
            "haupt.orchestration.scheduler.resolver.now", return_value=self.start
        ):
            assert self._next(run).schedule_at == self.start
        SchedulingManager.runs_stop(run.id)
        self._resume(run, end + self.hour)
        assert self._next(run) is None

    def test_one_off_stopped_before_due_runs_once_even_if_overdue(self):
        for delta in (-self.hour, self.hour):
            with self.subTest(delta=delta):
                run = self._schedule(kind="datetime")
                self._next(run)
                SchedulingManager.runs_stop(run.id)
                self._resume(run, self.start + delta)
                child = self._next(run)
                assert child.schedule_at == self.start
                self._set_status(child)
                assert self._next(run) is None

    def test_one_off_does_not_repeat_after_failure_stop_or_archive(self):
        for status in (V1Statuses.FAILED, V1Statuses.STOPPED):
            with self.subTest(status=status):
                run = self._schedule(kind="datetime")
                self._set_status(self._next(run), status)
                assert self._next(run) is None

        run = self._schedule(kind="datetime")
        archive_run(self._next(run))
        assert self._next(run) is None

    def test_user_cancellation_consumes_the_slot_after_resume(self):
        for schedule, bulk in product(HOURLY, (False, True)):
            with self.subTest(schedule=schedule, bulk=bulk):
                run = self._schedule(**schedule)
                self._set_status(self._next(run))
                waiting = self._next(run)
                if bulk:
                    bulk_new_run_status(
                        [waiting],
                        V1StatusCondition.get_condition(
                            type=V1Statuses.STOPPED, status=True, reason="EventHandler"
                        ),
                    )
                else:
                    new_run_stop_status(waiting, message=None)
                SchedulingManager.runs_stop(run.id)
                self._resume(run, self.start + timedelta(minutes=55))
                assert self._next(run).schedule_at == self.start + 2 * self.hour

    def test_user_cancellation_after_the_schedule_cancelled_the_run_first(self):
        run = self._schedule(kind="interval", frequency=3600)
        self._set_status(self._next(run))
        waiting = self._next(run)
        SchedulingManager.runs_stop(run.id)
        self._resume(waiting, self.start + timedelta(minutes=50))
        bulk_new_run_status(
            [waiting],
            V1StatusCondition.get_condition(
                type=V1Statuses.STOPPED, status=True, reason="EventHandler"
            ),
        )
        self._resume(run, self.start + timedelta(minutes=55))
        assert self._next(run).schedule_at == self.start + 2 * self.hour

    def test_bulk_stop_of_parent_and_child_cancels_the_one_off(self):
        run = self._schedule(kind="datetime")
        child = self._next(run)
        bulk_new_run_status(
            [run, child],
            V1StatusCondition.get_condition(
                type=V1Statuses.STOPPED, status=True, reason="EventHandler"
            ),
        )
        self._resume(run, self.start - self.hour)
        assert self._next(run) is None

    def test_higher_limit_and_run_patch_apply_to_next_child(self):
        run = self._schedule(kind="interval", frequency=3600, maxRuns=1)
        self._set_status(self._next(run))
        assert self._next(run) is None
        self._resume(
            run,
            self.start + timedelta(minutes=30),
            content={
                "schedule": {
                    "kind": "interval",
                    "frequency": 3600,
                    "startAt": self.start.isoformat(),
                    "maxRuns": 2,
                },
                "runPatch": {"container": {"image": "busybox:8"}},
            },
        )
        next_child = self._next(run)
        assert next_child.schedule_at == self.start + self.hour
        spec = V1CompiledOperation.read(next_child.content)
        assert spec.run.container.image == "busybox:8"
        self._set_status(next_child)
        assert self._next(run) is None

    def test_child_start_completion_and_replays_create_one_successor(self):
        for depends in (True, False):
            with self.subTest(depends_on_past=depends):
                run = self._schedule(
                    kind="interval", frequency=3600, dependsOnPast=depends
                )
                first = self._next(run)
                self._set_status(run, V1Statuses.RUNNING)
                self._set_status(first, V1Statuses.COMPILED)
                SchedulingManager.runs_start(first.id)
                SchedulingManager.runs_start(first.id)
                assert run.pipeline_runs.count() == (1 if depends else 2)

                self._set_status(first, V1Statuses.FAILED)
                SchedulingManager.runs_notify_done(first.id)
                successor = run.pipeline_runs.exclude(id=first.id).get()
                assert successor.schedule_at == self.start + self.hour

                # Retry the older child while its successor is still waiting.
                self._resume(first, self.start + timedelta(minutes=5))
                self._set_status(first, V1Statuses.COMPILED)
                SchedulingManager.runs_start(first.id)
                self._set_status(first, V1Statuses.SUCCEEDED)
                SchedulingManager.runs_wakeup_schedule(run.id)
                SchedulingManager.runs_notify_done(first.id)
                SchedulingManager.runs_notify_done(first.id)
                SchedulingManager.runs_wakeup_schedule(run.id)
                assert run.pipeline_runs.exclude(id=first.id).get() == successor

    def test_completion_and_heartbeat_during_stop_do_not_advance(self):
        run = self._schedule(kind="cron", cron="@hourly", dependsOnPast=True)
        child = self._next(run)
        self._set_status(run, V1Statuses.STOPPING)
        self._set_status(child, V1Statuses.STOPPED)
        SchedulingManager.runs_notify_done(child.id)
        SchedulingManager.runs_wakeup_schedule(run.id)
        assert run.pipeline_runs.count() == 1
        self._set_status(run, V1Statuses.STOPPED)
        SchedulingManager.runs_notify_done(child.id)
        assert run.pipeline_runs.count() == 1

    def test_without_depends_on_past_recovers_a_missing_start(self):
        for status, reason in (
            (V1Statuses.FAILED, "SchedulerPrepare"),
            (V1Statuses.SUCCEEDED, "CacheHit"),
        ):
            with self.subTest(reason=reason):
                run = self._schedule(kind="cron", cron="@hourly", dependsOnPast=False)
                first = self._next(run)
                self._set_status(run, V1Statuses.RUNNING)
                new_run_status(
                    first,
                    V1StatusCondition.get_condition(
                        type=status, status=True, reason=reason
                    ),
                )
                if reason == "CacheHit":
                    SchedulingManager.runs_wakeup_schedule(run.id)
                else:
                    SchedulingManager.runs_notify_done(first.id)
                successor = run.pipeline_runs.exclude(id=first.id).get()
                assert successor.schedule_at == self.start + self.hour

    def test_heartbeat_recovers_a_lost_completion_while_an_older_run_is_going(self):
        for older in (V1Statuses.QUEUED, V1Statuses.RUNNING):
            with self.subTest(older=older):
                run, waiting = self._overlapping_runs(older)
                assert self._heartbeat() == []

                self._set_status(waiting, V1Statuses.FAILED)
                waiting.finished_at = now() - timedelta(minutes=5)
                waiting.save(update_fields=["finished_at"])
                assert self._heartbeat() == [run.id]

                SchedulingManager.runs_wakeup_schedule(run.id)
                successor = run.pipeline_runs.latest("id")
                assert successor.schedule_at == self.start + 2 * self.hour
                assert self._heartbeat() == []

    def test_heartbeat_replaces_an_archived_or_deleted_waiting_run(self):
        for hide, stopped in product(
            (archive_run, delete_in_progress_run), (False, True)
        ):
            with self.subTest(action=hide.__name__, stopped=stopped):
                run, waiting = self._overlapping_runs()
                hide(waiting)
                if stopped:
                    # The agent stops archived jobs, nothing stops archived DAGs.
                    self._set_status(waiting, V1Statuses.STOPPED)
                assert self._heartbeat() == [run.id]

                SchedulingManager.runs_wakeup_schedule(run.id)
                successor = run.pipeline_runs.latest("id")
                assert successor.schedule_at == self.start + 2 * self.hour
                assert self._heartbeat() == []

    def test_error_in_the_first_run_keeps_its_message(self):
        run = self._schedule(kind="interval", frequency=3600)
        self._set_status(run, V1Statuses.COMPILED)
        with patch.object(
            operations, "init_run", side_effect=ValidationError("Wrong queue")
        ):
            SchedulingManager.runs_start(run.id)
        run.refresh_from_db()
        assert run.status == V1Statuses.FAILED
        assert "Wrong queue" in run.get_last_condition()["message"]

    def test_unexpected_errors_are_retried(self):
        run = self._schedule(kind="interval", frequency=3600, dependsOnPast=False)
        self._set_status(run, V1Statuses.COMPILED)
        error = patch.object(operations, "init_run", side_effect=RuntimeError("bug"))
        with error:
            SchedulingManager.runs_start(run.id)
        run.refresh_from_db()
        assert run.status == V1Statuses.RUNNING
        assert self._heartbeat() == [run.id]
        SchedulingManager.runs_wakeup_schedule(run.id)
        first = run.pipeline_runs.get()
        assert first.schedule_at == self.start

        # The run stays compiled, so its start is retried.
        self._set_status(first, V1Statuses.COMPILED)
        with error, self.assertRaises(RuntimeError):
            SchedulingManager.runs_start(first.id)
        first.refresh_from_db()
        assert first.status == V1Statuses.COMPILED
        SchedulingManager.runs_start(first.id)
        first.refresh_from_db()
        assert first.status == V1Statuses.QUEUED
        second = run.pipeline_runs.exclude(id=first.id).get()
        assert second.schedule_at == self.start + self.hour

        self._set_status(second)
        with error:
            SchedulingManager.runs_notify_done(second.id)
            SchedulingManager.runs_wakeup_schedule(run.id)
        assert run.pipeline_runs.count() == 2
        SchedulingManager.runs_wakeup_schedule(run.id)
        third = run.pipeline_runs.latest("id")
        assert third.schedule_at == self.start + 2 * self.hour

    def test_templated_start_without_a_timezone(self):
        self._set_agent()
        start = (now() + timedelta(days=1)).replace(microsecond=0)
        run = operations.init_and_save_run(
            project_id=self.project.id,
            user_id=self.user.id,
            op_spec={
                "kind": "operation",
                "params": {"when": start.strftime("%Y-%m-%dT%H:%M:%S")},
                "schedule": {
                    "kind": "interval",
                    "frequency": 3600,
                    "startAt": "{{ when }}",
                },
                "component": {
                    "inputs": [{"name": "when", "type": "str"}],
                    "run": {"kind": "job", "container": {"image": "busybox:7"}},
                },
            },
        )
        restarted = operations.restart_run(run, user_id=self.user.id)
        for schedule in (run, restarted):
            self._start(schedule)
            assert schedule.pipeline_runs.get().schedule_at == start

        SchedulingManager.runs_stop(run.id)
        self._resume(run, now())
        self._start(run)
        assert [r.schedule_at for r in run.pipeline_runs.all()] == [start, start]

    def test_archived_or_deleted_waiting_run_uses_its_slot_on_resume(self):
        for hide, stopped in product(
            (archive_run, delete_in_progress_run), (False, True)
        ):
            with self.subTest(action=hide.__name__, stopped=stopped):
                run = self._schedule(kind="interval", frequency=3600)
                self._set_status(self._next(run))
                waiting = self._next(run)
                hide(waiting)
                if stopped:
                    self._set_status(waiting, V1Statuses.STOPPED)
                SchedulingManager.runs_stop(run.id)
                self._resume(run, self.start + timedelta(minutes=30))
                self._set_status(run, V1Statuses.COMPILED)
                SchedulingManager.runs_start(run.id)
                successor = run.pipeline_runs.latest("id")
                assert successor.schedule_at == self.start + 2 * self.hour

    def test_late_messages_wait_for_the_resumed_schedule_to_start(self):
        self._set_agent()
        run = self._schedule(kind="interval", frequency=3600)
        self._start(run)
        old = run.pipeline_runs.get()
        SchedulingManager.runs_stop(run.id)
        self._resume(run, self.start - self.hour)

        SchedulingManager.runs_start(run.id)
        SchedulingManager.runs_wakeup_schedule(run.id)
        SchedulingManager.runs_prepare(run.id, start=False)
        run.refresh_from_db()
        assert run.status == V1Statuses.COMPILED, run.status_conditions
        SchedulingManager.runs_wakeup_schedule(run.id)
        assert run.pipeline_runs.get() == old

        SchedulingManager.runs_start(run.id)
        replacement = run.pipeline_runs.exclude(id=old.id).get()
        assert replacement.schedule_at == self.start
        SchedulingManager.runs_start(run.id)
        SchedulingManager.runs_wakeup_schedule(run.id)
        assert run.pipeline_runs.exclude(id=old.id).get() == replacement
