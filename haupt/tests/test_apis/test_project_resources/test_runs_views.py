from datetime import timedelta
import os
import pytest
from unittest.mock import patch
import uuid

from django.conf import settings
from rest_framework import status

from clipped.utils.json import orjson_dumps
from clipped.utils.serialization import datetime_deserialize
from clipped.utils.tz import now
from haupt.apis.serializers.artifacts import (
    RunArtifactLightSerializer,
    RunArtifactSerializer,
)
from haupt.apis.serializers.runs import (
    BookmarkedRunSerializer,
    BookmarkedTimelineRunSerializer,
    GraphRunSerializer,
    OfflineRunSerializer,
    OperationCreateSerializer,
)
from haupt.db.factories.artifacts import ArtifactFactory
from haupt.db.factories.projects import ProjectFactory
from haupt.db.factories.runs import RunFactory
from haupt.db.managers.flows import get_run_graph
from haupt.db.managers.live_state import archive_run, restore_run
from haupt.db.models.artifacts import Artifact, ArtifactLineage
from haupt.db.models.bookmarks import Bookmark
from haupt.db.models.projects import Project
from haupt.db.models.run_edges import RunEdge
from haupt.db.models.runs import Run
from haupt.db.queries.artifacts import project_runs_artifacts
from haupt.orchestration import operations
from haupt.orchestration.scheduler.manager import SchedulingManager
from polyaxon import settings as polyaxon_settings
from polyaxon._connections import V1BucketConnection, V1Connection, V1ConnectionKind
from polyaxon._constants.metadata import (
    META_CONCURRENCY,
    META_COPY_ARTIFACTS,
    META_HAS_JOBS,
    META_HAS_MATRICES,
    META_UPLOAD_ARTIFACTS,
)
from polyaxon._polyaxonfile import (
    CompiledOperationSpecification,
    OperationSpecification,
)
from polyaxon._schemas.agent import AgentConfig
from polyaxon.api import API_V1
from polyaxon.schemas import (
    LiveState,
    ManagedBy,
    V1CloningKind,
    V1MatrixKind,
    V1RunEdgeKind,
    V1RunKind,
    V1RunPending,
    V1Statuses,
)
from tests.base.case import BaseTest
from traceml.artifacts import V1ArtifactKind


@pytest.mark.projects_resources_mark
class TestProjectRunsInvalidateViewV1(BaseTest):
    model_class = Run
    factory_class = RunFactory

    def setUp(self):
        super().setUp()
        self.project = ProjectFactory()
        self.objects = [
            self.factory_class(project=self.project, state=self.project.uuid)
            for _ in range(3)
        ]
        self.objects.append(self.factory_class(project=self.project, user=self.user))

        project = ProjectFactory()
        self.another_object = self.factory_class(project=project, user=self.user)
        self.url = "/{}/{}/{}/runs/invalidate/".format(
            API_V1, self.user.username, self.project.name
        )
        self.queryset = self.model_class.objects.filter(project=self.project).order_by(
            "created_at"
        )

    def test_invalidate(self):
        data = {"uuids": [self.objects[0].uuid.hex, self.objects[1].uuid.hex]}
        assert list(self.queryset.values_list("state", flat=True)) == [
            self.project.uuid,
            self.project.uuid,
            self.project.uuid,
            None,
        ]
        assert self.another_object.state is None
        resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_200_OK
        assert list(self.queryset.values_list("state", flat=True)) == [
            None,
            None,
            self.project.uuid,
            None,
        ]
        self.another_object.refresh_from_db()
        assert self.another_object.state is None


@pytest.mark.projects_resources_mark
class TestProjectRunsBookmarkViewV1(BaseTest):
    model_class = Run
    factory_class = RunFactory

    def setUp(self):
        super().setUp()
        self.project = ProjectFactory()
        self.objects = [
            self.factory_class(
                project=self.project, user=self.user, state=self.project.uuid
            )
            for _ in range(4)
        ]
        # Bookmark one
        Bookmark.objects.create(content_object=self.objects[0])
        # Unbookmkar one
        Bookmark.objects.create(content_object=self.objects[1], enabled=False)
        self.url = "/{}/{}/{}/runs/bookmark/".format(
            API_V1, self.user.username, self.project.name
        )

    def test_bookmark(self):
        data = {
            "uuids": [
                self.objects[0].uuid.hex,
                self.objects[1].uuid.hex,
                self.objects[2].uuid.hex,
            ]
        }
        assert list(Bookmark.objects.values_list("enabled", flat=True)) == [True, False]
        resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_200_OK
        assert list(Bookmark.objects.values_list("enabled", flat=True)) == [
            True,
            True,
            True,
        ]
        assert Bookmark.objects.count() == 3


@pytest.mark.projects_resources_mark
class TestProjectRunsTagViewV1(BaseTest):
    model_class = Run
    factory_class = RunFactory

    def setUp(self):
        super().setUp()
        self.project = ProjectFactory()
        self.objects = []
        self.objects.append(
            self.factory_class(
                project=self.project,
                user=self.user,
                tags=["tag11"],
            )
        )
        self.objects.append(
            self.factory_class(
                project=self.project,
                user=self.user,
                tags=["new", "tag21", "tag22"],
            )
        )
        self.objects.append(self.factory_class(project=self.project, user=self.user))
        self.objects.append(self.factory_class(project=self.project, user=self.user))
        self.url = "/{}/{}/{}/runs/tag/".format(
            API_V1, self.user.username, self.project.name
        )
        self.queryset = self.model_class.objects.filter(project=self.project).order_by(
            "created_at"
        )

    def test_tag(self):
        data = {
            "uuids": [
                self.objects[0].uuid.hex,
                self.objects[1].uuid.hex,
                self.objects[2].uuid.hex,
            ],
            "tags": ["new", "tags"],
        }
        assert [
            set(i) if i else i for i in self.queryset.values_list("tags", flat=True)
        ] == [{"tag11"}, {"new", "tag21", "tag22"}, None, None]
        resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_200_OK
        assert [
            set(i) if i else i for i in self.queryset.values_list("tags", flat=True)
        ] == [
            {"tag11", "new", "tags"},
            {"new", "tag21", "tag22", "tags"},
            {"new", "tags"},
            None,
        ]


@pytest.mark.projects_resources_mark
class TestProjectRunsStopViewV1(BaseTest):
    model_class = Run
    factory_class = RunFactory

    def setUp(self):
        super().setUp()
        self.project = ProjectFactory()
        self.objects = [
            self.factory_class(project=self.project, user=self.user) for _ in range(4)
        ]
        self.url = "/{}/{}/{}/runs/stop/".format(
            API_V1, self.user.username, self.project.name
        )

    @patch("haupt.common.workers.send")
    def test_stop(self, _):
        for obj in self.objects:
            obj.status = V1Statuses.RUNNING
            obj.save()
        data = {"uuids": [self.objects[0].uuid.hex, self.objects[1].uuid.hex]}
        assert set(Run.objects.only("status").values_list("status", flat=True)) == {
            V1Statuses.RUNNING
        }
        with patch("haupt.common.auditor.record") as auditor_record:
            resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_200_OK
        assert set(Run.objects.only("status").values_list("status", flat=True)) == {
            V1Statuses.STOPPING,
            V1Statuses.RUNNING,
        }

        assert auditor_record.call_count == 4

    @patch("haupt.common.workers.send")
    def test_safe_stop(self, _):
        self.objects[0].status = V1Statuses.QUEUED
        self.objects[0].save()
        self.objects[1].status = V1Statuses.COMPILED
        self.objects[1].save()
        data = {"uuids": [self.objects[0].uuid.hex, self.objects[1].uuid.hex]}
        assert set(Run.objects.only("status").values_list("status", flat=True)) == {
            V1Statuses.QUEUED,
            V1Statuses.COMPILED,
            V1Statuses.CREATED,
        }
        with patch("haupt.common.auditor.record") as auditor_record:
            resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_200_OK
        assert set(Run.objects.only("status").values_list("status", flat=True)) == {
            V1Statuses.STOPPED,
            V1Statuses.STOPPING,
            V1Statuses.CREATED,
        }

        assert auditor_record.call_count == 4


@pytest.mark.projects_resources_mark
class TestProjectRunsSkipViewV1(BaseTest):
    model_class = Run
    factory_class = RunFactory

    def setUp(self):
        super().setUp()
        self.project = ProjectFactory()
        self.objects = [
            self.factory_class(project=self.project, user=self.user) for _ in range(4)
        ]
        self.url = "/{}/{}/{}/runs/skip/".format(
            API_V1, self.user.username, self.project.name
        )

    @patch("haupt.common.workers.send")
    def test_skip(self, _):
        for obj in self.objects:
            obj.status = V1Statuses.COMPILED
            obj.save()
        data = {"uuids": [self.objects[0].uuid.hex, self.objects[1].uuid.hex]}
        assert set(Run.objects.only("status").values_list("status", flat=True)) == {
            V1Statuses.COMPILED
        }
        with patch("haupt.common.auditor.record") as auditor_record:
            resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_200_OK
        assert set(Run.objects.only("status").values_list("status", flat=True)) == {
            V1Statuses.SKIPPED,
            V1Statuses.COMPILED,
        }

        assert auditor_record.call_count == 4

    @patch("haupt.common.workers.send")
    def test_safe_skip(self, _):
        self.objects[0].status = V1Statuses.ON_SCHEDULE
        self.objects[0].save()
        self.objects[1].status = V1Statuses.COMPILED
        self.objects[1].save()
        data = {"uuids": [self.objects[0].uuid.hex, self.objects[1].uuid.hex]}
        assert set(Run.objects.only("status").values_list("status", flat=True)) == {
            V1Statuses.ON_SCHEDULE,
            V1Statuses.COMPILED,
            V1Statuses.CREATED,
        }
        with patch("haupt.common.auditor.record") as auditor_record:
            resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_200_OK
        assert set(Run.objects.only("status").values_list("status", flat=True)) == {
            V1Statuses.SKIPPED,
            V1Statuses.CREATED,
        }

        assert auditor_record.call_count == 4


@pytest.mark.projects_resources_mark
class TestProjectRunsTransferViewV1(BaseTest):
    model_class = Run
    factory_class = RunFactory

    def setUp(self):
        super().setUp()
        self.project = ProjectFactory()
        self.objects = [
            self.factory_class(project=self.project, user=self.user) for _ in range(4)
        ]
        self.same_owner_project = ProjectFactory()
        self.url = "/{}/{}/{}/runs/transfer/".format(
            API_V1, self.user.username, self.project.name
        )

    @patch("haupt.common.workers.send")
    def test_transfer(self, _):
        data = {
            "uuids": [self.objects[0].uuid.hex, self.objects[1].uuid.hex],
            "project": self.same_owner_project.name,
        }
        assert Run.objects.count() == 4
        assert Run.objects.filter(project=self.project).count() == 4
        assert Run.objects.filter(project=self.same_owner_project).count() == 0
        with patch("haupt.common.auditor.record") as auditor_record:
            resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_200_OK
        assert auditor_record.call_count == 2
        assert Run.objects.count() == 4
        assert Run.objects.filter(project=self.project).count() == 2
        assert Run.objects.filter(project=self.same_owner_project).count() == 2

    @patch("haupt.common.workers.send")
    def test_transfer_same_project(self, _):
        data = {
            "uuids": [self.objects[0].uuid.hex, self.objects[1].uuid.hex],
            "project": self.project.name,
        }
        assert Run.objects.count() == 4
        assert Run.objects.filter(project=self.project).count() == 4
        assert Run.objects.filter(project=self.same_owner_project).count() == 0
        with patch("haupt.common.auditor.record") as auditor_record:
            resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_200_OK
        assert auditor_record.call_count == 0
        assert Run.objects.count() == 4
        assert Run.objects.filter(project=self.project).count() == 4
        assert Run.objects.filter(project=self.same_owner_project).count() == 0

    @patch("haupt.common.workers.send")
    def test_transfer_touches_runs_and_projects(self, _):
        last_week = now() - timedelta(days=7)
        Run.objects.update(updated_at=last_week)
        Project.objects.update(updated_at=last_week)
        data = {
            "uuids": [self.objects[0].uuid.hex, self.objects[1].uuid.hex],
            "project": self.same_owner_project.name,
        }
        with patch("haupt.common.auditor.record"):
            resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_200_OK
        touched = set(
            Run.all.filter(updated_at__gt=last_week).values_list("id", flat=True)
        )
        assert touched == {self.objects[0].id, self.objects[1].id}
        for project in (self.project, self.same_owner_project):
            project.refresh_from_db()
            assert project.updated_at > last_week


@pytest.mark.projects_resources_mark
class TestProjectRunsArchiveViewV1(BaseTest):
    model_class = Run
    factory_class = RunFactory

    def setUp(self):
        super().setUp()
        self.project = ProjectFactory()
        self.objects = [
            self.factory_class(project=self.project, user=self.user) for _ in range(4)
        ]
        self.url = "/{}/{}/{}/runs/archive/".format(
            API_V1, self.user.username, self.project.name
        )

    @patch("haupt.common.workers.send")
    def test_archive(self, _):
        data = {"uuids": [self.objects[0].uuid.hex, self.objects[1].uuid.hex]}
        assert set(Run.all.only("live_state").values_list("live_state", flat=True)) == {
            LiveState.LIVE,
        }
        with patch("haupt.common.auditor.record") as auditor_record:
            resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_200_OK
        assert set(Run.all.only("live_state").values_list("live_state", flat=True)) == {
            LiveState.LIVE,
            LiveState.ARCHIVED,
        }
        assert auditor_record.call_count == 2

    @patch("haupt.common.workers.send")
    def test_archive_stops_pipeline_and_controller_children(self, _):
        parent = self.objects[0]
        pipeline_child = self.factory_class(
            project=self.project,
            user=self.user,
            pipeline=parent,
            status=V1Statuses.RUNNING,
        )
        controller_child = self.factory_class(
            project=self.project,
            user=self.user,
            controller=parent,
            status=V1Statuses.QUEUED,
        )

        data = {"uuids": [parent.uuid.hex]}
        with patch("haupt.common.auditor.record"):
            resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_200_OK

        parent.refresh_from_db()
        assert parent.live_state == LiveState.ARCHIVED
        assert parent.archived_at is not None

        pipeline_child.refresh_from_db()
        assert pipeline_child.live_state == LiveState.ARCHIVED
        assert pipeline_child.status == V1Statuses.STOPPING
        assert pipeline_child.archived_at is not None

        controller_child.refresh_from_db()
        assert controller_child.live_state == LiveState.ARCHIVED
        assert controller_child.status == V1Statuses.STOPPING
        assert controller_child.archived_at is not None

    @patch("haupt.common.workers.send")
    def test_archive_touches_finished_runs(self, _):
        parent = self.objects[0]
        child = self.factory_class(
            project=self.project, user=self.user, pipeline=parent
        )
        last_week = now() - timedelta(days=7)
        Run.objects.update(status=V1Statuses.SUCCEEDED, updated_at=last_week)
        data = {"uuids": [parent.uuid.hex, self.objects[1].uuid.hex]}
        with patch("haupt.common.auditor.record"):
            resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_200_OK
        touched = set(
            Run.all.filter(updated_at__gt=last_week).values_list("id", flat=True)
        )
        assert touched == {parent.id, self.objects[1].id, child.id}


@pytest.mark.projects_resources_mark
class TestProjectRunsRestoreViewV1(BaseTest):
    model_class = Run
    factory_class = RunFactory

    def setUp(self):
        super().setUp()
        self.project = ProjectFactory()
        self.objects = [
            self.factory_class(
                project=self.project,
                user=self.user,
                live_state=LiveState.ARCHIVED,
            )
            for _ in range(4)
        ]
        self.url = "/{}/{}/{}/runs/restore/".format(
            API_V1, self.user.username, self.project.name
        )

    @patch("haupt.common.workers.send")
    def test_restore(self, _):
        data = {"uuids": [self.objects[0].uuid.hex, self.objects[1].uuid.hex]}
        assert set(Run.all.only("live_state").values_list("live_state", flat=True)) == {
            LiveState.ARCHIVED,
        }
        with patch("haupt.common.auditor.record") as auditor_record:
            resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_200_OK
        assert set(Run.all.only("live_state").values_list("live_state", flat=True)) == {
            LiveState.LIVE,
            LiveState.ARCHIVED,
        }
        assert auditor_record.call_count == 2

    @patch("haupt.common.workers.send")
    def test_restore_includes_pipeline_and_controller_children(self, _):
        parent = self.objects[0]
        pipeline_child = self.factory_class(
            project=self.project,
            user=self.user,
            pipeline=parent,
            live_state=LiveState.ARCHIVED,
        )
        controller_child = self.factory_class(
            project=self.project,
            user=self.user,
            controller=parent,
            live_state=LiveState.ARCHIVED,
        )

        data = {"uuids": [parent.uuid.hex]}
        with patch("haupt.common.auditor.record"):
            resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_200_OK

        parent.refresh_from_db()
        assert parent.live_state == LiveState.LIVE
        assert parent.archived_at is None

        pipeline_child.refresh_from_db()
        assert pipeline_child.live_state == LiveState.LIVE
        assert pipeline_child.archived_at is None

        controller_child.refresh_from_db()
        assert controller_child.live_state == LiveState.LIVE
        assert controller_child.archived_at is None

    @patch("haupt.common.workers.send")
    def test_restore_touches_runs(self, _):
        parent = self.objects[0]
        child = self.factory_class(
            project=self.project,
            user=self.user,
            pipeline=parent,
            live_state=LiveState.ARCHIVED,
        )
        last_week = now() - timedelta(days=7)
        Run.all.update(updated_at=last_week)
        data = {"uuids": [parent.uuid.hex, self.objects[1].uuid.hex]}
        with patch("haupt.common.auditor.record"):
            resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_200_OK
        touched = set(
            Run.all.filter(updated_at__gt=last_week).values_list("id", flat=True)
        )
        assert touched == {parent.id, self.objects[1].id, child.id}


@pytest.mark.projects_resources_mark
class TestProjectRunsApproveViewV1(BaseTest):
    model_class = Run
    factory_class = RunFactory

    def setUp(self):
        super().setUp()
        self.project = ProjectFactory()
        # Approval
        self.objects = [
            self.factory_class(
                project=self.project, user=self.user, pending=V1RunPending.APPROVAL
            )
            for _ in range(3)
        ]
        # Cache
        self.objects.append(
            self.factory_class(
                project=self.project, user=self.user, pending=V1RunPending.CACHE
            )
        )
        # Upload
        self.objects.append(
            self.factory_class(
                project=self.project, user=self.user, pending=V1RunPending.UPLOAD
            )
        )
        # Build
        self.objects.append(
            self.factory_class(
                project=self.project, user=self.user, pending=V1RunPending.BUILD
            )
        )
        self.url = "/{}/{}/{}/runs/approve/".format(
            API_V1, self.user.username, self.project.name
        )

    @patch("haupt.common.workers.send")
    def test_approve(self, _):
        assert Run.objects.filter(pending__isnull=True).count() == 0
        data = {
            "uuids": [
                self.objects[0].uuid.hex,
                self.objects[1].uuid.hex,
                self.objects[3].uuid.hex,
                self.objects[4].uuid.hex,
                self.objects[5].uuid.hex,
            ]
        }
        assert set(Run.objects.only("pending").values_list("pending", flat=True)) == {
            V1RunPending.APPROVAL,
            V1RunPending.CACHE,
            V1RunPending.UPLOAD,
            V1RunPending.BUILD,
        }
        with patch("haupt.common.auditor.record") as auditor_record:
            resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_200_OK
        assert Run.objects.filter(pending__isnull=True).count() == 3
        assert set(
            Run.objects.filter(uuid__in=data["uuids"])
            .only("pending")
            .values_list("pending", flat=True)
        ) == {None, V1RunPending.UPLOAD, V1RunPending.BUILD}
        assert set(Run.objects.only("pending").values_list("pending", flat=True)) == {
            V1RunPending.APPROVAL,
            V1RunPending.UPLOAD,
            V1RunPending.BUILD,
            None,
        }
        assert auditor_record.call_count == 3


@pytest.mark.projects_resources_mark
class TestProjectRunsDeleteViewV1(BaseTest):
    model_class = Run
    factory_class = RunFactory

    def setUp(self):
        super().setUp()
        self.project = ProjectFactory()
        self.objects = [
            self.factory_class(project=self.project, user=self.user) for _ in range(3)
        ]

        self.url = "/{}/{}/{}/runs/delete/".format(
            API_V1, self.user.username, self.project.name
        )

    def test_delete_non_managed_auditor(self):
        data = {"uuids": [self.objects[0].uuid.hex, self.objects[1].uuid.hex]}
        assert Run.objects.count() == 3
        with patch("haupt.common.auditor.record") as auditor_record:
            resp = self.client.delete(self.url, data)
        assert resp.status_code == status.HTTP_200_OK
        assert Run.objects.count() == 1
        assert Run.all.count() == 3
        assert auditor_record.call_count == 2

    def test_delete_managed_auditor(self):
        Run.objects.all().update(managed_by=ManagedBy.AGENT)
        data = {"uuids": [self.objects[0].uuid.hex, self.objects[1].uuid.hex]}
        assert Run.objects.count() == 3
        with patch("haupt.common.auditor.record") as auditor_record:
            resp = self.client.delete(self.url, data)
        assert resp.status_code == status.HTTP_200_OK
        assert Run.objects.count() == 1
        assert Run.all.count() == 3
        assert auditor_record.call_count == 2

    def test_delete_worker_send(self):
        Run.objects.all().update(managed_by=ManagedBy.AGENT)
        data = {"uuids": [self.objects[0].uuid.hex, self.objects[1].uuid.hex]}
        assert Run.objects.count() == 3
        with patch("haupt.common.workers.send") as workers_send:
            resp = self.client.delete(self.url, data)
        assert resp.status_code == status.HTTP_200_OK
        assert Run.objects.count() == 1
        assert Run.all.count() == 3
        assert workers_send.call_count == 0

    def test_delete_touches_runs(self):
        last_week = now() - timedelta(days=7)
        Run.objects.update(updated_at=last_week)
        data = {"uuids": [self.objects[0].uuid.hex, self.objects[1].uuid.hex]}
        with patch("haupt.common.auditor.record"):
            resp = self.client.delete(self.url, data)
        assert resp.status_code == status.HTTP_200_OK
        touched = set(
            Run.all.filter(updated_at__gt=last_week).values_list("id", flat=True)
        )
        assert touched == {self.objects[0].id, self.objects[1].id}


@pytest.mark.projects_resources_mark
class TestProjectRunsArtifactsViewV1(BaseTest):
    serializer_class = RunArtifactSerializer
    light_serializer_class = RunArtifactLightSerializer
    model_class = Artifact
    factory_class = ArtifactFactory
    queryset = project_runs_artifacts
    num_objects = 3

    def setUp(self):
        super().setUp()
        self.project = ProjectFactory()
        self.objects = [
            RunFactory(project=self.project, user=self.user) for _ in range(3)
        ]
        self.url = "/{}/polyaxon/{}/runs/artifacts_lineage/".format(
            API_V1,
            self.project.name,
        )
        obj = self.factory_class(name="in1", state=self.project.uuid)
        ArtifactLineage.objects.create(run=self.objects[0], artifact=obj)
        ArtifactLineage.objects.create(run=self.objects[1], artifact=obj)
        obj = self.factory_class(name="in2", state=self.project.uuid)
        ArtifactLineage.objects.create(run=self.objects[0], artifact=obj)
        obj = self.factory_class(name="out1", state=self.project.uuid)
        ArtifactLineage.objects.create(
            run=self.objects[0],
            artifact=obj,
            is_input=False,
        )

        self.query = self.queryset.filter(run__project=self.project)
        if settings.DB_ENGINE_NAME == "sqlite":
            self.query_distinct = self.query.distinct()
        else:
            self.query_distinct = self.query.distinct(
                "is_input",
                "artifact__name",
                "artifact__kind",
            )

    def _assert_equal(self, v1, v2):
        assert {orjson_dumps(i) for i in v1} == {orjson_dumps(i) for i in v2}

    def test_all_get(self):
        resp = self.client.get(self.url)
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 4

        resp = self.client.get(self.url + "?query=run:{}".format(self.objects[1].uuid))
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url
            + "?query=run:{}".format(
                "|".join([self.objects[0].uuid.hex, self.objects[1].uuid.hex])
            )
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 4

        data = resp.data["results"]
        assert len(data) == self.query.count()
        self._assert_equal(data, self.serializer_class(self.query, many=True).data)

    def test_get(self):
        resp = self.client.get(self.url + "?mode=distinct")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 3

        resp = self.client.get(
            self.url + "?mode=distinct&query=run:{}".format(self.objects[1].uuid)
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url
            + "?mode=distinct&query=run:{}".format(
                "|".join([self.objects[0].uuid.hex, self.objects[1].uuid.hex])
            )
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 3

        data = resp.data["results"]
        if settings.DB_ENGINE_NAME == "sqlite":
            assert len(data) == self.query.count() - 1
            assert len(data) == self.query_distinct.count() - 1
            self._assert_equal(
                data, self.light_serializer_class(self.query_distinct, many=True).data
            )
        else:
            assert len(data) == self.query.count() - 1
            assert len(data) == self.query_distinct.count()
            assert (
                data == self.light_serializer_class(self.query_distinct, many=True).data
            )

    @pytest.mark.filterwarnings("ignore::RuntimeWarning")
    def test_get_filter(self):  # pylint:disable=too-many-statements
        # Name
        resp = self.client.get(self.url + "?mode=distinct&query=name:in1")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(self.url + "?mode=distinct&query=name:out1")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(self.url + "?mode=distinct&query=name:out3")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        # Kind
        resp = self.client.get(
            self.url + f"?mode=distinct&query=kind:{V1ArtifactKind.METRIC.value}"
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 3

        resp = self.client.get(
            self.url + f"?mode=distinct&query=kind:{V1ArtifactKind.HISTOGRAM.value}"
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0


@pytest.mark.projects_resources_mark
class TestProjectRunsArtifactsViewV15(TestProjectRunsArtifactsViewV1):
    def setUp(self):
        super().setUp()
        self.url = "/{}/polyaxon/{}/runs/lineage/artifacts/".format(
            API_V1,
            self.project.name,
        )


@pytest.mark.projects_resources_mark
class TestProjectRunsListViewV1(BaseTest):
    serializer_class = BookmarkedRunSerializer
    model_class = Run
    factory_class = RunFactory
    num_objects = 3

    def setUp(self):
        super().setUp()
        self.project = ProjectFactory()

        self.url = "/{}/polyaxon/{}/runs/".format(API_V1, self.project.name)
        self.objects = [
            self.factory_class(
                project=self.project, user=self.user, name="n-{}".format(i)
            )
            for i in range(self.num_objects)
        ]
        self.queryset = self.model_class.objects.filter(project=self.project).order_by(
            "-updated_at"
        )
        # one object that does not belong to the filter
        self.other_project = ProjectFactory()
        self.other_url = "/{}/polyaxon/{}/runs/".format(API_V1, self.other_project.name)
        self.other_object = self.factory_class(
            project=self.other_project,
        )

    def test_get(self):
        resp = self.client.get(self.url)
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()
        assert data == self.serializer_class(self.queryset, many=True).data

        # Test other
        resp = self.client.get(self.other_url)
        assert resp.status_code == status.HTTP_200_OK
        data = resp.data["results"]
        assert len(data) == 1

    def test_get_with_bookmarked_objects(self):
        resp = self.client.get(self.url)
        assert resp.status_code == status.HTTP_200_OK
        self.assertEqual(
            len([1 for obj in resp.data["results"] if obj["bookmarked"] is True]), 0
        )

        Bookmark.objects.create(content_object=self.objects[0])

        resp = self.client.get(self.url)
        assert resp.status_code == status.HTTP_200_OK
        assert (
            len([1 for obj in resp.data["results"] if obj["bookmarked"] is True]) == 1
        )

    def test_pagination(self):
        limit = self.num_objects - 1
        resp = self.client.get("{}?limit={}".format(self.url, limit))
        assert resp.status_code == status.HTTP_200_OK

        next_page = resp.data.get("next")
        assert next_page is not None
        assert resp.data["count"] == self.queryset.count()

        data = resp.data["results"]
        assert len(data) == limit
        assert data == self.serializer_class(self.queryset[:limit], many=True).data

        resp = self.client.get(next_page)
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None

        data = resp.data["results"]
        assert len(data) == 1
        assert data == self.serializer_class(self.queryset[limit:], many=True).data

    def test_get_order(self):
        resp = self.client.get(self.url + "?sort=created_at,updated_at")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()
        assert data != self.serializer_class(self.queryset, many=True).data
        assert (
            data
            == self.serializer_class(
                self.queryset.order_by("created_at", "updated_at"), many=True
            ).data
        )

        resp = self.client.get(self.url + "?sort=-started_at")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()
        assert (
            data
            == self.serializer_class(
                self.queryset.order_by("-started_at"), many=True
            ).data
        )

    def test_get_order_pagination(self):
        queryset = self.queryset.order_by("created_at", "updated_at")
        limit = self.num_objects - 1
        resp = self.client.get(
            "{}?limit={}&{}".format(self.url, limit, "sort=created_at,updated_at")
        )
        assert resp.status_code == status.HTTP_200_OK

        next_page = resp.data.get("next")
        assert next_page is not None
        assert resp.data["count"] == queryset.count()

        data = resp.data["results"]
        assert len(data) == limit
        assert data == self.serializer_class(queryset[:limit], many=True).data

        resp = self.client.get(next_page)
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None

        data = resp.data["results"]
        assert len(data) == 1
        assert data == self.serializer_class(queryset[limit:], many=True).data

    @pytest.mark.filterwarnings("ignore::RuntimeWarning")
    def test_get_filter(self):  # pylint:disable=too-many-statements
        # Wrong filter raises
        resp = self.client.get(self.url + "?query=created_at<2010-01-01")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

        resp = self.client.get(self.url + "?query=created_at:<2010-01-01")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(
            self.url + "?query=created_at:>=2010-01-01,status:Finished"
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(
            self.url + "?query=created_at:>=2010-01-01,status:created|running"
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()
        assert data == self.serializer_class(self.queryset, many=True).data

        # Id
        resp = self.client.get(
            self.url
            + "?query=uuid:{}|{}".format(
                self.objects[0].uuid.hex, self.objects[1].uuid.hex
            )
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 2

        # Name
        self.objects[0].name = "exp_foo"
        self.objects[0].save()

        resp = self.client.get(self.url + "?query=name:exp_foo")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        # Name Regex
        resp = self.client.get(self.url + "?query=name:%foo")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url + "?query=project.name:{}".format(self.project.name)
        )
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        # Bookmarks
        resp = self.client.get(self.url + "?bookmarks=1")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(self.url + "?bookmarks=0")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 3

        # Adding bookmarks
        Bookmark.objects.create(content_object=self.objects[0])
        Bookmark.objects.create(content_object=self.objects[1])

        # Bookmarks
        resp = self.client.get(self.url + "?bookmarks=1")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 2

        resp = self.client.get(self.url + "?bookmarks=0")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        # Bookmarks with filters
        resp = self.client.get(self.url + "?bookmarks=1&query=name:exp_foo")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(self.url + "?bookmarks=0&query=name:exp_foo")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        # Delete all bookmarks
        Bookmark.objects.all().delete()
        resp = self.client.get(self.url + "?bookmarks=1&query=name:exp_foo")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(self.url + "?bookmarks=0&query=name:exp_foo")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        # Archived
        resp = self.client.get(self.url + "?query=live_state:0")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        archive_run(self.objects[0])

        resp = self.client.get(self.url + "?query=live_state:0")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(self.url + "?query=live_state:1")
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects) - 1

        restore_run(self.objects[0])

        resp = self.client.get(self.url + "?query=live_state:0")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(self.url + "?query=live_state:1")
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        # Set metrics
        optimizers = ["sgd", "sgd", "adam"]
        flags = [1, 1, 0]
        bool_flags = [True, True, False]
        int_values = [1, 2, 9]
        float_values = [0.1, 0.2, 0.9]
        if settings.DB_ENGINE_NAME == "sqlite":
            tags = [{"tag1": ""}, {"tag1": "", "tag2": ""}, {"tag2": ""}]
        else:
            tags = [["tag1"], ["tag1", "tag2"], ["tag2"]]
        losses = [0.1, 0.2, 0.9]
        for i, obj in enumerate(self.objects[:3]):
            obj.outputs = {"loss": losses[i]}
            obj.inputs = {
                "optimizer": optimizers[i],
                "flag": flags[i],
                "bool_flag": bool_flags[i],
                "int_value": int_values[i],
                "float_value": float_values[i],
            }
            if i < 2:
                obj.inputs["x'"] = int_values[i]
            obj.tags = tags[i]
            obj.save()

        # Test filters param string
        resp = self.client.get(
            self.url + "?query=created_at:>=2010-01-01,"
            "params.optimizer:sgd,"
            "metrics.loss:0.1,"
            "tags:tag1"
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url + "?query=created_at:>=2010-01-01,"
            "params.optimizer:sgd|adam,"
            "metrics.loss:>=0.2,"
            "tags:tag1|tag2"
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 2

        # Test filters param flag
        resp = self.client.get(
            self.url + "?query=created_at:>=2010-01-01,"
            "params.flag:1,"
            "metrics.loss:0.1,"
            "tags:tag1"
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url + "?query=created_at:>=2010-01-01,"
            "params.flag:1|0,"
            "metrics.loss:>=0.2,"
            "tags:tag1|tag2"
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 2

        # Test filters param bool_flag
        resp = self.client.get(
            self.url + "?query=created_at:>=2010-01-01,"
            "params.bool_flag:true,"
            "metrics.loss:0.1,"
            "tags:tag1"
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url + "?query=created_at:>=2010-01-01,"
            "params.bool_flag:true|false,"
            "metrics.loss:>=0.2,"
            "tags:tag1|tag2"
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 2

        # Test filters param int values
        resp = self.client.get(
            self.url + "?query=created_at:>=2010-01-01,"
            "params.int_value:1,"
            "metrics.loss:0.1,"
            "tags:tag1"
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url + "?query=created_at:>=2010-01-01,"
            "params.int_value:2|9,"
            "metrics.loss:>=0.2,"
            "tags:tag1|tag2"
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 2

        # Test filters param float values
        resp = self.client.get(
            self.url + "?query=created_at:>=2010-01-01,"
            "params.float_value:0.1,"
            "metrics.loss:0.1,"
            "tags:tag1"
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url + "?query=created_at:>=2010-01-01,"
            "params.float_value:0.2|0.9,"
            "metrics.loss:>=0.2,"
            "tags:tag1|tag2"
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 2

        # Order by metrics
        resp = self.client.get(self.url + "?sort=-metrics.loss")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()
        assert data == [
            self.serializer_class(obj).data for obj in reversed(self.objects)
        ]

        resp = self.client.get(self.url + "?sort=metrics.loss")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()
        assert data == [self.serializer_class(obj).data for obj in self.objects]

        # Order by metrics
        resp = self.client.get(self.url + "?sort=-metrics.loss")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()
        assert data == [
            self.serializer_class(obj).data for obj in reversed(self.objects)
        ]

        resp = self.client.get(self.url + "?sort=metrics.loss")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()
        assert data == [self.serializer_class(obj).data for obj in self.objects]

        # Order by params
        resp = self.client.get(self.url + "?sort=-params.optimizer")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()
        assert data[0]["inputs"]["optimizer"] > data[-1]["inputs"]["optimizer"]

        resp = self.client.get(self.url + "?sort=params.optimizer")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()
        assert data[0]["inputs"]["optimizer"] < data[-1]["inputs"]["optimizer"]

        # A key with an apostrophe sorts by its value, missing values last
        resp = self.client.get(self.url + "?sort=-params.x%27")
        assert resp.status_code == status.HTTP_200_OK
        assert [d["inputs"].get("x'") for d in resp.data["results"]] == [2, 1, None]

        resp = self.client.get(self.url + "?sort=params.x%27")
        assert resp.status_code == status.HTTP_200_OK
        values = [d["inputs"].get("x'") for d in resp.data["results"]]
        assert len(values) == len(self.objects)
        assert [v for v in values if v is not None] == [1, 2]

        # Artifacts
        resp = self.client.get(
            self.url + "?query=in_artifact_kind:{}".format(V1ArtifactKind.METRIC.value)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(
            self.url + "?query=artifacts.kind:{}".format(V1ArtifactKind.METRIC.value)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(
            self.url + "?query=in_artifact_kind:~{}".format(V1ArtifactKind.METRIC.value)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        resp = self.client.get(
            self.url + "?query=artifacts.kind:~{}".format(V1ArtifactKind.METRIC.value)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        # Add meta
        self.objects[0].meta_info = {"has_events": True, "kind": V1RunKind.JOB}
        self.objects[0].save()
        self.objects[1].meta_info = {"has_tensorboard": True, "kind": V1RunKind.SERVICE}
        self.objects[1].save()

        resp = self.client.get(self.url + "?query=meta_flags.has_events:1")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(self.url + "?query=meta_flags.has_tensorboard:1")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url + "?query=meta_info.kind:{}".format(V1RunKind.JOB.value)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url + "?query=meta_info.kind:~{}".format(V1RunKind.SERVICE.value)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        # Add artifacts
        obj = ArtifactFactory(name="m1", state=self.project.uuid)
        ArtifactLineage.objects.create(run=self.objects[0], artifact=obj, is_input=True)
        obj = ArtifactFactory(
            name="in1",
            state=self.project.uuid,
            kind=V1ArtifactKind.DOCKERFILE,
        )
        ArtifactLineage.objects.create(
            run=self.objects[0], artifact=obj, is_input=False
        )
        obj = ArtifactFactory(name="m2", state=self.project.uuid)
        ArtifactLineage.objects.create(run=self.objects[1], artifact=obj)

        resp = self.client.get(
            self.url + "?query=in_artifact_kind:{}".format(V1ArtifactKind.METRIC.value)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url + "?query=in_artifact_kind:~{}".format(V1ArtifactKind.METRIC.value)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects) - 1

        resp = self.client.get(
            self.url + "?query=out_artifact_kind:{}".format(V1ArtifactKind.METRIC.value)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url
            + "?query=in_artifact_kind:{}".format(V1ArtifactKind.DOCKERFILE.value)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(
            self.url
            + "?query=out_artifact_kind:{}".format(V1ArtifactKind.DOCKERFILE.value)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        # Add commit
        resp = self.client.get(self.url + "?query=commit:commit1")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(self.url + "?query=commit:~commit1")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        state = uuid.uuid4().hex
        obj = ArtifactFactory(
            name="commit1",
            state=state,
            kind=V1ArtifactKind.CODEREF,
        )
        ArtifactLineage.objects.create(
            run=self.objects[0], artifact=obj, is_input=False
        )

        resp = self.client.get(self.url + "?query=commit:commit1")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(self.url + "?query=artifacts:{}".format(state))
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(self.url + "?query=artifacts.state:{}".format(state))
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(self.url + "?query=artifacts.name:commit1")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(self.url + "?query=commit:~commit1")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects) - 1

        resp = self.client.get(self.url + "?query=artifacts:~{}".format(state))
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects) - 1

        # Upstream/downstream
        resp = self.client.get(
            self.url + "?query=downstream:{}".format(self.objects[0].uuid.hex)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(
            self.url + "?query=downstream.name:{}".format(self.objects[1].name)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(
            self.url + "?query=upstream.name:{}".format(self.objects[2].uuid.hex)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        self.objects[0].upstream_runs.set(self.objects[2:])
        self.objects[1].upstream_runs.set(self.objects[2:])

        resp = self.client.get(
            self.url + "?query=downstream:{}".format(self.objects[0].uuid.hex)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1
        data = resp.data["results"]
        assert data == [self.serializer_class(self.objects[2]).data]

        resp = self.client.get(
            self.url + "?query=downstream.name:{}".format(self.objects[1].name)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1
        data = resp.data["results"]
        assert data == [self.serializer_class(self.objects[2]).data]

        resp = self.client.get(
            self.url + "?query=upstream.id:{}".format(self.objects[2].uuid.hex)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 2
        data = resp.data["results"]
        assert data == [
            self.serializer_class(obj).data
            for obj in self.queryset.filter(id__in={o.id for o in self.objects[:2]})
        ]

    def test_get_runs_for_pipeline(self):
        self.factory_class(
            project=self.project, user=self.user, pipeline=self.objects[0]
        )
        resp = self.client.get(
            self.url + f"?query=pipeline.uuid:{self.objects[0].uuid.hex}"
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 1

    def test_get_runs_for_original(self):
        self.factory_class(
            project=self.project,
            user=self.user,
            cloning_kind=V1CloningKind.CACHE,
            original=self.objects[0],
        )
        self.factory_class(
            project=self.project,
            user=self.user,
            cloning_kind=V1CloningKind.RESTART,
            original=self.objects[0],
        )
        resp = self.client.get(
            self.url + f"?query=original.uuid:{self.objects[0].uuid.hex}"
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 2

        resp = self.client.get(self.url + "?query=cloning_kind:cache")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(self.url + "?query=cloning_kind:cache")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 1

    def test_get_filter_pagination(self):
        limit = self.num_objects - 1
        resp = self.client.get(
            "{}?limit={}&{}".format(
                self.url, limit, "?query=created_at:>=2010-01-01,status:created|running"
            )
        )
        assert resp.status_code == status.HTTP_200_OK

        next_page = resp.data.get("next")
        assert next_page is not None
        assert resp.data["count"] == self.queryset.count()

        data = resp.data["results"]
        assert len(data) == limit
        assert data == self.serializer_class(self.queryset[:limit], many=True).data

        resp = self.client.get(next_page)
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None

        data = resp.data["results"]
        assert len(data) == 1
        assert data == self.serializer_class(self.queryset[limit:], many=True).data

    def test_get_timeline(self):
        resp = self.client.get(self.url + "?mode=timeline")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()
        assert data == BookmarkedTimelineRunSerializer(self.queryset, many=True).data

        # Test other
        resp = self.client.get(self.other_url)
        assert resp.status_code == status.HTTP_200_OK
        data = resp.data["results"]
        assert len(data) == 1

    def test_get_timeline_with_bookmarked_objects(self):
        resp = self.client.get(self.url + "?mode=timeline")
        assert resp.status_code == status.HTTP_200_OK
        self.assertEqual(
            len([1 for obj in resp.data["results"] if obj["bookmarked"] is True]), 0
        )

        Bookmark.objects.create(content_object=self.objects[0])

        resp = self.client.get(self.url + "?mode=timeline")
        assert resp.status_code == status.HTTP_200_OK
        assert (
            len([1 for obj in resp.data["results"] if obj["bookmarked"] is True]) == 1
        )

    @pytest.mark.filterwarnings("ignore::RuntimeWarning")
    def test_get_timeline_filter(self):  # pylint:disable=too-many-statements
        # Wrong filter raises
        resp = self.client.get(self.url + "?mode=timeline&query=created_at<2010-01-01")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

        resp = self.client.get(self.url + "?mode=timeline&query=created_at:<2010-01-01")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(
            self.url + "?mode=timeline&query=created_at:>=2010-01-01,status:Finished"
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(
            self.url
            + "?mode=timeline&query=created_at:>=2010-01-01,status:created|running"
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()
        assert data == BookmarkedTimelineRunSerializer(self.queryset, many=True).data

        # Id
        resp = self.client.get(
            self.url
            + "?mode=timeline&query=uuid:{}|{}".format(
                self.objects[0].uuid.hex, self.objects[1].uuid.hex
            )
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 2

        # Name
        self.objects[0].name = "exp_foo"
        self.objects[0].save()

        resp = self.client.get(self.url + "?mode=timeline&query=name:exp_foo")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        # Name Regex
        resp = self.client.get(self.url + "?mode=timeline&query=name:%foo")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url + "?mode=timeline&query=project.name:{}".format(self.project.name)
        )
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        # Archived
        resp = self.client.get(self.url + "?mode=timeline&query=live_state:0")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        archive_run(self.objects[0])

        resp = self.client.get(self.url + "?mode=timeline&query=live_state:0")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(self.url + "?mode=timeline&query=live_state:1")
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects) - 1

        restore_run(self.objects[0])

        resp = self.client.get(self.url + "?mode=timeline&query=live_state:0")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(self.url + "?mode=timeline&query=live_state:1")
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        # Set metrics
        optimizers = ["sgd", "sgd", "adam"]
        if settings.DB_ENGINE_NAME == "sqlite":
            tags = [{"tag1": ""}, {"tag1": "", "tag2": ""}, {"tag2": ""}]
        else:
            tags = [["tag1"], ["tag1", "tag2"], ["tag2"]]
        losses = [0.1, 0.2, 0.9]
        for i, obj in enumerate(self.objects[:3]):
            obj.outputs = {"loss": losses[i]}
            obj.inputs = {"optimizer": optimizers[i]}
            obj.tags = tags[i]
            obj.save()

        resp = self.client.get(
            self.url + "?mode=timeline&query=created_at:>=2010-01-01,"
            "params.optimizer:sgd,"
            "metrics.loss:>=0.2,"
            "tags:tag1"
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        # Test that metrics works as well
        resp = self.client.get(
            self.url + "?mode=timeline&query=created_at:>=2010-01-01,"
            "params.optimizer:sgd,"
            "metrics.loss:>=0.2,"
            "tags:tag1"
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url + "?mode=timeline&query=created_at:>=2010-01-01,"
            "params.optimizer:sgd|adam,"
            "metrics.loss:>=0.2,"
            "tags:tag1|tag2"
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 2

        # Order by metrics
        resp = self.client.get(self.url + "?mode=timeline&sort=-metrics.loss")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()
        assert data == [
            BookmarkedTimelineRunSerializer(obj).data for obj in reversed(self.objects)
        ]

        resp = self.client.get(self.url + "?mode=timeline&sort=metrics.loss")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()
        assert data == [
            BookmarkedTimelineRunSerializer(obj).data for obj in self.objects
        ]

        # Order by metrics
        resp = self.client.get(self.url + "?mode=timeline&sort=-metrics.loss")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()
        assert data == [
            BookmarkedTimelineRunSerializer(obj).data for obj in reversed(self.objects)
        ]

        resp = self.client.get(self.url + "?mode=timeline&sort=metrics.loss")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()
        assert data == [
            BookmarkedTimelineRunSerializer(obj).data for obj in self.objects
        ]

        # Order by params
        resp = self.client.get(self.url + "?mode=timeline&sort=-params.optimizer")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()

        resp = self.client.get(self.url + "?mode=timeline&sort=params.optimizer")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()

        # Artifacts
        resp = self.client.get(
            self.url
            + "?mode=timeline&query=in_artifact_kind:{}".format(
                V1ArtifactKind.METRIC.value
            )
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(
            self.url
            + "?mode=timeline&query=artifacts.kind:{}".format(
                V1ArtifactKind.METRIC.value
            )
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(
            self.url
            + "?mode=timeline&query=in_artifact_kind:~{}".format(
                V1ArtifactKind.METRIC.value
            )
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        resp = self.client.get(
            self.url
            + "?mode=timeline&query=artifacts.kind:~{}".format(
                V1ArtifactKind.METRIC.value
            )
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        # Add meta
        self.objects[0].meta_info = {"has_events": True, "kind": V1RunKind.JOB}
        self.objects[0].save()
        self.objects[1].meta_info = {"has_tensorboard": True, "kind": V1RunKind.SERVICE}
        self.objects[1].save()

        resp = self.client.get(
            self.url + "?mode=timeline&query=meta_flags.has_events:1"
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url + "?mode=timeline&query=meta_flags.has_tensorboard:1"
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url
            + "?mode=timeline&query=meta_info.kind:{}".format(V1RunKind.JOB.value)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url
            + "?mode=timeline&query=meta_info.kind:~{}".format(V1RunKind.SERVICE.value)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        # Add artifacts
        obj = ArtifactFactory(name="m1", state=self.project.uuid)
        ArtifactLineage.objects.create(run=self.objects[0], artifact=obj, is_input=True)
        obj = ArtifactFactory(
            name="in1",
            state=self.project.uuid,
            kind=V1ArtifactKind.DOCKERFILE,
        )
        ArtifactLineage.objects.create(
            run=self.objects[0], artifact=obj, is_input=False
        )
        obj = ArtifactFactory(name="m2", state=self.project.uuid)
        ArtifactLineage.objects.create(run=self.objects[1], artifact=obj)

        resp = self.client.get(
            self.url
            + "?mode=timeline&query=in_artifact_kind:{}".format(
                V1ArtifactKind.METRIC.value
            )
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url
            + "?mode=timeline&query=in_artifact_kind:~{}".format(
                V1ArtifactKind.METRIC.value
            )
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects) - 1

        resp = self.client.get(
            self.url
            + "?mode=timeline&query=out_artifact_kind:{}".format(
                V1ArtifactKind.METRIC.value
            )
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url
            + "?mode=timeline&query=in_artifact_kind:{}".format(
                V1ArtifactKind.DOCKERFILE.value
            )
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(
            self.url
            + "?mode=timeline&query=out_artifact_kind:{}".format(
                V1ArtifactKind.DOCKERFILE.value
            )
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        # Add commit
        resp = self.client.get(self.url + "?mode=timeline&query=commit:commit1")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(self.url + "?mode=timeline&query=artifacts.name:commit1")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(self.url + "?mode=timeline&query=commit:~commit1")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        resp = self.client.get(
            self.url + "?mode=timeline&query=artifacts.name:~commit1"
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        state = uuid.uuid4().hex
        obj = ArtifactFactory(
            name="commit1",
            state=state,
            kind=V1ArtifactKind.CODEREF,
        )
        ArtifactLineage.objects.create(
            run=self.objects[0], artifact=obj, is_input=False
        )

        resp = self.client.get(self.url + "?mode=timeline&query=commit:commit1")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url + "?mode=timeline&query=artifacts:{}".format(state)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url + "?mode=timeline&query=artifacts.state:{}".format(state)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(self.url + "?mode=timeline&query=artifacts.name:commit1")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(self.url + "?mode=timeline&query=commit:~commit1")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects) - 1

        resp = self.client.get(
            self.url + "?mode=timeline&query=artifacts.name:~commit1"
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects) - 1

        resp = self.client.get(
            self.url + "?mode=timeline&query=artifacts:~{}".format(state)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects) - 1

        # Upstream/downstream
        resp = self.client.get(
            self.url
            + "?mode=timeline&query=downstream:{}".format(self.objects[0].uuid.hex)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(
            self.url
            + "?mode=timeline&query=downstream.name:{}".format(self.objects[1].name)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(
            self.url
            + "?mode=timeline&query=upstream.name:{}".format(self.objects[2].uuid.hex)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        self.objects[0].upstream_runs.set(self.objects[2:])
        self.objects[1].upstream_runs.set(self.objects[2:])

        resp = self.client.get(
            self.url
            + "?mode=timeline&query=downstream:{}".format(self.objects[0].uuid.hex)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1
        data = resp.data["results"]
        assert data == [BookmarkedTimelineRunSerializer(self.objects[2]).data]

        resp = self.client.get(
            self.url
            + "?mode=timeline&query=downstream.name:{}".format(self.objects[1].name)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1
        data = resp.data["results"]
        assert data == [BookmarkedTimelineRunSerializer(self.objects[2]).data]

        resp = self.client.get(
            self.url
            + "?mode=timeline&query=upstream.id:{}".format(self.objects[2].uuid.hex)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 2
        data = resp.data["results"]
        assert data == [
            BookmarkedTimelineRunSerializer(obj).data
            for obj in self.queryset.filter(id__in={o.id for o in self.objects[:2]})
        ]

    def _asset_graph_data(self, result, expected):
        for d in result:
            assert d.pop("graph") == {"downstream": []}
        for d in expected:
            assert d.pop("graph") is None
        assert result == expected

    def test_get_graph(self):
        resp = self.client.get(self.url + "?mode=graph")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()
        expected = GraphRunSerializer(self.queryset, many=True).data
        self._asset_graph_data(data, expected)

        # Test other
        resp = self.client.get(self.other_url)
        assert resp.status_code == status.HTTP_200_OK
        data = resp.data["results"]
        assert len(data) == 1

    def test_get_pipeline_with_graph_objects(self):
        pipeline_run = RunFactory(project=self.project, user=self.user)
        runs = [
            RunFactory(project=self.project, user=self.user, pipeline=pipeline_run)
            for _ in range(4)
        ]
        runs[0].upstream_runs.set(runs[2:])
        runs[1].upstream_runs.set(runs[2:])

        resp = self.client.get(
            self.url + "?mode=graph&query=pipeline:{}".format(pipeline_run.uuid)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert {
            obj.get("uuid"): obj.get("graph") for obj in resp.data["results"]
        } == get_run_graph({"pipeline_id": pipeline_run.id})

    @pytest.mark.filterwarnings("ignore::RuntimeWarning")
    def test_get_graph_filter(self):  # pylint:disable=too-many-statements
        # Wrong filter raises
        resp = self.client.get(self.url + "?mode=graph&query=created_at<2010-01-01")
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

        resp = self.client.get(self.url + "?mode=graph&query=created_at:<2010-01-01")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(
            self.url + "?mode=graph&query=created_at:>=2010-01-01,status:Finished"
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(
            self.url
            + "?mode=graph&query=created_at:>=2010-01-01,status:created|running"
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()
        self._asset_graph_data(data, GraphRunSerializer(self.queryset, many=True).data)

        # Id
        resp = self.client.get(
            self.url
            + "?mode=graph&query=uuid:{}|{}".format(
                self.objects[0].uuid.hex, self.objects[1].uuid.hex
            )
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 2

        # Name
        self.objects[0].name = "exp_foo"
        self.objects[0].save()

        resp = self.client.get(self.url + "?mode=graph&query=name:exp_foo")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        # Name Regex
        resp = self.client.get(self.url + "?mode=graph&query=name:%foo")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url + "?mode=graph&query=project.name:{}".format(self.project.name)
        )
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        # Archived
        resp = self.client.get(self.url + "?mode=graph&query=live_state:0")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        archive_run(self.objects[0])

        resp = self.client.get(self.url + "?mode=graph&query=live_state:0")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(self.url + "?mode=graph&query=live_state:1")
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects) - 1

        restore_run(self.objects[0])

        resp = self.client.get(self.url + "?mode=graph&query=live_state:0")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(self.url + "?mode=graph&query=live_state:1")
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        # Set metrics
        optimizers = ["sgd", "sgd", "adam"]
        if settings.DB_ENGINE_NAME == "sqlite":
            tags = [{"tag1": ""}, {"tag1": "", "tag2": ""}, {"tag2": ""}]
        else:
            tags = [["tag1"], ["tag1", "tag2"], ["tag2"]]
        losses = [0.1, 0.2, 0.9]
        for i, obj in enumerate(self.objects[:3]):
            obj.outputs = {"loss": losses[i]}
            obj.inputs = {"optimizer": optimizers[i]}
            obj.tags = tags[i]
            obj.save()

        resp = self.client.get(
            self.url + "?mode=graph&query=created_at:>=2010-01-01,"
            "params.optimizer:sgd,"
            "metrics.loss:>=0.2,"
            "tags:tag1"
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        # Test that metrics works as well
        resp = self.client.get(
            self.url + "?mode=graph&query=created_at:>=2010-01-01,"
            "params.optimizer:sgd,"
            "metrics.loss:>=0.2,"
            "tags:tag1"
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url + "?mode=graph&query=created_at:>=2010-01-01,"
            "params.optimizer:sgd|adam,"
            "metrics.loss:>=0.2,"
            "tags:tag1|tag2"
        )
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == 2

        # Order by metrics
        resp = self.client.get(self.url + "?mode=graph&sort=-metrics.loss")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()
        self._asset_graph_data(
            data, [GraphRunSerializer(obj).data for obj in reversed(self.objects)]
        )

        resp = self.client.get(self.url + "?mode=graph&sort=metrics.loss")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()
        self._asset_graph_data(
            data, [GraphRunSerializer(obj).data for obj in self.objects]
        )

        # Order by metrics
        resp = self.client.get(self.url + "?mode=graph&sort=-metrics.loss")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()
        self._asset_graph_data(
            data, [GraphRunSerializer(obj).data for obj in reversed(self.objects)]
        )

        resp = self.client.get(self.url + "?mode=graph&sort=metrics.loss")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()
        self._asset_graph_data(
            data, [GraphRunSerializer(obj).data for obj in self.objects]
        )

        # Order by params
        resp = self.client.get(self.url + "?mode=graph&sort=-params.optimizer")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()

        resp = self.client.get(self.url + "?mode=graph&sort=params.optimizer")
        assert resp.status_code == status.HTTP_200_OK

        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        data = resp.data["results"]
        assert len(data) == self.queryset.count()

        # Artifacts
        resp = self.client.get(
            self.url
            + "?mode=graph&query=in_artifact_kind:{}".format(
                V1ArtifactKind.METRIC.value
            )
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(
            self.url
            + "?mode=graph&query=in_artifact_kind:~{}".format(
                V1ArtifactKind.METRIC.value
            )
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        # Add meta
        self.objects[0].meta_info = {"has_events": True, "kind": V1RunKind.JOB}
        self.objects[0].save()
        self.objects[1].meta_info = {
            "has_tensorboard": True,
            "kind": V1RunKind.SERVICE.value,
        }
        self.objects[1].save()

        resp = self.client.get(self.url + "?mode=graph&query=meta_flags.has_events:1")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url + "?mode=graph&query=meta_flags.has_tensorboard:1"
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url + "?mode=graph&query=meta_info.kind:{}".format(V1RunKind.JOB.value)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url
            + "?mode=graph&query=meta_info.kind:~{}".format(V1RunKind.SERVICE.value)
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        # Add artifacts
        obj = ArtifactFactory(name="m1", state=self.project.uuid)
        ArtifactLineage.objects.create(run=self.objects[0], artifact=obj, is_input=True)
        obj = ArtifactFactory(
            name="in1",
            state=self.project.uuid,
            kind=V1ArtifactKind.DOCKERFILE,
        )
        ArtifactLineage.objects.create(
            run=self.objects[0], artifact=obj, is_input=False
        )
        obj = ArtifactFactory(name="m2", state=self.project.uuid)
        ArtifactLineage.objects.create(run=self.objects[1], artifact=obj)

        resp = self.client.get(
            self.url
            + "?mode=graph&query=in_artifact_kind:{}".format(
                V1ArtifactKind.METRIC.value
            )
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url
            + "?mode=graph&query=in_artifact_kind:~{}".format(
                V1ArtifactKind.METRIC.value
            )
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects) - 1

        resp = self.client.get(
            self.url
            + "?mode=graph&query=out_artifact_kind:{}".format(
                V1ArtifactKind.METRIC.value
            )
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(
            self.url
            + "?mode=graph&query=in_artifact_kind:{}".format(
                V1ArtifactKind.DOCKERFILE.value
            )
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(
            self.url
            + "?mode=graph&query=out_artifact_kind:{}".format(
                V1ArtifactKind.DOCKERFILE.value
            )
        )
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        # Add commit
        resp = self.client.get(self.url + "?mode=graph&query=commit:commit1")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 0

        resp = self.client.get(self.url + "?mode=graph&query=commit:~commit1")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects)

        obj = ArtifactFactory(
            name="commit1",
            state=self.project.uuid,
            kind=V1ArtifactKind.CODEREF,
        )
        ArtifactLineage.objects.create(
            run=self.objects[0], artifact=obj, is_input=False
        )

        resp = self.client.get(self.url + "?mode=graph&query=commit:commit1")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == 1

        resp = self.client.get(self.url + "?mode=graph&query=commit:~commit1")
        assert resp.status_code == status.HTTP_200_OK
        assert resp.data["next"] is None
        assert resp.data["count"] == len(self.objects) - 1


@pytest.mark.projects_resources_mark
class TestProjectRunsCreateViewV1(BaseTest):
    serializer_class = OperationCreateSerializer
    model_class = Run
    factory_class = RunFactory
    num_objects = 3

    def setUp(self):
        super().setUp()
        self.project = ProjectFactory()

        self.url = "/{}/polyaxon/{}/runs/".format(API_V1, self.project.name)

    def test_create_is_managed_and_and_meta_backwards_compatibility(self):
        data = {"is_managed": False}
        resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_201_CREATED
        xp = Run.objects.last()
        assert xp.is_managed is False
        assert xp.managed_by == ManagedBy.USER
        assert xp.pending is None

        data = {"is_managed": False, "pending": V1RunPending.APPROVAL}
        resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_201_CREATED
        xp = Run.objects.last()
        assert xp.is_managed is False
        assert xp.managed_by == ManagedBy.USER
        assert xp.pending is None  # Since it's not managed

        data = {"is_managed": False, "pending": None}
        resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_201_CREATED
        xp = Run.objects.last()
        assert xp.is_managed is False
        assert xp.managed_by == ManagedBy.USER
        assert xp.pending is None

        data = {"is_managed": False, "meta_info": {"foo": "bar"}}
        resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_201_CREATED
        xp = Run.objects.last()
        assert xp.is_managed is False
        assert xp.managed_by == ManagedBy.USER
        assert xp.pending is None
        assert xp.meta_info == {"foo": "bar"}

    def test_create_is_managed_and_and_meta(self):
        data = {"managed_by": ManagedBy.USER}
        resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_201_CREATED
        xp = Run.objects.last()
        assert xp.is_managed is False
        assert xp.managed_by == ManagedBy.USER
        assert xp.pending is None

        data = {"managed_by": ManagedBy.USER, "pending": V1RunPending.APPROVAL}
        resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_201_CREATED
        xp = Run.objects.last()
        assert xp.is_managed is False
        assert xp.managed_by == ManagedBy.USER
        assert xp.pending is None  # Since it's not managed

        data = {"managed_by": ManagedBy.USER, "pending": None}
        resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_201_CREATED
        xp = Run.objects.last()
        assert xp.is_managed is False
        assert xp.managed_by == ManagedBy.USER
        assert xp.pending is None

        data = {"managed_by": ManagedBy.USER, "meta_info": {"foo": "bar"}}
        resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_201_CREATED
        xp = Run.objects.last()
        assert xp.is_managed is False
        assert xp.managed_by == ManagedBy.USER
        assert xp.pending is None
        assert xp.meta_info == {"foo": "bar"}

    def test_create_is_managed_is_approved_and_and_meta(self):
        # Delete after v1.15
        data = {"is_managed": False}
        resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_201_CREATED
        xp = Run.objects.last()
        assert xp.is_managed is False
        assert xp.pending is None

        data = {"is_managed": False, "is_approved": False}
        resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_201_CREATED
        xp = Run.objects.last()
        assert xp.is_managed is False
        assert xp.pending is None  # Since it's not managed

        data = {"is_managed": False, "is_approved": True}
        resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_201_CREATED
        xp = Run.objects.last()
        assert xp.is_managed is False
        assert xp.pending is None

        data = {"is_managed": False, "meta_info": {"foo": "bar"}}
        resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_201_CREATED
        xp = Run.objects.last()
        assert xp.is_managed is False
        assert xp.pending is None
        assert xp.meta_info == {"foo": "bar"}

    def test_create_with_invalid_config(self):
        data = {"content": "bar"}
        resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_with_a_server_path_as_content(self):
        filepath, module_path, marker = self.write_server_files(
            orjson_dumps(
                {
                    "version": 1.1,
                    "kind": "operation",
                    "component": {
                        "run": {"kind": V1RunKind.JOB, "container": {"image": "test"}}
                    },
                }
            )
        )
        for content in [filepath, module_path]:
            resp = self.client.post(self.url, {"content": content})
            assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert not os.path.exists(marker)
        assert Run.objects.count() == 0

    def test_create(self):
        resp = self.client.post(self.url)
        assert resp.status_code == status.HTTP_400_BAD_REQUEST

        data = {"is_managed": False}
        with patch("haupt.common.auditor.record") as auditor_record:
            resp = self.client.post(self.url, data)

        assert resp.status_code == status.HTTP_201_CREATED
        assert auditor_record.call_count == 1
        assert Run.objects.count() == 1

    def test_create_op(self):
        data = {
            "content": orjson_dumps(
                {
                    "version": 1.1,
                    "kind": "operation",
                    "name": "foo",
                    "description": "a description",
                    "tags": ["tag1", "tag2"],
                    "trigger": "all_succeeded",
                    "component": {
                        "name": "service-template",
                        "tags": ["backend", "lab"],
                        "run": {
                            "kind": V1RunKind.JOB,
                            "container": {"image": "test"},
                            "init": [{"connection": "foo", "git": {"revision": "dev"}}],
                        },
                    },
                }
            )
        }
        with patch("haupt.common.auditor.record") as auditor_record:
            resp = self.client.post(self.url, data)

        assert resp.status_code == status.HTTP_201_CREATED
        assert auditor_record.call_count == 1
        assert Run.objects.count() == 1
        last_run = Run.objects.last()
        assert last_run.is_managed is True
        assert last_run.managed_by == ManagedBy.AGENT
        assert last_run.pending is None

        # Meta and pending
        data["pending"] = V1RunPending.APPROVAL
        data["meta_info"] = {"test": "works"}
        with patch("haupt.common.auditor.record") as auditor_record:
            resp = self.client.post(self.url, data)

        assert resp.status_code == status.HTTP_201_CREATED
        assert auditor_record.call_count == 1
        assert Run.objects.count() == 2
        last_run = Run.objects.last()
        assert last_run.is_managed is True
        assert last_run.managed_by == ManagedBy.AGENT
        assert last_run.pending == V1RunPending.APPROVAL
        assert last_run.meta_info == {"test": "works"}

        # Meta and is_approved
        # Delete after v1.15
        data["is_approved"] = False
        data.pop("pending")
        data["meta_info"] = {"test": "works"}
        with patch("haupt.common.auditor.record") as auditor_record:
            resp = self.client.post(self.url, data)

        assert resp.status_code == status.HTTP_201_CREATED
        assert auditor_record.call_count == 1
        assert Run.objects.count() == 3
        last_run = Run.objects.last()
        assert last_run.is_managed is True
        assert last_run.managed_by == ManagedBy.AGENT
        assert last_run.pending == V1RunPending.UPLOAD
        assert last_run.meta_info == {"test": "works"}

    @patch.multiple("clipped.utils.names", ADJECTIVES=["curious"], NOUNS=["otter"])
    def test_create_generates_missing_name(self):
        op = {
            "version": 1.1,
            "kind": "operation",
            "component": {
                "run": {"kind": V1RunKind.JOB, "container": {"image": "test"}}
            },
        }
        unnamed_content = orjson_dumps(op)
        named_content = orjson_dumps({**op, "name": "foo"})

        for data in [
            {"managed_by": ManagedBy.USER},
            {"managed_by": ManagedBy.USER, "name": None},
            {"managed_by": ManagedBy.USER, "name": ""},
            {"content": unnamed_content},
        ]:
            resp = self.client.post(self.url, data)
            assert resp.status_code == status.HTTP_201_CREATED
            assert resp.data["name"] == "curious-otter"
        runs = Run.objects.filter(name="curious-otter")
        assert len({r.uuid for r in runs}) == 4

        for data, name in [
            ({"managed_by": ManagedBy.USER, "name": "baseline"}, "baseline"),
            ({"content": named_content}, "foo"),
            ({"content": named_content, "name": "baseline"}, "baseline"),
        ]:
            resp = self.client.post(self.url, data)
            assert resp.status_code == status.HTTP_201_CREATED
            assert resp.data["name"] == name

    @staticmethod
    def get_templated_content(name, op=None, component=None):
        return orjson_dumps(
            {
                "version": 1.1,
                "kind": "operation",
                "name": name,
                **(op or {}),
                "component": {
                    "run": {"kind": V1RunKind.JOB, "container": {"image": "test"}},
                    **(component or {}),
                },
            }
        )

    def test_create_renders_name_template(self):
        content = self.get_templated_content(
            "run-{{ tag }}-{{ lr }}",
            op={"params": {"tag": {"value": "v1"}, "lr": {"value": 0.01}}},
            component={"inputs": [{"name": "lr", "type": "float"}]},
        )
        resp = self.client.post(self.url, {"content": content})
        assert resp.status_code == status.HTTP_201_CREATED
        assert resp.data["name"] == "run-v1-0_01"

        content = self.get_templated_content(
            "{{ tag }}", op={"params": {"tag": {"value": "a" * 129}}}
        )
        resp = self.client.post(self.url, {"content": content})
        assert resp.status_code == status.HTTP_201_CREATED
        assert resp.data["name"] == "a" * 126 + "--"

        content = self.get_templated_content(
            "{{ globals.project_name }}-{{ globals.uuid }}-{{ lr }}",
            op={"params": {"lr": {"value": 0.01}}},
        )
        resp = self.client.post(self.url, {"content": content})
        assert resp.status_code == status.HTTP_201_CREATED
        assert resp.data["name"] == f"{self.project.name}-{resp.data['uuid']}-0_01"

    def test_create_rejects_unrenderable_name_template(self):
        upstream = RunFactory(project=self.project, user=self.user)
        lr_input = {"name": "lr", "type": "float", "value": 0.01, "isOptional": True}
        uuids_input = {
            "name": "uuids",
            "type": "str",
            "isList": True,
            "value": ["a"],
            "isOptional": True,
        }
        loss_output = {
            "name": "loss",
            "type": "float",
            "value": 0.5,
            "isOptional": True,
        }
        lr_ref = {"ref": f"runs.{upstream.uuid.hex}", "value": "outputs.lr"}
        uuids_join = {
            "query": "status:succeeded",
            "params": {"uuids": {"value": "globals.uuid"}},
        }
        for name, op, component, message in [
            ("x-{{ nope }}", {}, {}, "unavailable variables: nope"),
            ("x-{{ nope | default('x') }}", {}, {}, "unavailable variables: nope"),
            (
                "x-{{ lr }}",
                {"params": {"lr": lr_ref}},
                {"inputs": [lr_input]},
                "unavailable variables: lr",
            ),
            (
                "x-{{ uuids }}",
                {"joins": [uuids_join]},
                {"inputs": [uuids_input]},
                "unavailable variables: uuids",
            ),
            (
                "x-{{ tag }}",
                {"params": {"tag": {"value": "{{ globals.uuid }}"}}},
                {},
                "unavailable variables: tag",
            ),
            (
                "x-{{ loss }}",
                {},
                {"outputs": [loss_output]},
                "unavailable variables: loss",
            ),
            ("{{ tag }}", {"params": {"tag": {"value": "/"}}}, {}, "empty run name"),
            ("x-{{ globals.namespace }}", {}, {}, "no attribute 'namespace'"),
            ("x-{{ globals.name }}", {}, {}, "no attribute 'name'"),
            ("x-{{ globals.user_email }}", {}, {}, "no attribute 'user_email'"),
            ("x-{{ globals.username }}", {}, {}, "no attribute 'username'"),
        ]:
            with self.subTest(name=name, message=message):
                content = self.get_templated_content(name, op=op, component=component)
                resp = self.client.post(self.url, {"content": content})
                assert resp.status_code == status.HTTP_400_BAD_REQUEST
                assert message in str(resp.data)

    def test_create_legacy_component_operation_through_prepare(self):
        content = {
            "version": 1.1,
            "kind": "operation",
            "params": {"image": {"value": "busybox:1.36"}},
            "component": {
                "inputs": [{"name": "image", "type": "str"}],
                "run": {
                    "kind": V1RunKind.JOB,
                    "container": {"image": "{{ image }}"},
                },
            },
        }
        response = self.client.post(self.url, {"content": orjson_dumps(content)})

        assert response.status_code == status.HTTP_201_CREATED
        run = Run.objects.get(project=self.project)
        raw = OperationSpecification.read(run.raw_content)
        assert raw.component.run.container.image == "{{ image }}"
        assert raw.params["image"].value == "busybox:1.36"
        compiled = CompiledOperationSpecification.read(run.content)
        assert compiled.run.kind == V1RunKind.JOB
        assert compiled.run.container.image == "{{ image }}"

        agent_config = AgentConfig(
            namespace="foo",
            artifacts_store=V1Connection(
                name="moo",
                kind=V1ConnectionKind.GCS,
                schema_=V1BucketConnection(bucket="gs//:foo"),
            ),
        )
        with patch.object(polyaxon_settings, "AGENT_CONFIG", agent_config):
            SchedulingManager.runs_prepare(run_id=run.id, start=False)

        run.refresh_from_db()
        compiled = CompiledOperationSpecification.read(run.content)
        assert run.status == V1Statuses.COMPILED, run.status_conditions
        assert run.inputs == {"image": "busybox:1.36"}
        assert compiled.run.container.image == "busybox:1.36"

    def test_create_legacy_grid_matrix_through_prepare(self):
        content = {
            "version": 1.1,
            "kind": "operation",
            "strictParams": True,
            "params": {"message": {"value": "fallback", "contextOnly": True}},
            "matrix": {
                "kind": V1MatrixKind.GRID,
                "params": {
                    "count": {"kind": "choice", "value": [1, 2]},
                    "message": {"kind": "choice", "value": ["hello"]},
                },
            },
            "component": {
                "inputs": [{"name": "count", "type": "int"}],
                "run": {
                    "kind": V1RunKind.JOB,
                    "container": {
                        "image": "busybox:1.36",
                        "command": ["sh", "-c"],
                        "args": 'echo "count={{ count }} message={{ message }}"',
                    },
                },
            },
        }
        response = self.client.post(self.url, {"content": orjson_dumps(content)})

        assert response.status_code == status.HTTP_201_CREATED
        run = Run.objects.get(project=self.project)
        raw = OperationSpecification.read(run.raw_content)
        assert raw.matrix.kind == V1MatrixKind.GRID
        assert raw.strict_params is True
        assert raw.params["message"].context_only is True
        assert raw.component.run.container.image == "busybox:1.36"

        agent_config = AgentConfig(
            namespace="foo",
            artifacts_store=V1Connection(
                name="moo",
                kind=V1ConnectionKind.GCS,
                schema_=V1BucketConnection(bucket="gs//:foo"),
            ),
        )
        with patch.object(polyaxon_settings, "AGENT_CONFIG", agent_config):
            SchedulingManager.runs_prepare(run_id=run.id, start=False)

            run.refresh_from_db()
            assert run.status == V1Statuses.COMPILED, run.status_conditions
            compiled = CompiledOperationSpecification.read(run.content)
            assert compiled.matrix.kind == V1MatrixKind.GRID
            children = list(run.pipeline_runs.order_by("id"))
            assert len(children) == 2
            assert {child.inputs["count"] for child in children} == {1, 2}

            for child in children:
                child_raw = OperationSpecification.read(child.raw_content)
                child_compiled = CompiledOperationSpecification.read(child.content)
                assert child_raw.matrix is None
                assert child_raw.strict_params is True
                assert child_raw.params["count"].value == child.inputs["count"]
                assert child_raw.params["message"].value == "hello"
                assert child_raw.params["message"].context_only is True
                assert child_compiled.strict_params is True

                SchedulingManager.runs_prepare(run_id=child.id, start=False)

                child.refresh_from_db()
                assert child.status == V1Statuses.COMPILED, child.status_conditions
                child_compiled = CompiledOperationSpecification.read(child.content)
                assert child_compiled.inputs[0].value == child.inputs["count"]
                assert child_compiled.contexts[0].name == "message"
                assert child_compiled.contexts[0].value == "hello"
                assert child_compiled.run.container.args == (
                    'echo "count={} message=hello"'.format(child.inputs["count"])
                )

    def test_create_legacy_schedule_and_next_run_through_prepare(self):
        start_at = (now() + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        content = {
            "version": 1.1,
            "kind": "operation",
            "strictParams": True,
            "cache": {"disable": True},
            "params": {
                "image": {"value": "busybox:1.36"},
                "message": {"value": "hello", "contextOnly": True},
            },
            "schedule": {
                "kind": "cron",
                "cron": "0 0 * * *",
                "startAt": start_at.isoformat(),
                "maxRuns": 2,
            },
            "component": {
                "inputs": [{"name": "image", "type": "str"}],
                "run": {
                    "kind": V1RunKind.JOB,
                    "container": {
                        "image": "{{ image }}",
                        "command": ["sh", "-c"],
                        "args": 'echo "{{ message }}"',
                    },
                },
            },
        }
        response = self.client.post(self.url, {"content": orjson_dumps(content)})

        assert response.status_code == status.HTTP_201_CREATED
        run = Run.objects.get(project=self.project)
        raw = OperationSpecification.read(run.raw_content)
        assert raw.schedule.kind == "cron"
        assert raw.strict_params is True
        assert raw.component.run.container.image == "{{ image }}"

        agent_config = AgentConfig(
            namespace="foo",
            artifacts_store=V1Connection(
                name="moo",
                kind=V1ConnectionKind.GCS,
                schema_=V1BucketConnection(bucket="gs//:foo"),
            ),
        )
        with patch.object(polyaxon_settings, "AGENT_CONFIG", agent_config):
            SchedulingManager.runs_prepare(run_id=run.id, start=False)

            run.refresh_from_db()
            assert run.status == V1Statuses.COMPILED, run.status_conditions
            assert run.kind == V1RunKind.SCHEDULE
            parent_compiled = CompiledOperationSpecification.read(run.content)
            assert parent_compiled.schedule.kind == "cron"
            assert parent_compiled.strict_params is True
            SchedulingManager.runs_start(run_id=run.id)
            assert run.pipeline_runs.count() == 1
            first = run.pipeline_runs.get()
            assert first.schedule_at == start_at

            first_raw = OperationSpecification.read(first.raw_content)
            first_compiled = CompiledOperationSpecification.read(first.content)
            assert first_raw.schedule is None
            assert first_raw.strict_params is True
            assert first_raw.params["message"].context_only is True
            assert first_raw.component.run.container.image == "{{ image }}"
            assert first_compiled.strict_params is True

            SchedulingManager.runs_prepare(run_id=first.id, start=False)

            first.refresh_from_db()
            assert first.status == V1Statuses.COMPILED, first.status_conditions
            assert first.inputs == {"image": "busybox:1.36", "message": "hello"}
            first_compiled = CompiledOperationSpecification.read(first.content)
            assert first_compiled.run.container.image == "busybox:1.36"
            assert first_compiled.contexts[0].value == "hello"

            parent_content = run.content
            SchedulingManager.runs_wakeup_schedule(run.id)

            run.refresh_from_db()
            assert run.content == parent_content
            assert run.pipeline_runs.count() == 2
            second = run.pipeline_runs.order_by("schedule_at").last()
            assert second.schedule_at == start_at + timedelta(days=1)
            second_raw = OperationSpecification.read(second.raw_content)
            second_compiled = CompiledOperationSpecification.read(second.content)
            assert second_raw.schedule is None
            assert second_raw.strict_params is True
            assert second_raw.params["message"].context_only is True
            assert second_raw.component.run.container.image == "{{ image }}"
            assert second_compiled.strict_params is True

            SchedulingManager.runs_prepare(run_id=second.id, start=False)

            second.refresh_from_db()
            assert second.status == V1Statuses.COMPILED, second.status_conditions
            assert second.inputs == first.inputs
            second_compiled = CompiledOperationSpecification.read(second.content)
            assert second_compiled.run.container.image == "busybox:1.36"
            assert second_compiled.contexts[0].value == "hello"

    @staticmethod
    def _content(run):
        return orjson_dumps(
            {"version": 1.1, "kind": "operation", "component": {"run": run}}
        )

    def _post(self, data):
        with patch("haupt.common.auditor.record"):
            return self.client.post(self.url, data)

    def _anchor(self, **kwargs):
        # A managed run needs a specification (`run_created` signal)
        values = {
            "project": self.project,
            "kind": V1RunKind.JOB,
            "status": V1Statuses.RUNNING,
            "managed_by": ManagedBy.AGENT,
            "raw_content": "test",
        }
        values.update(kwargs)
        return RunFactory(**values)

    def _create(self, data):
        resp = self._post(data)
        assert resp.status_code == status.HTTP_201_CREATED, resp.data
        return Run.objects.get(uuid=resp.data["uuid"])

    @staticmethod
    def _prepare(run):
        agent_config = AgentConfig(
            namespace="foo",
            artifacts_store=V1Connection(
                name="moo",
                kind=V1ConnectionKind.GCS,
                schema_=V1BucketConnection(bucket="gs//:foo"),
            ),
        )
        with patch.object(polyaxon_settings, "AGENT_CONFIG", agent_config):
            SchedulingManager.runs_prepare(run_id=run.id, start=False)
        run.refresh_from_db()
        return run

    @staticmethod
    def _assert_failed(run, message):
        assert run.status == V1Statuses.FAILED
        assert message in run.status_conditions[-1]["message"]

    def _create_child(self, pipeline, run=None, upstream=None):
        data = {
            "content": self._content(
                run or {"kind": V1RunKind.JOB, "container": {"image": "test"}}
            ),
            "pipeline": pipeline.uuid.hex,
        }
        if upstream:
            data["upstream"] = upstream.uuid.hex
        return self._create(data)

    def _local_owner(self, meta_info=None, **component):
        # A local call's tracking run: unmanaged, a job with no container
        component["run"] = {"kind": V1RunKind.JOB}
        content = {"version": 1.1, "kind": "operation", "component": component}
        data = {"content": orjson_dumps(content), "is_managed": False}
        if meta_info:
            data["meta_info"] = meta_info
        owner = self._create(data)
        assert owner.managed_by == ManagedBy.USER
        Run.objects.filter(id=owner.id).update(status=V1Statuses.RUNNING)
        owner.refresh_from_db()
        return owner

    def _call(self, owner):
        job = self._content({"kind": V1RunKind.JOB, "container": {"image": "test"}})
        return self._post(
            {"content": job, "pipeline": owner.uuid.hex, "upstream": owner.uuid.hex}
        )

    def test_a_local_calls_first_child_promotes_its_run(self):
        owner = self._local_owner(meta_info={META_CONCURRENCY: 2})
        assert (owner.kind, owner.runtime) == (V1RunKind.JOB, V1RunKind.JOB)
        child = self._create_child(owner, upstream=owner)
        owner.refresh_from_db()
        # A DAG that still runs as a job: its own tracking, code and status
        assert (owner.kind, owner.runtime) == (V1RunKind.DAG, V1RunKind.JOB)
        assert owner.meta_info[META_CONCURRENCY] == 2
        assert owner.meta_info[META_HAS_JOBS] is True
        assert child.pipeline_id == child.controller_id == owner.id
        # Its nested calls join it too
        grandchild = self._create_child(owner, upstream=child)
        assert grandchild.pipeline_id == grandchild.controller_id == owner.id
        edges = RunEdge.objects.filter(kind=V1RunEdgeKind.CALL)
        assert set(edges.values_list("upstream_id", "downstream_id")) == {
            (owner.id, child.id),
            (child.id, grandchild.id),
        }

    def _pipeline_graph(self, owner):
        query = (
            f"(pipeline:{owner.uuid.hex} OR "
            f"(uuid:{owner.uuid.hex},kind:dag,runtime:job|service)), created_at:_any_"
        )
        resp = self.client.get(self.url, {"mode": "graph", "query": query})
        assert resp.status_code == status.HTTP_200_OK
        return {r["uuid"]: r["graph"]["downstream"] for r in resp.data["results"]}

    def test_call_graph_includes_the_owner_without_listing_it_as_a_child(self):
        owner = self._local_owner()
        child = self._create_child(owner, upstream=owner)
        grandchild = self._create_child(owner, upstream=child)

        members = f"pipeline:{owner.uuid.hex}"
        resp = self.client.get(self.url, {"query": members})
        assert resp.status_code == status.HTTP_200_OK
        assert {r["uuid"] for r in resp.data["results"]} == {
            child.uuid.hex,
            grandchild.uuid.hex,
        }

        assert self._pipeline_graph(owner) == {
            owner.uuid.hex: [child.uuid.hex],
            child.uuid.hex: [grandchild.uuid.hex],
            grandchild.uuid.hex: [],
        }

    def test_declarative_dag_graph_only_lists_its_children(self):
        dag = RunFactory(
            project=self.project, kind=V1RunKind.DAG, runtime=V1RunKind.DAG
        )
        child = RunFactory(project=self.project, pipeline=dag)
        assert self._pipeline_graph(dag) == {child.uuid.hex: []}

    def test_a_local_call_with_a_bad_concurrency_cant_call(self):
        owner = self._local_owner(meta_info={META_CONCURRENCY: "x"})
        runs = Run.objects.count()
        resp = self._call(owner)
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert Run.objects.count() == runs
        owner.refresh_from_db()
        assert owner.kind == V1RunKind.JOB

    def test_a_tracked_run_without_a_spec_owns_no_calls(self):
        # Such as a notebook's `tracking.init()` run
        tracked = self._create({"is_managed": False})
        Run.objects.filter(id=tracked.id).update(status=V1Statuses.RUNNING)
        runs = Run.objects.count()
        resp = self._call(tracked)
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert Run.objects.count() == runs

    def test_only_agent_managed_services_can_own_calls(self):
        service = self._content(
            {"kind": V1RunKind.SERVICE, "container": {"image": "test"}}
        )
        local = self._create({"content": service, "is_managed": False})
        Run.objects.filter(id=local.id).update(status=V1Statuses.RUNNING)
        assert self._call(local).status_code == status.HTTP_400_BAD_REQUEST
        local.refresh_from_db()
        assert local.kind == V1RunKind.SERVICE
        assert not local.pipeline_runs.exists()

        managed = self._create({"content": service, "is_managed": True})
        Run.objects.filter(id=managed.id).update(status=V1Statuses.RUNNING)
        child = self._create_child(managed, upstream=managed)
        managed.refresh_from_db()
        assert (managed.kind, managed.runtime) == (V1RunKind.DAG, V1RunKind.SERVICE)
        assert child.pipeline_id == child.controller_id == managed.id
        assert self._pipeline_graph(managed) == {
            managed.uuid.hex: [child.uuid.hex],
            child.uuid.hex: [],
        }

    def _mounted_child(self, owner):
        job = {"kind": V1RunKind.JOB, "container": {"image": "test"}}
        component = {"mount": [".:code"], "run": job}
        content = {"version": 1.1, "kind": "operation", "component": component}
        return self._create(
            {
                "content": orjson_dumps(content),
                "pipeline": owner.uuid.hex,
                "upstream": owner.uuid.hex,
            }
        )

    def test_a_local_calls_mounted_child_copies_its_source_upload(self):
        owner = self._local_owner(mount=[".:code"])
        child = self._prepare(self._mounted_child(owner))
        assert child.status == V1Statuses.COMPILED, child.status_conditions
        # Only its code: the owner's tracking files stay out
        assert "{}/source/code".format(owner.uuid.hex) in child.content
        assert META_COPY_ARTIFACTS not in (child.meta_info or {})

    def test_a_local_calls_unmounted_child_copies_only_its_upload(self):
        owner = self._local_owner(mount=[".:code"])
        child = self._prepare(self._create_child(owner, upstream=owner))
        assert child.status == V1Statuses.COMPILED, child.status_conditions
        # All of its upload, at the child's root: not the owner's tracking files
        assert "{}/source".format(owner.uuid.hex) in child.content
        assert META_COPY_ARTIFACTS not in (child.meta_info or {})

    def test_a_calling_jobs_mounted_child_copies_its_upload(self):
        spec = self._local_owner(mount=[".:code"]).content
        # A job that called from its pod, promoted by its first child
        owner = self._anchor(kind=V1RunKind.DAG, runtime=V1RunKind.JOB, content=spec)
        child = self._prepare(self._mounted_child(owner))
        assert child.status == V1Statuses.COMPILED, child.status_conditions
        assert "{}/code".format(owner.uuid.hex) in child.content
        assert "{}/source".format(owner.uuid.hex) not in child.content
        assert META_COPY_ARTIFACTS not in (child.meta_info or {})

    def _calling_job(self, mount, meta_info=None):
        # A job that called from its pod: its folder also holds its tracking files
        spec = self._local_owner(mount=mount).content
        return self._anchor(
            kind=V1RunKind.DAG,
            runtime=V1RunKind.JOB,
            content=spec,
            meta_info=meta_info or {},
        )

    @staticmethod
    def _copies(run):
        # What a run's init copies from the store
        init = CompiledOperationSpecification.read(run.content).run.init
        return [i.to_dict() for i in init]

    def test_a_calling_jobs_unmounted_child_copies_only_its_upload(self):
        owner = self._calling_job([".:code"], {META_UPLOAD_ARTIFACTS: "uploads"})
        child = self._prepare(self._create_child(owner, upstream=owner))
        assert child.status == V1Statuses.COMPILED, child.status_conditions
        # Its mount's and `-u`'s folders, at the same paths
        [copy] = self._copies(child)
        sources, destinations = zip(*copy["paths"])
        uid = owner.uuid.hex
        assert sources == ("{}/code".format(uid), "{}/uploads".format(uid))
        assert [d.split("/")[-2] for d in destinations] == ["code", "uploads"]
        assert "artifacts" not in copy
        assert child.meta_info[META_UPLOAD_ARTIFACTS] == "uploads"

    def test_a_calling_jobs_upload_to_its_root_is_copied_whole(self):
        # A mount without a destination uploads among its tracking files
        owner = self._calling_job(["./notes"])
        child = self._prepare(self._create_child(owner, upstream=owner))
        assert child.status == V1Statuses.COMPILED, child.status_conditions
        [copy] = self._copies(child)
        assert [d[0] for d in copy["artifacts"]["dirs"]] == [owner.uuid.hex]

    def test_a_calls_take_only_its_owners_queue(self):
        owner = self._local_owner(queue="agent/q", termination={"maxRetries": 2})
        # A call takes the queue it doesn't set, and nothing else of its owner's
        child = self._prepare(self._create_child(owner, upstream=owner))
        job = {"kind": V1RunKind.JOB, "container": {"image": "test"}}
        content = {
            "version": 1.1,
            "kind": "operation",
            "queue": "agent/other",
            "component": {"run": job},
        }
        own = self._create(
            {
                "content": orjson_dumps(content),
                "pipeline": owner.uuid.hex,
                "upstream": owner.uuid.hex,
            }
        )
        own = self._prepare(own)
        for run in (child, own):
            assert run.status == V1Statuses.COMPILED, run.status_conditions
        child = CompiledOperationSpecification.read(child.content)
        assert child.queue == "agent/q"
        assert getattr(child.termination, "max_retries", None) is None
        own = CompiledOperationSpecification.read(own.content)
        assert own.queue == "agent/other"

    def test_a_call_needs_a_caller_in_its_pipeline(self):
        owner = self._anchor(runtime=V1RunKind.JOB)
        outsider = self._anchor(runtime=V1RunKind.JOB)
        runs = Run.objects.count()
        job = self._content({"kind": V1RunKind.JOB, "container": {"image": "test"}})
        for data in [
            {"pipeline": owner.uuid.hex, "upstream": outsider.uuid.hex},
            {"pipeline": owner.uuid.hex, "upstream": uuid.uuid4().hex},
            {"pipeline": owner.uuid.hex},
            {"upstream": owner.uuid.hex},
        ]:
            resp = self._post({"content": job, **data})
            assert resp.status_code == status.HTTP_400_BAD_REQUEST, data
        assert Run.objects.count() == runs
        owner.refresh_from_db()
        assert owner.kind == V1RunKind.JOB

    def test_a_callers_end_leaves_its_calls_to_their_owner(self):
        owner = self._anchor(runtime=V1RunKind.JOB)
        # A `.submit()` the owner never collected, and one by a caller that failed
        submitted = self._create_child(owner, upstream=owner)
        middle = self._create_child(owner, upstream=owner)
        train = self._create_child(owner, upstream=middle)
        Run.objects.filter(id=middle.id).update(status=V1Statuses.FAILED)

        # Call edges don't schedule, and a caller's end decides nothing
        with patch("haupt.orchestration.scheduler.manager.workers.send"):
            SchedulingManager.runs_notify_done(run_id=middle.id)
        train.refresh_from_db()
        assert train.status == V1Statuses.CREATED

        # The owner's end stops what its calls left
        Run.objects.filter(id=owner.id).update(status=V1Statuses.SUCCEEDED)
        with patch("haupt.orchestration.scheduler.manager.workers.send"):
            SchedulingManager.runs_notify_done(run_id=owner.id)
        assert set(
            Run.objects.filter(id__in=[submitted.id, train.id]).values_list(
                "status", flat=True
            )
        ) == {V1Statuses.STOPPED}

    def test_its_calls_end_leaves_the_owner_running(self):
        owner = self._anchor(runtime=V1RunKind.JOB)
        child = self._create_child(owner, upstream=owner)
        Run.objects.filter(id=child.id).update(status=V1Statuses.FAILED)
        # A DAG fails with its only op: the owner's status is its pod's
        SchedulingManager.runs_check_pipeline(run_id=owner.id)
        SchedulingManager.runs_check_early_stopping(run_id=owner.id)
        owner.refresh_from_db()
        assert owner.status == V1Statuses.RUNNING

    def test_dag_ops_take_its_settings(self):
        job = {"kind": V1RunKind.JOB, "container": {"image": "test"}}
        dag = {
            "kind": V1RunKind.DAG,
            "environment": {"labels": {"team": "ml"}},
            "volumes": [{"name": "data", "emptyDir": {}}],
            "operations": [{"name": "op", "component": {"run": job}}],
        }
        content = {
            "version": 1.1,
            "kind": "operation",
            "queue": "agent/q",
            "cache": {"disable": True},
            "termination": {"maxRetries": 2},
            "plugins": {"collectLogs": False},
            "component": {"run": dag},
        }
        pipeline = self._prepare(self._create({"content": orjson_dumps(content)}))
        # The op sets none of them
        op = self._prepare(pipeline.pipeline_runs.get())
        assert op.status == V1Statuses.COMPILED, op.status_conditions
        compiled = CompiledOperationSpecification.read(op.content)
        assert compiled.queue == "agent/q"
        assert compiled.cache.disable is True
        assert compiled.termination.max_retries == 2
        assert compiled.plugins.collect_logs is False
        assert compiled.run.environment.labels == {"team": "ml"}
        assert [v.name for v in compiled.run.volumes] == ["data"]

    def test_resumed_dag_ops_keep_its_settings(self):
        job = {"kind": V1RunKind.JOB, "container": {"image": "test"}}
        dag = {
            "kind": V1RunKind.DAG,
            "operations": [{"name": "op", "component": {"run": job}}],
        }
        content = {
            "version": 1.1,
            "kind": "operation",
            "queue": "agent/q",
            "component": {"run": dag},
        }
        pipeline = self._prepare(self._create({"content": orjson_dumps(content)}))
        op = self._prepare(pipeline.pipeline_runs.get())
        # A resume compiles the op's own spec again, which has no queue
        with patch("haupt.common.auditor.record"):
            op = operations.resume_run(run=op)
        assert CompiledOperationSpecification.read(op.content).queue is None
        op = self._prepare(op)
        assert op.status == V1Statuses.COMPILED, op.status_conditions
        assert CompiledOperationSpecification.read(op.content).queue == "agent/q"

    def test_dag_ops_keep_their_own_settings(self):
        job = {"kind": V1RunKind.JOB, "container": {"image": "test"}}
        component = {
            "queue": "agent/gpu",
            "termination": {"maxRetries": 1},
            "run": job,
        }
        dag = {
            "kind": V1RunKind.DAG,
            "operations": [{"name": "op", "component": component}],
        }
        content = {
            "version": 1.1,
            "kind": "operation",
            "queue": "agent/cpu",
            "termination": {"maxRetries": 5},
            "component": {"run": dag},
        }
        pipeline = self._prepare(self._create({"content": orjson_dumps(content)}))
        # The DAG only fills what the op's component leaves out
        op = self._prepare(pipeline.pipeline_runs.get())
        assert op.status == V1Statuses.COMPILED, op.status_conditions
        compiled = CompiledOperationSpecification.read(op.content)
        assert (compiled.queue, compiled.termination.max_retries) == ("agent/gpu", 1)

    def test_nested_dag_ops_take_the_outer_dags_settings(self):
        job = {"kind": V1RunKind.JOB, "container": {"image": "test"}}
        inner = {
            "kind": V1RunKind.DAG,
            "operations": [{"name": "op", "component": {"run": job}}],
        }
        outer = {
            "kind": V1RunKind.DAG,
            "environment": {"labels": {"team": "ml"}},
            "operations": [{"name": "inner", "component": {"run": inner}}],
        }
        content = {
            "version": 1.1,
            "kind": "operation",
            "queue": "agent/q",
            "component": {"run": outer},
        }
        pipeline = self._prepare(self._create({"content": orjson_dumps(content)}))
        # Each DAG passes them on when its runs compile
        inner = self._prepare(pipeline.pipeline_runs.get())
        op = self._prepare(inner.pipeline_runs.get())
        assert op.status == V1Statuses.COMPILED, op.status_conditions
        compiled = CompiledOperationSpecification.read(op.content)
        assert compiled.queue == "agent/q"
        assert compiled.run.environment.labels == {"team": "ml"}

    def test_matrix_trials_in_a_dag_take_its_settings(self):
        job = {"kind": V1RunKind.JOB, "container": {"image": "test"}}
        sweep = {
            "name": "sweep",
            "matrix": {
                "kind": "grid",
                "params": {"lr": {"kind": "choice", "value": [0.1, 0.2]}},
            },
            "component": {"inputs": [{"name": "lr", "type": "float"}], "run": job},
        }
        dag = {
            "kind": V1RunKind.DAG,
            "environment": {"labels": {"team": "ml"}},
            "operations": [sweep],
        }
        content = {
            "version": 1.1,
            "kind": "operation",
            "queue": "agent/q",
            "component": {"run": dag},
        }
        pipeline = self._prepare(self._create({"content": orjson_dumps(content)}))
        # The matrix takes them when it compiles, and its trials copy them
        sweep = self._prepare(pipeline.pipeline_runs.get())
        trial = self._prepare(sweep.pipeline_runs.first())
        assert trial.status == V1Statuses.COMPILED, trial.status_conditions
        compiled = CompiledOperationSpecification.read(trial.content)
        assert compiled.queue == "agent/q"
        assert compiled.run.environment.labels == {"team": "ml"}

    def test_matrix_trials_copy_its_uploads(self):
        job = {"kind": V1RunKind.JOB, "container": {"image": "test"}}
        content = {
            "version": 1.1,
            "kind": "operation",
            "matrix": {
                "kind": "grid",
                "params": {"lr": {"kind": "choice", "value": [0.1]}},
            },
            "component": {"inputs": [{"name": "lr", "type": "float"}], "run": job},
        }
        sweep = self._prepare(
            self._create(
                {
                    "content": orjson_dumps(content),
                    "meta_info": {META_UPLOAD_ARTIFACTS: "code"},
                }
            )
        )
        # Its trial copies the upload when it compiles
        trial = self._prepare(sweep.pipeline_runs.get())
        assert trial.status == V1Statuses.COMPILED, trial.status_conditions
        assert trial.meta_info[META_UPLOAD_ARTIFACTS] == "code"
        assert sweep.uuid.hex in trial.content

    def test_scheduled_runs_copy_its_uploads(self):
        job = {"kind": V1RunKind.JOB, "container": {"image": "test"}}
        content = {
            "version": 1.1,
            "kind": "operation",
            "schedule": {"kind": "cron", "cron": "0 * * * *"},
            "component": {"run": job},
        }
        schedule = self._prepare(
            self._create(
                {
                    "content": orjson_dumps(content),
                    "meta_info": {META_UPLOAD_ARTIFACTS: "code"},
                }
            )
        )
        SchedulingManager.runs_start(run_id=schedule.id)
        # The agent puts its run on schedule before it compiles
        run = schedule.pipeline_runs.get()
        Run.objects.filter(id=run.id).update(status=V1Statuses.ON_SCHEDULE)
        run = self._prepare(run)
        assert run.status == V1Statuses.COMPILED, run.status_conditions
        assert run.meta_info[META_UPLOAD_ARTIFACTS] == "code"
        assert schedule.uuid.hex in run.content

    def _map(self, owner, upstream=None, run=None, **component):
        # `op.map()`: one mapping, its values as written
        component["run"] = run or {
            "kind": V1RunKind.JOB,
            "container": {"image": "test"},
        }
        component["inputs"] = [{"name": "x", "type": "str"}]
        content = {
            "version": 1.1,
            "kind": "operation",
            "matrix": {
                "kind": V1MatrixKind.MAPPING,
                "verbatim": True,
                "values": [{"x": "1"}, {"x": "{{ x }}"}],
            },
            "component": component,
        }
        return self._post(
            {
                "content": orjson_dumps(content),
                "pipeline": owner.uuid.hex,
                "upstream": (upstream or owner).uuid.hex,
            }
        )

    def test_a_map_joins_its_owner_with_its_kind(self):
        # Whichever comes first, the owner flags both kinds for the UI
        for map_first in (True, False):
            with self.subTest(map_first=map_first):
                owner = self._anchor(runtime=V1RunKind.JOB)
                if not map_first:
                    self._create_child(owner, upstream=owner)
                resp = self._map(owner)
                assert resp.status_code == status.HTTP_201_CREATED, resp.data
                sweep = Run.objects.get(uuid=resp.data["uuid"])
                owner.refresh_from_db()
                assert (owner.kind, owner.runtime) == (V1RunKind.DAG, V1RunKind.JOB)
                assert owner.meta_info[META_HAS_MATRICES] is True
                has_jobs = None if map_first else True
                assert owner.meta_info.get(META_HAS_JOBS) is has_jobs
                if map_first:
                    self._create_child(owner, upstream=owner)
                    owner.refresh_from_db()
                    assert owner.meta_info[META_HAS_JOBS] is True
                    assert owner.meta_info[META_HAS_MATRICES] is True
                kind = (sweep.kind, sweep.runtime)
                assert kind == (V1RunKind.MATRIX, V1MatrixKind.MAPPING)
                assert sweep.pipeline_id == sweep.controller_id == owner.id
                assert RunEdge.objects.filter(
                    upstream=owner, downstream=sweep, kind=V1RunEdgeKind.CALL
                ).exists()

    def test_a_map_from_a_call_joins_its_owner(self):
        owner = self._anchor(runtime=V1RunKind.JOB)
        child = self._create_child(owner, upstream=owner)
        resp = self._map(owner, upstream=child)
        assert resp.status_code == status.HTTP_201_CREATED, resp.data
        sweep = Run.objects.get(uuid=resp.data["uuid"])
        assert sweep.pipeline_id == sweep.controller_id == owner.id
        # The edge is from its caller
        edge = RunEdge.objects.get(downstream=sweep)
        assert (edge.upstream_id, edge.kind) == (child.id, V1RunEdgeKind.CALL)

    def test_a_call_is_a_job_or_a_mapping_of_jobs(self):
        owner = self._anchor(runtime=V1RunKind.JOB)
        runs = Run.objects.count()
        service = {"kind": V1RunKind.SERVICE, "container": {"image": "test"}}
        resp = self._map(owner, run=service)
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        grid = {
            "version": 1.1,
            "kind": "operation",
            "matrix": {
                "kind": V1MatrixKind.GRID,
                "params": {"x": {"kind": "choice", "value": ["1"]}},
            },
            "component": {
                "inputs": [{"name": "x", "type": "str"}],
                "run": {"kind": V1RunKind.JOB, "container": {"image": "test"}},
            },
        }
        resp = self._post(
            {
                "content": orjson_dumps(grid),
                "pipeline": owner.uuid.hex,
                "upstream": owner.uuid.hex,
            }
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert Run.objects.count() == runs
        owner.refresh_from_db()
        assert owner.kind == V1RunKind.JOB

    def test_a_maps_trials_are_its_owners_calls(self):
        owner = self._calling_job([".:code"])
        resp = self._map(owner)
        assert resp.status_code == status.HTTP_201_CREATED, resp.data
        sweep = self._prepare(Run.objects.get(uuid=resp.data["uuid"]))
        assert sweep.status == V1Statuses.COMPILED, sweep.status_conditions
        trials = list(sweep.pipeline_runs.order_by("created_at"))
        assert [t.inputs for t in trials] == [{"x": "1"}, {"x": "{{ x }}"}]
        assert {t.controller_id for t in trials} == {owner.id}
        # Its trials take the code: the matrix has no pod
        assert owner.uuid.hex not in sweep.content
        assert META_COPY_ARTIFACTS not in (sweep.meta_info or {})
        trial = self._prepare(trials[0])
        assert trial.status == V1Statuses.COMPILED, trial.status_conditions
        # Once, as a call takes it
        [copy] = self._copies(trial)
        sources, destinations = zip(*copy["paths"])
        assert sources == ("{}/code".format(owner.uuid.hex),)
        assert [d.split("/")[-2] for d in destinations] == ["code"]

    def test_a_maps_mounted_trials_pick_from_its_owners_upload(self):
        owner = self._calling_job([".:code"])
        resp = self._map(owner, mount=["./src:code"])
        assert resp.status_code == status.HTTP_201_CREATED, resp.data
        sweep = self._prepare(Run.objects.get(uuid=resp.data["uuid"]))
        assert sweep.status == V1Statuses.COMPILED, sweep.status_conditions
        assert owner.uuid.hex not in sweep.content
        trial = self._prepare(sweep.pipeline_runs.order_by("created_at").first())
        assert trial.status == V1Statuses.COMPILED, trial.status_conditions
        # Only what its mount picks, once
        [copy] = self._copies(trial)
        ((path_from, path_to),) = copy["paths"]
        assert path_from == "{}/code/src".format(owner.uuid.hex)
        assert path_to.endswith("{}/code/".format(trial.uuid.hex))
        assert META_COPY_ARTIFACTS not in (trial.meta_info or {})

    def test_an_owners_end_stops_its_maps_trials(self):
        owner = self._calling_job([".:code"])
        resp = self._map(owner)
        assert resp.status_code == status.HTTP_201_CREATED, resp.data
        sweep = self._prepare(Run.objects.get(uuid=resp.data["uuid"]))
        first, second = sweep.pipeline_runs.order_by("created_at")
        Run.objects.filter(id=sweep.id).update(status=V1Statuses.RUNNING)
        Run.objects.filter(id=first.id).update(status=V1Statuses.QUEUED)
        Run.objects.filter(id=owner.id).update(status=V1Statuses.SUCCEEDED)
        with patch("haupt.orchestration.scheduler.manager.workers.send"):
            SchedulingManager.runs_notify_done(run_id=owner.id)
        assert set(
            Run.objects.filter(id__in=[sweep.id, first.id, second.id]).values_list(
                "status", flat=True
            )
        ) == {V1Statuses.STOPPED}

    def test_a_call_needs_a_running_top_level_job(self):
        # `pipeline` takes a running job or service of this project, in no pipeline
        owners = [
            uuid.uuid4().hex,
            self._anchor(project=ProjectFactory(), runtime=V1RunKind.JOB).uuid.hex,
            self._anchor(kind=V1RunKind.DAG, runtime=V1RunKind.DAG).uuid.hex,
            self._anchor(runtime=V1RunKind.JOB, status=V1Statuses.SUCCEEDED).uuid.hex,
            self._anchor(
                runtime=V1RunKind.JOB, pipeline=self._anchor(kind=V1RunKind.DAG)
            ).uuid.hex,
            self._anchor(runtime=V1RunKind.JOB, managed_by=ManagedBy.CLI).uuid.hex,
        ]
        job = self._content({"kind": V1RunKind.JOB, "container": {"image": "test"}})
        for owner in owners:
            resp = self._post({"content": job, "pipeline": owner, "upstream": owner})
            assert resp.status_code == status.HTTP_400_BAD_REQUEST, owner


@pytest.mark.projects_resources_mark
class TestProjectRunsSyncViewV1(BaseTest):
    serializer_class = OfflineRunSerializer
    model_class = Run
    factory_class = RunFactory
    num_objects = 3

    def setUp(self):
        super().setUp()
        self.project = ProjectFactory()

        self.url = "/{}/polyaxon/{}/runs/sync".format(API_V1, self.project.name)

    def test_sync(self):
        xp_count = Run.objects.count()
        data = {
            "uuid": "7df9e651eee441ed9d03846f3bbbecdf",
            "owner": "acme",
            "project": "tracking",
            "created_at": "2021-01-03T22:43:38.986013+00:00",
            "started_at": "2021-01-03T22:43:38.986145+00:00",
            "finished_at": "2021-01-03T22:45:56.598210+00:00",
            "wait_time": 0,
            "duration": 137,
            "status": "succeeded",
            "kind": V1RunKind.JOB,
            "runtime": V1RunKind.JOB,
            "is_managed": False,
            "managed_by": ManagedBy.USER,
            "meta_info": {
                "has_metrics": True,
                "has_events": True,
                "has_tensorboard": True,
            },
            "outputs": {
                "val_acc": 0.949134820863907,
                "learning rate": 0.00532,
                "loss": 0.2689676582813263,
                "accuracy": 0.999002509377165,
                "lr": 0.005319999996572733,
                "val_loss": 0.27277910709381104,
            },
            "status_conditions": [
                {
                    "type": "created",
                    "status": True,
                    "reason": "OfflineOperation",
                    "message": "Operation is starting",
                    "last_update_time": "2021-02-03T22:43:38.986013+00:00",
                    "last_transition_time": "2021-02-03T22:43:38.986013+00:00",
                },
                {
                    "type": "running",
                    "status": True,
                    "reason": "PolyaxonClient",
                    "message": "Operation is running",
                    "last_update_time": "2021-02-03T22:43:38.986102+00:00",
                    "last_transition_time": "2021-02-03T22:43:38.986102+00:00",
                },
                {
                    "type": "succeeded",
                    "status": True,
                    "reason": "PolyaxonClient",
                    "message": "Operation has succeeded",
                    "last_update_time": "2021-02-03T22:45:56.598121+00:00",
                    "last_transition_time": "2021-02-03T22:45:56.598121+00:00",
                },
            ],
        }
        resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_201_CREATED
        assert Run.objects.count() == xp_count + 1
        xp = Run.objects.last()
        result_data = OfflineRunSerializer(xp).data
        assert result_data.pop("updated_at") is not None
        assert datetime_deserialize(
            result_data.pop("created_at")
        ) == datetime_deserialize(data.pop("created_at"))
        assert datetime_deserialize(
            result_data.pop("started_at")
        ) == datetime_deserialize(data.pop("started_at"))
        assert datetime_deserialize(
            result_data.pop("finished_at")
        ) == datetime_deserialize(data.pop("finished_at"))
        assert xp.project == self.project

    @patch.multiple("clipped.utils.names", ADJECTIVES=["curious"], NOUNS=["otter"])
    def test_sync_generates_missing_name(self):
        data = {
            "uuid": uuid.uuid4().hex,
            "created_at": "2021-01-03T22:43:38.986013+00:00",
            "kind": V1RunKind.JOB,
            "managed_by": ManagedBy.USER,
        }
        resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_201_CREATED
        assert Run.objects.get(uuid=data["uuid"]).name == "curious-otter"

        data = {**data, "uuid": uuid.uuid4().hex, "name": "baseline"}
        resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_201_CREATED
        assert Run.objects.get(uuid=data["uuid"]).name == "baseline"

    def test_sync_with_invalid_config(self):
        data = {"content": "bar"}
        resp = self.client.post(self.url, data)
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
