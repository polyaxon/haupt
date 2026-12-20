from django.test import TestCase

from haupt.db.factories.projects import ProjectFactory
from haupt.db.factories.runs import RunFactory
from haupt.db.factories.users import UserFactory
from haupt.db.models.run_edges import RunEdge
from haupt.orchestration.scheduler.resolver import SchedulingResolver
from polyaxon.schemas import V1CloningKind, V1RunEdgeKind


class TestResolveParams(TestCase):
    def test_edge_values_resolve_as_stored(self):
        user = UserFactory()
        project = ProjectFactory()
        outputs = {
            "zero": 0,
            "off": False,
            "empty": {},
            "none": None,
            # An `artifacts` value, which the run's init container reads
            "model": {"files": ["uuid1/outputs/result/model.pt"]},
        }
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

    def test_edges_without_values_skip_the_upstream(self):
        # A call's edge orders nothing and passes nothing: its caller isn't read
        user = UserFactory()
        project = ProjectFactory()
        caller = RunFactory(project=project, user=user, outputs={"x": 1})
        run = RunFactory(project=project, user=user, params={"lr": {"value": 1}})
        RunEdge.objects.create(upstream=caller, downstream=run, kind=V1RunEdgeKind.CALL)

        with self.assertNumQueries(1):
            params = SchedulingResolver._resolve_params(run=run)

        assert params == {"lr": {"value": 1}}

    def test_cache_hits_resolve_from_their_original(self):
        user = UserFactory()
        project = ProjectFactory()
        original = RunFactory(project=project, user=user, outputs={"x": 1})
        cached = dict(
            project=project,
            user=user,
            original=original,
            cloning_kind=V1CloningKind.CACHE,
        )
        hit1 = RunFactory(**cached)
        hit2 = RunFactory(**cached)

        # An original with its own hit, and two hits of one original
        for upstreams in [(original, hit1), (hit1, hit2)]:
            names = dict(zip(["a", "b"], upstreams))
            run = RunFactory(
                project=project,
                user=user,
                params={
                    name: {"ref": "runs." + upstream.uuid.hex, "value": "outputs.x"}
                    for name, upstream in names.items()
                },
            )
            for name, upstream in names.items():
                RunEdge.objects.create(
                    upstream=upstream,
                    downstream=run,
                    kind=V1RunEdgeKind.RUN,
                    values={name: "outputs.x"},
                )

            params = SchedulingResolver._resolve_params(run=run)

            assert params == {"a": {"value": 1}, "b": {"value": 1}}
