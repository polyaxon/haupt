from typing import Dict, List, Optional, Tuple

from django.db.models import Prefetch, Q, QuerySet

from haupt.db.abstracts.runs import BaseRun
from haupt.db.defs import Models
from haupt.db.managers.runs import ALLOWED_FAILURE, get_succeeded_runs
from polyaxon._polyaxonfile.specs import read_polyaxonfile
from polyaxon.schemas import (
    LifeCycle,
    LiveState,
    V1CloningKind,
    V1RunEdgeKind,
    V1StatusCondition,
    V1Statuses,
    dags,
)


def get_run_downstream(
    run: BaseRun, id_field: str = "id", pipeline_id: Optional[int] = None
) -> QuerySet:
    downstream_runs = run.downstream_runs
    if pipeline_id:
        downstream_runs = downstream_runs.filter(pipeline_id=pipeline_id)
    return downstream_runs.values_list(id_field, flat=True)


def get_run_dag(run: BaseRun) -> Tuple[Dict, Dict]:
    # Links added by hand don't order the runs
    edges = Models.RunEdge.objects.exclude(kind=V1RunEdgeKind.MANUAL)
    runs = run.pipeline_runs.only("id", "pipeline_id", "uuid").prefetch_related(
        Prefetch("upstream_edges", queryset=edges)
    )
    ops = ((run, [e.upstream_id for e in run.upstream_edges.all()]) for run in runs)
    return dags.process_dag(ops)


def get_run_graph(filters) -> Dict[str, List[str]]:
    runs = (
        Models.Run.objects.filter(**filters)
        .only("id", "pipeline_id", "uuid")
        .prefetch_related("downstream_runs")
    )
    return {
        run.uuid.hex: {
            "downstream": [uid.hex for uid in get_run_downstream(run, "uuid")]
        }
        for run in runs
    }


def _was_resumed_after(upstream: BaseRun, run: BaseRun) -> bool:
    get_time = V1StatusCondition.get_last_update_time
    resumed = upstream.get_last_condition(V1Statuses.RESUMING)
    started = run.get_last_condition(
        V1Statuses.CREATED, V1Statuses.COMPILED, V1Statuses.RESUMING
    )
    return bool(resumed) and (
        get_time(resumed["last_update_time"]) > get_time(started["last_update_time"])
    )


def _has_result(run: BaseRun) -> bool:
    if run.cloning_kind != V1CloningKind.CACHE:
        return True
    # A cache hit reads its original, which may have been resumed independently.
    original = run.original
    return (
        original is not None
        and original.live_state == LiveState.LIVE
        and original.status == run.status
        and not _was_resumed_after(original, run)
    )


def get_runs_to_resume(pipeline: BaseRun) -> Dict[BaseRun, bool]:
    """Get the unfinished runs and the runs after them, and if their inputs change."""
    runs = pipeline.pipeline_runs.order_by("id").in_bulk()
    unfinished = pipeline.pipeline_runs.filter(
        Q(status__in=[V1Statuses.FAILED, V1Statuses.STOPPED])
        # Its image failed, otherwise its upstream decides if it runs again
        | Q(status=V1Statuses.UPSTREAM_FAILED, pending__isnull=False)
    )
    if get_succeeded_runs(pipeline.id).exists():
        unfinished = unfinished.exclude(ALLOWED_FAILURE)
    unfinished = set(unfinished.values_list("id", flat=True))
    dag = get_run_dag(pipeline)
    selected = {}
    # A DAG creates its runs in order, the upstream of a run always comes before it
    for run in runs.values():
        upstream = [runs[up] for up in dag[run.id].upstream if up in runs]
        has_new_inputs = any(
            up in selected or _was_resumed_after(up, run) for up in upstream
        )
        if has_new_inputs or run.id in unfinished:
            selected[run] = has_new_inputs
    return selected


def get_runs_to_keep(dag: BaseRun) -> Dict[str, BaseRun]:
    """Get the finished runs that don't have to run again, by the name of their op."""
    unfinished = get_runs_to_resume(dag)
    # A DAG resumed by an older version can have several runs of an op, the last counts
    runs = {
        read_polyaxonfile(run.raw_content).name: run
        for run in dag.pipeline_runs.select_related("original").order_by("id")
    }

    return {
        name: run
        for name, run in runs.items()
        if LifeCycle.is_done(run.status) and run not in unfinished and _has_result(run)
    }
