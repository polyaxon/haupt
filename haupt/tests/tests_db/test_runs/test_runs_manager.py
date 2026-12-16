from datetime import datetime, timezone
from unittest.mock import patch

from django.test import TestCase

from haupt.common.events.registry import run as run_events
from haupt.db.factories.projects import ProjectFactory
from haupt.db.factories.runs import RunFactory
from haupt.db.factories.users import UserFactory
from haupt.orchestration import operations
from polyaxon._constants.metadata import (
    META_COPY_ARTIFACTS,
    META_UPLOAD_ARTIFACTS,
)
from polyaxon._polyaxonfile import (
    CompiledOperationSpecification,
    OperationSpecification,
)
from polyaxon._utils.fixtures import get_fxt_job_with_inputs
from polyaxon.exceptions import PolyaxonSchemaError
from polyaxon.schemas import (
    V1CloningKind,
    V1CompiledOperation,
    V1Param,
    V1Statuses,
)


def get_templated_job(name):
    values = get_fxt_job_with_inputs()
    values["name"] = name
    values["component"]["inputs"].append(
        {"name": "lr", "type": "float", "value": 0.01, "isOptional": True}
    )
    return values


class TestRunManager(TestCase):
    def setUp(self):
        super().setUp()
        self.user = UserFactory()
        self.user2 = UserFactory()
        self.project = ProjectFactory()
        op_spec = OperationSpecification.read(values=get_fxt_job_with_inputs())
        self.run = operations.init_and_save_run(
            project_id=self.project.id, op_spec=op_spec, user_id=self.user.id
        )

    @patch("haupt.common.auditor.record")
    def test_create_run(self, auditor_record):
        run = RunFactory(project=self.project, user=self.user)
        assert auditor_record.call_count == 1
        call_args, call_kwargs = auditor_record.call_args
        assert call_kwargs["event_type"] == run_events.RUN_CREATED

        assert run.user == self.user
        assert run.project == self.project
        assert run.name is None
        assert run.description is None
        assert run.content is None
        assert run.readme is None
        assert run.tags is None
        assert run.cloning_kind is None
        assert run.original is None

    @patch.multiple("clipped.utils.names", ADJECTIVES=["curious"], NOUNS=["otter"])
    @patch("haupt.common.auditor.record")
    def test_unnamed_legacy_run_clone_and_resume(self, auditor_record):
        values = get_fxt_job_with_inputs()
        values.pop("name")
        values["component"].pop("name")
        run = operations.init_and_save_run(
            project_id=self.project.id,
            op_spec=OperationSpecification.read(values=values),
            user_id=self.user.id,
        )
        assert run.name == "curious-otter"
        # Runs created before name generation have no name
        run.name = None
        run.save(update_fields=["name"])

        for clone in [operations.copy_run(run=run), operations.restart_run(run=run)]:
            assert clone.name == "curious-otter"
            clone.refresh_from_db()
            assert clone.name == "curious-otter"
        assert operations.resume_run(run=run).name is None
        run.refresh_from_db()
        assert run.name is None

    @patch("haupt.common.auditor.record")
    def test_name_template_rendered_at_creation(self, auditor_record):
        for spec_name, name, expected in [
            ("train-{{ image }}-{{ lr }}", None, "train-foo_bar-0_01"),
            ("train-{{ nope }}", "baseline", "baseline"),
        ]:
            run = operations.init_and_save_run(
                project_id=self.project.id,
                op_spec=OperationSpecification.read(
                    values=get_templated_job(spec_name)
                ),
                user_id=self.user.id,
                name=name,
            )
            run.refresh_from_db()
            assert run.name == expected
            assert V1CompiledOperation.read(run.content).name == expected
            assert spec_name in run.raw_content

    @patch("haupt.common.auditor.record")
    def test_name_template_kept_on_copy_restart_resume(self, auditor_record):
        run = operations.init_and_save_run(
            project_id=self.project.id,
            op_spec=OperationSpecification.read(
                values=get_templated_job("train-{{ image }}-{{ lr }}")
            ),
            user_id=self.user.id,
        )
        restarted = operations.restart_run(
            run=run, content={"params": {"image": {"value": "foo/baz"}}}
        )
        assert restarted.params["image"]["value"] == "foo/baz"

        for clone in [
            operations.copy_run(run=run),
            restarted,
            operations.resume_run(run=run),
        ]:
            clone.refresh_from_db()
            assert clone.name == "train-foo_bar-0_01"
            assert V1CompiledOperation.read(clone.content).name == clone.name

    @patch("haupt.common.auditor.record")
    def test_name_template_renders_globals(self, auditor_record):
        def create(spec_name, **kwargs):
            run = operations.init_and_save_run(
                project_id=self.project.id,
                op_spec=OperationSpecification.read(
                    values=get_templated_job(spec_name)
                ),
                user_id=self.user.id,
                **kwargs,
            )
            run.refresh_from_db()
            assert V1CompiledOperation.read(run.content).name == run.name
            return run

        owner, project = self.project.owner.name, self.project.name
        run = create(
            "{{ globals.owner_name }}-{{ globals.project_name }}-{{ lr }}"
            "-{{ globals.project_unique_name }}-{{ globals.project_uuid }}"
        )
        assert run.name == (
            f"{owner}-{project}-0_01-{owner}_{project}-{self.project.uuid.hex}"
        )

        # Details passed by the caller are used as given, without a project query
        run = create(
            "{{ globals.owner_name }}-{{ globals.project_name }}"
            "-{{ globals.project_uuid }}-{{ globals.username }}",
            owner_name="acme",
            project_name="vision",
            project_uuid="abc",
            username="jane",
        )
        assert run.name == "acme-vision-abc-jane"

        run = create("{{ globals.uuid }}-{{ globals.run_info }}")
        assert run.name == f"{run.uuid.hex}-{owner}_{project}_runs_{run.uuid.hex}"
        # Clones keep the name, with the original's uuid
        assert operations.restart_run(run=run).name == run.name

        # Same value as at compile time
        assert create("i-{{ globals.is_independent }}").name == "i-True"
        run = create("i-{{ globals.is_independent }}", pipeline_id=self.run.id)
        assert run.name == "i-False"

        created_at = datetime(2026, 1, 2, tzinfo=timezone.utc)
        with patch(
            "haupt.orchestration.operations.service.now", return_value=created_at
        ):
            run = create("d{{ globals.created_at.strftime('%Y%m%d') }}")
            child = create(
                "{{ globals.uuid }}-{{ globals.created_at.strftime('%Y%m%d') }}"
                "-{{ globals.is_independent }}",
                pipeline_id=self.run.id,
            )
        assert run.name == "d20260102"
        name = f"{child.uuid.hex}-20260102-False"
        assert child.name == name

        # A cleared name is rendered again on resume, with the run's own uuid,
        # creation time and pipeline, not the values at resume time
        child.name = None
        child.created_at = created_at
        child.save(update_fields=["name", "created_at"])
        with patch(
            "haupt.orchestration.operations.service.now",
            return_value=datetime(2026, 3, 4, tzinfo=timezone.utc),
        ):
            assert operations.resume_run(run=child).name == name

        # Globals without a value at creation behave like a missing key
        assert create("u-{{ globals.username | default('none') }}").name == "u-none"
        for key in ["username", "user_email", "name", "namespace", "iteration"]:
            with self.assertRaisesRegex(
                PolyaxonSchemaError, f"has no attribute '{key}'.*Run names can use"
            ):
                create("x-{{ globals.%s }}" % key)

    @patch("haupt.common.auditor.record")
    def test_name_suffix(self, auditor_record):
        def create(spec_name, name_suffix, **kwargs):
            run = operations.init_run(
                project_id=self.project.id,
                op_spec=OperationSpecification.read(
                    values=get_templated_job(spec_name)
                ),
                user_id=self.user.id,
                name_suffix=name_suffix,
                **kwargs,
            ).instance
            assert V1CompiledOperation.read(run.content).name == run.name
            return run

        run = create("train", "{{ lr }}-i{{ globals.iteration }}", iteration=2)
        assert run.name == "train-0_01-i2"
        # The source is left as authored
        assert OperationSpecification.read(run.raw_content).name == "train"

        # The suffix follows a rendered or an API name
        assert create("train-{{ image }}", "abc").name == "train-foo_bar-abc"
        assert create("train-{{ nope }}", "abc", name="base").name == "base-abc"
        for name_suffix in (None, ""):
            assert create("train", name_suffix).name == "train"
        with self.assertRaisesRegex(
            PolyaxonSchemaError, "`matrix.nameSuffix` uses unavailable variables: nope"
        ):
            create("train", "{{ nope }}")

    @patch("haupt.common.auditor.record")
    def test_copy_run(self, auditor_record):
        run = operations.copy_run(run=self.run)
        assert auditor_record.call_count == 1
        call_args, call_kwargs = auditor_record.call_args
        assert call_kwargs["event_type"] == run_events.RUN_CREATED
        assert run.user == self.run.user
        assert run.kind == self.run.kind
        assert run.project == self.run.project
        assert run.name == self.run.name
        assert run.description == self.run.description
        assert run.content == self.run.content
        assert run.meta_info == {META_COPY_ARTIFACTS: {"dirs": [self.run.uuid.hex]}}
        config = CompiledOperationSpecification.read(run.content)
        original_config = CompiledOperationSpecification.read(self.run.content)
        assert len(config.run.init or []) == len(original_config.run.init or [])
        assert run.raw_content == self.run.raw_content
        assert run.readme == self.run.readme
        assert run.tags == self.run.tags
        assert run.cloning_kind == V1CloningKind.COPY
        assert run.original == self.run
        assert run.inputs == {"image": "foo/bar"}

        run = operations.copy_run(
            run=self.run,
            user_id=self.user2.id,
            name="new-name",
            description="new-description",
            content={"trigger": "all_done"},
            readme="new-readme",
            tags=["tag1", "tag2"],
        )
        assert run.user != self.run.user
        assert run.user == self.user2
        assert run.project == self.project
        assert run.name == "new-name"
        assert run.description == "new-description"
        assert run.content != self.run.content
        assert run.raw_content == self.run.raw_content
        assert run.meta_info == {META_COPY_ARTIFACTS: {"dirs": [self.run.uuid.hex]}}
        assert run.readme == "new-readme"
        assert set(run.tags) == {"tag1", "tag2"}
        assert run.inputs == {"image": "foo/bar"}
        assert run.cloning_kind == V1CloningKind.COPY
        assert run.original == self.run

        # Copy with uploads
        self.run.meta_info[META_UPLOAD_ARTIFACTS] = "foo"
        self.run.save()
        run = operations.copy_run(
            run=self.run,
            user_id=self.user2.id,
            name="new-name",
            description="new-description",
            content={"trigger": "all_done"},
            readme="new-readme",
            tags=["tag1", "tag2"],
        )
        assert run.user != self.run.user
        assert run.user == self.user2
        assert run.project == self.project
        assert run.name == "new-name"
        assert run.description == "new-description"
        assert run.content != self.run.content
        assert run.raw_content == self.run.raw_content
        assert run.meta_info == {
            META_UPLOAD_ARTIFACTS: "foo",
            META_COPY_ARTIFACTS: {"dirs": [self.run.uuid.hex]},
        }
        assert run.readme == "new-readme"
        assert set(run.tags) == {"tag1", "tag2"}
        assert run.inputs == {"image": "foo/bar"}
        assert run.cloning_kind == V1CloningKind.COPY
        assert run.original == self.run

        # Copy with uploads and specific fields
        self.run.meta_info[META_UPLOAD_ARTIFACTS] = "foo"
        self.run.save()
        run = operations.copy_run(
            run=self.run,
            user_id=self.user2.id,
            name="new-name",
            description="new-description",
            content={"trigger": "all_done"},
            readme="new-readme",
            tags=["tag1", "tag2"],
            meta_info={
                META_COPY_ARTIFACTS: {
                    "dirs": ["{}/resources".format(self.run.uuid.hex)]
                }
            },
        )
        assert run.user != self.run.user
        assert run.user == self.user2
        assert run.project == self.project
        assert run.name == "new-name"
        assert run.description == "new-description"
        assert run.content != self.run.content
        assert run.raw_content == self.run.raw_content
        assert run.meta_info == {
            META_UPLOAD_ARTIFACTS: "foo",
            META_COPY_ARTIFACTS: {"dirs": ["{}/resources".format(self.run.uuid.hex)]},
        }
        assert run.readme == "new-readme"
        assert set(run.tags) == {"tag1", "tag2"}
        assert run.inputs == {"image": "foo/bar"}
        assert run.cloning_kind == V1CloningKind.COPY
        assert run.original == self.run

    @patch("haupt.common.auditor.record")
    def test_verbatim_params_survive_storage_and_prepare(self, auditor_record):
        values = get_fxt_job_with_inputs()
        values["params"]["cfg"] = {"value": {"id": "123"}, "verbatim": True}
        values["params"]["tag"] = {"value": None, "verbatim": True}
        values["component"]["inputs"] += [
            {"name": "cfg", "type": "dict"},
            {"name": "tag", "type": "str", "isOptional": True},
        ]
        run = operations.init_and_save_run(
            project_id=self.project.id,
            op_spec=OperationSpecification.read(values=values),
            user_id=self.user.id,
        )
        run.refresh_from_db()

        params = {k: V1Param.read(v) for k, v in run.params.items()}
        assert params["cfg"] == V1Param(value={"id": "123"}, verbatim=True)
        assert params["tag"] == V1Param(value=None, verbatim=True)
        # Prepare applies the stored params to the stored spec
        compiled = V1CompiledOperation.read(run.content)
        compiled.apply_params(params=params)
        compiled = CompiledOperationSpecification.apply_operation_contexts(compiled)
        inputs = {io.name: io.value for io in compiled.inputs}
        assert inputs["cfg"] == {"id": "123"}

    @patch("haupt.common.auditor.record")
    def test_resume_run(self, auditor_record):
        run = operations.resume_run(run=self.run)
        assert auditor_record.call_count == 2
        call_args_list = auditor_record.call_args_list
        assert call_args_list[0][0] == ()
        assert call_args_list[1][0] == ()
        assert call_args_list[0][1]["event_type"] == run_events.RUN_NEW_STATUS
        assert call_args_list[1][1]["event_type"] == run_events.RUN_RESUMED
        assert run.user == self.run.user
        assert run.kind == self.run.kind
        assert run.project == self.run.project
        assert run.name == self.run.name
        assert run.description == self.run.description
        assert run.content == self.run.content
        assert run.raw_content == self.run.raw_content
        assert run.readme == self.run.readme
        assert run.tags == self.run.tags
        assert run.status == V1Statuses.RESUMING
        assert run.cloning_kind is None
        assert run.original is None
        assert run.inputs == {"image": "foo/bar"}

        user = UserFactory()
        run = operations.resume_run(
            run=self.run,
            user_id=user.id,
            name="new-name",
            description="new-description",
            content={"trigger": "all_done"},
            readme="new-readme",
            tags=["tag1", "tag2"],
        )
        assert run.user == user
        assert run.project == self.project
        assert run.name == "new-name"
        assert run.description == "new-description"
        assert run.content == self.run.content
        assert run.raw_content == self.run.raw_content
        assert run.readme == "new-readme"
        assert set(run.tags) == {"tag1", "tag2"}
        assert run.cloning_kind is None
        assert run.original is None

    @patch("haupt.common.auditor.record")
    def test_restart_run(self, auditor_record):
        run = operations.restart_run(run=self.run)
        assert auditor_record.call_count == 1
        call_args, call_kwargs = auditor_record.call_args
        assert call_kwargs["event_type"] == run_events.RUN_CREATED
        assert run.kind == self.run.kind
        assert run.user == self.run.user
        assert run.project == self.run.project
        assert run.name == self.run.name
        assert run.description == self.run.description
        assert run.content == self.run.content
        assert run.meta_info == {}
        assert run.readme == self.run.readme
        assert run.tags == self.run.tags
        assert run.cloning_kind == V1CloningKind.RESTART
        assert run.original == self.run

        # Test restart with updated info
        run = operations.restart_run(
            run=self.run,
            user_id=self.user.id,
            name="new-name",
            description="new-description",
            content={"trigger": "all_done"},
            readme="new-readme",
        )
        assert run.user == self.user
        assert run.project == self.project
        assert run.name == "new-name"
        assert run.description == "new-description"
        assert run.content != self.run.content
        assert run.raw_content == self.run.raw_content
        assert run.readme == "new-readme"
        assert set(run.tags) == {"tag1", "tag2"}
        assert run.cloning_kind == V1CloningKind.RESTART
        assert run.original == self.run
        assert run.meta_info == {}

        # Restart with patch strategy
        job = V1CompiledOperation.read(self.run.content)
        assert job.run.container.command == ["foo"]
        assert job.run.container.args == ["foo"]
        run = operations.restart_run(
            run=self.run,
            user_id=self.user.id,
            name="new-name",
            description="new-description",
            content={
                "patchStrategy": "replace",
                "runPatch": {"container": {"command": ["bar"], "args": ["bar"]}},
            },
            readme="new-readme",
        )
        assert run.user == self.user
        assert run.project == self.project
        assert run.name == "new-name"
        assert run.description == "new-description"
        assert run.content != self.run.content
        assert run.raw_content == self.run.raw_content
        assert run.readme == "new-readme"
        assert set(run.tags) == {"tag1", "tag2"}
        assert run.cloning_kind == V1CloningKind.RESTART
        assert run.original == self.run
        job = V1CompiledOperation.read(run.content)
        assert job.run.container.command == ["bar"]
        assert job.run.container.args == ["bar"]

        # Restart with upload
        self.run.meta_info[META_UPLOAD_ARTIFACTS] = "foo"
        self.run.save()
        run = operations.restart_run(
            run=self.run,
            user_id=self.user.id,
            name="new-name",
            description="new-description",
            content={"trigger": "all_done"},
            readme="new-readme",
        )
        assert run.user == self.user
        assert run.project == self.project
        assert run.name == "new-name"
        assert run.description == "new-description"
        assert run.content != self.run.content
        assert run.raw_content == self.run.raw_content
        assert run.readme == "new-readme"
        assert set(run.tags) == {"tag1", "tag2"}
        assert run.cloning_kind == V1CloningKind.RESTART
        assert run.original == self.run
        assert run.meta_info == {
            META_UPLOAD_ARTIFACTS: "foo",
            META_COPY_ARTIFACTS: {"dirs": ["{}/foo".format(self.run.uuid.hex)]},
        }

    def test_clone_run_with_mounts(self):
        values = get_fxt_job_with_inputs()
        values["mount"] = ["./src:code", "./data:datasets", "./notes"]
        original = operations.init_and_save_run(
            project_id=self.project.id,
            op_spec=OperationSpecification.read(values=values),
            user_id=self.user.id,
        )
        uuid = original.uuid.hex
        mount_dirs = ["{}/code".format(uuid), "{}/datasets".format(uuid)]

        # Restart copies each mount with a destination
        run = operations.restart_run(run=original)
        assert run.meta_info == {META_COPY_ARTIFACTS: {"dirs": mount_dirs}}

        # Restart copies the upload and the mounts
        original.meta_info = {META_UPLOAD_ARTIFACTS: "foo"}
        original.save()
        run = operations.restart_run(run=original)
        assert run.meta_info == {
            META_UPLOAD_ARTIFACTS: "foo",
            META_COPY_ARTIFACTS: {"dirs": ["{}/foo".format(uuid)] + mount_dirs},
        }

        # Explicit copy artifacts win
        explicit = {"dirs": ["{}/resources".format(uuid)]}
        run = operations.restart_run(
            run=original, meta_info={META_COPY_ARTIFACTS: explicit}
        )
        assert run.meta_info[META_COPY_ARTIFACTS] == explicit

        # Copy keeps copying the whole run
        run = operations.copy_run(run=original)
        assert run.meta_info[META_COPY_ARTIFACTS] == {"dirs": [uuid]}
