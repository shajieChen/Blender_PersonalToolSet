bl_info = {
    "name": "Humanoid Retarget v1.8.2",
    "author": "Blender Plugin",
    "version": (1, 8, 2),
    "blender": (4, 2, 0),
    "location": "View3D > Sidebar > 重定向",
    "description": "导入带动画的模型，自动绑定或映射到另一个人形，再导出",
    "category": "Animation",
}

import json
import os

import bpy
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, FloatProperty, FloatVectorProperty, IntProperty, PointerProperty, StringProperty
from bpy.types import Operator, Panel, PropertyGroup, UIList

from .environment import EnvironmentError, load_environment, save_environment
from .mapping import PresetError, build_pairs, list_preset_names, load_preset, merge_preset, safe_preset_name, save_preset
from .pipeline import (
    PipelineError,
    apply_stand_layout,
    export_apose,
    export_apose_animations,
    export_armature,
    initial_filepath,
    load_source,
    load_target_and_retarget,
    retarget_existing,
    retarget_selected_meshes,
    set_armature_bones_visible,
    set_bone_sphere_display,
)
from .retarget import (
    RetargetError,
    RetargetOptions,
    capture_reference,
    collect_actions,
    preview_source_and_target,
    target_action_for_source_clip,
)
from .foot_ik import FootIKSettings
from .joint_limits import (
    AxisAngleLimit,
    BoneAngleLimits,
    JointLimitSettings,
    LimitType,
    provisional_arm_joint_limits,
)
from .soft_repulsion import SoftRepulsionSettings
from .gizmos import register_draw, unregister_draw



def _recall_filepath(context, attr):
    stored = ""
    addon = bpy.context.preferences.addons.get(__package__)
    if addon is not None:
        stored = getattr(addon.preferences, attr, "") or ""
    if not stored:
        stored = getattr(context.scene.hr_settings, attr, "") or ""
    return initial_filepath(stored)


def _remember_filepath(context, attr, path):
    if not path:
        return
    settings = context.scene.hr_settings
    if hasattr(settings, attr):
        setattr(settings, attr, path)
    addon = bpy.context.preferences.addons.get(__package__)
    if addon is not None and hasattr(addon.preferences, attr):
        setattr(addon.preferences, attr, path)


def _environment_data(settings):
    return {
        "enabled": bool(settings.environment_enabled),
        "shading": settings.environment_shading,
        "studio_intensity": float(settings.environment_studio_intensity),
        "world_strength": float(settings.environment_world_strength),
        "world_color": tuple(float(v) for v in settings.environment_world_color),
        "exposure": float(settings.environment_exposure),
    }


def _set_environment_data(settings, data):
    settings.environment_shading = data["shading"]
    settings.environment_studio_intensity = data["studio_intensity"]
    settings.environment_world_strength = data["world_strength"]
    settings.environment_world_color = data["world_color"]
    settings.environment_exposure = data["exposure"]
    settings.environment_enabled = bool(data["enabled"])


def _apply_environment(settings, context=None):
    """Apply the Settings environment to the world and every 3D viewport."""
    if not settings.environment_enabled:
        return
    ctx = context or bpy.context
    scene = getattr(ctx, "scene", None) or bpy.context.scene
    if scene is None:
        return
    world = scene.world
    if world is None:
        world = bpy.data.worlds.new("World")
        scene.world = world
    if world.use_nodes and world.node_tree is not None:
        background = next(
            (node for node in world.node_tree.nodes if node.type == "BACKGROUND"),
            None,
        )
        if background is not None:
            background.inputs["Color"].default_value = tuple(
                settings.environment_world_color
            )
            background.inputs["Strength"].default_value = float(
                settings.environment_world_strength
            )
    scene.view_settings.exposure = float(settings.environment_exposure)
    screen = getattr(ctx, "screen", None) or getattr(bpy.context, "screen", None)
    if screen is None:
        return
    for area in screen.areas:
        if area.type != "VIEW_3D":
            continue
        shading = area.spaces.active.shading
        try:
            if settings.environment_shading == "TEXTURE":
                shading.type = "SOLID"
                shading.color_type = "TEXTURE"
            elif settings.environment_shading == "RENDERED":
                shading.type = "RENDERED"
            else:
                shading.type = "MATERIAL"
                shading.light = "STUDIO"
                shading.studiolight_intensity = float(
                    settings.environment_studio_intensity
                )
        except (AttributeError, TypeError, ValueError):
            pass
        area.tag_redraw()


def _on_environment_changed(self, context):
    _apply_environment(self, context)


def _remember_environment_path(context, path):
    if not path:
        return
    context.scene.hr_settings.environment_path = path
    addon = bpy.context.preferences.addons.get(__package__)
    if addon is not None and hasattr(addon.preferences, "last_environment_path"):
        addon.preferences.last_environment_path = path


def _recall_environment_path(context):
    addon = bpy.context.preferences.addons.get(__package__)
    if addon is not None:
        stored = getattr(addon.preferences, "last_environment_path", "") or ""
        if stored:
            return stored
    settings = getattr(context.scene, "hr_settings", None)
    return (settings.environment_path or "") if settings is not None else ""


def _armature_poll(_settings, obj):
    return obj.type == "ARMATURE"


def _source_action_items(self, _context):
    items = []
    if self.source and self.source.type == "ARMATURE":
        for action in collect_actions(self.source):
            label = action.name if len(action.name) <= 48 else action.name[:45] + "..."
            items.append((action.name, label, action.name))
    if not items:
        items = [("NONE", "无动画", "导入后来源上的动画会列在这里")]
    _source_action_items.cache = items
    return _source_action_items.cache


def _preview_selected_action(settings, context, jump):
    source = settings.source
    if source is None or settings.source_action in {"", "NONE"}:
        return None
    action = bpy.data.actions.get(settings.source_action)
    if action is None:
        return None
    preview_source_and_target(source, settings.target, action, context.scene, jump=jump)
    source.select_set(True)
    if context.view_layer is not None:
        context.view_layer.objects.active = source
    return action


def _on_source_changed(self, context):
    actions = collect_actions(self.source) if self.source and self.source.type == "ARMATURE" else []
    names = [action.name for action in actions]
    if self.source_action not in names:
        self.source_action = names[0] if names else "NONE"
    else:
        _on_source_action_changed(self, context)
    set_bone_sphere_display(self.source, self.show_bone_spheres)
    _apply_current_stand(self)


def _current_stand(settings):
    try:
        return settings.stand_layout
    except AttributeError:
        return "SIDE"


def _apply_current_stand(settings):
    apply_stand_layout(settings.source, settings.target, _current_stand(settings))


def _on_target_changed(self, _context):
    _apply_current_stand(self)


def _on_stand_layout(self, _context):
    _apply_current_stand(self)


_Y0_FLOOR_NAME = "HR_Y0_Floor"


def _sync_y0_floor(scene, visible):
    """Show or hide a gray square on the horizontal ground. It stays hidden until requested."""
    floor = bpy.data.objects.get(_Y0_FLOOR_NAME)
    if floor is None and not visible:
        return
    if floor is None:
        floor = bpy.data.objects.new(_Y0_FLOOR_NAME, bpy.data.meshes.new(_Y0_FLOOR_NAME))
        floor.hide_render = True
        for axis in range(3):
            floor.lock_location[axis] = True
            floor.lock_rotation[axis] = True
            floor.lock_scale[axis] = True
    size = 5.0
    mesh = floor.data
    mesh.clear_geometry()
    mesh.from_pydata(
        [(-size, -size, 0.0), (size, -size, 0.0), (size, size, 0.0), (-size, size, 0.0)],
        [],
        [(0, 1, 2, 3)],
    )
    mesh.update()
    gray = (0.45, 0.45, 0.45, 1.0)
    material = bpy.data.materials.get(_Y0_FLOOR_NAME)
    if material is None:
        material = bpy.data.materials.new(_Y0_FLOOR_NAME)
    material.diffuse_color = gray
    if mesh.materials:
        mesh.materials[0] = material
    else:
        mesh.materials.append(material)
    floor.color = gray
    floor.display_type = "SOLID"
    floor.show_wire = False
    floor.show_in_front = False
    if floor.name not in scene.collection.objects:
        scene.collection.objects.link(floor)
    floor.hide_viewport = not visible
    floor.hide_set(not visible)


def _on_show_y0_floor(self, context):
    scene = bpy.context.scene if context is None else context.scene
    _sync_y0_floor(scene, self.show_y0_floor)


def _on_show_spheres(self, _context):
    set_bone_sphere_display(self.source, self.show_bone_spheres)


def _on_show_bones(self, _context):
    _apply_saved_view_now()


def _on_draw_gizmos(self, context):
    screen = getattr(context, "screen", None)
    if screen is None:
        return
    for area in screen.areas:
        if area.type == "VIEW_3D":
            area.tag_redraw()


_on_draw_labels = _on_draw_gizmos


def _on_source_action_changed(self, context):
    try:
        _preview_selected_action(self, context, jump=True)
    except RetargetError as exc:
        if context.screen and context.screen.is_animation_playing:
            bpy.ops.screen.animation_cancel(restore_frame=False)
        _set_status(context, str(exc))


def _pairs_from_settings(settings):
    pairs = []
    for item in settings.mappings:
        if item.role and item.source_bone and item.target_bone:
            pairs.append((item.role, item.source_bone, item.target_bone))
    return pairs or None


def _fill_mapping(settings, pairs):
    settings.mappings.clear()
    for role, source_name, target_name in pairs:
        item = settings.mappings.add()
        item.role = role
        item.source_bone = source_name
        item.target_bone = target_name
    settings.mapping_index = 0


def _options_from_settings(settings, use_mapping=True):
    data = None
    if settings.reference_json:
        try:
            data = json.loads(settings.reference_json)
        except json.JSONDecodeError:
            data = None
    return RetargetOptions(
        pairs=_pairs_from_settings(settings) if use_mapping else None,
        reference=settings.reference_pose,
        reference_data=data,
        root_motion=settings.root_motion,
        foot_ik=settings.use_foot_ik,
        hand_ik=settings.use_hand_ik,
        standard_skeleton=settings.standard_skeleton,
        foot_ik_settings=FootIKSettings(
            floor_enabled=settings.foot_floor_enabled,
            floor_alpha=settings.foot_floor_alpha,
            maintain_height_offset=settings.foot_maintain_height_offset,
            falloff_start_m=settings.foot_falloff_start_m,
            falloff_distance_m=settings.foot_falloff_distance_m,
            pelvis_floor_weight=settings.foot_pelvis_floor_weight,
            source_crotch_offset_m=settings.foot_source_crotch_offset_m,
            target_crotch_offset_m=settings.foot_target_crotch_offset_m,
            planting_enabled=settings.foot_planting_enabled,
            speed_threshold_mps=settings.foot_speed_threshold_mps,
            stiffness=settings.foot_stiffness,
            critical_damping=settings.foot_critical_damping,
            contact_window_s=settings.foot_contact_window_s,
            contact_height_tolerance_m=settings.foot_contact_height_tolerance_m,
            contact_minimum_tolerance_m=settings.foot_contact_minimum_tolerance_m,
            floor_height_m=settings.foot_floor_height_m,
            pelvis_ik_mode=settings.foot_pelvis_ik_mode,
            pelvis_ik_alpha=settings.foot_pelvis_ik_alpha,
            pelvis_ik_horizontal=settings.foot_pelvis_ik_horizontal,
            pelvis_ik_vertical=settings.foot_pelvis_ik_vertical,
            pelvis_ik_iterations=settings.foot_pelvis_ik_iterations,
            pelvis_ik_pose_weight=settings.foot_pelvis_ik_pose_weight,
            pelvis_ik_rotation=settings.foot_pelvis_ik_rotation,
        ),
        soft_repulsion=settings.use_soft_repulsion,
        soft_repulsion_settings=(
            SoftRepulsionSettings(
                enabled=True,
                minimum_distance_m=settings.soft_minimum_distance_m,
                maximum_distance_m=settings.soft_maximum_distance_m,
                coefficient=settings.soft_coefficient,
                inverted=settings.soft_inverted,
                torso_radius_m=settings.soft_torso_radius_m,
                hand_radius_m=settings.soft_hand_radius_m,
                forearm_radius_m=settings.soft_forearm_radius_m,
            )
            if settings.use_soft_repulsion else None
        ),
        joint_limits=settings.use_joint_limits,
        joint_limit_settings=(
            JointLimitSettings(
                enabled=True,
                iterations=settings.joint_iterations,
                max_angle_degrees=settings.joint_max_angle_degrees,
                bones=tuple(
                    BoneAngleLimits(
                        role=item.role,
                        x=AxisAngleLimit(
                            LimitType(item.x_type), item.min_x, item.max_x
                        ),
                        y=AxisAngleLimit(
                            LimitType(item.y_type), item.min_y, item.max_y
                        ),
                        z=AxisAngleLimit(
                            LimitType(item.z_type), item.min_z, item.max_z
                        ),
                        rotation_stiffness=item.rotation_stiffness,
                    )
                    for item in settings.joint_limit_bones
                ),
            )
            if settings.use_joint_limits else None
        ),
    )


def _remember_generated_pairs(settings, options, had_mapping):
    if not had_mapping and options.resolved_pairs:
        _fill_mapping(settings, options.resolved_pairs)
        return
    resolved = {role: (source_name, target_name) for role, source_name, target_name in options.resolved_pairs or []}
    for item in settings.mappings:
        if item.role in {"chest", "neck", "head"} and item.role in resolved:
            item.source_bone, item.target_bone = resolved[item.role]


def _set_status(context, text, level="INFO"):
    context.scene.hr_settings.status = text
    print("[HumanoidRetarget]\n" + text)
    return level


class HRMapItem(PropertyGroup):
    role: StringProperty(name="部位")
    source_bone: StringProperty(name="来源骨骼")
    target_bone: StringProperty(name="目标骨骼")


class HR_UL_mappings(UIList):
    bl_idname = "HR_UL_mappings"

    def draw_item(self, context, layout, data, item, icon, active_data, active_propname, index):
        row = layout.row(align=True)
        row.label(text=item.role)
        settings = context.scene.hr_settings
        if settings.source and settings.source.type == "ARMATURE":
            row.prop_search(item, "source_bone", settings.source.data, "bones", text="")
        else:
            row.prop(item, "source_bone", text="")
        if settings.target and settings.target.type == "ARMATURE":
            row.prop_search(item, "target_bone", settings.target.data, "bones", text="")
        else:
            row.prop(item, "target_bone", text="")


_LIMIT_ITEMS = (
    ("FREE", "Free", "不限制"),
    ("LIMITED", "Limited", "按 PBIK 范围分支处理"),
    ("LOCKED", "Locked", "按 PBIK 锁定组合处理"),
)


class HRJointLimitItem(PropertyGroup):
    role: StringProperty(name="骨骼 role", default="forearm_l")
    x_type: EnumProperty(name="X", items=_LIMIT_ITEMS, default="FREE")
    y_type: EnumProperty(name="Y", items=_LIMIT_ITEMS, default="FREE")
    z_type: EnumProperty(name="Z", items=_LIMIT_ITEMS, default="FREE")
    min_x: FloatProperty(name="X 最小（度）", default=0.0)
    max_x: FloatProperty(name="X 最大（度）", default=0.0)
    min_y: FloatProperty(name="Y 最小（度）", default=0.0)
    max_y: FloatProperty(name="Y 最大（度）", default=0.0)
    min_z: FloatProperty(name="Z 最小（度）", default=0.0)
    max_z: FloatProperty(name="Z 最大（度）", default=0.0)
    rotation_stiffness: FloatProperty(
        name="旋转刚度", default=0.0, min=0.0, max=1.0
    )


def _fill_joint_limit_bones(settings, bones):
    settings.joint_limit_bones.clear()
    for bone in bones:
        item = settings.joint_limit_bones.add()
        item.role = bone.role
        item.x_type = bone.x.kind.value
        item.y_type = bone.y.kind.value
        item.z_type = bone.z.kind.value
        item.min_x = bone.x.minimum
        item.max_x = bone.x.maximum
        item.min_y = bone.y.minimum
        item.max_y = bone.y.maximum
        item.min_z = bone.z.minimum
        item.max_z = bone.z.maximum
        item.rotation_stiffness = bone.rotation_stiffness


def _joint_limit_ui_ineffective(settings):
    items = settings.joint_limit_bones
    if len(items) == 0:
        return True
    return all(
        item.x_type == "FREE"
        and item.y_type == "FREE"
        and item.z_type == "FREE"
        for item in items
    )


def _on_use_joint_limits_changed(self, context):
    if self.use_joint_limits and _joint_limit_ui_ineffective(self):
        _fill_joint_limit_bones(self, provisional_arm_joint_limits())


def _ensure_default_joint_limits(settings):
    """Seed shoulder/forearm limits when the channel is on but UI has no effective rows."""
    if settings.use_joint_limits and _joint_limit_ui_ineffective(settings):
        _fill_joint_limit_bones(settings, provisional_arm_joint_limits())


def _sync_joint_limits_from_options(settings, options):
    if not options.joint_limits or options.joint_limit_settings is None:
        return
    bones = options.joint_limit_settings.bones
    if bones:
        _fill_joint_limit_bones(settings, bones)


class HR_OT_add_joint_limit(Operator):
    bl_idname = "hr.add_joint_limit"
    bl_label = "填充默认肩肘限"
    bl_description = "写入锁骨 FIXED + 前臂铰链（导入/重定向前臂铰链轴会按 rest 再检测）"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        _fill_joint_limit_bones(
            context.scene.hr_settings, provisional_arm_joint_limits()
        )
        return {"FINISHED"}


class HR_OT_remove_joint_limit(Operator):
    bl_idname = "hr.remove_joint_limit"
    bl_label = "删除关节限"
    bl_options = {"REGISTER", "UNDO"}
    index: IntProperty(default=-1)

    def execute(self, context):
        items = context.scene.hr_settings.joint_limit_bones
        if 0 <= self.index < len(items):
            items.remove(self.index)
        return {"FINISHED"}


_PRESET_ENUM_ITEMS = [("__none__", "（还没有预设）", "先保存一份映射")]


def _preset_enum_items(self, context):
    """Dropdown entries are the preset files on disk, not a built-in default name."""
    names = list_preset_names()
    if names:
        items = [(name, name, "已保存的映射预设") for name in names]
    else:
        items = [("__none__", "（还没有预设）", "先保存一份映射")]
    _PRESET_ENUM_ITEMS[:] = items
    return _PRESET_ENUM_ITEMS


class HRSettings(PropertyGroup):
    source: PointerProperty(name="动画来源", type=bpy.types.Object, poll=_armature_poll, update=_on_source_changed)
    source_action: EnumProperty(
        name="动画",
        description="选择要预览的来源动画",
        items=_source_action_items,
        update=_on_source_action_changed,
    )
    target: PointerProperty(name="目标角色", type=bpy.types.Object, poll=_armature_poll, update=_on_target_changed)
    show_y0_floor: BoolProperty(
        name="显示地板",
        description="在水平地面上放一块灰色方片，用来对照角色高度。默认关闭",
        default=False,
        update=_on_show_y0_floor,
    )
    stand_layout: EnumProperty(
        name="站位",
        description="来源和目标在场景里的站位。默认来源在原点左侧，目标在右侧",
        items=(
            ("SIDE", "原点左右", "来源站在原点左侧，目标站在右侧"),
            ("SWAP", "左右对调", "目标站在左侧，来源站在右侧"),
            ("OVERLAP", "重叠原点", "两边都站在原点，用来对照骨骼是否重合"),
            ("SOURCE_ORIGIN", "来源在原点", "动画来源留在原点，目标站到右侧"),
            ("TARGET_ORIGIN", "目标在原点", "重定向目标留在原点，来源站到左侧"),
            ("DEPTH", "原点前后", "来源站在原点前方，目标站在后方"),
        ),
        default="SIDE",
        update=_on_stand_layout,
    )
    standard_skeleton: EnumProperty(
        name="标准人形骨架",
        description="选择重定向使用的中间标准。默认仍是来源直接映射到目标",
        items=(
            ("RIGIFY_HUMAN_METARIG", "Rigify human metarig", "用 Rigify 的完整 Human metarig 作为中间骨架"),
            ("DIRECT", "当前直接映射", "不创建中间骨架，来源直接映射到目标"),
        ),
        default="DIRECT",
    )
    status: StringProperty(name="状态", default="先导入带动画的模型，再导入要接收动作的角色。")
    mappings: CollectionProperty(type=HRMapItem)
    mapping_index: IntProperty(default=0)
    preset_name: EnumProperty(
        name="预设",
        description="选择已经保存的映射。保存时另起名字，之后会出现在这个下拉框里",
        items=_preset_enum_items,
    )
    reference_pose: EnumProperty(
        name="参考姿势",
        items=(
            ("REST", "Rest", "以绑定姿势为零点"),
            ("CURRENT", "当前姿势", "以两边当前姿势为零点，用来对齐 T-Pose 和 A-Pose"),
        ),
        default="REST",
    )
    reference_json: StringProperty(name="参考姿势数据", default="")
    root_motion: EnumProperty(
        name="根运动",
        items=(
            ("KEEP", "保留位移", "保留髋部的水平移动"),
            ("IN_PLACE", "原地", "去掉水平移动，保留上下起伏"),
        ),
        default="KEEP",
    )
    use_foot_ik: BoolProperty(name="脚 IK", description="按来源链比例生成脚部落点，支持接地、植步和骨盆协调", default=True)
    use_hand_ik: BoolProperty(name="手 IK", description="按来源链伸展比例生成手部落点，身体仍用 FK", default=False)
    foot_floor_enabled: BoolProperty(name="地面约束", description="脚 IK 开启时把脚部目标高度钳制到地面附近", default=True)
    foot_floor_alpha: FloatProperty(name="地面强度", description="地面约束的混合权重", default=1.0, min=0.0, max=1.0)
    foot_maintain_height_offset: FloatProperty(name="保留参考脚高", description="保留来源与目标在参考姿势下的脚部高度差", default=1.0, min=0.0, max=1.0)
    foot_falloff_start_m: FloatProperty(name="衰减起点", description="低于此高度（米）时脚部目标被完全拉向地面", default=0.08, min=0.0, unit="LENGTH")
    foot_falloff_distance_m: FloatProperty(name="衰减距离", description="从起点向上渐变到此距离（米）后约束关闭", default=0.20, min=0.0, unit="LENGTH")
    foot_pelvis_floor_weight: FloatProperty(name="髋部地面权重", description="髋部高度按蹲姿比例映射的强度", default=1.0, min=0.0, max=1.0)
    foot_planting_enabled: BoolProperty(name="速度植步", description="接触地面且速度低的帧钉住脚部目标，减少脚滑", default=True)
    foot_speed_threshold_mps: FloatProperty(name="植步速度阈值", description="低于此水平速度（米/秒）视为触地", default=0.15, min=0.0)
    foot_stiffness: FloatProperty(name="弹簧刚度", description="植步解除后目标回位的弹簧刚度", default=250.0, min=0.0)
    foot_critical_damping: FloatProperty(name="临界阻尼", description="植步弹簧阻尼比，1.0 为临界阻尼", default=1.0, min=0.0, max=1.0)
    foot_contact_window_s: FloatProperty(name="接触窗口", description="判定局部最低点的时间窗口（秒）", default=0.08, min=0.0)
    foot_contact_height_tolerance_m: FloatProperty(name="接触高度容差", description="脚部低于参考高度加此容差（米）才算接触", default=0.02, min=0.0, unit="LENGTH")
    foot_contact_minimum_tolerance_m: FloatProperty(name="最低点容差", description="窗口内高于局部最低点超过此值（米）不算接触", default=0.01, min=0.0, unit="LENGTH")
    foot_floor_height_m: FloatProperty(name="地面高度", description="世界空间地面平面的高度（米）", default=0.0, unit="LENGTH")
    foot_source_crotch_offset_m: FloatProperty(name="来源胯部偏移", description="髋部到胯部参考点的垂直偏移（米）", default=0.0, unit="LENGTH")
    foot_target_crotch_offset_m: FloatProperty(name="目标胯部偏移", description="目标髋部到胯部参考点的垂直偏移（米）", default=0.0, unit="LENGTH")
    foot_pelvis_ik_mode: EnumProperty(
        name="骨盆协调",
        items=(
            ("PRE_PULL", "目标预补偿", "按双脚目标预补偿骨盆，再共同满足腿长约束"),
            ("PIN_INPUT", "固定骨盆", "保持输入骨盆位置，只求解各条腿"),
            ("FREE", "自由调整", "不做质心预补偿，仅按腿长约束调整骨盆"),
        ),
        default="PRE_PULL",
    )
    foot_pelvis_ik_alpha: FloatProperty(name="骨盆补偿强度", description="骨盆协调结果的混合权重", default=1.0, min=0.0, max=1.0)
    foot_pelvis_ik_horizontal: FloatProperty(name="水平调整", description="骨盆在角色水平面内的移动权重", default=1.0, min=0.0, max=1.0)
    foot_pelvis_ik_vertical: FloatProperty(name="垂直调整", description="骨盆沿世界竖直方向的移动权重", default=1.0, min=0.0, max=1.0)
    foot_pelvis_ik_iterations: IntProperty(name="协调迭代次数", description="双腿可达范围的共同修正次数", default=20, min=0, max=100)
    foot_pelvis_ik_pose_weight: FloatProperty(name="保留来源伸展", description="根据来源动作和目标骨长减少额外的腿部挤折", default=1.0, min=0.0, max=1.0)
    foot_pelvis_ik_rotation: FloatProperty(name="骨盆姿态调整", description="腿部约束对骨盆朝向的影响权重，0 为固定朝向", default=1.0, min=0.0, max=1.0)
    use_soft_repulsion: BoolProperty(
        name="软斥力", description="手臂目标被躯干胶囊软推离开，减少手部穿入身体", default=False,
    )
    soft_minimum_distance_m: FloatProperty(name="完全作用距离（米）", description="低于此距离时软推达到最大强度", default=0.10, min=0.0)
    soft_maximum_distance_m: FloatProperty(name="作用结束距离（米）", description="超过此距离后软推完全关闭", default=0.20, min=0.0)
    soft_coefficient: FloatProperty(name="斥力系数", description="软推力场强度", default=64.0, min=0.0)
    soft_inverted: BoolProperty(name="反转力场", description="把斥力改为吸力（一般保持关闭）", default=False)
    soft_torso_radius_m: FloatProperty(name="躯干半径（米）", description="躯干胶囊代理半径", default=0.15, min=0.0)
    soft_hand_radius_m: FloatProperty(name="手部代理半径（米）", description="手部球代理半径", default=0.025, min=0.0)
    soft_forearm_radius_m: FloatProperty(name="前臂代理半径（米）", description="前臂球代理半径", default=0.035, min=0.0)
    use_joint_limits: BoolProperty(
        name="关节角度限",
        description="按 PBIK 语义限制肩肘等关节的旋转范围，防关节反转；导入目标并重定向时同样生效",
        default=False,
        update=_on_use_joint_limits_changed,
    )
    joint_iterations: IntProperty(name="求解轮数", description="限位与两骨求解的交替轮数", default=20, min=0, max=1000)
    joint_max_angle_degrees: FloatProperty(name="单轮增量上限（度）", description="每轮旋转修正的最大角度增量", default=30.0, min=0.0, max=45.0)
    joint_limit_bones: CollectionProperty(type=HRJointLimitItem)
    export_format: EnumProperty(
        name="格式",
        items=(
            ("GLB", "glTF", "导出单个 .glb"),
            ("FBX", "FBX", "导出 .fbx"),
        ),
        default="GLB",
    )
    automatic_bone_orientation: BoolProperty(
        name="FBX 自动骨骼朝向",
        description="Mixamo 下载的 FBX 建议打开。游戏提取的骨架如果已经朝向正确，保持关闭",
        default=False,
    )
    last_source_path: StringProperty(name="上次动画来源", subtype="FILE_PATH")
    last_target_path: StringProperty(name="上次目标模型", subtype="FILE_PATH")
    draw_bone_gizmos: BoolProperty(
        name="绘制骨骼 Gizmo",
        description="在关节上画标记，并沿着身体关节连线。不使用 Blender 默认的八面体骨骼",
        default=True,
        update=_on_draw_gizmos,
    )
    show_gizmo_labels: BoolProperty(
        name="显示标准骨骼名",
        description="在每个关节旁显示标准人形骨架名（UE 风格）及该骨架自身的骨骼名",
        default=False,
        update=_on_draw_labels,
    )
    show_bones: BoolProperty(
        name="显示骨骼",
        description="显示导入模型的骨骼。关闭后只保留网格，避免骨骼挡住角色",
        default=False,
        update=_on_show_bones,
    )
    show_bone_spheres: BoolProperty(
        name="显示骨骼球体",
        description="显示导入骨架上的球体骨形和碰撞球。导入后默认关闭",
        default=False,
        update=_on_show_spheres,
    )
    environment_enabled: BoolProperty(
        name="环境调整",
        description="调整整个环境的亮度：世界背景、曝光和每个 3D 视口的着色",
        default=False,
        update=_on_environment_changed,
    )
    environment_shading: EnumProperty(
        name="显示方式",
        description="材质预览用工作室光，渲染预览用世界环境，纹理实体不打光直接显示贴图原色",
        items=(
            ("MATERIAL", "材质预览", "工作室光照，可调强度，太亮时先调低它"),
            ("RENDERED", "渲染预览", "使用世界背景和曝光，接近最终渲染"),
            ("TEXTURE", "纹理实体（不打光）", "实体着色直接显示贴图颜色，不受灯光影响"),
        ),
        default="MATERIAL",
        update=_on_environment_changed,
    )
    environment_studio_intensity: FloatProperty(
        name="工作室光强度",
        description="材质预览的工作室光强度，1.0 是 Blender 默认，太亮时调低",
        default=0.55, min=0.0, max=2.0,
        update=_on_environment_changed,
    )
    environment_world_strength: FloatProperty(
        name="世界背景强度",
        description="世界环境光的强度，影响渲染预览和最终渲染",
        default=0.4, min=0.0, max=2.0,
        update=_on_environment_changed,
    )
    environment_world_color: FloatVectorProperty(
        name="世界背景色",
        description="世界环境光的颜色",
        subtype="COLOR", size=4,
        default=(0.05, 0.05, 0.05, 1.0), min=0.0, max=1.0,
        update=_on_environment_changed,
    )
    environment_exposure: FloatProperty(
        name="曝光",
        description="视图变换曝光，负数变暗。影响所有相机和视口",
        default=-0.3, min=-3.0, max=3.0,
        update=_on_environment_changed,
    )
    environment_path: StringProperty(
        name="环境预设路径",
        description="上次保存/加载的环境预设文件。下次加载直接使用这个路径",
        subtype="FILE_PATH",
    )


class HR_OT_import_source(Operator):
    bl_idname = "hr.import_source"
    bl_label = "导入含动画的模型"
    bl_description = "导入 FBX、glTF 或 BVH。文件里需要有骨架和动画"
    bl_options = {"REGISTER", "UNDO"}

    filepath: StringProperty(subtype="FILE_PATH")
    filter_glob: StringProperty(default="*.fbx;*.glb;*.gltf;*.bvh", options={"HIDDEN"})
    automatic_bone_orientation: BoolProperty(
        name="FBX 自动骨骼朝向",
        description="Mixamo 的 FBX 建议打开。游戏提取的骨架保持关闭",
        default=False,
    )

    def invoke(self, context, event):
        self.automatic_bone_orientation = context.scene.hr_settings.automatic_bone_orientation
        remembered = _recall_filepath(context, "last_source_path")
        if remembered:
            self.filepath = remembered
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        try:
            armature, summary = load_source(
                self.filepath,
                automatic_bone_orientation=self.automatic_bone_orientation,
            )
        except PipelineError as exc:
            self.report({"ERROR"}, str(exc))
            _set_status(context, str(exc))
            return {"CANCELLED"}
        settings = context.scene.hr_settings
        _remember_filepath(context, "last_source_path", self.filepath)
        settings.source = armature
        settings.automatic_bone_orientation = self.automatic_bone_orientation
        settings.show_bone_spheres = False
        settings.show_bones = False
        set_bone_sphere_display(armature, False)
        set_armature_bones_visible(armature, False)
        actions = collect_actions(armature)
        if actions and settings.source_action not in {action.name for action in actions}:
            settings.source_action = actions[0].name
        _set_status(context, summary)
        self.report({"INFO"}, summary.splitlines()[0])
        return {"FINISHED"}


class HR_OT_play_source(Operator):
    bl_idname = "hr.play_source"
    bl_label = "播放"
    bl_description = "播放或暂停当前选中的动画，重定向角色同步切换到对应片段"
    bl_options = {"REGISTER"}

    def execute(self, context):
        if context.screen and context.screen.is_animation_playing:
            bpy.ops.screen.animation_cancel(restore_frame=False)
            return {"FINISHED"}
        settings = context.scene.hr_settings
        if settings.source is None:
            self.report({"ERROR"}, "请先导入动画来源")
            return {"CANCELLED"}
        actions = collect_actions(settings.source)
        if not actions:
            self.report({"ERROR"}, "来源上没有动画")
            return {"CANCELLED"}
        if settings.source_action not in {action.name for action in actions}:
            settings.source_action = actions[0].name
        try:
            _preview_selected_action(settings, context, jump=False)
        except RetargetError as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        screen = context.screen
        if bpy.app.background or screen is None:
            return {"FINISHED"}
        try:
            bpy.ops.screen.animation_play()
        except RuntimeError as exc:
            self.report({"WARNING"}, "动画已切到时间轴，但当前窗口无法开始播放: " + str(exc))
        return {"FINISHED"}


class HR_OT_import_target(Operator):
    bl_idname = "hr.import_target_retarget"
    bl_label = "导入目标并重定向"
    bl_description = "导入另一个模型。没有骨架时按直立 T/A Pose 自动绑定，然后把来源动画烘焙过去"
    bl_options = {"REGISTER", "UNDO"}

    filepath: StringProperty(subtype="FILE_PATH")
    filter_glob: StringProperty(default="*.fbx;*.glb;*.gltf;*.obj", options={"HIDDEN"})

    def invoke(self, context, event):
        if context.scene.hr_settings.source is None:
            self.report({"ERROR"}, "请先导入含动画的模型")
            return {"CANCELLED"}
        remembered = _recall_filepath(context, "last_target_path")
        if remembered:
            self.filepath = remembered
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        settings = context.scene.hr_settings
        _ensure_default_joint_limits(settings)
        options = _options_from_settings(settings, use_mapping=False)
        try:
            armature, summary, _baked, _auto = load_target_and_retarget(self.filepath, settings.source, options)
        except PipelineError as exc:
            self.report({"ERROR"}, str(exc))
            _set_status(context, str(exc))
            return {"CANCELLED"}
        _remember_filepath(context, "last_target_path", self.filepath)
        settings.target = armature
        settings.show_bones = False
        set_armature_bones_visible(armature, False)
        if options.resolved_pairs:
            _fill_mapping(settings, options.resolved_pairs)
        _sync_joint_limits_from_options(settings, options)
        _set_status(context, summary)
        self.report({"INFO"}, "重定向完成")
        return {"FINISHED"}


def _retarget_current(operator, context):
    """Bake the current mapping onto the target. Shared by the bake and load buttons."""
    settings = context.scene.hr_settings
    _ensure_default_joint_limits(settings)
    had_mapping = bool(settings.mappings)
    options = _options_from_settings(settings, use_mapping=True)
    try:
        summary, _baked = retarget_existing(settings.source, settings.target, options)
    except PipelineError as exc:
        operator.report({"ERROR"}, str(exc))
        _set_status(context, str(exc))
        return {"CANCELLED"}
    _remember_generated_pairs(settings, options, had_mapping)
    _sync_joint_limits_from_options(settings, options)
    _set_status(context, summary)
    operator.report({"INFO"}, "重定向完成")
    return {"FINISHED"}


class HR_OT_retarget_existing(Operator):
    bl_idname = "hr.retarget_existing"
    bl_label = "重定向到当前目标"
    bl_description = "用来源骨架上的动画，烘焙到面板里指定的目标骨架"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        return _retarget_current(self, context)


class HR_OT_retarget_selected_mesh(Operator):
    bl_idname = "hr.retarget_selected_mesh"
    bl_label = "绑定选中网格并重定向"
    bl_description = "把当前选中的人体网格自动绑定，再接收来源动画"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        settings = context.scene.hr_settings
        _ensure_default_joint_limits(settings)
        meshes = [obj for obj in context.selected_objects if obj.type == "MESH"]
        options = _options_from_settings(settings, use_mapping=False)
        try:
            armature, summary, _baked = retarget_selected_meshes(settings.source, meshes, options)
        except PipelineError as exc:
            self.report({"ERROR"}, str(exc))
            _set_status(context, str(exc))
            return {"CANCELLED"}
        settings.target = armature
        settings.show_bones = False
        set_armature_bones_visible(armature, False)
        if options.resolved_pairs:
            _fill_mapping(settings, options.resolved_pairs)
        _sync_joint_limits_from_options(settings, options)
        _set_status(context, summary)
        self.report({"INFO"}, "自动绑定并重定向完成")
        return {"FINISHED"}


class HR_OT_export(Operator):
    bl_idname = "hr.export_result"
    bl_label = "导出下载"
    bl_description = "把目标角色和已经烘焙好的动画导出"
    bl_options = {"REGISTER"}

    fbx_pose: EnumProperty(
        name="FBX 内容",
        items=(("A_POSE", "A-Pose（无动画）", "导出标准 A-Pose 骨架和蒙皮网格"),
               ("ANIMATED", "重定向动画（A-Pose参考）", "保留原绑定，包含 A-Pose 参考姿态和重定向动画")),
        default="ANIMATED",
    )

    export_all_actions: BoolProperty(
        name="全量动画",
        description="导出全部动画。取消勾选则只导出当前动画",
        default=True,
    )

    def invoke(self, context, event):
        settings = context.scene.hr_settings
        if settings.target is None:
            self.report({"ERROR"}, "还没有重定向结果")
            return {"CANCELLED"}
        self.export_all_actions = True
        self.fbx_pose = "ANIMATED"
        return context.window_manager.invoke_props_dialog(self, title="导出设置")

    def draw(self, context):
        column = self.layout.column()
        if context.scene.hr_settings.export_format == "FBX":
            column.prop(self, "fbx_pose")
            if self.fbx_pose == "A_POSE":
                column.label(text="双臂下斜 45°，不包含动画")
                return
        column.prop(self, "export_all_actions")
        if self.export_all_actions:
            column.label(text="将导出全部动画")
        else:
            column.label(text="将只导出当前动画")

    def execute(self, context):
        return bpy.ops.hr.export_result_file("INVOKE_DEFAULT", export_all_actions=self.export_all_actions, fbx_pose=self.fbx_pose)


class HR_OT_export_file(Operator):
    bl_idname = "hr.export_result_file"
    bl_label = "选择导出文件"
    bl_description = "选择 glTF 或 FBX 的保存位置"
    bl_options = {"REGISTER"}

    filepath: StringProperty(subtype="FILE_PATH")
    filter_glob: StringProperty(default="*.glb;*.gltf;*.fbx", options={"HIDDEN"})
    export_all_actions: BoolProperty(name="全量动画", default=True, options={"HIDDEN"})
    fbx_pose: EnumProperty(
        items=(("A_POSE", "A-Pose", ""), ("ANIMATED", "动画", "")),
        default="ANIMATED",
        options={"HIDDEN"},
    )

    def invoke(self, context, event):
        settings = context.scene.hr_settings
        if settings.target is None:
            self.report({"ERROR"}, "还没有重定向结果")
            return {"CANCELLED"}
        ext = ".fbx" if settings.export_format == "FBX" else ".glb"
        suffix = ("_APose" if self.fbx_pose == "A_POSE" else "_APose_retarget") if settings.export_format == "FBX" else "_retarget"
        self.filepath = bpy.path.ensure_ext(settings.target.name + suffix + ext, ext)
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        settings = context.scene.hr_settings
        path = self.filepath
        if settings.export_format == "FBX" and not path.lower().endswith(".fbx"):
            path = bpy.path.ensure_ext(path, ".fbx")
        if settings.export_format == "GLB" and not path.lower().endswith((".glb", ".gltf")):
            path = bpy.path.ensure_ext(path, ".glb")
        export_all = self.export_all_actions
        apose = settings.export_format == "FBX" and self.fbx_pose == "A_POSE"
        try:
            if apose:
                export_apose(settings.target, path)
            elif settings.export_format == "FBX":
                export_apose_animations(settings.target, path, export_all_actions=export_all)
            else:
                export_armature(settings.target, path, export_all_actions=export_all)
        except PipelineError as exc:
            self.report({"ERROR"}, str(exc))
            _set_status(context, str(exc))
            return {"CANCELLED"}
        scope = "A-Pose（无动画）" if apose else ("A-Pose + " if settings.export_format == "FBX" else "") + ("全量动画" if export_all else "当前动画")
        text = f"已导出{scope}: {path}"
        _set_status(context, settings.status + "\n" + text)
        self.report({"INFO"}, text)
        return {"FINISHED"}


class HR_OT_build_mapping(Operator):
    bl_idname = "hr.build_mapping"
    bl_label = "生成映射"
    bl_description = "按骨骼名或几何重新生成映射表，之后可以逐行修改"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        settings = context.scene.hr_settings
        if settings.source is None or settings.target is None:
            self.report({"ERROR"}, "请先指定来源和目标骨架")
            return {"CANCELLED"}
        pairs = build_pairs(settings.source, settings.target)
        if not pairs:
            self.report({"ERROR"}, "没有识别到可对应的骨骼")
            return {"CANCELLED"}
        _fill_mapping(settings, pairs)
        text = f"已生成 {len(pairs)} 行映射，可直接改骨骼名"
        _set_status(context, text)
        self.report({"INFO"}, text)
        return {"FINISHED"}


class HR_OT_save_preset(Operator):
    bl_idname = "hr.save_preset"
    bl_label = "保存预设"
    bl_description = "给当前映射起一个名字并保存，之后可在下拉框里选中"
    bl_options = {"REGISTER"}

    name: StringProperty(name="预设名", description="保存后会出现在下拉框里")

    def invoke(self, context, event):
        current = context.scene.hr_settings.preset_name
        self.name = "" if current == "__none__" else current
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        settings = context.scene.hr_settings
        chosen = (self.name or "").strip()
        if not chosen or chosen == "__none__":
            self.report({"ERROR"}, "请填写预设名")
            return {"CANCELLED"}
        pairs = _pairs_from_settings(settings)
        if not pairs:
            self.report({"ERROR"}, "映射表是空的")
            return {"CANCELLED"}
        try:
            path = save_preset(chosen, pairs)
            saved = safe_preset_name(chosen)
        except PresetError as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        settings.preset_name = saved
        text = "已保存映射预设: " + path
        _set_status(context, text)
        self.report({"INFO"}, text)
        return {"FINISHED"}


class HR_OT_load_preset(Operator):
    bl_idname = "hr.load_preset"
    bl_label = "加载预设"
    bl_description = "加载下拉框里选中的映射，并按这张表重定向到当前目标"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        settings = context.scene.hr_settings
        if settings.source is None or settings.target is None:
            self.report({"ERROR"}, "请先指定来源和目标骨架")
            return {"CANCELLED"}
        chosen = settings.preset_name
        if not chosen or chosen == "__none__":
            self.report({"ERROR"}, "请先在下拉框里选择一个预设")
            return {"CANCELLED"}
        try:
            stored = load_preset(chosen)
        except PresetError as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        merged = merge_preset(build_pairs(settings.source, settings.target), stored, settings.source, settings.target)
        _fill_mapping(settings, merged)
        result = _retarget_current(self, context)
        if "FINISHED" not in result:
            return {"CANCELLED"}
        self.report({"INFO"}, f"已加载预设 {chosen}，并完成重定向")
        return {"FINISHED"}


class HR_OT_save_environment(Operator):
    bl_idname = "hr.save_environment"
    bl_label = "保存环境"
    bl_description = "把当前环境调整存成预设文件，并记住这个路径，下次加载直接使用它"
    bl_options = {"REGISTER"}

    filepath: StringProperty(subtype="FILE_PATH")
    filter_glob: StringProperty(default="*.json", options={"HIDDEN"})

    def invoke(self, context, event):
        remembered = _recall_environment_path(context)
        self.filepath = remembered or "hr_environment.json"
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        settings = context.scene.hr_settings
        try:
            path = save_environment(self.filepath, _environment_data(settings))
        except EnvironmentError as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        _remember_environment_path(context, path)
        settings.environment_enabled = True
        _apply_environment(settings, context)
        try:
            bpy.ops.wm.save_userpref()
        except RuntimeError:
            pass
        text = f"已保存环境预设: {path}"
        _set_status(context, text)
        self.report({"INFO"}, text)
        return {"FINISHED"}


class HR_OT_load_environment(Operator):
    bl_idname = "hr.load_environment"
    bl_label = "加载环境"
    bl_description = "加载环境预设。有记住的路径时直接加载，不再打开文件选择"
    bl_options = {"REGISTER", "UNDO"}

    filepath: StringProperty(subtype="FILE_PATH")
    filter_glob: StringProperty(default="*.json", options={"HIDDEN"})

    def invoke(self, context, event):
        remembered = _recall_environment_path(context)
        if remembered and os.path.isfile(remembered):
            self.filepath = remembered
            return self.execute(context)
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        settings = context.scene.hr_settings
        try:
            data = load_environment(self.filepath)
        except EnvironmentError as exc:
            self.report({"ERROR"}, str(exc))
            return {"CANCELLED"}
        _set_environment_data(settings, data)
        _remember_environment_path(context, self.filepath)
        _apply_environment(settings, context)
        text = f"已加载环境预设: {self.filepath}"
        _set_status(context, text)
        self.report({"INFO"}, text)
        return {"FINISHED"}


class HR_OT_capture_reference(Operator):
    bl_idname = "hr.capture_reference"
    bl_label = "捕获当前姿势"
    bl_description = "把两边骨架现在的姿势记为零点，适合 T-Pose 对 A-Pose"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        settings = context.scene.hr_settings
        if settings.source is None or settings.target is None:
            self.report({"ERROR"}, "请先指定来源和目标骨架")
            return {"CANCELLED"}
        pairs = _pairs_from_settings(settings)
        if not pairs:
            pairs = build_pairs(settings.source, settings.target)
            if pairs:
                _fill_mapping(settings, pairs)
        if not pairs:
            self.report({"ERROR"}, "没有可捕获的映射")
            return {"CANCELLED"}
        bpy.context.view_layer.update()
        settings.reference_json = json.dumps(capture_reference(settings.source, settings.target, pairs))
        settings.reference_pose = "CURRENT"
        text = "已捕获当前姿势作为零点"
        _set_status(context, text)
        self.report({"INFO"}, text)
        return {"FINISHED"}


_ADDON_VERSION = ".".join(str(number) for number in bl_info["version"])


class HR_PT_panel(Panel):
    bl_label = "人形重定向 v" + _ADDON_VERSION
    bl_idname = "HR_PT_panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "重定向"

    def draw(self, context):
        layout = self.layout
        settings = context.scene.hr_settings
        layout.prop(settings, "stand_layout", text="站位")
        layout.prop(settings, "standard_skeleton", text="标准人形骨架")

        source_box = layout.box()
        source_box.label(text="1. 动画来源")
        source_box.prop(settings, "automatic_bone_orientation")
        source_box.operator("hr.import_source", icon="IMPORT")
        source_box.prop(settings, "source")
        clip_row = source_box.row(align=True)
        clip_row.enabled = settings.source is not None
        clip_row.prop(settings, "source_action", text="动画")
        playing = bool(context.screen and context.screen.is_animation_playing)
        clip_row.operator(
            "hr.play_source",
            text="暂停" if playing else "播放",
            icon="PAUSE" if playing else "PLAY",
        )

        target_box = layout.box()
        target_box.label(text="2. 目标角色")
        target_box.operator("hr.import_target_retarget", icon="ARMATURE_DATA")
        target_box.operator("hr.retarget_selected_mesh", icon="MOD_ARMATURE")
        target_box.prop(settings, "target")
        selected_action = bpy.data.actions.get(settings.source_action)
        if settings.source and settings.target and settings.source != settings.target and selected_action:
            if target_action_for_source_clip(settings.source, settings.target, selected_action) is None:
                target_box.label(text="目标缺少当前来源动画，请重新烘焙", icon="ERROR")
                target_box.operator("hr.retarget_existing", icon="ACTION")

        map_box = layout.box()
        map_box.label(text="映射表")
        map_box.operator("hr.build_mapping", icon="PRESET")
        map_box.template_list("HR_UL_mappings", "", settings, "mappings", settings, "mapping_index", rows=6)
        preset_row = map_box.row(align=True)
        preset_row.prop(settings, "preset_name", text="")
        preset_row.operator("hr.save_preset", text="保存")
        preset_row.operator("hr.load_preset", text="加载")

        option_box = layout.box()
        option_box.label(text="烘焙")
        option_box.prop(settings, "reference_pose", text="参考姿势")
        option_box.operator("hr.capture_reference", icon="POSE_HLT")
        option_box.prop(settings, "root_motion", text="根运动")
        option_box.prop(settings, "use_foot_ik")
        option_box.prop(settings, "use_hand_ik")
        foot_col = option_box.column()
        foot_col.enabled = settings.use_foot_ik
        foot_col.prop(settings, "foot_floor_enabled")
        if settings.foot_floor_enabled:
            floor_col = foot_col.column()
            floor_col.prop(settings, "foot_floor_alpha")
            floor_col.prop(settings, "foot_maintain_height_offset")
            floor_col.prop(settings, "foot_falloff_start_m")
            floor_col.prop(settings, "foot_falloff_distance_m")
        foot_col.prop(settings, "foot_pelvis_floor_weight")
        foot_col.prop(settings, "foot_pelvis_ik_mode")
        if settings.foot_pelvis_ik_mode != "PIN_INPUT":
            pelvis_col = foot_col.column()
            pelvis_col.prop(settings, "foot_pelvis_ik_alpha")
            pelvis_col.prop(settings, "foot_pelvis_ik_horizontal")
            pelvis_col.prop(settings, "foot_pelvis_ik_vertical")
            pelvis_col.prop(settings, "foot_pelvis_ik_iterations")
            pelvis_col.prop(settings, "foot_pelvis_ik_pose_weight")
            pelvis_col.prop(settings, "foot_pelvis_ik_rotation")
        foot_col.prop(settings, "foot_planting_enabled")
        if settings.foot_planting_enabled:
            plant_col = foot_col.column()
            plant_col.prop(settings, "foot_speed_threshold_mps")
            plant_col.prop(settings, "foot_stiffness")
            plant_col.prop(settings, "foot_critical_damping")
            plant_col.prop(settings, "foot_contact_window_s")
            plant_col.prop(settings, "foot_contact_height_tolerance_m")
            plant_col.prop(settings, "foot_contact_minimum_tolerance_m")
        foot_col.prop(settings, "foot_floor_height_m")
        option_box.prop(settings, "use_soft_repulsion")
        if settings.use_soft_repulsion:
            soft_col = option_box.column()
            soft_col.prop(settings, "soft_minimum_distance_m")
            soft_col.prop(settings, "soft_maximum_distance_m")
            soft_col.prop(settings, "soft_coefficient")
            soft_col.prop(settings, "soft_inverted")
            soft_col.prop(settings, "soft_torso_radius_m")
            soft_col.prop(settings, "soft_hand_radius_m")
            soft_col.prop(settings, "soft_forearm_radius_m")
            soft_col.label(text="软推不保证网格无穿插")
        option_box.prop(settings, "use_joint_limits")
        if settings.use_joint_limits:
            joint_col = option_box.column()
            joint_col.prop(settings, "joint_iterations")
            joint_col.prop(settings, "joint_max_angle_degrees")
            joint_col.label(text="限制相对本帧 FK 输入的求解变化")
            joint_col.operator("hr.add_joint_limit")
            for index, item in enumerate(settings.joint_limit_bones):
                box = joint_col.box()
                row = box.row()
                row.prop(item, "role")
                operator = row.operator("hr.remove_joint_limit", text="删除")
                operator.index = index
                for axis in ("x", "y", "z"):
                    row = box.row(align=True)
                    row.prop(item, axis + "_type")
                    row.prop(item, "min_" + axis)
                    row.prop(item, "max_" + axis)
                box.prop(item, "rotation_stiffness")
        option_box.operator("hr.retarget_existing", icon="ACTION")

        export_box = layout.box()
        export_box.label(text="3. 下载")
        export_box.prop(settings, "export_format", text="")
        export_box.operator("hr.export_result", icon="EXPORT")

        note = layout.box()
        for line in settings.status.splitlines():
            note.label(text=line[:80])

        settings_box = layout.box()
        settings_box.label(text="Settings")
        settings_box.prop(settings, "draw_bone_gizmos")
        settings_box.prop(settings, "show_gizmo_labels")
        settings_box.prop(settings, "show_bones")
        settings_box.prop(settings, "show_bone_spheres")
        settings_box.prop(settings, "show_y0_floor")
        settings_box.prop(settings, "environment_enabled")
        if settings.environment_enabled:
            env_col = settings_box.column()
            env_col.prop(settings, "environment_shading", text="显示方式")
            env_col.prop(settings, "environment_studio_intensity")
            env_col.prop(settings, "environment_world_strength")
            env_col.prop(settings, "environment_world_color")
            env_col.prop(settings, "environment_exposure")
            env_col.prop(settings, "environment_path")
            env_row = env_col.row(align=True)
            env_row.operator("hr.save_environment", text="保存环境")
            env_row.operator("hr.load_environment", text="加载环境")



class HR_AddonPreferences(bpy.types.AddonPreferences):
    bl_idname = __package__

    last_source_path: StringProperty(name="上次动画来源", subtype="FILE_PATH")
    last_target_path: StringProperty(name="上次目标模型", subtype="FILE_PATH")
    last_environment_path: StringProperty(name="上次环境预设", subtype="FILE_PATH")

    def draw(self, _context):
        return


CLASSES = (
    HR_AddonPreferences,
    HRMapItem,
    HR_UL_mappings,
    HRJointLimitItem,
    HRSettings,
    HR_OT_import_source,
    HR_OT_play_source,
    HR_OT_import_target,
    HR_OT_retarget_existing,
    HR_OT_retarget_selected_mesh,
    HR_OT_build_mapping,
    HR_OT_save_preset,
    HR_OT_load_preset,
    HR_OT_save_environment,
    HR_OT_load_environment,
    HR_OT_capture_reference,
    HR_OT_export,
    HR_OT_export_file,
    HR_OT_add_joint_limit,
    HR_OT_remove_joint_limit,
    HR_PT_panel,
)


def _apply_saved_stand(_dummy=None):
    scene = getattr(bpy.context, "scene", None)
    if scene is None or not hasattr(scene, "hr_settings"):
        return
    settings = scene.hr_settings
    if settings.source is None and settings.target is None:
        return
    apply_stand_layout(settings.source, settings.target, settings.stand_layout)


def _apply_saved_environment_now():
    scene = getattr(bpy.context, "scene", None)
    if scene is None or not hasattr(scene, "hr_settings"):
        return None
    settings = scene.hr_settings
    if not settings.environment_enabled:
        return None
    path = _recall_environment_path(bpy.context)
    if path and os.path.isfile(path):
        try:
            _set_environment_data(settings, load_environment(path))
        except EnvironmentError:
            pass
    _apply_environment(settings)
    return None


def _schedule_saved_environment():
    if bpy.app.background:
        _apply_saved_environment_now()
        return
    if not bpy.app.timers.is_registered(_apply_saved_environment_now):
        bpy.app.timers.register(_apply_saved_environment_now, first_interval=0.25)


def _apply_saved_environment(_dummy=None):
    _schedule_saved_environment()


def _apply_saved_view_now():
    """Hide bones after the file has finished loading.

    Writing bone.hide while Blender is still reading the file, or from the
    source-pointer callback that runs during that read, locks the main thread.
    """
    scene = getattr(bpy.context, "scene", None)
    if scene is None or not hasattr(scene, "hr_settings"):
        return None
    settings = scene.hr_settings
    if settings.source is not None:
        set_bone_sphere_display(settings.source, settings.show_bone_spheres)
    set_armature_bones_visible(settings.source, bool(settings.show_bones))
    set_armature_bones_visible(settings.target, bool(settings.show_bones))
    return None


def _schedule_saved_view():
    if bpy.app.background:
        _apply_saved_view_now()
        return
    if not bpy.app.timers.is_registered(_apply_saved_view_now):
        bpy.app.timers.register(_apply_saved_view_now, first_interval=0.2)


def _apply_saved_sphere_setting(_dummy=None):
    _schedule_saved_view()


def register():
    for cls in CLASSES:
        try:
            bpy.utils.register_class(cls)
        except ValueError:
            pass
    if not hasattr(bpy.types.Scene, "hr_settings"):
        bpy.types.Scene.hr_settings = PointerProperty(type=HRSettings)
    if _apply_saved_sphere_setting not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_apply_saved_sphere_setting)
    if _apply_saved_stand not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_apply_saved_stand)
    if _apply_saved_environment not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_apply_saved_environment)
    register_draw()
    _apply_saved_sphere_setting()
    _apply_saved_stand()
    _apply_saved_environment()


def unregister():
    unregister_draw()
    if bpy.app.timers.is_registered(_apply_saved_view_now):
        bpy.app.timers.unregister(_apply_saved_view_now)
    if bpy.app.timers.is_registered(_apply_saved_environment_now):
        bpy.app.timers.unregister(_apply_saved_environment_now)
    if _apply_saved_sphere_setting in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_apply_saved_sphere_setting)
    if _apply_saved_stand in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_apply_saved_stand)
    if _apply_saved_environment in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_apply_saved_environment)
    if hasattr(bpy.types.Scene, "hr_settings"):
        del bpy.types.Scene.hr_settings
    for cls in reversed(CLASSES):
        try:
            bpy.utils.unregister_class(cls)
        except RuntimeError:
            pass
