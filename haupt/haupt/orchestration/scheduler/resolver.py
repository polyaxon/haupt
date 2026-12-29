from copy import copy
from datetime import datetime, timedelta
from functools import reduce
from operator import or_
from pathlib import PurePosixPath
from typing import Any, Dict, List, Optional, Set, Tuple, Union
import uuid

from django.conf import settings
from django.db import transaction
from django.db.models import Count, Max, Q, QuerySet
from django.utils.timezone import now

from clipped._vendor.croniter import croniter
from clipped.config.patch_strategy import PatchStrategy
from clipped.utils.bools import to_bool
from clipped.utils.json import orjson_loads
from clipped.utils.lists import to_list
from haupt.common.db.runs import bulk_create_runs
from haupt.common.exceptions import AccessNotAuthorized, AccessNotFound
from haupt.db.abstracts.project_versions import BaseProjectVersion
from haupt.db.abstracts.runs import BaseRun
from haupt.db.defs import Models
from haupt.db.managers.artifacts import set_artifacts
from haupt.db.managers.cache import get_run_state
from haupt.db.managers.flows import get_runs_to_keep, get_runs_to_resume
from haupt.db.managers.runs import PIPELINE_KIND_FLAGS
from haupt.db.managers.statuses import (
    bulk_new_run_status,
    new_run_status,
    set_entity_status,
)
from haupt.db.managers.versions import get_component_version_state
from haupt.db.query_managers.run import RunsOfflineFilter
from haupt.orchestration import operations
from hypertune.search_managers.grid_search.manager import GridSearchManager
from hypertune.search_managers.mapping.manager import MappingManager
from hypertune.search_managers.random_search.manager import RandomSearchManager
from polyaxon._auxiliaries import V1PolyaxonSidecarContainer
from polyaxon._compiler import resolver
from polyaxon._compiler.lineage import collect_lineage_artifacts_path
from polyaxon._constants.globals import LOCAL_UPLOAD_ROOT
from polyaxon._constants.metadata import (
    META_ALLOW_FAILURE,
    META_CONCURRENCY,
    META_COPY_ARTIFACTS,
    META_DESTINATION_IMAGE,
    META_EDGE,
    META_FROM_OP,
    META_HAS_DOWNSTREAM_EVENTS_TRIGGER,
    META_HAS_EARLY_STOPPING,
    META_IS_EXTERNAL,
    META_PORTS,
    META_REWRITE_PATH,
    META_SANDBOX,
    META_SSH,
    META_TMUX,
    META_TTL,
    META_UPLOAD_ARTIFACTS,
)
from polyaxon._contexts import (
    keys as ctx_keys,
    paths as ctx_paths,
    refs as ctx_refs,
    sections as ctx_sections,
)
from polyaxon._env_vars.getters import get_versioned_entity_info
from polyaxon._polyaxonfile import CompiledOperationSpecification, read_polyaxonfile
from polyaxon._polyaxonfile.manager import (
    get_op_from_schedule,
    get_ops_from_suggestions,
)
from polyaxon._polyaxonfile.specs.libs.parser import PolyaxonfileParser
from polyaxon._schemas.lifecycle import ManagedBy
from polyaxon._utils.fqn_utils import (
    get_project_instance,
    get_run_instance,
    get_run_lineage_paths,
)
from polyaxon.exceptions import PolyaxonCompilerError, PQLException
from polyaxon.schemas import (
    DagOpSpec,
    LifeCycle,
    V1ArtifactsType,
    V1CloningKind,
    V1CompiledOperation,
    V1Init,
    V1Join,
    V1JoinParam,
    V1MatrixKind,
    V1Mount,
    V1Operation,
    V1OptimizationMetric,
    V1Param,
    V1Plugins,
    V1ProjectVersionKind,
    V1RunEdgeKind,
    V1RunKind,
    V1RunPending,
    V1StatusCondition,
    V1Statuses,
    ops_params,
)


class SchedulingResolver(resolver.BaseResolver):
    def __init__(
        self,
        run: BaseRun,
        compiled_operation: V1CompiledOperation,
        owner_name: str,
        project_name: str,
        project_uuid: str,
        run_name: str,
        run_uuid: str,
        run_path: str,
        params: Optional[Dict],
        created_at: Optional[datetime] = None,
        compiled_at: Optional[datetime] = None,
        cloning_kind: V1CloningKind = None,
        original_uuid: Optional[str] = None,
        is_independent: bool = True,
        username: Optional[str] = None,
        user_email: Optional[str] = None,
    ):
        super().__init__(
            run=run,
            compiled_operation=compiled_operation,
            owner_name=owner_name,
            project_name=project_name,
            project_uuid=project_uuid,
            run_name=run_name,
            run_uuid=run_uuid,
            run_path=run_path,
            params=params,
            created_at=created_at,
            compiled_at=compiled_at,
            cloning_kind=cloning_kind,
            original_uuid=original_uuid,
            is_independent=is_independent,
            username=username,
            user_email=user_email,
        )
        self.project = self.run.project
        self.schedule_at = self.run.schedule_at
        self.started_at = self.run.started_at
        self.finished_at = self.run.finished_at
        self.duration = self.run.duration
        self.owner = self.project.owner

    @staticmethod
    def _collect_hub_refs(
        ops: List[V1Operation], owner_name: str, user_id: Optional[int]
    ) -> Dict:
        return {}

    @staticmethod
    def _get_upstream_run_params(
        owner_id: int,
        run_name: str,
        run_id: int,
        params: Dict[str, Dict],
        edge_kind: V1RunEdgeKind,
    ):
        if not params:
            return []

        params = {p: V1Param.model_construct(**params[p]) for p in params}

        upstream_run_params_by_names = ops_params.get_upstream_run_params_by_names(
            params=params
        )
        run_uuids = {
            param_spec.param.entity_ref
            for param_specs in upstream_run_params_by_names.values()
            for param_spec in param_specs
        }
        runs_queryset = Models.Run.objects
        if settings.HAS_ORG_MANAGEMENT:
            runs_queryset = runs_queryset.filter(project__owner__id=owner_id)
        run_ids_by_uuids = {
            v["uuid"].hex: v
            for v in runs_queryset.filter(uuid__in=run_uuids).values(
                "id", "uuid", "meta_info"
            )
        }
        if len(run_uuids) != len(run_ids_by_uuids):
            raise ValueError(
                f"Operation {run_name} is requesting outputs access to a run(s) that does not exists: "
                f"{set(run_uuids) - set(run_ids_by_uuids)}"
            )
        for run_upstream in upstream_run_params_by_names:
            if edge_kind not in V1RunEdgeKind.to_set():
                edge_kind = V1RunEdgeKind.RUN
            yield Models.RunEdge(
                upstream_id=run_ids_by_uuids[run_upstream]["id"],
                downstream_id=run_id,
                kind=edge_kind,
                values={
                    param_spec.name: param_spec.param.value
                    for param_spec in upstream_run_params_by_names[run_upstream]
                },
            )

    @classmethod
    def _resolve_edges(cls, run: BaseRun):
        # We check if we need to resolve any missing run params
        run_edges = []
        try:
            run_edges.extend(
                cls._get_upstream_run_params(
                    owner_id=run.project.owner_id,
                    run_name=run.name,
                    run_id=run.id,
                    params=run.params,
                    edge_kind=run.meta_info.get(META_EDGE, V1RunEdgeKind.RUN),
                )
            )
        except ValueError as e:
            raise AccessNotAuthorized(e)
        if run_edges:
            upstream_ids = {r.upstream_id for r in run_edges}
            # We check if any of the runs does not exist on the current project
            if (
                Models.Run.objects.exclude(project_id=run.project_id)
                .filter(id__in=upstream_ids)
                .count()
                > 0
            ):
                raise AccessNotAuthorized(
                    f"Run {run.name} request access to runs outside of the current project."
                )
            # We check the edge that require updating/creating (handles resume use case)
            run_edges_by_runs = {(r.upstream_id, r.downstream_id): r for r in run_edges}
            run_edges_keys = list(run_edges_by_runs.keys())
            query = reduce(
                or_, (Q(upstream_id=k[0], downstream_id=k[1]) for k in run_edges_keys)
            )
            to_update = Models.RunEdge.objects.filter(query).only(
                "id",
                "upstream_id",
                "downstream_id",
                "kind",
                "values",
            )
            _to_update = {(m.upstream_id, m.downstream_id) for m in to_update}
            to_create = {m for m in run_edges_keys if m not in _to_update}
            if to_update:
                updated = []
                for m in to_update:
                    key = (m.upstream_id, m.downstream_id)
                    m.kind = run_edges_by_runs[key].kind
                    m.values = run_edges_by_runs[key].values
                    updated.append(m)
                Models.RunEdge.objects.bulk_update(updated, ["kind", "values"])
            if to_create:
                Models.RunEdge.objects.bulk_create(
                    [run_edges_by_runs[m] for m in to_create]
                )

        return run_edges

    @staticmethod
    def _get_edge_queryset(queryset):
        return queryset.prefetch_related("artifacts").only(
            "id",
            "inputs",
            "outputs",
            "uuid",
            "name",
            "status",
            "created_at",
            "schedule_at",
            "started_at",
            "finished_at",
            "wait_time",
            "duration",
            "cloning_kind",
            "artifacts__id",
            "artifacts__name",
            "artifacts__path",
        )

    @staticmethod
    def _get_edge_param_value(
        edge_v: Union[str, Dict],
        inputs: Dict,
        outputs: Dict,
        artifacts: Dict,
        owner: str,
        project_name,
        uuid: str,
        name: str,
        status: str,
        condition: Dict,
        created_at: datetime,
        schedule_at: datetime,
        started_at: datetime,
        finished_at: datetime,
        duration: float,
        cloning_kind: V1CloningKind,
    ):
        artifacts_path = ctx_paths.CONTEXT_MOUNT_ARTIFACTS_FORMAT.format(uuid)
        outputs_path = ctx_paths.CONTEXT_MOUNT_RUN_OUTPUTS_FORMAT.format(uuid)

        e_outputs = outputs or {}
        e_inputs = inputs or {}
        e_artifacts = artifacts or {}
        for k, v in e_artifacts.items():
            if v is not None:
                e_artifacts[k] = get_run_lineage_paths(uuid, [v])[0]
        e_globals = {
            ctx_keys.UUID: uuid,
            ctx_keys.NAME: name,
            ctx_keys.STATUS: status,
            ctx_keys.CONDITION: condition,
            ctx_keys.OWNER_NAME: owner,
            ctx_keys.PROJECT_NAME: project_name,
            ctx_keys.PROJECT_UNIQUE_NAME: get_project_instance(owner, project_name),
            ctx_keys.RUN_INFO: get_run_instance(owner, project_name, uuid),
            ctx_keys.CONTEXT_PATH: ctx_paths.CONTEXT_ROOT,
            ctx_keys.ARTIFACTS_PATH: ctx_paths.CONTEXT_MOUNT_ARTIFACTS,
            ctx_keys.RUN_ARTIFACTS_PATH: artifacts_path,
            ctx_keys.RUN_OUTPUTS_PATH: outputs_path,
            ctx_keys.CREATED_AT: created_at,
            ctx_keys.SCHEDULE_AT: schedule_at,
            ctx_keys.STARTED_AT: started_at,
            ctx_keys.FINISHED_AT: finished_at,
            ctx_keys.DURATION: duration,
            ctx_keys.CLONING_KIND: cloning_kind,
        }

        def from_outputs():
            if not entity_value:
                return e_outputs
            if entity_value in e_outputs:
                return e_outputs[entity_value]

        def from_inputs():
            if not entity_value:
                return e_inputs
            if entity_value in e_inputs:
                return e_inputs[entity_value]

        def from_artifacts():
            outputs_subpath = ctx_paths.CONTEXTS_OUTPUTS_SUBPATH_FORMAT.format(uuid)
            if not entity_value:
                return dict(
                    {ctx_keys.BASE: uuid, ctx_sections.OUTPUTS: outputs_subpath},
                    **e_artifacts,
                )
            if entity_value == ctx_keys.BASE:
                return uuid
            if entity_value == ctx_sections.OUTPUTS:
                return outputs_subpath
            if entity_value in e_artifacts:
                return e_artifacts[entity_value]

        def from_globals():
            if not entity_value:
                return e_globals
            if entity_value in e_globals:
                return e_globals[entity_value]

        if isinstance(edge_v, dict):
            param_value = {}
            if "files" in edge_v:
                param_value["files"] = [
                    "{}/{}".format(uuid, i)
                    for i in to_list(edge_v["files"], check_none=True)
                ]
            if "dirs" in edge_v:
                param_value["dirs"] = [
                    "{}/{}".format(uuid, i)
                    for i in to_list(edge_v["dirs"], check_none=True)
                ]

            return param_value, True

        entity_type = ctx_refs.get_entity_type(edge_v)
        entity_value = ctx_refs.get_entity_value(edge_v)
        if entity_type == ctx_sections.INPUTS_OUTPUTS:
            return {
                ctx_sections.INPUTS: e_inputs,
                ctx_sections.OUTPUTS: e_outputs,
                ctx_sections.ARTIFACTS: e_artifacts,
            }, False
        if entity_type == ctx_sections.OUTPUTS:
            param_value = from_outputs()
        elif entity_type == ctx_sections.INPUTS:
            param_value = from_inputs()
        elif entity_type == ctx_sections.GLOBALS:
            param_value = from_globals()
        elif entity_type == ctx_sections.ARTIFACTS:
            param_value = from_artifacts()
        else:
            param_value = None

        return param_value, False

    @staticmethod
    def _has_edge_value(edge_v: Union[str, Dict], inputs: Dict, outputs: Dict) -> bool:
        """Whether an `inputs.x`/`outputs.x` edge value names a key the run has."""
        if not isinstance(edge_v, str):
            return False
        section = {
            ctx_sections.INPUTS: inputs,
            ctx_sections.OUTPUTS: outputs,
        }.get(ctx_refs.get_entity_type(edge_v))
        return ctx_refs.get_entity_value(edge_v) in (section or {})

    @classmethod
    def _resolve_params(cls, run: BaseRun) -> Dict:
        # Get params by name
        params = run.params or {}
        if not params:
            return params

        def populate_context_from_results():
            owner = run.project.owner.name
            project_name = run.project.name
            for edge in edges:
                edge_values = edge.values
                edge_io = upstream_runs.get(edge.upstream_id)
                # Check if the edge still exists, user might have deleted the upstream run
                if not edge_io:
                    if edge.upstream_id in hit_to_original:
                        raise PolyaxonCompilerError(
                            "An upstream run uses the results of a run that was "
                            "archived or deleted."
                        )
                    continue
                for edge_k, edge_v in edge_values.items():
                    param_value, is_value_artifacts = cls._get_edge_param_value(
                        edge_v=edge_v,
                        inputs=edge_io.inputs,
                        outputs=edge_io.outputs,
                        artifacts={a.name: a.path for a in edge_io.artifacts.all()},
                        owner=owner,
                        project_name=project_name,
                        uuid=edge_io.uuid.hex,
                        name=edge_io.name,
                        status=edge_io.status,
                        condition=edge_io.get_last_condition(),
                        created_at=edge_io.created_at,
                        schedule_at=edge_io.schedule_at,
                        started_at=edge_io.started_at,
                        finished_at=edge_io.finished_at,
                        duration=edge_io.duration,
                        cloning_kind=edge_io.cloning_kind,
                    )
                    # Falsy values and a present `None` resolve; a missing one
                    # stays a ref, which fails the compile.
                    if param_value is None and not cls._has_edge_value(
                        edge_v, inputs=edge_io.inputs, outputs=edge_io.outputs
                    ):
                        continue
                    current_param = params.get(edge_k, {})
                    current_param.pop("ref", None)
                    current_param["value"] = param_value
                    params[edge_k] = current_param

        # We get all run edges's values and then we resolve against the inputs/outputs
        edges = run.upstream_edges.exclude(values__isnull=True)
        if not edges:
            return params
        queryset_without_cache = cls._get_edge_queryset(
            run.upstream_runs.exclude(cloning_kind=V1CloningKind.CACHE)
        )
        # A cache hit resolves from its original
        hit_to_original = dict(
            run.upstream_runs.filter(cloning_kind=V1CloningKind.CACHE).values_list(
                "id", "original_id"
            )
        )
        queryset_cached = cls._get_edge_queryset(
            Models.Run.objects.filter(id__in=hit_to_original.values())
        )
        upstream_runs = {r.id: r for r in queryset_without_cache.union(queryset_cached)}
        for hit_id, original_id in hit_to_original.items():
            if original_id in upstream_runs:
                upstream_runs[hit_id] = upstream_runs[original_id]
        populate_context_from_results()

        # We get the params from the op
        return params

    def _resolve_joins(self) -> Dict:
        joins = self.compiled_operation.joins
        offline_filter = RunsOfflineFilter()
        edge_values_by_ids = {}
        param_values = {}
        owner = self.run.project.owner.name
        project_name = self.run.project.name

        def resolve_join_runs(j: V1Join):
            edge_values = {p: j.params[p].value for p in j.params}
            try:
                limit = RunsOfflineFilter.positive_int(
                    j.limit or 5000, strict=True, cutoff=5000
                )
                offset = RunsOfflineFilter.positive_int(j.offset or 0, strict=False)
            except (ValueError, TypeError):
                raise PolyaxonCompilerError(
                    "Received a wrong join (limit/offset) specification. "
                    "Join: {}.".format(join.to_dict())
                )
            queryset = Models.Run.objects.filter(project_id=self.run.project_id)
            try:
                queryset = offline_filter.filter_join(queryset=queryset, join=j)
            except PQLException as e:
                raise PolyaxonCompilerError(
                    "Received a wrong join specification. Join: {}. Error: {}".format(
                        join.to_dict(), e
                    )
                )

            queryset = self._get_edge_queryset(queryset)[offset : offset + limit]
            for run_values in queryset:
                if run_values.id not in edge_values_by_ids:
                    edge_values_by_ids[run_values.id] = {}
                edge_values_by_ids[run_values.id].update(edge_values)
                for edge_k, edge_v in edge_values.items():
                    param_value, is_value_artifacts = self._get_edge_param_value(
                        edge_v=edge_v,
                        inputs=run_values.inputs,
                        outputs=run_values.outputs,
                        artifacts={a.name: a.path for a in run_values.artifacts.all()},
                        owner=owner,
                        project_name=project_name,
                        uuid=run_values.uuid.hex,
                        name=run_values.name,
                        status=run_values.status,
                        condition=run_values.get_last_condition(),
                        created_at=run_values.created_at,
                        schedule_at=run_values.schedule_at,
                        started_at=run_values.started_at,
                        finished_at=run_values.finished_at,
                        duration=run_values.duration,
                        cloning_kind=run_values.cloning_kind,
                    )
                    if param_value:
                        if is_value_artifacts:
                            if edge_k not in param_values:
                                param_values[edge_k] = {"files": [], "dirs": []}
                            param_values[edge_k] = {
                                "files": param_values[edge_k]["files"]
                                + param_value.get("files", []),
                                "dirs": param_values[edge_k]["dirs"]
                                + param_value.get("dirs", []),
                            }
                        else:
                            if edge_k not in param_values:
                                param_values[edge_k] = []
                            param_values[edge_k].append(param_value)
                    else:
                        if edge_k not in param_values:
                            param_values[edge_k] = []
                        param_values[edge_k].append(param_value)

        for join in joins:
            resolve_join_runs(join)

        run_edges = []
        for run_id in edge_values_by_ids:
            run_edges.append(
                Models.RunEdge(
                    upstream_id=run_id,
                    downstream_id=self.run.id,
                    kind=V1RunEdgeKind.JOIN,
                    values=edge_values_by_ids[run_id],
                )
            )

        if run_edges:
            Models.RunEdge.objects.bulk_create(run_edges)

        # Create params
        params = {}
        for join in joins:
            for edge_k in join.params:
                current_param = join.params.get(edge_k)
                if not current_param:
                    continue
                if edge_k not in params:
                    params[edge_k] = {}
                params[edge_k]["value"] = param_values.get(edge_k)
                if current_param.context_only is not None:
                    params[edge_k]["contextOnly"] = current_param.context_only
                if current_param.connection:
                    params[edge_k]["connection"] = current_param.connection
                if current_param.to_init:
                    params[edge_k]["toInit"] = current_param.to_init

        return params

    def _resolve_joins_params(self):
        if self.compiled_operation.joins:
            self.apply_params(should_be_resolved=False)
            self.compiled_operation.joins = [
                V1Join.read(
                    CompiledOperationSpecification.apply_section_contexts(
                        config=self.compiled_operation,
                        section=join.to_dict(),
                        param_spec=self.param_spec,
                    )
                )  # TODO: Use construct
                for join in self.compiled_operation.joins
            ]
            self.params.update(self._resolve_joins())

    def _resolve_matrix_params(self):
        if self.compiled_operation.matrix:
            self.apply_params(should_be_resolved=False)
            section = self.compiled_operation.matrix.to_dict()
            # Left for the trials: their name suffix and verbatim values
            kept = PolyaxonfileParser.pop_unparsed_matrix_fields(section)
            section = CompiledOperationSpecification.apply_section_contexts(
                config=self.compiled_operation,
                section=section,
                param_spec=self.param_spec,
            )
            section.update(kept)
            self.compiled_operation.matrix = (
                self.compiled_operation.matrix.__class__.read(section)
            )

    def resolve_pipeline(self):
        # A run takes what its pipeline passes down when it compiles, whoever
        # created it: the pipeline, the API or a function call
        pipeline = self.run.pipeline
        if not pipeline:
            return
        pipeline_spec = None
        if pipeline.is_dag:
            # Read once, for its settings and its code
            pipeline_spec = self._read_pipeline_spec(pipeline)
            if pipeline.is_executable_dag:
                # A calling run's environment, plugins and termination are its
                # own: only its queue passes down, as a DAG's does
                override = {"patchStrategy": PatchStrategy.PRE_MERGE}
                if pipeline_spec.queue:
                    override["queue"] = pipeline_spec.queue
            else:
                override = self._get_pipeline_override(pipeline_spec)
            # Gaps only, on every compile: a resume compiles the run's source again
            self.compiled_operation = CompiledOperationSpecification.apply_preset(
                config=self.compiled_operation, preset=override
            )
        # A retry or a resume would copy the uploads again
        if self.run.status not in {V1Statuses.CREATED, V1Statuses.ON_SCHEDULE}:
            return
        # The tuner runs Polyaxon's code, not the user's; a run created pending
        # upload brings its own
        if (
            self.run.runtime != V1RunKind.TUNER
            and self.run.pending != V1RunPending.UPLOAD
        ):
            source, source_mounts = self._get_code_source(pipeline, pipeline_spec)
            if source.is_executable_dag and self.run.is_matrix:
                # A map has no pod: its trials take the code, as calls do
                return
            if source.is_executable_dag and self.compiled_operation.mount:
                # A function picks its mounts from its pipeline's upload
                self.compiled_operation = CompiledOperationSpecification.apply_preset(
                    config=self.compiled_operation,
                    preset=self._pass_down_mounts(source, source_mounts),
                )
            else:
                meta_info = self._pass_down_uploaded_artifacts(source, source_mounts)
                paths = self._get_call_upload_paths(source, source_mounts)
                if paths:
                    # Its upload only, not the whole folder
                    meta_info.pop(META_COPY_ARTIFACTS)
                    init = V1Init.model_construct(paths=paths)
                    self.compiled_operation = (
                        CompiledOperationSpecification.apply_preset(
                            config=self.compiled_operation,
                            preset={"runPatch": {"init": [init.to_dict()]}},
                        )
                    )
                self.run.meta_info = meta_info | (self.run.meta_info or {})

    def resolve_edges(self):
        self._resolve_edges(run=self.run)

    def resolve_params(self):
        self.params = self._resolve_params(run=self.run)
        self._resolve_joins_params()
        self._resolve_matrix_params()

    def resolve_io(self):
        inputs = {io.name: io.value for io in self.compiled_operation.contexts or []}
        inputs.update(
            {io.name: io.value for io in self.compiled_operation.inputs or []}
        )
        if inputs:
            self.run.inputs = inputs
        if self.compiled_operation.outputs:
            self.run.outputs = {
                io.name: io.value for io in self.compiled_operation.outputs
            }

    def _get_meta_artifacts_presets(self) -> List:
        if not self.run.meta_info or META_COPY_ARTIFACTS not in self.run.meta_info:
            return []

        artifacts = self.run.meta_info.pop(META_COPY_ARTIFACTS)
        artifacts = V1ArtifactsType.read(artifacts)

        def get_relative_to_run_artifacts(v: str):
            return ctx_paths.get_run_artifacts_path(v.partition("/")[2])

        # Populate all paths
        if artifacts.dirs:
            artifacts.dirs = [
                [d, get_relative_to_run_artifacts(d)] for d in artifacts.dirs
            ]
        if artifacts.files:
            artifacts.files = [
                [d, get_relative_to_run_artifacts(d)] for d in artifacts.files
            ]
        init = V1Init.model_construct(artifacts=artifacts)
        return [{"runPatch": {"init": [init.to_dict()]}}]

    def _get_meta_destination_image(self) -> Optional[str]:
        meta_info = self.run.meta_info or {}
        return meta_info.get(META_DESTINATION_IMAGE)

    def resolve_presets(self):
        for preset in self._get_meta_artifacts_presets():
            self.compiled_operation = CompiledOperationSpecification.apply_preset(
                config=self.compiled_operation, preset=preset
            )

    def _pre_persist_state(self):
        # Reduce API calls and artifact syncs when many matrix/DAG children run.
        if not self.run.controller_id and not self.run.pipeline_id:
            return
        self.compiled_operation.plugins = self.compiled_operation.plugins or V1Plugins()
        self.compiled_operation.plugins.sidecar = (
            self.compiled_operation.plugins.sidecar or V1PolyaxonSidecarContainer()
        )
        if self.compiled_operation.plugins.sidecar.sync_interval is None:
            # We set the sync interval to 60 seconds to reduce the number of API calls and
            # artifact syncs when many matrix/DAG children run.
            self.compiled_operation.plugins.sidecar.sync_interval = 60

    def _persist_meta_info(self):
        # Handle concurrency
        if self.run.is_matrix and self.compiled_operation.matrix.concurrency:
            self.run.meta_info[
                META_CONCURRENCY
            ] = self.compiled_operation.matrix.concurrency  # fmt: skip
        elif (
            # A DAG's own: not a matrix over a DAG, nor a job its first call promoted
            self.run.is_dag
            and self.compiled_operation.is_dag_run
            and self.compiled_operation.run.concurrency
        ):
            self.run.meta_info[
                META_CONCURRENCY
            ] = self.compiled_operation.run.concurrency  # fmt: skip

        # Handle early stopping
        if self.run.is_matrix and self.compiled_operation.matrix.early_stopping:
            self.run.meta_info[META_HAS_EARLY_STOPPING] = True
        elif (
            self.run.is_dag
            and self.compiled_operation.is_dag_run
            and self.compiled_operation.run.early_stopping
        ):
            self.run.meta_info[META_HAS_EARLY_STOPPING] = True
        # handle services path
        if (
            self.compiled_operation.is_service_run
            and self.compiled_operation.run.rewrite_path
        ):
            self.run.meta_info[META_REWRITE_PATH] = True
        # handle services visibility
        if (
            self.compiled_operation.is_service_run
            and self.compiled_operation.run.is_external
        ):
            self.run.meta_info[META_IS_EXTERNAL] = True
        # handle services ports
        if self.compiled_operation.is_service_run and self.compiled_operation.run.ports:
            self.run.meta_info[META_PORTS] = self.compiled_operation.run.ports
        # handle ttl
        if (
            self.compiled_operation.termination
            and self.compiled_operation.termination.ttl
        ):
            self.run.meta_info[META_TTL] = self.compiled_operation.termination.ttl
        # handle tmux plugin
        if self.compiled_operation.plugins and self.compiled_operation.plugins.tmux:
            self.run.meta_info[META_TMUX] = True
        # handle ssh plugin
        if self.compiled_operation.plugins and self.compiled_operation.plugins.ssh:
            self.run.meta_info[META_SSH] = True
        # handle sandbox runtime, ssh also enables it
        if self.compiled_operation.plugins and (
            self.compiled_operation.plugins.sandbox
            or self.compiled_operation.plugins.ssh
        ):
            self.run.meta_info[META_SANDBOX] = True

    def _persist_resources(self):
        if self.compiled_operation.has_pipeline:
            return False
        resources = self.compiled_operation.run.get_resources()
        self.run.memory = resources.memory or 0
        self.run.cpu = resources.cpu or 0
        self.run.gpu = resources.gpu or 0
        self.run.custom = resources.custom or 0
        return True

    def _resolve_artifacts_lineage_state(self):
        self.artifacts = self.artifacts or []
        # Check upload and add it as a lineage
        if self.run.meta_info and META_UPLOAD_ARTIFACTS in self.run.meta_info:
            artifacts_path = self.run.meta_info[META_UPLOAD_ARTIFACTS]
            if artifacts_path:
                upload_artifact = collect_lineage_artifacts_path(artifacts_path)
                self.artifacts.append(upload_artifact)
        # Check mount section and add each path as a lineage
        mounts = self.compiled_operation.get_resolved_mount()
        if mounts:
            for mount in mounts:
                if mount.path_to:
                    mount_artifact = collect_lineage_artifacts_path(mount.path_to)
                    self.artifacts.append(mount_artifact)
        if self.artifacts:
            set_artifacts(self.run, self.artifacts)

    def _check_approval(self):
        if self.compiled_operation.is_approved is False and self.run.pending is None:
            self.run.pending = V1RunPending.APPROVAL
            return True
        return False

    def _persist_agent(self) -> bool:
        return False

    def _get_cache_component_state(self):
        run = self.run
        if not run.component_state or not run.has_workload:
            return run.component_state
        # `cache` isn't part of the work, and the inputs already count param values
        source = read_polyaxonfile(run.raw_content)
        component = source.component or source
        component.cache = None
        for param in (component.params or {}).values():
            param.value = param.ref = None
        return get_component_version_state(component)

    def _should_skip_cache_for_upload(self) -> bool:
        run = self.run
        if run.pending == V1RunPending.UPLOAD:
            return True
        uploads = [(run, self.compiled_operation.mount)]
        if run.pipeline_id:
            # The key has an inherited upload's source run, from the `init` step
            # that a resume doesn't add again
            if not run.is_resume:
                return False
            uploads.append(self._get_code_source(run.pipeline))
        return any(
            mounts or META_UPLOAD_ARTIFACTS in (source.meta_info or {})
            for source, mounts in uploads
        )

    def resolve_state(self):
        if self._should_skip_cache_for_upload():
            self.run.state = None
            return

        containers = self.compiled_operation.run.get_all_containers()
        built_image = self._get_meta_destination_image()
        if built_image:
            # Its default tag is new on every build
            containers = [copy(c) for c in containers if c]
            for container in containers:
                if container.image == built_image:
                    container.image = None
        self.run.state = get_run_state(
            cache=self.compiled_operation.cache,
            inputs=self.compiled_operation.inputs,
            outputs=self.compiled_operation.outputs,
            contexts=self.compiled_operation.contexts,
            init=self.compiled_operation.run.get_all_init(),
            connections=self.compiled_operation.run.get_all_connections(),
            containers=containers,
            namespace=self.project.uuid,
            component_state=self._get_cache_component_state(),
        )

    def persist_state(self):
        update_fields = [
            "content",
            "state",
            "inputs",
            "outputs",
            "meta_info",
        ]
        self._pre_persist_state()
        self._persist_meta_info()
        self._persist_resources()
        if self._persist_agent():
            update_fields += ["agent", "queue", "namespace", "artifacts_store"]
        if self._check_approval():
            update_fields.append("pending")
        if self.compiled_operation.cost:
            self.run.cost = self.compiled_operation.cost
            self.compiled_operation.cost = None
            update_fields.append("cost")
        if self._persist_resources():
            update_fields += ["memory", "cpu", "gpu", "custom"]

        self.run.content = self.compiled_operation.to_json()
        self.run.save(update_fields=update_fields)
        self._resolve_artifacts_lineage_state()

    @staticmethod
    def _keep_result(run: BaseRun, old: BaseRun):
        """Makes a new run a finished cache hit of an old one."""
        is_cached = old.cloning_kind == V1CloningKind.CACHE
        run.original_id = old.original_id if is_cached else old.id
        run.cloning_kind = V1CloningKind.CACHE
        run.pending = None
        run.inputs = old.inputs
        run.outputs = old.outputs
        condition = V1StatusCondition.get_condition(
            type=old.status,
            status="True",
            reason="PipelineRestart",
            message="Run is using the results of the original pipeline",
        )
        set_entity_status(run, condition)
        run.started_at = run.finished_at = now()
        run.duration = 0

    @classmethod
    def _create_operation_dag(
        cls, run: BaseRun, compiled_operation: V1CompiledOperation
    ) -> BaseRun:
        run_config = compiled_operation.run  # type: V1Dag
        kinds = set()

        def get_upstream_op_params(op_dag_spec: DagOpSpec):
            if not op_dag_spec.upstream:
                return []
            effective_op = run_config.get_effective_op(op_dag_spec.op.name)
            upstream_op_params_by_names = ops_params.get_upstream_op_params_by_names(
                params=effective_op.params
            )
            statuses_by_refs = effective_op.get_upstream_statuses_events(
                op_dag_spec.upstream
            )
            for op_upstream in op_dag_spec.upstream:
                run_edge = Models.RunEdge(
                    upstream_id=runs_by_names[op_upstream].related_instance,
                    downstream_id=runs_by_names[op_name].related_instance,
                    kind=V1RunEdgeKind.DAG,
                    statuses=statuses_by_refs.get(op_upstream),
                )
                if op_upstream in upstream_op_params_by_names:
                    run_edge.values = {
                        param_spec.name: param_spec.param.value
                        for param_spec in upstream_op_params_by_names[op_upstream]
                    }

                yield run_edge

        hub_refs_to_components = cls._collect_hub_refs(
            ops=run_config.operations,
            owner_name=run.project.owner.name,
            user_id=run.user_id,
        )
        topological_sort = run_config.sort_topologically()
        project = run.project
        username = cls._get_username(run)
        # We create ops for each stage
        runs_by_names = {}
        tags_by_names = {}
        from_op = (run.meta_info or {}).get(META_FROM_OP) if run.is_restart else None
        kept = get_runs_to_keep(run.original) if from_op else {}
        for stage in topological_sort:
            for op_name in stage:
                component_state = None
                if op_name in run_config.dag:
                    op_spec = run_config.dag[op_name]
                    if (
                        not op_spec.op.has_component_reference
                        and op_spec.op.has_hub_reference
                        and op_spec.op.hub_ref in hub_refs_to_components
                    ):
                        op_spec.op.set_definition(
                            hub_refs_to_components[op_spec.op.hub_ref][
                                "component_content"
                            ]
                        )
                        component_state = hub_refs_to_components[op_spec.op.hub_ref][
                            "component_state"
                        ]
                run_config.set_op_component(op_name)
                op_spec = run_config.get_op_spec_by_name(op_name)
                runs_by_names[op_name] = operations.init_run(
                    project_id=run.project_id,
                    user_id=run.user_id,
                    owner_name=project.owner.name,
                    project_name=project.name,
                    project_uuid=project.uuid.hex,
                    username=username,
                    pipeline_id=run.id,
                    op_spec=op_spec,
                    controller_id=run.controller_id or run.id,
                    managed_by=run.managed_by,
                    dag_run=run,
                    dag_spec=compiled_operation,
                    supported_owners={run.project.owner.name},
                    component_state=component_state,
                )
                cls._set_pipeline_run_pending_logic(
                    current_run=runs_by_names[op_name].instance, parent_run=run
                )
                upstream = run_config.dag[op_name].upstream
                if op_name == from_op or any(up not in kept for up in upstream):
                    kept.pop(op_name, None)
                if op_name in kept:
                    cls._keep_result(runs_by_names[op_name].instance, kept[op_name])

                # Add events trigger flags
                if run_config.dag[op_spec.name].downstream:
                    for downstream_op in run_config.dag[op_spec.name].downstream:
                        downstream_spec = run_config.get_effective_op(downstream_op)
                        if downstream_spec.has_events_for_upstream(op_spec.name):
                            runs_by_names[op_name].instance.meta_info[
                                META_HAS_DOWNSTREAM_EVENTS_TRIGGER
                            ] = True
                            break

                # Add meta information
                kinds.add(runs_by_names[op_name].instance.kind)

                # Setting tags by op names
                tags = runs_by_names[op_name].instance.tags
                if tags:
                    tags_by_names[op_name] = tags

        # Create batch runs
        runs = Models.Run.objects.bulk_create(
            [runs_by_names[op_name].instance for op_name in runs_by_names]
        )
        # Extend tuple by run ids; rendered run names can differ from node names
        for op_name, pipeline_run in zip(runs_by_names, runs):
            runs_by_names[op_name] = runs_by_names[op_name].update(
                related_instance=pipeline_run.id,
            )

        run_edges = []
        for op_name in run_config.dag:
            run_edges.extend(get_upstream_op_params(run_config.dag[op_name]))

        if run_edges:
            Models.RunEdge.objects.bulk_create(run_edges)

        # Add meta to pipeline
        for kind, flag in PIPELINE_KIND_FLAGS.items():
            if kind in kinds:
                run.meta_info[flag] = True

        return run

    @staticmethod
    def _normalize_cron(cron: str) -> str:
        cron_presets = {
            "@hourly": "0 * * * *",
            "@daily": "0 0 * * *",
            "@weekly": "0 0 * * 0",
            "@monthly": "0 0 1 * *",
            "@quarterly": "0 0 1 */3 *",
            "@yearly": "0 0 1 1 *",
        }

        return cron_presets.get(cron, cron)

    @staticmethod
    def _is_schedule_done(
        num_runs: int,
        compiled_operation: V1CompiledOperation,
    ) -> bool:
        if (
            compiled_operation.schedule.max_runs
            and num_runs >= compiled_operation.schedule.max_runs
        ):
            return True
        if not compiled_operation.schedule.end_at:
            return False
        return now() >= compiled_operation.schedule.end_at

    @staticmethod
    def _get_next_from_interval(
        frequency: timedelta, start_at: datetime, last_start_at: datetime
    ) -> datetime:
        num_skips = 0
        if last_start_at:
            num_skips = (
                last_start_at - start_at
            ).total_seconds() / frequency.total_seconds()

        # if the last_start_at date is before the start date, we jump to the start date
        if num_skips < 0:
            num_skips = 0
        # if the `last_start_at` date falls exactly on an interval, jump to the next interval
        elif int(num_skips) == num_skips:
            num_skips += 1
        # otherwise jump to the next integer interval
        else:
            num_skips = int(num_skips + 1)

        interval = frequency * num_skips

        return start_at + interval

    @classmethod
    def _get_next_from_cron(
        cls, cron: str, start_at: datetime, last_start_at: datetime
    ) -> datetime:
        cron = cls._normalize_cron(cron)
        cron = croniter(cron, last_start_at or start_at)
        return cron.get_next(datetime)

    @staticmethod
    def _get_schedule_since(run: BaseRun) -> Optional[datetime]:
        resumed = run.get_last_condition(V1Statuses.RESUMING)
        if resumed:
            return V1StatusCondition.get_last_update_time(
                resumed.get("last_transition_time")
            )
        return run.created_at if run.is_clone else None

    @classmethod
    def _get_next(
        cls,
        run: BaseRun,
        compiled_operation: V1CompiledOperation,
        last_start_at: Optional[datetime],
    ) -> datetime:
        start_at = compiled_operation.schedule.start_at
        if compiled_operation.has_datetime_schedule:
            return start_at

        since = cls._get_schedule_since(run)
        if not last_start_at and start_at and (not since or since <= start_at):
            return start_at

        start_at = start_at or run.created_at
        # Skip slots missed while stopped, but catch up if the worker was late.
        if since and (not last_start_at or since > last_start_at):
            last_start_at = since
        if compiled_operation.has_interval_schedule:
            return cls._get_next_from_interval(
                frequency=compiled_operation.schedule.frequency,
                start_at=start_at,
                last_start_at=last_start_at,
            )
        elif compiled_operation.has_cron_schedule:
            return cls._get_next_from_cron(
                cron=compiled_operation.schedule.cron,
                start_at=start_at,
                last_start_at=last_start_at,
            )
        else:
            raise ValueError(
                "I should not be here, schedule not handled {}".format(
                    compiled_operation.schedule.kind
                )
            )

    @classmethod
    def _create_operation_schedule(
        cls,
        run: BaseRun,
        compiled_operation: V1CompiledOperation,
    ) -> bool:
        # Archived runs used their slot, runs cancelled by a schedule's stop didn't.
        runs = Models.Run.all.filter(pipeline_id=run.id)
        if run.is_resume:
            stopped = runs.filter(
                status=V1Statuses.STOPPED, started_at__isnull=True
            ).only("status_conditions")
            cancelled = [
                child.id
                for child in stopped
                if child.get_last_condition().get("reason") == "PipelineStopping"
            ]
            runs = runs.exclude(id__in=cancelled)
        used = runs.aggregate(count=Count("id"), last_start_at=Max("schedule_at"))
        success_condition = V1StatusCondition.get_condition(
            type=V1Statuses.SUCCEEDED,
            status="True",
            reason="PolyaxonScheduleFinished",
            message="Schedule finished.",
        )
        if cls._is_schedule_done(
            compiled_operation=compiled_operation, num_runs=used["count"]
        ):
            new_run_status(run=run, condition=success_condition)
            return False

        start_at = cls._get_next(run, compiled_operation, used["last_start_at"])
        if (
            compiled_operation.schedule.end_at
            and start_at > compiled_operation.schedule.end_at
        ):
            new_run_status(run=run, condition=success_condition)
            return False

        op_spec = get_op_from_schedule(
            content=run.raw_content,
            compiled_operation=compiled_operation,
        )
        if (run.meta_info or {}).get(META_ALLOW_FAILURE) is True:
            op_spec.allow_failure = True
        schedule_run = operations.init_run(
            project_id=run.project_id,
            user_id=run.user_id,
            pipeline_id=run.id,
            name=run.name,
            description=run.description,
            tags=run.tags,
            readme=run.readme,
            managed_by=run.managed_by,
            op_spec=op_spec,
            schedule_at=start_at,
            supported_owners={run.project.owner.name},
            component_state=run.component_state,
        ).instance
        cls._set_pipeline_run_pending_logic(current_run=schedule_run, parent_run=run)
        # Create batch runs to avoid sending any signal yet
        Models.Run.objects.bulk_create([schedule_run])
        return True

    @staticmethod
    def _get_pipeline_override(compiled_operation: V1CompiledOperation) -> Dict:
        # The settings a DAG passes to its runs
        run_config = compiled_operation.run  # type: V1Dag
        pipeline_override = {"patchStrategy": PatchStrategy.PRE_MERGE}
        if compiled_operation.cache:
            pipeline_override["cache"] = compiled_operation.cache.to_dict()
        run_patch = {}
        if run_config.environment:
            run_patch["environment"] = run_config.environment.to_dict()
        if run_config.kubernetes:
            run_patch["kubernetes"] = run_config.kubernetes.to_dict()
        if run_config.connections:
            run_patch["connections"] = run_config.connections
        if run_config.volumes:
            run_patch["volumes"] = run_config.swagger_to_dict(run_config.volumes)
        if run_patch:
            pipeline_override["runPatch"] = run_patch
        if compiled_operation.termination:
            pipeline_override["termination"] = compiled_operation.termination.to_dict()
        if compiled_operation.plugins:
            pipeline_override["plugins"] = compiled_operation.plugins.to_dict()
        if compiled_operation.queue:
            pipeline_override["queue"] = compiled_operation.queue
        return pipeline_override

    @staticmethod
    def _read_pipeline_spec(run: BaseRun) -> V1CompiledOperation:
        # Without its ops' and components' specs, or its matrix: each op of a large
        # DAG, and each trial of a large matrix, reads it
        content = orjson_loads(run.content)
        content.pop("matrix", None)
        content["run"].pop("operations", None)
        content["run"].pop("components", None)
        return CompiledOperationSpecification.read(content)

    @classmethod
    def _get_code_source(
        cls, pipeline: BaseRun, pipeline_spec: Optional[V1CompiledOperation] = None
    ) -> Tuple[BaseRun, List[V1Mount]]:
        # A pipeline's code is uploaded once, by the run that owns it: a local
        # call on its first remote call, a run calling from its pod when it started
        if pipeline.controller_id:
            pipeline, pipeline_spec = pipeline.controller, None
        pipeline_spec = pipeline_spec or cls._read_pipeline_spec(pipeline)
        return pipeline, pipeline_spec.get_resolved_mount()

    @staticmethod
    def _pass_down_uploaded_artifacts(run: BaseRun, mounts: List[V1Mount]) -> Dict:
        meta_info = {}
        if META_UPLOAD_ARTIFACTS in run.meta_info:
            meta_info[META_UPLOAD_ARTIFACTS] = run.meta_info[META_UPLOAD_ARTIFACTS]
        # The whole run is copied, so mounts without a destination pass down too
        if meta_info or mounts:
            meta_info[META_COPY_ARTIFACTS] = V1ArtifactsType(
                dirs=[run.uuid.hex]
            ).to_dict()
        return meta_info

    @staticmethod
    def _get_call_upload_paths(source: BaseRun, mounts: List[V1Mount]) -> List:
        # A calling run's folder also holds its tracking files: its runs copy its
        # upload, as its mounts placed it. Empty if part of it went to the root,
        # among them: then they copy the whole folder
        root = PurePosixPath(source.uuid.hex)
        if source.is_local_call:
            # All of its upload, under `source/`, as a bare mount copies it
            if not mounts:
                return []
            artifacts_path = ctx_paths.get_run_artifacts_path()
            return [[str(root / LOCAL_UPLOAD_ROOT), "{}/".format(artifacts_path)]]
        if not source.is_executable_dag:
            return []
        if META_UPLOAD_ARTIFACTS in source.meta_info:
            upload_to = source.meta_info[META_UPLOAD_ARTIFACTS]
            mounts = mounts + [V1Mount(path_from=".", path_to=upload_to)]
        uploads = [m.get_upload_path(m.path_from or ".") for m in mounts]
        if any(u is None or not u.parts for u in uploads):
            return []
        return [
            [str(root / u), "{}/".format(ctx_paths.get_run_artifacts_path(u))]
            for u in uploads
        ]

    def _pass_down_mounts(self, source: BaseRun, source_mounts: List[V1Mount]) -> Dict:
        # A built run's upload went to its builder, not to its own folder
        if META_DESTINATION_IMAGE in source.meta_info:
            raise PolyaxonCompilerError(
                "`{}` has `mount`, but `{}` runs in an image built from its code, "
                "whose upload only its builder holds: put `{}`'s code in its "
                "image.".format(self.run.name, source.name, self.run.name)
            )
        # A local call uploads under `source/`, away from its tracking files
        root = PurePosixPath(source.uuid.hex)
        if source.is_local_call:
            root = root / LOCAL_UPLOAD_ROOT
        # Each mount picks its file or folder from the pipeline's upload;
        # `polyaxon run -u` uploads the folder it starts in
        if META_UPLOAD_ARTIFACTS in source.meta_info:
            upload_to = source.meta_info[META_UPLOAD_ARTIFACTS]
            source_mounts = source_mounts + [V1Mount(path_from=".", path_to=upload_to)]
        # A folder's upload skips `.polyaxonignore` matches and symlinks that a
        # deeper mount can still upload: the deepest upload holding a path wins
        source_mounts = sorted(
            source_mounts,
            key=lambda m: len(PurePosixPath(m.path_from or ".").parts),
            reverse=True,
        )
        paths = []
        for mount in self.compiled_operation.get_resolved_mount():
            # As its own upload does, a mount without `from` uploads `.`
            path_from = mount.path_from or "."
            run_path = mount.get_upload_path(path_from)
            if run_path is None:
                raise PolyaxonCompilerError(
                    "`{}` mounts `{}` to `{}`, outside its folder.".format(
                        self.run.name, path_from, mount.path_to
                    )
                )
            upload_path = next(
                filter(None, (m.get_upload_path(path_from) for m in source_mounts)),
                None,
            )
            if upload_path is None:
                raise PolyaxonCompilerError(
                    "`{}` mounts `{}`, which `{}` didn't upload: add it to `{}`'s "
                    "mount, with the same path.".format(
                        self.run.name, path_from, source.name, source.name
                    )
                )
            # A destination ending in "/" keeps a file's name, as its own upload would
            destination = ctx_paths.get_run_artifacts_path(run_path)
            paths.append(
                [
                    str(root / upload_path),
                    "{}/".format(destination),
                ]
            )
        # Picking the upload's root, as a bare mount does, copies all of it: first,
        # so the run's other mounts land over it
        paths.sort(key=lambda pair: pair[0] != str(root))
        return {"runPatch": {"init": [V1Init.model_construct(paths=paths).to_dict()]}}

    @staticmethod
    def _set_pipeline_run_pending_logic(current_run: BaseRun, parent_run: BaseRun):
        # Add approval for manually managed runs in pipelines
        if current_run.pending is None and parent_run.managed_by == ManagedBy.CLI:
            current_run.pending = V1RunPending.APPROVAL

    @classmethod
    def _get_username(cls, run: BaseRun) -> Optional[str]:
        return None

    @classmethod
    def _get_runs_from_ops(
        cls,
        run: BaseRun,
        compiled_operation: V1CompiledOperation,
        suggestions: List[Dict],
        iteration: Optional[int] = None,
    ) -> List[BaseRun]:
        ops = get_ops_from_suggestions(
            content=run.raw_content,
            compiled_operation=compiled_operation,
            suggestions=suggestions,
        )

        # Without a matrix, children keep the parent's name
        name_suffix = getattr(compiled_operation.matrix, "name_suffix", "")
        allow_failure = (run.meta_info or {}).get(META_ALLOW_FAILURE) is True
        project = run.project
        username = cls._get_username(run)
        date_now = now()
        component_state = None
        for index, op_spec in enumerate(ops):
            # Direct files include each child's params in their component state.
            if not component_state or op_spec.component is None:
                component_state = get_component_version_state(
                    op_spec.component or op_spec
                )
            run_uuid = uuid.uuid4()
            op_run = operations.init_run(
                project_id=run.project_id,
                user_id=run.user_id,
                owner_name=project.owner.name,
                project_name=project.name,
                project_uuid=project.uuid.hex,
                username=username,
                run_uuid=run_uuid,
                # Trials get a short id unless the matrix sets a suffix
                name_suffix=run_uuid.hex[:8] if name_suffix is None else name_suffix,
                pipeline_id=run.id,
                name=run.name,
                description=run.description,
                tags=run.tags,
                readme=run.readme,
                managed_by=run.managed_by,
                op_spec=op_spec,
                controller_id=run.controller_id or run.id,
                iteration=iteration,
                supported_owners={run.project.owner.name},
                component_state=component_state,
            ).instance
            op_run.uuid = run_uuid.hex
            # Add milliseconds based on position to preserve order
            op_run.created_at = date_now + timedelta(milliseconds=index)
            op_run.updated_at = date_now + timedelta(milliseconds=index)
            if allow_failure:
                op_run.meta_info[META_ALLOW_FAILURE] = True
            cls._set_pipeline_run_pending_logic(current_run=op_run, parent_run=run)
            yield op_run

    @classmethod
    def _create_mapping_matrix(
        cls, run: BaseRun, compiled_operation: V1CompiledOperation
    ):
        suggestions = MappingManager(compiled_operation.matrix).get_suggestions()
        runs = cls._get_runs_from_ops(
            run=run, compiled_operation=compiled_operation, suggestions=suggestions
        )
        # Create batch runs
        bulk_create_runs(runs)

    @classmethod
    def _create_grid_matrix(cls, run: BaseRun, compiled_operation: V1CompiledOperation):
        suggestions = GridSearchManager(compiled_operation.matrix).get_suggestions()
        runs = cls._get_runs_from_ops(
            run=run, compiled_operation=compiled_operation, suggestions=suggestions
        )
        # Create batch runs
        bulk_create_runs(runs)

    @classmethod
    def _create_random_matrix(
        cls, run: BaseRun, compiled_operation: V1CompiledOperation
    ):
        suggestions = RandomSearchManager(compiled_operation.matrix).get_suggestions()
        runs = cls._get_runs_from_ops(
            run=run, compiled_operation=compiled_operation, suggestions=suggestions
        )
        # Create batch runs
        bulk_create_runs(runs)

    @classmethod
    def _create_operation_matrix(
        cls, run: BaseRun, compiled_operation: V1CompiledOperation
    ) -> None:
        if compiled_operation.has_random_search_matrix:
            cls._create_random_matrix(run=run, compiled_operation=compiled_operation)
        elif compiled_operation.has_grid_search_matrix:
            cls._create_grid_matrix(run=run, compiled_operation=compiled_operation)
        elif compiled_operation.has_mapping_matrix:
            cls._create_mapping_matrix(run=run, compiled_operation=compiled_operation)

    @staticmethod
    def _get_pipeline_join(
        pipeline: str,
        metric: V1OptimizationMetric,
        limit: int = 1000,
        additional_filters: Optional[str] = None,
    ):
        query = "pipeline:{}, metrics.{}:~nil, status: {}".format(
            pipeline, metric.name, V1Statuses.SUCCEEDED
        )
        if additional_filters:
            query = "{}, {}".format(query, additional_filters)

        return V1Join.model_construct(
            query=query,
            sort=metric.get_for_sort(),
            limit=limit,
            params={
                "configs": V1JoinParam.model_construct(value="inputs"),
                "metrics": V1JoinParam.model_construct(
                    value="outputs.{}".format(metric.name)
                ),
            },
        )

    @classmethod
    def _create_iteration_matrix(
        cls,
        run: BaseRun,
        suggestions: List[Dict],
        iteration: int,
        compiled_operation: V1CompiledOperation,
    ) -> Optional[List[int]]:
        runs = cls._get_runs_from_ops(
            run=run,
            compiled_operation=compiled_operation,
            suggestions=suggestions,
            iteration=iteration,
        )
        # Create batch runs
        if runs:
            runs = Models.Run.objects.bulk_create(runs)
            return [r.id for r in runs]
        else:
            condition = V1StatusCondition.get_condition(
                type=V1Statuses.SUCCEEDED,
                status="True",
                reason="SchedulerEmptySuggestions",
                message="Iteration algorithm received an empty suggestion list.",
            )
            new_run_status(run=run, condition=condition)
            return False

    def _reset_unfinished_runs(self):
        """Puts the unfinished runs of a resumed pipeline back to waiting."""
        runs = get_runs_to_resume(self.run)
        fields = ["content", "params", "pending", "state"]
        for run, has_new_inputs in runs.items():
            if not LifeCycle.is_done(run.status) and run.status != V1Statuses.CREATED:
                raise PolyaxonCompilerError(
                    f"Cannot resume the pipeline while {run.name} is active."
                )
            if has_new_inputs and not run.has_workload and run.pipeline_runs.exists():
                raise PolyaxonCompilerError(
                    f"Cannot resume {run.name}, it already created its runs. "
                    "Use restart instead."
                )
            is_built = (run.meta_info or {}).get(META_DESTINATION_IMAGE)
            compiled_operation, instance, _ = operations.init_run(
                project_id=run.project_id,
                user_id=run.user_id,
                name=run.name,
                op_spec=run.raw_content,
                component_state=run.component_state,
                cloning_kind=V1CloningKind.RESTART if is_built else None,
                dag_run=self.run if self.run.is_dag else None,
                dag_spec=self.compiled_operation,
            )
            self._set_pipeline_run_pending_logic(
                current_run=instance, parent_run=self.run
            )
            for field in fields:
                setattr(run, field, getattr(instance, field))
            if compiled_operation.outputs:  # Same as `resolve_io`
                run.outputs = None
            if run.cloning_kind == V1CloningKind.CACHE:
                run.original_id = run.cloning_kind = None

        # The next compile adds these edges again, now they would count in the trigger
        Models.RunEdge.objects.filter(
            kind__in=[V1RunEdgeKind.BUILD, V1RunEdgeKind.JOIN, V1RunEdgeKind.RUN],
            downstream__in=runs,
        ).delete()
        condition = V1StatusCondition.get_condition(
            type=V1Statuses.CREATED, status=True, reason="PipelineResume"
        )
        fields += ["outputs", "original_id", "cloning_kind"]
        runs = list(runs)
        for i in range(0, len(runs), 100):
            bulk_new_run_status(runs[i : i + 100], condition, fields)

    @transaction.atomic
    def _apply_pipeline_contexts(self):
        if self.compiled_operation.schedule:
            # `runs_start` creates its first run.
            return self.compiled_operation
        if self.run.has_pipeline and self.run.pipeline_runs.exists():
            # A tuning sweep goes on with new runs
            if self.run.runtime not in V1MatrixKind.iteration_values():
                self._reset_unfinished_runs()
            return self.compiled_operation
        if self.compiled_operation.matrix:
            self._create_operation_matrix(
                run=self.run, compiled_operation=self.compiled_operation
            )
        elif self.compiled_operation.is_dag_run:
            self.run = self._create_operation_dag(
                run=self.run, compiled_operation=self.compiled_operation
            )
        return self.compiled_operation

    @staticmethod
    def _get_cache_query(
        run, filters: Optional[Dict] = None, excludes: Optional[Dict] = None
    ):
        kinds = {run.kind}
        if run.runtime in run.CALL_RUNTIMES:
            # A job or service is the same workload after its first call made it a DAG
            kinds = {run.runtime, V1RunKind.DAG}
        queryset = Models.Run.objects.filter(
            state=run.state, kind__in=kinds, runtime=run.runtime
        ).exclude(id=run.id)
        # A cache hit never ran, its results belong to another run
        queryset = queryset.exclude(cloning_kind=V1CloningKind.CACHE)
        if filters:
            queryset = queryset.filter(**filters)
        if excludes:
            queryset = queryset.exclude(**excludes)

        return (
            queryset.order_by("created_at")
            .only("id", "status", "finished_at", "outputs")
            .last()
        )

    @classmethod
    def _is_cache_hit(
        cls, run: BaseRun, compiled_operation: V1CompiledOperation
    ) -> bool:
        # Check if the run was approved to be scheduled
        if run.original_id and run.cloning_kind == V1CloningKind.CACHE:
            run.cloning_kind = None
            run.original_id = None
            run.pending = None
            run.save(
                update_fields=["original_id", "cloning_kind", "updated_at", "pending"]
            )
            return False
        # Expand pipelines so each child checks its own inputs and cache policy.
        # A job or service promoted to a DAG still runs its own workload.
        if run.has_pipeline and not run.has_workload:
            return False
        # A run reuses results only when its spec enables the cache; a DAG's
        # or a matrix's `cache` passes down to its runs
        if not compiled_operation.cache or not compiled_operation.cache.is_enabled:
            return False
        # A pipeline restarted from an op already kept what it can reuse
        top = run.pipeline and (run.pipeline.controller or run.pipeline)
        if (
            top
            and top.cloning_kind == V1CloningKind.RESTART
            and (top.meta_info or {}).get(META_FROM_OP)
        ):
            return False
        # Cache is disabled by default for cloned ops
        if run.original_id:
            return False
        # User did not define a state to check
        if not run.state:
            return False

        cached = cls._get_cache_query(
            run,
            filters={
                "status__in": {
                    V1Statuses.PROCESSING,
                    V1Statuses.SCHEDULED,
                    V1Statuses.STARTING,
                    V1Statuses.RUNNING,
                    V1Statuses.SUCCEEDED,
                }
            },
        )

        # Not cached check all runs from the same queue
        if not cached:
            cached = cls._get_cache_query(
                run,
                excludes={
                    "status__in": {
                        V1Statuses.FAILED,
                        V1Statuses.SKIPPED,
                        V1Statuses.UPSTREAM_FAILED,
                        V1Statuses.STOPPED,
                    }
                },
            )

        # No cache found
        if not cached:
            return False

        # Check if cache has expired
        if (
            compiled_operation.cache
            and compiled_operation.cache.ttl is not None
            and cached.finished_at
        ):
            if (
                now() - cached.finished_at
            ).total_seconds() >= compiled_operation.cache.ttl:
                return False

        # Check if cache has a stopping triggered
        if LifeCycle.is_stopping(cached.status):
            return False

        # Cache finished but not successfully
        if LifeCycle.is_done(cached.status) and not LifeCycle.succeeded(cached.status):
            return False

        # Use cache
        run.original_id = cached.id
        run.cloning_kind = V1CloningKind.CACHE
        if LifeCycle.succeeded(cached.status):
            run.outputs = cached.outputs
            condition = V1StatusCondition.get_condition(
                type=V1Statuses.SUCCEEDED,
                status="True",
                reason="CacheHit",
                message="Run is using cached results",
            )
            new_run_status(
                run=run,
                condition=condition,
                additional_fields=["original_id", "cloning_kind", "outputs"],
            )
        else:
            run.pending = V1RunPending.CACHE
            run.save(
                update_fields=["original_id", "cloning_kind", "updated_at", "pending"]
            )
        return True

    @staticmethod
    def _validation_conditions(
        run: BaseRun,
        conditions: Any = None,
    ) -> bool:
        if conditions is None:
            return True

        try:
            conditions = to_bool(conditions)
        except Exception as e:
            raise PolyaxonCompilerError(
                "Received a wrong expression for the key: conditions. "
                "The expression could be evaluated to a boolean value. "
                "Condition: {}. Error: {}".format(conditions, e)
            )

        if conditions:
            return True

        condition = V1StatusCondition.get_condition(
            type=V1Statuses.SKIPPED,
            status="True",
            reason="ConditionsCheckFailed",
            message="The 'conditions' field was evaluated to False.",
        )
        new_run_status(run=run, condition=condition)
        return False

    @staticmethod
    def _validation_hook_conditions(
        hook_index: int,
        conditions: Any = None,
    ) -> bool:
        if conditions is None:
            return True

        try:
            conditions = to_bool(conditions)
        except Exception as e:
            raise PolyaxonCompilerError(
                "Hook `{}` received a wrong expression for the key: conditions. "
                "The expression could be evaluated to a boolean value. "
                "Condition: {}. Error: {}".format(hook_index, conditions, e)
            )

        return conditions

    def _should_skip_runtime_resolution(self):
        # Check conditions
        if not self._validation_conditions(
            run=self.run, conditions=self.compiled_operation.conditions
        ):
            return True
        # Check cache
        return self._is_cache_hit(
            run=self.run, compiled_operation=self.compiled_operation
        )

    def _filter_readable_sources(self, queryset: QuerySet) -> QuerySet:
        return queryset

    def _get_project_version_refs(
        self,
        names: Union[List[str], Set[str]],
        kind: V1ProjectVersionKind,
    ) -> List[BaseProjectVersion]:
        names = set(names)
        entities = []
        query = []
        for name in names:
            try:
                owner, entity_namespace, version = get_versioned_entity_info(
                    entity=name,
                    entity_name="{} version".format(kind),
                    default_owner=self.owner_name,
                )
                entities.append((owner, entity_namespace, version))
                query.append(
                    Q(
                        project__owner__name=owner,
                        project__name=entity_namespace,
                        name=version,
                    )
                    if settings.HAS_ORG_MANAGEMENT
                    else Q(
                        project__name=entity_namespace,
                        name=version,
                    )
                )
            except Exception as e:
                raise AccessNotFound(
                    "A {} version reference was provided "
                    "but could not be parsed correctly: `{}`. "
                    "Error: {}".format(kind, name, e)
                )
        versions = Models.ProjectVersion.objects.filter(kind=kind)
        if settings.HAS_ORG_MANAGEMENT:
            versions = versions.filter(project__owner__name=self.owner_name)
        versions = self._filter_readable_sources(versions)
        versions = versions.filter(reduce(or_, query))
        additional_fields = ()
        if settings.HAS_ORG_MANAGEMENT:
            versions.select_related("connection")
            additional_fields = (
                "connection_id",
                "connection__name",
            )
        versions = (
            versions.prefetch_related("lineage", "lineage__artifact")
            .annotate(lineage_count=Count("lineage"))
            .filter(lineage_count__gt=0)
        )
        versions = versions.only(
            "id",
            "project_id",
            "lineage__id",
            "lineage__artifact__id",
            "lineage__artifact__name",
            "lineage__artifact__path",
            "lineage__artifact__kind",
            "run_id",
            "run__uuid",
            *additional_fields,
        )
        ids = {v.id for v in versions}
        # connection_ids = {v.connection_id for v in versions}
        # project_ids = {
        #     v.project_id for v in versions if v.project_id != project_settings.id
        # }
        if len(ids) != len(names):
            raise AccessNotFound(
                "Some {} version refs were provided "
                "but were not found or are not accessible: `{}`. "
                "Please check that they exist and that your permissions "
                "and the project restrictions allow access to them.".format(kind, names)
            )

        # if (
        #     project_ids
        #     and project_settings
        #     and project_settings.projects.exists()
        #     and project_settings.projects.filter(id__in=project_ids).count()
        #     != len(project_ids)
        # ):
        #     raise AccessNotAuthorized(
        #         "Some {} versions were provided but are not authorised on this project.".format(
        #             kind
        #         )
        #     )
        # if (
        #     connection_ids
        #     and project_settings
        #     and project_settings.connections.exists()
        #     and project_settings.connections.filter(id__in=connection_ids).count()
        #     != len(connection_ids)
        # ):
        #     raise AccessNotAuthorized(
        #         "Some {} versions were provided but they are stored on connections not authorised on this project.".format(
        #             kind
        #         )
        #     )
        return versions

    def _get_project_version_paths(
        self,
        version_names: Set[str],
        kind: V1ProjectVersionKind,
    ) -> Tuple[List[V1Init], Set[str]]:
        refs = self._get_project_version_refs(
            names=version_names,
            kind=kind,
        )

        init = []
        connections = set([])
        for r in refs:
            connection_name = r.connection.name if getattr(r, "connection_id") else None
            if connection_name:
                connections.add(connection_name)
            paths = get_run_lineage_paths(
                r.run.uuid.hex,
                r.lineage.values_list("artifact__path", flat=True),
            )
            if paths:
                init.append(
                    V1Init.model_construct(
                        connection=connection_name,
                        paths=paths,
                    )
                )
        return init, connections

    def _get_run_refs(
        self,
        names: Union[List[str], Set[str]],
    ) -> List[List[str]]:
        names = set(names)
        entities = []
        query = []
        lineages_by_run = {}
        for name in names:
            try:
                owner, entity_namespace, lineage = get_versioned_entity_info(
                    entity=name,
                    entity_name="lineage",
                    default_owner=self.owner_name,
                )
                entities.append((owner, entity_namespace, lineage))
                if entity_namespace not in lineages_by_run:
                    lineages_by_run[entity_namespace] = []
                lineages_by_run[entity_namespace].append(lineage)
                query.append(
                    Q(
                        project__owner__name=owner,
                        uuid=entity_namespace,
                    )
                    if settings.HAS_ORG_MANAGEMENT
                    else Q(uuid=entity_namespace)
                )
            except Exception as e:
                raise AccessNotFound(
                    "A lineage reference was provided "
                    "but could not be parsed correctly: `{}`. "
                    "Error: {}".format(name, e)
                )
        runs = Models.Run.objects.all()
        if settings.HAS_ORG_MANAGEMENT:
            runs = runs.filter(project__owner__name=self.owner_name)
        runs = self._filter_readable_sources(runs)
        runs = (
            runs.filter(reduce(or_, query))
            .prefetch_related("artifacts")
            .annotate(artifacts_count=Count("artifacts"))
            .filter(artifacts_count__gt=0)
        )
        runs = runs.only(
            "id",
            "uuid",
            "project_id",
            "artifacts__id",
            "artifacts__name",
            "artifacts__path",
            "artifacts__kind",
        )
        ids = {v.id for v in runs}
        # connection_ids = {v.connection_id for v in versions}
        # project_ids = {
        #     v.project_id for v in versions if v.project_id != project_settings.id
        # }
        lineage_runs = list(lineages_by_run.keys())
        if len(ids) != len(lineage_runs):
            raise AccessNotFound(
                "Some lineage refs were provided "
                "but were not found or are not accessible. "
                "Please check that the runs `{}` exist and that your permissions "
                "and the project restrictions allow access to them.".format(
                    lineage_runs
                )
            )

        # if (
        #     project_ids
        #     and project_settings
        #     and project_settings.projects.exists()
        #     and project_settings.projects.filter(id__in=project_ids).count()
        #     != len(project_ids)
        # ):
        #     raise AccessNotAuthorized(
        #         "Some {} versions were provided but are not authorised on this project.".format(
        #             kind
        #         )
        #     )
        # if (
        #     connection_ids
        #     and project_settings
        #     and project_settings.connections.exists()
        #     and project_settings.connections.filter(id__in=connection_ids).count()
        #     != len(connection_ids)
        # ):
        #     raise AccessNotAuthorized(
        #         "Some {} versions were provided but they are stored on connections not authorised on this project.".format(
        #             kind
        #         )
        #     )
        return [
            get_run_lineage_paths(
                r.uuid.hex,
                r.artifacts.filter(name__in=lineages_by_run[r.uuid.hex]).values_list(
                    "path", flat=True
                ),
            )
            for r in runs
        ]

    def _get_lineage_init_paths(self) -> Tuple[List[V1Init], Set[str]]:
        lineage_names = CompiledOperationSpecification.get_init_lineage_refs(
            config=self.compiled_operation,
        )
        if not lineage_names:
            return [], set([])

        refs = self._get_run_refs(names=lineage_names)

        init = []
        connections = set([])
        for r in refs:
            # connection_name = r.connection.name if r.connection_id else None
            # if connection_name:
            #     connections.add(connection_name)
            if r:
                init.append(
                    V1Init.model_construct(
                        # connection=connection_name,
                        paths=r,
                    )
                )
        return init, connections

    def _get_model_version_paths(
        self,
    ) -> Tuple[List[V1Init], Set[str]]:
        version_names = CompiledOperationSpecification.get_init_model_refs(
            config=self.compiled_operation,
        )
        if not version_names:
            return [], set([])

        return self._get_project_version_paths(
            version_names=version_names,
            kind=V1ProjectVersionKind.MODEL,
        )

    def _get_artifact_version_paths(self) -> Tuple[List[V1Init], Set[str]]:
        version_names = CompiledOperationSpecification.get_init_artifact_refs(
            config=self.compiled_operation,
        )
        if not version_names:
            return [], set([])

        return self._get_project_version_paths(
            version_names=version_names,
            kind=V1ProjectVersionKind.ARTIFACT,
        )

    def resolve_init_refs(self):
        m_init, _ = self._get_model_version_paths()
        a_init, _ = self._get_artifact_version_paths()
        l_init, _ = self._get_lineage_init_paths()
        init = m_init + a_init + l_init
        if not init:
            return
        init = [i.to_dict() for i in init]
        model_preset = {"runPatch": {"init": init}}

        self.compiled_operation = CompiledOperationSpecification.apply_preset(
            config=self.compiled_operation, preset=model_preset
        )

    def clean_init_refs(self):
        self.compiled_operation = (
            CompiledOperationSpecification.clean_init_version_refs(
                self.compiled_operation
            )
        )

    def resolve_build(self):
        if not self.compiled_operation.build:
            return

        inputs = {i.name: i.value for i in self.compiled_operation.inputs or {}}
        build_instance = operations.resolve_build(
            project_id=self.run.project_id,
            user_id=self.run.user_id,
            compiled_operation=self.compiled_operation,
            inputs=inputs,
            meta_info=None,
            pending=None,
            supported_owners={self.owner_name},
        )
        # Change the pending logic to wait for the build
        self.compiled_operation.build = None
        self.run.pending = V1RunPending.BUILD
        self.run.content = self.compiled_operation.to_json()
        self.run.save(update_fields=["content", "updated_at", "pending"])

        operations.save_build_relation(
            operations.OperationInitSpec(
                compiled_operation=None,
                instance=self.run,
                related_instance=build_instance,
            )
        )
        return self.compiled_operation

    def apply_hooks_contexts(self):
        contexts = self._resolve_contexts()
        return CompiledOperationSpecification.apply_hooks_contexts(
            self.compiled_operation, contexts=contexts
        )

    def resolve_hooks(self) -> List[V1Operation]:
        self.resolve_agent_environment()
        hooks = self.apply_hooks_contexts()
        ops = []
        contexts = dict(
            name=self.run.name,
            uuid=self.run.uuid.hex,
            kind=self.run.kind,
            status=self.run.status,
            runtime=self.run.runtime,
            wait_time=self.run.wait_time,
            duration=self.run.duration,
            inputs=self.run.inputs,
            outputs=self.run.outputs,
            condition=self.run.get_last_condition(),
        )
        for i, hook in enumerate(hooks):
            if hook.check_trigger_for_status(
                status=self.run.status
            ) and self._validation_hook_conditions(
                hook_index=i, conditions=hook.conditions
            ):
                ops.append(
                    V1Operation.from_hook(
                        hook,
                        contexts=contexts,
                    ),
                )
        return ops
