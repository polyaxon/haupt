from collections import namedtuple
from datetime import datetime
from typing import Dict, List, Optional, Set, Tuple, Union
import uuid

from django.conf import settings
from django.utils.timezone import now

from clipped.utils.enums import get_enum_value
from clipped.utils.lists import to_list
from clipped.utils.names import generate_name
from clipped.utils.strings import is_template_ref
from haupt.common.service_interface import Service
from haupt.db.abstracts.runs import BaseRun
from haupt.db.defs import Models
from haupt.db.managers.flows import get_runs_to_resume
from haupt.db.managers.runs import PIPELINE_KIND_FLAGS
from haupt.db.managers.statuses import new_run_status
from polyaxon._compiler.contexts import resolve_globals_contexts
from polyaxon._constants.metadata import (
    META_ALLOW_FAILURE,
    META_COPY_ARTIFACTS,
    META_DESTINATION_IMAGE,
    META_FROM_OP,
    META_HAS_HOOKS,
    META_HAS_MATRICES,
    META_ITERATION,
    META_RECOMPILE,
    META_UPLOAD_ARTIFACTS,
)
from polyaxon._contexts import (
    keys as ctx_keys,
    paths as ctx_paths,
    refs as ctx_refs,
    sections as ctx_sections,
)
from polyaxon._flow.polyaxonfile import V1Polyaxonfile
from polyaxon._polyaxonfile import (
    CompiledOperationSpecification,
    OperationSpecification,
)
from polyaxon._polyaxonfile.specs import compose_polyaxonfile, read_polyaxonfile
from polyaxon._polyaxonfile.specs.libs.engine import (
    render_name_suffix,
    render_name_template,
)
from polyaxon._schemas.types import V1ArtifactsType
from polyaxon._utils.fqn_utils import get_project_instance, get_run_instance
from polyaxon.exceptions import PolyaxonSchemaError
from polyaxon.schemas import (
    LifeCycle,
    ManagedBy,
    V1CloningKind,
    V1CompiledOperation,
    V1MatrixKind,
    V1Operation,
    V1Param,
    V1RunEdgeKind,
    V1RunKind,
    V1RunPending,
    V1ScheduleKind,
    V1StatusCondition,
    V1Statuses,
    ops_params,
)


class OperationInitSpec(
    namedtuple(
        "OperationInitSpec",
        "compiled_operation instance related_instance",
    )
):
    def update(self, compiled_operation=None, instance=None, related_instance=None):
        compiled_operation = compiled_operation or self.compiled_operation
        instance = instance or self.instance
        related_instance = related_instance or self.related_instance
        return OperationInitSpec(compiled_operation, instance, related_instance)


class OperationsService(Service):
    SUPPORTS_OP_BUILD = True
    DEFAULT_KINDS = V1RunKind.to_set() | V1MatrixKind.to_set() | V1ScheduleKind.to_set()

    __all__ = (
        "supports_kind",
        "init_run",
        "init_and_save_run",
        "resolve_build",
        "save_build_relation",
        "resume_run",
        "restart_run",
        "copy_run",
    )

    @staticmethod
    def set_spec(
        spec: Union[str, Dict, V1Polyaxonfile],
        user_id: Optional[int] = None,
        **kwargs,
    ) -> Tuple[V1Polyaxonfile, Dict]:
        if not isinstance(spec, V1Polyaxonfile):
            try:
                spec = read_polyaxonfile(spec)
            except Exception as e:
                raise PolyaxonSchemaError(str(e)) from e
        return spec, kwargs

    @staticmethod
    def _get_dag_globals(run: BaseRun) -> Dict:
        owner_name, project_name = run.project.owner.name, run.project.name
        run_uuid = run.uuid.hex
        return {
            ctx_keys.UUID: run_uuid,
            ctx_keys.NAME: run.name,
            ctx_keys.STATUS: run.status,
            ctx_keys.CONDITION: run.get_last_condition(),
            ctx_keys.OWNER_NAME: owner_name,
            ctx_keys.PROJECT_UUID: run.project.uuid.hex,
            ctx_keys.PROJECT_NAME: project_name,
            ctx_keys.PROJECT_UNIQUE_NAME: get_project_instance(
                owner_name, project_name
            ),
            ctx_keys.RUN_INFO: get_run_instance(owner_name, project_name, run_uuid),
            ctx_keys.CONTEXT_PATH: ctx_paths.CONTEXT_ROOT,
            ctx_keys.ARTIFACTS_PATH: ctx_paths.CONTEXT_MOUNT_ARTIFACTS,
            ctx_keys.RUN_ARTIFACTS_PATH: (
                ctx_paths.CONTEXT_MOUNT_ARTIFACTS_FORMAT.format(run_uuid)
            ),
            ctx_keys.RUN_OUTPUTS_PATH: (
                ctx_paths.CONTEXT_MOUNT_RUN_OUTPUTS_FORMAT.format(run_uuid)
            ),
            ctx_keys.CREATED_AT: run.created_at,
            ctx_keys.SCHEDULE_AT: run.schedule_at,
            ctx_keys.STARTED_AT: run.started_at,
            ctx_keys.FINISHED_AT: run.finished_at,
            ctx_keys.DURATION: run.duration,
            ctx_keys.CLONING_KIND: run.cloning_kind,
        }

    @classmethod
    def _bind_dag_params(
        cls,
        op_spec: V1Polyaxonfile,
        run: BaseRun,
        compiled_operation: V1CompiledOperation,
    ):
        """Bind parent values in source layers, leaving nested DAG runtimes alone."""
        if op_spec.component is not None:
            cls._bind_dag_params(op_spec.component, run, compiled_operation)
        pipeline_params = ops_params.get_dag_params_by_names(params=op_spec.params)
        if not pipeline_params:
            return
        # Inputs take precedence over contexts with the same name.
        ios = {i.name: i for i in (compiled_operation.contexts or [])}
        ios.update({i.name: i for i in (compiled_operation.inputs or [])})
        dag_globals = None
        for pipeline_param in pipeline_params[ctx_refs.DAG_ENTITY_REF]:
            param = pipeline_param.param
            key = param.entity_value
            if key in ios:
                io = ios[key]
                bound = V1Param.model_construct(
                    value=io.value,
                    to_init=param.to_init or io.to_init,
                    connection=param.connection or io.connection,
                    context_only=param.context_only,
                )
            elif param.entity_type == ctx_sections.GLOBALS:
                # Substring match also handles uid and id.
                if key in ctx_keys.UUID:
                    key = ctx_keys.UUID
                dag_globals = dag_globals or cls._get_dag_globals(run)
                if key not in dag_globals:
                    continue
                bound = V1Param.model_construct(
                    value=dag_globals[key], context_only=param.context_only
                )
            else:
                continue
            op_spec.params[pipeline_param.name] = bound

    @staticmethod
    def get_kind(compiled_operation: V1CompiledOperation) -> Tuple[str, Optional[str]]:
        if compiled_operation.is_tf_job_run:
            return V1RunKind.JOB, V1RunKind.TFJOB
        elif compiled_operation.is_pytorch_job_run:
            return V1RunKind.JOB, V1RunKind.PYTORCHJOB
        elif compiled_operation.is_mpi_job_run:
            return V1RunKind.JOB, V1RunKind.MPIJOB
        elif compiled_operation.is_ray_cluster_run:
            return V1RunKind.SERVICE, V1RunKind.RAYCLUSTER
        elif compiled_operation.is_dask_cluster_run:
            return V1RunKind.SERVICE, V1RunKind.DASKCLUSTER
        elif compiled_operation.is_tuner_run:
            return V1RunKind.JOB, V1RunKind.TUNER
        elif compiled_operation.is_notifier_run:
            return V1RunKind.JOB, V1RunKind.NOTIFIER
        # Default case
        kind = compiled_operation.run.kind
        return kind, kind

    @classmethod
    def supports_kind(
        cls,
        kind: str,
        runtime: Optional[str],
        supported_kinds: Optional[Set[str]],
        is_managed: bool,
    ) -> bool:
        if supported_kinds is None:
            supported_kinds = cls.DEFAULT_KINDS
        error_message = (
            "You cannot create this operation. This can happen if "
            "the current project has runtime restrictions, "
            "your account has reached the allowed quota, "
            "or your plan does not support operations of kind: {}"
        )
        if kind not in supported_kinds and is_managed:
            raise ValueError(error_message.format(kind))
        if runtime and runtime not in supported_kinds and is_managed:
            raise ValueError(error_message.format(runtime))
        return True

    @classmethod
    def _finalize_meta_info(cls, meta_info: Dict, **kwargs):
        iteration = kwargs.pop(META_ITERATION, None)
        if iteration is not None:
            meta_info[META_ITERATION] = iteration
        return meta_info

    @classmethod
    def get_meta_info(
        cls,
        compiled_operation: V1CompiledOperation,
        kind: str,
        runtime: str,
        meta_info: Optional[Dict] = None,
        **kwargs,
    ) -> Tuple[str, str, Dict]:
        meta_info = meta_info or {}
        if compiled_operation.allow_failure:
            meta_info[META_ALLOW_FAILURE] = True
        else:
            meta_info.pop(META_ALLOW_FAILURE, None)
        if compiled_operation.hooks:
            meta_info[META_HAS_HOOKS] = True
        if compiled_operation.schedule:
            flag = (
                META_HAS_MATRICES
                if compiled_operation.matrix
                else PIPELINE_KIND_FLAGS.get(kind)
            )
            if flag:
                meta_info[flag] = True
            kind = V1RunKind.SCHEDULE
            runtime = compiled_operation.schedule.kind
        elif compiled_operation.matrix:
            if kind in PIPELINE_KIND_FLAGS:
                meta_info[PIPELINE_KIND_FLAGS[kind]] = True
            kind = V1RunKind.MATRIX
            runtime = compiled_operation.matrix.kind

        meta_info = cls._finalize_meta_info(meta_info=meta_info, **kwargs)
        return kind, runtime, meta_info

    @staticmethod
    def sanitize_kwargs(**kwargs):
        kwargs.pop(META_ITERATION, None)
        kwargs.pop("supported_owners", None)
        return kwargs

    def is_valid(self, compiled_operation: V1CompiledOperation):
        compiled_operation.validate_build()
        if compiled_operation.build and not self.SUPPORTS_OP_BUILD:
            raise ValueError(
                "You cannot create this operation. "
                "The build section is not supported in your plan."
            )

    def resolve_build(
        self,
        project_id: int,
        user_id: int,
        compiled_operation: V1CompiledOperation,
        inputs: Dict,
        meta_info: Optional[Dict] = None,
        pending: Optional[str] = None,
        **kwargs,
    ):
        instance = self.init_run(
            project_id=project_id,
            user_id=user_id,
            op_spec=V1Operation.from_build(compiled_operation.build, contexts=inputs),
            pending=pending,
            meta_info=meta_info,
            supported_owners=kwargs.get("supported_owners"),
        ).instance
        instance.runtime = V1RunKind.BUILDER
        return instance

    def _clone_build(self, original_run, run):
        build = (
            original_run.upstream_runs.filter(
                downstream_edges__kind=V1RunEdgeKind.BUILD
            )
            .order_by("created_at")
            .only("id")
            .last()
        )
        if not build:  # A resumed pipeline keeps the image without the link
            return
        Models.RunEdge(
            upstream_id=build.id,
            downstream_id=run.id,
            kind=V1RunEdgeKind.BUILD,
        ).save()

    @staticmethod
    def save_build_relation(run_init_spec: OperationInitSpec):
        run_init_spec.related_instance.save()
        Models.RunEdge(
            upstream_id=run_init_spec.related_instance.id,
            downstream_id=run_init_spec.instance.id,
            kind=V1RunEdgeKind.BUILD,
        ).save()

    @classmethod
    def _get_name_globals(
        cls,
        project_id: int,
        user_id: Optional[int],
        run_uuid: uuid.UUID,
        owner_name: Optional[str] = None,
        project_name: Optional[str] = None,
        project_uuid: Optional[str] = None,
        username: Optional[str] = None,
        is_independent: bool = True,
        iteration: Optional[int] = None,
        created_at: Optional[datetime] = None,
    ) -> Dict:
        """Globals for a run name; values that are not set at creation are left out."""
        if not (owner_name and project_name and project_uuid):
            projects, fields = Models.Project.objects, ["name", "uuid"]
            if settings.HAS_ORG_MANAGEMENT:
                projects = projects.select_related("owner")
                fields.append("owner__name")
            project = projects.only(*fields).get(id=project_id)
            owner_name = project.owner.name
            project_name = project.name
            project_uuid = project.uuid.hex
        run_uuid = run_uuid.hex
        contexts = resolve_globals_contexts(
            namespace=None,
            owner_name=owner_name,
            project_name=project_name,
            project_uuid=project_uuid,
            run_uuid=run_uuid,
            run_name=None,
            run_path=run_uuid,
            iteration=iteration,
            created_at=created_at or now(),
            compiled_at=None,
            is_independent=is_independent,
            username=username,
        )
        return {
            k: v for k, v in contexts[ctx_sections.GLOBALS].items() if v is not None
        }

    @staticmethod
    def _get_name_context(
        compiled_operation: V1CompiledOperation,
        params: Dict,
        name_globals: Optional[Dict] = None,
    ) -> Dict:
        param_specs = compiled_operation.validate_params(
            params=params, parse_values=True
        )
        available = set(params) | {i.name for i in compiled_operation.inputs or []}
        context = {
            spec.name: spec.param.value
            for spec in param_specs
            if spec.name in available
            and spec.param.is_literal
            and spec.param.value is not None
            and not spec.param.is_template_ref
        }
        if name_globals:
            context[ctx_sections.GLOBALS] = name_globals
        return context

    @staticmethod
    def _render_name(template: str, context: Dict, is_dag_node: bool = False) -> str:
        try:
            return render_name_template(template, context)
        except PolyaxonSchemaError as e:
            # The name as written identifies the DAG node
            node = f"DAG operation `{template}`: " if is_dag_node else ""
            raise PolyaxonSchemaError(
                f"{node}{e.message} Run names can use literal params, input defaults and "
                "globals that are set when the run is created; "
                "reference and matrix values are unavailable."
            )

    def init_run(
        self,
        project_id: int,
        user_id: int,
        owner_name: Optional[str] = None,
        project_name: Optional[str] = None,
        project_uuid: Optional[str] = None,
        username: Optional[str] = None,
        run_uuid: Optional[uuid.UUID] = None,
        created_at: Optional[datetime] = None,
        name_suffix: Optional[str] = None,
        op_spec: Optional[Union[str, Dict, V1Polyaxonfile]] = None,
        compiled_operation: V1CompiledOperation = None,
        name: Optional[str] = None,
        description: Optional[str] = None,
        tags: Optional[str] = None,
        override: Optional[Union[str, Dict]] = None,
        use_override_patch_strategy: bool = False,
        params: Optional[Dict] = None,
        readme: Optional[str] = None,
        original_id: Optional[int] = None,
        cloning_kind: Optional[str] = None,
        managed_by: Optional[ManagedBy] = ManagedBy.AGENT,
        pending: Optional[str] = None,
        meta_info: Optional[Dict] = None,
        supported_kinds: Set[str] = None,
        dag_run: Optional[BaseRun] = None,
        dag_spec: Optional[V1CompiledOperation] = None,
        auto_name: bool = True,
        **kwargs,
    ) -> OperationInitSpec:
        is_dag_node = dag_run is not None
        if op_spec:
            op_spec, kwargs = self.set_spec(op_spec, user_id=user_id, **kwargs)
            if op_spec.is_template():
                raise PolyaxonSchemaError(
                    "Received a template polyaxonfile, "
                    "Please customize the specification or disable the template."
                )
            if is_dag_node:
                self._bind_dag_params(op_spec, dag_run, dag_spec)
            kwargs["raw_content"] = op_spec.to_source_json()
        if op_spec:
            if not compiled_operation or override:
                compiled_operation, params = (
                    OperationSpecification.compile_operation_with_params(
                        op_spec,
                        override=override,
                        use_override_patch_strategy=use_override_patch_strategy,
                        is_dag_node=is_dag_node,
                    )
                )
            else:
                params = compose_polyaxonfile(op_spec, is_dag_node=is_dag_node).params

        params = params or {}
        inputs = {p: pv.value for p, pv in params.items() if pv.is_literal}
        params = {p: pv.to_dict() for p, pv in params.items()}
        kind = None
        meta_info = meta_info or {}
        build_instance = None
        runtime = None
        if compiled_operation:
            self.is_valid(compiled_operation)
            # If there is an upload we need to check the build process immediately
            if pending == V1RunPending.UPLOAD and compiled_operation.build:
                upload_artifacts = meta_info.pop(META_UPLOAD_ARTIFACTS, None)
                build_instance = self.resolve_build(
                    project_id=project_id,
                    user_id=user_id,
                    compiled_operation=compiled_operation,
                    inputs=inputs,
                    meta_info={META_UPLOAD_ARTIFACTS: upload_artifacts}
                    if upload_artifacts
                    else None,
                    pending=V1RunPending.UPLOAD,
                    **kwargs,
                )
                # Change the pending logic to wait to build and remove build requirements
                compiled_operation.build = None
                pending = V1RunPending.BUILD
            # If this is a clone/resume we need to check the build process and remove it
            if cloning_kind and compiled_operation.build:
                compiled_operation.build = None

            if pending is None and compiled_operation.is_approved is False:
                pending = V1RunPending.APPROVAL
            has_name_template = is_template_ref(compiled_operation.name)
            # An API name wins over the template
            name_template = (
                compiled_operation.name if has_name_template and not name else None
            )
            if name_template or name_suffix:
                templates = f"{name_template or ''}{name_suffix or ''}"
                name_globals, context = None, {}
                if ctx_sections.GLOBALS in templates:
                    # The name and the run must share the uuid
                    run_uuid = run_uuid or uuid.uuid4()
                    name_globals = self._get_name_globals(
                        project_id,
                        user_id,
                        run_uuid,
                        owner_name=owner_name,
                        project_name=project_name,
                        project_uuid=project_uuid,
                        username=username,
                        is_independent=not bool(kwargs.get("pipeline_id")),
                        iteration=kwargs.get(META_ITERATION),
                        created_at=created_at,
                    )
                if "{{" in templates or "{%" in templates:
                    context = self._get_name_context(
                        compiled_operation, params, name_globals
                    )
                if name_template:
                    name = self._render_name(name_template, context, is_dag_node)
                if name_suffix:
                    # The source is left as authored: it defines the component state
                    name = render_name_suffix(
                        name_suffix, context, name or compiled_operation.name
                    )
            if has_name_template or name_suffix:
                compiled_operation.name = name
            name = name or compiled_operation.name
            description = description or compiled_operation.description
            tags = tags or compiled_operation.tags
            if tags:
                tags = to_list(tags, check_none=True, to_unique=True)
            kind, runtime = self.get_kind(compiled_operation)
            # A schedule can wrap a matrix, so check both before get_meta_info.
            is_managed = ManagedBy.is_managed(managed_by)
            self.supports_kind(kind, runtime, supported_kinds, is_managed)
            for wrapper_kind, wrapper in (
                (V1RunKind.MATRIX, compiled_operation.matrix),
                (V1RunKind.SCHEDULE, compiled_operation.schedule),
            ):
                if wrapper:
                    self.supports_kind(
                        wrapper_kind, wrapper.kind, supported_kinds, is_managed
                    )
            kind, runtime, meta_info = self.get_meta_info(
                compiled_operation, kind, runtime, meta_info, **kwargs
            )
            kwargs["content"] = compiled_operation.to_json()
        if not name and auto_name:
            name = generate_name()
        if run_uuid:
            kwargs["uuid"] = run_uuid
        instance = Models.Run(
            project_id=project_id,
            user_id=user_id,
            name=name,
            description=description,
            tags=tags,
            readme=readme,
            params=params,
            inputs=inputs,
            kind=get_enum_value(kind),
            runtime=get_enum_value(runtime),
            meta_info=meta_info,
            original_id=original_id,
            cloning_kind=cloning_kind,
            managed_by=managed_by,
            pending=pending,
            status_conditions=[
                V1StatusCondition.get_condition(
                    type=V1Statuses.CREATED,
                    status="True",
                    reason=kwargs.pop("reason", "OperationServiceInit"),
                    message=kwargs.pop("message", "Run is created"),
                ).to_dict()
            ],
            **self.sanitize_kwargs(**kwargs),
        )
        return OperationInitSpec(compiled_operation, instance, build_instance)

    def init_and_save_run(
        self,
        project_id: int,
        user_id: int,
        owner_name: Optional[str] = None,
        project_name: Optional[str] = None,
        project_uuid: Optional[str] = None,
        username: Optional[str] = None,
        op_spec: Optional[Union[str, Dict, V1Polyaxonfile]] = None,
        compiled_operation: V1CompiledOperation = None,
        name: Optional[str] = None,
        description: Optional[str] = None,
        tags: Optional[str] = None,
        override: Optional[Union[str, Dict]] = None,
        params: Optional[Dict] = None,
        readme: Optional[str] = None,
        managed_by: Optional[ManagedBy] = ManagedBy.AGENT,
        pending: Optional[str] = None,
        meta_info: Optional[Dict] = None,
        pipeline_id: Optional[int] = None,
        controller_id: Optional[int] = None,
        supported_kinds: Set[str] = None,
        supported_owners: Set[str] = None,
    ):
        run_init_spec = self.init_run(
            project_id=project_id,
            user_id=user_id,
            owner_name=owner_name,
            project_name=project_name,
            project_uuid=project_uuid,
            username=username,
            name=name,
            description=description,
            op_spec=op_spec,
            compiled_operation=compiled_operation,
            override=override,
            params=params,
            readme=readme,
            pipeline_id=pipeline_id,
            controller_id=controller_id,
            tags=tags,
            managed_by=managed_by,
            pending=pending,
            meta_info=meta_info,
            supported_kinds=supported_kinds,
            supported_owners=supported_owners,
        )
        run_init_spec.instance.save()
        if run_init_spec.related_instance:
            self.save_build_relation(run_init_spec)
        return run_init_spec.instance

    @staticmethod
    def _keeps_its_runs(run: BaseRun) -> bool:
        # A schedule and a tuning sweep go on with new runs
        return (
            run.is_managed
            and run.has_pipeline
            and not run.has_workload
            and not run.is_schedule
            and run.runtime not in V1MatrixKind.iteration_values()
            and run.pipeline_runs.exists()
        )

    def resume_run(
        self,
        run: BaseRun,
        user_id: Optional[int] = None,
        name: Optional[str] = None,
        description: Optional[str] = None,
        content: Optional[str] = None,
        readme: Optional[str] = None,
        tags: Optional[List[str]] = None,
        supported_kinds: Set[str] = None,
        message=None,
        **kwargs,
    ):
        meta_info = kwargs.pop("meta_info", {}) or {}
        status_meta_info = kwargs.pop("status_meta_info", None)
        recompile = meta_info.pop(META_RECOMPILE, False)
        if self._keeps_its_runs(run):
            if content or recompile:
                raise PolyaxonSchemaError(
                    "Cannot change a DAG or a sweep on resume. Resume one of its "
                    "operations with -f, or use restart -f for the pipeline."
                )
            if LifeCycle.succeeded(run.status) and not get_runs_to_resume(run):
                raise PolyaxonSchemaError("Nothing to resume. Use restart instead.")
            # Its runs come from this version of the component
            kwargs["component_state"] = run.component_state
        if recompile:
            if not content:
                raise PolyaxonSchemaError(
                    "Recompile requires a complete Polyaxonfile in content."
                )
            op_spec = content
            content = None
        else:
            op_spec = read_polyaxonfile(run.raw_content)
        instance = self.init_run(
            project_id=run.project_id,
            user_id=user_id or run.user_id,
            # A cleared name is rendered again with the run's own values
            run_uuid=run.uuid,
            created_at=run.created_at,
            pipeline_id=run.pipeline_id,
            name=name or run.name,
            description=description or run.description,
            readme=readme or run.readme,
            op_spec=op_spec,
            tags=tags or run.tags,
            override=content,
            supported_kinds=supported_kinds,
            cloning_kind=V1CloningKind.RESTART,  # To clean the build if any
            use_override_patch_strategy=True,
            auto_name=False,
            **kwargs,
        ).instance

        run.user_id = instance.user_id
        run.name = instance.name
        run.description = instance.description
        run.readme = instance.readme
        run.content = instance.content
        run.raw_content = instance.raw_content
        run.tags = instance.tags
        run.params = instance.params
        run.save()
        status_condition = V1StatusCondition.get_condition(
            type=V1Statuses.RESUMING,
            status=True,
            reason="ResumeManager",
            message=message,
        )
        if status_meta_info:
            status_condition.meta_info = status_meta_info
        new_run_status(
            run,
            condition=status_condition,
            force=True,
        )
        return run

    @staticmethod
    def _get_mount_dirs(run: BaseRun) -> List[str]:
        # A mount without a destination lands in the run root and can't be
        # copied on its own (#2171).
        if not run.content:
            return []
        mounts = CompiledOperationSpecification.read(run.content).get_resolved_mount()
        return [
            "{}/{}".format(run.uuid.hex, m.path_to.lstrip("/"))
            for m in mounts
            if m.path_to
        ]

    def _clone_run(
        self,
        run: BaseRun,
        cloning_kind: str,
        user_id: Optional[int] = None,
        name: Optional[str] = None,
        description: Optional[str] = None,
        content: Optional[str] = None,
        readme: Optional[str] = None,
        tags: List[int] = None,
        supported_kinds: Set[str] = None,
        supported_owners: Set[str] = None,
        **kwargs,
    ) -> BaseRun:
        meta_info = kwargs.pop("meta_info", {}) or {}
        recompile = meta_info.pop(META_RECOMPILE, False)
        from_op = meta_info.get(META_FROM_OP)
        if recompile:
            if not content:
                raise PolyaxonSchemaError(
                    "Recompile requires a complete Polyaxonfile in content."
                )
            op_spec = content
            content = None
        else:
            op_spec = read_polyaxonfile(run.raw_content)
        original_meta_info = run.meta_info or {}
        original_uuid = run.uuid.hex
        upload_artifacts = original_meta_info.get(META_UPLOAD_ARTIFACTS)
        build_destination = original_meta_info.get(META_DESTINATION_IMAGE)
        if build_destination:
            meta_info[META_DESTINATION_IMAGE] = build_destination
        if upload_artifacts:
            meta_info[META_UPLOAD_ARTIFACTS] = upload_artifacts
        if cloning_kind == V1CloningKind.COPY and META_COPY_ARTIFACTS not in meta_info:
            # Handle default copy mode
            meta_info[META_COPY_ARTIFACTS] = V1ArtifactsType(
                dirs=[original_uuid]
            ).to_dict()
        if META_COPY_ARTIFACTS not in meta_info:
            # Restart: copy only what the original run uploaded
            dirs = self._get_mount_dirs(run)
            if upload_artifacts:
                dirs.insert(0, "{}/{}".format(original_uuid, upload_artifacts))
            if dirs:
                meta_info[META_COPY_ARTIFACTS] = V1ArtifactsType(dirs=dirs).to_dict()

        spec = self.init_run(
            project_id=run.project_id,
            user_id=user_id or run.user_id,
            name=name or run.name,
            description=description or run.description,
            readme=readme or run.readme,
            op_spec=op_spec,
            original_id=run.id,
            cloning_kind=cloning_kind,
            tags=tags or run.tags,
            override=content,
            supported_kinds=supported_kinds,
            supported_owners=supported_owners,
            meta_info=meta_info,
            use_override_patch_strategy=True,
            **kwargs,
        )
        instance = spec.instance
        if from_op is not None:
            if not instance.is_restart:
                raise PolyaxonSchemaError("Cannot restart from an op in copy mode.")
            if not run.is_dag or run.is_executable_dag or not instance.is_dag:
                raise PolyaxonSchemaError("Only a DAG can restart from an operation.")
            ops = spec.compiled_operation.run.operations
            if not any(op.name == from_op for op in ops):
                raise PolyaxonSchemaError(f"Unknown DAG operation: {from_op!r}.")
        instance.save()
        if build_destination:
            self._clone_build(original_run=run, run=instance)
        return instance

    def restart_run(
        self,
        run: BaseRun,
        user_id: Optional[int] = None,
        name: Optional[str] = None,
        description: Optional[str] = None,
        content: Optional[str] = None,
        readme: Optional[str] = None,
        tags: List[int] = None,
        supported_kinds: Set[str] = None,
        supported_owners: Set[str] = None,
        **kwargs,
    ) -> BaseRun:
        return self._clone_run(
            run=run,
            cloning_kind=V1CloningKind.RESTART,
            user_id=user_id,
            name=name,
            description=description,
            content=content,
            readme=readme,
            tags=tags,
            supported_kinds=supported_kinds,
            supported_owners=supported_owners,
            **kwargs,
        )

    def copy_run(
        self,
        run: BaseRun,
        user_id: Optional[int] = None,
        name: Optional[str] = None,
        description: Optional[str] = None,
        content: Optional[str] = None,
        readme: Optional[str] = None,
        tags: List[int] = None,
        supported_kinds: Set[str] = None,
        supported_owners: Set[str] = None,
        **kwargs,
    ) -> BaseRun:
        return self._clone_run(
            run=run,
            cloning_kind=V1CloningKind.COPY,
            user_id=user_id,
            name=name,
            description=description,
            content=content,
            readme=readme,
            tags=tags,
            supported_kinds=supported_kinds,
            supported_owners=supported_owners,
            **kwargs,
        )
