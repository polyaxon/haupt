import os
import tempfile
from unittest.mock import patch

from rest_framework import status

from haupt.common.apis.index.health import HealthView
from polyaxon._config.spec import ConfigSpec
from tests.base.case import BaseTest


class TestHealthView(BaseTest):
    @patch.object(ConfigSpec, "_ALLOW_FILES", False)
    def test_checks_the_version_when_files_are_off(self):
        health_file = os.path.join(tempfile.mkdtemp(), ".compatibility")
        with (
            patch.object(HealthView, "HEALTH_FILE", health_file),
            patch(
                "haupt.common.apis.index.health.get_compatibility", return_value=None
            ) as get_compatibility,
        ):
            for _ in range(2):
                assert self.client.get("/healthz/").status_code == status.HTTP_200_OK
        # The second call finds the last check in the file
        get_compatibility.assert_called_once()
