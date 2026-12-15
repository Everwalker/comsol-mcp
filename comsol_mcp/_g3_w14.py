"""W14 domain operations: geometry sequences, work planes, CAD import paths,
coordinate systems, pairs and couplings.

Frozen publishing contract (the control plane dispatches through this):

    OPERATIONS: dict[str, Callable[[Any, str, dict], dict]]

Each entry is called as ``fn(worker, model_tag, arguments)``.  It returns the
operation's ``data`` dictionary on success and raises
``comsol_mcp._g2_contract.ExecutionContractError`` for a refusal, a pre-write
validation failure or a failed engine call that could not have changed the
model.  It never wraps its own result in a ``{"success": ...}`` envelope: the
control plane owns that.  A failure *after* the first engine mutation - a
setter ran but the readback did not match, a build raised, a documented
property name turned out to be absent from the node's own enumeration - is
returned as ``data`` with ``ok``/``status``/``partial_change``/
``execution_state_unknown``/``not_executed`` so the caller sees exactly what
happened.  Nothing is retried silently.

op -> COMSOL API -> verification source
---------------------------------------
geometry.sequence_create
    ``component.geom().create(<tag>,<sdim>)`` -> Programming Reference
    ``model.geom()`` ("Creating and Deleting a Geometry"); javap
    ``GeomList.create(String,int)``.  Readback ``getSDim()``/``lengthUnit()``.
geometry.inspect
    ``geom.feature().tags()`` / ``feature(<ftag>).getType()`` / ``label()`` /
    ``isActive()`` / ``properties()`` / ``getNEntities()`` / ``getBoundingBox()``
    -> Programming Reference "Features for Creating Geometric Primitives",
    "Geometric Entity Counters" (``getNEntities()`` is an int[] whose length is
    2/3/4 for a 1D/2D/3D geometry) and javap ``GeomSequence``/``GeomInfo``.
geometry.feature_create / feature_update / feature_remove
    ``geom.create(<ftag>,<ftype>)`` (Programming Reference "Adding a Geometry
    Feature": *"Feature types are capitalized and case-sensitive, for example
    Rectangle"*), ``feature(<ftag>).set(property,<value>)`` ("Editing a Geometry
    Feature"), ``feature().remove(<ftag>)`` ("Deleting and Disabling Geometry
    Features").  Create types come from the local KB "Geometry Commands" index
    page plus the command pages that were read in full (Rectangle, Block,
    Array, WorkPlane, Import, Finalize/FormUnion+FormAssembly, Move/Copy,
    Compose/Union/Intersection/Difference).
geometry.workplane_create / workplane_edit
    ``geom.create(<ftag>,"WorkPlane")`` + ``feature(<ftag>).geom()`` for the
    nested 2D sequence (Programming Reference WorkPlane page and
    "Geometry Sequences" note: ``model.geom(<gtag>).feature(<ftag>).geom()``
    *"also exists if <ftag> is a work plane feature"*); javap
    ``GeomFeature.geom()``.  The nested sequence is reachable through NodePath
    as ``... feature:<wp> accessor:geom``.
geometry.array_create
    ``geom.create(<ftag>,"Array")`` with the documented table (``type`` in
    linear|rectangular|three-dimensional, ``size`` int, ``fullsize`` double[],
    ``displ`` double[], ``linearsize`` double, ``input`` selection).
geometry.build
    ``geom.run()`` / ``geom.run(<ftag>)`` (Programming Reference "Building
    Geometry Features"; ``run(<ftag>)`` builds ``<ftag>`` and every preceding
    feature and makes it current, ``run()`` also builds Finalize and the
    virtual operations).
geometry.finalize
    ``geom.create("fin","FormUnion"|"FormAssembly")`` + the documented property
    table (``action`` union|assembly, ``imprint``, ``createpairs``,
    ``pairtype``, ``repairtol``...).  "The only allowed tag for the Finalize
    feature is "fin"".
geometry.import
    ``geom.create(<ftag>,"Import")`` + ``set("filename",<path>)``; the
    documented property table differs per detected format (DXF, MPHBIN/MPHTXT
    ``native``, geometry ``sequence``, ``Mesh``).  The engine path is passed
    through verbatim: no normalisation, no globbing, no shell expansion.
geometry.measure
    ``geom.measure()`` -> ``GeomMeasure`` -> ``selection()``
    (``GeomObjectSelection``) + the ``GeomMeasureBase`` getters (javap), and,
    for entity ids, the finalized ``component.measure()`` path already verified
    in W13 (``_g3_common.measure_selection``).
geometry.validate
    composition of the verified reads above plus the documented geometric
    entity counters; a minimum-distance ("design spacing") expectation is
    refused because it would need a ``DistanceMeasurement`` feature whose
    parameter readback has no verified worker path.
definition.component_manage
    ``model.component().create(<tag>[,<type>])`` with the documented type
    vocabulary Component|ExtraDim|MeshComponent, ``remove(<tag>)``,
    ``getType()`` and ``copy(<newTag>,<tag>)``.  The COMSOL 6.4 API reference
    declares ``ModelNodeList`` as a ``ModelEntityList`` and documents its
    inherited copy signature; installed javap and the Worker allow-list confirm
    that the component-list receiver can dispatch it. ``duplicate`` remains
    unavailable because it is not in the Worker allow-list.
definition.coordinate_manage
    ``coordSystem().create(<tag>,<gtag>,<type>)`` with the documented type
    vocabulary (Mapping, VectorBase, Rotated, Boundary, Scaling, Cylindrical,
    SystemFromGeometry, PML, InfiniteElement, AbsorbingLayer), plus the
    ``PropFeature`` property surface; ``coord()``/``isLinear()``/
    ``isOrthonormal()`` are reported as unavailable worker methods instead of
    being guessed.
definition.pair_manage
    ``pair().create(<tag>,<type>[,<gtag>])`` with the documented type
    vocabulary Contact|GeneralContact|Identity|SectorSymmetry,
    ``pair().remove(<tag>)``, ``type()``.  ``source()``/``destination()``
    return a ``LocalSelection`` (javap of the installed 6.4 jar:
    ``Pair.source()``/``Pair.destination()``, Programming Reference
    ``model.pair()``); a ``definition.source``/``definition.destination``
    SelectionSpec binds through ``named(<seltag>)`` (named) or
    ``geom(<gtag>,<dim>)+set(<int...>)`` (explicit), each confirmed by reading
    ``named()``/``entities()``/``dim()`` back off the selection itself.  The
    pre-write checks (owner component, named existence in that component,
    geometry existence, entity dimension vs ``getSDim()``) run before
    ``pair().create()``; a post-create binding failure is returned as data
    (``created``/``partial_change``/``execution_state_unknown``) and never
    rolls the pair or another user's node back.  ``pairName()``/
    ``swap()`` and the contact-search members remain outside the worker
    allow-list and are reported as unavailable.
definition.coupling_manage
    ``cpl().create(<tag>,<type>[,<gtag>])`` with the documented type vocabulary
    (GeneralExtrusion, LinearExtrusion, BoundarySimilarity, IdentityMapping,
    GeneralProjection, LinearProjection, Integration, Average, Maximum,
    Minimum), ``cpl(<tag>).selection().named(<seltag>)`` / ``set(...)`` for the
    source selection, ``remove(<tag>)`` and the ``PropFeature`` property
    surface (``opname`` is a documented property).

Known, reported gaps (refused before the first write, never guessed):
``axisymmetric`` geometry sequences (the documented setter
``GeomSequence.axisymmetric(boolean)`` is not in the worker allow-list),
component ``duplicate`` (not in the worker allow-list), coordinate system ``coord()``/``isLinear()``/``isOrthonormal()``/``masterSystem()``
readback, geometry ``object()``/``problems()``/
``isBuilt()``/``current()``/``angularUnit()`` readback, per-feature properties
of a type whose documented table was not retrieved offline (the engine's own
``properties()`` enumeration is used as the name authority instead, and a name
the node does not expose is reported as a failure instead of being written).

Worker allow-list additions this module would use if the parent applies them
(read from ``worker_java/PersistentComsolWorker.java`` METHODS; the module
never edits Java): ``axisymmetric``, ``isAxisymmetric``, ``angularUnit``,
``current``, ``isBuilt``, ``status``, ``problems``, ``problem``, ``message``,
``hasError``, ``errors``, ``warnings``, ``object``, ``objects``, ``obj``,
``coord``, ``isLinear``, ``isOrthonormal``, ``masterSystem``,
``pairName``, ``swap``,
``hasAutoSelection``, ``manualSelection``, ``searchMethod``, ``searchDist``,
``duplicate``.

``isAxisymmetric`` is now in the worker allow-list (the C07 axisymmetric
measure needs the native flag), so the geometry readback probes it for real
instead of claiming it is unavailable; the setter ``axisymmetric`` is still
refused before the first write. ``objectNames()`` is also available only on a
``GeomSequence`` receiver, and geometry inspection reads it through that
receiver-scoped worker entry.  ``source``/``destination`` were added to the
worker allow-list for the T21 Pair source/destination binding (2026-11-08,
javap-verified zero-argument ``Pair.source()``/``Pair.destination()`` getters
only); ``pairName()``/``swap()`` and the contact-search members
remain refused before the first write.
"""

from __future__ import annotations

import hashlib
import os
from typing import Any, Callable, Mapping, Sequence

from ._g2_contract import ExecutionContractError, NodePath
from ._g2_engine import _actual_node_type_id_for_file_property, _call, _worker_failure_unknown, property_set
from ._g2_property_path_guard import require_known_file_path
from ._execution_contract import PreWriteRefusal
from ._g3_common import (
    MEASURE_METRICS,
    all_entities_of_dimension,
    apply_local_selection,
    call_probe,
    definition_properties,
    describe_engine_failure,
    measure_selection,
    node_not_found,
    operation_arguments,
    optional_property_available,
    probe_state_unknown,
    property_definition,
    property_read_rows,
    reject_unknown_keys,
    require_bool,
    require_int,
    require_mapping,
    require_number,
    require_string,
    require_string_array,
    resolve_path,
    selection_readback_completed,
    selection_state,
    tag_conflict,
    tag_list,
    typed_value_from_json,
    validate_selection_spec,
    validate_tag,
)

# ---------------------------------------------------------------------------
# Verified vocabularies
# ---------------------------------------------------------------------------

#: ``geom.create(<ftag>,<ftype>)`` type strings.  Source: the local COMSOL 6.4
#: knowledge base page "Geometry Commands"
#: (``doc/help/.../comsol_api_geom.48.057.html``), whose index lists the
#: case-sensitive command names; multi-command pages are split on ", " and the
#: four ``Import ...`` pages collapse to the single ``Import`` type string
#: because all four are documented as ``create(<ftag>,"Import")`` with the
#: format selected by the ``filename`` property.  ``Finalize`` is the page for
#: the two create types ``FormUnion``/``FormAssembly`` (that page's SYNTAX
#: block is quoted in the module docstring).  The create *shape*
#: (``create(<ftag>,ftype)``, capitalized and case-sensitive) is the documented
#: "Adding a Geometry Feature" rule, and ``GeomSequence.create(String,String)``
#: is javap-verified.
GEOMETRY_FEATURE_TYPE_IDS = frozenset(
    {
        "AdjacentSelection",
        "Array",
        "BallSelection", "BoxSelection", "CylinderSelection", "DiskSelection",
        "BezierPolygon",
        "Block",
        "CentroidMeasurement",
        "Chamfer",
        "Circle",
        "CircularArc",
        "CollapseEdges",
        "CollapseFaces",
        "CollapseFaceRegions",
        "Compose", "Union", "Intersection", "Difference",
        "CompositeDomains",
        "CompositeEdges",
        "CompositeFaces",
        "Cone",
        "ConvertToSolid", "ConvertToSurface", "ConvertToCurve", "ConvertToPoint",
        "CrossSection",
        "CubicBezier",
        "Cylinder",
        "Delete",
        "DistanceMeasurement",
        "ECone",
        "EditObject",
        "Ellipse",
        "Ellipsoid",
        "ExplicitSelection",
        "Extract",
        "Extrude",
        "Fillet",
        "FormAssembly", "FormUnion",
        "Helix",
        "Hexahedron",
        "IgnoreEdges",
        "IgnoreFaces",
        "IgnoreVertices",
        "Import",
        "InterpolationCurve",
        "Interval",
        "LineSegment",
        "LogicalExpressionSelection",
        "MergeEdges",
        "MergeFaces",
        "MergeVertices",
        "MeshControlDomains",
        "MeshControlEdges",
        "MeshControlFaces",
        "MeshControlVertices",
        "Mirror",
        "Move", "Copy",
        "Offset",
        "ParameterCheck",
        "ParametricCurve",
        "ParametricSurface",
        "PartInstance",
        "Partition",
        "PartitionDomains",
        "PartitionEdges",
        "PartitionFaces",
        "Point",
        "Polygon",
        "Pyramid",
        "QuadraticBezier",
        "Rectangle",
        "RemoveDetails",
        "Revolve",
        "RigidTransform",
        "Rotate",
        "Scale",
        "Sphere",
        "Split",
        "Square",
        "Sweep",
        "Tangent",
        "Tetrahedron",
        "Thicken2D",
        "Torus",
        "UnionSelection", "IntersectionSelection", "DifferenceSelection", "ComplementSelection",
        "WorkPlane",
    }
)

#: Geometry feature type strings the offline COMSOL 6.4 knowledge base does NOT
#: quote in a ``geom(<gtag>).create(<ftag>,"<Type>")`` call, so this layer
#: refuses them before the first engine change instead of guessing: they stay
#: visible as refused names with their reason, never as accepted ones.
GEOMETRY_FEATURE_TYPE_IDS_UNVERIFIED = frozenset(
    {
        "CompositeCurve",   # no create() quote in any geometry page
        "FromMesh",         # no create() quote in any geometry page
        "If", "ElseIf", "Else", "EndIf",  # conditional commands: pages exist, no create() quote
    }
)

#: Geometry *sequence* type strings that are not geometry *features*; the
#: Programming Reference creates them as ``model.geom().create(<tag>,"Part",sDim)``
#: (Geometry Parts page), which is a different call than feature creation, so
#: W14 does not accept them as a ``type_id``.
GEOMETRY_SEQUENCE_TYPE_IDS_UNSUPPORTED = frozenset({"Part"})

#: The Finalize feature's tag is fixed by the Programming Reference: "The only
#: allowed tag for the Finalize feature is "fin"".
FINALIZE_TAGS = {"FormUnion": "fin", "FormAssembly": "fin"}

#: Documented property tables for the geometry feature types whose command page
#: was read in full from the local COMSOL 6.4 knowledge base.  A type present
#: here has its property *names* checked before the first write; a type absent
#: from this table falls back to the node's own ``properties()`` enumeration
#: (see ``_feature_properties``).
GEOMETRY_FEATURE_PROPERTIES: dict[str, frozenset[str]] = {
    # comsol_api_geom.48.128.html (Rectangle), Table 3-146 + Table 3-147.
    "Rectangle": frozenset(
        {
            "base", "color", "contributeto", "customcolor", "createpar", "definedby",
            "layer", "layerleft", "layerright", "layertop", "layerbottom", "pos",
            "postype", "posvertex", "rot", "sellayer", "sellayershow", "selresult",
            "selresultshow", "size", "type", "orientdef", "input", "keep",
            "leftmargin", "rightmargin", "bottommargin", "topmargin", "height",
            "width",
        }
    ),
    # comsol_api_geom.48.062.html (Block), Table 3-31 + Table 3-32.
    "Block": frozenset(
        {
            "axis", "axistype", "base", "color", "customcolor", "createpar",
            "definedby", "layer", "layertop", "layerbottom", "layerleft",
            "layerright", "layerfront", "layerback", "size", "pos", "postype",
            "posvertex", "rot", "type", "sellayer", "sellayershow", "selresult",
            "selresultshow", "contributeto", "workplanesrc", "workplane",
        }
    ),
    # comsol_api_geom.48.059.html (Array), Table 3-27.
    "Array": frozenset(
        {
            "displ", "input", "propagatesel", "size", "type", "fullsize",
            "linearsize", "indexattr", "indexattrtag", "indexattrtags",
            "selresult", "selresultshow", "color", "customcolor",
        }
    ),
    # comsol_api_geom.48.143.html (WorkPlane), Tables 3-184..3-195.
    "WorkPlane": frozenset(
        {
            "absrepairtol", "repairtol", "repairtoltype", "unite",
            "showcoincident", "showintersection", "showcoordsys",
            "showprojection", "workplane3d",
            "planetype", "contributeto", "quickplane", "quickorigin",
            "originvertex", "quickaxis", "axisvertex", "displ", "rot",
            "face", "offset", "reverse", "offsettype", "offsetvertex", "origin",
            "faceparallelaxis", "edge", "edgeparallelorigin", "edgeparallelaxis",
            "angle", "adjface", "circedge", "circpoint", "circvertex",
            "circoffset", "normalvector", "normalpoint", "normalcoord",
            "normalvertex", "vertex1", "vertex2", "vertex3", "genpoints",
            "transax2", "transax3", "transaxis", "selresult", "selresultshow",
            "color", "customcolor",
        }
    ),
    # comsol_api_geom.48.090.html (Finalize), Table 3-87.
    "FormUnion": frozenset(
        {
            "absrepairtol", "action", "createpairs", "fastpairdetection",
            "frame", "imprint", "repairtol", "repairtoltype", "pairtype",
            "splitpairs",
        }
    ),
    "FormAssembly": frozenset(
        {
            "absrepairtol", "action", "createpairs", "fastpairdetection",
            "frame", "imprint", "repairtol", "repairtoltype", "pairtype",
            "splitpairs",
        }
    ),
    # comsol_api_geom.48.114.html (Move, Copy), Table 3-118.
    "Move": frozenset(
        {
            "displx", "disply", "displz", "displ", "specify", "input", "keep",
            "indexattr", "indexattrtag", "indexattrtags", "selresult",
            "selresultshow", "color", "customcolor", "contributeto",
        }
    ),
    "Copy": frozenset(
        {
            "displx", "disply", "displz", "displ", "specify", "input", "keep",
            "indexattr", "indexattrtag", "indexattrtags", "selresult",
            "selresultshow", "color", "customcolor", "contributeto",
        }
    ),
    # comsol_api_geom.48.070.html (Compose, Union, Intersection, Difference),
    # Table 3-45.
    "Compose": frozenset(
        {
            "absrepairtol", "color", "customcolor", "formula", "input", "input2",
            "intbnd", "keep", "keepadd", "keeplowerdim", "keepsubtract",
            "repairtol", "repairtoltype", "selresult", "selresultshow",
        }
    ),
    "Union": frozenset(
        {
            "absrepairtol", "color", "customcolor", "formula", "input", "input2",
            "intbnd", "keep", "keepadd", "keeplowerdim", "keepsubtract",
            "repairtol", "repairtoltype", "selresult", "selresultshow",
        }
    ),
    "Intersection": frozenset(
        {
            "absrepairtol", "color", "customcolor", "formula", "input", "input2",
            "intbnd", "keep", "keepadd", "keeplowerdim", "keepsubtract",
            "repairtol", "repairtoltype", "selresult", "selresultshow",
        }
    ),
    "Difference": frozenset(
        {
            "absrepairtol", "color", "customcolor", "formula", "input", "input2",
            "intbnd", "keep", "keepadd", "keeplowerdim", "keepsubtract",
            "repairtol", "repairtoltype", "selresult", "selresultshow",
        }
    ),
    # comsol_api_geom.48.098/099/100/101.html (Import DXF / Geometry Sequence /
    # Mesh Part / mphbin-mphtxt).  The union of the four documented tables; the
    # engine selects the table from the detected format.
    "Import": frozenset(
        {
            "alllayers", "color", "contributeto", "convert", "customcolor",
            "filename", "includevirtual", "layers", "repairgeom", "repairtol",
            "sequence", "mesh", "meshfilename", "type", "selresult",
            "selresultshow", "selindividual", "selindividualshow",
        }
    ),
}

#: Documented object-selection *property* names of a geometry feature
#: (``feature(<ftag>).selection(<property>)``, Programming Reference "Editing a
#: Geometry Feature" and the per-feature pages).  A type listed here only
#: accepts those names; a type that is not listed accepts the caller's names and
#: lets the engine reject an unknown one.
GEOMETRY_FEATURE_INPUT_SELECTIONS: dict[str, frozenset[str]] = {
    "Rectangle": frozenset({"input"}),
    "Block": frozenset({"input"}),
    "Array": frozenset({"input"}),
    "Move": frozenset({"input"}),
    "Copy": frozenset({"input"}),
    "Compose": frozenset({"input", "input2"}),
    "Union": frozenset({"input", "input2"}),
    "Intersection": frozenset({"input", "input2"}),
    "Difference": frozenset({"input", "input2"}),
}

#: Pair types (Programming Reference ``model.pair()``): "The type type is
#: Contact, GeneralContact, Identity, or SectorSymmetry."
PAIR_TYPE_IDS = frozenset({"Contact", "GeneralContact", "Identity", "SectorSymmetry"})

#: Coupling types (Programming Reference ``model.cpl()``): "The supported types
#: are GeneralExtrusion, LinearExtrusion, BoundarySimilarity, IdentityMapping,
#: GeneralProjection, LinearProjection, Integration, Average, Maximum, and
#: Minimum."
COUPLING_TYPE_IDS = frozenset(
    {
        "GeneralExtrusion", "LinearExtrusion", "BoundarySimilarity",
        "IdentityMapping", "GeneralProjection", "LinearProjection",
        "Integration", "Average", "Maximum", "Minimum",
    }
)

#: Coordinate system types (Programming Reference ``model.coordSystem()``,
#: COMSOL 6.4 KB docs 4096 and 3626).  Every string below is quoted in a
#: ``coordSystem().create(<tag>,<gtag>,"<Type>")`` example: Mapping, VectorBase,
#: Rotated, Boundary, Cylindrical, Spherical, FromGeometry, Scaling, Combined,
#: Composite, PML, InfiniteElement, AbsorbingLayer.  ``SystemFromGeometry`` is
#: the name the same page's type list uses for the ``FromGeometry`` example
#: ("system from geometry (SystemFromGeometry)"), so both spellings are
#: accepted and neither is guessed.
COORDINATE_SYSTEM_TYPE_IDS = frozenset(
    {
        "Mapping", "VectorBase", "Rotated", "Boundary", "Scaling",
        "Cylindrical", "Spherical", "FromGeometry", "SystemFromGeometry",
        "Combined", "Composite", "PML", "InfiniteElement", "AbsorbingLayer",
    }
)

#: Component node types (Programming Reference ``model.component()``): "one of
#: the following types, set as the string <type>: Component, for a normal
#: geometry component; ExtraDim, for an extra dimension; or MeshComponent, for
#: a mesh component."
COMPONENT_TYPE_IDS = frozenset({"Component", "ExtraDim", "MeshComponent"})

#: Methods that the installed worker refuses because they are not listed in
#: ``comsol_mcp/worker_java/PersistentComsolWorker.java``'s ``METHODS`` set.
#: Every one of these is documented COMSOL API surface; the worker allow-list is
#: the only reason this layer cannot call it.  Verifying the absence here turns
#: "we would need an allow-list entry" into a precise, testable refusal instead
#: of a silent null.  ``test_g3_w14.py`` re-reads the Java source and fails if
#: one of these methods has been added without this table being repaired.
#: Repaired 2026-09-20: ``current``, ``problems``, ``problem``, ``hasError`` and
#: ``type`` were added to the worker allow-list for the W15/W16 surface and were
#: removed here so this table keeps meaning "still absent from the worker".
#: ``copy`` was verified for the component-list receiver from
#: ``ModelNodeList extends ModelEntityList`` (COMSOL 6.4 API docs; installed
#: javap) and removed from this set in W14 repair work.  ``source`` and
#: ``destination`` were removed from this set on 2026-11-08 for T21: the worker
#: allow-list now carries the javap-verified ``Pair.source()``/
#: ``Pair.destination()`` getters, and ``definition.pair_manage`` binds and
#: reads the pair selections through them instead of refusing.
WORKER_UNAVAILABLE_METHODS = frozenset(
    {
        "axisymmetric", "angularUnit", "isBuilt",
        "status", "message", "errors",
        "warnings", "obj", "coord",
        "isLinear", "isOrthonormal", "masterSystem",
        "pairName", "swap", "hasAutoSelection", "manualSelection",
        "searchMethod", "searchDist", "duplicate",
    }
)

#: Geometry entity-counter getters verified in javap of ``com.comsol.model.GeomInfo``.
#: The Programming Reference "Geometric Entity Counters" page documents the
#: return shapes: ``getNEntities()`` is an int[] whose length is 2/3/4 for a
#: 1D/2D/3D geometry (one count per entity dimension).  Only ``getNEntities``
#: and ``getNFiniteVoids`` are also in the worker allow-list; the other four
#: getters are documented but not allow-listed and are therefore reported as
#: unavailable instead of being called and silently failed.
GEOMETRY_ENTITY_COUNTERS: dict[str, str] = {
    "n_entities": "getNEntities",
    "n_domains": "getNDomains",
    "n_boundaries": "getNBoundaries",
    "n_edges": "getNEdges",
    "n_vertices": "getNVertices",
    "n_finite_voids": "getNFiniteVoids",
}

#: The subset of :data:`GEOMETRY_ENTITY_COUNTERS` that can actually be called.
GEOMETRY_COUNTERS_ALLOWLISTED = ("n_entities", "n_finite_voids")

#: Expectations ``geometry.validate`` can evaluate with a verified read path.
GEOMETRY_EXPECTATION_KEYS = frozenset(
    {
        "dimension", "entity_counts", "bounding_box", "feature_tags",
        "length_unit", "volume", "area", "tolerance",
    }
)

#: Expectations the catalogue names but this layer refuses: "design spacing"
#: needs a ``DistanceMeasurement`` feature, and its parameter readback path is
#: not verified for the installed worker.
GEOMETRY_REFUSED_EXPECTATION_KEYS = frozenset(
    {"design_spacing", "min_distance", "clearance"}
)


# ---------------------------------------------------------------------------
# shared helpers (kept local: this module must not edit _g3_common)
# ---------------------------------------------------------------------------


def _status(applied: Sequence[Any], failed: Sequence[Any], not_executed: Sequence[Any],
            execution_state_unknown: bool, pre_committed_mutation: bool = False) -> dict[str, Any]:
    """Normalise the applied/failed/not_executed envelope.

    ``pre_committed_mutation`` must be set by callers that had already issued
    an engine mutation *before* the loop this envelope summarises (T21 pair
    create commits ``pair().create()`` before the selection-binding loop):
    without it the ``partial_change`` formula assumes the loop's first
    mutation is the operation's first mutation and would report
    ``partial_change=false`` next to ``created=true``.
    """
    if execution_state_unknown:
        status = "EXECUTION_STATE_UNKNOWN"
    elif failed:
        status = "PARTIAL_FAILURE" if (applied or pre_committed_mutation) else "FAILED"
    else:
        status = "APPLIED"
    return {
        "ok": not failed,
        "status": status,
        "partial_change": bool(applied) or bool(execution_state_unknown) or bool(pre_committed_mutation),
        "execution_state_unknown": bool(execution_state_unknown),
        "applied_count": len(applied),
        "failed_count": len(failed),
        "not_executed_count": len(not_executed),
    }


def _property_write(node_path: Mapping[str, Any], worker: Any, model_tag: str,
                    payload: Sequence[dict[str, Any]], *,
                    documented_import_filename_fallback: bool = False) -> dict[str, Any]:
    """Run the G2 property-set discipline and normalise its envelope."""
    if not payload:
        return {"applied": [], "failed": [], "not_executed": [], "execution_state_unknown": False,
                "readback_values": {}, "engine_error": None}
    if documented_import_filename_fallback:
        # COMSOL 6.4 documents Import.filename as String and the setter shape
        # set(property,value): KB doc 4241/chunk 16969, source SHA-256
        # c6314b25ce71f0874f8d849711c5dc42b2aee37bce8085234717a6bbdb353650.
        # PropFeature exposes getString: doc 7582/chunk 22860, SHA-256
        # ce5b7db953dd366ecb91e4a3feee92014d1655aacc6fbf30aaef9e97eaf12ce6.
        # Keep the exception exact: only this feature/property pair gets the
        # documented String setter and getString readback; all other unknown
        # properties still go through G2's fail-closed metadata path.
        filename_rows = [item for item in payload if item.get("name") == "filename"]
        if len(filename_rows) != 1:
            raise ExecutionContractError("INVALID_REQUEST", "the Import filename adapter requires exactly one filename row")
        filename_item = filename_rows[0]
        typed = filename_item.get("value")
        if (not isinstance(typed, Mapping) or typed.get("kind") != "string"
                or typed.get("shape") != [] or not isinstance(typed.get("data"), str)
                or typed.get("java_signature") != "java.lang.String"):
            raise ExecutionContractError("PROPERTY_TYPE_MISMATCH", "Import.filename requires the documented Java String scalar contract")
        node = resolve_path(worker, model_tag, node_path, label="Import feature")[1]
        actual_type = _call(node, "getType")
        if actual_type != "Import":
            raise ExecutionContractError("API_UNSUPPORTED", "the Import.filename adapter resolved a non-Import feature")
        applied: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        not_executed: list[dict[str, Any]] = []
        try:
            _call(node, "set", "filename", typed["data"])
            readback = _call(node, "getString", "filename")
            observed = {"kind": "string", "shape": [], "data": readback,
                        "java_signature": "java.lang.String"}
            if not isinstance(readback, str) or readback != typed["data"]:
                failed.append({"name": "filename", "error": "Import.filename String readback did not exactly match",
                               "readback": observed, "partial_change": True,
                               "execution_state_unknown": True})
                not_executed.extend(item for item in payload if item is not filename_item)
                return {"applied": applied, "failed": failed, "not_executed": not_executed,
                        "execution_state_unknown": True, "readback_values": {},
                        "engine_error": "Import.filename String readback mismatch"}
            applied.append({"name": "filename", "value": dict(typed), "readback": observed,
                            "readback_match": True,
                            "comparison": {"requested_kind": "string", "returned_kind": "string",
                                           "matched": True, "rule": "exact_documented_import_filename_string"}})
        except Exception as exc:  # after dispatch, COMSOL may have partially applied the property
            failed.append({"name": "filename", "error": str(exc),
                           "code": getattr(exc, "code", "ENGINE_CALL_FAILED"),
                           "partial_change": True, "execution_state_unknown": True})
            not_executed.extend(item for item in payload if item is not filename_item)
            return {"applied": applied, "failed": failed, "not_executed": not_executed,
                    "execution_state_unknown": True, "readback_values": {}, "engine_error": str(exc)}
        remaining = [item for item in payload if item is not filename_item]
        if not remaining:
            return {"applied": applied, "failed": failed, "not_executed": not_executed,
                    "execution_state_unknown": False,
                    "readback_values": {"filename": applied[0]["readback"]}, "engine_error": None}
        try:
            rest = _property_write(node_path, worker, model_tag, remaining)
        except ExecutionContractError as exc:
            rest = {"applied": [], "failed": [{"name": remaining[0].get("name"), "error": str(exc),
                                                 "code": exc.code, "partial_change": False,
                                                 "execution_state_unknown": False}],
                    "not_executed": remaining[1:], "execution_state_unknown": False,
                    "readback_values": {}, "engine_error": str(exc)}
        applied.extend(rest["applied"])
        failed.extend(rest["failed"])
        return {"applied": applied, "failed": failed,
                "not_executed": list(rest["not_executed"]),
                "execution_state_unknown": bool(rest["execution_state_unknown"]),
                "readback_values": {"filename": applied[0]["readback"], **rest["readback_values"]},
                "engine_error": rest["engine_error"]}
    result = property_set(worker, model_tag, node_path, list(payload))
    data = result.get("data") if isinstance(result, Mapping) else None
    data = data if isinstance(data, Mapping) else {}
    applied = list(data.get("applied") or [])
    return {
        "applied": applied,
        "failed": list(data.get("failed") or []),
        "not_executed": list(data.get("not_executed") or []),
        "execution_state_unknown": bool(result.get("execution_state_unknown")),
        "readback_values": {row.get("name"): row.get("readback") for row in applied if isinstance(row, Mapping) and row.get("name") is not None},
        "engine_error": result.get("error"),
    }


def _unavailable(method: str) -> dict[str, Any]:
    """Evidence record for a documented method the installed worker refuses."""
    return {
        "status": "UNVERIFIED_WORKER_METHOD_UNAVAILABLE",
        "method": method,
        "allowlist_entry_required": method,
        "note": (
            "the COMSOL 6.4 API documents this method, but the installed "
            "PersistentComsolWorker METHODS allow-list does not contain it, so no "
            "value can be read or written through the worker"
        ),
    }


def _refuse_unavailable(method: str, action: str) -> ExecutionContractError:
    return ExecutionContractError(
        "API_UNSUPPORTED",
        f"{action} requires the documented COMSOL method {method!r}, which is not in the installed "
        f"worker's method allow-list; refusing before the first engine change "
        f"(allowlist_entry_required={method!r})",
    )


def _component_path(component: str) -> dict[str, Any]:
    return {"segments": [{"collection": "component", "tag": component}]}


def _component_tag_from_path(path: Any, *, label: str = "path") -> str:
    parsed = NodePath.from_wire(path)
    if not parsed.segments:
        raise ExecutionContractError("INVALID_NODE_PATH", f"{label} must start with a component segment")
    first = parsed.segments[0]
    if first.accessor is not None or first.collection != "component" or first.tag is None:
        raise ExecutionContractError(
            "INVALID_NODE_PATH", f"{label} must start with a component:<tag> segment"
        )
    return str(first.tag)


def _require_component(worker: Any, model_tag: str, component: str) -> Any:
    component = validate_tag(component, "component")
    model = _call(worker.client(), "model", model_tag)
    probe = call_probe(model, "component")
    if probe_state_unknown(probe):
        # T21 r4 correction (r3 parent assessment, shared-helper class): a
        # structured UNKNOWN from this shared component() collection probe is
        # the probe's own uncertainty, not one route's option, so the r3
        # opt-in flag is gone and every caller that reaches this helper stops
        # here - before the component(tag) lookup and every later dependent
        # call made through this helper's own return path.  That boundary is
        # this helper's direct callers only; paths that bypass the helper are
        # not covered by this guard.
        # probe_state_unknown is the structured predicate only: an ordinary
        # (non-structured) probe miss still falls through to the pre-existing
        # optional-miss lookup below, and the successful-collection paths
        # (NODE_NOT_FOUND / return) are unchanged.
        raise ExecutionContractError(
            "EXECUTION_STATE_UNKNOWN",
            f"the existence of component {component!r} is unknown: the model component() "
            "collection probe ended in an uncertain execution state; this request stops "
            "before the component(tag) lookup and every later dependent call, so no "
            "existence, mutation or retry outcome is claimed",
        )
    if probe["ok"] and probe["value"] is not None:
        tags = tag_list(probe["value"])
        if component not in tags:
            raise node_not_found(f"component {component!r} does not exist")
    return _call(model, "component", component)


def _node_kind(node: Any) -> str | None:
    """Best-effort type readback without suppressing a Worker UNKNOWN."""
    try:
        value = _call(node, "getType")
    except Exception as exc:
        if _worker_failure_unknown(exc):
            if isinstance(exc, ExecutionContractError) and exc.code == "EXECUTION_STATE_UNKNOWN":
                raise
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN", "geometry feature type read ended in an unresolved Worker state",
                stage="post_dispatch", details={"probe": "getType", "cause_type": type(exc).__name__},
            ) from exc
        return None
    return str(value) if value is not None else None


def _sequence_from_path(worker: Any, model_tag: str, path: Any, *,
                        label: str = "geometry") -> tuple[dict[str, Any], Any, str, dict[str, Any]]:
    """Resolve a path that yields a ``GeomSequence``.

    ``component:<c> geom:<g>``            -> the geometry sequence itself.
    ``component:<c> geom:<g> feature:<wp>`` with ``getType() == "WorkPlane"``
    -> ``feature(<wp>).geom()``, the nested 2D sequence (javap
    ``GeomFeature.geom()``; the Programming Reference WorkPlane page documents
    ``...feature(<ftag>).geom().feature()`` for a work plane feature).

    Returns ``(canonical path, sequence node, kind, info)``.
    """
    parsed = NodePath.from_wire(path)
    if not parsed.segments:
        raise ExecutionContractError("INVALID_NODE_PATH", f"{label} must name a geometry or work plane")
    last = parsed.segments[-1]
    if last.accessor is not None or last.collection is None or last.tag is None:
        raise ExecutionContractError(
            "INVALID_NODE_PATH", f"{label} must end in a geom:<tag> or feature:<tag> segment"
        )
    canonical, node = resolve_path(worker, model_tag, path, label=label)
    if last.collection == "geom":
        return canonical, node, "geometry_sequence", {"geometry": str(last.tag), "workplane": None}
    if last.collection == "feature":
        kind = _node_kind(node)
        if kind != "WorkPlane":
            raise ExecutionContractError(
                "INVALID_NODE_PATH",
                f"{label} ends in feature {last.tag!r} of type {kind!r}; only a WorkPlane feature owns a "
                f"nested geometry sequence",
            )
        segments = list(parsed.segments) + [("accessor", "geom")]
        inner = NodePath.from_wire(
            {"segments": [segment.as_dict() for segment in parsed.segments] + [{"accessor": "geom"}]}
        )
        inner_path = inner.as_dict()
        sequence = resolve_path(worker, model_tag, inner_path, label=label)[1]
        parent = NodePath(tuple(parsed.segments[:-1])).as_dict()
        return inner_path, sequence, "workplane_sequence", {
            "geometry": None, "workplane": str(last.tag), "parent_path": parent,
            "segments": len(segments),
        }
    raise ExecutionContractError(
        "INVALID_NODE_PATH",
        f"{label} must end in a geom:<tag> segment or a feature:<tag> WorkPlane segment "
        f"(received {last.collection!r})",
    )


def _feature_collection(sequence: Any) -> Any:
    return _call(sequence, "feature")


def _feature_tags(sequence: Any) -> list[str]:
    raw = _call(_feature_collection(sequence), "tags")
    if not isinstance(raw, (list, tuple)) or not all(isinstance(item, str) for item in raw):
        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "COMSOL feature().tags() did not return a string list")
    return [str(item) for item in raw]


def _feature_node(sequence: Any, tag: str) -> Any:
    return _call(sequence, "feature", tag)


def _feature_type(sequence: Any, tag: str) -> str | None:
    return _node_kind(_feature_node(sequence, tag))


def _require_feature(sequence: Any, tag: str, *, label: str = "feature") -> Any:
    if tag not in _feature_tags(sequence):
        raise node_not_found(f"{label} {tag!r} does not exist in this geometry sequence")
    return _feature_node(sequence, tag)


def _validate_feature_type(type_id: Any) -> str:
    type_id = require_string(type_id, "type_id", max_length=64)
    if type_id == "Finalize":
        raise ExecutionContractError(
            "API_UNSUPPORTED",
            'the geometry "Finalize" page documents the two create type strings "FormUnion" and '
            '"FormAssembly"; use one of those (Finalize itself is not a create type string)',
        )
    if type_id not in GEOMETRY_FEATURE_TYPE_IDS:
        if type_id in GEOMETRY_FEATURE_TYPE_IDS_UNVERIFIED:
            raise ExecutionContractError(
                "API_UNSUPPORTED",
                f"{type_id!r} is a documented geometry command in the local COMSOL 6.4 knowledge base, but no "
                f"create() call quoting that type string was retrieved offline, so this layer refuses it before "
                f"the first engine change instead of guessing the string",
            )
        if type_id in GEOMETRY_SEQUENCE_TYPE_IDS_UNSUPPORTED:
            raise ExecutionContractError(
                "API_UNSUPPORTED",
                f"{type_id!r} is a geometry *sequence* type (model.geom().create(<tag>,\"Part\",sDim)), not a "
                f"geometry feature type: it cannot be passed as a feature type_id",
            )
        raise ExecutionContractError(
            "API_UNSUPPORTED",
            f"{type_id!r} is not in the verified COMSOL 6.4 geometry feature type vocabulary "
            f"(local KB \"Geometry Commands\" index)",
        )
    return type_id


def _feature_create_node(worker: Any, model_tag: str, sequence_path: Mapping[str, Any], sequence: Any,
                         tag: Any, type_id: Any) -> dict[str, Any]:
    """Create one geometry feature with pre-write conflict checks and readback."""
    tag = validate_tag(tag, "tag")
    type_id = _validate_feature_type(type_id)
    required_tag = FINALIZE_TAGS.get(type_id)
    if required_tag is not None and tag != required_tag:
        raise ExecutionContractError(
            "INVALID_REQUEST",
            f'the Finalize feature ({type_id}) has the fixed tag {required_tag!r}: "The only allowed tag for '
            f'the Finalize feature is "fin""',
        )
    existing = _feature_tags(sequence)
    if tag in existing:
        current = _feature_type(sequence, tag)
        if current is not None and current != type_id:
            raise ExecutionContractError(
                "TYPE_CONFLICT",
                f"geometry feature {tag!r} already exists with type {current!r} (requested {type_id!r})",
            )
        raise tag_conflict(f"geometry feature {tag!r} already exists")
    _call(_feature_collection(sequence), "create", tag, type_id)
    after = _feature_tags(sequence)
    if tag not in after:
        raise ExecutionContractError(
            "EXECUTION_STATE_UNKNOWN",
            f"geometry feature {tag!r} was created but the post-create tag readback does not show it",
        )
    readback = _feature_type(sequence, tag)
    if readback is not None and readback != type_id:
        raise ExecutionContractError(
            "EXECUTION_STATE_UNKNOWN",
            f"geometry feature {tag!r} readback type {readback!r} does not match the requested {type_id!r}",
        )
    segments = list(NodePath.from_wire(sequence_path).segments)
    feature_path = NodePath(tuple(segments) + (NodePath.from_wire(
        {"segments": [{"collection": "feature", "tag": tag}]}).segments[0],)).as_dict()
    return {
        "path": feature_path,
        "sequence_path": NodePath.from_wire(sequence_path).as_dict(),
        "tag": tag,
        "type_id": type_id,
        "type_readback": readback,
        "created": True,
        "readback": {"tags": after, "type": readback},
    }


def _engine_properties(node: Any) -> list[str]:
    """The node's own ``properties()`` enumeration (PropFeature, javap)."""
    raw = _call(node, "properties")
    if not isinstance(raw, (list, tuple)) or not all(isinstance(item, str) for item in raw):
        raise ExecutionContractError("EXECUTION_STATE_UNKNOWN", "COMSOL properties() did not return a string list")
    return [str(item) for item in raw]


def _feature_properties(node: Any, definition: Mapping[str, Any], type_id: str, *,
                        label: str = "definition",
                        allow_documented_import_filename_fallback: bool = False) -> tuple[list[dict[str, Any]], str]:
    """Build a validated ``property_set`` payload for a geometry feature.

    Property *names* come from the documented table for ``type_id`` when the
    command page was read offline; otherwise from the node's own
    ``properties()`` enumeration (the engine, not this layer, is then the name
    authority). Value kind and rank come from authoritative ``getValueType``
    metadata, except for the documented Import.filename contract: COMSOL 6.4
    returns the dynamic type "File", while the verified setter/readback is a
    Java String scalar. That one pair uses its narrow documented adapter.
    """
    documented = GEOMETRY_FEATURE_PROPERTIES.get(type_id)
    if documented is not None:
        if allow_documented_import_filename_fallback and type_id == "Import" and "filename" in definition:
            reject_unknown_keys(definition, documented, label)
            filename_adapter_source = "documented_import_filename_string_metadata_fallback"
            filename_value_type: Any = None
            try:
                filename_value_type = _call(node, "getValueType", "filename")
                filename_metadata_unavailable = filename_value_type in (None, "")
                if filename_value_type == "File":
                    # The 6.4 Import feature reports its file-path property as
                    # dynamic type "File", while the documented API setter
                    # and getter are String-shaped. Keep this exact pair on
                    # the audited set(String)/getString adapter; do not map
                    # other non-empty metadata values or other feature types.
                    filename_metadata_unavailable = True
                    filename_adapter_source = "documented_import_filename_file_type_string_adapter"
            except ExecutionContractError as exc:
                # A read timeout/unobserved RPC must stop this operation here:
                # it is not evidence that the property's metadata is absent.
                cause: BaseException | None = exc
                worker_reply: Mapping[str, Any] | None = None
                unknown_probe = False
                while cause is not None:
                    if (getattr(cause, "execution_state_unknown", False) is True
                            or type(cause).__name__ == "JavaWorkerTimeout"):
                        unknown_probe = True
                    reply = getattr(cause, "reply", None)
                    if isinstance(reply, Mapping):
                        worker_reply = reply
                        if reply.get("status") in {"UNKNOWN", "RUNNING", "RECONCILING"}:
                            unknown_probe = True
                    cause = cause.__cause__
                if unknown_probe:
                    raise ExecutionContractError(
                        "EXECUTION_STATE_UNKNOWN",
                        f"Import.filename getValueType request is unresolved; no property setter or build was dispatched: {exc}",
                    ) from exc
                terminal_metadata_failure = False
                if worker_reply and worker_reply.get("status") == "FAILED":
                    failure = worker_reply.get("failure")
                    failure = failure if isinstance(failure, Mapping) else {}
                    message = str(failure.get("message") or "").lower()
                    terminal_metadata_failure = (
                        failure.get("execution_state_unknown") is not True
                        and "filename" in message
                        and any(token in message for token in ("metadata unavailable", "metadata is unavailable",
                                                               "value type unavailable", "value type is unavailable"))
                    )
                if terminal_metadata_failure:
                    filename_metadata_unavailable = True
                elif worker_reply and worker_reply.get("status") == "FAILED":
                    raise ExecutionContractError(
                        exc.code,
                        f"Import.filename getValueType returned a terminal Worker failure; no fallback setter was used: {exc}",
                    ) from exc
                elif exc.code == "API_UNSUPPORTED":
                    # Missing accessor/method is a definite unsupported route,
                    # not a license to substitute a value type.
                    raise
                else:
                    # Without a successful null read or an observed terminal
                    # metadata-specific failure, fail closed and preserve the
                    # original request's unresolved state.
                    raise ExecutionContractError(
                        "EXECUTION_STATE_UNKNOWN",
                        f"Import.filename getValueType did not produce an observed terminal metadata result: {exc}",
                    ) from exc
            if not filename_metadata_unavailable:
                # A known (or unrecognised non-empty) engine type stays under
                # the generic authoritative metadata path. The fallback is
                # only for unavailable dynamic metadata.
                payload = definition_properties(node, definition, documented, label=label)
                return payload, "documented_property_table"
            exposed = _engine_properties(node)
            if "filename" not in exposed or _call(node, "getType") != "Import":
                raise ExecutionContractError(
                    "API_UNSUPPORTED", "COMSOL did not expose filename on the verified Import feature"
                )
            rest_definition = {name: value for name, value in definition.items() if name != "filename"}
            rest_payload = definition_properties(node, rest_definition, documented, label=label) if rest_definition else []
            filename_value = typed_value_from_json(
                definition["filename"],
                {"kind": "string", "shape_rank": 0, "java_signature": "java.lang.String"},
                label="Import.filename",
            )
            filename_value["java_signature"] = "java.lang.String"
            if filename_value_type == "File":
                filename_value["comsol_value_type_readback"] = "File"
            by_name = {item["name"]: item for item in rest_payload}
            by_name["filename"] = {"name": "filename", "value": filename_value}
            ordered_payload = [by_name[name] for name in definition]
            return ordered_payload, filename_adapter_source
        payload = definition_properties(node, definition, documented, label=label)
        return payload, "documented_property_table"
    # No documented table for this type: the node's own properties()
    # enumeration is the name authority (definition_properties rejects every
    # name it does not contain *before* the first setter runs).
    allowed = _engine_properties(node)
    payload = definition_properties(node, definition, allowed, label=label)
    return payload, "engine_property_enumeration"


def _preflight_import_filename(type_id: str, definition: Mapping[str, Any], *,
                               path_guard: Any | None = None,
                               label: str = "definition") -> None:
    """Check only the documented Import.filename pair before a G3 write.

    The type comes from the structural create argument or the resolved node's
    getType() readback.  No caller semantic flag participates in this check.
    """
    if type_id != "Import" or "filename" not in definition:
        return
    value = definition["filename"]
    typed = value if isinstance(value, Mapping) else (
        {"kind": "string", "shape": [], "data": value} if isinstance(value, str) else value
    )
    require_known_file_path(type_id, "filename", typed)
    if path_guard is not None:
        path_guard(
            typed,
            where=f"{label}.filename",
            stage="before the geometry feature is created or its property is set",
        )


def _apply_inputs(worker: Any, model_tag: str, feature_path: Mapping[str, Any], type_id: str,
                  inputs: Mapping[str, Any] | None) -> dict[str, Any]:
    """Bind documented object-selection properties of one geometry feature.

    ``feature(<ftag>).selection("input").set("blk1")`` is the documented call
    (Programming Reference "Editing a Geometry Feature", Array, Compose family,
    Move/Copy pages); javap ``GeomFeature.selection(String)`` ->
    ``GeomObjectSelection.set(String...)``/``objects()``.
    """
    if not inputs:
        return {"requested": {}, "applied": [], "failed": [], "not_executed": []}
    documented = GEOMETRY_FEATURE_INPUT_SELECTIONS.get(type_id)
    if documented is not None:
        reject_unknown_keys(inputs, documented, "inputs")
    node = resolve_path(worker, model_tag, feature_path, label="path")[1]
    applied: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    not_executed: list[dict[str, Any]] = []
    names = list(inputs)
    for index, name in enumerate(names):
        try:
            tags = require_string_array(inputs[name], f"inputs.{name}")
            selection = _call(node, "selection", name)
            _call(selection, "set", list(tags))
            named = call_probe(selection, "named")
            per_object = {tag: call_probe(selection, "entities", tag)["value"] for tag in tags}
            applied.append(
                {
                    "property": name,
                    "objects": tags,
                    "readback": {
                        "named": named["value"] if named["ok"] else None,
                        "per_object_entities": per_object,
                        "authoritative": bool(named["ok"] and named["value"]),
                        "objects_method": _unavailable("objects") if not named["ok"] else None,
                    },
                }
            )
        except Exception as exc:  # noqa: BLE001 - reported as data, never re-raised after a write
            failed.append({"property": name, "error": str(exc), "partial_change": bool(applied)})
            not_executed.extend({"property": remaining} for remaining in names[index + 1:])
            break
    return {"requested": dict(inputs), "applied": applied, "failed": failed, "not_executed": not_executed}


def _geometry_counters(sequence: Any) -> dict[str, Any]:
    counters: dict[str, Any] = {"n_entities": None, "n_finite_voids": None}
    errors: dict[str, Any] = {}
    for key in GEOMETRY_COUNTERS_ALLOWLISTED:
        probe = call_probe(sequence, GEOMETRY_ENTITY_COUNTERS[key])
        if probe["ok"]:
            value = probe["value"]
            counters[key] = [int(item) for item in value] if isinstance(value, (list, tuple)) else value
        else:
            errors[key] = probe["error"]
    counters["errors"] = errors
    counters["unavailable"] = {
        key: _unavailable(GEOMETRY_ENTITY_COUNTERS[key])
        for key in GEOMETRY_ENTITY_COUNTERS
        if key not in GEOMETRY_COUNTERS_ALLOWLISTED
    }
    return counters


def _geometry_bounding_box(sequence: Any) -> dict[str, Any]:
    probe = call_probe(sequence, "getBoundingBox")
    if probe["ok"] and isinstance(probe["value"], (list, tuple)):
        return {"value": [float(item) for item in probe["value"]], "error": None}
    return {"value": None, "error": probe["error"]}


def _geometry_state(sequence: Any) -> dict[str, Any]:
    return {
        "dimension": call_probe(sequence, "getSDim")["value"],
        "length_unit": call_probe(sequence, "lengthUnit")["value"],
        "object_names": call_probe(sequence, "objectNames"),
        "entity_counters": _geometry_counters(sequence),
        "bounding_box": _geometry_bounding_box(sequence),
        # ``isAxisymmetric`` is in the worker allow-list (C07 repair), so the
        # state reports the native flag instead of a stale unavailable claim.
        "axisymmetric_readback": call_probe(sequence, "isAxisymmetric"),
        "unavailable": {
            name: _unavailable(name) for name in ("angularUnit", "current", "problems")
        },
    }


def _feature_report(sequence: Any, tag: str, *, properties: Sequence[str] = ()) -> dict[str, Any]:
    node = _feature_node(sequence, tag)
    active = call_probe(node, "isActive")
    label = call_probe(node, "label")
    props = call_probe(node, "properties")
    row: dict[str, Any] = {
        "tag": tag,
        "type_id": _node_kind(node),
        "label": label["value"] if label["ok"] else None,
        "enabled": active["value"] if active["ok"] else None,
        "properties": list(props["value"]) if props["ok"] and isinstance(props["value"], (list, tuple)) else None,
        "state": {
            "is_built": _unavailable("isBuilt"),
            "status": _unavailable("status"),
            "problems": _unavailable("problems"),
        },
    }
    if properties:
        row["property_values"] = property_read_rows(node, list(properties), guard_optional=True, strict_unknown=True)
    return row


def _sequence_feature_rows(sequence: Any, *, properties: Mapping[str, Sequence[str]] | None = None) -> list[dict[str, Any]]:
    rows = []
    wanted = dict(properties or {})
    for tag in _feature_tags(sequence):
        rows.append(_feature_report(sequence, tag, properties=wanted.get(tag, ())))
    return rows


def _build(sequence: Any, until_tag: str | None) -> dict[str, Any]:
    """``geom.run()`` / ``geom.run(<ftag>)`` (Programming Reference: building)."""
    if until_tag is None:
        _call(sequence, "run")
        return {"scope": "all_features", "until_tag": None}
    _call(sequence, "run", until_tag)
    return {"scope": "feature_and_preceding", "until_tag": until_tag}


def _validate_engine_path(value: Any, *, label: str = "artifact_id") -> str:
    """Validate an engine-side file path without rewriting it.

    The path is passed to COMSOL *verbatim*: no normalisation, no
    ``expanduser``, no shell interpretation, and spaces or non-ASCII characters
    are preserved exactly as the caller sent them.  Only structurally unsafe
    values are rejected before the write.
    """
    path = require_string(value, label, max_length=4096)
    if "\x00" in path or any(ord(char) < 32 for char in path):
        raise ExecutionContractError("INVALID_REQUEST", f"{label} contains a control character")
    if not (os.path.isabs(path) or path.startswith(("/", "\\"))):
        raise ExecutionContractError(
            "INVALID_REQUEST",
            f"{label} must be an absolute path on the machine that runs the COMSOL engine; relative paths are "
            f"resolved against an unknown working directory and are refused instead of guessed",
        )
    return path


def _local_file_probe(path: str) -> dict[str, Any]:
    """Report a local existence probe for a path; never used to rewrite it."""
    exists = os.path.exists(path)
    is_file = os.path.isfile(path)
    size = None
    digest = None
    if is_file:
        try:
            size = os.path.getsize(path)
        except OSError:
            size = None
        digest = _local_sha256(path)
    return {
        "path": path,
        "exists": exists,
        "is_file": is_file,
        "size_bytes": size,
        "sha256": digest,
        "non_ascii": any(ord(char) > 127 for char in path),
        "contains_space": " " in path,
    }


def _local_sha256(path: str) -> str | None:
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()
    except OSError:
        return None


# ---------------------------------------------------------------------------
# geometry domain
# ---------------------------------------------------------------------------


def geometry_sequence_create(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    args = operation_arguments(arguments, ("component", "tag", "dimension", "axisymmetric"),
                               ("component", "tag", "dimension"))
    component = validate_tag(args["component"], "component")
    tag = validate_tag(args["tag"])
    dimension = require_int(args["dimension"], "dimension", minimum=1, maximum=3)
    axisymmetric = args.get("axisymmetric")
    if axisymmetric is not None:
        axisymmetric = require_bool(axisymmetric, "axisymmetric")
        if axisymmetric:
            raise _refuse_unavailable("axisymmetric", "creating an axisymmetric geometry sequence")
    comp = _require_component(worker, model_tag, component)
    container = call_probe(comp, "geom")
    if container["ok"] and container["value"] is not None:
        existing = tag_list(container["value"])
        if tag in existing:
            current = _node_kind(_call(comp, "geom", tag))
            raise tag_conflict(
                f"geometry {tag!r} already exists in component {component!r} (type {current!r})",
            )
    _call(_call(comp, "geom"), "create", tag, dimension)
    sequence = _call(comp, "geom", tag)
    after = tag_list(_call(comp, "geom"))
    if tag not in after:
        raise ExecutionContractError(
            "EXECUTION_STATE_UNKNOWN", f"geometry {tag!r} was created but the tag readback does not show it"
        )
    dimension_probe = call_probe(sequence, "getSDim")
    readback_dimension = dimension_probe["value"]
    dimension_unknown = probe_state_unknown(dimension_probe)
    if (dimension_unknown or not dimension_probe["ok"]
            or not isinstance(readback_dimension, int) or isinstance(readback_dimension, bool)
            or readback_dimension != dimension):
        error = dimension_probe.get("error") or {}
        if dimension_unknown:
            failure_code = "EXECUTION_STATE_UNKNOWN"
            failure_message = (
                f"geometry {tag!r} was created and its tag was read back, but getSDim() returned an "
                f"unknown execution state (code {error.get('code')!r})"
            )
        elif not dimension_probe["ok"]:
            failure_code = str(error.get("code") or "DIMENSION_READBACK_UNAVAILABLE")
            failure_message = f"geometry {tag!r} was created, but getSDim() readback was unavailable"
        elif not isinstance(readback_dimension, int) or isinstance(readback_dimension, bool):
            failure_code = "DIMENSION_READBACK_INVALID"
            failure_message = f"geometry {tag!r} getSDim() did not return an integer"
        else:
            failure_code = "DIMENSION_READBACK_MISMATCH"
            failure_message = (
                f"geometry {tag!r} readback space dimension {readback_dimension} "
                f"does not match the requested {dimension}"
            )
        failed = [{
            "stage": "dimension_readback",
            "code": failure_code,
            "message": failure_message + "; no later geometry probes were dispatched",
            "mutation_issued": False,
            "partial_change": True,
            "execution_state_unknown": dimension_unknown,
        }]
        not_executed = [
            {"stage": "post_create_readback", "probe": name, "dispatched": False,
             "reason": "dimension readback did not verify the created geometry sequence"}
            for name in ("lengthUnit", "isAxisymmetric", "feature.tags")
        ]
        result = {
            "component": component,
            "path": {"segments": [{"collection": "component", "tag": component},
                                   {"collection": "geom", "tag": tag}]},
            "tag": tag,
            "dimension": dimension,
            "dimension_readback": readback_dimension if dimension_probe["ok"] else None,
            "created": True,
            "readback": {"geometries": after},
            "applied": [{"stage": "geometry_sequence_create", "tag": tag}],
            "failed": failed,
            "not_executed": not_executed,
            "notes": ["the geometry sequence tag is present, but its entity dimension did not verify"],
        }
        result.update(_status(result["applied"], failed, not_executed, dimension_unknown))
        return result
    return {
        "component": component,
        "path": {"segments": [{"collection": "component", "tag": component}, {"collection": "geom", "tag": tag}]},
        "tag": tag,
        "dimension": dimension,
        "dimension_readback": readback_dimension,
        "length_unit": call_probe(sequence, "lengthUnit")["value"],
        "axisymmetric": None,
        "axisymmetric_requested": False,
        "axisymmetric_readback": call_probe(sequence, "isAxisymmetric"),
        "features": _feature_tags(sequence),
        "created": True,
        "readback": {"geometries": after},
        "unavailable": {"axisymmetric": _unavailable("axisymmetric")},
        "notes": [
            "geometry sequences are created with the documented create(<tag>,<sdim>) call; the axisymmetric "
            "flag is refused before the write because its documented setter is not in the worker allow-list, "
            "so this layer never claims an axisymmetric geometry it did not set",
        ],
    }


def geometry_inspect(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    args = operation_arguments(arguments, ("path", "feature_properties"), ("path",))
    path = args["path"]
    _, sequence, kind, info = _sequence_from_path(worker, model_tag, path, label="path")
    wanted: dict[str, Sequence[str]] = {}
    if args.get("feature_properties") is not None:
        mapping = require_mapping(args["feature_properties"], "feature_properties")
        for feature_tag, names in mapping.items():
            wanted[str(feature_tag)] = require_string_array(names, f"feature_properties.{feature_tag}")
    rows = _sequence_feature_rows(sequence, properties=wanted)
    return {
        "path": path,
        "kind": kind,
        **info,
        "feature_count": len(rows),
        "features": rows,
        "geometry_state": _geometry_state(sequence),
        "notes": [
            "feature tags, types, enabled state and the node's own property enumeration are read through the "
            "verified accessors; build status and build problems are reported as unavailable worker methods "
            "instead of being guessed",
        ],
    }


def _feature_create_common(worker: Any, model_tag: str, args: Mapping[str, Any], *,
                           label: str = "parent",
                           path_guard: Any | None = None) -> dict[str, Any]:
    parent = args[label]
    sequence_path, sequence, kind, info = _sequence_from_path(worker, model_tag, parent, label=label)
    tag = validate_tag(args["tag"])
    type_id = _validate_feature_type(args["type_id"])
    definition = property_definition(args.get("definition") or {}, "definition")
    _preflight_import_filename(type_id, definition, path_guard=path_guard)
    property_source = args.get("property_source", "documented")
    if property_source not in {"documented", "engine"}:
        raise ExecutionContractError("INVALID_REQUEST", "property_source must be 'documented' or 'engine'")
    documented = GEOMETRY_FEATURE_PROPERTIES.get(type_id)
    if definition and documented is None and property_source != "engine":
        raise ExecutionContractError(
            "API_UNSUPPORTED",
            f"the documented property table for geometry feature type {type_id!r} was not retrieved offline; "
            f"pass property_source='engine' to use the node's own properties() enumeration as the name authority, "
            f"or create the feature without a definition",
        )
    if definition and documented is not None:
        reject_unknown_keys(definition, documented, "definition")
    inputs = args.get("inputs")
    if inputs is not None:
        inputs = require_mapping(inputs, "inputs")
        documented_inputs = GEOMETRY_FEATURE_INPUT_SELECTIONS.get(type_id)
        if documented_inputs is not None:
            reject_unknown_keys(inputs, documented_inputs, "inputs")
    created = _feature_create_node(worker, model_tag, sequence_path, sequence, tag, type_id)
    result: dict[str, Any] = {
        "path": created["path"],
        "sequence_path": sequence_path,
        "sequence_kind": kind,
        "tag": created["tag"],
        "type_id": created["type_id"],
        "type_readback": created["type_readback"],
        "created": True,
        "feature_tags": created["readback"]["tags"],
        "property_source": property_source if documented is None else "documented_property_table",
        "applied": [],
        "failed": [],
        "not_executed": [],
        "properties": {},
        "inputs": {"requested": {}, "applied": [], "failed": [], "not_executed": []},
        "execution_state_unknown": False,
    }
    node = _feature_node(sequence, created["tag"])
    if definition:
        try:
            payload, source = _feature_properties(
                node, definition, type_id,
                allow_documented_import_filename_fallback=bool(args.get("_documented_import_filename_fallback")),
            )
        except ExecutionContractError as exc:
            result.update({
                "ok": False,
                "status": "EXECUTION_STATE_UNKNOWN" if exc.code == "EXECUTION_STATE_UNKNOWN" else "FAILED",
                "partial_change": True,
                "execution_state_unknown": exc.code == "EXECUTION_STATE_UNKNOWN",
                "failed": [{
                    "stage": "property_payload", "code": exc.code, "message": str(exc),
                    "feature_created": True, "partial_change": True,
                }],
                "not_executed": [{"stage": "property_write", "names": sorted(definition)}],
            })
            result["applied_count"] = 0
            result["failed_count"] = 1
            result["not_executed_count"] = 1
            return result
        result["property_source"] = source
        write = _property_write(
            created["path"], worker, model_tag, payload,
            documented_import_filename_fallback=(source in {
                "documented_import_filename_string_metadata_fallback",
                "documented_import_filename_file_type_string_adapter",
            }),
        )
        result["applied"] = write["applied"]
        result["failed"] = write["failed"]
        result["not_executed"] = write["not_executed"]
        result["properties"] = write["readback_values"]
        result["execution_state_unknown"] = write["execution_state_unknown"]
        result["engine_error"] = write["engine_error"]
    if inputs:
        result["inputs"] = _apply_inputs(worker, model_tag, created["path"], type_id, inputs)
    result.update(_status(result["applied"], result["failed"], result["not_executed"],
                          result["execution_state_unknown"]))
    return result


def geometry_feature_create(worker: Any, model_tag: str, arguments: Mapping[str, Any], *,
                            path_guard: Any | None = None) -> dict[str, Any]:
    args = operation_arguments(
        arguments, ("parent", "tag", "type_id", "properties", "definition", "inputs", "property_source"),
        ("parent", "tag", "type_id"),
    )
    merged = dict(args)
    if merged.get("definition") is None and merged.get("properties") is not None:
        merged["definition"] = merged["properties"]
    return _feature_create_common(worker, model_tag, merged, label="parent", path_guard=path_guard)


def geometry_feature_update(worker: Any, model_tag: str, arguments: Mapping[str, Any], *,
                            path_guard: Any | None = None) -> dict[str, Any]:
    args = operation_arguments(
        arguments, ("path", "definition", "properties", "inputs", "property_source"), ("path",)
    )
    definition = args.get("definition") if args.get("definition") is not None else args.get("properties")
    inputs = args.get("inputs")
    if definition is None and inputs is None:
        raise ExecutionContractError("INVALID_REQUEST", "feature_update requires definition and/or inputs")
    property_source = args.get("property_source", "documented")
    if property_source not in {"documented", "engine"}:
        raise ExecutionContractError("INVALID_REQUEST", "property_source must be 'documented' or 'engine'")
    path, node = resolve_path(worker, model_tag, args["path"], label="path")
    parsed = NodePath.from_wire(path)
    last = parsed.segments[-1]
    if last.collection != "feature" or last.tag is None:
        raise ExecutionContractError("INVALID_NODE_PATH", "path must end in a feature:<tag> segment")
    type_id = _node_kind(node)
    if type_id is None:
        raise ExecutionContractError(
            "API_UNSUPPORTED",
            "the geometry feature type could not be read (getType is unavailable or failed), so the documented "
            "property table cannot be selected; refusing the write",
        )
    sequence_path = NodePath(tuple(parsed.segments[:-1])).as_dict()
    sequence = resolve_path(worker, model_tag, sequence_path, label="path")[1]
    result: dict[str, Any] = {
        "path": path,
        "tag": str(last.tag),
        "type_id": type_id,
        "properties": {},
        "applied": [],
        "failed": [],
        "not_executed": [],
        "inputs": {"requested": {}, "applied": [], "failed": [], "not_executed": []},
        "execution_state_unknown": False,
    }
    if definition is not None:
        definition = property_definition(definition, "definition")
        _preflight_import_filename(type_id, definition, path_guard=path_guard)
        documented = GEOMETRY_FEATURE_PROPERTIES.get(type_id)
        if documented is None and property_source != "engine":
            raise ExecutionContractError(
                "API_UNSUPPORTED",
                f"the documented property table for geometry feature type {type_id!r} was not retrieved offline; "
                f"pass property_source='engine' to use the node's own properties() enumeration as the name authority",
            )
        if documented is not None:
            reject_unknown_keys(definition, documented, "definition")
        payload, source = _feature_properties(node, definition, type_id)
        write = _property_write(path, worker, model_tag, payload)
        result["property_source"] = source
        result["applied"] = write["applied"]
        result["failed"] = write["failed"]
        result["not_executed"] = write["not_executed"]
        result["properties"] = write["readback_values"]
        result["execution_state_unknown"] = write["execution_state_unknown"]
        result["engine_error"] = write["engine_error"]
    if inputs is not None:
        inputs = require_mapping(inputs, "inputs")
        documented_inputs = GEOMETRY_FEATURE_INPUT_SELECTIONS.get(type_id)
        if documented_inputs is not None:
            reject_unknown_keys(inputs, documented_inputs, "inputs")
        result["inputs"] = _apply_inputs(worker, model_tag, path, type_id, inputs)
    result["feature_tags"] = _feature_tags(sequence)
    result.update(_status(result["applied"], result["failed"], result["not_executed"],
                          result["execution_state_unknown"]))
    return result


def geometry_feature_remove(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    args = operation_arguments(arguments, ("path",), ("path",))
    path, node = resolve_path(worker, model_tag, args["path"], label="path")
    parsed = NodePath.from_wire(path)
    last = parsed.segments[-1]
    if last.collection != "feature" or last.tag is None:
        raise ExecutionContractError("INVALID_NODE_PATH", "path must end in a feature:<tag> segment")
    tag = str(last.tag)
    sequence_path = NodePath(tuple(parsed.segments[:-1])).as_dict()
    sequence = resolve_path(worker, model_tag, sequence_path, label="path")[1]
    before = _feature_tags(sequence)
    if tag not in before:
        raise node_not_found(f"geometry feature {tag!r} does not exist")
    type_readback = _node_kind(node)
    _call(_feature_collection(sequence), "remove", tag)
    after = _feature_tags(sequence)
    if tag in after:
        raise ExecutionContractError(
            "EXECUTION_STATE_UNKNOWN",
            f"geometry feature {tag!r} was removed but the post-remove tag readback still shows it",
        )
    return {
        "path": path,
        "sequence_path": sequence_path,
        "tag": tag,
        "type_id": type_readback,
        "removed": True,
        "feature_tags": after,
        "readback": {"tags": after},
        "dependency_risk": {
            "level": "UNSCANNED",
            "note": (
                "removing a geometry feature does not scan downstream features (input selections, named "
                "selections, physics selections) for references to the objects it produced"
            ),
        },
    }


def geometry_workplane_create(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    args = operation_arguments(
        arguments, ("geometry", "tag", "definition", "properties", "inputs", "property_source"),
        ("geometry", "tag"),
    )
    merged = dict(args)
    if merged.get("definition") is None and merged.get("properties") is not None:
        merged["definition"] = merged["properties"]
    merged.setdefault("type_id", "WorkPlane")
    return _feature_create_common(worker, model_tag, merged, label="geometry")


def geometry_workplane_edit(worker: Any, model_tag: str, arguments: Mapping[str, Any], *,
                            path_guard: Any | None = None) -> dict[str, Any]:
    """Apply a typed action plan to the nested 2D geometry of a work plane."""
    args = operation_arguments(arguments, ("workplane", "actions"), ("workplane", "actions"))
    workplane_path, sequence, kind, info = _sequence_from_path(worker, model_tag, args["workplane"], label="workplane")
    if kind != "workplane_sequence":
        raise ExecutionContractError(
            "INVALID_NODE_PATH", "workplane_edit requires a WorkPlane feature path (its nested 2D geometry)"
        )
    raw_actions = args["actions"]
    if not isinstance(raw_actions, Sequence) or isinstance(raw_actions, (str, bytes, Mapping)):
        raise ExecutionContractError("INVALID_REQUEST", "actions must be an array of action objects")
    if not raw_actions:
        raise ExecutionContractError("INVALID_REQUEST", "actions must not be empty")
    before = _feature_tags(sequence)
    planned_types: dict[str, str] = {}
    planned: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_actions):
        action = require_mapping(raw, f"actions[{index}]")
        name = require_string(action.get("action"), f"actions[{index}].action", max_length=32)
        if name not in {"create", "update", "remove", "set_active", "build"}:
            raise ExecutionContractError(
                "INVALID_REQUEST",
                f"actions[{index}].action must be one of create/update/remove/set_active/build",
            )
        # Per-action request shape is validated here, before the first engine
        # change, so a malformed plan can never leave a half-applied sequence.
        if name == "create":
            reject_unknown_keys(
                action,
                ("action", "tag", "type_id", "definition", "properties", "inputs", "property_source"),
                f"actions[{index}]",
            )
            tag = validate_tag(action.get("tag"), f"actions[{index}].tag")
            type_id = _validate_feature_type(action.get("type_id"))
            if action.get("definition", action.get("properties")) is not None:
                definition = property_definition(action.get("definition", action.get("properties")),
                                                 f"actions[{index}].definition")
                _preflight_import_filename(
                    type_id, definition, path_guard=path_guard,
                    label=f"actions[{index}].definition",
                )
            planned_types[tag] = type_id
            if action.get("inputs") is not None:
                require_mapping(action["inputs"], f"actions[{index}].inputs")
        elif name == "update":
            reject_unknown_keys(
                action, ("action", "tag", "definition", "properties", "inputs", "property_source"),
                f"actions[{index}]",
            )
            tag = validate_tag(action.get("tag"), f"actions[{index}].tag")
            if action.get("definition", action.get("properties")) is None and action.get("inputs") is None:
                raise ExecutionContractError(
                    "INVALID_REQUEST",
                    f"actions[{index}] must carry definition/properties or inputs",
                )
            if action.get("definition", action.get("properties")) is not None:
                definition = property_definition(action.get("definition", action.get("properties")),
                                                 f"actions[{index}].definition")
                if "filename" in definition:
                    type_id = planned_types.get(tag)
                    if type_id is None and tag in before:
                        type_id = _actual_node_type_id_for_file_property(_feature_node(sequence, tag))
                    if type_id is None:
                        raise node_not_found(
                            f"geometry feature {tag!r} does not exist in this work-plane sequence"
                        )
                    _preflight_import_filename(
                        type_id, definition, path_guard=path_guard,
                        label=f"actions[{index}].definition",
                    )
        elif name == "remove":
            reject_unknown_keys(action, ("action", "tag"), f"actions[{index}]")
            validate_tag(action.get("tag"), f"actions[{index}].tag")
        elif name == "set_active":
            reject_unknown_keys(action, ("action", "tag", "enabled"), f"actions[{index}]")
            validate_tag(action.get("tag"), f"actions[{index}].tag")
            require_bool(action.get("enabled"), f"actions[{index}].enabled")
        else:  # build
            reject_unknown_keys(action, ("action", "until_tag"), f"actions[{index}]")
            if action.get("until_tag") is not None:
                validate_tag(action["until_tag"], f"actions[{index}].until_tag")
        planned.append(action)
    applied: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    not_executed: list[dict[str, Any]] = []
    execution_state_unknown = False
    parent_path = info.get("parent_path")
    parent_sequence = None
    if parent_path is not None:
        parent_sequence = resolve_path(worker, model_tag, parent_path, label="workplane")[1]
    # A feature inside a work plane is addressed through the nested sequence
    # (Programming Reference WorkPlane page: feature(<wp>).geom().feature(<ftag>)),
    # so the child's parent path is the work plane feature path without the
    # trailing geom accessor of the canonical sequence path.
    wp_segments = tuple(NodePath.from_wire(workplane_path).segments)
    if wp_segments and wp_segments[-1].accessor == "geom":
        wp_segments = wp_segments[:-1]
    workplane_feature_path = NodePath(wp_segments).as_dict()
    for index, action in enumerate(planned):
        name = action["action"]
        try:
            if name == "create":
                record = _feature_create_common(
                    worker, model_tag,
                    {
                        "parent": workplane_feature_path,
                        "tag": action.get("tag"),
                        "type_id": action.get("type_id"),
                        "definition": action.get("definition", action.get("properties")),
                        "inputs": action.get("inputs"),
                        "property_source": action.get("property_source", "documented"),
                    },
                    label="parent",
                    path_guard=path_guard,
                )
            elif name == "update":
                sub = {"path": None, "definition": action.get("definition", action.get("properties")),
                       "inputs": action.get("inputs"), "property_source": action.get("property_source", "documented")}
                tag = validate_tag(action.get("tag"), "actions[%d].tag" % index)
                inner = NodePath.from_wire(workplane_path)
                sub["path"] = NodePath(tuple(inner.segments) + (NodePath.from_wire(
                    {"segments": [{"collection": "feature", "tag": tag}]}).segments[0],)).as_dict()
                record = geometry_feature_update(worker, model_tag, sub, path_guard=path_guard)
            elif name == "remove":
                tag = validate_tag(action.get("tag"), "actions[%d].tag" % index)
                inner = NodePath.from_wire(workplane_path)
                record = geometry_feature_remove(
                    worker, model_tag,
                    {"path": NodePath(tuple(inner.segments) + (NodePath.from_wire(
                        {"segments": [{"collection": "feature", "tag": tag}]}).segments[0],)).as_dict()},
                )
            elif name == "set_active":
                reject_unknown_keys(action, ("action", "tag", "enabled"), f"actions[{index}]")
                tag = validate_tag(action.get("tag"), "actions[%d].tag" % index)
                enabled = require_bool(action.get("enabled"), f"actions[{index}].enabled")
                node = _require_feature(sequence, tag)
                _call(node, "active", enabled)
                readback = call_probe(node, "isActive")
                if not readback["ok"] or bool(readback["value"]) != enabled:
                    execution_state_unknown = True
                    failed.append({"action": name, "tag": tag, "error": "isActive() readback did not confirm the request",
                                   "readback": readback["value"] if readback["ok"] else None,
                                   "partial_change": True, "execution_state_unknown": True})
                    not_executed.extend(planned[index + 1:])
                    break
                record = {"action": name, "tag": tag, "enabled": enabled, "readback": readback["value"]}
            else:  # build
                reject_unknown_keys(action, ("action", "until_tag"), f"actions[{index}]")
                until_tag = action.get("until_tag")
                if until_tag is not None:
                    until_tag = validate_tag(until_tag, f"actions[{index}].until_tag")
                    _require_feature(sequence, until_tag, label="until_tag")
                if parent_sequence is None:
                    raise ExecutionContractError(
                        "API_UNSUPPORTED",
                        "a work plane's nested geometry is built by building the owning geometry sequence "
                        "(run(<workplane_tag>)), so a workplane path without a resolvable parent sequence "
                        "cannot be built from here",
                    )
                try:
                    if until_tag is None:
                        _call(parent_sequence, "run", str(info["workplane"]))
                        record = {"action": name, "scope": "workplane_feature_and_preceding",
                                  "workplane": info["workplane"], "until_tag": None}
                    else:
                        _call(sequence, "run", until_tag)
                        record = {"action": name, "scope": "nested_sequence_until_feature",
                                  "until_tag": until_tag}
                except ExecutionContractError as exc:
                    execution_state_unknown = True
                    failed.append({"action": name, "error": str(exc), "code": exc.code, "partial_change": True,
                                   "execution_state_unknown": True})
                    not_executed.extend(planned[index + 1:])
                    break
            if isinstance(record, Mapping) and record.get("execution_state_unknown") is True:
                raise ExecutionContractError(
                    "EXECUTION_STATE_UNKNOWN",
                    "workplane action returned an unresolved Worker state",
                    stage="post_dispatch",
                    details={"action": name, "action_index": index, "partial_result": dict(record),
                             "applied": applied, "not_executed": planned[index + 1:]},
                )
            applied.append(record)
        except ExecutionContractError as exc:
            if _worker_failure_unknown(exc):
                # No further tags/readback or action may be sent to this Worker.
                raise
            failed.append({"action": name, "error": str(exc), "code": exc.code, "partial_change": bool(applied)})
            not_executed.extend(planned[index + 1:])
            break
    after = _feature_tags(sequence)
    preserved = [tag for tag in before if tag in after]
    result: dict[str, Any] = {
        "workplane": info["workplane"],
        "workplane_path": workplane_path,
        "parent_path": parent_path,
        "features_before": before,
        "features_after": after,
        "preserved_features": preserved,
        "added_features": [tag for tag in after if tag not in before],
        "removed_features": [tag for tag in before if tag not in after],
        "applied": applied,
        "failed": failed,
        "not_executed": not_executed,
        "geometry_state": _geometry_state(sequence),
    }
    result.update(_status(applied, failed, not_executed, execution_state_unknown))
    return result


def geometry_array_create(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    args = operation_arguments(
        arguments, ("geometry", "tag", "definition", "properties", "inputs", "property_source"),
        ("geometry", "tag", "definition"),
    )
    definition = require_mapping(args["definition"], "definition")
    reject_unknown_keys(definition, GEOMETRY_FEATURE_PROPERTIES["Array"], "definition")
    if definition.get("type") is not None:
        array_type = require_string(definition["type"], "definition.type", max_length=32)
        if array_type not in {"linear", "rectangular", "three-dimensional"}:
            raise ExecutionContractError(
                "API_UNSUPPORTED",
                f"{array_type!r} is not a documented Array type; the Array page lists linear, rectangular and "
                f"three-dimensional",
            )
    merged = dict(args)
    merged["type_id"] = "Array"
    merged["definition"] = definition
    result = _feature_create_common(worker, model_tag, merged, label="geometry")
    result["array_type"] = definition.get("type")
    result["notes"] = [
        "the documented Array creation is create(<tag>,\"Array\") + the fullsize/displ/size properties; the "
        "input objects are bound through the feature's own input selection and the resulting object count and "
        "extents are read back from the built geometry (getNEntities/getBoundingBox)",
        "the linear/rectangular/three-dimensional type vocabulary is quoted from the Array command page",
    ]
    return result


def geometry_build(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    args = operation_arguments(arguments, ("geometry", "until_tag"), ("geometry",))
    path = args["geometry"]
    sequence_path, sequence, kind, info = _sequence_from_path(worker, model_tag, path, label="geometry")
    until_tag = args.get("until_tag")
    parent_sequence = None
    if kind == "workplane_sequence":
        parent_sequence = resolve_path(worker, model_tag, info["parent_path"], label="geometry")[1]
    if until_tag is not None:
        until_tag = validate_tag(until_tag, "until_tag")
        _require_feature(sequence, until_tag, label="until_tag")
    try:
        if kind == "workplane_sequence":
            if until_tag is None:
                _call(parent_sequence, "run", str(info["workplane"]))
                scope = {"scope": "workplane_feature_and_preceding", "until_tag": None}
            else:
                _call(sequence, "run", until_tag)
                scope = {"scope": "nested_sequence_until_feature", "until_tag": until_tag}
        else:
            scope = _build(sequence, until_tag)
    except ExecutionContractError as exc:
        return {
            "geometry": path,
            "kind": kind,
            **info,
            "built": False,
            "ok": False,
            "status": "EXECUTION_STATE_UNKNOWN",
            "partial_change": True,
            "execution_state_unknown": True,
            "failed": [{"stage": "run", "code": exc.code, "message": str(exc)}],
            "not_executed": [{"stage": "post_build_readback"}],
            "geometry_state": _geometry_state(sequence),
            "notes": [
                "the build call raised: a COMSOL geometry build stops at the failing feature and leaves the "
                "features before it built, so the model state is unknown and the readback above is the best "
                "available evidence",
            ],
        }
    return {
        "geometry": path,
        "kind": kind,
        **info,
        "built": True,
        **scope,
        "ok": True,
        "status": "APPLIED",
        "partial_change": True,
        "execution_state_unknown": False,
        "geometry_state": _geometry_state(sequence),
        "features": _sequence_feature_rows(sequence),
    }


def geometry_finalize(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    args = operation_arguments(arguments, ("geometry", "mode", "options"), ("geometry", "mode"))
    mode = require_string(args["mode"], "mode", max_length=32)
    type_id = {"union": "FormUnion", "assembly": "FormAssembly"}.get(mode)
    if type_id is None:
        raise ExecutionContractError(
            "INVALID_REQUEST", "mode must be 'union' or 'assembly' (the Finalize feature's documented action values)"
        )
    options = require_mapping(args.get("options") or {}, "options")
    reject_unknown_keys(options, GEOMETRY_FEATURE_PROPERTIES["FormUnion"], "options")
    sequence_path, sequence, kind, info = _sequence_from_path(worker, model_tag, args["geometry"], label="geometry")
    if kind != "geometry_sequence":
        raise ExecutionContractError(
            "API_UNSUPPORTED",
            "the Finalize feature exists in geometry, 2D and 3D sequences; a work plane sequence only gets one "
            "when it is created explicitly and its property path is not part of the W14 scope",
        )
    tags = _feature_tags(sequence)
    definition = dict(options)
    definition["action"] = mode
    if "fin" in tags:
        current = _feature_type(sequence, "fin")
        if current is not None and current != type_id:
            raise ExecutionContractError(
                "TYPE_CONFLICT",
                f"the Finalize feature already exists with type {current!r}; mode {mode!r} requests {type_id!r} "
                f"(remove the existing Finalize feature first - there can only be one per sequence)",
            )
        feature = None
        node = _feature_node(sequence, "fin")
        try:
            payload, source = _feature_properties(node, definition, type_id)
        except ExecutionContractError as exc:
            return {
                "geometry": args["geometry"],
                "mode": mode,
                "type_id": type_id,
                "tag": "fin",
                "created": False,
                "ok": False,
                "status": "FAILED",
                "partial_change": False,
                "execution_state_unknown": False,
                "failed": [{"stage": "property_payload", "code": exc.code, "message": str(exc)}],
                "not_executed": [{"stage": "property_write", "names": sorted(definition)}],
            }
        write = _property_write(
            NodePath(tuple(NodePath.from_wire(sequence_path).segments) + (NodePath.from_wire(
                {"segments": [{"collection": "feature", "tag": "fin"}]}).segments[0],)).as_dict(),
            worker, model_tag, payload,
        )
        result: dict[str, Any] = {
            "geometry": args["geometry"],
            "mode": mode,
            "type_id": type_id,
            "type_readback": current,
            "tag": "fin",
            "created": False,
            "property_source": source,
            "applied": write["applied"],
            "failed": write["failed"],
            "not_executed": write["not_executed"],
            "properties": write["readback_values"],
            "execution_state_unknown": write["execution_state_unknown"],
            "feature_tags": _feature_tags(sequence),
        }
        result.update(_status(result["applied"], result["failed"], result["not_executed"],
                              result["execution_state_unknown"]))
        return result
    created = _feature_create_node(worker, model_tag, sequence_path, sequence, "fin", type_id)
    node = _feature_node(sequence, "fin")
    result = {
        "geometry": args["geometry"],
        "mode": mode,
        "type_id": type_id,
        "type_readback": created["type_readback"],
        "tag": "fin",
        "created": True,
        "applied": [],
        "failed": [],
        "not_executed": [],
        "properties": {},
        "execution_state_unknown": False,
        "feature_tags": created["readback"]["tags"],
    }
    try:
        payload, source = _feature_properties(node, definition, type_id)
    except ExecutionContractError as exc:
        result.update({
            "ok": False, "status": "FAILED", "partial_change": True,
            "failed": [{"stage": "property_payload", "code": exc.code, "message": str(exc),
                        "feature_created": True, "partial_change": True}],
            "not_executed": [{"stage": "property_write", "names": sorted(definition)}],
        })
        result["applied_count"] = 0
        result["failed_count"] = 1
        result["not_executed_count"] = 1
        return result
    result["property_source"] = source
    write = _property_write(created["path"], worker, model_tag, payload)
    result["applied"] = write["applied"]
    result["failed"] = write["failed"]
    result["not_executed"] = write["not_executed"]
    result["properties"] = write["readback_values"]
    result["execution_state_unknown"] = write["execution_state_unknown"]
    result["engine_error"] = write["engine_error"]
    result.update(_status(result["applied"], result["failed"], result["not_executed"],
                          result["execution_state_unknown"]))
    return result


def geometry_import(worker: Any, model_tag: str, arguments: Mapping[str, Any], *,
                    path_guard: Any | None = None) -> dict[str, Any]:
    args = operation_arguments(
        arguments, ("geometry", "tag", "artifact_id", "options"), ("geometry", "tag", "artifact_id"),
    )
    options = require_mapping(args.get("options") or {}, "options")
    reject_unknown_keys(
        options, ("path_check", "build", "includevirtual", "layers", "local_path"), "options",
    )
    path_check = options.get("path_check", "engine")
    if path_check not in {"engine", "local"}:
        raise ExecutionContractError("INVALID_REQUEST", "options.path_check must be 'engine' or 'local'")
    artifact_id = _validate_engine_path(args["artifact_id"])
    local_probe = None
    if path_check == "local":
        local_probe = _local_file_probe(artifact_id)
        if not local_probe["is_file"]:
            raise ExecutionContractError(
                "ARTIFACT_NOT_FOUND",
                f"options.path_check='local' requires {artifact_id!r} to be an existing regular file on this "
                f"machine; nothing was sent to the engine",
            )
    elif options.get("local_path") is not None:
        local_probe = _local_file_probe(require_string(options["local_path"], "options.local_path", max_length=4096))
    sequence_path, sequence, kind, info = _sequence_from_path(worker, model_tag, args["geometry"], label="geometry")
    definition: dict[str, Any] = {"filename": artifact_id}
    if options.get("includevirtual") is not None:
        definition["includevirtual"] = require_bool(options["includevirtual"], "options.includevirtual")
    if options.get("layers") is not None:
        definition["layers"] = require_string_array(options["layers"], "options.layers")
    merged = {
        "parent": args["geometry"],
        "tag": args["tag"],
        "type_id": "Import",
        "definition": definition,
        "property_source": "documented",
        "_documented_import_filename_fallback": True,
    }
    result = _feature_create_common(worker, model_tag, merged, label="parent", path_guard=path_guard)
    result.update({
        "artifact_id": artifact_id,
        "artifact_path_verbatim": True,
        "path_check": path_check,
        "local_probe": local_probe,
        "import_type_readback": None,
        "import_type_probe": {
            "status": "NOT_READ_UNTIL_SUCCESSFUL_BUILD",
            "method": "getString",
            "property": "type",
        },
        "license": {
            "status": "UNVERIFIED",
            "note": (
                "the geometry import property table differs per detected format; the COMSOL 6.4 geometry docs "
                "state that imported CAD objects are represented with the COMSOL geometry kernel or the CAD "
                "Import Module's kernel (Parasolid), and 'Perfectly matched layers, infinite elements, and "
                "absorbing layers are all available with a set of add-on products only.' This layer therefore "
                "reports the format the engine detected and never asserts that a CAD import succeeded or that a "
                "product licence is present"
            ),
        },
    })
    if options.get("build"):
        if result.get("ok") is True:
            build_args = {"geometry": args["geometry"]}
            build_result = geometry_build(worker, model_tag, build_args)
            result["build"] = build_result
            if build_result.get("ok") is not True:
                result["ok"] = False
                result["status"] = build_result.get("status") or "FAILED"
                result["execution_state_unknown"] = bool(
                    result.get("execution_state_unknown") or build_result.get("execution_state_unknown")
                )
                result["partial_change"] = bool(result.get("partial_change") or build_result.get("partial_change"))
                result.setdefault("failed", []).append({
                    "stage": "geometry_build",
                    "code": next((row.get("code") for row in build_result.get("failed", [])
                                  if isinstance(row, Mapping) and row.get("code")), "ENGINE_CALL_FAILED"),
                    "message": next((row.get("message") or row.get("error") for row in build_result.get("failed", [])
                                     if isinstance(row, Mapping) and (row.get("message") or row.get("error"))),
                                    "geometry build failed"),
                    "partial_change": result["partial_change"],
                    "execution_state_unknown": result["execution_state_unknown"],
                })
                result["failed_count"] = len(result["failed"])
                result["not_executed_count"] = len(result.get("not_executed", []))
            else:
                # Import.type is set by COMSOL while it detects/reads the
                # file. It is deliberately not part of the write definition:
                # only read it after the geometry sequence has built.
                import_node = _feature_node(sequence, args["tag"])
                try:
                    present = optional_property_available(import_node, "type")
                except Exception as exc:
                    if _worker_failure_unknown(exc):
                        raise
                    type_probe = {"ok": False, "value": None, "error": describe_engine_failure(exc, "hasProperty")}
                else:
                    type_probe = (call_probe(import_node, "getString", "type") if present else
                                  {"ok": False, "value": None, "error": {
                                      "code": "PROPERTY_NOT_FOUND", "message": "Import.type is not present"}})
                result["import_type_probe"] = {
                    "status": "READ" if type_probe["ok"] else "READ_FAILED",
                    "method": "getString",
                    "property": "type",
                    "ok": type_probe["ok"],
                    "value": type_probe["value"],
                    "error": type_probe["error"],
                }
                result["import_type_readback"] = type_probe["value"] if type_probe["ok"] else None
                if not type_probe["ok"]:
                    probe_error = type_probe["error"] or {}
                    result["ok"] = False
                    result["status"] = (
                        "EXECUTION_STATE_UNKNOWN"
                        if probe_state_unknown(type_probe) or probe_error.get("code") == "EXECUTION_STATE_UNKNOWN"
                        else "PARTIAL_FAILURE"
                    )
                    result["execution_state_unknown"] = (
                        result.get("execution_state_unknown", False)
                        or probe_state_unknown(type_probe) or probe_error.get("code") == "EXECUTION_STATE_UNKNOWN"
                    )
                    result["partial_change"] = True
                    result.setdefault("failed", []).append({
                        "stage": "import_type_readback",
                        "code": probe_error.get("code", "ENGINE_CALL_FAILED"),
                        "message": probe_error.get("message", "COMSOL Import.type readback failed"),
                        "property": "type",
                        "getter": "getString",
                        "partial_change": True,
                        "execution_state_unknown": result["execution_state_unknown"],
                    })
                    result["failed_count"] = len(result["failed"])
                    result["not_executed_count"] = len(result.get("not_executed", []))
        else:
            result["build"] = {
                "built": False, "ok": False, "status": "NOT_EXECUTED",
                "partial_change": bool(result.get("partial_change")),
                "execution_state_unknown": bool(result.get("execution_state_unknown")),
                "failed": [], "not_executed": [{"stage": "geometry_build",
                                                    "reason": "Import property assignment failed"}],
            }
            result.setdefault("not_executed", []).append({"stage": "geometry_build",
                                                           "reason": "Import property assignment failed"})
            result["not_executed_count"] = len(result["not_executed"])
    result["notes"] = [
        "the engine-side path is passed through verbatim: spaces and non-ASCII characters are preserved, and "
        "no shell expansion or path normalisation happens here",
        "the engine resolves the format from the file itself and sets the feature's 'type' property; when "
        "build=true, Import.type is read with getString('type') after a successful geometry build, not inferred "
        "from the file extension",
    ]
    return result


def geometry_measure(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    args = operation_arguments(arguments, ("geometry", "query"), ("geometry", "query"))
    query = require_mapping(args["query"], "query")
    reject_unknown_keys(query, ("mode", "objects", "entity_dimension", "entities", "metrics", "all"), "query")
    mode = query.get("mode", "objects")
    if mode not in {"objects", "entities"}:
        raise ExecutionContractError("INVALID_REQUEST", "query.mode must be 'objects' or 'entities'")
    metrics = require_string_array(query.get("metrics", ["volume", "area", "bounding_box", "n_entities"]), "query.metrics")
    for name in metrics:
        if name not in MEASURE_METRICS:
            raise ExecutionContractError(
                "API_UNSUPPORTED",
                f"measurement metric {name!r} has no verified COMSOL 6.4 getter in this layer; verified metrics: "
                f"{sorted(MEASURE_METRICS)}",
            )
    geometry_path = args["geometry"]
    _, sequence, kind, info = _sequence_from_path(worker, model_tag, geometry_path, label="geometry")
    if mode == "entities":
        component = _component_tag_from_path(geometry_path, label="geometry")
        if query.get("entity_dimension") is None:
            raise ExecutionContractError("INVALID_REQUEST", "query.entity_dimension is required in 'entities' mode")
        dimension = require_int(query["entity_dimension"], "query.entity_dimension", minimum=0, maximum=3)
        entities = query.get("entities")
        explicit = None
        if entities is not None:
            from ._g3_common import require_entity_id_array

            explicit = require_entity_id_array(entities, "query.entities")
        elif query.get("all") is None:
            raise ExecutionContractError(
                "INVALID_REQUEST", "query requires either entities or all=true in 'entities' mode"
            )
        comp = _require_component(worker, model_tag, component)
        measure, selection = measure_selection(comp, dimension, explicit)
        if explicit is None:
            _call(selection, "all")
        selected = _call(selection, "entities")
        rows = _measure_rows(measure, metrics)
        measurement_status = _measurement_status_fields(rows)
        if measurement_status["execution_state_unknown"]:
            measurement_status["not_executed"].append({"stage": "geometry_state", "probe": "lengthUnit"})
        unit_probe = (
            {"status": "NOT_EXECUTED", "reason": "measurement outcome is unresolved"}
            if measurement_status["execution_state_unknown"]
            else call_probe(sequence, "lengthUnit")
        )
        return {
            "geometry": geometry_path,
            "kind": kind,
            **info,
            **measurement_status,
            "mode": mode,
            "component": component,
            "source": "component.measure().selection()",
            "entity_dimension": dimension,
            "entities": list(selected),
            "entity_count": len(list(selected)),
            "entity_list_hash": hashlib.sha256(
                repr(sorted(int(item) for item in selected)).encode("utf-8")
            ).hexdigest(),
            "metrics": rows,
            "length_unit": unit_probe.get("value"),
            "length_unit_probe": unit_probe,
            "notes": [
                "values are returned in the geometry's own unit system; the length unit is reported next to "
                "them and no unit conversion is performed",
                "the measurement tool's selection is transient state on the component, so this operation is "
                "classified as EVALUATE and runs isolated",
            ],
        }
    objects = query.get("objects")
    if objects is not None:
        objects = require_string_array(objects, "query.objects")
    elif query.get("all") is None:
        raise ExecutionContractError(
            "INVALID_REQUEST", "query requires objects or all=true in 'objects' mode"
        )
    measure = _call(sequence, "measure")
    selection = _call(measure, "selection")
    if objects is None:
        _call(selection, "all")
        selected_objects = None
    else:
        _call(selection, "set", list(objects))
        selected_objects = objects
    rows = _measure_rows(measure, metrics)
    measurement_status = _measurement_status_fields(rows)
    if measurement_status["execution_state_unknown"]:
        if selected_objects:
            measurement_status["not_executed"].append({"stage": "selection_readback", "probe": "entities"})
        measurement_status["not_executed"].append({"stage": "geometry_state", "probe": "lengthUnit"})
    object_entities = (
        {tag: call_probe(selection, "entities", tag)["value"] for tag in selected_objects}
        if selected_objects and not measurement_status["execution_state_unknown"] else None
    )
    unit_probe = (
        {"status": "NOT_EXECUTED", "reason": "measurement outcome is unresolved"}
        if measurement_status["execution_state_unknown"]
        else call_probe(sequence, "lengthUnit")
    )
    return {
        "geometry": geometry_path,
        "kind": kind,
        **info,
        **measurement_status,
        "mode": mode,
        "source": "geom.measure().selection() (GeomMeasure/GeomObjectSelection)",
        "objects": selected_objects,
        "object_entities": object_entities,
        "metrics": rows,
        "length_unit": unit_probe.get("value"),
        "length_unit_probe": unit_probe,
        "notes": [
            "the geometry-sequence measurement tool measures the objects in the current build state "
            "(Programming Reference \"Measurements\")",
            "the selection is the measurement tool's transient state, so this operation is classified as "
            "EVALUATE and runs isolated",
        ],
    }


def _measure_rows(measure: Any, metrics: Sequence[str]) -> dict[str, Any]:
    rows: dict[str, Any] = {}
    requested = list(metrics)
    for index, name in enumerate(requested):
        getter = MEASURE_METRICS[name]
        # Keep the native COMSOL exception text on requested measurement
        # failures; a failed metric must not look like an optional empty value.
        probe = call_probe(measure, getter, include_engine_failure_details=True)
        rows[name] = {
            "getter": getter,
            "value": probe["value"] if probe["ok"] else None,
            "error": None if probe["ok"] else probe["error"],
        }
        if (not probe["ok"] and isinstance(probe.get("error"), Mapping)
                and probe["error"].get("execution_state_unknown") is True):
            # Once the Worker reports unresolved post-dispatch state, do not
            # issue another getter or a later selection/unit probe.
            for pending in requested[index + 1:]:
                rows[pending] = {
                    "getter": MEASURE_METRICS[pending],
                    "value": None,
                    "error": None,
                    "status": "NOT_EXECUTED",
                }
            break
    return rows


def _measurement_status_fields(rows: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    failed = [
        {
            "stage": "measurement",
            "metric": name,
            "getter": row.get("getter"),
            "error": dict(row["error"]),
            "partial_change": True,
            "execution_state_unknown": row["error"].get("execution_state_unknown") is True,
        }
        for name, row in rows.items()
        if isinstance(row.get("error"), Mapping)
    ]
    not_executed = [
        {"metric": name, "getter": row.get("getter")}
        for name, row in rows.items()
        if row.get("status") == "NOT_EXECUTED"
    ]
    unknown = any(item["execution_state_unknown"] for item in failed)
    successful_count = len(rows) - len(failed) - len(not_executed)
    status = (
        "EXECUTION_STATE_UNKNOWN" if unknown
        else "PARTIAL_FAILURE" if failed and successful_count
        else "FAILED" if failed
        else "APPLIED"
    )
    return {
        "ok": not failed,
        "status": status,
        "failed": failed,
        "not_executed": not_executed,
        "partial_change": bool(failed),
        "execution_state_unknown": unknown,
    }


def geometry_validate(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    args = operation_arguments(arguments, ("geometry", "expectations"), ("geometry",))
    expectations = require_mapping(args.get("expectations") or {}, "expectations")
    refused = sorted(set(expectations) & GEOMETRY_REFUSED_EXPECTATION_KEYS)
    if refused:
        raise ExecutionContractError(
            "API_UNSUPPORTED",
            f"{refused} need a DistanceMeasurement/CentroidMeasurement feature whose parameter readback has no "
            f"verified path for the installed worker; refusing before the first engine change",
        )
    reject_unknown_keys(expectations, GEOMETRY_EXPECTATION_KEYS, "expectations")
    geometry_path = args["geometry"]
    _, sequence, kind, info = _sequence_from_path(worker, model_tag, geometry_path, label="geometry")
    checks: list[dict[str, Any]] = []
    tolerance = require_number(expectations.get("tolerance", 0.0), "expectations.tolerance")
    if tolerance < 0:
        raise ExecutionContractError("INVALID_REQUEST", "expectations.tolerance must not be negative")

    if expectations.get("dimension") is not None:
        expected = require_int(expectations["dimension"], "expectations.dimension", minimum=1, maximum=3)
        actual = call_probe(sequence, "getSDim")["value"]
        checks.append({"name": "dimension", "ok": actual == expected, "expected": expected, "actual": actual})

    if expectations.get("length_unit") is not None:
        expected = require_string(expectations["length_unit"], "expectations.length_unit", max_length=64)
        actual = call_probe(sequence, "lengthUnit")["value"]
        checks.append({"name": "length_unit", "ok": actual == expected, "expected": expected, "actual": actual})

    counters = _geometry_counters(sequence)
    if expectations.get("entity_counts") is not None:
        wanted = require_mapping(expectations["entity_counts"], "expectations.entity_counts")
        values = counters["n_entities"]
        for key, expected_raw in wanted.items():
            if not isinstance(key, str) or not key.isdigit():
                raise ExecutionContractError(
                    "INVALID_REQUEST",
                    "expectations.entity_counts keys are entity dimensions (\"0\"=vertices, \"1\"=edges, "
                    "\"2\"=boundaries/domains, ...) because getNEntities() returns one count per dimension",
                )
            dimension = int(key)
            expected = require_int(expected_raw, f"expectations.entity_counts[{key}]", minimum=0)
            actual = None
            if isinstance(values, list) and 0 <= dimension < len(values):
                actual = int(values[dimension])
            checks.append({
                "name": f"entity_counts[{dimension}]", "ok": actual == expected,
                "expected": expected, "actual": actual,
            })

    boxes = None
    if expectations.get("bounding_box") is not None:
        expected_raw = expectations["bounding_box"]
        if not isinstance(expected_raw, Sequence) or isinstance(expected_raw, (str, bytes, Mapping)):
            raise ExecutionContractError("INVALID_REQUEST", "expectations.bounding_box must be an array")
        expected = [require_number(item, "expectations.bounding_box[]") for item in expected_raw]
        probe = _geometry_bounding_box(sequence)
        boxes = probe["value"]
        ok = False
        detail = None
        if boxes is not None and len(boxes) == len(expected):
            deltas = [abs(a - b) for a, b in zip(boxes, expected)]
            ok = max(deltas) <= tolerance
            detail = {"max_abs_delta": max(deltas), "deltas": deltas}
        checks.append({
            "name": "bounding_box", "ok": ok, "expected": expected, "actual": boxes,
            "tolerance": tolerance, "detail": detail,
        })

    if expectations.get("feature_tags") is not None:
        wanted = require_mapping(expectations["feature_tags"], "expectations.feature_tags")
        reject_unknown_keys(wanted, ("present", "absent"), "expectations.feature_tags")
        tags = _feature_tags(sequence)
        if wanted.get("present") is not None:
            names = require_string_array(wanted["present"], "expectations.feature_tags.present")
            missing = [name for name in names if name not in tags]
            checks.append({"name": "feature_tags.present", "ok": not missing, "expected": names,
                           "actual": tags, "missing": missing})
        if wanted.get("absent") is not None:
            names = require_string_array(wanted["absent"], "expectations.feature_tags.absent")
            present = [name for name in names if name in tags]
            checks.append({"name": "feature_tags.absent", "ok": not present, "expected": names,
                           "actual": tags, "unexpected": present})

    measure = _call(sequence, "measure")
    selection = _call(measure, "selection")
    execution_state_unknown = False
    not_executed: list[dict[str, Any]] = []
    for name, getter in (("volume", "getVolume"), ("area", "getArea")):
        if expectations.get(name) is None:
            continue
        if execution_state_unknown:
            checks.append({
                "name": name, "ok": False, "expected": None, "actual": None,
                "status": "NOT_EXECUTED", "error": None,
            })
            not_executed.append({"stage": "measurement", "check": name, "getter": getter})
            continue
        wanted = require_mapping(expectations[name], f"expectations.{name}")
        reject_unknown_keys(wanted, ("value", "tolerance"), f"expectations.{name}")
        expected_value = require_number(wanted["value"], f"expectations.{name}.value")
        local_tolerance = require_number(wanted.get("tolerance", tolerance), f"expectations.{name}.tolerance")
        # COMSOL's GeomObjectSelection.all() selects entities in its current
        # dimension. Area is measured on 2-D domains/3-D faces; volume on 3-D
        # domains, so initialize the documented selection explicitly first.
        _call(selection, "init", 3 if name == "volume" else 2)
        _call(selection, "all")
        probe = call_probe(measure, getter, include_engine_failure_details=True)
        actual_value = probe["value"] if probe["ok"] else None
        probe_error = None if probe["ok"] else probe["error"]
        execution_state_unknown = bool(
            isinstance(probe_error, Mapping) and probe_error.get("execution_state_unknown") is True
        )
        ok = False
        delta = None
        if isinstance(actual_value, (int, float)) and not isinstance(actual_value, bool):
            delta = abs(float(actual_value) - expected_value)
            ok = delta <= local_tolerance
        checks.append({"name": name, "ok": ok, "expected": expected_value, "actual": actual_value,
                       "tolerance": local_tolerance, "abs_delta": delta, "error": probe_error,
                       "execution_state_unknown": execution_state_unknown})

    failed = [row for row in checks if not row["ok"] and row.get("status") != "NOT_EXECUTED"]
    # These are duplicate post-measurement diagnostics.  Once a Worker reports
    # unresolved engine state, even read-only probes must stop until a fresh
    # session/model inspection can establish that state.
    if execution_state_unknown:
        dimension_probe = {"status": "NOT_EXECUTED", "reason": "measurement outcome is unresolved"}
        length_unit_probe = {"status": "NOT_EXECUTED", "reason": "measurement outcome is unresolved"}
        not_executed.extend([
            {"stage": "geometry_state", "probe": "getSDim"},
            {"stage": "geometry_state", "probe": "lengthUnit"},
        ])
    else:
        dimension_probe = call_probe(sequence, "getSDim")
        length_unit_probe = call_probe(sequence, "lengthUnit")
    return {
        "geometry": geometry_path,
        "kind": kind,
        **info,
        "expectations": dict(expectations),
        "checks": checks,
        "check_count": len(checks),
        "failed_checks": [row["name"] for row in failed],
        "not_executed": not_executed,
        "ok": not failed,
        "status": "EXECUTION_STATE_UNKNOWN" if execution_state_unknown else "APPLIED" if not failed else "FAILED",
        "partial_change": True,
        "execution_state_unknown": execution_state_unknown,
        "geometry_state": {
            "dimension": dimension_probe.get("value"),
            "dimension_probe": dimension_probe,
            "length_unit": length_unit_probe.get("value"),
            "length_unit_probe": length_unit_probe,
            "entity_counters": counters,
            "bounding_box": {"value": boxes, "error": None},
            "unavailable": {"problems": _unavailable("problems"), "isBuilt": _unavailable("isBuilt")},
        },
        "notes": [
            "checks are limited to the reads this layer verified offline: space dimension, length unit, "
            "per-dimension entity counts, bounding box, the feature tag list and the measurement-tool metrics; "
            "build problems and minimum-distance expectations are reported as unavailable instead of PASS",
            "validation is read-only apart from the measurement tool's transient selection",
        ],
    }


# ---------------------------------------------------------------------------
# definition domain (components, coordinate systems, pairs, couplings)
# ---------------------------------------------------------------------------


def _optional_tag(value: Any, label: str) -> str | None:
    return None if value is None else validate_tag(value, label)


def _definition_list(worker: Any, model_tag: str, component: str, collection: str) -> Any:
    if collection == "component":
        return _call(_call(worker.client(), "model", model_tag), "component")
    comp = _require_component(worker, model_tag, component)
    return _call(comp, collection)


def _definition_tags(container: Any) -> list[str]:
    return tag_list(container)


def _definition_path(component: str, collection: str, tag: str) -> dict[str, Any]:
    if collection == "component":
        return {"segments": [{"collection": "component", "tag": tag}]}
    return {
        "segments": [
            {"collection": "component", "tag": component},
            {"collection": collection, "tag": tag},
        ]
    }


def _definition_create(worker: Any, model_tag: str, component: str, collection: str, tag: str,
                       types: frozenset[str] | None, type_id: str | None, extra: Sequence[Any] = (),
                       display: str = "node", extra_position: str = "before_type") -> dict[str, Any]:
    tag = validate_tag(tag)
    container = _definition_list(worker, model_tag, component, collection)
    existing = _definition_tags(container)
    if tag in existing:
        current = _definition_kind(_call(container, "get", tag), collection)
        if types is not None and type_id is not None and current is not None and current != type_id:
            raise ExecutionContractError(
                "TYPE_CONFLICT",
                f"{display} {tag!r} already exists with type {current!r} (requested {type_id!r})",
            )
        raise tag_conflict(f"{display} {tag!r} already exists")
    if types is not None:
        if type_id is None:
            raise ExecutionContractError("INVALID_REQUEST", f"{display} requires a type_id string")
        type_id = require_string(type_id, "type_id", max_length=64)
        if type_id not in types:
            raise ExecutionContractError(
                "API_UNSUPPORTED",
                f"{type_id!r} is not in the verified COMSOL 6.4 {display} type vocabulary: {sorted(types)}",
            )
    elif type_id is not None:
        raise ExecutionContractError(
            "INVALID_REQUEST", f"{display} does not accept a type_id (the verified create call takes a tag only)"
        )
    if extra_position == "before_type":
        # Programming Reference: coordSystem().create(<tag>,<gtag>,type)
        # (doc "model.component().coordSystem()", example
        # create("sys2","geom1","Cylindrical")).
        args: list[Any] = [*extra, type_id] if type_id is not None else list(extra)
    elif extra_position == "after_type":
        # Programming Reference: pair().create(<tag>,type,<gtag>) and
        # cpl().create(<tag>,type,<gtag>) (docs "model.component().pair()" /
        # "model.component().cpl()", example
        # pair().create("p1","Contact","geom1")).
        args = [type_id, *extra] if type_id is not None else list(extra)
    else:
        raise ExecutionContractError(
            "INVALID_REQUEST", "extra_position must be 'before_type' or 'after_type'"
        )
    _call(container, "create", tag, *args)
    after = _definition_tags(container)
    if tag not in after:
        raise ExecutionContractError(
            "EXECUTION_STATE_UNKNOWN", f"{display} {tag!r} was created but the tag readback does not show it"
        )
    pair_info = {}
    if collection == "pair":
        # The new tag was observed. Never report a readback failure as a
        # pre-write refusal, nor dispatch a selection behind that failure.
        probe = call_probe(container, "get", tag)
        method = "get"
        if probe["ok"]:
            node = probe["value"]
            method = _pair_type_method(node)
            pair_info["type_unavailable"] = _pair_type_unavailable(method)
            probe = call_probe(node, method)
        readback = probe["value"] if probe["ok"] and isinstance(probe["value"], str) else None
        if readback != type_id:
            pair_info["type_failure"] = {
                "stage": "type_readback", "probe": method, "code": "EXECUTION_STATE_UNKNOWN",
                "message": "created Pair type could not be confirmed", "probe_error": probe["error"],
                "mutation_issued": True, "partial_change": True, "execution_state_unknown": True,
            }
    else:
        readback = _node_kind(_call(container, "get", tag))
    if collection != "pair" and type_id is not None and readback is not None and readback != type_id:
        raise ExecutionContractError(
            "EXECUTION_STATE_UNKNOWN",
            f"{display} {tag!r} readback type {readback!r} does not match the requested {type_id!r}",
        )
    return {
        **pair_info,
        "path": _definition_path(component, collection, tag),
        "tag": tag,
        "type_id": type_id,
        "type_readback": readback,
        "created": True,
        "readback": {"tags": after},
    }


def _definition_remove(worker: Any, model_tag: str, component: str, collection: str, tag: str,
                       *, display: str = "node") -> dict[str, Any]:
    tag = validate_tag(tag)
    container = _definition_list(worker, model_tag, component, collection)
    before = _definition_tags(container)
    if tag not in before:
        raise node_not_found(f"{display} {tag!r} does not exist")
    node = _call(container, "get", tag)
    type_readback = _definition_kind(node, collection)
    _call(container, "remove", tag)
    after = _definition_tags(container)
    if tag in after:
        raise ExecutionContractError(
            "EXECUTION_STATE_UNKNOWN", f"{display} {tag!r} was removed but the tag readback still shows it"
        )
    return {
        "path": _definition_path(component, collection, tag),
        "tag": tag,
        "type_id": type_readback,
        "removed": True,
        "readback": {"tags": after},
    }


def _definition_node_path(args: Mapping[str, Any]) -> dict[str, Any]:
    path = args.get("path")
    if path is None:
        raise ExecutionContractError("INVALID_REQUEST", "path is required for this action")
    return path


def _split_definition_path(path: Any, collection: str, *, label: str = "path") -> tuple[str, str]:
    parsed = NodePath.from_wire(path)
    if len(parsed.segments) != 2:
        raise ExecutionContractError(
            "INVALID_NODE_PATH", f"{label} must be component:<ctag> / {collection}:<tag>"
        )
    first, last = parsed.segments
    if first.collection != "component" or last.collection != collection or last.tag is None:
        raise ExecutionContractError(
            "INVALID_NODE_PATH", f"{label} must be component:<ctag> / {collection}:<tag>"
        )
    return str(first.tag), str(last.tag)


def _definition_list_scope_component(args: Mapping[str, Any]) -> str:
    """Validate a list's component scope before its first domain worker call."""
    try:
        component = _optional_tag(args.get("component"), "component")
        path = args.get("path")
        if path is None:
            if component is None:
                raise ExecutionContractError("INVALID_REQUEST", "action 'list' requires a component scope")
            return component
        parsed = NodePath.from_wire(path)
        if (len(parsed.segments) != 1 or parsed.segments[0].accessor is not None
                or parsed.segments[0].collection != "component"):
            raise ExecutionContractError(
                "INVALID_NODE_PATH", "list path must address exactly one component:<tag> node"
            )
        scoped = validate_tag(parsed.segments[0].tag, "path component tag")
        if component is not None and component != scoped:
            raise ExecutionContractError("INVALID_REQUEST", "component conflicts with the list path")
        return scoped
    except ExecutionContractError as exc:
        raise PreWriteRefusal(exc.code, str(exc), details={"cause_code": exc.code}).with_cause(exc) from exc


def definition_component_manage(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    args = operation_arguments(arguments, ("action", "tag", "source_tag", "definition"), ("action",))
    action = require_string(args["action"], "action", max_length=32)
    if action != "copy" and "source_tag" in args:
        raise ExecutionContractError("INVALID_REQUEST", "source_tag is accepted only for action 'copy'")
    if action == "copy":
        source_tag = validate_tag(args.get("source_tag"), "source_tag")
        new_tag = validate_tag(args.get("tag"), "tag")
        if source_tag == new_tag:
            raise tag_conflict("source_tag and tag must identify different components")
        container = _definition_list(worker, model_tag, "", "component")
        before = _definition_tags(container)
        if source_tag not in before:
            raise node_not_found(f"component {source_tag!r} does not exist")
        if new_tag in before:
            raise tag_conflict(f"component {new_tag!r} already exists")
        source_node = _call(container, "get", source_tag)
        source_type = _node_kind(source_node)
        _call(container, "copy", new_tag, source_tag)
        after = _definition_tags(container)
        if source_tag not in after or new_tag not in after:
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                "component copy was dispatched but source/target tag readback is incomplete",
            )
        copied_node = _call(container, "get", new_tag)
        copied_type = _node_kind(copied_node)
        if source_type is not None and copied_type is not None and copied_type != source_type:
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                "component copy target type readback differs from the source",
            )
        return {
            "action": action,
            "source_tag": source_tag,
            "tag": new_tag,
            "copy_method": "ModelEntityList.copy(newTag,tag)",
            "source_type_id": source_type,
            "type_readback": copied_type,
            "copied": True,
            "readback": {"tags": after, "source_preserved": source_tag in after,
                         "target_present": new_tag in after},
        }
    definition = require_mapping(args.get("definition") or {}, "definition")
    reject_unknown_keys(definition, ("type",), "definition")
    if action == "list":
        if args.get("tag") is not None:
            raise ExecutionContractError("INVALID_REQUEST", "action 'list' does not accept a tag")
        probe = call_probe(_call(worker.client(), "model", model_tag), "component")
        if not probe["ok"]:
            raise ExecutionContractError("ENGINE_CALL_FAILED", "the model does not expose component()")
        rows = []
        for tag in _definition_tags(probe["value"]):
            node = _call(probe["value"], "get", tag)
            rows.append({
                "tag": tag,
                "type_id": _node_kind(node),
                "identifier": call_probe(node, "identifier")["value"],
                "unavailable": {"defineAllFrames": _unavailable("defineAllFrames")},
            })
        return {
            "action": action,
            "component_count": len(rows),
            "components": rows,
            "readback": {"tags": [row["tag"] for row in rows]},
            "notes": [
                "component(), create(<tag>), create(<tag>,<type>), remove(<tag>) and "
                "copy(<newTag>,<tag>) are verified through the COMSOL 6.4 ModelEntityList surface; "
                "duplicate remains unavailable in the Worker allow-list",
            ],
        }
    if action == "create":
        tag = validate_tag(args.get("tag"), "tag")
        type_id = definition.get("type")
        if type_id is not None:
            type_id = require_string(type_id, "definition.type", max_length=64)
            if type_id not in COMPONENT_TYPE_IDS:
                raise ExecutionContractError(
                    "API_UNSUPPORTED",
                    f"{type_id!r} is not in the documented component type vocabulary "
                    f"{sorted(COMPONENT_TYPE_IDS)}",
                )
        created = _definition_create(worker, model_tag, "", "component", tag, None, None,
                                     extra=(type_id,) if type_id is not None else (), display="component")
        created = dict(created)
        created.pop("path", None)
        return {
            "action": action,
            "tag": tag,
            "type_id": type_id,
            "type_readback": created["type_readback"],
            "created": True,
            "readback": created["readback"],
            "notes": [
                "the two-argument create form is create(<tag>,<type>) with Component|ExtraDim|MeshComponent; "
                "the ambiguous create(<tag>,<basetag>) form is not offered",
            ],
        }
    if action == "inspect":
        tag = validate_tag(args.get("tag"), "tag")
        node = _require_component(worker, model_tag, tag)
        return {
            "action": action,
            "tag": tag,
            "type_id": _node_kind(node),
            "identifier": call_probe(node, "identifier")["value"],
            "geometries": tag_list(call_probe(node, "geom")["value"]) if call_probe(node, "geom")["ok"] else None,
            "selections": tag_list(call_probe(node, "selection")["value"]) if call_probe(node, "selection")["ok"] else None,
            "materials": tag_list(call_probe(node, "material")["value"]) if call_probe(node, "material")["ok"] else None,
            "physics": tag_list(call_probe(node, "physics")["value"]) if call_probe(node, "physics")["ok"] else None,
            "pairs": tag_list(call_probe(node, "pair")["value"]) if call_probe(node, "pair")["ok"] else None,
            "coordinate_systems": (
                tag_list(call_probe(node, "coordSystem")["value"])
                if call_probe(node, "coordSystem")["ok"] else None
            ),
            "couplings": tag_list(call_probe(node, "cpl")["value"]) if call_probe(node, "cpl")["ok"] else None,
            "unavailable": {
                "defineAllFrames": _unavailable("defineAllFrames"),
                "geometricModel": _unavailable("geometricModel"),
            },
        }
    if action == "remove":
        tag = validate_tag(args.get("tag"), "tag")
        removed = _definition_remove(worker, model_tag, "", "component", tag, display="component")
        removed.pop("path", None)
        return {"action": action, **removed}
    raise ExecutionContractError(
        "INVALID_REQUEST", "action must be one of list/create/inspect/remove/copy"
    )


def definition_coordinate_manage(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    args = operation_arguments(
        arguments, ("action", "path", "definition", "geometry", "component", "tag"), ("action",)
    )
    action = require_string(args["action"], "action", max_length=32)
    definition = require_mapping(args.get("definition") or {}, "definition")
    reject_unknown_keys(definition, ("type", "geometry", "properties", "readback_properties"), "definition")
    readback_names = definition.get("readback_properties")
    if readback_names is not None:
        readback_names = require_string_array(readback_names, "definition.readback_properties")
    if action == "list":
        component = _definition_list_scope_component(args)
        container = _definition_list(worker, model_tag, component, "coordSystem")
        rows = []
        for tag in _definition_tags(container):
            node = _call(container, "get", tag)
            label_probe = call_probe(node, "label")
            if probe_state_unknown(label_probe):
                error = label_probe.get("error") or {}
                raise ExecutionContractError(
                    "EXECUTION_STATE_UNKNOWN",
                    f"coordinate system {tag!r} label read returned an unknown execution state "
                    f"(code {error.get('code')!r}); this list stops before probing later entries",
                    details={"probe_state_unknown": True, "probe": "label",
                             "execution_state_unknown": True},
                )
            rows.append({"tag": tag, "type_id": _node_kind(node),
                         "label": label_probe["value"] if label_probe["ok"] else None})
        return {
            "action": action,
            "component": component,
            "coordinate_system_count": len(rows),
            "coordinate_systems": rows,
            "readback": {"tags": [row["tag"] for row in rows]},
            "unavailable": {"coord": _unavailable("coord"), "isLinear": _unavailable("isLinear"),
                            "isOrthonormal": _unavailable("isOrthonormal")},
        }
    if action == "create":
        component = _optional_tag(args.get("component"), "component")
        geometry = definition.get("geometry", args.get("geometry"))
        if component is None or geometry is None:
            raise ExecutionContractError(
                "INVALID_REQUEST",
                "coordinate system creation requires component and geometry: the documented call is "
                "coordSystem().create(<tag>,<gtag>,<type>)",
            )
        geometry = validate_tag(geometry, "geometry")
        tag = validate_tag(args.get("tag"), "tag")
        type_id = definition.get("type")
        comp = _require_component(worker, model_tag, component)
        geom_list = call_probe(comp, "geom")
        if probe_state_unknown(geom_list):
            raise ExecutionContractError(
                "EXECUTION_STATE_UNKNOWN",
                f"coordinate system {tag!r} was not created: the component geom() "
                "collection probe ended in an uncertain execution state; this "
                "request dispatched no coordSystem create call and the geometry "
                "existence check, the create call and every later dependent call "
                "are withheld",
            )
        if geom_list["ok"] and geometry not in tag_list(geom_list["value"]):
            raise node_not_found(
                f"geometry {geometry!r} does not exist in component {component!r}; "
                f"the engine reports {tag_list(geom_list['value'])}",
            )
        created = _definition_create(
            worker, model_tag, component, "coordSystem", tag, COORDINATE_SYSTEM_TYPE_IDS, type_id,
            extra=(geometry,), display="coordinate system",
        )
        result: dict[str, Any] = {
            "action": action,
            "component": component,
            "geometry": geometry,
            "path": created["path"],
            "tag": tag,
            "type_id": type_id,
            "type_readback": created["type_readback"],
            "created": True,
            "readback": created["readback"],
            "unavailable": {"coord": _unavailable("coord"), "isLinear": _unavailable("isLinear"),
                            "isOrthonormal": _unavailable("isOrthonormal"),
                            "masterSystem": _unavailable("masterSystem")},
        }
        properties = definition.get("properties")
        if properties is not None:
            node = resolve_path(worker, model_tag, created["path"], label="path")[1]
            write = _property_write(created["path"], worker, model_tag,
                                    definition_properties(node, property_definition(properties, "definition.properties"),
                                                          _engine_properties(node), label="definition.properties"))
            result.update({
                "applied": write["applied"], "failed": write["failed"],
                "not_executed": write["not_executed"], "properties": write["readback_values"],
                "execution_state_unknown": write["execution_state_unknown"],
                "property_source": "engine_property_enumeration",
            })
            result.update(_status(write["applied"], write["failed"], write["not_executed"],
                                  write["execution_state_unknown"]))
        else:
            result.update(_status([], [], [], False))
        return result
    if action in {"inspect", "update", "remove"}:
        path = _definition_node_path(args)
        component, tag = _split_definition_path(path, "coordSystem")
        if action == "remove":
            return {"action": action, **(
                {k: v for k, v in _definition_remove(worker, model_tag, component, "coordSystem", tag,
                                                     display="coordinate system").items()}
            )}
        node = resolve_path(worker, model_tag, path, label="path")[1]
        if action == "inspect":
            names = readback_names
            if names is None:
                names = _engine_properties(node)
            return {
                "action": action,
                "component": component,
                "path": path,
                "tag": tag,
                "type_id": _node_kind(node),
                "properties": (
                    {name: row for name, row in property_read_rows(node, names, guard_optional=True, strict_unknown=True).items()}
                ),
                "property_names": _engine_properties(node),
                "property_source": "engine_property_enumeration",
                "unavailable": {"coord": _unavailable("coord"), "isLinear": _unavailable("isLinear"),
                                "isOrthonormal": _unavailable("isOrthonormal"),
                                "masterSystem": _unavailable("masterSystem")},
                "notes": [
                    "the coordinate frame matrix (coord()), isLinear() and isOrthonormal() are documented on "
                    "the coordinate system node but are not in the worker method allow-list, so they are "
                    "reported as unavailable instead of being reconstructed from property guesses",
                ],
            }
        properties = property_definition(definition.get("properties", {}), "definition.properties")
        if not properties:
            raise ExecutionContractError("INVALID_REQUEST", "update requires definition.properties")
        payload = definition_properties(node, properties, _engine_properties(node), label="definition.properties")
        write = _property_write(path, worker, model_tag, payload)
        result = {
            "action": action,
            "component": component,
            "path": path,
            "tag": tag,
            "applied": write["applied"],
            "failed": write["failed"],
            "not_executed": write["not_executed"],
            "properties": write["readback_values"],
            "execution_state_unknown": write["execution_state_unknown"],
            "property_source": "engine_property_enumeration",
        }
        result.update(_status(write["applied"], write["failed"], write["not_executed"],
                              write["execution_state_unknown"]))
        return result
    raise ExecutionContractError("INVALID_REQUEST", "action must be one of list/create/inspect/update/remove")


#: SelectionSpec kinds ``definition.pair_manage`` can honour on a Pair
#: ``LocalSelection`` with verified calls: ``Selection.named(String)`` for a
#: named reference, ``Selection.geom(<gtag>,<dim>)/geom(<dim>)`` +
#: ``Selection.set(int...)`` for explicit entities (javap of the installed
#: 6.4 jar).  ``all``/``inherited``/``spatial``/``objects`` have no reviewed
#: pair adapter here and are refused before any engine change.
PAIR_SELECTION_KINDS: tuple[str, ...] = ("named", "explicit")


def _pair_selection_plan(spec: Any, label: str, component: str) -> dict[str, Any]:
    """Validate one Pair source/destination SelectionSpec before any write.

    The T14b owner gate applies here as it does for variable groups: a named
    reference resolves where the entity lives (``Selection.named()`` and
    ``model()`` resolve in the owning component), so a spec naming another
    component would validate one component's selection list while the binding
    resolved the same tag in another - refused pre-dispatch instead.
    """
    resolved = validate_selection_spec(spec, label=label, allowed_kinds=PAIR_SELECTION_KINDS)
    if resolved.get("component") is not None and resolved["component"] != component:
        raise PreWriteRefusal(
            "INVALID_REQUEST",
            "selection component differs from its actual owner path: "
            f"{label}.component {resolved['component']!r}, pair component {component!r}",
        )
    if resolved["kind"] == "explicit" and "entity_dimension" not in resolved:
        raise ExecutionContractError(
            "INVALID_REQUEST",
            f"{label}: kind 'explicit' requires entity_dimension to bind a pair selection",
        )
    return resolved


def _pair_side_probe(node: Any, side: str, *, probe: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Report one Pair side's selection state as the engine holds it.

    Read-only probes (``source``/``destination`` then ``named()``/
    ``entities()``/``dim()``); a value here is never the request echo.
    ``probe`` lets a caller that already dispatched the side getter reuse that
    single observation instead of reading the endpoint twice.
    """
    probe = call_probe(node, side) if probe is None else probe
    if not probe["ok"] or probe["value"] is None:
        return {"available": False, "probe_error": probe["error"]}
    # Read-only reporting keeps the lenient data shape, but a *dispatched*
    # state getter that came back structured-UNKNOWN ends the probe pass
    # instead of reading further getters behind it (T21 additional paths);
    # ordinary optional misses still report as *_error data.
    return {"available": True, **selection_state(probe["value"], stop_at_first_unknown=True)}


def _pair_read_skipped_row(field: str, abort: Mapping[str, Any]) -> dict[str, Any]:
    """Report one Pair read field as unobserved - without dispatching anything.

    After the first structured UNKNOWN in a read-only Pair pass, the only
    honest statement about a field behind that UNKNOWN is "not read"; a
    ``False`` there would claim an answered "method absent", which this
    operation did not observe.
    """
    return {
        "available": None,
        "probe_skipped": True,
        "state_unknown": True,
        "reason": (f"the {field}() getter was not dispatched: a structured "
                   f"EXECUTION_STATE_UNKNOWN was already recorded in this read-only Pair pass "
                   f"(probe {str(abort.get('probe'))!r}), and the worker request behind a timeout "
                   "may still be executing, so no further getter on that same worker follows it"),
    }


def _pair_read_skip_record(field: str, probe: str, abort: Mapping[str, Any]) -> dict[str, Any]:
    """not_executed entry for one Pair read field left unobserved."""
    return {
        "stage": "pair_read", "field": field, "probe": probe, "dispatched": False,
        "reason": (f"not dispatched: the read-only Pair pass stopped at the structured "
                   f"EXECUTION_STATE_UNKNOWN from probe {str(abort.get('probe'))!r}"),
    }


def _pair_type_method(node: Any) -> str:
    # Pair.type() is the 6.4 getter. Dynamic Worker proxies declare neither
    # method locally. Only legacy adapters declaring getType alone need it.
    cls = type(node)
    if callable(getattr(cls, "getType", None)) and not callable(getattr(cls, "type", None)):
        return "getType"
    return "type"


def _pair_type_unavailable(method: str) -> dict[str, Any]:
    if method == "getType":
        return {"pair_type": {"method": "type", "status": "UNAVAILABLE_ON_ADAPTER"}}
    return {}


def _definition_kind(node: Any, collection: str) -> str | None:
    if collection != "pair":
        return _node_kind(node)
    method = _pair_type_method(node)
    probe = call_probe(node, method)
    _refuse_pair_mutation_on_probe_unknown(probe, method)
    value = probe["value"]
    if not probe["ok"] or not isinstance(value, str) or not value.strip():
        raise ExecutionContractError("API_UNSUPPORTED", "cannot verify existing Pair type",
                                     details={"probe": method, "probe_error": probe["error"]})
    return value


def _pair_report_fields(node: Any, abort: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Read one Pair node's report fields, fenced at the first structured UNKNOWN.

    ``type``/``label``/``isActive`` go through ``call_probe`` here rather
    than the shared ``node_type()``/bare ``call_probe(...)["value"]`` forms,
    because those flatten a structured ``EXECUTION_STATE_UNKNOWN`` or
    ``JavaWorkerTimeout`` into a plain ``None`` and the marker is lost (T21
    read-only parent findings, 2026-11-09).  The stop rule is the create-route
    rule applied to the read route: a Worker timeout means the request may
    still be executing (``_java_worker.py``) and the persistent worker
    accepts and queues follow-up requests to the same executor
    (``PersistentComsolWorker.java``), so every later getter here depends on a
    possibly-busy endpoint.  After the first structured UNKNOWN every
    remaining field is reported as unobserved data with no new engine call,
    and the caller publishes the UNKNOWN at the top level (``partial_change``
    stays false: this route dispatches no model write).  An ordinary optional
    miss (METHOD_REJECTED/API_UNSUPPORTED - a deterministic "this method is
    absent") is not an UNKNOWN: it keeps the lenient ``*_error`` data shape
    and the pass continues.
    """
    fields: dict[str, Any] = {}
    not_executed: list[dict[str, Any]] = []

    def _aborted() -> bool:
        return "probe" in abort

    def _abort_at(probe: str, error: Any) -> None:
        abort["probe"] = probe
        abort["error"] = error

    kind_method = _pair_type_method(node)
    kind_probe = call_probe(node, kind_method)
    if probe_state_unknown(kind_probe):
        _abort_at(kind_method, kind_probe["error"])
        fields["type_id"] = None
    else:
        value = kind_probe["value"] if kind_probe["ok"] else None
        fields["type_id"] = str(value) if value is not None else None

    for field, probe_name in (("label", "label"), ("active", "isActive")):
        if _aborted():
            fields[field] = None
            not_executed.append(_pair_read_skip_record(field, probe_name, abort))
            continue
        probe = call_probe(node, probe_name)
        if probe_state_unknown(probe):
            _abort_at(probe_name, probe["error"])
            fields[field] = None
        else:
            fields[field] = probe["value"]

    for side in ("source", "destination"):
        if _aborted():
            fields[side] = _pair_read_skipped_row(side, abort)
            not_executed.append(_pair_read_skip_record(side, side, abort))
            continue
        side_probe = call_probe(node, side)
        row = _pair_side_probe(node, side, probe=side_probe)
        fields[side] = row
        if probe_state_unknown(side_probe):
            # The side getter itself never answered: keep its probe_error data
            # and fence everything after it.
            _abort_at(side, side_probe["error"])
        elif row.get("state_unknown") is True:
            # The getter completed but a nested state getter came back
            # structured-UNKNOWN (selection_state stopped at it already); the
            # other side and any next pair are not read behind it.
            _abort_at(str(row.get("state_unknown_probe") or side), row.get("state_unknown_error"))
    return fields, not_executed


def _pair_read_unknown_update(abort: Mapping[str, Any], not_executed: Sequence[Mapping[str, Any]],
                              not_read: Sequence[str] | None = None) -> dict[str, Any]:
    """Publish a stopped read-only Pair pass as data, never as a clean success.

    The top-level ``execution_state_unknown``/``status`` pair is exactly what
    ``_domain_outcome.classify`` and
    ``_managed_backend._dispatch_with_witness`` read (UNKNOWN outranks every
    success token), so a list/inspect whose reads stopped behind a Worker
    UNKNOWN can no longer surface as an ordinary success.  A read pass issued
    no model write, so ``partial_change`` stays false and there is nothing to
    roll back.
    """
    error = abort.get("error") if isinstance(abort.get("error"), Mapping) else {}
    update: dict[str, Any] = {
        "status": "EXECUTION_STATE_UNKNOWN",
        "execution_state_unknown": True,
        "partial_change": False,
        "failed": [{
            "stage": "pair_read_probe", "probe": abort.get("probe"),
            "code": "EXECUTION_STATE_UNKNOWN",
            "message": (f"the {str(abort.get('probe'))!r} getter dispatched during this read-only "
                        f"Pair pass returned an unknown execution state (code "
                        f"{error.get('code')!r}); this adapter stops at the first structured "
                        "UNKNOWN inside one operation and dispatches no further pair getter behind it"),
            "mutation_issued": False, "partial_change": False,
            "execution_state_unknown": True,
        }],
        "not_executed": list(not_executed),
        "notes": [
            "the read-only Pair pass stopped at the first structured EXECUTION_STATE_UNKNOWN: the "
            "worker request behind a timeout may still be executing and the persistent worker "
            "queues later requests to the same executor, so no further getter depending on that "
            "worker was dispatched; fields in not_executed (and pair tags in not_read) are "
            "unobserved, not proven absent",
            "this read-only route dispatched no model write, so partial_change stays false and "
            "there is nothing to roll back",
        ],
    }
    if not_read is not None:
        update["traversal_completed"] = False
        update["not_read"] = list(not_read)
    return update


def _refuse_pair_mutation_on_probe_unknown(probe: Mapping[str, Any], label: str) -> None:
    """Stop a Pair write when its pre-write probe returned a structured UNKNOWN.

    ``not_verifiable_engine_tags_unreadable`` is only honest for ordinary
    optional-getter failures (METHOD_REJECTED/API_UNSUPPORTED): a structured
    ``EXECUTION_STATE_UNKNOWN`` says the engine may still be working on that
    very call, so demoting it to "unreadable, continue" and running
    ``pair().create()`` behind it dispatches a mutation after an unfinished
    call (T21 parent finding 2026-11-08, case B).  The raise stays an
    ``EXECUTION_STATE_UNKNOWN``, never a ``PreWriteRefusal``: this layer
    cannot prove the probe call itself had no engine effect.
    """
    if not probe_state_unknown(probe):
        return
    error = probe.get("error") or {}
    raise ExecutionContractError(
        "EXECUTION_STATE_UNKNOWN",
        f"pair pre-write {label} probe returned an unknown execution state "
        f"(code {error.get('code')!r}); this adapter stops at the first structured "
        "UNKNOWN inside the operation and does not dispatch the pair mutation behind it",
        details={"probe_state_unknown": True, "probe": label,
                 "execution_state_unknown": True},
    )


def _pair_transport_unknown_failure(exc: BaseException) -> bool:
    """True when a Pair binding failure bottoms out in a worker/engine UNKNOWN.

    ``_worker_failure_unknown`` on the top-level exception also matches a bare
    ``EXECUTION_STATE_UNKNOWN`` code, and this layer raises that code for
    *logical* readback mismatches (a completed probe whose value contradicts
    the request).  Those mismatches must keep the post-attempt engine-state
    probe - the endpoint demonstrably finished answering - while a cause chain
    carrying a worker failure with the structured unknown signal means the
    engine may still be working on the dispatched call, so no further probe
    may run behind it.  Contract-error raises for transport reads always carry
    ``probe_state_unknown`` details and are recognised by the caller directly.
    """
    cause = exc.__cause__
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if not isinstance(cause, ExecutionContractError) and _worker_failure_unknown(cause):
            return True
        cause = cause.__cause__
    return False


def _pair_geometry_presence(comp: Any, component: str, geometry_tag: str) -> str:
    """Gate a geometry reference against the component's own geometry list.

    Mirrors ``definition_coordinate_manage``: a geometry the container does
    not report is refused before ``pair().create()``; an unreadable container
    steps aside and is reported as ``not_verifiable`` rather than claimed.
    A *structured UNKNOWN* from the container probe is the exception (T21
    parent finding 2026-11-08): it is not an unreadable container, it is an
    endpoint whose state is unknown, and create must not follow it.
    """
    list_probe = call_probe(comp, "geom")
    _refuse_pair_mutation_on_probe_unknown(list_probe, "component geom()")
    if list_probe["ok"] and list_probe["value"] is not None:
        available = tag_list(list_probe["value"])
        if geometry_tag not in available:
            raise node_not_found(
                f"geometry {geometry_tag!r} does not exist in component {component!r}; "
                f"the engine reports {available}"
            )
        return "validated"
    return "not_verifiable_engine_tags_unreadable"


def _pair_named_selection_presence(worker: Any, model_tag: str, comp: Any, component: str, tag: str) -> str:
    """Gate a named-selection reference in the pair's own component.

    The canonical NODE_NOT_FOUND (naming the engine's actual members) uses the
    same wording as ``require_named_selection`` so the message matches the
    selection routes; the local probe records whether that gate could actually
    run or had to step aside, so the caller can label it instead of claiming a
    completed check.

    T21 additional-paths fix (2026-11-08): this gate used to call
    ``require_named_selection`` as a second reader of the very same
    ``component.selection()``/``tags()`` pair.  A structured UNKNOWN on that
    duplicate read was swallowed inside the shared lenient gate - reported as
    ``not_verifiable_engine_tags_unreadable`` - and ``pair().create()`` then
    ran behind a call whose state is unknown.  The single probe pass below is
    the operation's only read of these two accessors: an ordinary optional
    miss (METHOD_REJECTED/unreadable container) still steps aside as
    not_verifiable, while a structured UNKNOWN has already raised in
    ``_refuse_pair_mutation_on_probe_unknown`` before any decision is recorded.
    """
    container_probe = call_probe(comp, "selection")
    _refuse_pair_mutation_on_probe_unknown(container_probe, "component selection()")
    available: list[str] | None = None
    if container_probe["ok"] and container_probe["value"] is not None:
        tags_probe = call_probe(container_probe["value"], "tags")
        _refuse_pair_mutation_on_probe_unknown(tags_probe, "selection tags()")
        if tags_probe["ok"] and isinstance(tags_probe["value"], (list, tuple)):
            available = [str(item) for item in tags_probe["value"]]
    if available is None:
        return "not_verifiable_engine_tags_unreadable"
    if tag not in available:
        raise node_not_found(
            f"selection {tag!r} does not exist in component {component!r}; the engine reports {available}"
        )
    return "validated"


def _pair_named_tag_shadows(worker: Any, model_tag: str, component: str, tag: str) -> list[str] | None:
    """Read-only scan for the same named-selection tag in other components.

    ``Selection.named(tag)`` resolves in the entity's own component per the
    T14 contract, but that resolution authority cannot be proven offline; a
    same-tag selection in a sibling component therefore has to be recorded as
    a shadow limitation instead of the pre-write check claiming uniqueness.
    ``None`` means the scan itself could not be completed.
    """
    model = _call(worker.client(), "model", model_tag)
    probe = call_probe(model, "component")
    _refuse_pair_mutation_on_probe_unknown(probe, "model component()")
    if not probe["ok"] or probe["value"] is None:
        return None
    shadows: list[str] = []
    for ctag in tag_list(probe["value"]):
        if ctag == component:
            continue
        comp_probe = call_probe(model, "component", ctag)
        _refuse_pair_mutation_on_probe_unknown(comp_probe, f"model component({ctag!r})")
        if not comp_probe["ok"] or comp_probe["value"] is None:
            return None
        sel_probe = call_probe(comp_probe["value"], "selection")
        _refuse_pair_mutation_on_probe_unknown(sel_probe, f"component {ctag!r} selection()")
        if not sel_probe["ok"] or sel_probe["value"] is None:
            return None
        tags_probe = call_probe(sel_probe["value"], "tags")
        _refuse_pair_mutation_on_probe_unknown(tags_probe, f"component {ctag!r} selection tags()")
        if not tags_probe["ok"] or not isinstance(tags_probe["value"], (list, tuple)):
            return None
        if tag in [str(item) for item in tags_probe["value"]]:
            shadows.append(ctag)
    return shadows


def _pair_plan_pre_checks(worker: Any, model_tag: str, comp: Any, component: str,
                          plans: Mapping[str, Mapping[str, Any] | None],
                          geometry_tag: str | None) -> dict[str, Any]:
    """Run every statically possible check for both sides before create."""
    pre_checks: dict[str, Any] = {}
    if geometry_tag is not None:
        pre_checks["pair_geometry_existence"] = _pair_geometry_presence(comp, component, geometry_tag)
    for side, plan in plans.items():
        if plan is None:
            continue
        if plan["kind"] == "named":
            pre_checks[f"{side}_named_existence"] = _pair_named_selection_presence(
                worker, model_tag, comp, component, plan["tag"])
            shadows = _pair_named_tag_shadows(worker, model_tag, component, plan["tag"])
            if shadows is None:
                pre_checks[f"{side}_named_tag_scope"] = "not_verifiable_sibling_component_scan"
            elif shadows:
                pre_checks[f"{side}_named_tag_scope"] = (
                    f"shadowed_in_{','.join(sorted(shadows))}: the named tag also exists in another "
                    "component, and offline validation cannot prove which component Selection.named() "
                    "resolves (the pre-write gate only confirms the owning component)"
                )
            else:
                pre_checks[f"{side}_named_tag_scope"] = "unique_in_model_components"
        else:
            gtag = plan.get("geometry") or geometry_tag
            if gtag is None:
                pre_checks[f"{side}_entity_dimension_vs_geometry"] = "not_verifiable_no_geometry_context"
                continue
            if plan.get("geometry") is not None:
                _pair_geometry_presence(comp, component, str(gtag))
            geom_probe = call_probe(comp, "geom", str(gtag))
            _refuse_pair_mutation_on_probe_unknown(geom_probe, f"geometry {gtag!r} handle")
            if not geom_probe["ok"] or geom_probe["value"] is None:
                pre_checks[f"{side}_entity_dimension_vs_geometry"] = "not_verifiable_geometry_handle_unreadable"
                continue
            sdim_probe = call_probe(geom_probe["value"], "getSDim")
            _refuse_pair_mutation_on_probe_unknown(sdim_probe, f"geometry {gtag!r} getSDim()")
            sdim = sdim_probe["value"]
            if sdim_probe["ok"] and isinstance(sdim, int) and not isinstance(sdim, bool):
                if int(plan["entity_dimension"]) > int(sdim):
                    raise PreWriteRefusal(
                        "INVALID_REQUEST",
                        f"definition.{side}.entity_dimension {plan['entity_dimension']} cannot select "
                        f"{plan['entity_dimension']}-dimensional entities in geometry {gtag!r}: "
                        f"getSDim() == {sdim}",
                    )
                pre_checks[f"{side}_entity_dimension_vs_geometry"] = "validated"
            else:
                pre_checks[f"{side}_entity_dimension_vs_geometry"] = "not_verifiable_getSDim_unreadable"
    return pre_checks


def definition_pair_manage(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    args = operation_arguments(
        arguments, ("action", "path", "definition", "component", "tag"), ("action",)
    )
    action = require_string(args["action"], "action", max_length=32)
    definition = require_mapping(args.get("definition") or {}, "definition")
    reject_unknown_keys(definition, ("type", "geometry", "source", "destination"), "definition")
    if action != "create" and ("source" in definition or "destination" in definition):
        raise ExecutionContractError(
            "INVALID_REQUEST",
            "definition.source/definition.destination are only accepted for action 'create' "
            "(this layer does not rebind the selections of an existing pair)",
        )
    if action == "list":
        component = _definition_list_scope_component(args)
        container = _definition_list(worker, model_tag, component, "pair")
        abort: dict[str, Any] = {}
        rows: list[dict[str, Any]] = []
        not_executed: list[dict[str, Any]] = []
        not_read: list[str] = []
        for tag in _definition_tags(container):
            if abort:
                # A structured UNKNOWN already stopped this pass: fetching and
                # reading a later pair is another call to the possibly-busy
                # worker, so the tag is recorded unobserved instead (T21
                # read-only parent findings, 2026-11-09).
                not_read.append(tag)
                continue
            node = _call(container, "get", tag)
            fields, field_skips = _pair_report_fields(node, abort)
            not_executed.extend(field_skips)
            rows.append({
                "tag": tag,
                **fields,
                "unavailable": {
                    **_pair_type_unavailable(_pair_type_method(node)),
                    "pairName": _unavailable("pairName"),
                },
            })
        result: dict[str, Any] = {
            "action": action,
            "component": component,
            # ``pair_count``/``readback`` only ever cover the pairs actually
            # read; on a stopped pass the result carries traversal_completed=
            # false plus the not_read tags, so a partial read is never
            # reported as a completed traversal.
            "pair_count": len(rows),
            "pairs": rows,
            "readback": {"tags": [row["tag"] for row in rows]},
        }
        if abort:
            result.update(_pair_read_unknown_update(abort, not_executed, not_read=not_read))
        return result
    if action == "create":
        component = validate_tag(require_string(args.get("component"), "component"), "component")
        tag = validate_tag(args.get("tag"), "tag")
        type_id = definition.get("type")
        geometry = definition.get("geometry")
        # The two selection specs are request *shape*, so both are fully
        # validated before the first engine change (definition.coupling_manage
        # applies the same contract): a statically invalid source/destination
        # must never leave a half-configured pair behind.
        source_plan = _pair_selection_plan(definition["source"], "definition.source", component) \
            if "source" in definition else None
        destination_plan = _pair_selection_plan(definition["destination"], "definition.destination", component) \
            if "destination" in definition else None
        if geometry is not None:
            geometry = validate_tag(geometry, "definition.geometry")
        comp = _require_component(worker, model_tag, component)
        pre_checks = _pair_plan_pre_checks(
            worker, model_tag, comp, component,
            {"source": source_plan, "destination": destination_plan}, geometry,
        )
        if source_plan is None and destination_plan is None:
            pre_checks.setdefault("pair_selections_requested", "none")
        if geometry is not None:
            # The three-argument form create(<tag>,<type>,<gtag>) is declared on
            # PairList (javap) and documented on the model.pair() page; the
            # component-level two-argument overload is
            # ComponentPairList.create(String,String) (javap).
            created = _definition_create(
                worker, model_tag, component, "pair", tag, PAIR_TYPE_IDS, type_id,
                extra=(geometry,), display="pair",
                extra_position="after_type",
            )
        else:
            created = _definition_create(worker, model_tag, component, "pair", tag, PAIR_TYPE_IDS, type_id,
                                         display="pair")
        notes = [
            "the pair type vocabulary is quoted from the model.pair() page (Contact, GeneralContact, "
            "Identity, SectorSymmetry); a Pair is not a PropFeature in the verified API surface, so this "
            "layer does not accept a property block for it",
            "source/destination bindings run through Pair.source()/Pair.destination() (LocalSelection) "
            "with named()/geom()/set(), and each applied side is confirmed by reading the endpoint back "
            "off the selection itself - named() for named bindings, entities() plus the authoritative "
            "geom()/inputDimension() readbacks for explicit bindings; dim() (maximum entity dimension) "
            "is reported as endpoint state but never corroborates the input dimension, and an unreadable "
            "inputDimension() fails closed as EXECUTION_STATE_UNKNOWN; the pre_checks records state which "
            "pre-write checks ran, and anything not verifiable offline is labelled not_verifiable rather "
            "than assumed",
        ]
        if any(str(value).startswith("shadowed_in_") for value in pre_checks.values()):
            notes.append(
                "a same-tag named selection also exists in a sibling component (shadowed); the pre-write "
                "gate only proves presence in the owning component, and Selection.named()'s component "
                "resolution authority for identically tagged selections is not provable offline (see pre_checks)"
            )
        result: dict[str, Any] = {
            "action": action,
            "component": component,
            "path": created["path"],
            "tag": tag,
            "type_id": type_id,
            "type_readback": created["type_readback"],
            "geometry": geometry,
            "created": True,
            "readback": created["readback"],
            "selection": {"source": None, "destination": None},
            "pre_checks": pre_checks,
            "applied": [],
            "failed": [],
            "not_executed": [],
            "execution_state_unknown": False,
            "unavailable": {
                **created.get("type_unavailable", {}),
                "pairName": _unavailable("pairName"),
                "swap": _unavailable("swap"),
            },
            "notes": notes,
        }
        if "type_failure" in created:
            # The managed envelope derives partial_change from applied_count
            # on UNKNOWN. Only creation, not the requested type, was observed.
            result["applied"].append({"stage": "create", "path": created["path"], "tag": tag})
            result["failed"].append(created["type_failure"])
            for side, plan in (("source", source_plan), ("destination", destination_plan)):
                if plan is not None:
                    result["not_executed"].append({"stage": "selection", "side": side,
                                                   "kind": plan["kind"], "reason": "unconfirmed Pair type"})
            result.update(_status(result["applied"], result["failed"], result["not_executed"], True))
            return result
        node = resolve_path(worker, model_tag, created["path"], label="path")[1]
        # F2 (T21 independent review): once one side fails the readback/engine
        # contract, the loop must not keep dispatching further side mutations -
        # same stop-and-record envelope convention as the _g3_w13 multi-item
        # loops (break plus the remainder in not_executed).  A logical
        # readback UNKNOWN here is distinct from a Worker transport UNKNOWN,
        # which the outer dispatch fence already handles; within this one
        # operation the fence cannot intervene, so the loop itself stops.
        binding_aborted = False
        unknown_abort = False
        for side, plan in (("source", source_plan), ("destination", destination_plan)):
            if plan is None:
                continue
            if binding_aborted:
                result["not_executed"].append({
                    "stage": "selection", "side": side, "kind": plan["kind"],
                    "reason": "the earlier selection side failed; this adapter stops dispatching "
                              "further side mutations after a failure and reports the remainder here",
                })
                continue
            try:
                selection = _call(node, side)
                applied = apply_local_selection(selection, worker, model_tag, None, plan,
                                                strict_state_readback=True)
                result["selection"][side] = {
                    "kind": plan["kind"],
                    "requested": {key: value for key, value in plan.items() if key != "component"},
                    "applied": applied["applied"],
                    "engine_state": selection_state(selection, strict_unknown=True),
                }
                result["applied"].append({"stage": "selection", "side": side, "kind": plan["kind"]})
            except ExecutionContractError as exc:
                binding_aborted = True
                # The pair node already exists (pair().create() was issued), so
                # this is returned as data, never raised and never rolled back:
                # removing the pair or touching another user's node is not this
                # operation's call to make.
                entry = {"stage": "selection", "side": side, "code": exc.code, "message": str(exc),
                         "mutation_issued": True, "partial_change": True}
                # A worker failure can carry execution_state_unknown=True under a
                # different code; _worker_failure_unknown walks __cause__, so a
                # structured UNKNOWN is never recorded as a plain failure.
                unknown_execution = exc.code == "EXECUTION_STATE_UNKNOWN" or _worker_failure_unknown(exc)
                if unknown_execution:
                    entry["execution_state_unknown"] = True
                    result["execution_state_unknown"] = True
                # Fail-closed fence (T21 pair independent re-review item C +
                # additional-paths fix): any unknown-execution-state failure
                # inside this operation fences UNLESS the adapter that raised
                # positively marked the raise as a completed readback
                # observation (local provenance in _g3_common, not a class-name
                # guess and not a foreign ``details`` key).  A bare
                # EXECUTION_STATE_UNKNOWN carried by the dispatched mutation
                # itself - outcome never confirmed - fences by default.
                if ((unknown_execution
                        or exc.details.get("probe_state_unknown")
                        or _pair_transport_unknown_failure(exc))
                        and not selection_readback_completed(exc)):
                    # A transport-level UNKNOWN inside this operation - either
                    # the engine read behind the failure went UNKNOWN or the
                    # dispatched mutation itself carries the structured unknown
                    # flag (T21 parent findings 2026-11-08): probing that same
                    # side again, or reading the untouched side afterwards,
                    # would add engine calls behind a possibly-still-running
                    # call, so the unknown state is reported as data instead of
                    # re-dispatched.  A logical readback mismatch (the probe
                    # completed and contradicted the request) stays distinct and
                    # keeps its post-attempt engine-state probe below.
                    unknown_abort = True
                    entry["engine_state_after_attempt"] = {
                        "state_unknown": True,
                        "probe": exc.details.get("probe") or "mutation",
                        "reason": "the endpoint readback or the dispatched mutation itself "
                                  "returned an unknown execution state; this adapter does not "
                                  "dispatch any further engine read or write behind a structured "
                                  "UNKNOWN inside one operation",
                    }
                    result["selection"][side] = {
                        "kind": plan["kind"],
                        "requested": {key: value for key, value in plan.items() if key != "component"},
                        "engine_state": None,
                        "state_unknown": True,
                    }
                else:
                    post = call_probe(node, side)
                    if post["ok"] and post["value"] is not None:
                        # One honest engine-state read after a completed
                        # readback mismatch, but it stops at its own first
                        # structured UNKNOWN (stop_at_first_unknown) instead of
                        # probing further getters behind it; the partially
                        # observed state is still reported (T21 additional
                        # paths: a diagnostic read that went UNKNOWN used to be
                        # swallowed here and the untouched side was then probed
                        # as if nothing had happened).
                        state = selection_state(post["value"], stop_at_first_unknown=True)
                        entry["engine_state_after_attempt"] = state
                        if state.get("state_unknown") is True:
                            unknown_abort = True
                            entry["execution_state_unknown"] = True
                            result["execution_state_unknown"] = True
                    elif probe_state_unknown(post):
                        unknown_abort = True
                        entry["execution_state_unknown"] = True
                        result["execution_state_unknown"] = True
                        entry["engine_state_after_attempt"] = {
                            "state_unknown": True,
                            "probe": side,
                            "reason": f"the post-attempt {side}() read of the pair node itself "
                                      "returned an unknown execution state; no further engine read "
                                      "is dispatched behind it",
                        }
                result["failed"].append(entry)
        tail_probe_unknown = False
        for side in ("source", "destination"):
            if result["selection"][side] is None:
                plan = source_plan if side == "source" else destination_plan
                if unknown_abort or tail_probe_unknown:
                    # No engine read is dispatched behind the structured
                    # UNKNOWN; the side is reported without probing (T21
                    # unknown-tail parent findings 2026-11-08).
                    row: dict[str, Any] = {
                        "engine_state": None,
                        "state_unknown": True,
                        "probe_skipped": True,
                        "reason": "a structured EXECUTION_STATE_UNKNOWN was already recorded in "
                                  "this operation; this adapter reports the remaining side "
                                  "without dispatching further engine probes behind it",
                    }
                    if plan is not None:
                        row["kind"] = plan["kind"]
                        row["requested"] = {key: value for key, value in plan.items()
                                            if key != "component"}
                    result["selection"][side] = row
                    continue
                probe = call_probe(node, side)
                if probe_state_unknown(probe):
                    # T21 additional paths: the closing report probe is itself a
                    # dispatched engine call.  When the side getter comes back
                    # with a structured UNKNOWN, the operation cannot be reported
                    # as APPLIED (an applied write plus an unreadable endpoint is
                    # an unknown outcome), and no further probe may follow.
                    tail_probe_unknown = True
                    result["execution_state_unknown"] = True
                    error = probe["error"] or {}
                    row = {
                        "engine_state": None,
                        "state_unknown": True,
                        "probe_error": error,
                        "reason": f"the closing {side}() report probe returned an unknown execution "
                                  f"state (code {error.get('code')!r}); the engine outcome cannot be "
                                  "reported as applied and no further probe is dispatched behind it",
                    }
                    if plan is not None:
                        row["kind"] = plan["kind"]
                        row["requested"] = {key: value for key, value in plan.items()
                                            if key != "component"}
                    result["selection"][side] = row
                    result["failed"].append({
                        "stage": "selection_state_probe", "side": side,
                        "code": "EXECUTION_STATE_UNKNOWN",
                        "message": f"the closing {side}() engine-state report could not be read: the "
                                   f"dispatched {side}() getter returned an unknown execution state "
                                   f"(code {error.get('code')!r})",
                        "mutation_issued": False, "partial_change": True,
                        "execution_state_unknown": True,
                    })
                    continue
                row = _pair_side_probe(node, side, probe=probe)
                result["selection"][side] = row
                if row.get("state_unknown") is True:
                    # T21 nested-tail fix (2026-11-09): the side getter itself
                    # completed, but a nested state getter (named()/
                    # isInheriting()/entities()/dim()/geom()) dispatched on
                    # the pair's own selection came back with a structured
                    # EXECUTION_STATE_UNKNOWN.  pair().create() (and possibly a
                    # side binding) already mutated the model, so this is not
                    # the lenient read-only inspect/list shape: an applied
                    # write plus an endpoint whose nested readback went
                    # UNKNOWN is an unknown outcome.  Same semantics as the
                    # side getter itself being UNKNOWN above - no second probe
                    # is forced, the observed partial state stays reported as
                    # data, the failed row records the read-only probe
                    # (mutation_issued false) with partial_change true, the
                    # already-dispatched bindings stay as they are (no
                    # rollback), and tail_probe_unknown fences any remaining
                    # side as probe_skipped.  Ordinary optional misses
                    # (METHOD_REJECTED/API_UNSUPPORTED) never set
                    # state_unknown and keep reporting as data, not errors.
                    tail_probe_unknown = True
                    result["execution_state_unknown"] = True
                    nested_error = row.get("state_unknown_error") or {}
                    nested_probe = row.get("state_unknown_probe")
                    row["reason"] = (
                        f"the closing {side}() report probe completed, but its nested "
                        f"{nested_probe!r} state getter returned an unknown execution state "
                        f"(code {nested_error.get('code')!r}); the engine outcome cannot be "
                        "reported as applied and no further probe is dispatched behind it"
                    )
                    result["failed"].append({
                        "stage": "selection_state_probe", "side": side,
                        "code": "EXECUTION_STATE_UNKNOWN",
                        "message": f"the closing {side}() engine-state report could not be "
                                   f"completed: the {nested_probe!r} state getter dispatched on "
                                   f"the {side} selection returned an unknown execution state "
                                   f"(code {nested_error.get('code')!r})",
                        "mutation_issued": False, "partial_change": True,
                        "execution_state_unknown": True,
                    })
        if any(row["stage"] == "selection" for row in result["failed"]):
            result["notes"].append(
                "a failed selection binding after pair().create() keeps the created pair and every "
                "other user node untouched: no automatic rollback is attempted, and the engine's own "
                "post-attempt state (engine_state_after_attempt) is reported instead of the request"
            )
        if tail_probe_unknown:
            result["notes"].append(
                "a closing engine-state probe of a pair side returned a structured "
                "EXECUTION_STATE_UNKNOWN: the operation is reported as unknown rather than applied, "
                "the already-dispatched side bindings stay as they are (no rollback), and no further "
                "engine read was dispatched behind that UNKNOWN"
            )
        # pair().create() was already committed before this loop: a later
        # failure is a partial change even when the loop itself applied
        # nothing (F3, T21 independent review).  A fully applied create is
        # not a partial change, so the flag rides on the presence of failures.
        result.update(_status(result["applied"], result["failed"], result["not_executed"],
                              result["execution_state_unknown"],
                              pre_committed_mutation=bool(result["failed"])))
        return result
    if action in {"inspect", "remove"}:
        path = _definition_node_path(args)
        component, tag = _split_definition_path(path, "pair")
        if action == "remove":
            return {"action": action, **_definition_remove(worker, model_tag, component, "pair", tag,
                                                           display="pair")}
        node = resolve_path(worker, model_tag, path, label="path")[1]
        abort: dict[str, Any] = {}
        fields, not_executed = _pair_report_fields(node, abort)
        result: dict[str, Any] = {
            "action": action,
            "component": component,
            "path": path,
            "tag": tag,
            **fields,
            "unavailable": {
                **_pair_type_unavailable(_pair_type_method(node)),
                "pairName": _unavailable("pairName"),
                "hasAutoSelection": _unavailable("hasAutoSelection"),
                "manualSelection": _unavailable("manualSelection"),
                "searchMethod": _unavailable("searchMethod"),
                "searchDist": _unavailable("searchDist"),
            },
            "notes": [
                "a Pair is not a PropFeature in the verified API surface, so no property read or write is "
                "attempted for it",
                "source/destination report what Pair.source()/Pair.destination() actually hold on the "
                "engine (named()/entities()/dim() probes), not what an earlier request asked for",
            ],
        }
        if abort:
            unknown_update = _pair_read_unknown_update(abort, not_executed)
            result["notes"].extend(unknown_update.pop("notes"))
            result.update(unknown_update)
        return result
    raise ExecutionContractError("INVALID_REQUEST", "action must be one of list/create/inspect/remove")


def definition_coupling_manage(worker: Any, model_tag: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    args = operation_arguments(
        arguments, ("action", "path", "definition", "component", "tag", "geometry"), ("action",)
    )
    action = require_string(args["action"], "action", max_length=32)
    definition = require_mapping(args.get("definition") or {}, "definition")
    reject_unknown_keys(
        definition, ("type", "geometry", "properties", "selection", "readback_properties"), "definition",
    )
    if action == "list":
        component = _definition_list_scope_component(args)
        container = _definition_list(worker, model_tag, component, "cpl")
        rows = []
        for tag in _definition_tags(container):
            node = _call(container, "get", tag)
            rows.append({
                "tag": tag,
                "type_id": _node_kind(node),
                "label": call_probe(node, "label")["value"],
                "unavailable": {"type": _unavailable("type")},
            })
        return {
            "action": action,
            "component": component,
            "coupling_count": len(rows),
            "couplings": rows,
            "readback": {"tags": [row["tag"] for row in rows]},
        }
    if action == "create":
        component = validate_tag(require_string(args.get("component"), "component"), "component")
        tag = validate_tag(args.get("tag"), "tag")
        type_id = definition.get("type")
        geometry = definition.get("geometry", args.get("geometry"))
        # The selection spec is request *shape*, so it is validated before the
        # first engine change; only the engine's own readback of a well-formed
        # request is reported as data after the coupling exists.
        selection_plan: dict[str, Any] | None = None
        selection_spec = definition.get("selection")
        if selection_spec is not None:
            selection_spec = require_mapping(selection_spec, "definition.selection")
            reject_unknown_keys(selection_spec, ("kind", "tag", "entities", "property"), "definition.selection")
            selection_kind = require_string(selection_spec.get("kind"), "definition.selection.kind", max_length=32)
            if selection_kind == "named":
                selection_plan = {
                    "kind": selection_kind,
                    "tag": require_string(selection_spec.get("tag"), "definition.selection.tag", max_length=63),
                }
            elif selection_kind == "entities":
                from ._g3_common import require_entity_id_array

                selection_plan = {
                    "kind": selection_kind,
                    "entities": require_entity_id_array(selection_spec.get("entities"),
                                                        "definition.selection.entities"),
                    "dimension": require_int(selection_spec.get("property"), "definition.selection.property",
                                             minimum=0, maximum=3),
                }
            else:
                raise ExecutionContractError(
                    "INVALID_REQUEST", "definition.selection.kind must be 'named' or 'entities'"
                )
        extra: tuple[Any, ...] = tuple()
        if geometry is not None:
            extra = (validate_tag(geometry, "definition.geometry"),)
            created = _definition_create(
                worker, model_tag, component, "cpl", tag, COUPLING_TYPE_IDS, type_id, extra=extra,
                display="coupling", extra_position="after_type",
            )
        else:
            created = _definition_create(worker, model_tag, component, "cpl", tag, COUPLING_TYPE_IDS, type_id,
                                         display="coupling")
        result: dict[str, Any] = {
            "action": action,
            "component": component,
            "geometry": extra[0] if extra else None,
            "path": created["path"],
            "tag": tag,
            "type_id": type_id,
            "type_readback": created["type_readback"],
            "created": True,
            "readback": created["readback"],
            "unavailable": {"type": _unavailable("type")},
            "selection": None,
            "properties": {},
            "applied": [],
            "failed": [],
            "not_executed": [],
            "execution_state_unknown": False,
        }
        node = resolve_path(worker, model_tag, created["path"], label="path")[1]
        if selection_plan is not None:
            try:
                selection = _call(node, "selection")
                if selection_plan["kind"] == "named":
                    named_tag = selection_plan["tag"]
                    _call(selection, "named", named_tag)
                    readback = call_probe(selection, "named")
                    if not (readback["ok"] and readback["value"] == named_tag):
                        result["execution_state_unknown"] = True
                        result["failed"].append({
                            "stage": "selection", "kind": selection_plan["kind"], "requested": named_tag,
                            "readback": readback["value"] if readback["ok"] else None,
                            "error": "selection().named() readback did not confirm the requested tag",
                            "partial_change": True, "execution_state_unknown": True,
                        })
                    else:
                        result["selection"] = {"kind": selection_plan["kind"], "tag": named_tag,
                                               "readback": readback["value"]}
                        result["applied"].append({"stage": "selection", "kind": selection_plan["kind"],
                                                  "tag": named_tag, "readback": readback["value"]})
                else:
                    entities = selection_plan["entities"]
                    _call(selection, "geom", selection_plan["dimension"])
                    _call(selection, "set", list(entities))
                    got = call_probe(selection, "entities")
                    value = [int(item) for item in got["value"]] if got["ok"] and isinstance(got["value"], (list, tuple)) else None
                    if value is None or sorted(value) != sorted(entities):
                        result["execution_state_unknown"] = True
                        result["failed"].append({
                            "stage": "selection", "kind": selection_plan["kind"], "requested": entities,
                            "readback": value,
                            "error": "coupling selection entity readback does not match the requested entity list",
                            "partial_change": True, "execution_state_unknown": True,
                        })
                    else:
                        result["selection"] = {"kind": selection_plan["kind"], "entities": entities,
                                               "readback": value}
                        result["applied"].append({"stage": "selection", "kind": selection_plan["kind"],
                                                  "entities": entities, "readback": value})
            except ExecutionContractError as exc:
                result["failed"].append({"stage": "selection", "code": exc.code, "message": str(exc),
                                         "partial_change": True})
        properties = definition.get("properties")
        if properties is not None:
            payload = definition_properties(node, property_definition(properties, "definition.properties"),
                                            _engine_properties(node), label="definition.properties")
            write = _property_write(created["path"], worker, model_tag, payload)
            result["applied"].extend(write["applied"])
            result["failed"].extend(write["failed"])
            result["not_executed"].extend(write["not_executed"])
            result["properties"] = write["readback_values"]
            result["execution_state_unknown"] = result["execution_state_unknown"] or write["execution_state_unknown"]
            result["property_source"] = "engine_property_enumeration"
        result.update(_status(result["applied"], result["failed"], result["not_executed"],
                              result["execution_state_unknown"]))
        return result
    if action in {"inspect", "update", "remove"}:
        path = _definition_node_path(args)
        component, tag = _split_definition_path(path, "cpl")
        if action == "remove":
            return {"action": action, **_definition_remove(worker, model_tag, component, "cpl", tag,
                                                           display="coupling")}
        node = resolve_path(worker, model_tag, path, label="path")[1]
        if action == "inspect":
            names = definition.get("readback_properties")
            if names is not None:
                names = require_string_array(names, "definition.readback_properties")
            selection = call_probe(node, "selection")
            selected = None
            if selection["ok"]:
                selected = {
                    "named": call_probe(selection["value"], "named")["value"],
                    "dimension": call_probe(selection["value"], "dim")["value"],
                }
            return {
                "action": action,
                "component": component,
                "path": path,
                "tag": tag,
                "type_id": _node_kind(node),
                "selection": selected,
                "properties": (
                    property_read_rows(node, names, guard_optional=True, strict_unknown=True) if names else {}
                ),
                "property_names": _engine_properties(node),
                "property_source": "engine_property_enumeration",
                "unavailable": {"type": _unavailable("type")},
            }
        properties = property_definition(definition.get("properties", {}), "definition.properties")
        if not properties:
            raise ExecutionContractError("INVALID_REQUEST", "update requires definition.properties")
        payload = definition_properties(node, properties, _engine_properties(node), label="definition.properties")
        write = _property_write(path, worker, model_tag, payload)
        result = {
            "action": action,
            "component": component,
            "path": path,
            "tag": tag,
            "applied": write["applied"],
            "failed": write["failed"],
            "not_executed": write["not_executed"],
            "properties": write["readback_values"],
            "execution_state_unknown": write["execution_state_unknown"],
            "property_source": "engine_property_enumeration",
        }
        result.update(_status(write["applied"], write["failed"], write["not_executed"],
                              write["execution_state_unknown"]))
        return result
    raise ExecutionContractError("INVALID_REQUEST", "action must be one of list/create/inspect/update/remove")


# ---------------------------------------------------------------------------
# publishing table
# ---------------------------------------------------------------------------

OPERATIONS: dict[str, Callable[[Any, str, dict], dict]] = {
    "geometry.sequence_create": geometry_sequence_create,
    "geometry.inspect": geometry_inspect,
    "geometry.feature_create": geometry_feature_create,
    "geometry.feature_update": geometry_feature_update,
    "geometry.feature_remove": geometry_feature_remove,
    "geometry.workplane_create": geometry_workplane_create,
    "geometry.workplane_edit": geometry_workplane_edit,
    "geometry.array_create": geometry_array_create,
    "geometry.build": geometry_build,
    "geometry.finalize": geometry_finalize,
    "geometry.import": geometry_import,
    "geometry.measure": geometry_measure,
    "geometry.validate": geometry_validate,
    "definition.component_manage": definition_component_manage,
    "definition.coordinate_manage": definition_coordinate_manage,
    "definition.pair_manage": definition_pair_manage,
    "definition.coupling_manage": definition_coupling_manage,
}

__all__ = ["OPERATIONS"]
