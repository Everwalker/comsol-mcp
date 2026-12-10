"""Behavior regression for Windows private-desktop COMSOL WPF launch parameters.

Hardware-accelerated COMSOL WPF content can render blank on a non-switched
private desktop; launching with -disablehwacceleration produced real rendered
content in the w26 production captures on COMSOL 6.3.0.290 and 6.4.0.293,
with the option as the first token after comsol.exe.  Every Windows
private-desktop COMSOL WPF launch path must carry that option exactly at that
verified token position, so the shared enforcement point in
comsol_mcp._desktop_windows is pinned here.  These tests are pure argv policy
and run on any platform; the Session-1 launch owner in
comsol_mcp._desktop_windows_launch routes its measured argv through this
enforcement before pinning, granting, and Process Create.
"""
from __future__ import annotations

import pytest

from comsol_mcp._desktop_service import DesktopOperationError
from comsol_mcp._desktop_windows import (
    COMSOL_WPF_HWACCELERATION_DISABLE_FLAG as FLAG,
    enforce_comsol_wpf_launch_command,
)

COMSOL_EXE = r"C:\Program Files\COMSOL\COMSOL64\Multiphysics\bin\win64\comsol.exe"
CLIENT_EXE = r"C:\Program Files\COMSOL\COMSOL64\Multiphysics\bin\win64\comsolmphclient.exe"
SERVER_EXE = r"C:\Program Files\COMSOL\COMSOL64\Multiphysics\bin\win64\comsolmphserver.exe"
BATCH_EXE = r"C:\Program Files\COMSOL\COMSOL64\Multiphysics\bin\win64\comsolbatch.exe"


def test_flag_token_is_the_exact_documented_option():
    assert FLAG == "-disablehwacceleration"


def test_flag_is_inserted_immediately_after_the_launcher_when_absent():
    command = [COMSOL_EXE]
    result = enforce_comsol_wpf_launch_command(command)
    assert result == [COMSOL_EXE, FLAG]
    assert command == [COMSOL_EXE]


def test_target_arguments_keep_their_order_after_the_option():
    result = enforce_comsol_wpf_launch_command([COMSOL_EXE, r"C:\models\pump.mph"])
    assert result == [COMSOL_EXE, FLAG, r"C:\models\pump.mph"]


def test_enforcement_is_idempotent_across_repeated_launch_paths():
    once = enforce_comsol_wpf_launch_command([COMSOL_EXE, "-mpcu", "2"])
    twice = enforce_comsol_wpf_launch_command(once)
    assert twice == once == [COMSOL_EXE, FLAG, "-mpcu", "2"]


def test_an_already_present_flag_is_not_duplicated_and_inputs_stay_untouched():
    command = [COMSOL_EXE, FLAG, r"C:\m.mph"]
    result = enforce_comsol_wpf_launch_command(command)
    assert result == [COMSOL_EXE, FLAG, r"C:\m.mph"]
    result.append("mutated")
    assert command == [COMSOL_EXE, FLAG, r"C:\m.mph"]


def test_case_variant_of_the_option_is_canonicalized_at_the_first_position():
    result = enforce_comsol_wpf_launch_command([COMSOL_EXE, "-DisableHWAcceleration", r"C:\m.mph"])
    assert result == [COMSOL_EXE, FLAG, r"C:\m.mph"]


def test_flag_after_the_target_moves_to_the_w26_verified_position():
    # The w26 captures only verified the option immediately after comsol.exe.
    # A later-positioned occurrence is not carried through unverified; the
    # enforcement normalizes every launch to the measured token position.
    result = enforce_comsol_wpf_launch_command([COMSOL_EXE, r"C:\models\pump.mph", FLAG])
    assert result == [COMSOL_EXE, FLAG, r"C:\models\pump.mph"]


def test_moving_the_flag_keeps_every_other_token_in_relative_order():
    result = enforce_comsol_wpf_launch_command(
        [COMSOL_EXE, r"C:\models\pump.mph", "-mpcu", "2", "-disablehwacceleration"])
    assert result == [COMSOL_EXE, FLAG, r"C:\models\pump.mph", "-mpcu", "2"]


def test_case_variant_after_the_target_is_moved_and_canonicalized():
    result = enforce_comsol_wpf_launch_command(
        [COMSOL_EXE, r"C:\m.mph", "-DISABLEHWACCELERATION", "-mpcu", "2"])
    assert result == [COMSOL_EXE, FLAG, r"C:\m.mph", "-mpcu", "2"]


def test_client_image_is_also_an_enforced_wpf_desktop_launch_path():
    assert enforce_comsol_wpf_launch_command([CLIENT_EXE]) == [CLIENT_EXE, FLAG]


def test_tuple_commands_return_an_independent_list():
    result = enforce_comsol_wpf_launch_command((COMSOL_EXE,))
    assert result == [COMSOL_EXE, FLAG]
    assert isinstance(result, list)


@pytest.mark.parametrize("image", [
    SERVER_EXE,
    BATCH_EXE,
    r"C:\Windows\System32\notepad.exe",
    "comsollauncher",
    "comsolcluster.exe",
])
def test_headless_batch_and_unobserved_images_are_refused(image):
    with pytest.raises(DesktopOperationError) as raised:
        enforce_comsol_wpf_launch_command([image, r"C:\m.mph"])
    assert raised.value.code == "DESKTOP_LAUNCH_NOT_WPF_DESKTOP"


def test_image_match_is_case_insensitive_on_windows_basenames_with_either_separator():
    assert enforce_comsol_wpf_launch_command(["C:/COMSOL/bin/win64/COMSOL.EXE"]) == ["C:/COMSOL/bin/win64/COMSOL.EXE", FLAG]
    assert enforce_comsol_wpf_launch_command(["comsol.exe"]) == ["comsol.exe", FLAG]


def test_only_the_exact_token_counts_and_repeats_are_refused():
    result = enforce_comsol_wpf_launch_command([COMSOL_EXE, "--disablehwacceleration"])
    assert result == [COMSOL_EXE, FLAG, "--disablehwacceleration"]
    with pytest.raises(DesktopOperationError) as raised:
        enforce_comsol_wpf_launch_command([COMSOL_EXE, FLAG, "-foo", FLAG])
    assert raised.value.code == "DESKTOP_LAUNCH_COMMAND_INVALID"


@pytest.mark.parametrize("command", [
    [],
    "",
    "comsol.exe",
    (COMSOL_EXE, 5),
    [COMSOL_EXE, 5],
    [COMSOL_EXE, "\x00"],
    ["\x00comsol.exe"],
])
def test_malformed_commands_are_refused_without_enforcement(command):
    with pytest.raises(DesktopOperationError) as raised:
        enforce_comsol_wpf_launch_command(command)
    assert raised.value.code == "DESKTOP_LAUNCH_COMMAND_INVALID"
