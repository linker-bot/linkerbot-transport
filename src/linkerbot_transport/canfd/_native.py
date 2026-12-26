"""CAN FD settings and wire frames shared by the C++ runtime and raw adapter."""

from __future__ import annotations

from typing import Any

from linkerbot_transport.errors import TransportError, ValidationError

from .types import CANFDMessage, dlc_to_length, length_to_dlc


def driver_options(interface, bus_options, timing) -> dict[str, str]:
    """Translate serial settings and PCAN timing for the native driver factory."""
    options = {name: str(value) for name, value in dict(bus_options or ()).items()}
    if interface == "pcan" and timing is not None:
        for name, value in dict(timing).items():
            if name in options and str(value) != options[name]:
                raise ValidationError(f"conflicting PCAN bit timing for {name}")
            options[name] = str(value)
    return options


def open_args(key):
    """Build a native profile without loading a library or reconfiguring a link."""
    from linkerbot_transport._python_can import canonical_channel

    from .transport import CANFDTransportKey, SocketCANFDTransportKey

    if isinstance(key, CANFDTransportKey):
        config = key.config
        options = {
            "config": str(config.config),
            "model": str(config.model),
            "cantype": str(config.cantype),
        }
        if key.library_path is not None:
            options["library_path"] = key.library_path
        return (
            "minicanfd",
            f"{key.device_index}:{key.channel_index}",
            config.nom_baud,
            False,
            options,
            True,
            config.dat_baud,
        )
    if isinstance(key, SocketCANFDTransportKey):
        interface, options = "socketcan", {}
    else:
        interface = key.interface
        options = driver_options(interface, key.bus_options, key.timing)
    return (
        interface,
        canonical_channel(interface, key.channel),
        key.bitrate,
        key.receive_own_messages,
        options,
        key.fd,
        key.data_bitrate if key.fd else 0,
    )


def prepare_channel(key):
    """Run the SocketCAN link checks only when opening a new physical channel."""
    from .socketcan_backend import ensure_link_state
    from .transport import SocketCANFDTransportKey

    if (
        isinstance(key, SocketCANFDTransportKey)
        or getattr(key, "interface", None) == "socketcan"
    ):
        ensure_link_state(
            key.channel,
            key.bitrate,
            key.data_bitrate,
            key.fd,
            auto_reconfigure=getattr(key, "auto_reconfigure", False),
        )


def encode(message: CANFDMessage, key: Any) -> tuple[int, bool, bytes, int]:
    """Resolve flags before padding to the exact wire length, including explicit DLC."""
    if not isinstance(message, CANFDMessage):
        raise ValidationError("expected a CANFDMessage")
    fd = getattr(key, "fd", True)
    flags = message.frame_type
    if flags is None:
        flags = key.config.frame_type if hasattr(key, "config") else (0x04 if fd else 0)
    if flags & ~0x0C:
        raise ValidationError("CAN FD supports only FD and BRS FrameType bits")
    if flags & 0x08 and not flags & 0x04:
        raise ValidationError("FrameType BRS bit requires the CAN FD bit")
    if flags & 0x04 and not fd:
        raise ValidationError("CAN FD message cannot be sent with fd=False")
    dlc = message.dlc if message.dlc is not None else length_to_dlc(len(message.data))
    if not flags & 0x04 and dlc > 8:
        raise ValidationError("classic CAN frames cannot use a DLC greater than 8")
    data = message.data.ljust(dlc_to_length(dlc), b"\x00")
    return message.arbitration_id, message.is_extended_id, data, flags


def decode(identifier, extended, data, flags, timestamp, is_rx, epoch_s=None):
    """Keep device ticks intact and expose native system timestamps in microseconds."""
    if dlc_to_length(length_to_dlc(len(data))) != len(data):
        raise TransportError("invalid CAN FD payload length from native driver")
    if not flags & 0x04 and (len(data) > 8 or flags & 0x08):
        raise TransportError("invalid classic CAN flags from native driver")
    if timestamp is None and epoch_s is not None:
        timestamp = int(epoch_s * 1_000_000)
    return CANFDMessage._from_bus(
        is_rx=is_rx,
        arbitration_id=identifier,
        data=data,
        is_extended_id=extended,
        frame_type=flags,
        timestamp=timestamp,
    )
