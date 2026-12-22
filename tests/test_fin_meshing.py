"""Fin geometry: one marker per fin, deflection before meshing, appendages.

These run the real OpenCASCADE/Gmsh toolchain on small STEP files, most of
them only as far as the surface mesh, which is where every decision about
fins is made.
"""

from __future__ import annotations

import math

import gmsh
import numpy as np
import pytest

import backend.mesh_pipeline as pipeline
from backend.gmsh_session import gmsh_session
from backend.mesh_info import read_mesh_info
from backend.mesh_pipeline import (
    HealingReport,
    MeshPipelineError,
    closed_faces,
    connected_face_groups,
    face_group_shape,
    generate_mesh,
    is_fin_shaped,
)
from backend.prism_layers import extrude_prism_layers, front_self_intersections
from backend.sample_geometry import create_reference_rocket_step
from backend.su2_mesh import read_su2_header
from core.frames import Frame
from core.models import (
    FinDeflection,
    FlowParams,
    GeometryParams,
    HingeAxis,
    MeshParams,
    MeshRequest,
    VelocityType,
)
from tests.geometry_helpers import icosphere, write_appendage_rocket_step

SIZING = FlowParams(velocity_type=VelocityType.TAS, velocity_value=50.0)


def surface(geometry: GeometryParams) -> pipeline.SurfaceStage:
    request = MeshRequest(
        geometry=geometry,
        mesh=MeshParams(resolution="coarse", boundary_layers=5, max_targeting_iterations=0),
        sizing_flow=SIZING,
    )
    return pipeline._build_surface_mesh(request, 1.5, lambda message: None, split=False)


def fin_at(azimuth_deg: float, angle_deg: float, **hinge) -> FinDeflection:
    phi = math.radians(azimuth_deg)
    direction = [math.cos(phi), math.sin(phi), 0.0]
    return FinDeflection(
        hinge=HingeAxis(
            name=hinge.pop("name", f"fin_{azimuth_deg:g}"),
            point=hinge.pop("point", [0.04 * direction[0], 0.04 * direction[1], -0.94]),
            direction=hinge.pop("direction", direction),
            frame=hinge.pop("frame", Frame.ROCKET),
        ),
        angle_deg=angle_deg,
        **hinge,
    )


@pytest.fixture(scope="module")
def separate_rocket(tmp_path_factory):
    return create_reference_rocket_step(
        tmp_path_factory.mktemp("rocket") / "separate.step", separate_fins=True
    )


# ---------------------------------------------------------------------------
# 2. One marker per fin, numbered by azimuth
# ---------------------------------------------------------------------------


def test_each_fin_gets_its_own_marker_numbered_by_azimuth(tmp_path):
    step = create_reference_rocket_step(tmp_path / "rocket.step")
    stage = surface(GeometryParams(step_file_path=str(step)))
    names = [name for name, _ in stage.marker_counts]
    assert names == ["WALL_ROCKET", "WALL_FIN_1", "WALL_FIN_2", "WALL_FIN_3", "WALL_FIN_4"]
    azimuths = [info.azimuth_deg for info in stage.fin_markers]
    assert azimuths == pytest.approx([0.0, 90.0, 180.0, 270.0], abs=0.5)
    # Azimuth is measured in the rocket frame: the first fin sits on +X.
    first = stage.fin_markers[0].centroid_rocket_m
    assert first[0] > 0.05 and abs(first[1]) < 1e-3
    assert sum(count for _, count in stage.marker_counts) == len(stage.wall_triangles)


def test_the_blunt_edges_of_a_fin_are_resolved_across_its_thickness(separate_rocket):
    """Two cells across a leading edge invent pressures no real flow has.

    This is the coarse mesh the other tests use, whose general size at the
    fins is 6.75 mm on a 4 mm plate; the edges must come out finer than that.
    """
    stage = surface(GeometryParams(step_file_path=str(separate_rocket)))
    fins = stage.wall_points[stage.wall_triangles[stage.airframe_triangle_count:]]
    normal = np.cross(fins[:, 1] - fins[:, 0], fins[:, 2] - fins[:, 0])
    area = 0.5 * np.linalg.norm(normal, axis=1)
    size = np.sqrt(4.0 / math.sqrt(3.0) * area)
    blunt = np.abs(normal[:, 0]) > 0.8 * 2.0 * area
    assert np.median(size[blunt]) < 0.6 * 0.004


# ---------------------------------------------------------------------------
# 3. Deflection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("angle", [10.0, -10.0])
def test_a_positive_deflection_turns_the_fin_right_handed_outwards(separate_rocket, angle):
    """+delta about the outward axis tilts the leading edge of the +Y fin to +X.

    The hinge is mid-chord of the root, so the trailing half -- where the
    fin's area centroid lies -- moves the other way: towards -X.
    """
    stage = surface(GeometryParams(step_file_path=str(separate_rocket),
                                   fin_deflections=[fin_at(90.0, angle)]))
    fins = {round(info.azimuth_deg / 90.0) % 4: info for info in stage.fin_markers}
    assert len(stage.fin_markers) == 4
    turned = fins[1]
    assert turned.deflection_deg == angle
    assert all(fins[k].deflection_deg == 0.0 for k in (0, 2, 3))
    x_offset = turned.centroid_rocket_m[0]
    assert math.copysign(1.0, x_offset) == -math.copysign(1.0, angle)
    assert abs(x_offset) > 5e-4


def test_an_inward_axis_gives_the_same_deflection(separate_rocket):
    outward = surface(GeometryParams(step_file_path=str(separate_rocket),
                                     fin_deflections=[fin_at(90.0, 8.0)]))
    inward = surface(GeometryParams(step_file_path=str(separate_rocket),
                                    fin_deflections=[fin_at(90.0, 8.0, direction=[0, -1, 0])]))
    a = next(i for i in outward.fin_markers if i.deflection_deg)
    b = next(i for i in inward.fin_markers if i.deflection_deg)
    assert a.centroid_rocket_m == pytest.approx(b.centroid_rocket_m, abs=1e-6)


def test_a_cad_frame_hinge_selects_by_solid_index(separate_rocket):
    """Solid 0 is the body; the +Y fin of the sample is the fourth fin."""
    with gmsh_session("probe"):
        gmsh.model.occ.importShapes(str(separate_rocket))
        gmsh.model.occ.synchronize()
        tags = sorted(t for _, t in gmsh.model.getEntities(3))
        centres = [gmsh.model.occ.getCenterOfMass(3, t) for t in tags]
    index = int(np.argmax([c[1] for c in centres]))  # the solid furthest along CAD +Y
    deflection = FinDeflection(
        hinge=HingeAxis(name="cad", point=[0.94, 0.04, 0.0], direction=[0, 1, 0], frame=Frame.CAD),
        angle_deg=6.0,
        solid_index=index,
    )
    stage = surface(GeometryParams(step_file_path=str(separate_rocket), fin_deflections=[deflection]))
    turned = [info for info in stage.fin_markers if info.deflection_deg]
    assert len(turned) == 1 and turned[0].azimuth_deg == pytest.approx(90.0, abs=1.5)


def test_deflection_needs_separate_solids(tmp_path):
    step = create_reference_rocket_step(tmp_path / "merged.step")
    with pytest.raises(MeshPipelineError, match="separate bodies"):
        surface(GeometryParams(step_file_path=str(step), fin_deflections=[fin_at(90.0, 5.0)]))


def test_a_fin_that_does_not_touch_the_body_is_refused(tmp_path):
    path = tmp_path / "loose.step"
    with gmsh_session("loose"):
        occ = gmsh.model.occ
        occ.addCylinder(0, 0, 0, 0.4, 0, 0, 0.03)
        occ.addBox(0.3, 0.05, -0.002, 0.08, 0.05, 0.004)  # 20 mm off the tube
        occ.synchronize()
        gmsh.write(str(path))
    deflection = fin_at(90.0, 5.0, point=[0.0, 0.06, -0.34])
    with pytest.raises(MeshPipelineError, match="separate solids instead of one body"):
        surface(GeometryParams(step_file_path=str(path), fin_deflections=[deflection]))


# ---------------------------------------------------------------------------
# 9. Appendages: legs, rail buttons, closed faces, narrow gaps
# ---------------------------------------------------------------------------


def test_fin_shape_tells_fins_from_legs_and_buttons():
    with gmsh_session("shapes"):
        occ = gmsh.model.occ
        plate = occ.addBox(0.0, -0.0015, 0.03, 0.07, 0.003, 0.05)
        rod = occ.addCylinder(0.0, 0.035, 0.0, 0.18, 0.0, 0.0, 0.003)
        block = occ.addBox(0.0, -0.036, -0.004, 0.02, 0.006, 0.008)
        occ.synchronize()

        def shape(volume):
            faces = [t for _, t in gmsh.model.getBoundary([(3, volume)], oriented=False)]
            return face_group_shape(faces)

        assert is_fin_shaped(shape(plate), 0.03)
        assert not is_fin_shaped(shape(rod), 0.03)
        assert not is_fin_shaped(shape(block), 0.03)


def test_legs_and_rail_buttons_stay_with_the_body(tmp_path):
    step = write_appendage_rocket_step(tmp_path / "appendages.step")
    stage = surface(GeometryParams(step_file_path=str(step)))
    assert [info.azimuth_deg for info in stage.fin_markers] == pytest.approx(
        [45.0, 135.0, 225.0, 315.0], abs=0.5
    )
    # The leg is on rocket +Y (solver +Y) at about 35 mm, the button on -Y:
    # neither may sit in a fin marker. Every fin centroid is on a diagonal.
    for info in stage.fin_markers:
        x, y, _ = info.centroid_rocket_m
        assert abs(abs(x) - abs(y)) < 2e-3


def test_fin_points_say_which_parts_are_fins(tmp_path):
    step = write_appendage_rocket_step(tmp_path / "appendages.step")
    # Two of the four fins only (rocket frame: azimuth 45 and 225 deg).
    r = 0.05
    points = [[r * math.cos(math.radians(a)), r * math.sin(math.radians(a)), -0.35] for a in (45, 225)]
    stage = surface(GeometryParams(step_file_path=str(step), fin_points=points))
    assert [info.azimuth_deg for info in stage.fin_markers] == pytest.approx([45.0, 225.0], abs=0.5)


def test_closed_faces_off_the_axis_are_cut_too():
    """A leg's cylindrical face wraps its own axis; the axial cuts miss it."""
    report = HealingReport()
    with gmsh_session("closed"):
        occ = gmsh.model.occ
        tube = occ.addCylinder(0.0, 0.0, 0.0, 0.4, 0.0, 0.0, 0.03)
        # 6 mm rod 2 mm off the wall, at 30 deg -- off both axial cutting
        # planes, so only a cut through its own axis opens its face.
        rod = occ.addCylinder(0.1, 0.0, 0.035, 0.2, 0.0, 0.0, 0.003)
        bracket = occ.addBox(0.15, -0.002, 0.025, 0.01, 0.004, 0.009)
        occ.rotate([(3, rod), (3, bracket)], 0, 0, 0, 1, 0, 0, math.radians(30.0))
        occ.fuse([(3, tube)], [(3, rod), (3, bracket)])
        occ.synchronize()
        volumes = [t for _, t in gmsh.model.getEntities(3)]
        before = sum(occ.getMass(3, t) for t in volumes)
        assert closed_faces(volumes)
        assert pipeline._split_closed_faces(volumes, report)
        pieces = [t for _, t in gmsh.model.getEntities(3)]
        assert closed_faces(pieces) == []
        assert sum(occ.getMass(3, t) for t in pieces) == pytest.approx(before, rel=1e-6)
        gmsh.model.mesh.generate(2)
    assert any("own axes" in note for note in report.notes)


@pytest.mark.slow
def test_a_rocket_with_a_leg_in_a_2mm_gap_and_a_tangent_block_meshes(tmp_path):
    """Cylinder, a 6 mm rod 2 mm off the wall, a block touching it tangentially."""
    step = write_appendage_rocket_step(tmp_path / "appendages.step")
    output = tmp_path / "appendages.su2"
    result = generate_mesh(
        MeshRequest(
            geometry=GeometryParams(step_file_path=str(step)),
            mesh=MeshParams(resolution="coarse", boundary_layers=5, max_targeting_iterations=0),
            sizing_flow=SIZING,
        ),
        output,
    )
    markers = read_su2_header(output)["markers"]
    assert set(markers) == {"WALL_ROCKET", "WALL_FIN_1", "WALL_FIN_2", "WALL_FIN_3", "WALL_FIN_4", "FARFIELD"}
    assert any("closer than the stack" in note for note in result.notes)
    info = read_mesh_info(output)
    assert [m.name for m in info["fin_markers"]] == ["WALL_FIN_1", "WALL_FIN_2", "WALL_FIN_3", "WALL_FIN_4"]


def test_connected_groups_are_one_per_fin(tmp_path):
    step = create_reference_rocket_step(tmp_path / "rocket.step")
    with gmsh_session("groups"):
        gmsh.model.occ.importShapes(str(step))
        gmsh.model.occ.synchronize()
        volumes = [t for _, t in gmsh.model.getEntities(3)]
        walls = pipeline._wall_surface_tags(volumes)
        _, fins, _ = pipeline.classify_wall_surfaces(walls)
        assert len(connected_face_groups(fins)) == 4


# ---------------------------------------------------------------------------
# 9b. Prism layers that survive what real CAD hands them
# ---------------------------------------------------------------------------


def test_a_surface_that_already_crosses_itself_still_gets_layers():
    """Two overlapping spheres in one triangulation: the base crosses itself.

    That used to end in "could not build a single valid prism layer"; the
    crossing triangles are now frozen and reported instead.
    """
    a_points, a_triangles = icosphere(3, 1.0)
    b_points, b_triangles = icosphere(3, 1.0)
    points = np.concatenate([a_points, b_points + [1.2, 0.0, 0.0]])
    triangles = np.concatenate([a_triangles, b_triangles + len(a_points)])
    assert len(front_self_intersections(points, triangles))
    result = extrude_prism_layers(points, triangles, first_height=0.01, layers=4, growth_rate=1.2)
    assert result.layers_built == 4
    assert any("the wall surface crosses itself at" in warning for warning in result.warnings)
    assert len(result.frozen_vertices)


def test_layers_in_a_narrow_gap_fill_at_most_forty_percent_of_it():
    """Two spheres 4 mm apart, each wanting a 10 mm stack."""
    a_points, a_triangles = icosphere(4, 0.1)
    b_points, b_triangles = icosphere(4, 0.1)
    gap = 0.004
    points = np.concatenate([a_points, b_points + [0.2 + gap, 0.0, 0.0]])
    triangles = np.concatenate([a_triangles, b_triangles + len(a_points)])
    result = extrude_prism_layers(points, triangles, first_height=0.002, layers=4, growth_rate=1.2)
    # The vertices facing each other across the gap.
    facing = np.flatnonzero(
        (np.abs(points[:, 0] - (0.1 + gap / 2)) < gap / 2 + 1e-4) & (np.hypot(points[:, 1], points[:, 2]) < 1e-3)
    )
    assert len(facing) >= 2
    assert np.all(result.vertex_thickness[facing] <= 0.4 * gap + 1e-9)
    assert any("capped at 40%" in warning for warning in result.warnings)
    assert not len(front_self_intersections(result.points[-len(points):], result.outer_triangles - result.layers_built * len(points)))


def test_only_the_face_that_refuses_is_retried_with_meshadapt(monkeypatch):
    """A failing surface mesh is narrowed down to the face that causes it."""
    report = HealingReport()
    notes: list[str] = []
    with gmsh_session("per_face"):
        occ = gmsh.model.occ
        volume = occ.addCylinder(0.0, 0.0, 0.0, 0.3, 0.0, 0.0, 0.03)
        occ.synchronize()
        walls = pipeline._wall_surface_tags([volume])
        bad = next(t for t in walls if gmsh.model.getType(2, t) == "Cylinder")
        algorithms: dict[int, int] = {}
        real_generate = gmsh.model.mesh.generate
        real_set = gmsh.model.mesh.setAlgorithm

        def set_algorithm(dim, tag, value):
            algorithms[tag] = value
            real_set(dim, tag, value)

        def generate(dim=3):
            visible_only = gmsh.option.getNumber("Mesh.MeshOnlyVisible") == 1
            bad_visible = gmsh.model.getVisibility(2, bad) == 1
            if algorithms.get(bad) != 1 and (not visible_only or bad_visible):
                raise Exception("Impossible to mesh periodic surface 1")
            real_generate(dim)

        monkeypatch.setattr(gmsh.model.mesh, "generate", generate)
        monkeypatch.setattr(gmsh.model.mesh, "setAlgorithm", set_algorithm)
        pipeline._generate_surface_mesh(walls, report, notes.append, split=False)
    assert algorithms == {bad: 1}
    assert any("MeshAdapt" in note for note in report.notes)
    assert any(f"{bad}: Cylinder" in line for line in notes)


def test_healing_a_face_tells_the_caller_to_collect_tags_again(monkeypatch):
    """Healing rebuilds faces under new tags, so it must be reported.

    The caller collected its wall, fin and sizing-field tags before meshing;
    after a face is healed those tags can name faces that no longer exist
    ("Surface 4863 does not exist" on a rocket with landing legs).
    """
    report = HealingReport()
    with gmsh_session("heal_retags"):
        occ = gmsh.model.occ
        volume = occ.addCylinder(0.0, 0.0, 0.0, 0.3, 0.0, 0.0, 0.03)
        occ.synchronize()
        walls = pipeline._wall_surface_tags([volume])
        bad = next(t for t in walls if gmsh.model.getType(2, t) == "Cylinder")
        healed = {"done": False}
        real_generate = gmsh.model.mesh.generate
        real_heal = gmsh.model.occ.healShapes

        def heal(*args, **kwargs):
            healed["done"] = True
            return real_heal(*args, **kwargs)

        def generate(dim=3):
            visible_only = gmsh.option.getNumber("Mesh.MeshOnlyVisible") == 1
            bad_visible = gmsh.model.getVisibility(2, bad) == 1
            if not healed["done"] and (not visible_only or bad_visible):
                raise Exception("The 1D mesh seems not to be forming a closed loop")
            real_generate(dim)

        monkeypatch.setattr(gmsh.model.mesh, "generate", generate)
        monkeypatch.setattr(gmsh.model.occ, "healShapes", heal)
        assert pipeline._generate_surface_mesh(walls, report, lambda _: None, split=True) is True
        assert pipeline._generate_surface_mesh(walls, report, lambda _: None, split=True) is False
    assert any("healed individually" in note for note in report.notes)


def test_a_wall_that_crosses_itself_is_located_for_the_operator():
    """Fewer prism layers cannot cure a wall that already crosses itself."""
    points = np.array(
        [[0, 0, 0], [1, 0, 0], [0, 1, 0], [0.2, 0.2, -0.5], [0.2, 0.2, 0.5], [0.6, 0.2, 0.0]],
        dtype=float,
    )
    crossing = np.array([[0, 1, 2], [3, 4, 5]])
    summary = pipeline._wall_crossing_summary(points, crossing)
    assert summary.startswith("at 2 triangles")
    assert "mm from the nose" in summary
    assert pipeline._wall_crossing_summary(points, crossing[:1]) == ""


def test_a_crack_of_near_coincident_nodes_in_the_wall_is_welded_shut():
    """Two faces ending on nodes a fraction of a micron apart leave a crack.

    The tet mesher leaks through such a crack and fills the inside of the
    body (Daidalos V2 with landing legs); welding the nodes closes it.
    """
    # A closed tetrahedron surface whose last face uses a copy of node 0.
    points = np.array(
        [[0, 0, 0], [1, 0, 0], [0, 1, 0], [0, 0, 1], [1e-8, 0, 0]], dtype=float
    )
    triangles = np.array([[0, 2, 1], [0, 1, 3], [0, 3, 2], [1, 2, 3]])
    cracked = triangles.copy()
    cracked[2, 0] = 4
    _, closed, counts, note = pipeline.close_wall_cracks(points, cracked, [3, 1], 0.1)
    assert "welded 1" in note and "still open" not in note
    assert counts == [3, 1]
    edges = np.sort(np.concatenate([closed[:, [0, 1]], closed[:, [1, 2]], closed[:, [2, 0]]]), axis=1)
    assert set(np.unique(edges, axis=0, return_counts=True)[1]) == {2}
    assert pipeline.close_wall_cracks(points, triangles, [3, 1], 0.1)[3] == ""
