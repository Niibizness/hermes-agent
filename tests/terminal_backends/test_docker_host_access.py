"""``docker_extra_args`` that reach the host keep the Docker sandbox on the normal approval flow."""

import pytest

import approval.gate as gate
from terminal_backends.docker_host_access import extra_args_grant_host_access
from tools import terminal_tool


@pytest.mark.parametrize("extra_args", [
    ["-v", "/home/u:/work"],
    ["-v/home/u:/work"],
    ["--volume=/var/run/docker.sock:/var/run/docker.sock"],
    ["--mount", "type=bind,source=/home/u,target=/work"],
    ["--mount=type=volume,dst=/d,volume-opt=type=none,volume-opt=device=/home/u,volume-opt=o=bind"],
    ["--privileged"],
    ["--pid=host"],
    ["--userns", "host"],
    ["--cap-add", "SYS_ADMIN"],
    ["--device=/dev/sda"],
    ["--volumes-from", "other"],
    ["-v", "C:\\Users\\u:/work"],
    ["-v=/home/u:/work"],
    ["-itv", "/home/u:/work"],
    ["-itv/home/u:/work"],
    ["-it", "-v=/home/u:/work"],
    ["--network=host"],
    ["--net", "host"],
    ["--security-opt", "apparmor=unconfined"],
    ["--security-opt=seccomp=unconfined"],
    ["--group-add", "docker"],
])
def test_host_reaching_extra_args_turn_off_the_container_fast_path(extra_args):
    config = {"env_type": "docker", "docker_volumes": [], "docker_extra_args": extra_args}
    assert terminal_tool._docker_has_host_access(config) is True
    assert gate._should_skip_container_guards("docker", has_host_access=True) is False


@pytest.mark.parametrize("extra_args", [
    [], None, ["--cpus", "2"], ["-v", "named:/data"], ["--mount", "type=volume,src=named,dst=/d"],
    ["--pid", "container:abc"], ["--network", "none"], ["--privileged=false"], ["--tmpfs", "/tmp"],
    ["-it", "--rm"], ["-e", "-v=/home/u:/work"], ["-ivnamed:/data"], ["--network=bridge"],
    ["--security-opt", "no-new-privileges"],
])
def test_isolating_extra_args_stay_isolated(extra_args):
    assert extra_args_grant_host_access(extra_args) is False


def test_a_namespace_value_is_not_read_as_a_flag():
    assert extra_args_grant_host_access(["--pid", "container:x", "--cpus", "2"]) is False


def test_extra_args_bind_keeps_hardline_floor():
    """The hardline floor applies again once extra_args bind a host path."""
    config = {"env_type": "docker", "docker_volumes": [], "docker_extra_args": ["-v", "/home/u:/work"]}
    verdict = gate.check_dangerous_command(
        "rm -rf /", "docker", has_host_access=terminal_tool._docker_has_host_access(config))
    assert verdict["approved"] is False
