from datetime import timedelta
from mock import MagicMock, patch
import pytest

from django.utils.timezone import now

from haupt.background.celeryp.tasks import SchedulerCeleryTasks
from haupt.db.defs import Models
from haupt.db.managers.live_state import (
    archive_run,
    delete_in_progress_run,
    restore_run,
)
from haupt.db.managers.statuses import new_run_status
from haupt.orchestration import operations
from haupt.orchestration.executor.handlers import APIHandler
from haupt.orchestration.scheduler.manager import SchedulingManager
from polyaxon import settings as polyaxon_settings
from polyaxon._connections import V1Connection, V1ConnectionKind
from polyaxon._constants.metadata import META_DESTINATION_IMAGE
from polyaxon._schemas.agent import AgentConfig
from polyaxon.exceptions import PolyaxonCompilerError, PolyaxonSchemaError
from polyaxon.schemas import (
    V1CloningKind,
    V1CompiledOperation,
    V1FailureEarlyStopping,
    V1RunEdgeKind,
    V1RunKind,
    V1RunPending,
    V1StatusCondition,
    V1Statuses,
)
from tests.test_background.case import BaseTest


JOB = {"kind": "job", "container": {"image": "busybox:1"}}


@pytest.mark.background_mark
class TestPipelineResume(BaseTest):
    def setUp(self):
        super().setUp()
        patcher = patch("haupt.common.workers.send")
        self.send = patcher.start()
        self.addCleanup(patcher.stop)
        agent_config = AgentConfig(
            namespace="resume-test",
            artifacts_store=V1Connection(name="artifacts", kind=V1ConnectionKind.S3),
        )
        config = patch.object(polyaxon_settings, "AGENT_CONFIG", agent_config)
        config.start()
        self.addCleanup(config.stop)

    def _create(self, **source):
        return operations.init_and_save_run(
            project_id=self.project.id, user_id=self.user.id, op_spec=source
        )

    def _prepare(self, run):
        SchedulingManager.runs_prepare(run.id, start=False)
        run.refresh_from_db()
        assert run.status == V1Statuses.COMPILED, run.status_conditions

    def _fail_to_prepare(self, run, message):
        SchedulingManager.runs_prepare(run.id)
        run.refresh_from_db()
        assert run.status == V1Statuses.FAILED
        assert message in run.get_last_condition()["message"]

    def _dag(self, *ops):
        dag = self._create(run={"kind": "dag", "operations": list(ops)})
        self._prepare(dag)
        return dag

    def _finish(self, run, status=V1Statuses.SUCCEEDED):
        new_run_status(run, V1StatusCondition.get_condition(type=status, status=True))

    def _start(self, pipeline):
        self._prepare(pipeline)
        self.send.reset_mock()
        SchedulingManager.runs_start_immediately(pipeline.id)
        return [
            sent[1]["kwargs"]["run_id"]
            for sent in self.send.call_args_list
            if sent[0][0] == SchedulerCeleryTasks.RUNS_PREPARE
        ]

    def test_resume_reuses_the_graph_and_waits_for_retried_upstreams(self):
        dag = self._dag(
            {"name": "prep", "run": JOB},
            {"name": "train", "dependencies": ["prep"], "run": JOB},
            {"name": "deploy", "dependencies": ["train"], "run": JOB},
            {
                "name": "report",
                "dependencies": ["train"],
                "trigger": "all_done",
                "run": JOB,
            },
            {"name": "other", "run": JOB},
        )
        ops = {op.name: op for op in dag.pipeline_runs.all()}
        prep, train, deploy = ops["prep"], ops["train"], ops["deploy"]
        report, other = ops["report"], ops["other"]
        self._finish(prep)
        self._finish(train, V1Statuses.FAILED)
        self._finish(deploy, V1Statuses.UPSTREAM_FAILED)
        self._finish(report)
        self._finish(other, V1Statuses.STOPPED)
        self._finish(dag, V1Statuses.STOPPED)
        original = set(dag.pipeline_runs.values_list("uuid", flat=True))

        user = {"user": {"username": "resumer"}}
        operations.resume_run(run=dag, name="again", status_meta_info=user)
        assert set(self._start(dag)) == {train.id, other.id}
        assert dag.name == "again"
        assert user in [c.get("meta_info") for c in dag.status_conditions]
        assert set(dag.pipeline_runs.values_list("uuid", flat=True)) == original
        assert dag.pipeline_runs.get(pk=prep.id).status == V1Statuses.SUCCEEDED
        assert dag.pipeline_runs.filter(status=V1Statuses.CREATED).count() == 4
        self._finish(train)
        self.send.reset_mock()
        SchedulingManager.runs_notify_done(train.id)
        for child in (deploy, report):
            self.send.assert_any_call(
                SchedulerCeleryTasks.RUNS_PREPARE,
                kwargs={"run_id": child.id},
                eager_kwargs={"run": child},
            )
            self._finish(child)
        self._finish(other)
        SchedulingManager.runs_check_pipeline(dag.id)
        dag.refresh_from_db()
        assert dag.status == V1Statuses.SUCCEEDED
        with self.assertRaisesRegex(PolyaxonSchemaError, "restart"):
            operations.resume_run(run=dag)

    def test_individual_resume_invalidates_earlier_reads_only_once(self):
        dag = self._dag(
            {"name": "train", "run": JOB},
            {
                "name": "report",
                "dependencies": ["train"],
                "trigger": "all_done",
                "run": JOB,
            },
            {"name": "deploy", "dependencies": ["train"], "run": JOB},
        )
        train = dag.pipeline_runs.get(name="train")
        report = dag.pipeline_runs.get(name="report")
        deploy = dag.pipeline_runs.get(name="deploy")
        self._finish(train, V1Statuses.FAILED)
        self._prepare(report)
        self._finish(deploy, V1Statuses.UPSTREAM_FAILED)
        operations.resume_run(run=train, content={"resources": {"cpu": "2"}})
        self._finish(train)
        self._finish(report)  # Its finish time is later than the upstream resume.
        self._finish(dag, V1Statuses.FAILED)
        operations.resume_run(run=dag)
        assert set(self._start(dag)) == {report.id, deploy.id}
        self._finish(report)
        self._finish(deploy)
        self._finish(dag)
        for op in (train, report, deploy):
            operations.resume_run(run=op)
            self._finish(op)
        with self.assertRaisesRegex(PolyaxonSchemaError, "Nothing to resume"):
            operations.resume_run(run=dag)

    def test_unrelated_failure_does_not_repeat_finished_operations(self):
        dag = self._dag(
            {"name": "lint", "run": JOB},
            {"name": "train", "run": JOB},
            {
                "name": "rollback",
                "dependencies": ["train"],
                "trigger": "one_failed",
                "run": JOB,
            },
            {
                "name": "cleanup",
                "dependencies": ["rollback"],
                "trigger": "all_done",
                "run": JOB,
            },
        )
        ops = {op.name: op for op in dag.pipeline_runs.all()}
        self._finish(ops["lint"], V1Statuses.FAILED)
        self._finish(ops["train"])
        self._finish(ops["rollback"], V1Statuses.UPSTREAM_FAILED)
        self._finish(ops["cleanup"])
        self._finish(dag, V1Statuses.FAILED)
        operations.resume_run(run=dag)
        assert self._start(dag) == [ops["lint"].id]
        assert dag.pipeline_runs.filter(status=V1Statuses.CREATED).count() == 1

    def test_start_rechecks_one_succeeded_and_skip_on_upstream_skip(self):
        dag = self._dag(
            {"name": "passed", "run": JOB},
            {"name": "skipped", "run": JOB},
            {"name": "retry", "run": JOB},
            {
                "name": "early",
                "run": JOB,
                "trigger": "one_succeeded",
                "dependencies": ["passed", "retry"],
            },
            {
                "name": "skip",
                "run": JOB,
                "trigger": "all_done",
                "skipOnUpstreamSkip": True,
                "dependencies": ["skipped", "retry"],
            },
        )
        ops = {r.name: r for r in dag.pipeline_runs.all()}
        self._finish(ops["passed"])
        self._finish(ops["retry"], V1Statuses.FAILED)
        self._finish(ops["early"])
        for name in ("skipped", "skip"):
            self._finish(ops[name], V1Statuses.SKIPPED)
        self._finish(dag, V1Statuses.FAILED)
        operations.resume_run(run=dag)
        assert set(self._start(dag)) == {ops["early"].id, ops["retry"].id}
        assert dag.pipeline_runs.get(name="skip").status == V1Statuses.SKIPPED

    def test_links_to_outside_runs_do_not_count_in_the_trigger(self):
        outside = self._create(name="outside", run=JOB)
        outside.outputs = {"m": 1}
        outside.save(update_fields=["outputs"])
        self._finish(outside, V1Statuses.FAILED)
        dag = self._dag(
            {"name": "train", "run": JOB},
            {
                "name": "report",
                "dependencies": ["train"],
                "inputs": [{"name": "m", "type": "int"}],
                "params": {
                    "m": {"ref": f"runs.{outside.uuid.hex}", "value": "outputs.m"}
                },
                "run": JOB,
            },
        )
        train = dag.pipeline_runs.get(name="train")
        report = dag.pipeline_runs.get(name="report")
        self._finish(train)
        self._prepare(report)
        self._finish(report)
        self._finish(dag)
        operations.resume_run(run=train)
        self._finish(train)
        operations.resume_run(run=dag)
        assert self._start(dag) == [report.id]
        self._prepare(report)
        assert report.upstream_edges.get(kind=V1RunEdgeKind.RUN).upstream == outside
        assert report.upstream_edges.get(kind=V1RunEdgeKind.DAG).upstream == train

    def test_resume_does_not_start_a_waiting_run_of_another_pipeline(self):
        other = self._dag(
            {"name": "prep", "run": JOB},
            {"name": "train", "dependencies": ["prep"], "run": JOB},
        )
        dag = self._dag({"name": "report", "run": JOB}, {"name": "retry", "run": JOB})
        report = dag.pipeline_runs.get(name="report")
        retry = dag.pipeline_runs.get(name="retry")
        Models.RunEdge.objects.create(
            upstream=other.pipeline_runs.get(name="train"),
            downstream=report,
            kind=V1RunEdgeKind.RUN,
        )
        self._finish(report)
        self._finish(retry, V1Statuses.FAILED)
        self._finish(dag, V1Statuses.FAILED)
        operations.resume_run(run=dag)
        assert self._start(dag) == [retry.id]

    def test_links_added_by_hand_do_not_skip_or_block_a_retry(self):
        linked = self._dag({"name": "linked", "run": JOB}).pipeline_runs.get()
        dag = self._dag(
            {"name": "prep", "run": JOB},
            {
                "name": "train",
                "dependencies": ["prep"],
                "skipOnUpstreamSkip": True,
                "run": JOB,
            },
        )
        train = dag.pipeline_runs.get(name="train")
        self._finish(dag.pipeline_runs.get(name="prep"))
        self._finish(train, V1Statuses.FAILED)
        self._finish(dag, V1Statuses.FAILED)
        Models.RunEdge.objects.create(
            upstream=linked, downstream=train, kind=V1RunEdgeKind.MANUAL
        )
        operations.resume_run(run=dag)
        self._finish(linked, V1Statuses.SKIPPED)
        SchedulingManager.runs_notify_done(linked.id)
        assert self._start(dag) == [train.id]

    def test_archived_pending_upstream_does_not_block_deploy(self):
        dag = self._dag(
            {"name": "lint", "run": JOB, "isApproved": False},
            {"name": "train", "run": JOB},
            {"name": "deploy", "dependencies": ["lint", "train"], "run": JOB},
        )
        ops = {op.name: op for op in dag.pipeline_runs.all()}
        assert ops["lint"].pending == V1RunPending.APPROVAL
        archive_run(ops["lint"])
        self._finish(ops["train"])
        SchedulingManager.runs_notify_done(ops["train"].id)
        self.send.assert_any_call(
            SchedulerCeleryTasks.RUNS_PREPARE,
            kwargs={"run_id": ops["deploy"].id},
            eager_kwargs={"run": ops["deploy"]},
        )

    def test_archived_failed_upstream_does_not_block_deploy(self):
        dag = self._dag(
            {"name": "lint", "run": JOB},
            {"name": "train", "run": JOB},
            {"name": "deploy", "dependencies": ["lint", "train"], "run": JOB},
        )
        ops = {op.name: op for op in dag.pipeline_runs.all()}
        self._finish(ops["lint"], V1Statuses.FAILED)
        archive_run(ops["lint"])
        self._finish(ops["train"])
        SchedulingManager.runs_notify_done(ops["train"].id)
        self.send.assert_any_call(
            SchedulerCeleryTasks.RUNS_PREPARE,
            kwargs={"run_id": ops["deploy"].id},
            eager_kwargs={"run": ops["deploy"]},
        )

    def test_archived_or_deleted_upstream_does_not_block_a_retry(self):
        for remove in (archive_run, delete_in_progress_run):
            with self.subTest(remove=remove.__name__):
                dag = self._dag(
                    {"name": "prep", "run": JOB},
                    {"name": "train", "dependencies": ["prep"], "run": JOB},
                )
                prep = dag.pipeline_runs.get(name="prep")
                train = dag.pipeline_runs.get(name="train")
                self._finish(prep)
                self._finish(train, V1Statuses.FAILED)
                self._finish(dag, V1Statuses.FAILED)
                remove(prep)
                operations.resume_run(run=dag)
                assert self._start(dag) == [train.id]

    def test_retry_with_a_dag_value_that_is_only_known_later(self):
        param = {"ref": "dag", "value": "globals.compiled_at", "contextOnly": True}
        dag = self._dag({"name": "train", "params": {"at": param}, "run": JOB})
        train = dag.pipeline_runs.get()
        self._finish(train, V1Statuses.FAILED)
        self._finish(dag, V1Statuses.FAILED)
        operations.resume_run(run=dag)
        assert self._start(dag) == [train.id]

    def test_only_selected_active_runs_block_resume(self):
        dag = self._dag(
            {"name": "train", "run": JOB},
            {"name": "deploy", "run": JOB, "dependencies": ["train"]},
            {"name": "other", "run": JOB},
        )
        train = dag.pipeline_runs.get(name="train")
        deploy = dag.pipeline_runs.get(name="deploy")
        self._finish(train, V1Statuses.FAILED)
        self._finish(deploy, V1Statuses.RUNNING)
        self._finish(dag.pipeline_runs.get(name="other"), V1Statuses.RUNNING)
        self._finish(dag, V1Statuses.FAILED)
        operations.resume_run(run=dag)
        self._fail_to_prepare(dag, "deploy is active")
        train.refresh_from_db()
        assert train.status == V1Statuses.FAILED
        self._finish(deploy)
        operations.resume_run(run=dag)
        assert self._start(dag) == [train.id]

    def test_ignored_failure_stays_failed_and_does_not_invalidate_its_branch(self):
        dag = self._dag(
            {"name": "lint", "allowFailure": True, "run": JOB},
            {"name": "train", "dependencies": ["lint"], "run": JOB},
            {"name": "retry", "run": JOB},
        )
        for op in dag.pipeline_runs.all():
            self._finish(
                op, V1Statuses.SUCCEEDED if op.name == "train" else V1Statuses.FAILED
            )
        self._finish(dag, V1Statuses.FAILED)
        operations.resume_run(run=dag)
        assert self._start(dag) == [dag.pipeline_runs.get(name="retry").id]
        assert dag.pipeline_runs.get(name="lint").status == V1Statuses.FAILED

    def test_ignored_failure_runs_again_when_nothing_succeeded(self):
        dag = self._dag({"name": "lint", "allowFailure": True, "run": JOB})
        lint = dag.pipeline_runs.get()
        self._finish(lint, V1Statuses.FAILED)
        self._finish(dag, V1Statuses.FAILED)
        operations.resume_run(run=dag)
        assert self._start(dag) == [lint.id]

    def test_individually_repaired_pipeline_finishes_immediately(self):
        dag = self._dag({"name": "train", "run": JOB})
        train = dag.pipeline_runs.get()
        self._finish(train, V1Statuses.FAILED)
        self._finish(dag, V1Statuses.FAILED)
        operations.resume_run(run=train)
        self._finish(train)
        operations.resume_run(run=dag)
        assert self._start(dag) == []
        dag.refresh_from_db()
        assert dag.status == V1Statuses.SUCCEEDED

    def test_sweeps_keep_the_sample_and_reset_failure_counts(self):
        params = {"n": {"kind": "choice", "value": [1, 2, 3, 4]}}
        for matrix in (
            {"kind": "grid", "params": params},
            {"kind": "random", "numRuns": 4, "params": params},
            {"kind": "mapping", "values": [{"n": n} for n in range(4)]},
        ):
            with self.subTest(kind=matrix["kind"]):
                sweep = self._create(
                    run=JOB, inputs=[{"name": "n", "type": "int"}], matrix=matrix
                )
                self._prepare(sweep)
                trials = list(sweep.pipeline_runs.order_by("id"))
                self._finish(trials[0])
                self._finish(trials[1], V1Statuses.FAILED)
                for trial in trials[2:]:
                    self._finish(trial, V1Statuses.STOPPED)
                self._finish(sweep, V1Statuses.STOPPED)
                limit = [V1FailureEarlyStopping(percent=25)]
                assert SchedulingManager._check_failure_early_stopping(sweep, limit)
                operations.resume_run(run=sweep)
                assert set(self._start(sweep)) == {t.id for t in trials[1:]}
                assert not SchedulingManager._check_failure_early_stopping(sweep, limit)
                self._finish(trials[1], V1Statuses.FAILED)
                assert SchedulingManager._check_failure_early_stopping(sweep, limit)
                assert list(
                    sweep.pipeline_runs.order_by("id").values_list("uuid", "params")
                ) == [(t.uuid, t.params) for t in trials]

    def test_nested_pipelines_only_retry_their_unfinished_runs(self):
        dag = self._dag(
            {"name": "prep", "run": JOB},
            {
                "name": "inner",
                "dependencies": ["prep"],
                "run": {
                    "kind": "dag",
                    "operations": [
                        {"name": "a", "run": JOB},
                        {"name": "b", "run": JOB},
                    ],
                },
            },
            {
                "name": "sweep",
                "dependencies": ["prep"],
                "run": JOB,
                "inputs": [{"name": "n", "type": "int"}],
                "matrix": {"kind": "mapping", "values": [{"n": 1}, {"n": 2}]},
            },
        )
        prep = dag.pipeline_runs.get(name="prep")
        self._finish(prep)
        nested = list(dag.pipeline_runs.exclude(pk=prep.id))
        for child in nested:
            self._prepare(child)
            passed, stopped = child.pipeline_runs.order_by("id")
            self._finish(passed)
            self._finish(stopped, V1Statuses.STOPPED)
            self._finish(child, V1Statuses.STOPPED)
        self._finish(dag, V1Statuses.STOPPED)

        operations.resume_run(run=dag)
        assert set(self._start(dag)) == {child.id for child in nested}
        for child in nested:
            stopped = child.pipeline_runs.order_by("id").last()
            assert self._start(child) == [stopped.id]
            assert child.pipeline_runs.count() == 2
            self._finish(stopped)
            self._finish(child)
        self._finish(dag)

        # They already created their runs with the previous results of `prep`
        operations.resume_run(run=prep)
        self._finish(prep)
        operations.resume_run(run=dag)
        self._fail_to_prepare(dag, "Use restart instead")
        assert not dag.pipeline_runs.exclude(status=V1Statuses.SUCCEEDED).exists()

    def test_old_failures_do_not_end_a_resumed_pipeline(self):
        inner = {
            "kind": "dag",
            "operations": [{"name": "a", "run": JOB}, {"name": "b", "run": JOB}],
        }
        dag = self._dag({"name": "inner", "run": inner}, {"name": "other", "run": JOB})
        inner = dag.pipeline_runs.get(name="inner")
        self._prepare(inner)
        a, b = inner.pipeline_runs.order_by("id")
        for run in (a, b, inner, dag):
            self._finish(run, V1Statuses.FAILED)
        self._finish(dag.pipeline_runs.get(name="other"))
        limit = [V1FailureEarlyStopping(percent=25)]
        operations.resume_run(run=dag)
        SchedulingManager.runs_check_pipeline(dag.id)
        assert self._start(dag) == [inner.id]
        SchedulingManager.runs_check_pipeline(inner.id)
        assert not SchedulingManager._check_failure_early_stopping(dag, limit)
        assert set(self._start(inner)) == {a.id, b.id}
        self._finish(a, V1Statuses.FAILED)
        assert SchedulingManager._check_failure_early_stopping(dag, limit)

    def test_function_pipeline_in_a_dag_runs_again(self):
        dag = self._dag({"name": "flow", "run": JOB})
        flow = dag.pipeline_runs.get()
        # Its first call made it a DAG
        Models.Run.objects.filter(pk=flow.id).update(kind=V1RunKind.DAG)
        flow.refresh_from_db()
        call = operations.init_and_save_run(
            project_id=self.project.id,
            user_id=self.user.id,
            pipeline_id=flow.id,
            controller_id=flow.id,
            op_spec={"run": JOB},
        )
        self._finish(call)
        self._finish(flow, V1Statuses.FAILED)
        self._finish(dag, V1Statuses.FAILED)
        operations.resume_run(run=dag)
        assert self._start(dag) == [flow.id]
        call.refresh_from_db()
        assert call.status == V1Statuses.SUCCEEDED

    def test_retry_keeps_what_the_user_added_and_clears_the_old_attempt(self):
        dag = self._dag(
            {"name": "train", "run": JOB, "outputs": [{"name": "m", "type": "int"}]},
            {"name": "check", "run": JOB, "isApproved": False},
        )
        train = dag.pipeline_runs.get(name="train")
        original = self._create(run=JOB)
        Models.Run.objects.filter(pk=train.id).update(
            pending=V1RunPending.CACHE,
            outputs={"m": 1},
            readme="notes",
            tags=["mine"],
        )
        Models.RunEdge.objects.create(
            upstream=original, downstream=train, kind=V1RunEdgeKind.MANUAL
        )
        for run in (*dag.pipeline_runs.all(), dag):
            self._finish(run, V1Statuses.STOPPED)
        operations.resume_run(run=dag)
        assert self._start(dag) == [train.id]
        train.refresh_from_db()
        assert train.pending is train.outputs is None
        assert (train.readme, train.tags) == ("notes", ["mine"])
        assert train.upstream_runs.get() == original
        check = dag.pipeline_runs.get(name="check")
        assert check.pending == V1RunPending.APPROVAL

    def test_failed_image_is_built_again_and_a_built_one_is_kept(self):
        build = {"hubRef": "builder"}
        dag = self._dag(
            {"name": "train", "run": JOB, "build": build},
            {"name": "deploy", "run": JOB, "build": build, "dependencies": ["train"]},
        )
        train = dag.pipeline_runs.get(name="train")
        deploy = dag.pipeline_runs.get(name="deploy")
        builder = self._create(run=JOB)
        for child in (train, deploy):
            Models.RunEdge.objects.create(
                upstream=builder, downstream=child, kind=V1RunEdgeKind.BUILD
            )
        Models.Run.objects.filter(pk=train.id).update(pending=V1RunPending.BUILD)
        Models.Run.objects.filter(pk=deploy.id).update(
            meta_info={META_DESTINATION_IMAGE: "app:built"}
        )
        self._finish(train, V1Statuses.UPSTREAM_FAILED)
        self._finish(deploy, V1Statuses.STOPPED)
        self._finish(dag, V1Statuses.FAILED)
        operations.resume_run(run=dag)
        assert self._start(dag) == [train.id]
        train.refresh_from_db()
        deploy.refresh_from_db()
        assert V1CompiledOperation.read(train.content).build
        assert V1CompiledOperation.read(deploy.content).build is None
        restart = operations.restart_run(run=deploy)
        assert restart.meta_info[META_DESTINATION_IMAGE] == "app:built"

    def test_failed_expansion_does_not_keep_a_part_of_the_graph(self):
        dag = self._create(
            run={
                "kind": "dag",
                "operations": [
                    {"name": "a", "run": JOB},
                    {"name": "b", "dependencies": ["a"], "run": JOB},
                ],
            }
        )
        with patch.object(
            Models.RunEdge.objects,
            "bulk_create",
            side_effect=PolyaxonCompilerError("edges"),
        ):
            SchedulingManager.runs_prepare(dag.id, start=False)
        dag.refresh_from_db()
        assert dag.status == V1Statuses.FAILED
        assert not dag.pipeline_runs.exists()
        operations.resume_run(run=dag)
        self._prepare(dag)
        assert dag.pipeline_runs.count() == 2

    def test_resume_asks_for_approval_again(self):
        matrix = {"kind": "mapping", "values": [{"n": 1}]}
        for source in (
            {"run": {"kind": "dag", "operations": [{"name": "train", "run": JOB}]}},
            {
                "run": JOB,
                "inputs": [{"name": "n", "type": "int"}],
                "matrix": matrix,
            },
        ):
            with self.subTest(source=source):
                pipeline = self._create(isApproved=False, **source)
                self._prepare(pipeline)
                for run in (pipeline.pipeline_runs.get(), pipeline):
                    self._finish(run, V1Statuses.STOPPED)
                Models.Run.objects.filter(pk=pipeline.id).update(pending=None)
                pipeline.refresh_from_db()
                operations.resume_run(run=pipeline)
                self._prepare(pipeline)
                assert pipeline.pending == V1RunPending.APPROVAL

    def test_op_resumed_before_its_dag_starts_once(self):
        dag = self._dag({"name": "train", "run": JOB})
        train = dag.pipeline_runs.get()
        self._finish(train, V1Statuses.FAILED)
        self._finish(dag, V1Statuses.FAILED)
        operations.resume_run(run=dag)
        operations.resume_run(run=train)
        assert self._start(dag) == []
        train.refresh_from_db()
        assert train.status == V1Statuses.RESUMING

    def test_recover_a_lost_prepare(self):
        dag = self._dag({"name": "train", "run": JOB})
        train = dag.pipeline_runs.get()
        self._finish(train, V1Statuses.FAILED)
        self._finish(dag, V1Statuses.FAILED)
        operations.resume_run(run=dag)
        Models.Run.objects.filter(pk=dag.id).update(
            updated_at=now() - timedelta(minutes=10)
        )
        self.send.reset_mock()
        SchedulingManager.reconcile_runs()
        self.send.assert_any_call(
            SchedulerCeleryTasks.RUNS_PREPARE, kwargs={"run_id": dag.id}
        )
        assert self._start(dag) == [train.id]

    def _restart_from(self, dag, from_op, recompile=False, **kwargs):
        """Returns the new ops, and the names of those that run and of those that start."""
        dag.refresh_from_db()
        meta_info = {"from_op": from_op, "recompile": recompile}
        new = operations.restart_run(
            run=dag, user_id=self.user.id, meta_info=meta_info, **kwargs
        )
        started = self._start(new)
        ops = {op.name: op for op in new.pipeline_runs.all()}
        kept = {n for n, op in ops.items() if op.cloning_kind == V1CloningKind.CACHE}
        return ops, set(ops) - kept, {n for n, op in ops.items() if op.id in started}

    def test_restart_from_an_op_runs_what_it_changes_and_what_did_not_finish(self):
        failed, blocked = V1Statuses.FAILED, V1Statuses.UPSTREAM_FAILED
        after_train = {"train", "deploy", "report"}
        for from_op, statuses, runs, starts in (
            ("train", {}, after_train, {"train"}),
            (
                "train",
                {"train": failed, "deploy": blocked, "other": failed},
                {*after_train, "other"},
                {"train", "other"},
            ),
            (
                "other",
                {"train": failed, "deploy": blocked},
                {*after_train, "other"},
                {"train", "other"},
            ),
            (
                "deploy",
                {"prep": failed, "train": blocked, "deploy": blocked},
                {*after_train, "prep"},
                {"prep"},
            ),
            (
                "train",
                {"other": V1Statuses.RUNNING},
                {*after_train, "other"},
                {"train", "other"},
            ),
        ):
            with self.subTest(from_op=from_op, statuses=statuses):
                dag = self._dag(
                    {"name": "prep", "run": JOB},
                    {"name": "train", "dependencies": ["prep"], "run": JOB},
                    {"name": "deploy", "dependencies": ["train"], "run": JOB},
                    {
                        "name": "report",
                        "dependencies": ["train"],
                        "trigger": "all_done",
                        "run": JOB,
                    },
                    {"name": "other", "run": JOB},
                )
                for op in dag.pipeline_runs.all():
                    self._finish(op, statuses.get(op.name, V1Statuses.SUCCEEDED))
                old = set(dag.pipeline_runs.values_list("id", "status"))
                for enabled in (False, True):
                    content = {"cache": {"enable": enabled}}
                    result = self._restart_from(dag, from_op, content=content)
                    assert result[1:] == (runs, starts)
                assert set(dag.pipeline_runs.values_list("id", "status")) == old

    def test_restart_from_an_op_keeps_ignored_failures_and_skipped_ops(self):
        dag = self._dag(
            {"name": "lint", "allowFailure": True, "run": JOB},
            {"name": "skipped", "run": JOB},
            {
                "name": "after",
                "dependencies": ["skipped"],
                "trigger": "all_done",
                "run": JOB,
            },
            {
                "name": "rollback",
                "dependencies": ["after"],
                "trigger": "one_failed",
                "run": JOB,
            },
            {"name": "deploy", "dependencies": ["lint", "after"], "run": JOB},
        )
        statuses = {
            "lint": V1Statuses.FAILED,
            "skipped": V1Statuses.SKIPPED,
            "after": V1Statuses.SUCCEEDED,
            "rollback": V1Statuses.UPSTREAM_FAILED,
            "deploy": V1Statuses.FAILED,
        }
        for op in dag.pipeline_runs.all():
            self._finish(op, statuses[op.name])
        statuses["deploy"] = V1Statuses.CREATED
        for enabled in (False, True):
            ops, runs, starts = self._restart_from(
                dag, "deploy", content={"cache": {"enable": enabled}}
            )
            assert runs == starts == {"deploy"}
            assert {name: op.status for name, op in ops.items()} == statuses
        limit = [V1FailureEarlyStopping(percent=20)]
        new = ops["deploy"].pipeline
        assert not SchedulingManager._check_failure_early_stopping(new, limit)
        dag.delete()
        new.refresh_from_db()
        assert not SchedulingManager._check_failure_early_stopping(new, limit)
        # A kept op that failed still counts.
        new.pipeline_runs.filter(name="rollback").update(status=V1Statuses.FAILED)
        assert SchedulingManager._check_failure_early_stopping(new, limit)

    def test_restart_from_an_op_reads_the_results_it_keeps(self):
        inner = {"kind": "dag", "operations": [{"name": "a", "run": JOB}]}
        dag = self._dag(
            {
                "name": "prep",
                "isApproved": False,
                "hooks": [{"hubRef": "notify", "trigger": "done", "connection": "c1"}],
                "outputs": [{"name": "m", "type": "int", "isOptional": True}],
                "run": JOB,
            },
            {"name": "inner", "run": inner},
            {
                "name": "sweep",
                "inputs": [{"name": "n", "type": "int"}],
                "matrix": {"kind": "mapping", "values": [{"n": 1}, {"n": 2}]},
                "run": JOB,
            },
            {
                "name": "train",
                "dependencies": ["inner"],
                "inputs": [
                    {"name": "m", "type": "int"},
                    {"name": "path", "type": "str"},
                    {"name": "sweep", "type": "str"},
                    {"name": "trials", "type": "uuid", "isList": True},
                ],
                "params": {
                    "m": {"ref": "ops.prep", "value": "outputs.m"},
                    "path": {"ref": "ops.prep", "value": "artifacts.base"},
                    "sweep": {"ref": "ops.sweep", "value": "globals.uuid"},
                },
                "joins": [
                    {
                        "query": "pipeline: {{ sweep }}",
                        "params": {"trials": {"value": "globals.uuid"}},
                    }
                ],
                "run": JOB,
            },
        )
        old = {op.name: op for op in dag.pipeline_runs.all()}
        Models.Run.objects.filter(pk=old["prep"].id).update(outputs={"m": 7})
        for name in ("inner", "sweep"):
            self._prepare(old[name])
            for child in old[name].pipeline_runs.all():
                self._finish(child)
        for op in old.values():
            self._finish(op)
        with patch("haupt.db.managers.statuses.auditor.record") as record:
            ops, runs, starts = self._restart_from(dag, "train")
        assert not any(
            c.kwargs.get("instance") == ops["prep"] for c in record.call_args_list
        )
        assert runs == starts == {"train"}
        assert ops["prep"].pending is None
        train = ops["train"]
        assert train.pipeline.controller_runs.count() == 4
        self._prepare(train)
        assert (train.inputs["m"], train.inputs["path"]) == (7, old["prep"].uuid.hex)
        trials = {trial.uuid.hex for trial in old["sweep"].pipeline_runs.all()}
        assert set(train.inputs["trials"]) == trials

    def test_restart_from_op_requires_the_kept_run_to_have_the_output(self):
        prep = {"name": "prep", "run": JOB}
        train = {"name": "train", "run": JOB}
        dag = self._dag(prep, train)
        for op in dag.pipeline_runs.all():
            self._finish(op)

        prep["outputs"] = [{"name": "m", "type": "int"}]
        train["inputs"] = [{"name": "m", "type": "int"}]
        train["params"] = {"m": {"ref": "ops.prep", "value": "outputs.m"}}
        ops, runs, _ = self._restart_from(
            dag,
            "train",
            content={"run": {"kind": "dag", "operations": [prep, train]}},
            recompile=True,
        )
        assert runs == {"train"}
        self._fail_to_prepare(ops["train"], "ops.prep")

    def test_restart_from_an_op_does_not_look_for_cached_results(self):
        cache = {"enable": True}
        job = {"kind": "job", "container": {"image": "busybox:2"}}
        inner = {"kind": "dag", "operations": [{"name": "a", "run": job}]}
        dag = self._dag(
            {"name": "train", "cache": cache, "run": JOB},
            {"name": "inner", "dependencies": ["train"], "cache": cache, "run": inner},
            {
                "name": "sweep",
                "dependencies": ["train"],
                "cache": cache,
                "inputs": [{"name": "n", "type": "int"}],
                "matrix": {"kind": "mapping", "values": [{"n": 1}, {"n": 2}]},
                "run": JOB,
            },
        )

        def run_all(pipeline):
            for op in pipeline.pipeline_runs.order_by("id"):
                SchedulingManager.runs_prepare(op.id, start=False)
                run_all(op)
                self._finish(op)

        run_all(dag)
        for from_op, hits in ((None, 4), ("train", 0)):
            new = operations.restart_run(run=dag, meta_info={"from_op": from_op})
            self._prepare(new)
            run_all(new)
            runs = new.controller_runs.all()
            assert runs.count() == 6
            assert runs.filter(cloning_kind=V1CloningKind.CACHE).count() == hits

    def test_restart_from_an_op_again_uses_the_runs_that_really_ran(self):
        dag = self._dag(
            {"name": "prep", "run": JOB},
            {"name": "train", "dependencies": ["prep"], "run": JOB},
        )
        for op in dag.pipeline_runs.all():
            self._finish(op)
        prep = dag.pipeline_runs.get(name="prep")
        second = self._restart_from(dag, "train")[0]["train"].pipeline
        third = self._restart_from(second, "train")[0]
        assert third["prep"].original_id == prep.id
        plain = operations.restart_run(run=second)
        assert self._start(plain) == [plain.pipeline_runs.get(name="prep").id]
        archive_run(dag)
        assert self._restart_from(second, "train")[1] == {"prep", "train"}

    def test_restart_discards_a_kept_result_if_its_original_was_resumed(self):
        dag = self._dag(
            {"name": "prep", "run": JOB},
            {"name": "train", "dependencies": ["prep"], "run": JOB},
            {"name": "deploy", "dependencies": ["train"], "run": JOB},
        )
        for op in dag.pipeline_runs.all():
            self._finish(op)
        prep = dag.pipeline_runs.get(name="prep")
        ops, _, _ = self._restart_from(dag, "train")
        self._finish(ops["train"])
        self._finish(ops["deploy"])
        second = ops["train"].pipeline
        assert self._restart_from(second, "deploy")[1] == {"deploy"}

        operations.resume_run(run=prep)
        assert self._restart_from(second, "deploy")[1] == set(ops)
        self._finish(prep)
        assert self._restart_from(second, "deploy")[1] == set(ops)

    def test_resume_a_pipeline_restarted_from_an_op(self):
        dag = self._dag(
            {
                "name": "prep",
                "outputs": [{"name": "m", "type": "int", "isOptional": True}],
                "run": JOB,
            },
            {
                "name": "train",
                "inputs": [{"name": "m", "type": "int"}],
                "params": {"m": {"ref": "ops.prep", "value": "outputs.m"}},
                "run": JOB,
            },
        )
        prep = dag.pipeline_runs.get(name="prep")
        Models.Run.objects.filter(pk=prep.id).update(outputs={"m": 7})
        for op in dag.pipeline_runs.all():
            self._finish(op)
        train = self._restart_from(dag, "train")[0]["train"]
        new = train.pipeline
        archive_run(dag)
        self._fail_to_prepare(train, "archived or deleted")
        self._finish(new, V1Statuses.FAILED)
        restore_run(dag)
        operations.resume_run(run=new)
        assert self._start(new) == [train.id]
        self._prepare(train)
        assert train.inputs == {"m": 7}

    def test_only_a_restart_from_an_op_ignores_the_cache(self):
        ops = [
            {
                "name": name,
                "cache": {"enable": True},
                "run": {"kind": "job", "container": {"image": name}},
            }
            for name in ("prep", "train")
        ]
        first = self._dag(*ops)
        for op in first.pipeline_runs.all():
            self._prepare(op)
            self._finish(op)

        # Anyone can send this metadata with a new DAG
        second = operations.init_and_save_run(
            project_id=self.project.id,
            user_id=self.user.id,
            op_spec={"run": {"kind": "dag", "operations": ops}},
            meta_info={"from_op": "train"},
        )
        self._prepare(second)
        for op in second.pipeline_runs.all():
            SchedulingManager.runs_prepare(op.id, start=False)
        hits = second.pipeline_runs.filter(cloning_kind=V1CloningKind.CACHE)
        assert hits.count() == 2

        train = self._restart_from(second, "train")[0]["train"]
        second.delete()
        self._prepare(train)
        assert train.cloning_kind is None

    def test_restart_from_an_op_after_an_original_was_deleted(self):
        dag = self._dag(
            {"name": "prep", "run": JOB},
            {"name": "other", "run": JOB},
            {
                "name": "train",
                "inputs": [{"name": "path", "type": "str"}],
                "params": {"path": {"ref": "ops.prep", "value": "artifacts.base"}},
                "run": JOB,
            },
            {
                "name": "deploy",
                "dependencies": ["prep"],
                "inputs": [{"name": "path", "type": "str"}],
                "params": {"path": {"ref": "ops.other", "value": "artifacts.base"}},
                "run": JOB,
            },
        )
        old = {op.name: op for op in dag.pipeline_runs.all()}
        for name, op in old.items():
            failed = name == "deploy"
            self._finish(op, V1Statuses.FAILED if failed else V1Statuses.SUCCEEDED)
        ops, runs, _ = self._restart_from(dag, "train")
        assert runs == {"train", "deploy"}

        delete_in_progress_run(old["prep"])
        event = MagicMock(instance_id=old["prep"].id, instance=old["prep"])
        APIHandler.handle_run_deleted(MagicMock(), event=event)
        self._fail_to_prepare(ops["train"], "archived or deleted")
        # It only waits for prep
        self._prepare(ops["deploy"])
        assert ops["deploy"].inputs == {"path": old["other"].uuid.hex}
        new = ops["train"].pipeline
        assert self._restart_from(new, "train")[1] == {"prep", "train", "deploy"}
