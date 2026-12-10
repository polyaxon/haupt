from mock import MagicMock, patch
import uuid

from django.test import TestCase

from haupt.orchestration.scheduler.resolver import SchedulingResolver
from polyaxon._constants.metadata import (
    META_ANCHOR,
    META_COPY_ARTIFACTS,
    META_UPLOAD_ARTIFACTS,
)
from polyaxon._polyaxonfile import OperationSpecification
from polyaxon._utils.fixtures import get_fxt_job_with_inputs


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

    def test_without_uploads(self):
        run = self._make_run()
        assert SchedulingResolver._pass_down_uploaded_artifacts(run) == {}

    def test_upload(self):
        run = self._make_run(meta_info={META_UPLOAD_ARTIFACTS: "foo"})
        assert SchedulingResolver._pass_down_uploaded_artifacts(run) == {
            META_UPLOAD_ARTIFACTS: "foo",
            META_COPY_ARTIFACTS: {"dirs": [run.uuid.hex]},
        }

    def test_mounts(self):
        # A mount without a destination lands in the run root, copied with it
        run = self._make_run(mount=["./notes"])
        assert SchedulingResolver._pass_down_uploaded_artifacts(run) == {
            META_COPY_ARTIFACTS: {"dirs": [run.uuid.hex]},
        }

    def test_child_uses_controller(self):
        controller = self._make_run(mount=["./src:code"])
        child = MagicMock()
        child.controller_id = 1
        child.controller = controller
        assert SchedulingResolver._pass_down_uploaded_artifacts(child) == {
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
            assert SchedulingResolver._pass_down_uploaded_artifacts(pipeline) == {
                META_COPY_ARTIFACTS: {"dirs": [anchor.uuid.hex]},
            }
