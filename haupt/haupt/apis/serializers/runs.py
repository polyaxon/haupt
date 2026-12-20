from typing import Dict, Optional

from django.conf import settings as dj_settings
from django.db import IntegrityError, transaction
from rest_framework import fields, serializers
from rest_framework.exceptions import ValidationError

from clipped.compact.pydantic import ValidationError as PydanticValidationError
from clipped.utils.names import generate_name
from haupt.apis.serializers.base.bookmarks_mixin import BookmarkedSerializerMixin
from haupt.apis.serializers.base.cloning import CloningMixin
from haupt.apis.serializers.base.is_managed import IsManagedMixin
from haupt.apis.serializers.base.owner_mixin import ProjectOwnerMixin
from haupt.apis.serializers.base.pipeline import PipelineMixin
from haupt.apis.serializers.base.project import ProjectMixin
from haupt.apis.serializers.base.resources_mixin import ResourcesMixin
from haupt.apis.serializers.base.settings import FullSettingsMixin, SettingsMixin
from haupt.apis.serializers.base.tags import TagsMixin
from haupt.apis.serializers.base.user_mixin import UserMixin
from haupt.db.defs import Models
from haupt.db.managers.runs import PIPELINE_KIND_FLAGS, create_run
from haupt.orchestration import operations
from polyaxon._constants.metadata import (
    META_CONCURRENCY,
    META_HAS_JOBS,
    META_HAS_MATRICES,
)
from polyaxon.exceptions import PolyaxonException
from polyaxon.schemas import (
    LifeCycle,
    ManagedBy,
    V1MatrixKind,
    V1RunEdgeKind,
    V1RunKind,
    V1RunPending,
)


class BaseRunEdgeSerializer(serializers.ModelSerializer):
    class Meta:
        model = Models.RunEdge
        fields = (
            "values",
            "kind",
            "statuses",
        )

    def get_run(self, obj: Models.Run) -> Optional[Dict]:
        return {
            "uuid": obj.uuid.hex,
            "name": obj.name,
            "kind": obj.kind,
            "runtime": obj.runtime,
        }


class UpstreamRunEdgeSerializer(BaseRunEdgeSerializer):
    upstream = fields.SerializerMethodField()

    class Meta(BaseRunEdgeSerializer.Meta):
        fields = BaseRunEdgeSerializer.Meta.fields + ("upstream",)

    def get_upstream(self, obj: Models.RunEdge):
        if not obj.upstream_id:
            return None
        return self.get_run(obj.upstream)


class DownstreamRunEdgeSerializer(BaseRunEdgeSerializer):
    downstream = fields.SerializerMethodField()

    class Meta(BaseRunEdgeSerializer.Meta):
        fields = BaseRunEdgeSerializer.Meta.fields + ("downstream",)

    def get_downstream(self, obj: Models.RunEdge):
        if not obj.downstream_id:
            return None
        return self.get_run(obj.downstream)


class RunStatusSerializer(serializers.ModelSerializer):
    uuid = fields.UUIDField(format="hex", read_only=True)
    condition = fields.DictField(
        write_only=True, allow_empty=True, allow_null=True, required=False
    )
    force = fields.BooleanField(write_only=True, required=False)

    class Meta:
        model = Models.Run
        fields = (
            "uuid",
            "status",
            "condition",
            "status_conditions",
            "meta_info",
            "force",
        )
        extra_kwargs = {
            "status": {"read_only": True},
            "status_conditions": {"read_only": True},
        }


class RunCloneSerializer(serializers.ModelSerializer):
    class Meta:
        model = Models.Run
        fields = (
            "uuid",
            "name",
            "kind",
            "status",
            "runtime",
            "cloning_kind",
        )


class BaseRunSerializer(
    serializers.ModelSerializer,
    CloningMixin,
    PipelineMixin,
    SettingsMixin,
    TagsMixin,
):
    uuid = fields.UUIDField(format="hex", read_only=True)
    original = fields.SerializerMethodField()
    pipeline = fields.SerializerMethodField()
    started_at = fields.DateTimeField(read_only=True)
    finished_at = fields.DateTimeField(read_only=True)
    schedule_at = fields.DateTimeField(read_only=True)
    settings = fields.SerializerMethodField()

    class Meta:
        model = Models.Run
        fields = (
            "uuid",
            "name",
            "created_at",
            "updated_at",
            "started_at",
            "finished_at",
            "schedule_at",
            "wait_time",
            "duration",
            "kind",
            "runtime",
            "meta_info",
            "status",
            "pipeline",
            "original",
            "is_managed",
            "managed_by",
            "pending",
            "inputs",
            "outputs",
            "tags",
            "settings",
        )
        extra_kwargs = {
            "is_managed": {"read_only": True},
            "managed_by": {"read_only": True},
        }


class RunSerializer(
    BaseRunSerializer,
    UserMixin,
    ProjectMixin,
    ProjectOwnerMixin,
):
    owner = fields.SerializerMethodField()
    user = fields.SerializerMethodField()
    project = fields.SerializerMethodField()

    class Meta(BaseRunSerializer.Meta):
        fields = BaseRunSerializer.Meta.fields + (
            "user",
            "owner",
            "project",
        )


class BookmarkedRunSerializer(
    BaseRunSerializer, UserMixin, ResourcesMixin, BookmarkedSerializerMixin
):
    bookmarked_model = "run"

    resources = fields.SerializerMethodField()
    user = fields.SerializerMethodField()

    class Meta(BaseRunSerializer.Meta):
        fields = BaseRunSerializer.Meta.fields + (
            "user",
            "bookmarked",
            "resources",
        )


class BookmarkedTimelineRunSerializer(BookmarkedRunSerializer):
    class Meta:
        model = Models.Run
        fields = (
            "uuid",
            "name",
            "created_at",
            "updated_at",
            "started_at",
            "finished_at",
            "schedule_at",
            "wait_time",
            "duration",
            "kind",
            "runtime",
            "status",
            "tags",
            "user",
            "bookmarked",
            "pipeline",
            "original",
            "is_managed",
            "managed_by",
            "pending",
            "tags",
        )


class GraphRunSerializer(RunSerializer, UserMixin):
    graph = fields.SerializerMethodField()

    class Meta:
        model = Models.Run
        fields = (
            "uuid",
            "name",
            "created_at",
            "updated_at",
            "started_at",
            "finished_at",
            "schedule_at",
            "wait_time",
            "duration",
            "kind",
            "runtime",
            "status",
            "tags",
            "user",
            "pipeline",
            "pending",
            "graph",
        )

    def get_graph(self, obj):
        graph = self.context.get("graph", None)

        if graph is not None:
            return graph.get(obj.uuid.hex)
        return None


class RunDetailSerializer(
    RunSerializer,
    FullSettingsMixin,
    IsManagedMixin,
    ResourcesMixin,
    BookmarkedSerializerMixin,
):
    bookmarked_model = "run"
    merge = fields.BooleanField(write_only=True, required=False)
    resources = fields.SerializerMethodField()

    class Meta(RunSerializer.Meta):
        fields = RunSerializer.Meta.fields + (
            "readme",
            "description",
            "raw_content",
            "content",
            "live_state",
            "merge",
            "bookmarked",
            "resources",
        )
        extra_kwargs = {
            "content": {"read_only": True},
            "raw_content": {"read_only": True},
            "kind": {"read_only": True},
            "runtime": {"read_only": True},
        }

    def validate(self, attrs):
        attrs = super().validate(attrs)
        attrs = self.check_if_entity_is_managed(attrs=attrs, entity_name="Run")
        return attrs

    def validated_inputs(self, validated_data, inputs):
        new_inputs = validated_data.get("inputs")
        if not validated_data.get("merge") or not inputs or not new_inputs:
            # This is the default behavior
            return validated_data

        inputs.update(new_inputs)
        validated_data["inputs"] = inputs
        return validated_data

    def validated_meta(self, validated_data, meta_info):
        new_meta_info = validated_data.get("meta_info")
        if not validated_data.get("merge") or not meta_info or not new_meta_info:
            # This is the default behavior
            return validated_data

        meta_info.update(new_meta_info)
        validated_data["meta_info"] = meta_info
        return validated_data

    def validated_outputs(self, validated_data, outputs):
        new_outputs = validated_data.get("outputs")
        if not validated_data.get("merge") or not outputs or not new_outputs:
            # This is the default behavior
            return validated_data

        outputs.update(new_outputs)
        validated_data["outputs"] = outputs
        return validated_data

    @transaction.atomic
    def update(self, instance, validated_data):
        # A merge starts from the saved values: another request may have changed them
        merged = ("inputs", "outputs", "tags") if validated_data.get("merge") else ()
        locked = [f for f in merged if f in validated_data]
        if "meta_info" in validated_data:
            locked += ["kind", "runtime", "meta_info"]
        if locked:
            instance.refresh_from_db(
                fields=locked,
                from_queryset=Models.Run.all.select_for_update(),
            )
        if "meta_info" in validated_data:
            meta = instance.meta_info or {}
            incoming = validated_data["meta_info"] or {}
            if instance.is_executable_dag:
                if META_CONCURRENCY in incoming:
                    incoming[META_CONCURRENCY] = fields.IntegerField(
                        min_value=1
                    ).run_validation(incoming[META_CONCURRENCY])
                elif META_CONCURRENCY in meta:
                    incoming[META_CONCURRENCY] = meta[META_CONCURRENCY]
                for flag in (META_HAS_JOBS, META_HAS_MATRICES):
                    if flag in meta:
                        incoming[flag] = meta[flag]
            validated_data["meta_info"] = incoming
        validated_data = self.validated_tags(
            validated_data=validated_data, tags=instance.tags
        )
        validated_data = self.validated_outputs(
            validated_data=validated_data, outputs=instance.outputs
        )
        validated_data = self.validated_inputs(
            validated_data=validated_data, inputs=instance.inputs
        )
        validated_data = self.validated_meta(
            validated_data=validated_data, meta_info=instance.meta_info
        )

        # A tracking write can race with the first call changing the run's kind.
        validated_data.pop("merge", None)
        for field, value in validated_data.items():
            setattr(instance, field, value)
        instance.save(update_fields=[*validated_data, "updated_at"])
        return instance


class OfflineRunSerializer(
    serializers.ModelSerializer,
    IsManagedMixin,
    TagsMixin,
):
    uuid = fields.UUIDField(format="hex")
    created_at = fields.DateTimeField()

    class Meta:
        model = Models.Run
        fields = (
            "uuid",
            "name",
            "description",
            "tags",
            "created_at",
            "updated_at",
            "started_at",
            "finished_at",
            "wait_time",
            "duration",
            "kind",
            "runtime",
            "meta_info",
            "status",
            "status_conditions",
            "is_managed",
            "managed_by",
            "inputs",
            "outputs",
            "content",
            "raw_content",
        )

    def validate(self, attrs):
        attrs = super().validate(attrs)
        attrs = self.check_if_entity_is_managed(attrs=attrs, entity_name="Run")
        return attrs

    def create(self, validated_data, commit: bool = True):
        validated_data["name"] = validated_data.get("name") or generate_name()
        try:
            obj = super().create(validated_data)
        except IntegrityError:
            raise ValidationError(
                f"A run with uuid {validated_data.get('uuid')} already exists."
            )
        # Override auto-field for created_at
        created_at = validated_data.get("created_at")
        if created_at:
            obj.created_at = created_at
        if commit:
            obj.save()
        return obj


class OperationCreateSerializer(serializers.ModelSerializer, IsManagedMixin, TagsMixin):
    uuid = fields.UUIDField(format="hex", read_only=True)
    is_approved = fields.BooleanField(write_only=True, allow_null=True, required=False)
    pipeline = fields.UUIDField(
        format="hex", write_only=True, allow_null=True, required=False
    )
    upstream = fields.UUIDField(
        format="hex", write_only=True, allow_null=True, required=False
    )
    settings = fields.SerializerMethodField()

    class Meta:
        model = Models.Run
        fields = (
            "uuid",
            "kind",
            "name",
            "description",
            "content",
            "is_managed",
            "managed_by",
            "pending",
            "meta_info",
            "tags",
            "is_approved",
            "settings",
            "pipeline",
            "upstream",
        )
        extra_kwargs = {
            "is_approved": {"write_only": True},
            "kind": {"read_only": True},
        }

    def get_settings(self, obj):
        settings = {}
        build = (
            obj.upstream_runs.filter(downstream_edges__kind=V1RunEdgeKind.BUILD)
            .order_by("created_at")
            .last()
        )
        if build:
            settings["build"] = {
                "name": build.name,
                "status": build.status,
                "uuid": build.uuid.hex,
            }

        agent = None
        if hasattr(obj, "agent") and obj.agent:
            agent = {
                "name": obj.agent.name,
                "version": obj.agent.version,
                "url": obj.agent.hostname,
            }
        if agent:
            settings["agent"] = agent
        return settings

    def validate(self, attrs):
        attrs = super().validate(attrs)
        attrs = self.check_if_entity_is_managed(attrs=attrs, entity_name="Run")
        # Older clients sent is_approved=False for uploads.
        if attrs.pop("is_approved", None) is False and attrs.get("pending") is None:
            attrs["pending"] = V1RunPending.UPLOAD
        if attrs.get("pipeline"):
            if not attrs.get("content"):
                raise ValidationError("`pipeline` needs a run specification.")
            if not attrs.get("upstream"):
                raise ValidationError("`pipeline` needs an `upstream`.")
        elif attrs.get("upstream"):
            raise ValidationError("`upstream` needs a `pipeline`.")
        return attrs

    @staticmethod
    def _get_pipeline_id(project, pipeline_uuid) -> Optional[int]:
        if not pipeline_uuid:
            return None
        pipeline_id = (
            Models.Run.objects.filter(project=project, uuid=pipeline_uuid)
            .values_list("id", flat=True)
            .first()
        )
        if pipeline_id is None:
            raise ValidationError("`pipeline` must be a run in this project.")
        return pipeline_id

    @staticmethod
    def _promote_owner(owner, flag: str):
        if not (owner.is_job or owner.is_service):
            raise ValidationError("A function cannot join a declarative pipeline.")
        meta = owner.meta_info or {}
        if META_CONCURRENCY in meta:
            # Controller polling reads the owner's concurrency once it becomes a DAG.
            meta[META_CONCURRENCY] = fields.IntegerField(min_value=1).run_validation(
                meta[META_CONCURRENCY]
            )
        meta[flag] = True
        owner.meta_info = meta
        owner.kind = V1RunKind.DAG
        owner.save(update_fields=["kind", "meta_info", "updated_at"])

    @classmethod
    @transaction.atomic
    def _save_call(cls, spec, upstream):
        child = spec.instance
        is_call = child.is_job and child.runtime == V1RunKind.JOB
        # A map: one mapping whose trials are the calls
        is_map = (
            child.is_matrix
            and child.runtime == V1MatrixKind.MAPPING
            and spec.compiled_operation.is_job_run
        )
        if child.managed_by != ManagedBy.AGENT or not (is_call or is_map):
            raise ValidationError(
                "A function call must be an agent-managed job or a mapping of jobs."
            )

        # Serialize first submissions with stop and completion on the same row.
        owner = (
            Models.Run.objects.select_for_update()
            .filter(
                id=child.pipeline_id,
                project_id=child.project_id,
                pipeline_id=None,
                controller_id=None,
                pending=None,
                status__in=LifeCycle.ON_K8S_VALUES,
            )
            .first()
        )
        if not owner:
            raise ValidationError("The calling run must be active and top-level.")
        if owner.is_local_call:
            # EE places it on an agent when it's created: without one, no
            # agent would admit its children
            if dj_settings.HAS_ORG_MANAGEMENT and not owner.agent_id:
                raise ValidationError("No accessible queue for the local call.")
        elif (
            owner.managed_by != ManagedBy.AGENT
            or owner.runtime not in owner.CALL_RUNTIMES
        ):
            raise ValidationError(
                "Only a local job with a spec or an agent-managed job or service "
                "can own function calls."
            )

        caller_id = owner.id
        if upstream != owner.uuid:
            caller_id = (
                owner.pipeline_runs.filter(uuid=upstream, project_id=child.project_id)
                .values_list("id", flat=True)
                .first()
            )
            if not caller_id:
                raise ValidationError("The caller must belong to this pipeline.")
        # The UI lists the owner's runs by the kinds it flags
        flag = PIPELINE_KIND_FLAGS[child.kind]
        if not owner.is_executable_dag:
            cls._promote_owner(owner, flag)
        elif not (owner.meta_info or {}).get(flag):
            owner.meta_info = {**(owner.meta_info or {}), flag: True}
            owner.save(update_fields=["meta_info", "updated_at"])
        child.pipeline = child.controller = owner
        child.save()
        if spec.related_instance:
            operations.save_build_relation(spec)
        Models.RunEdge.objects.create(
            upstream_id=caller_id, downstream=child, kind=V1RunEdgeKind.CALL
        )
        return child

    def create(self, validated_data):
        project = validated_data["project"]
        user = validated_data.get("user")
        content = validated_data.get("content")
        kwargs = dict(
            project_id=project.id,
            user_id=user.id if user else None,
            name=validated_data.get("name"),
            description=validated_data.get("description"),
            tags=validated_data.get("tags"),
            meta_info=validated_data.get("meta_info") or {},
            managed_by=validated_data["managed_by"],
        )
        if not content:
            return create_run(**kwargs)

        pipeline_id = self._get_pipeline_id(project, validated_data.get("pipeline"))
        supported_kinds = validated_data.get("supported_kinds")
        kwargs.update(
            owner_name=project.owner.name,
            project_name=project.name,
            project_uuid=project.uuid.hex,
            username=user.username if user else None,
            op_spec=content,
            pending=validated_data.get("pending"),
            pipeline_id=pipeline_id,
            controller_id=pipeline_id,
            supported_kinds=supported_kinds,
            supported_owners=validated_data.get("supported_owners"),
        )
        try:
            if pipeline_id is None:
                return operations.init_and_save_run(**kwargs)
            # Promoting the owner bypasses normal DAG creation.
            operations.supports_kind(
                kind=V1RunKind.DAG.value,
                runtime=None,
                supported_kinds=supported_kinds,
                is_managed=True,
            )
            spec = operations.init_run(**kwargs)
        except (PydanticValidationError, PolyaxonException, ValueError) as e:
            raise ValidationError(e)
        return self._save_call(spec, validated_data["upstream"])
