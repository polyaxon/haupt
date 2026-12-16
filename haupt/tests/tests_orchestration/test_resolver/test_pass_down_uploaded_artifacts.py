from mock import MagicMock, patch
import uuid

from django.test import TestCase

from haupt.orchestration.scheduler.resolver import SchedulingResolver
from polyaxon._constants.metadata import (
    META_ANCHOR,
    META_COPY_ARTIFACTS,
    META_DESTINATION_IMAGE,
    META_UPLOAD_ARTIFACTS,
)
from polyaxon._polyaxonfile import OperationSpecification
from polyaxon._utils.fixtures import get_fxt_job_with_inputs
from polyaxon.exceptions import PolyaxonCompilerError
from polyaxon.schemas import (
    V1CompiledOperation,
    V1Mount,
    V1RunKind,
    V1RunPending,
    V1Statuses,
)


RUN_ARTIFACTS = "{{ globals.run_artifacts_path }}"


def _get_dag_content(mount=None):
    return OperationSpecification.compile_operation(
        OperationSpecification.read(
            values={
                "version": 1.1,
                "kind": "operation",
                "component": {"mount": mount, "run": {"kind": "dag"}},
            }
        )
    ).to_json()


def _get_resolver(run, compiled_operation):
    return SchedulingResolver(
        run=run,
        compiled_operation=compiled_operation,
        owner_name="owner",
        project_name="project",
        project_uuid=None,
        run_name=None,
        run_uuid=None,
        run_path=None,
        params=None,
    )


class TestPassDownUploadedArtifacts(TestCase):
    @staticmethod
    def _make_run(meta_info=None, mount=None):
        values = get_fxt_job_with_inputs()
        if mount:
            values["mount"] = mount
        run = MagicMock()
        run.controller_id = None
        run.is_manual_pipeline = False
        run.uuid = uuid.uuid4()
        run.meta_info = meta_info or {}
        run.content = OperationSpecification.compile_operation(
            OperationSpecification.read(values=values)
        ).to_json()
        return run

    @staticmethod
    def _pass_down_uploaded_artifacts(run):
        # Where its code is, then what passes down from it
        return SchedulingResolver._pass_down_uploaded_artifacts(
            *SchedulingResolver._get_code_source(run)
        )

    def test_without_uploads(self):
        run = self._make_run()
        assert self._pass_down_uploaded_artifacts(run) == {}

    def test_upload(self):
        run = self._make_run(meta_info={META_UPLOAD_ARTIFACTS: "foo"})
        assert self._pass_down_uploaded_artifacts(run) == {
            META_UPLOAD_ARTIFACTS: "foo",
            META_COPY_ARTIFACTS: {"dirs": [run.uuid.hex]},
        }

    def test_mounts(self):
        # A mount without a destination lands in the run root, copied with it
        run = self._make_run(mount=["./notes"])
        assert self._pass_down_uploaded_artifacts(run) == {
            META_COPY_ARTIFACTS: {"dirs": [run.uuid.hex]},
        }

    def test_child_uses_controller(self):
        controller = self._make_run(mount=["./src:code"])
        child = MagicMock()
        child.controller_id = 1
        child.controller = controller
        assert self._pass_down_uploaded_artifacts(child) == {
            META_COPY_ARTIFACTS: {"dirs": [controller.uuid.hex]},
        }

    def test_manual_pipeline_uses_its_anchor(self):
        # The upload is in the anchor's folder, not the pipeline's
        anchor = self._make_run(mount=["./src:code"])
        pipeline = self._make_run()
        pipeline.is_manual_pipeline = True
        pipeline.meta_info = {META_ANCHOR: anchor.uuid.hex}
        with patch(
            "haupt.orchestration.scheduler.resolver.get_pipeline_anchor",
            return_value=anchor,
        ):
            assert self._pass_down_uploaded_artifacts(pipeline) == {
                META_COPY_ARTIFACTS: {"dirs": [anchor.uuid.hex]},
            }

    def test_tuners_skip_uploads(self):
        matrix = self._make_run(meta_info={META_UPLOAD_ARTIFACTS: "foo"})
        matrix.is_dag = False
        trial, tuner = MagicMock(), MagicMock()
        for run, runtime in [(trial, V1RunKind.JOB), (tuner, V1RunKind.TUNER)]:
            run.pipeline = matrix
            run.status = V1Statuses.CREATED
            run.runtime = runtime
            run.meta_info = {}
            _get_resolver(run, MagicMock()).resolve_pipeline()
        # The trial copies the matrix's uploads, the tuner runs Polyaxon's code
        assert trial.meta_info == {
            META_UPLOAD_ARTIFACTS: "foo",
            META_COPY_ARTIFACTS: {"dirs": [matrix.uuid.hex]},
        }
        assert tuner.meta_info == {}

    def test_dag_runs_read_their_pipeline_once(self):
        # Its settings and its code come from the same read
        pipeline = self._make_run()
        pipeline.is_dag = True
        pipeline.content = _get_dag_content(mount=["./src:code"])
        run = MagicMock()
        run.pipeline = pipeline
        run.status = V1Statuses.CREATED
        run.runtime = V1RunKind.JOB
        run.meta_info = {}
        resolver = _get_resolver(
            run,
            OperationSpecification.compile_operation(
                OperationSpecification.read(values=get_fxt_job_with_inputs())
            ),
        )
        with patch.object(
            SchedulingResolver,
            "_read_pipeline_spec",
            wraps=SchedulingResolver._read_pipeline_spec,
        ) as read_pipeline_spec:
            resolver.resolve_pipeline()
        assert read_pipeline_spec.call_count == 1
        assert run.meta_info == {META_COPY_ARTIFACTS: {"dirs": [pipeline.uuid.hex]}}


class TestPassDownMounts(TestCase):
    @staticmethod
    def _make_pipeline(mount=None):
        # A local call's pipeline holds its upload; a pod's pipeline has none
        pipeline = TestPassDownUploadedArtifacts._make_run()
        pipeline.content = _get_dag_content(mount=mount)
        pipeline.is_dag = True
        pipeline.is_manual_pipeline = True
        pipeline.name = "main"
        return pipeline

    @staticmethod
    def _pass_down_mounts(pipeline, mounts):
        run = MagicMock()
        run.name = "train"
        resolver = _get_resolver(run, V1CompiledOperation.model_construct(mount=mounts))
        return resolver._pass_down_mounts(
            *SchedulingResolver._get_code_source(pipeline)
        )

    @staticmethod
    def _get_paths(preset):
        (init,) = preset["runPatch"]["init"]
        return init["paths"]

    def test_mounts_pick_from_the_pipelines_upload(self):
        pipeline = self._make_pipeline(mount=[".:code"])
        preset = self._pass_down_mounts(
            pipeline, ["./src:code", "./config.yaml:config", "./notes", ".:all"]
        )
        holder = pipeline.uuid.hex
        assert self._get_paths(preset) == [
            ["{}/code/src".format(holder), "{}/code/".format(RUN_ARTIFACTS)],
            # Into a folder, as its own upload would put it
            ["{}/code/config.yaml".format(holder), "{}/config/".format(RUN_ARTIFACTS)],
            ["{}/code/notes".format(holder), "{}/".format(RUN_ARTIFACTS)],
            ["{}/code".format(holder), "{}/all/".format(RUN_ARTIFACTS)],
        ]

    def test_mounts_pick_the_deepest_upload(self):
        # A file's upload has it even if `.polyaxonignore` leaves it out of `.`
        for pipeline_mount in [
            [".:code", "./config.yaml:config"],
            ["./config.yaml:config", ".:code"],
        ]:
            pipeline = self._make_pipeline(mount=pipeline_mount)
            preset = self._pass_down_mounts(pipeline, ["./config.yaml:cfg"])
            assert self._get_paths(preset) == [
                [
                    "{}/config".format(pipeline.uuid.hex),
                    "{}/cfg/".format(RUN_ARTIFACTS),
                ],
            ], pipeline_mount

    def test_mounts_without_from_pick_where_python_starts(self):
        # As its own upload would: `from` defaults to `.`
        pipeline = self._make_pipeline(mount=[".:code", "./data:datasets"])
        preset = self._pass_down_mounts(pipeline, [V1Mount(path_to="snapshot")])
        assert self._get_paths(preset) == [
            ["{}/code".format(pipeline.uuid.hex), "{}/snapshot/".format(RUN_ARTIFACTS)],
        ]

    def test_mounts_of_the_uploads_root_copy_first(self):
        # A bare mount lands in the upload's root: picking it copies all of it
        pipeline = self._make_pipeline(mount=[".:code", "./config.yaml"])
        preset = self._pass_down_mounts(pipeline, ["./src:code", "./config.yaml"])
        holder = pipeline.uuid.hex
        assert self._get_paths(preset) == [
            [holder, "{}/".format(RUN_ARTIFACTS)],
            ["{}/code/src".format(holder), "{}/code/".format(RUN_ARTIFACTS)],
        ]

    def test_mounts_pick_from_the_anchors_upload(self):
        # A pipeline started in a pod: its anchor's mounts, then `polyaxon run -u`
        pipeline = self._make_pipeline()
        anchor = TestPassDownUploadedArtifacts._make_run(
            meta_info={META_UPLOAD_ARTIFACTS: "uploads"}, mount=["./lib:lib"]
        )
        with patch(
            "haupt.orchestration.scheduler.resolver.get_pipeline_anchor",
            return_value=anchor,
        ):
            preset = self._pass_down_mounts(pipeline, ["./src:code", "./lib/x:x"])
        assert self._get_paths(preset) == [
            [
                "{}/uploads/src".format(anchor.uuid.hex),
                "{}/code/".format(RUN_ARTIFACTS),
            ],
            ["{}/lib/x".format(anchor.uuid.hex), "{}/x/".format(RUN_ARTIFACTS)],
        ]

    def test_unmounted_runs_copy_the_pipelines_upload(self):
        pipeline = self._make_pipeline(mount=[".:code"])
        assert TestPassDownUploadedArtifacts._pass_down_uploaded_artifacts(
            pipeline
        ) == {
            META_COPY_ARTIFACTS: {"dirs": [pipeline.uuid.hex]},
        }

    def test_mounts_not_uploaded_fail_to_compile(self):
        anchor = TestPassDownUploadedArtifacts._make_run()
        anchor.name = "main"
        for pipeline_mount, mount in [
            # A local call without `mount`: neither the pipeline nor its anchor
            (None, "./src:code"),
            ([".:code"], "../src:code"),
            (["./src:code"], "./srcx:code"),
            # Absolute paths differ on the laptop and in each pod
            (["/home/p:code"], "/pod/p/src:code"),
        ]:
            pipeline = self._make_pipeline(mount=pipeline_mount)
            with patch(
                "haupt.orchestration.scheduler.resolver.get_pipeline_anchor",
                return_value=anchor,
            ):
                with self.assertRaises(PolyaxonCompilerError) as e:
                    self._pass_down_mounts(pipeline, [mount])
            assert "which `main` didn't upload: add it to `main`'s mount" in str(
                e.exception
            ), mount

    def test_mounts_of_a_built_anchor_fail_to_compile(self):
        # Its upload went to its builder: its folder has none
        anchor = TestPassDownUploadedArtifacts._make_run(
            meta_info={META_DESTINATION_IMAGE: "registry/main:1"},
            mount=[".:uploads"],
        )
        anchor.name = "main"
        with patch(
            "haupt.orchestration.scheduler.resolver.get_pipeline_anchor",
            return_value=anchor,
        ):
            with self.assertRaises(PolyaxonCompilerError) as e:
                self._pass_down_mounts(self._make_pipeline(), [".:code"])
        assert "`main` runs in an image built from its code" in str(e.exception)

    def test_mounts_outside_the_run_fail_to_compile(self):
        # As its own upload would
        pipeline = self._make_pipeline(mount=[".:code"])
        with self.assertRaises(PolyaxonCompilerError) as e:
            self._pass_down_mounts(pipeline, ["./src:../data"])
        assert "`train` mounts `./src` to `../data`, outside its folder" in str(
            e.exception
        )

    def test_runs_uploading_their_code_take_none(self):
        # An API run created pending upload in the pipeline brings its own code
        pipeline = self._make_pipeline(mount=["./src:code"])
        run = MagicMock()
        run.pipeline = pipeline
        run.status = V1Statuses.CREATED
        run.runtime = V1RunKind.JOB
        run.pending = V1RunPending.UPLOAD
        run.meta_info = {}
        values = get_fxt_job_with_inputs()
        values["mount"] = ["./lib:lib"]
        resolver = _get_resolver(
            run,
            OperationSpecification.compile_operation(
                OperationSpecification.read(values=values)
            ),
        )
        resolver.resolve_pipeline()
        # Neither its pipeline's whole upload nor its mounts from it
        assert run.meta_info == {}
        assert [init.paths for init in resolver.compiled_operation.run.init] == [None]
