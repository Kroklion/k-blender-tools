import math
from dataclasses import dataclass, field

import bpy
import bmesh

from .. import log

bl_info = {
    "name": "Auto Twist Weights",
    "author": "",
    "version": (1, 0, 0),
    "blender": (3, 0, 0),
    "location": (
        "3D View (Weight Paint Mode) > Weights > Auto Twist Weights\n"
        "(select mesh, armature and exactly 3 bones first)"
    ),
    "description": (
        "Distributes vertex weights over a set of three twist bones\n"
        "(main bone + middle twist + lower twist) so that the twist angle is\n"
        "linear along the limb and the cross-section radius stays constant\n"
        "under Linear Blend Skinning. One set per call, based on the selected\n"
        "vertices of the mesh and the 3 selected bones."
    ),
    "warning": "",
    "doc_url": "",
    "category": "Paint",
}

# ----------------------------------------------------------------------------
# Pure math / geometry (no bpy access, testable outside of Blender)
#
# Conventions:
#   t = 0 : end of the limb where the main bone keeps its weight (no twist)
#   t = 1 : end of the limb where the "lower" twist bone sits (full twist)
#   The three bones are assumed to rotate by 0, 50% and 100% of the total twist
#   (main, middle, lower), i.e. angles 0, A/2 and A.
# ----------------------------------------------------------------------------


def twist_weights(t, twist_deg=90.0):
    """Return (w_main, w_middle, w_lower) for position t in [0, 1].

    Closed-form optimum for the cross-section z = F + M*e^(iA/2) + L*e^(iA):
    - the rotation angle arg(z) is exactly linear in t (arg(z) = A * t)
    - in the center part (|psi| <= A/4) the radius |z| is constant = cos(A/4)
    - in the outer parts only two neighbouring bones are mixed
    where psi = A * (t - 0.5) and A is the total twist angle.
    """
    A = math.radians(twist_deg)
    t = max(0.0, min(1.0, t))
    psi = A * (t - 0.5)
    c, s = math.cos(A / 2), math.sin(A / 2)
    r0 = math.cos(A / 4)
    if abs(psi) <= A / 4:                 # center part: constant radius
        m = (r0 * math.cos(psi) - c) / (1.0 - c)
        d = r0 * math.sin(psi) / s
    else:                                 # outer parts: two bones only
        tn = math.tan(abs(psi))
        m = (1.0 - (c / s) * tn) / (1.0 + math.tan(A / 4) * tn)
        d = math.copysign(1.0 - m, psi)
    m = max(0.0, m)
    return (1.0 - m - d) / 2.0, m, (1.0 - m + d) / 2.0


def _sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _len(a):
    return math.sqrt(_dot(a, a))


def _mid(a, b):
    return ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2, (a[2] + b[2]) / 2)


@dataclass
class SetLayout:
    """Result of classifying the two twist bones relative to the main bone."""
    middle: int                 # index (0/1) of the middle twist bone
    lower: int                  # index (0/1) of the lower twist bone
    flip: bool                  # True: t runs from main.tail to main.head
    warnings: list = field(default_factory=list)


def classify_set(main, twist_a, twist_b,
                 off_axis_tol=0.15, length_tol=0.3, ambiguity_tol=0.05):
    """Decide which twist bone is 'middle' and which is 'lower' by geometry.

    Each bone is given as (head, tail) in world space (3-tuples).
    The middle bone is the one whose center is closer to the center of the main
    bone. The lower bone defines the t = 1 end. Raises ValueError if the layout
    is ambiguous; non-fatal deviations are returned as warnings.
    """
    head, tail = main
    axis = _sub(tail, head)
    length = _len(axis)
    if length < 1e-9:
        raise ValueError("Main bone has zero length")
    axis = (axis[0] / length, axis[1] / length, axis[2] / length)

    def info(bone):
        center = _mid(*bone)
        rel = _sub(center, head)
        along = _dot(rel, axis) / length
        perp = _len(_sub(rel, tuple(axis[i] * along * length for i in range(3))))
        return along, perp / length, _len(_sub(bone[1], bone[0])) / length

    along_a, perp_a, len_a = info(twist_a)
    along_b, perp_b, len_b = info(twist_b)

    dist_a, dist_b = abs(along_a - 0.5), abs(along_b - 0.5)
    if abs(dist_a - dist_b) < ambiguity_tol:
        raise ValueError(
            "Cannot tell middle and lower twist bone apart "
            "(both are equally far from the center of the main bone)")

    middle, lower = (0, 1) if dist_a < dist_b else (1, 0)
    along = (along_a, along_b)
    perp = (perp_a, perp_b)
    lens = (len_a, len_b)
    flip = along[lower] < 0.5

    warnings = []
    names = ("first", "second")
    for i in (0, 1):
        if perp[i] > off_axis_tol:
            warnings.append(
                f"The {names[i]} twist bone is off the main bone's axis "
                f"({perp[i]:.0%} of its length)")
        if abs(lens[i] * 3.0 - 1.0) > length_tol:
            warnings.append(
                f"The {names[i]} twist bone is {lens[i]:.0%} of the main bone's "
                f"length (expected about 33%)")
    if abs(along[middle] - 0.5) > 0.1:
        warnings.append("The middle twist bone is not centered on the main bone")
    expected_lower = 1.0 / 6.0 if flip else 5.0 / 6.0
    if abs(along[lower] - expected_lower) > 0.1:
        warnings.append("The lower twist bone is not at a third of the main bone")

    return SetLayout(middle=middle, lower=lower, flip=flip, warnings=warnings)


def position_t(point, main, flip):
    """Normalized position of a world-space point along the main bone axis."""
    head, tail = main
    axis = _sub(tail, head)
    length = _len(axis)
    t = _dot(_sub(point, head), axis) / (length * length)
    return 1.0 - t if flip else t


def redistribute_vertex_weights(weights, set_indices, deform_indices, t,
                                twist_deg=90.0, normalize_first=True):
    """Compute the new weights of the 3 set groups for one vertex.

    weights: {group_index: weight} of the vertex (all groups).
    set_indices: group indices of (main, middle, lower).
    deform_indices: indices of groups that belong to deforming bones. Only
        these compete for weight; helper groups (masks etc.) are ignored.
    Returns (new_set_weights, others_scale) or None if the other deform groups
    already take all of the weight (the vertex is then left untouched).
    others_scale != 1 means the other deform groups must be multiplied by it
    (only when normalize_first is set and the vertex was not normalized).
    """
    set_group = set(set_indices)
    others = sum(w for i, w in weights.items()
                 if i in deform_indices and i not in set_group)
    scale = 1.0
    if normalize_first:
        # Normalize all deform weights of the vertex first, so that the share
        # of the set bones is kept even if the weights did not sum up to 1
        total = others + sum(weights.get(i, 0.0) for i in set_indices)
        if total > 1e-6:
            scale = 1.0 / total
        if abs(scale - 1.0) < 1e-6:
            scale = 1.0
    free = 1.0 - others * scale
    if free <= 1e-6:
        return None
    return tuple(w * free for w in twist_weights(t, twist_deg)), scale


# ----------------------------------------------------------------------------
# Blender side
# ----------------------------------------------------------------------------

def _find_mesh_and_armature(context):
    """Resolve mesh and armature without assuming which one is active."""
    meshes = [o for o in context.selected_objects if o.type == 'MESH']
    if not meshes and context.active_object and context.active_object.type == 'MESH':
        meshes = [context.active_object]
    if len(meshes) != 1:
        return None, None, "Select exactly one mesh object"
    mesh_obj = meshes[0]

    armatures = [o for o in context.selected_objects if o.type == 'ARMATURE']
    modifier_arms = [m.object for m in mesh_obj.modifiers
                     if m.type == 'ARMATURE' and m.object]
    if len(armatures) > 1:
        # Disambiguate via the mesh's Armature modifier
        armatures = [a for a in armatures if a in modifier_arms]
    if not armatures and len(modifier_arms) == 1:
        armatures = modifier_arms
    if len(armatures) != 1:
        return None, None, "Select exactly one armature object"
    return mesh_obj, armatures[0], None


def _pick_main_bone(pose_bones):
    """Main bone = the one that is parent of the two others, else the longest."""
    for pb in pose_bones:
        others = [o for o in pose_bones if o is not pb]
        if all(o.parent is not None and o.parent.name == pb.name for o in others):
            return pb, True
    longest = max(pose_bones, key=lambda p: p.bone.length)
    return longest, False


class OBJECT_OT_auto_twist_weights(bpy.types.Operator):
    bl_idname = "object.auto_twist_weights"
    bl_label = "Auto Twist Weights"
    bl_description = (
        "Distribute weights over a set of 3 selected twist bones for the "
        "selected vertices.\n"
        "Needs: one mesh, one armature, exactly 3 selected bones "
        "(main bone + 2 twist bones) and the limb's vertices selected.\n"
        "Other vertex groups are kept; the 3 bones share the remaining weight"
    )
    bl_options = {'REGISTER', 'UNDO'}

    twist_deg: bpy.props.FloatProperty(  # pyright:ignore[reportInvalidTypeForm]
        name="Max Twist",
        description="Total twist angle in degrees the weights are optimized for",
        default=90.0,
        min=1.0,
        max=170.0,
    )

    normalize_first: bpy.props.BoolProperty(  # pyright:ignore[reportInvalidTypeForm]
        name="Normalize Deform Weights",
        description=(
            "Normalize the deform weights of each affected vertex first "
            "(like Normalize All), so the share of the twist bones is kept "
            "even if the existing weights do not sum up to 1"
        ),
        default=True,
    )

    @classmethod
    def poll(cls, context):
        if any(o.type == 'MESH' for o in context.selected_objects):
            return True
        obj = context.active_object
        return obj is not None and obj.type == 'MESH'

    def execute(self, context):
        mesh_obj, arm_obj, error = _find_mesh_and_armature(context)
        if error:
            self.report({'ERROR'}, error)
            return {'CANCELLED'}

        selected = [pb for pb in arm_obj.pose.bones
                    if (pb if hasattr(pb, "select") else pb.bone).select]
        if len(selected) != 3:
            self.report({'ERROR'},
                        f"Select exactly 3 bones (found {len(selected)})")
            return {'CANCELLED'}

        main_pb, by_parent = _pick_main_bone(selected)
        if not by_parent:
            log.warning("Main bone not determined by parenting, using the longest")
            self.report({'WARNING'},
                        f"Twist bones are not children of '{main_pb.name}', "
                        "using the longest bone as main bone")
        twist_pbs = [pb for pb in selected if pb is not main_pb]

        def world_bone(pb):
            # Rest-pose data (head_local/tail_local) and the base mesh
            # coordinates are used, so the current pose of the armature does
            # not influence the result and does not need to be reset.
            mw = arm_obj.matrix_world
            return (tuple(mw @ pb.bone.head_local),
                    tuple(mw @ pb.bone.tail_local))

        main_geo = world_bone(main_pb)
        try:
            layout = classify_set(main_geo, *[world_bone(p) for p in twist_pbs])
        except ValueError as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
        for w in layout.warnings:
            self.report({'WARNING'}, w)

        middle_pb = twist_pbs[layout.middle]
        lower_pb = twist_pbs[layout.lower]
        ordered = (main_pb, middle_pb, lower_pb)

        # Vertex groups named like the bones; create missing ones
        group_indices = []
        for pb in ordered:
            vg = mesh_obj.vertex_groups.get(pb.name)
            if vg is None:
                vg = mesh_obj.vertex_groups.new(name=pb.name)
                log.info(f"Created vertex group '{pb.name}'")
            group_indices.append(vg.index)
        set_indices = set(group_indices)

        # Only groups of deforming bones compete for weight; helper groups
        # (masks, shape key groups etc.) must not use up the free weight
        deform_indices = set()
        for vg in mesh_obj.vertex_groups:
            bone = arm_obj.data.bones.get(vg.name)
            if bone is not None and bone.use_deform:
                deform_indices.add(vg.index)

        # Work on a bmesh so that it behaves the same in Edit and Object mode
        in_edit_mode = mesh_obj.mode == 'EDIT'
        count = skipped = normalized = off_sum = 0
        if in_edit_mode:
            bm = bmesh.from_edit_mesh(mesh_obj.data)
        else:
            bm = bmesh.new()
            bm.from_mesh(mesh_obj.data)
        try:
            deform = bm.verts.layers.deform.verify()
            mw = mesh_obj.matrix_world
            for v in bm.verts:
                if not v.select or v.hide:
                    continue
                weights = v[deform]
                t = position_t(tuple(mw @ v.co), main_geo, layout.flip)
                result = redistribute_vertex_weights(
                    dict(weights.items()), group_indices, deform_indices, t,
                    self.twist_deg, self.normalize_first)
                if result is None:
                    # Other deform groups take all weight: leave vertex as is
                    skipped += 1
                    continue
                new_set, others_scale = result
                if others_scale != 1.0:
                    for idx in list(weights.keys()):
                        if idx in deform_indices and idx not in set_indices:
                            weights[idx] = weights[idx] * others_scale
                    normalized += 1
                for idx, w in zip(group_indices, new_set):
                    if w > 1e-6:
                        weights[idx] = w
                    elif idx in weights:
                        del weights[idx]
                count += 1
                if abs(sum(w for i, w in weights.items()
                           if i in deform_indices) - 1.0) > 1e-3:
                    off_sum += 1

            if count == 0:
                if skipped:
                    self.report({'ERROR'},
                                f"{skipped} selected vertices skipped: other "
                                "deform groups already take all of their weight")
                else:
                    self.report({'ERROR'}, "No selected vertices on the mesh")
                return {'CANCELLED'}

            if in_edit_mode:
                bmesh.update_edit_mesh(mesh_obj.data, loop_triangles=False,
                                       destructive=False)
            else:
                bm.to_mesh(mesh_obj.data)
                mesh_obj.data.update()
        finally:
            if not in_edit_mode:
                bm.free()

        end = "tail" if not layout.flip else "head"
        self.report(
            {'INFO'},
            f"{count} vertices: main '{main_pb.name}', middle '{middle_pb.name}', "
            f"lower '{lower_pb.name}' (full twist at the main bone's {end})")
        if normalized:
            self.report({'INFO'},
                        f"{normalized} vertices had non-normalized deform "
                        "weights and were normalized")
        if skipped:
            self.report({'WARNING'},
                        f"{skipped} selected vertices skipped: other deform "
                        "groups already take all of their weight")
        if off_sum:
            self.report({'WARNING'},
                        f"{off_sum} vertices do not have a deform weight sum "
                        "of 1 afterwards")
        return {'FINISHED'}


def menu_func(self, context):
    self.layout.operator(OBJECT_OT_auto_twist_weights.bl_idname)


def register():
    bpy.utils.register_class(OBJECT_OT_auto_twist_weights)
    bpy.types.VIEW3D_MT_paint_weight.append(menu_func)


def unregister():
    bpy.types.VIEW3D_MT_paint_weight.remove(menu_func)
    bpy.utils.unregister_class(OBJECT_OT_auto_twist_weights)
