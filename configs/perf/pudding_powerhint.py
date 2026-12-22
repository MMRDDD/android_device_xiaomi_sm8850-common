# SPDX-License-Identifier: Apache-2.0
"""将 pudding 的双簇参数合并到 Power HAL 已有的节点和请求优先级中。"""

import json
import sys
from pathlib import Path
from typing import NamedTuple


class Profile(NamedTuple):
    """频率单位为 kHz，二元组按 policy0、policy6 排列。"""

    minimum: tuple[int, int]
    maximum: tuple[int, int]
    hispeed: tuple[int, int]


HP_APPS = {
    "POWERSAVE": Profile((691200, 768000), (2112000, 2112000), (883200, 1132800)),
    "BALANCE": Profile((883200, 768000), (2496000, 2880000), (1113600, 1267200)),
    "PERFORMANCE": Profile((1113600, 1132800), (2496000, 3129600), (1113600, 1382400)),
    "FAST": Profile((1113600, 1382400), (2899200, 3648000), (1555200, 1747200)),
}
HP_GAMES = {
    "POWERSAVE": Profile((537600, 768000), (1996800, 2438400), (1113600, 0)),
    "BALANCE": Profile((787200, 1017600), (2496000, 2880000), (1113600, 1132800)),
    "PERFORMANCE": Profile((787200, 1017600), (2496000, 3648000), (1113600, 1382400)),
    # 4089600 不在频点表，实机按上限取 4070400。
    "FAST": Profile((1113600, 1497600), (2745600, 4070400), (1113600, 1382400)),
}
LP_APPS = {
    "POWERSAVE": Profile((691200, 768000), (2112000, 2112000), (883200, 0)),
    "BALANCE": Profile((691200, 768000), (2496000, 2880000), (883200, 0)),
    "PERFORMANCE": Profile((883200, 768000), (2496000, 3129600), (1113600, 1132800)),
    "FAST": Profile((1228800, 1132800), (2899200, 3648000), (1228800, 1132800)),
}
EP_APPS = {
    "POWERSAVE": Profile((691200, 768000), (2361600, 2438400), (883200, 1132800)),
    "BALANCE": Profile((883200, 768000), (2496000, 3129600), (1113600, 1267200)),
    "PERFORMANCE": Profile((1113600, 1132800), (2899200, 3648000), (1113600, 1382400)),
    "FAST": Profile((1113600, 1382400), (2899200, 4070400), (1555200, 1977600)),
}
EP_GAMES = {
    "POWERSAVE": Profile((537600, 768000), (2112000, 2668800), (1113600, 0)),
    "BALANCE": Profile((787200, 1017600), (2496000, 3129600), (1113600, 1132800)),
    "PERFORMANCE": Profile((883200, 1132800), (2745600, 3648000), (1113600, 1382400)),
    "FAST": Profile((1228800, 1497600), (2899200, 4070400), (1113600, 1382400)),
}
PRESETS = {"HP": (HP_APPS, HP_GAMES), "LP": (LP_APPS, HP_GAMES), "EP": (EP_APPS, EP_GAMES)}
CPU = "/sys/devices/system/cpu"
MSM = "/sys/kernel/msm_performance/parameters"
CHARGE = "/sys/devices/platform/soc/soc:mca_charge_interface"
FLOOR = (384000, 768000)
UNLIMITED = (9999999, 9999999)


def cpu_vote(pair):
    return " ".join(f"{cpu}:{pair[int(cpu >= 6)]}" for cpu in range(8))


def generate(config):
    nodes = {n["Path"]: n for n in config["Nodes"]}
    actions = config["Actions"]

    def add(path, name, default, *, first=False):
        node = dict(Name=name, Path=path, Values=[str(default)], DefaultIndex=0,
                    ResetOnInit=True)
        if path in nodes:
            raise ValueError(f"重复路径 {path}")
        nodes[path] = node
        if first:
            config["Nodes"].insert(0, node)
        else:
            config["Nodes"].append(node)

    def request(hint, path, value, duration=0):
        node = nodes[path]
        value = str(value)
        if value not in node["Values"]:
            node["Values"].append(value)
        actions.append(dict(PowerHint=hint, Node=node["Name"], Value=value, Duration=duration))

    for cluster, minimum in [(0, 787200), (6, 883200)]:
        policy = f"{CPU}/cpufreq/policy{cluster}"
        add(f"{policy}/scaling_min_freq", f"SchedulingMin{cluster}", minimum)
        add(f"{CPU}/cpu{cluster}/core_ctl/enable", f"SchedulingCoreCtl{cluster}", 1)
        for direction in ("up", "down"):
            add(f"{policy}/walt/{direction}_rate_limit_us", f"SchedulingRate{cluster}{direction}", 0)
    # 切换 boost 会让内核按频点表重写 policy 的上下限。libperfmgr 按 Nodes
    # 顺序写入且缓存已写值，所以必须在提交或撤销频率约束前切换。
    add(f"{CPU}/cpufreq/boost", "SchedulingCpuBoost", 1, first=True)
    add(f"{CPU}/cpufreq/policy6/walt/hispeed_freq", "SchedulingHispeed6", 2438400)
    add("/dev/cpuset/foreground/cpus", "SchedulingForeground", "0-7")

    # 先限制普通充电，再退出快充。清除时只撤销 sched 的请求，保留其他客户端限制。
    add(f"{CHARGE}/ichg_limit", "SchedulingChargeCurrent", "sched buck 0")
    add(f"{CHARGE}/charge_enable", "SchedulingQuickCharge", "sched quick 1")
    request("SCHED_BYPASS", f"{CHARGE}/ichg_limit", "sched buck 100")
    request("SCHED_BYPASS", f"{CHARGE}/charge_enable", "sched quick 0")

    # 独立提示复用设备启动参数，服务按前台进程年龄覆盖持续时间。
    actions.extend([dict(action, PowerHint="SCHED_LAUNCH") for action in actions
                    if action["PowerHint"] == "LAUNCH"])
    for hint, target in [("SCHED_BLOCK_LAUNCH", "LAUNCH"),
                         ("SCHED_DISABLE_GPU", "EXPENSIVE_RENDERING")]:
        for action in ("MaskHint", "EndHint"):
            actions.append(dict(PowerHint=hint, Type=action, Value=target))

    cap_node = nodes[f"{MSM}/cpu_max_freq"]
    base_values = len(cap_node["Values"])
    caps = {}

    def profile(preset, name, params, auto=False, boost=False):
        hint = f"{preset}_{name}"
        low_power = preset == "LP"
        # 这些场景没有明确的核心数量请求，交还平台控制。
        manage_cores = not ((low_power and name == "POWERSAVE_ACTIVE")
                            or (preset == "EP" and name.startswith("CAMERA_")))
        gaming = name.endswith("_GAME")
        # 均衡、极速游戏和安装采样均为 0，关闭预设并重启后恢复为 1。
        request(hint, f"{CPU}/cpufreq/boost", 0)
        request(hint, f"{MSM}/cpu_max_freq", cpu_vote(params.maximum))
        # 安装只放宽上限，不能降低极速或相机原有上限。
        install = tuple(map(max, params.maximum, (2745600, 3398400)))
        for pair in (params.maximum, install):
            caps[cpu_vote(pair)] = pair
        request(f"{preset}_INSTALL_{name}", f"{MSM}/cpu_max_freq", cpu_vote(install), 10000)
        for i, cluster in enumerate((0, 6)):
            policy = f"{CPU}/cpufreq/policy{cluster}"
            core_ctl = f"{CPU}/cpu{cluster}/core_ctl"
            # policy6 的平台下限为 883.2 MHz，直接写入 sysfs 时需保留这层约束。
            minimum = max(params.minimum[i], 883200) if cluster == 6 else params.minimum[i]
            request(hint, f"{policy}/scaling_min_freq", minimum)
            if manage_cores:
                request(hint, f"{core_ctl}/enable", int(auto and cluster == 6))
                request(hint, f"{core_ctl}/min_cpus", (0 if auto else 2) if cluster else 6)
            walt = f"{policy}/walt"
            hispeed = walt if cluster else f"{CPU}/cpu0/cpufreq/walt"
            request(hint, f"{hispeed}/hispeed_freq", params.hispeed[i])
            request(hint, f"{walt}/up_rate_limit_us", 2000 if low_power and gaming else 1000)
            request(hint, f"{walt}/down_rate_limit_us", 1000 if low_power or gaming else 0)
            for level in ("low", "high"):
                request(hint, f"{walt}/adaptive_{level}_freq", 0)
        game_background = "0-3" if low_power else "0-4"
        request(hint, "/dev/cpuset/system-background/cpus", game_background if gaming else "0-5")
        request(hint, "/dev/cpuset/foreground/cpus", "0-4" if gaming else "0-7")
        if params.minimum != FLOOR:
            request(hint, f"{CPU}/bus_dcvs/DDR/boost_freq", 2092000)
        if boost:
            request(hint, "/proc/sys/walt/sched_boost", 1)

    for preset, (apps, games) in PRESETS.items():
        for mode, app in apps.items():
            boost = preset != "LP" and mode != "POWERSAVE"
            profile(preset, mode + "_ACTIVE", app, boost=boost)
            auto = mode == "POWERSAVE" or (mode == "BALANCE" and preset != "EP")
            idle_speed = (0, 0)
            if mode in ("PERFORMANCE", "FAST"):
                idle_speed = (1113600, 1132800)
                if preset == "LP":
                    idle_speed = (883200 if mode == "PERFORMANCE" else 1113600, 1017600)
            idle = Profile(app.minimum if mode == "FAST" else FLOOR, app.maximum, idle_speed)
            profile(preset, mode + "_IDLE", idle, auto=auto, boost=boost and mode == "FAST")
            profile(preset, mode + "_GAME", games[mode])
        profile(preset, "CAMERA_ACTIVE",
                Profile((2496000, 3398400), UNLIMITED, (1113600, 1382400)))
        profile(preset, "CAMERA_IDLE",
                Profile((1996800, 2880000), UNLIMITED, (1113600, 1132800)))
    # libperfmgr 选择首个有效值，启动提示优先，其次为放宽后的安装上限。
    maximum = cap_node["Values"]
    maximum[base_values:] = sorted(maximum[base_values:], key=caps.__getitem__, reverse=True)
    return config


if __name__ == "__main__":
    source, output = map(Path, sys.argv[1:])
    output.write_text(json.dumps(generate(json.loads(source.read_text())), indent=2) + "\n")
