import sys
import unittest
from pathlib import Path

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import humanoid_retarget
from humanoid_retarget.retarget import RetargetError, preview_source_and_target, target_action_for_source_clip


class ClipSelectionTests(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.source = self.rig("Source")
        self.target = self.rig("Target")
        self.a = self.clip(self.source, "Idle", 1)
        self.b = self.clip(self.source, "Walk", 2)
        self.source["hr_actions"] = self.a.name + "\n" + self.b.name
        self.ta = self.clip(self.target, "Target_Idle", 3)
        self.tb = self.clip(self.target, "Target_Walk", 4)
        self.target["hr_actions"] = self.ta.name + "\n" + self.tb.name
        self.target["hr_retarget_from"] = self.source.name

    def rig(self, name):
        obj = bpy.data.objects.new(name, bpy.data.armatures.new(name))
        bpy.context.collection.objects.link(obj)
        bpy.context.view_layer.objects.active = obj
        obj.select_set(True)
        bpy.ops.object.mode_set(mode="EDIT")
        bone = obj.data.edit_bones.new("Root")
        bone.head = (0, 0, 0)
        bone.tail = (0, 0, 1)
        bpy.ops.object.mode_set(mode="OBJECT")
        return obj

    def clip(self, rig, name, value):
        action = bpy.data.actions.new(name)
        slot = action.slots.new("OBJECT", rig.name)
        layer = action.layers.new("Motion")
        strip = layer.strips.new(type="KEYFRAME")
        bag = strip.channelbag(slot, ensure=True)
        curve = bag.fcurves.new("location", index=0)
        curve.keyframe_points.insert(1, value)
        curve.keyframe_points.insert(10, value + 1)
        action.use_fake_user = True
        rig.animation_data_create().action = action
        rig.animation_data.action_slot = slot
        return action

    def test_different_source_is_not_matched_by_position(self):
        self.target["hr_retarget_from"] = "PreviousSource"
        self.assertIsNone(target_action_for_source_clip(self.source, self.target, self.a))

    def test_missing_clip_is_not_matched_by_position(self):
        self.ta.name = "Target_Unrelated"
        self.target["hr_actions"] = self.ta.name + "\n" + self.tb.name
        self.assertIsNone(target_action_for_source_clip(self.source, self.target, self.a))

    def test_repeated_bake_suffix_matches_with_reordered_list(self):
        self.ta.name += ".001"
        self.tb.name += ".001"
        self.target["hr_actions"] = self.tb.name + "\n" + self.ta.name
        self.assertEqual(target_action_for_source_clip(self.source, self.target, self.a), self.ta)

    def test_missing_target_clip_fails_before_changing_playback(self):
        self.target["hr_retarget_from"] = "PreviousSource"
        original = self.source.animation_data.action
        with self.assertRaises(RetargetError):
            preview_source_and_target(self.source, self.target, self.a, bpy.context.scene)
        self.assertEqual(self.source.animation_data.action, original)
        self.assertEqual(self.target.animation_data.action, self.tb)

    def test_matching_clip_evaluates_both_objects(self):
        preview_source_and_target(self.source, self.target, self.a, bpy.context.scene)
        bpy.context.scene.frame_set(10)
        self.assertEqual(self.source.animation_data.action, self.a)
        self.assertEqual(self.target.animation_data.action, self.ta)
        self.assertAlmostEqual(self.source.location.x, 2)
        self.assertAlmostEqual(self.target.location.x, 4)

    def test_source_only_preview_remains_available(self):
        preview_source_and_target(self.source, None, self.a, bpy.context.scene)
        self.assertEqual(self.source.animation_data.action, self.a)

    def test_registration_metadata_and_repeated_lifecycle(self):
        import ast
        metadata = ast.literal_eval(ast.parse(Path(humanoid_retarget.__file__).read_text(encoding="utf-8")).body[0].value)
        self.assertEqual(metadata["version"], (1, 8, 2))
        self.assertTrue(metadata["name"].endswith("v1.8.2"))
        for _ in range(2):
            humanoid_retarget.register()
            self.assertEqual(humanoid_retarget.HR_PT_panel.bl_label, "人形重定向 v1.8.2")
            self.assertTrue(hasattr(bpy.types.Scene, "hr_settings"))
            humanoid_retarget.unregister()
            self.assertFalse(hasattr(bpy.types.Scene, "hr_settings"))

    def test_ambiguous_suffixes_do_not_guess(self):
        duplicate = self.clip(self.target, "Target_Idle.002", 9)
        self.ta.name += ".001"
        self.target["hr_actions"] = self.ta.name + "\n" + duplicate.name
        self.assertIsNone(target_action_for_source_clip(self.source, self.target, self.a))


if __name__ == "__main__":
    result = unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromTestCase(ClipSelectionTests))
    if not result.wasSuccessful():
        sys.exit(1)
