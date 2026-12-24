import os
import pytest
import tempfile
from unittest.mock import AsyncMock, patch

from django.test.client import MULTIPART_CONTENT
import fsspec

from clipped.utils.json import orjson_dumps
from clipped.utils.paths import create_path, create_tarfile_from_path
from haupt.streams.connections.fs import AppFS
from polyaxon import settings
from polyaxon._utils.test_utils import create_tmp_files, set_store
from polyaxon.api import STREAMS_V1_LOCATION
from tests.base.case import BaseTest


@pytest.mark.artifacts_mark
class TestArtifactsEndpoints(BaseTest):
    def setUp(self):
        super().setUp()
        self.store_root = set_store()
        self.run_path = os.path.join(self.store_root, "uuid")
        # Create run artifacts path and some files
        create_path(self.run_path)
        create_tmp_files(self.run_path)

        self.base_url = (
            STREAMS_V1_LOCATION + "namespace/owner/project/runs/uuid/artifacts"
        )

    def upload_folder(self, path, filename):
        folder = tempfile.mkdtemp()
        filepath = os.path.join(folder, filename)
        open(filepath, "w").close()
        with create_tarfile_from_path([filepath], "upload", relative_to=folder) as tar:
            with open(tar, "rb") as upload_file:
                response = self.client.post(
                    self.base_url,
                    data={
                        "upload_file": upload_file,
                        "json": orjson_dumps({"path": path}),
                    },
                    content_type=MULTIPART_CONTENT,
                )
        assert response.status_code == 200

    def test_download_artifacts_path_traversal(self):
        traversal_paths = [
            "../../etc/passwd",
            "foo/../../etc/passwd",
        ]
        for p in traversal_paths:
            response = self.client.get(self.base_url + "?path=" + p)
            assert response.status_code == 400

    def test_delete_artifacts_path_traversal(self):
        traversal_paths = [
            "../../etc/passwd",
            "foo/../../etc/passwd",
        ]
        for p in traversal_paths:
            response = self.client.delete(self.base_url + "?path=" + p)
            assert response.status_code == 400

    def test_download_artifacts(self):
        filepath = os.path.join(settings.CLIENT_CONFIG.archives_root, "uuid.tar.gz")
        assert os.path.exists(filepath) is False
        response = self.client.get(self.base_url)
        assert response.status_code == 200
        assert os.path.exists(filepath) is True
        assert response.headers["Content-Type"] == ""
        assert response.headers["X-Accel-Redirect"] == filepath
        assert response.headers[
            "Content-Disposition"
        ] == 'attachment; filename="{}"'.format("uuid.tar.gz")

    def test_delete_artifacts(self):
        # Created nested path
        nested_path = os.path.join(self.run_path, "foo")
        create_path(nested_path)
        create_tmp_files(nested_path)
        subpath = os.path.join(self.run_path, "foo")

        assert os.path.exists(self.run_path) is True
        assert os.path.exists(subpath) is True
        response = self.client.delete(self.base_url + "?path=foo")
        assert response.status_code == 204
        assert os.path.exists(self.run_path) is True
        assert os.path.exists(subpath) is False

        response = self.client.delete(self.base_url)
        assert response.status_code == 204
        assert os.path.exists(self.run_path) is False

    def test_upload_to_the_run_folder_keeps_its_files(self):
        self.upload_folder("code", "train.py")
        # Both are the run's folder
        self.upload_folder("", "a.txt")
        self.upload_folder("/", "b.txt")

        files = ["file{}.txt".format(i) for i in range(4)]
        assert sorted(os.listdir(self.run_path)) == ["a.txt", "b.txt", "code", *files]
        assert os.listdir(os.path.join(self.run_path, "code")) == ["train.py"]

    def test_upload_to_a_named_folder_replaces_it(self):
        self.upload_folder("code", "old.py")
        self.upload_folder("code", "new.py")
        assert os.listdir(os.path.join(self.run_path, "code")) == ["new.py"]

    def test_upload_to_the_run_folder_of_a_bucket(self):
        fs = fsspec.filesystem("memory")
        fs.pipe("/bucket/uuid/outputs/model", b"")
        self.addCleanup(fs.rm, "/bucket", recursive=True)
        # `self.run_path` is a temporary copy here, so its old files aren't sent
        with (
            patch.object(AppFS, "get_fs", AsyncMock(return_value=fs)),
            patch.object(AppFS, "get_fs_root_path", return_value="/bucket"),
        ):
            self.upload_folder("", "a.txt")
            self.upload_folder("/", "b.txt")
        assert sorted(fs.find("/bucket")) == [
            "/bucket/uuid/a.txt",
            "/bucket/uuid/b.txt",
            "/bucket/uuid/outputs/model",
        ]
