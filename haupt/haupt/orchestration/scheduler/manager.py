from datetime import datetime
from functools import reduce
import logging
from operator import __or__ as OR
from typing import Callable, Dict, List, Optional

from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils.timezone import now
from rest_framework.exceptions import ValidationError

from clipped.compact.pydantic import ValidationError as PydanticValidationError
from clipped.utils.lists import to_list
from clipped.utils.tz import get_datetime_from_now
from haupt.background.celeryp.tasks import SchedulerCeleryTasks
from haupt.common import workers
from haupt.common.exceptions import AccessNotAuthorized, AccessNotFound
from haupt.db.defs import Models
from haupt.db.managers import flows
from haupt.db.managers.artifacts import atomic_set_artifacts
from haupt.db.managers.cleaning import compact_owner_stats
from haupt.db.managers.live_state import (
    delete_in_progress_project,
    delete_in_progress_run,
)
from haupt.db.managers.runs import (
    ALLOWED_FAILURE,
    base_approve_run,
    get_failed_stopped_and_all_runs,
    get_stopping_pipelines_with_no_runs,
    is_pipeline_done,
)
from haupt.db.managers.stats import (
    collect_entity_run_stats,
    collect_project_unique_user_stats,
    collect_project_version_stats,
)
from haupt.db.managers.statuses import (
    bulk_new_run_status,
    new_run_skip_status,
    new_run_status,
    new_run_stop_status,
)
from haupt.db.queries.runs import (
    STATUS_UPDATE_COLUMNS_DEFER,
    STATUS_UPDATE_COLUMNS_ONLY,
)
from haupt.orchestration import operations
from haupt.orchestration.scheduler.resolver import SchedulingResolver
from polyaxon._compiler import resolver
from polyaxon._constants.metadata import (
    META_BRACKET_ITERATION,
    META_CONCURRENCY,
    META_DESTINATION_IMAGE,
    META_HAS_EARLY_STOPPING,
    META_HAS_HOOKS,
    META_IS_HOOK,
    META_ITERATION,
)
from polyaxon._flow.polyaxonfile import V1Polyaxonfile
from polyaxon._operations import get_bo_tuner, get_hyperband_tuner, get_tpe_tuner
from polyaxon._polyaxonfile.specs import read_polyaxonfile
from polyaxon.exceptions import (
    PolyaxonCompilerError,
    PolyaxonException,
    PolyaxonSchemaError,
)
from polyaxon.schemas import (
    LifeCycle,
    LiveState,
    ManagedBy,
    V1CloningKind,
    V1CompiledOperation,
    V1FailureEarlyStopping,
    V1MatrixKind,
    V1MetricEarlyStopping,
    V1Operation,
    V1Optimization,
    V1RunEdgeKind,
    V1RunKind,
    V1RunPending,
    V1StatusCondition,
    V1Statuses,
    V1TriggerPolicy,
    dags,
)
from traceml.artifacts import V1ArtifactKind, V1RunArtifact


_logger = logging.getLogger("polyaxon.scheduler")


class SchedulingManager:
    DEFAULT_PREFETCH = ["project"]
    RESOLVER = SchedulingResolver

    @classmethod
    def _resolve(
        cls,
        run: Models.Run,
        compiled_at: Optional[datetime] = None,
    ):
        try:
            compiled_operation = V1CompiledOperation.read(
                run.content
            )  # TODO: Use construct
            project = run.project
            return resolver.resolve(
                run=run,
                compiled_operation=compiled_operation,
                owner_name=project.owner.name,
                project_name=project.name,
                project_uuid=project.uuid.hex,
                run_uuid=run.uuid.hex,
                run_name=run.name,
                run_path=run.subpath,
                resolver_cls=cls.RESOLVER,
                params=None,
                compiled_at=compiled_at,
                created_at=run.created_at,
                cloning_kind=run.cloning_kind,
                original_uuid=run.original.uuid.hex if run.original_id else None,
                is_independent=not bool(run.pipeline_id),
            )
        except (
            AccessNotAuthorized,
            AccessNotFound,
        ) as e:
            raise PolyaxonCompilerError("Access Error: %s" % e) from e
        except (
            AccessNotAuthorized,
            AccessNotFound,
            PydanticValidationError,
            PolyaxonSchemaError,
            ValidationError,
        ) as e:
            raise PolyaxonCompilerError("Compilation Error: %s" % e) from e

    @classmethod
    def _resolve_hooks(cls, run: Models.Run) -> List[V1Operation]:
        try:
            compiled_operation = V1CompiledOperation.read(
                run.content
            )  # TODO: Use construct
            project = run.project
            return resolver.resolve_hooks(
                run=run,
                compiled_operation=compiled_operation,
                owner_name=project.owner.name,
                project_name=project.name,
                project_uuid=project.uuid.hex,
                run_uuid=run.uuid.hex,
                run_name=run.name,
                run_path=run.subpath,
                resolver_cls=cls.RESOLVER,
                params=None,
                compiled_at=None,
                created_at=run.created_at,
                cloning_kind=run.cloning_kind,
                original_uuid=run.original.uuid.hex if run.original_id else None,
            )
        except (
            AccessNotAuthorized,
            AccessNotFound,
        ) as e:
            raise PolyaxonCompilerError("Access Error: %s" % e) from e
        except (
            AccessNotAuthorized,
            AccessNotFound,
            PydanticValidationError,
            PolyaxonSchemaError,
            ValidationError,
        ) as e:
            raise PolyaxonCompilerError("Compilation Error: %s" % e) from e

    @staticmethod
    def _capture_exception(e: Exception):
        _logger.exception(e)

    @staticmethod
    def _capture_message(message: str):
        return

    @staticmethod
    def _set_iteration_meta_info(
        run: Models.Run, suggestions: List[Dict], iteration: int, bracket_iteration: int
    ) -> V1CompiledOperation:
        compiled_operation = V1CompiledOperation.read(
            run.content
        )  # TODO: Use construct

        condition = not suggestions or iteration is None
        if condition or (
            compiled_operation.has_hyperband_matrix and bracket_iteration is None
        ):
            _logger.info(
                "Run `%s` cannot iterate and create matrix runs, received wrong iteration lineage",
                run.id,
            )
            condition = V1StatusCondition.get_condition(
                type=V1Statuses.FAILED,
                status="True",
                reason="SchedulerIterateFailure",
                message="Run received wrong iteration lineage, "
                "an iteration number and a list of suggestions is required, "
                "received empty suggestions.",
            )
            new_run_status(run=run, condition=condition)
            return compiled_operation
        run.meta_info[META_ITERATION] = iteration
        if compiled_operation.has_hyperband_matrix:
            run.meta_info[META_BRACKET_ITERATION] = bracket_iteration
        run.save(update_fields=["meta_info"])
        return compiled_operation

    @classmethod
    def _execute_hooks(
        cls, run: Models.Run, hook_ops: List[V1Operation]
    ) -> List[Models.Run]:
        if not hook_ops:
            return []

        hub_refs_to_components = cls.RESOLVER._collect_hub_refs(
            ops=hook_ops, owner_name=run.project.owner.name, user_id=run.user_id
        )

        def get_edges():
            run_edges = []
            for hook_run in runs:
                run_edges.append(
                    Models.RunEdge(
                        upstream_id=run.id,
                        downstream_id=hook_run.id,
                        kind=V1RunEdgeKind.HOOK,
                    )
                )
            return run_edges

        runs = []
        project = run.project
        for hook in hook_ops:
            component_state = None
            if (
                not hook.has_component_reference
                and hook.has_hub_reference
                and hook.hub_ref in hub_refs_to_components
            ):
                hook.set_definition(
                    hub_refs_to_components[hook.hub_ref]["component_content"]
                )
                component_state = hub_refs_to_components[hook.hub_ref][
                    "component_state"
                ]
            hook_run = operations.init_run(
                project_id=run.project_id,
                user_id=run.user_id,
                owner_name=project.owner.name,
                project_name=project.name,
                project_uuid=project.uuid.hex,
                op_spec=hook,
                supported_owners={project.owner.name},
                component_state=component_state,
            ).instance
            hook_run.meta_info[META_IS_HOOK] = True
            runs.append(hook_run)

        # Create batch runs
        if runs:
            runs = Models.Run.objects.bulk_create(runs)

        # Create edges
        run_edges = get_edges()
        if run_edges:
            Models.RunEdge.objects.bulk_create(run_edges)

        return [run.id for run in runs]

    @staticmethod
    def _notify_build(run: Models.Run, downstream_ids: Optional[List[int]] = None):
        if run.runtime != V1RunKind.BUILDER:
            return
        runs = run.downstream_runs.exclude(status__in=LifeCycle.DONE_VALUES).filter(
            pending=V1RunPending.BUILD,
        )
        # The reconcile sweep only releases the runs it claimed
        if downstream_ids is not None:
            runs = runs.filter(id__in=downstream_ids)
        if run.status != V1Statuses.SUCCEEDED:
            condition = V1StatusCondition.get_condition(
                type=V1Statuses.UPSTREAM_FAILED,
                status="True",
                reason="SchedulerBuildNotify",
                message=f"Build process {run.uuid.hex} did not succeed, "
                f"last build status: {run.status}.",
            )
            bulk_new_run_status(runs, condition)
            return

        destination = (
            Models.ArtifactLineage.objects.filter(
                artifact__name="destination",
                artifact__kind=V1ArtifactKind.DOCKER_IMAGE,
                is_input=False,
                run_id=run.id,
            )
            .values_list("artifact__summary", flat=True)
            .last()
        )
        destination_image = None
        if destination:
            destination_image = destination.get("image")

        if not destination_image:
            condition = V1StatusCondition.get_condition(
                type=V1Statuses.UPSTREAM_FAILED,
                status="True",
                reason="SchedulerBuildNotify",
                message=f"Build process {run.uuid.hex} succeed "
                f"but did not generate an image destination.",
            )
            bulk_new_run_status(runs, condition)
            return

        built_runs = []
        for built_run in runs:
            meta_info = built_run.meta_info or {}
            meta_info[META_DESTINATION_IMAGE] = destination_image
            built_run.meta_info = meta_info
            built_runs.append(built_run)
        Models.Run.objects.bulk_update(built_runs, ["meta_info"])
        for built_run in built_runs:
            workers.send(
                SchedulerCeleryTasks.RUNS_BUILT,
                kwargs={"run_id": built_run.id},
                eager_kwargs={"run": built_run},
            )

    @staticmethod
    def _notify_cache(run: Models.Run, clone_ids: Optional[List[int]] = None):
        condition = V1StatusCondition.get_condition(
            type=run.status,
            status="True",
            reason="SchedulerCacheNotify",
            message="Original run is done.",
        )
        clone_runs = Models.Run.objects.filter(
            original_id=run.id,
            cloning_kind=V1CloningKind.CACHE,
            pending=V1RunPending.CACHE,
        )
        # The reconcile sweep only releases the clones it claimed
        if clone_ids is not None:
            clone_runs = clone_runs.filter(id__in=clone_ids)
        for clone_run in clone_runs.only("outputs", *STATUS_UPDATE_COLUMNS_ONLY):
            clone_run.outputs = run.outputs
            clone_run.pending = None
            new_run_status(
                run=clone_run,
                condition=condition,
                additional_fields=["outputs", "pending"],
            )

    @staticmethod
    def _notify_hooks(run: Models.Run):
        if run.meta_info.get(META_HAS_HOOKS):
            workers.send(
                SchedulerCeleryTasks.RUNS_HOOKS,
                kwargs={"run_id": run.id},
                eager_kwargs={"run": run},
            )

    @staticmethod
    def _check_failure_early_stopping(
        run: Models.Run, early_stopping: List[V1FailureEarlyStopping]
    ) -> bool:
        # We only need one with the lowest percent
        early_stopping = to_list(early_stopping, check_none=True)
        if not early_stopping:
            return False
        percent = min([es.percent for es in early_stopping if es.percent])
        failures = run.controller_runs.filter(
            status__in={V1Statuses.FAILED, V1Statuses.UPSTREAM_FAILED}
        )
        if run.is_dag:
            failures = failures.exclude(ALLOWED_FAILURE)
            # An unused failure handler kept on restart is already upstream_failed.
            if run.cloning_kind == V1CloningKind.RESTART:
                failures = failures.exclude(
                    cloning_kind=V1CloningKind.CACHE, status=V1Statuses.UPSTREAM_FAILED
                )
        resumed = run.get_last_condition(V1Statuses.RESUMING)
        if resumed:
            # A nested pipeline keeps its old failures until its turn comes
            failures = failures.filter(updated_at__gt=resumed["last_update_time"])
        failed_count = failures.count()
        if failed_count == 0:
            return False
        return failed_count / run.controller_runs.count() >= (percent / 100)

    @staticmethod
    def _check_absolute_metric_early_stopping(
        run: Models.Run, early_stopping: List[V1MetricEarlyStopping]
    ) -> bool:
        early_stopping = to_list(early_stopping, check_none=True)
        if not early_stopping:
            return False
        filters = []
        for early_stopping_metric in early_stopping:
            comparison = (
                "gte"
                if V1Optimization.maximize(early_stopping_metric.optimization)
                else "lte"
            )
            metric_filter = "outputs__{}__{}".format(
                early_stopping_metric.metric, comparison
            )
            filters.append({metric_filter: early_stopping_metric.value})
        if filters:
            return run.controller_runs.filter(
                reduce(OR, [Q(**f) for f in filters])
            ).exists()
        return False

    @staticmethod
    def _check_metric_early_stopping(
        run: Models.Run, early_stopping: List[V1MetricEarlyStopping]
    ) -> bool:
        early_stopping = to_list(early_stopping, check_none=True)
        if not early_stopping:
            return False
        return False

    @classmethod
    def _should_early_stop(cls, run: Models.Run) -> bool:
        if not run.meta_info.get(META_HAS_EARLY_STOPPING):
            return False

        if hasattr(run, "_compiled_operation"):
            compiled_operation = run._compiled_operation
        else:
            compiled_operation = V1CompiledOperation.read(
                run.content
            )  # TODO: Use construct
            # Cache the compiled_operation to avoid recalculation
            run._compiled_operation = compiled_operation

        if compiled_operation.matrix:
            early_stopping = compiled_operation.matrix.early_stopping
        elif compiled_operation.is_dag_run:
            early_stopping = compiled_operation.run.early_stopping

        early_stopping = to_list(early_stopping, check_none=True)
        metric_early_stopping = []
        absolute_metric_early_stopping = []
        failure_early_stopping = []
        for es in early_stopping:
            if es.kind == V1FailureEarlyStopping._IDENTIFIER:
                failure_early_stopping.append(es)
            elif es.kind == V1MetricEarlyStopping._IDENTIFIER:
                if es.policy:
                    metric_early_stopping.append(es)
                else:
                    absolute_metric_early_stopping.append(es)

        if cls._check_failure_early_stopping(
            run, early_stopping=failure_early_stopping
        ):
            return True
        if cls._check_absolute_metric_early_stopping(
            run, early_stopping=absolute_metric_early_stopping
        ):
            return True
        if cls._check_metric_early_stopping(run, early_stopping=metric_early_stopping):
            return True

        return False

    @staticmethod
    def _get_upstream_runs(
        run: Models.Run, pipeline_run_id: Optional[int] = None
    ) -> QuerySet:
        # A caller may still be waiting for this run when its inputs are ready.
        # Links added by hand only show a relation.
        upstream_ids = run.upstream_edges.exclude(
            kind__in=[V1RunEdgeKind.CALL, V1RunEdgeKind.MANUAL]
        ).values("upstream_id")
        live = Models.Run.objects.filter(id__in=upstream_ids)
        # Archived and deleted runs only count when no live one is left
        upstream = Models.Run.all.filter(
            Q(live_state=LiveState.LIVE) | ~Exists(live), id__in=upstream_ids
        )
        if pipeline_run_id:
            upstream = upstream.filter(pipeline_id=pipeline_run_id)
        return upstream

    @classmethod
    def _is_upstream_all_done(
        cls, run: Models.Run, pipeline_run_id: Optional[int] = None
    ) -> bool:
        return (
            not cls._get_upstream_runs(run=run, pipeline_run_id=pipeline_run_id)
            .exclude(status__in=LifeCycle.DONE_VALUES)
            .exists()
        )

    @classmethod
    def _is_upstream_one_done(
        cls, run: Models.Run, pipeline_run_id: Optional[int] = None
    ) -> bool:
        return (
            cls._get_upstream_runs(run=run, pipeline_run_id=pipeline_run_id)
            .filter(status__in=LifeCycle.DONE_VALUES)
            .exists()
        )

    @classmethod
    def _is_upstream_all_failed(
        cls, run: Models.Run, pipeline_run_id: Optional[int] = None
    ) -> bool:
        return (
            not cls._get_upstream_runs(run=run, pipeline_run_id=pipeline_run_id)
            .exclude(status=V1Statuses.FAILED)
            .exists()
        )

    @classmethod
    def _is_upstream_one_failed(
        cls, run: Models.Run, pipeline_run_id: Optional[int] = None
    ) -> bool:
        return (
            cls._get_upstream_runs(run=run, pipeline_run_id=pipeline_run_id)
            .filter(status=V1Statuses.FAILED)
            .exists()
        )

    @classmethod
    def _is_upstream_all_succeeded(
        cls, run: Models.Run, pipeline_run_id: Optional[int] = None
    ) -> bool:
        return (
            not cls._get_upstream_runs(run=run, pipeline_run_id=pipeline_run_id)
            .exclude(Q(status=V1Statuses.SUCCEEDED) | ALLOWED_FAILURE)
            .exists()
        )

    @classmethod
    def _is_upstream_one_succeeded(
        cls, run: Models.Run, pipeline_run_id: Optional[int] = None
    ) -> bool:
        return (
            cls._get_upstream_runs(run=run, pipeline_run_id=pipeline_run_id)
            .filter(status=V1Statuses.SUCCEEDED)
            .exists()
        )

    @classmethod
    def _check_upstream_trigger(
        cls, run: Models.Run, op_spec: V1Polyaxonfile
    ) -> [bool, bool]:
        """
        Checks the upstream and the trigger rule.

        Returns a tuple containing information about if the run:
         * should start
         * can start
        """
        one_done = cls._is_upstream_one_done(run=run)
        if not one_done:
            return False, False
        if op_spec.trigger == V1TriggerPolicy.ONE_DONE:
            return one_done, one_done

        # Check for unfinished upstreams first so a late match cannot be missed.
        all_done = cls._is_upstream_all_done(run=run)
        if op_spec.trigger == V1TriggerPolicy.ONE_SUCCEEDED:
            matched = cls._is_upstream_one_succeeded(run=run) or (
                # An allowed failure only counts once no upstream can still succeed
                all_done
                and cls._get_upstream_runs(run=run).filter(ALLOWED_FAILURE).exists()
            )
            return matched or all_done, matched
        if op_spec.trigger == V1TriggerPolicy.ONE_FAILED:
            matched = cls._is_upstream_one_failed(run=run)
            return matched or all_done, matched

        if not all_done:
            return False, False
        if op_spec.trigger == V1TriggerPolicy.ALL_DONE:
            return all_done, all_done
        # If not trigger policy is set we assume ALL_SUCCEEDED
        if op_spec.trigger is None or op_spec.trigger == V1TriggerPolicy.ALL_SUCCEEDED:
            return all_done, cls._is_upstream_all_succeeded(run=run)
        if op_spec.trigger == V1TriggerPolicy.ALL_FAILED:
            return all_done, cls._is_upstream_all_failed(run=run)

        return False, False

    @staticmethod
    def _trigger_event_downstream(run_ids: List[int]):
        for run_id in run_ids:
            workers.send(SchedulerCeleryTasks.RUNS_PREPARE, kwargs={"run_id": run_id})

    @classmethod
    def _trigger_downstream(cls, runs: QuerySet, is_skipped: bool = False):
        for down_run in runs:
            op_spec = read_polyaxonfile(down_run.raw_content)
            if is_skipped and op_spec.skip_on_upstream_skip:
                condition = V1StatusCondition.get_condition(
                    type=V1Statuses.SKIPPED,
                    status="True",
                    reason="SchedulerNotifyDone",
                    message="Run is skipped because one of the upstream dependencies is skipped.",
                )
                new_run_status(run=down_run, condition=condition)
                continue

            should_start, can_start = cls._check_upstream_trigger(
                run=down_run, op_spec=op_spec
            )
            if should_start:
                if can_start:
                    workers.send(
                        SchedulerCeleryTasks.RUNS_PREPARE,
                        kwargs={"run_id": down_run.id},
                        eager_kwargs={"run": down_run},
                    )
                else:
                    condition = V1StatusCondition.get_condition(
                        type=V1Statuses.UPSTREAM_FAILED,
                        status="True",
                        reason="SchedulerNotifyDone",
                        message="Run could not be started, upstream error.",
                    )
                    new_run_status(run=down_run, condition=condition)

    @staticmethod
    def _should_iterate(run: Models.Run) -> bool:
        if not (
            run.is_matrix
            and (LifeCycle.is_compiled(run.status) or run.status == V1Statuses.RUNNING)
            and run.runtime in V1MatrixKind.iteration_values()
        ):
            return False

        iteration = run.meta_info.get(META_ITERATION)
        if iteration is None:
            return True

        if hasattr(run, "_compiled_operation"):
            compiled_operation = run._compiled_operation
        else:
            compiled_operation = V1CompiledOperation.read(
                run.content
            )  # TODO: Use construct
            # Cache the compiled_operation to avoid recalculation
            run._compiled_operation = compiled_operation
        if compiled_operation.has_hyperband_matrix:
            bracket_iteration = run.meta_info.get(META_BRACKET_ITERATION, 0)
            compiled_operation.matrix.set_tuning_params()
            return compiled_operation.matrix.should_reschedule(
                iteration, bracket_iteration=bracket_iteration
            )
        return compiled_operation.matrix.should_reschedule(iteration)

    @staticmethod
    def _get_max_budget(run: Models.Run) -> int:
        meta_info = run.meta_info or {}
        return meta_info.get(META_CONCURRENCY) or -1

    @classmethod
    def _start_pipeline(cls, run: Models.Run):
        # After a resume, the upstreams that are already done won't trigger anything
        edges = Models.RunEdge.objects.filter(
            kind=V1RunEdgeKind.DAG, downstream_id=OuterRef("id")
        )
        for op in run.pipeline_runs.filter(
            Exists(edges.filter(upstream__status__in=LifeCycle.DONE_VALUES)),
            status=V1Statuses.CREATED,
            pending=None,
        ).annotate(
            is_skipped=Exists(edges.filter(upstream__status=V1Statuses.SKIPPED))
        ):
            cls._trigger_downstream([op], is_skipped=op.is_skipped)
        dag = flows.get_run_dag(run)
        max_budget = 100
        independent_ops = dags.get_independent_ops(dag)
        run_max_budget = cls._get_max_budget(run)
        if len(independent_ops) > 1 and run_max_budget > 0:
            max_budget = run_max_budget
        independent_ops = (
            run.pipeline_runs.filter(
                id__in=independent_ops,
                status=V1Statuses.CREATED,
                pending=None,
            )
            .order_by("created_at")
            .values_list("id", flat=True)
        )
        countdown = 0
        _max_budget = max_budget
        for i_run in independent_ops:
            options = {}
            if countdown > 0:
                options = {"countdown": countdown}
            if _max_budget < 1:
                countdown += 1
                _max_budget = max_budget
            workers.send(
                SchedulerCeleryTasks.RUNS_PREPARE, kwargs={"run_id": i_run}, **options
            )
            _max_budget -= 1

        condition = V1StatusCondition.get_condition(
            type=V1Statuses.RUNNING,
            status="True",
            reason="SchedulerPipeline",
            message="Operation is running",
        )
        new_run_status(run=run, condition=condition)
        if is_pipeline_done(run):
            # The failed runs were already fixed one by one
            cls.runs_check_pipeline(run.id, run=run)
        return run

    @classmethod
    @transaction.atomic
    def _start_run_for_schedule(cls, pipeline_id: int):
        # A start, a completion, a heartbeat or a replay can race each other.
        pipeline = (
            Models.Run.objects.select_for_update(of=("self",))
            .select_related(*cls.DEFAULT_PREFETCH)
            .filter(id=pipeline_id, status=V1Statuses.RUNNING)
            .first()
        )
        if not pipeline:
            return

        # Only live runs hold the schedule back.
        # Archived ones still count toward maxRuns.
        last = (
            Models.Run.objects.filter(pipeline_id=pipeline.id)
            .order_by("created_at", "id")
            .only("status", "pending")
            .last()
        )
        unfinished = last is not None and not LifeCycle.is_done(last.status)
        if unfinished and (last.pending or LifeCycle.is_compilable(last.status)):
            return

        compiled_operation = V1CompiledOperation.read(pipeline.content)
        if unfinished and compiled_operation.schedule.depends_on_past:
            return
        cls.RESOLVER._create_operation_schedule(
            run=pipeline, compiled_operation=compiled_operation
        )

    @classmethod
    def _create_tuner_operation(cls, run):
        run_uuid = run.uuid.hex
        compiled_operation = V1CompiledOperation.read(
            run.content
        )  # TODO: Use construct
        iteration = run.meta_info.get(META_ITERATION)
        params = dict(
            matrix=compiled_operation.matrix,
            iteration=iteration,
        )
        op = None
        if run.runtime == V1MatrixKind.BAYES:
            op = get_bo_tuner(
                tuner=compiled_operation.matrix.tuner,
                join=cls.RESOLVER._get_pipeline_join(
                    pipeline=run_uuid, metric=compiled_operation.matrix.metric
                ),
                **params,
            )
        elif run.runtime == V1MatrixKind.HYPERBAND:
            try:
                bracket_iteration = run.meta_info.get(META_BRACKET_ITERATION)
                additional_filters = ""
                if iteration is not None:
                    additional_filters += "meta_values.iteration:{}".format(iteration)
                if bracket_iteration:
                    additional_filters += ", meta_values.bracket_iteration:{}".format(
                        bracket_iteration
                    )
                op = get_hyperband_tuner(
                    tuner=compiled_operation.matrix.tuner,
                    join=cls.RESOLVER._get_pipeline_join(
                        pipeline=run_uuid,
                        metric=compiled_operation.matrix.metric,
                        additional_filters=additional_filters,
                    ),
                    bracket_iteration=bracket_iteration,
                    **params,
                )
            except ValueError:
                pass
        elif run.runtime == V1MatrixKind.TPE:
            op = get_tpe_tuner(
                tuner=compiled_operation.matrix.tuner,
                join=cls.RESOLVER._get_pipeline_join(
                    pipeline=run_uuid, metric=compiled_operation.matrix.metric
                ),
                **params,
            )
        elif run.runtime == V1MatrixKind.ITERATIVE:
            # TODO
            return

        if op:
            try:
                tuner = operations.init_run(
                    project_id=run.project_id,
                    user_id=run.user_id,
                    owner_name=run.project.owner.name,
                    project_name=run.project.name,
                    project_uuid=run.project.uuid.hex,
                    pipeline_id=run.id,
                    op_spec=op,
                    controller_id=run.controller_id or run.id,
                    supported_owners={run.project.owner.name},
                ).instance
                tuner.save()
                return tuner
            except (PolyaxonException, ValueError, ValidationError) as e:
                condition = V1StatusCondition.get_condition(
                    type=V1Statuses.FAILED,
                    status="True",
                    reason="SchedulerTunerError",
                    message=f"Could not create a tuner, an exception was raised:\n{e}",
                )
                new_run_status(run=run, condition=condition)
                return
        cls._capture_message(
            "Iteration algorithm could not create a tuning operation: {}".format(run.id)
        )
        condition = V1StatusCondition.get_condition(
            type=V1Statuses.FAILED,
            status="True",
            reason="SchedulerTunerError",
            message="Iteration algorithm could not create a tuning operation.",
        )
        new_run_status(run=run, condition=condition)

    @staticmethod
    def get_run(
        run_id: int,
        run: Optional[Models.Run] = None,
        use_all: bool = False,
        only: Optional[List[str]] = None,
        defer: Optional[List[str]] = None,
        prefetch: Optional[List[str]] = None,
    ) -> Optional[Models.Run]:
        if run:
            return run
        query = Models.Run.all if use_all else Models.Run.objects
        if only:
            query = query.only(*only)
        if defer:
            query = query.defer(*defer)
        if prefetch:
            query = query.select_related(*prefetch)

        try:
            return query.get(id=run_id)
        except Models.Run.DoesNotExist:
            _logger.info(
                "Something went wrong, the run `%s` does not exist anymore.", run_id
            )

    @classmethod
    def runs_prepare(
        cls,
        run_id: int,
        run: Optional[Models.Run] = None,
        start: bool = True,
        extra_message: Optional[str] = None,
    ):
        run = cls.get_run(
            run_id=run_id,
            run=run,
            prefetch=cls.DEFAULT_PREFETCH + ["pipeline__controller"],
        )
        if not run:
            return

        if not LifeCycle.is_compilable(run.status):
            _logger.info(
                "Run `%s` cannot transition from `%s` to `%s`.",
                run_id,
                run.status,
                V1Statuses.COMPILED,
            )
            return

        # Already resolved, waiting for its image, `runs_built` clears pending
        if run.pending == V1RunPending.BUILD:
            return

        try:
            compiled_at = now()
            _, compiled_operation = cls._resolve(run=run, compiled_at=compiled_at)
        except PolyaxonCompilerError as e:
            condition = V1StatusCondition.get_condition(
                type=V1Statuses.FAILED,
                status="True",
                reason="SchedulerPrepare",
                message=f"Failed to compile.\n{e}",
            )
            new_run_status(run=run, condition=condition)
            return None
        except Exception as e:
            cls._capture_exception(e)
            condition = V1StatusCondition.get_condition(
                type=V1Statuses.FAILED,
                status="True",
                reason="SchedulerPrepare",
                message="Compiler received an unexpected error.",
            )
            new_run_status(run=run, condition=condition)
            return None

        if run.cloning_kind == V1CloningKind.CACHE or run.pending == V1RunPending.BUILD:
            return run

        message = "Run is compiled"
        if extra_message:
            message = f"{message} ({extra_message})."
        condition = V1StatusCondition.get_condition(
            type=V1Statuses.COMPILED,
            status="True",
            reason="SchedulerPrepare",
            message=message,
            last_update_time=compiled_at,
        )
        new_run_status(run=run, condition=condition)

        if cls._should_iterate(run):
            workers.send(
                SchedulerCeleryTasks.RUNS_TUNE,
                kwargs={"run_id": run_id},
                eager_kwargs={"run": run},
            )
            return run
        if start and run.pending is None:
            workers.send(
                SchedulerCeleryTasks.RUNS_START,
                kwargs={"run_id": run_id},
                eager_kwargs={"run": run},
            )
        return run

    @classmethod
    def runs_start_immediately(cls, run_id: int, run: Optional[Models.Run] = None):
        run = cls.get_run(run_id=run_id, run=run)
        if not run:
            return

        if run.managed_by != ManagedBy.AGENT:
            return

        if LifeCycle.is_done(run.status):
            _logger.info(
                "Run `%s` cannot be started from `%s`.",
                run_id,
                run.status,
            )
            return

        if run.has_pipeline and not run.has_workload:
            return cls._start_pipeline(run)

        condition = V1StatusCondition.get_condition(
            type=V1Statuses.QUEUED,
            status="True",
            reason="SchedulerStart",
            message="Run is queued",
        )
        new_run_status(run=run, condition=condition)
        return run

    @classmethod
    def runs_start(cls, run_id: int, run: Optional[Models.Run] = None):
        run = cls.get_run(run_id=run_id, run=run, prefetch=["pipeline"])
        if not run:
            return

        if not run.is_managed:
            return

        if LifeCycle.is_done(run.status):
            _logger.info(
                "Run `%s` cannot be started from `%s`.",
                run_id,
                run.status,
            )
            return

        if not LifeCycle.is_compiled(run.status):
            _logger.info(
                "Run `%s` cannot transition from `%s` to `%s`.",
                run_id,
                run.status,
                V1Statuses.QUEUED,
            )
            return None

        if run.is_schedule:
            condition = V1StatusCondition.get_condition(
                type=V1Statuses.RUNNING,
                status="True",
                reason="SchedulerStart",
                message="Schedule is running",
            )
            new_run_status(run=run, condition=condition)
            try:
                cls._start_run_for_schedule(run.id)
            except (PolyaxonException, ValueError, ValidationError) as e:
                condition = V1StatusCondition.get_condition(
                    type=V1Statuses.FAILED,
                    status="True",
                    reason="SchedulerStart",
                    message=f"Failed to create the next run.\n{e}",
                )
                new_run_status(run=run, condition=condition)
            except Exception as e:
                cls._capture_exception(e)  # The heartbeat tries again
            return None

        # After the compiled check, so a replay does not create another schedule run
        if run.schedule_at:
            cls._start_run_for_schedule(run.pipeline_id)

        # Queue the independent or schedule runs immediately
        start_immediately = bool(not run.pipeline_id or run.schedule_at)
        if not start_immediately and run.pipeline_id:
            start_immediately = (
                LifeCycle.is_done(run.pipeline.status)
                and not run.pipeline.is_executable_dag
            )

        if start_immediately:
            cls.runs_start_immediately(run_id=run_id, run=run)
        return run

    @classmethod
    def runs_set_artifacts(
        cls, run_id: int, run: Optional[Models.Run] = None, artifacts: List[Dict] = None
    ):
        if not artifacts:
            return

        run = cls.get_run(run_id=run_id, run=run)
        if not run:
            return

        artifacts = [V1RunArtifact.from_dict(a) for a in artifacts]
        atomic_set_artifacts(run=run, artifacts=artifacts)

    @staticmethod
    def _stop_pipeline_runs(dependent_runs: QuerySet, reason: str):
        # Set the active ops to stopping; their agent or the CLI stops them
        managed_active = Q(
            managed_by__in=[ManagedBy.CLI, ManagedBy.AGENT],
            status__in=LifeCycle.ON_K8S_VALUES,
        )
        active_pipeline_runs = dependent_runs.filter(managed_active)
        if active_pipeline_runs:
            condition = V1StatusCondition.get_condition(
                type=V1Statuses.STOPPING,
                status="True",
                reason=reason,
                message="Pipeline controller requested to stop the run.",
            )
            bulk_new_run_status(active_pipeline_runs, condition)
        # Set the other ops that aren't done to stopped: nothing else stops an
        # unmanaged one, as in runs_stop
        pipeline_runs = dependent_runs.exclude(managed_active).exclude(
            status__in=LifeCycle.DONE_VALUES
            | {
                V1Statuses.STOPPING,
            }
        )
        if pipeline_runs:
            condition = V1StatusCondition.get_condition(
                type=V1Statuses.STOPPED,
                status="True",
                reason=reason,
                message="Pipeline controller requested to stop the run.",
            )
            bulk_new_run_status(pipeline_runs, condition)
        # Then any dependent pipeline left with no active run: its queued or
        # compiled runs were just stopped
        pipeline_pipeline_runs = get_stopping_pipelines_with_no_runs(dependent_runs)
        if pipeline_pipeline_runs:
            condition = V1StatusCondition.get_condition(
                type=V1Statuses.STOPPED,
                status="True",
                reason=reason,
                message="Pipeline controller requested to stop the run.",
            )
            bulk_new_run_status(pipeline_pipeline_runs, condition)

    @classmethod
    def runs_stop(
        cls,
        run_id: int,
        run: Optional[Models.Run] = None,
        reason: str = "PipelineStopping",
        message: Optional[str] = None,
    ):
        # An eager event can carry the job as it was before its first call.
        if run and run.pipeline_id is None and run.has_workload:
            run.refresh_from_db(fields=["kind", "runtime", "status"])
        run = cls.get_run(run_id=run_id, run=run)
        if not run:
            return

        if run.is_managed:
            if run.is_executable_dag:
                # The agent will confirm when the owner's pod stops; its map
                # trials are under its matrices
                if LifeCycle.is_stopping(run.status):
                    cls._stop_pipeline_runs(run.controller_runs.all(), reason=reason)
                return
            if run.has_pipeline:
                dependent_runs = Models.Run.objects.filter(
                    Q(pipeline_id=run.id) | Q(controller_id=run.id)
                )
                if not dependent_runs.exclude(
                    status__in=LifeCycle.DONE_VALUES
                ).exists():
                    new_run_stop_status(run=run, message=None)
                    return
                cls._stop_pipeline_runs(dependent_runs, reason=reason)
                # If none of the ops is in the stopping mode we mark the operation as stopped
                if not dependent_runs.exclude(
                    status__in=LifeCycle.DONE_VALUES
                ).exists():
                    new_run_stop_status(run=run, message=None)
                    return
            return
        new_run_stop_status(run=run, message=message)

    @classmethod
    def runs_skip(
        cls,
        run_id: int,
        run: Optional[Models.Run] = None,
        reason: str = "PipelineSKipped",
        message: Optional[str] = None,
    ):
        run = cls.get_run(run_id=run_id, run=run)
        if not run:
            return

        if run.is_managed:
            if run.has_pipeline and not run.has_workload:
                dependent_runs = Models.Run.objects.filter(
                    Q(pipeline_id=run.id) | Q(controller_id=run.id)
                )
                if not dependent_runs.exclude(
                    status__in=LifeCycle.DONE_VALUES
                ).exists():
                    new_run_skip_status(run=run, message=None)
                    return
                # Set the active ops to stopping
                active_pipeline_runs = dependent_runs.filter(
                    status__in=LifeCycle.ON_K8S_VALUES
                )
                if active_pipeline_runs:
                    condition = V1StatusCondition.get_condition(
                        type=V1Statuses.STOPPING,
                        status="True",
                        reason=reason,
                        message="Pipeline controller requested to stop the run.",
                    )
                    bulk_new_run_status(active_pipeline_runs, condition)
                # Set any dependent pipeline with no pipeline
                pipeline_pipeline_runs = get_stopping_pipelines_with_no_runs(
                    dependent_runs
                )
                if pipeline_pipeline_runs:
                    condition = V1StatusCondition.get_condition(
                        type=V1Statuses.SKIPPED,
                        status="True",
                        reason=reason,
                        message="Pipeline controller requested to skip the run.",
                    )
                    bulk_new_run_status(pipeline_pipeline_runs, condition)
                # Set the non active / non done ops to stopped
                pipeline_runs = dependent_runs.exclude(
                    status__in=LifeCycle.ON_K8S_VALUES
                    | LifeCycle.DONE_VALUES
                    | {
                        V1Statuses.STOPPING,
                    }
                )
                if pipeline_runs:
                    condition = V1StatusCondition.get_condition(
                        type=V1Statuses.SKIPPED,
                        status="True",
                        reason=reason,
                        message="Pipeline controller requested to skip the run.",
                    )
                    bulk_new_run_status(pipeline_runs, condition)
                # If none of the ops is in the stopping mode we mark the operation as stopped
                if not dependent_runs.exclude(
                    status__in=LifeCycle.DONE_VALUES
                ).exists():
                    new_run_skip_status(run=run, message=None)
                    return
            return
        new_run_skip_status(run=run, message=message)

    @classmethod
    def runs_hooks(cls, run_id: int, run: Optional[Models.Run] = None):
        run = cls.get_run(run_id=run_id, run=run, prefetch=cls.DEFAULT_PREFETCH)
        if not run:
            return

        if not LifeCycle.is_done(run.status):
            _logger.info(
                "Run `%s` has a current status `%s`. "
                "Scheduler cannot execute hooks before the run is done.",
                run_id,
                run.status,
            )
            return None

        try:
            hook_ops = cls._resolve_hooks(run=run)
        except PolyaxonCompilerError as e:
            condition = V1StatusCondition.get_condition(
                type=V1Statuses.FAILED,
                status="True",
                reason="SchedulerHooksResolve",
                message=f"Hooks resolution failed.\n{e}",
            )
            new_run_status(run=run, condition=condition)
            return None
        except Exception as e:
            cls._capture_exception(e)
            condition = V1StatusCondition.get_condition(
                type=V1Statuses.FAILED,
                status="True",
                reason="SchedulerHooksResolve",
                message="Compiler received an unexpected error.",
            )
            new_run_status(run=run, condition=condition)
            return None

        try:
            hook_runs = cls._execute_hooks(run, hook_ops)
        except PolyaxonCompilerError as e:
            condition = V1StatusCondition.get_condition(
                type=V1Statuses.FAILED,
                status="True",
                reason="SchedulerHooksExecute",
                message=f"Hooks execution failed.\n{e}",
            )
            new_run_status(run=run, condition=condition)
            return None
        except Exception as e:
            cls._capture_exception(e)
            condition = V1StatusCondition.get_condition(
                type=V1Statuses.FAILED,
                status="True",
                reason="SchedulerHooksExecute",
                message="Compiler received an unexpected error.",
            )
            new_run_status(run=run, condition=condition)
            return None

        for hook_run_id in hook_runs:
            workers.send(
                SchedulerCeleryTasks.RUNS_PREPARE,
                kwargs={"run_id": hook_run_id},
            )

    @classmethod
    def runs_built(cls, run_id: int, run: Optional[Models.Run] = None):
        run = cls.get_run(run_id=run_id, run=run, prefetch=cls.DEFAULT_PREFETCH)
        if not run:
            return

        # A duplicate must not clear the approval requested by the first delivery
        if run.status != V1Statuses.CREATED or run.pending != V1RunPending.BUILD:
            return

        base_approve_run(run)

        if run.pending is not None:
            return

        cls.runs_prepare(
            run_id=run_id,
            run=run,
            extra_message="Image was built successfully",
            start=True,
        )

    @classmethod
    def runs_iterate(cls, run_id: int, run: Optional[Models.Run] = None):
        run = cls.get_run(run_id=run_id, run=run, prefetch=["pipeline"])
        if not run:
            return

        if not run.pipeline_id:
            return

        outputs = run.outputs or {}
        inputs = run.inputs or {}
        suggestions = outputs.get("suggestions", [])
        iteration = inputs.get(META_ITERATION)
        pipeline = run.pipeline

        if not run.outputs or not suggestions or iteration is None:
            condition = V1StatusCondition.get_condition(
                type=V1Statuses.FAILED,
                status="True",
                reason="EmptyIteration",
                message="Run does not have a more iterations and suggestions, early stopped.",
            )
            new_run_status(run=pipeline, condition=condition)
            return

        compiled_operation = cls._set_iteration_meta_info(
            run=pipeline,
            suggestions=suggestions,
            iteration=iteration,
            bracket_iteration=inputs.get(META_BRACKET_ITERATION),
        )
        if compiled_operation:
            runs = cls.RESOLVER._create_iteration_matrix(
                run=pipeline,
                suggestions=suggestions,
                iteration=iteration,
                compiled_operation=compiled_operation,
            )
            if runs:
                # Create edges
                run_edges = [
                    Models.RunEdge(
                        upstream_id=run.id,
                        downstream_id=r,
                        kind=V1RunEdgeKind.JOIN,
                    )
                    for r in runs
                ]
                if run_edges:
                    Models.RunEdge.objects.bulk_create(run_edges)
        return run

    @classmethod
    def runs_tune(cls, run_id: int, run: Optional[Models.Run] = None):
        run = cls.get_run(run_id=run_id, run=run)
        if not run:
            return

        if LifeCycle.is_compiled(run.status):
            condition = V1StatusCondition.get_condition(
                type=V1Statuses.RUNNING,
                status="True",
                reason="SchedulerIterate",
                message="Starting the optimization process.",
            )
            new_run_status(run=run, condition=condition)

        tuner = cls._create_tuner_operation(run)
        if tuner:
            workers.send(
                SchedulerCeleryTasks.RUNS_PREPARE,
                kwargs={"run_id": tuner.id},
                eager_kwargs={"run": tuner},
            )

    @classmethod
    def runs_notify_status(cls, run_id: int, run: Optional[Models.Run] = None):
        run = cls.get_run(
            run_id=run_id,
            run=run,
            only=[
                "id",
                "schedule_at",
                "pipeline_id",
                "controller_id",
                "status",
                "outputs",
                "meta_info",
            ],
        )
        if not run:
            return

        if run.pipeline_id is None:
            return

        # Queue the downstream runs waiting on this status
        downstream_edges = run.downstream_edges.filter(
            downstream__status=V1Statuses.CREATED,
            downstream__pending=None,
        ).values_list("downstream_id", "statuses")
        # SQLite stores `statuses` as JSON, which has no `contains` lookup
        downstream_ids = [
            downstream_id
            for downstream_id, statuses in downstream_edges
            if statuses and run.status in statuses
        ]
        cls._trigger_event_downstream(downstream_ids)

    @classmethod
    def runs_notify_done(cls, run_id: int, run: Optional[Models.Run] = None):
        if run and run.pipeline_id is None and run.has_workload:
            run.refresh_from_db(fields=["kind", "runtime", "status"])
        run = cls.get_run(
            run_id=run_id,
            run=run,
            only=[
                "id",
                "kind",
                "runtime",
                "schedule_at",
                "pipeline_id",
                "controller_id",
                "status",
                "outputs",
                "meta_info",
            ],
        )
        if not run:
            return

        if run.is_executable_dag:
            # Bulk stop can send RUN_DONE while the pod is stopping. A late
            # completion can also arrive after the owner has resumed.
            if not LifeCycle.is_done(run.status):
                return
            cls._stop_pipeline_runs(
                run.controller_runs.all(), reason="PipelineOwnerDone"
            )

        cls._notify_cache(run)
        cls._notify_build(run)
        cls._notify_hooks(run)

        if run.pipeline_id is None:
            return

        if run.schedule_at:
            cls.runs_wakeup_schedule(run.pipeline_id)
            return

        if run.has_tuner_runtime:
            cls.runs_iterate(run_id=run.id, run=run)

        # Queue more runs for the pipeline: a call edge doesn't gate its callee,
        # and a link added by hand doesn't gate anything
        downstream_runs = Models.Run.objects.filter(
            upstream_edges__in=run.downstream_edges.exclude(
                kind__in=[V1RunEdgeKind.CALL, V1RunEdgeKind.MANUAL]
            ),
            status=V1Statuses.CREATED,
        )
        cls._trigger_downstream(
            downstream_runs.filter(pending=None),
            is_skipped=LifeCycle.skipped(run.status),
        )

        if not downstream_runs.exists():
            workers.send(
                SchedulerCeleryTasks.RUNS_CHECK_PIPELINE,
                kwargs={"run_id": run.pipeline_id},
            )
        else:
            workers.send(
                SchedulerCeleryTasks.RUNS_CHECK_EARLY_STOPPING,
                kwargs={"run_id": run.pipeline_id},
            )

    @classmethod
    def runs_wakeup_schedule(cls, run_id: int, run: Optional[Models.Run] = None):
        cls._reconcile_call(cls._start_run_for_schedule, run_id)

    @classmethod
    def runs_check_early_stopping(cls, run_id: int, run: Optional[Models.Run] = None):
        run = cls.get_run(run_id=run_id, run=run, defer=STATUS_UPDATE_COLUMNS_DEFER)
        if not run or run.is_executable_dag:
            return

        if cls._should_early_stop(run):
            condition = V1StatusCondition.get_condition(
                type=V1Statuses.STOPPING,
                status="True",
                reason="SchedulerEarlyStopping",
                message="Pipeline was early stopped.",
            )
            new_run_status(run=run, condition=condition)
            pipeline_runs = run.pipeline_runs.exclude(status__in=LifeCycle.DONE_VALUES)
            bulk_new_run_status(pipeline_runs, condition)

    @classmethod
    def runs_check_pipeline(cls, run_id: int, run: Optional[Models.Run] = None):
        run = cls.get_run(run_id=run_id, run=run, defer=STATUS_UPDATE_COLUMNS_DEFER)
        if not run or run.is_executable_dag:
            return
        # Its runs can still show their previous attempt
        if run.is_managed and LifeCycle.is_compilable(run.status):
            return

        def _early_stop():
            message = "Pipeline met an early stopping condition."
            _condition = V1StatusCondition.get_condition(
                type=V1Statuses.STOPPING,
                status="True",
                reason=reason,
                message=message,
            )
            new_run_status(run=run, condition=_condition)
            cls.runs_stop(
                run_id=run_id, run=run, reason="PipelineEarlyStopping", message=message
            )

        reason = "SchedulerCheckPipeline"
        if is_pipeline_done(run):
            if LifeCycle.stopped(run.status):
                return
            elif cls._should_iterate(run):
                if cls._should_early_stop(run):
                    _early_stop()
                else:
                    workers.send(
                        SchedulerCeleryTasks.RUNS_TUNE,
                        kwargs={"run_id": run_id},
                        eager_kwargs={"run": run},
                    )
                return
            elif LifeCycle.is_stopping(run.status):
                condition = V1StatusCondition.get_condition(
                    type=V1Statuses.STOPPED,
                    status="True",
                    reason=reason,
                    message="Pipeline has stopped.",
                )
            else:
                runs_count = get_failed_stopped_and_all_runs(run.id)
                flagged = runs_count["flagged"]
                failed = runs_count["failed"] - flagged
                stopped = runs_count["stopped"]
                if stopped and stopped == runs_count["all"] - flagged:
                    condition = V1StatusCondition.get_condition(
                        type=V1Statuses.STOPPED,
                        status="True",
                        reason=reason,
                        message="All remaining operations were stopped."
                        if flagged
                        else "All operations in this pipeline were stopped.",
                    )
                elif failed or (flagged and not runs_count["succeeded"]):
                    condition = V1StatusCondition.get_condition(
                        type=V1Statuses.FAILED,
                        status="True",
                        reason=reason,
                        message="Pipeline has failed, some operations did not finish successfully.\n"
                        f"Number of failed operations: {failed or flagged}",
                    )
                else:
                    message = "Pipeline has succeeded."
                    if flagged:
                        message += f"\nNumber of allowed failures: {flagged}"
                    condition = V1StatusCondition.get_condition(
                        type=V1Statuses.SUCCEEDED,
                        status="True",
                        reason=reason,
                        message=message,
                    )
            new_run_status(run=run, condition=condition)
        elif cls._should_early_stop(run):
            _early_stop()

    @classmethod
    def runs_check_orphan_pipeline(cls, run_id: int, run: Optional[Models.Run] = None):
        run = cls.get_run(
            run_id=run_id, run=run, use_all=True, defer=STATUS_UPDATE_COLUMNS_DEFER
        )
        if not run or run.is_executable_dag:
            return

        if not Models.Run.all.filter(
            Q(pipeline_id=run_id) | Q(controller_id=run_id),
            deleted_at__isnull=True,
        ).exists():
            run.confirm_delete()

    @staticmethod
    def reconcile_runs(minutes: int = 5, limit: int = 100):
        # Beat task, Celery checks a classmethod's arguments as if `cls` was required
        SchedulingManager._reconcile_runs(minutes, limit)

    @classmethod
    def _reconcile_runs(cls, minutes: int, limit: int):
        # Recover runs whose next step was lost (broker down, worker died),
        # each check only matches a state that a lost step explains
        last_date = get_datetime_from_now(days=0, minutes=minutes)
        runs = Models.Run.objects.filter(
            managed_by=ManagedBy.AGENT, updated_at__lte=last_date
        )
        cls._reconcile_prepare(runs, last_date, limit)
        cls._reconcile_children(runs, last_date, limit)
        cls._reconcile_start(runs, last_date, limit)
        cls._reconcile_pipelines(runs, last_date, limit)
        cls._reconcile_builds(runs, last_date, limit)
        cls._reconcile_caches(runs, last_date, limit)

    @staticmethod
    def _claim_runs(
        check: str, queryset: QuerySet, last_date: datetime, limit: int
    ) -> QuerySet:
        # No ORDER BY or LIMIT: either makes Postgres walk the `updated_at` index
        # (benchmarks/reconcile). Claimed runs turn fresh, so the batch rotates.
        run_ids = list(queryset.values_list("id", flat=True))[:limit]
        if not run_ids:
            return Models.Run.objects.none()
        # Compare-and-set on `updated_at`: a run claimed by another sweep,
        # or moved forward by its original step, is fresh and skipped
        claimed_at = now()
        claimed = Models.Run.objects.filter(
            id__in=run_ids, updated_at__lte=last_date
        ).update(updated_at=claimed_at)
        if not claimed:
            return Models.Run.objects.none()
        _logger.info("Reconciling runs stuck %s: %s of %s", check, claimed, run_ids)
        return Models.Run.objects.filter(id__in=run_ids, updated_at=claimed_at)

    @classmethod
    def _reconcile_call(cls, func: Callable, *args, **kwargs):
        # One failing run must not drop the rest of the claimed runs
        try:
            func(*args, **kwargs)
        except Exception as e:
            cls._capture_exception(e)

    @staticmethod
    def _has_interrupted_children(run: Models.Run) -> bool:
        # Preparing a tuning sweep again starts another tuner
        if run.has_children and run.runtime in V1MatrixKind.iteration_values():
            _logger.warning(
                "Run `%s` is `%s` and already has children, it was not prepared again.",
                run.id,
                run.status,
            )
            return True
        return False

    @classmethod
    def _reconcile_prepare(cls, runs: QuerySet, last_date: datetime, limit: int):
        queryset = runs.filter(pending__isnull=True).filter(
            Q(
                status=V1Statuses.CREATED,
                pipeline__isnull=True,
                schedule_at__isnull=True,
            )
            | Q(status__in=[V1Statuses.RESUMING, V1Statuses.ON_SCHEDULE])
        )
        claimed = cls._claim_runs("before prepare", queryset, last_date, limit)
        children = Models.Run.objects.filter(pipeline_id=OuterRef("id"))
        for run in claimed.annotate(has_children=Exists(children)).only(
            "id", "kind", "runtime", "status"
        ):
            if cls._has_interrupted_children(run):
                continue
            cls._reconcile_call(
                workers.send,
                SchedulerCeleryTasks.RUNS_PREPARE,
                kwargs={"run_id": run.id},
            )

    @classmethod
    def _reconcile_children(cls, runs: QuerySet, last_date: datetime, limit: int):
        edges = Models.RunEdge.objects.filter(downstream_id=OuterRef("id"))
        dag_edges = edges.filter(kind=V1RunEdgeKind.DAG)
        build_edges = edges.filter(kind=V1RunEdgeKind.BUILD)
        queryset = (
            runs.filter(
                pending__isnull=True,
                status=V1Statuses.CREATED,
                schedule_at__isnull=True,
                pipeline__status=V1Statuses.RUNNING,
            )
            .annotate(
                has_dag_upstream=Exists(dag_edges),
                has_build_upstream=Exists(build_edges),
                # `_start_pipeline` staggers prepares, siblings stay busy meanwhile
                has_busy_pipeline=Exists(
                    Models.Run.objects.filter(
                        pipeline_id=OuterRef("pipeline_id"),
                        updated_at__gt=last_date,
                    )
                ),
                # Not done, or done too recently for its trigger to be lost
                has_open_upstream=Exists(
                    dag_edges.filter(
                        ~Q(upstream__status__in=LifeCycle.DONE_VALUES)
                        | Q(upstream__updated_at__gt=last_date)
                    )
                ),
            )
            .filter(
                # Built op that `runs_built` did not prepare
                Q(has_build_upstream=True)
                # Independent op, once the staggered prepares are done
                | Q(
                    has_dag_upstream=False,
                    has_busy_pipeline=False,
                    pipeline__updated_at__lte=last_date,
                )
                # Dependent op, once its trigger should have run
                | Q(has_dag_upstream=True, has_open_upstream=False)
            )
        )
        claimed = cls._claim_runs("in a running pipeline", queryset, last_date, limit)
        children = Models.Run.objects.filter(pipeline_id=OuterRef("id"))
        for run in claimed.annotate(
            has_children=Exists(children),
            has_dag_upstream=Exists(dag_edges),
            has_build_upstream=Exists(build_edges),
            is_skipped=Exists(dag_edges.filter(upstream__status=V1Statuses.SKIPPED)),
        ):
            if cls._has_interrupted_children(run):
                continue
            if run.has_dag_upstream and not run.has_build_upstream:
                cls._reconcile_call(
                    cls._trigger_downstream, [run], is_skipped=run.is_skipped
                )
            else:
                cls._reconcile_call(
                    workers.send,
                    SchedulerCeleryTasks.RUNS_PREPARE,
                    kwargs={"run_id": run.id},
                )

    @classmethod
    def _reconcile_start(cls, runs: QuerySet, last_date: datetime, limit: int):
        queryset = (
            runs.filter(pending__isnull=True, status=V1Statuses.COMPILED)
            # Polling queues the compiled children of running pipelines
            .filter(
                Q(pipeline__isnull=True)
                | Q(schedule_at__isnull=False)
                | Q(pipeline__status__in=LifeCycle.DONE_VALUES)
            )
            .exclude(
                pipeline__kind=V1RunKind.DAG,
                pipeline__runtime__in=Models.Run.CALL_RUNTIMES,
            )
            # Starting an iterative matrix creates a tuner
            .exclude(kind=V1RunKind.MATRIX, runtime__in=V1MatrixKind.iteration_values())
        )
        claimed = cls._claim_runs("before start", queryset, last_date, limit)
        for run_id in claimed.values_list("id", flat=True):
            cls._reconcile_call(
                workers.send,
                SchedulerCeleryTasks.RUNS_START,
                kwargs={"run_id": run_id},
            )

    @classmethod
    def _reconcile_pipelines(cls, runs: QuerySet, last_date: datetime, limit: int):
        children = Models.Run.objects.filter(pipeline_id=OuterRef("id"))
        queryset = (
            runs.filter(
                status=V1Statuses.RUNNING,
                kind__in=[V1RunKind.DAG, V1RunKind.MATRIX],
            )
            .exclude(Models.Run.EXECUTABLE_DAG_QUERY)
            # Closing an iterative matrix creates a tuner
            .exclude(kind=V1RunKind.MATRIX, runtime__in=V1MatrixKind.iteration_values())
            .filter(
                Exists(children),
                # Not done, or done too recently for its check to be lost
                ~Exists(
                    children.filter(
                        ~Q(status__in=LifeCycle.DONE_VALUES)
                        | Q(updated_at__gt=last_date)
                    )
                ),
            )
        )
        claimed = cls._claim_runs("before pipeline check", queryset, last_date, limit)
        for run_id in claimed.values_list("id", flat=True):
            cls._reconcile_call(
                workers.send,
                SchedulerCeleryTasks.RUNS_CHECK_PIPELINE,
                kwargs={"run_id": run_id},
            )

    @classmethod
    def _reconcile_builds(cls, runs: QuerySet, last_date: datetime, limit: int):
        done_builds = Models.RunEdge.objects.filter(
            kind=V1RunEdgeKind.BUILD,
            upstream__runtime=V1RunKind.BUILDER,
            upstream__status__in=LifeCycle.DONE_VALUES,
            upstream__updated_at__lte=last_date,
        )
        queryset = (
            runs.filter(pending=V1RunPending.BUILD)
            .exclude(status__in=LifeCycle.DONE_VALUES)
            .filter(Exists(done_builds.filter(downstream_id=OuterRef("id"))))
        )
        claimed = cls._claim_runs(
            "before build notification", queryset, last_date, limit
        )
        # Several runs can wait on one builder, release only the claimed ones
        run_ids_by_builder = {}
        for builder_id, run_id in done_builds.filter(
            downstream__in=claimed
        ).values_list("upstream_id", "downstream_id"):
            run_ids_by_builder.setdefault(builder_id, []).append(run_id)
        for builder in Models.Run.all.filter(id__in=run_ids_by_builder.keys()):
            cls._reconcile_call(
                cls._notify_build,
                builder,
                downstream_ids=run_ids_by_builder[builder.id],
            )

    @classmethod
    def _reconcile_caches(cls, runs: QuerySet, last_date: datetime, limit: int):
        queryset = runs.filter(
            cloning_kind=V1CloningKind.CACHE,
            pending=V1RunPending.CACHE,
            original__status__in=LifeCycle.DONE_VALUES,
            original__updated_at__lte=last_date,
        ).exclude(
            # A clone stopped while waiting keeps `pending=cache`
            status__in=LifeCycle.DONE_VALUES
        )
        claimed = cls._claim_runs(
            "before cache notification", queryset, last_date, limit
        )
        # Several clones can wait on one original, release only the claimed ones
        run_ids_by_original = {}
        for original_id, run_id in claimed.values_list("original_id", "id"):
            run_ids_by_original.setdefault(original_id, []).append(run_id)
        for original in Models.Run.all.filter(id__in=run_ids_by_original.keys()):
            cls._reconcile_call(
                cls._notify_cache,
                original,
                clone_ids=run_ids_by_original[original.id],
            )

    @staticmethod
    def delete_in_progress_project(project_id: int):
        # Wait until all runs are deleted to avoid CASCADE locking
        if Models.Run.all.filter(project_id=project_id).exists():
            return
        try:
            project = Models.Project.all.get(id=project_id)
        except Models.Project.DoesNotExist:
            return
        project.delete()

    @staticmethod
    def delete_archived_project(project_id: int):
        try:
            project = Models.Project.all.get(id=project_id)
        except Models.Project.DoesNotExist:
            return

        delete_in_progress_project(project)

    @staticmethod
    def delete_archived_run(run_id: int):
        try:
            run = Models.Run.all.get(id=run_id)
        except Models.Run.DoesNotExist:
            return

        delete_in_progress_run(run)

    @staticmethod
    def clean_stats_project(project_id: int):
        try:
            project = Models.Project.all.only("id", "latest_stats_id").get(
                id=project_id
            )
        except Models.Project.DoesNotExist:
            return
        compact_owner_stats(
            stats_model=Models.ProjectStats,
            obj_fk="project",
            obj_id=project_id,
            pinned_id=project.latest_stats_id,
        )

    @staticmethod
    def stats_calculation_project(project_id: int):
        project = Models.Project.all.select_related("latest_stats").get(id=project_id)
        current_hour = now().replace(minute=0, second=0, microsecond=0)

        project_run_stats = collect_entity_run_stats(project=project)
        status_count = project_run_stats.status
        run_count = project_run_stats.run_count
        run_tracking_time = project_run_stats.tracking_time
        run_wait_time = project_run_stats.wait_time
        run_resources = project_run_stats.resources
        version_count = collect_project_version_stats(project=project)
        user_count = collect_project_unique_user_stats(project=project)

        is_new = False
        if (
            project.latest_stats is None
            or project.latest_stats.created_at < current_hour
        ):
            is_new = True
            latest_stats = Models.ProjectStats(project=project)
        else:
            latest_stats = project.latest_stats

        latest_stats.run = run_count
        latest_stats.status = status_count
        latest_stats.tracking_time = run_tracking_time
        latest_stats.wait_time = run_wait_time
        latest_stats.resources = run_resources
        latest_stats.version = version_count
        latest_stats.user = user_count
        latest_stats.save()

        if is_new:
            project.latest_stats = latest_stats
            project.save(update_fields=["latest_stats"])
        if user_count and user_count.get("ids"):
            user_count["ids"] = list(user_count["ids"])
            project.contributors.add(*user_count["ids"])
