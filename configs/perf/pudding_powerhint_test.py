# SPDX-License-Identifier: Apache-2.0
"""验证生成的请求能与原有 Power HAL 提示共同运行。"""

import json
import unittest
from pathlib import Path

from pudding_powerhint import PRESETS, generate


class PowerHintTest(unittest.TestCase):
    def setUp(self):
        source = Path(__file__).with_name("powerhint.json")
        self.config = generate(json.loads(source.read_text()))
        self.nodes = {node["Name"]: node for node in self.config["Nodes"]}
        self.hints = {}
        for action in self.config["Actions"]:
            hint = self.hints.setdefault(action["PowerHint"], {})
            if "Node" in action:
                name = action["Node"]
                self.assertNotIn(name, hint)
                self.assertIn(action["Value"], self.nodes[name]["Values"])
                hint[name] = action["Value"]

    def test_references(self):
        nodes = self.config["Nodes"]
        self.assertEqual(len(nodes), len(self.nodes))
        self.assertEqual(len(nodes), len({node["Path"] for node in nodes}))
        for node in nodes:
            self.assertEqual(len(set(node["Values"])), len(node["Values"]))
            self.assertLess(node.get("DefaultIndex", len(node["Values"]) - 1), len(node["Values"]))
        for action in self.config["Actions"]:
            if "Type" in action:
                self.assertIn(action["Value"], self.hints)

    def test_boost_precedes_frequency_limits(self):
        # 节点循环按 Nodes 的顺序提交请求和释放请求。
        paths = [node["Path"] for node in self.config["Nodes"]]
        boost = paths.index("/sys/devices/system/cpu/cpufreq/boost")
        for path in (
            "/sys/kernel/msm_performance/parameters/cpu_max_freq",
            "/sys/kernel/msm_performance/parameters/cpu_min_freq",
            "/sys/devices/system/cpu/cpufreq/policy0/scaling_min_freq",
            "/sys/devices/system/cpu/cpufreq/policy6/scaling_min_freq",
        ):
            self.assertLess(boost, paths.index(path), path)

    def test_install_priority(self):
        name = "sysKernelMsmPerformanceParametersCpuMaxFreq"
        values = self.nodes[name]["Values"]
        for label, mode in self.hints.items():
            if "_INSTALL_" not in label:
                continue
            if "_CAMERA_" not in label:
                self.assertLess(values.index(self.hints["LAUNCH"][name]), values.index(mode[name]))
            base = self.hints[label.replace("INSTALL_", "")][name]
            install = mode[name]
            self.assertLessEqual(values.index(install), values.index(base))
            for original, raised in zip(base.split(), install.split(), strict=True):
                self.assertGreaterEqual(int(raised.split(":")[1]), int(original.split(":")[1]))

    def test_all_transitions(self):
        for preset, (apps, games) in PRESETS.items():
            self.assertEqual(apps.keys(), games.keys())
            for mode in apps:
                self.check_mode(preset, mode)

    def check_mode(self, preset, mode):
        for state in ("ACTIVE", "IDLE", "GAME"):
            hint = self.hints[f"{preset}_{mode}_{state}"]
            self.assertEqual("0", hint["SchedulingCpuBoost"])
            self.assertGreaterEqual(int(hint["SchedulingMin6"]), 883200)
            for core in (0, 6):
                cap = hint["sysKernelMsmPerformanceParametersCpuMaxFreq"].split()[core]
                self.assertLessEqual(int(hint[f"SchedulingMin{core}"]), int(cap.split(":")[1]))
            self.assertIn(f"{preset}_INSTALL_{mode}_{state}", self.hints)

    def test_charging_release(self):
        bypass = self.hints["SCHED_BYPASS"]
        self.assertEqual(1, len(bypass))
        name, request = next(iter(bypass.items()))
        node = self.nodes[name]
        self.assertEqual("/sys/devices/platform/soc/soc:mca_charge_interface/charge_enable",
                         node["Path"])
        self.assertEqual("sched all 0", request)
        self.assertEqual("sched all 1", node["Values"][node["DefaultIndex"]])
        self.assertTrue(node["ResetOnInit"])

    def test_request_lifetime(self):
        for action in self.config["Actions"]:
            if "Node" in action and action["PowerHint"].split("_")[0] in (*PRESETS, "SCHED"):
                expected = 10000 if "_INSTALL_" in action["PowerHint"] else 0
                if action["PowerHint"] == "SCHED_LAUNCH":
                    expected = 2000
                self.assertEqual(expected, action["Duration"])
                self.assertTrue(self.nodes[action["Node"]]["ResetOnInit"])

    def test_filtered_launch_is_independent(self):
        self.assertEqual(self.hints["LAUNCH"], self.hints["SCHED_LAUNCH"])
        masks = [action["Value"] for action in self.config["Actions"]
                 if action["PowerHint"] == "SCHED_BLOCK_LAUNCH" and action["Type"] == "MaskHint"]
        self.assertEqual(["LAUNCH"], masks)

    def test_masks_release_current_request(self):
        for action in self.config["Actions"]:
            if action.get("Type") == "MaskHint":
                self.assertIn(dict(action, Type="EndHint"), self.config["Actions"])


if __name__ == "__main__":
    unittest.main()
