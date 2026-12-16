from django.test import TestCase

from haupt.db.factories.projects import ProjectFactory
from haupt.db.factories.runs import RunFactory
from haupt.db.factories.users import UserFactory
from haupt.db.models.run_edges import RunEdge
from haupt.orchestration.scheduler.resolver import SchedulingResolver
from polyaxon.schemas import V1RunEdgeKind


class TestResolveParams(TestCase):
    def test_edge_values_resolve_falsy_and_none_outputs(self):
        user = UserFactory()
        project = ProjectFactory()
        outputs = {"zero": 0, "off": False, "empty": {}, "none": None}
        upstream = RunFactory(project=project, user=user, outputs=outputs)
        ref = "runs.{}".format(upstream.uuid.hex)
        names = list(outputs) + ["missing"]
        run = RunFactory(
            project=project,
            user=user,
            params={
                name: {"ref": ref, "value": "outputs." + name, "verbatim": True}
                for name in names
            },
        )
        RunEdge.objects.create(
            upstream=upstream,
            downstream=run,
            kind=V1RunEdgeKind.RUN,
            values={name: "outputs." + name for name in names},
        )

        params = SchedulingResolver._resolve_params(run=run)

        for name, value in outputs.items():
            assert params[name] == {"value": value, "verbatim": True}, name
        # A missing output stays a ref, and fails the compile
        assert params["missing"]["ref"] == ref
