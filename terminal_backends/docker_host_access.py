"""Whether a Docker sandbox's run settings reach the host.

The approval gate skips its prompts and the hardline floor for an isolated Docker sandbox, so every
route to host files or host namespaces has to count: a bind in ``docker_volumes``, and the flags
``docker_extra_args`` passes verbatim to ``docker run`` (``-v``/``--mount`` binds, the Docker socket,
``--privileged``, host namespaces, added capabilities, devices, another container's volumes).
"""

# Flags that reach the host whatever their value.
_HOST_FLAGS = frozenset({"--privileged", "--cap-add", "--device", "--volumes-from"})
# Namespace flags that reach the host when their value is ``host``.
_NAMESPACE_FLAGS = frozenset({"--pid", "--userns", "--ipc", "--uts", "--cgroupns"})
_VOLUME_FLAGS = frozenset({"-v", "--volume"})
# Flags that take a value: their next argv entry is that value, never a flag of its own.
_VALUE_FLAGS = _VOLUME_FLAGS | _NAMESPACE_FLAGS | (_HOST_FLAGS - {"--privileged"}) | {"--mount"}


def volume_uses_host_path(volume_spec: str) -> bool:
    """True when a ``-v`` spec bind-mounts a host path (a named volume does not)."""
    if not isinstance(volume_spec, str):
        return False
    vol = volume_spec.strip()
    return bool(vol) and (
        vol.startswith(("/", "~", "./", "../")) or
        (len(vol) >= 3 and vol[1] == ":" and vol[2] in ("/", "\\"))
    )


def _mount_uses_host(spec: str) -> bool:
    """A ``--mount`` spec that binds a host path: ``type=bind``, or a local volume backed by a
    host ``device=`` (``volume-opt=device=/path``)."""
    fields = [field.strip().lower() for field in spec.split(",")]
    return "type=bind" in fields or any(field.startswith("volume-opt=device=") for field in fields)


def _flag_grants_host(flag: str, value: str | None) -> bool:
    if flag in _HOST_FLAGS:
        return flag != "--privileged" or value in (None, "", "true")
    if flag in _NAMESPACE_FLAGS:
        return (value or "").strip().lower() == "host"
    if flag in _VOLUME_FLAGS:
        return value is None or volume_uses_host_path(value)
    if flag == "--mount":
        return value is None or _mount_uses_host(value)
    return False


def _split_flags(args: list) -> list[tuple[str, str | None]]:
    """``(flag, value)`` pairs from argv: ``--flag=value``, ``--flag value``, ``-vVALUE`` and ``-v VALUE``."""
    pairs: list[tuple[str, str | None]] = []
    items = [arg for arg in args if isinstance(arg, str)]
    i = 0
    while i < len(items):
        arg = items[i].strip()
        i += 1
        if arg.startswith("--") and "=" in arg:
            flag, value = arg.split("=", 1)
            pairs.append((flag, value))
        elif arg.startswith("-v") and not arg.startswith("--") and len(arg) > 2:
            pairs.append(("-v", arg[2:]))
        elif arg in _VALUE_FLAGS:
            pairs.append((arg, items[i] if i < len(items) else None))
            i += 1
        else:
            pairs.append((arg, None))
    return pairs


def extra_args_grant_host_access(extra_args) -> bool:
    """True when ``docker_extra_args`` binds host paths or the Docker socket, or grants host privileges
    or namespaces. An unreadable value (not a list) counts as host access: never claim isolation that
    the arguments could not confirm."""
    if not extra_args:
        return False
    if not isinstance(extra_args, (list, tuple)):
        return True
    return any(_flag_grants_host(flag, value) for flag, value in _split_flags(list(extra_args)))
