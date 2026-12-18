from pathlib import Path
from unittest.mock import MagicMock, patch

from edge_agent.hardware import HardwareManager, is_system_v4l2_name


def _v4l2_info_output(
    driver: str,
    card: str,
    bus_info: str,
    caps: list[str],
    device_caps: list[str],
) -> str:
    caps_lines = "\n".join(f"\t\t{c}" for c in caps)
    dev_caps_lines = "\n".join(f"\t\t{c}" for c in device_caps)
    return (
        "Driver Info:\n"
        f"\tDriver name      : {driver}\n"
        f"\tCard type        : {card}\n"
        f"\tBus info         : {bus_info}\n"
        "\tDriver version   : 6.6.51\n"
        "\tCapabilities     : 0x84a00001\n"
        f"{caps_lines}\n"
        "\tDevice Caps      : 0x04200001\n"
        f"{dev_caps_lines}\n"
    )


def test_is_system_v4l2_name_markers():
    """Системные V4L2-устройства (ISP, кодеки, CSI, loopback, metadata) надёжно отсекаются."""
    system_names = [
        "platform-1000800000.codec-video-index0",
        "platform-1000880000.pisp_be-video-index0",
        "platform-1f00128000.csi-video-index0",
        "rpi-hevc-dec",
        "pispbe-input",
        "pisp_be_output",
        "rp1-cfe-csi2_ch0",
        "bcm2835-codec-decode",
        "v4l2loopback-0",
        "UVC Camera: metadata",
        "unicam-image",
        "bcm2835-isp",
        "rpi-isp-0",
    ]
    for item in system_names:
        assert is_system_v4l2_name(item) is True, f"Ожидалось отсечение для {item!r}"

    real_usb_names = [
        "usb-046d_0825_16D5BAA0-video-index0",
        "UVC Camera (046d:0825)",
        "HD Webcam C270",
        "USB Display Camera",
    ]
    for item in real_usb_names:
        assert is_system_v4l2_name(item) is False, f"Ложное срабатывание для {item!r}"


def test_scan_cameras_rpi5_filters_by_path_and_system_nodes(tmp_path: Path):
    """На RPi 5 scan_cameras возвращает только USB UVC камеру из by-id и игнорирует by-path platform-*."""
    dev_dir = tmp_path / "dev"
    by_id_dir = dev_dir / "v4l" / "by-id"
    by_path_dir = dev_dir / "v4l" / "by-path"
    by_id_dir.mkdir(parents=True)
    by_path_dir.mkdir(parents=True)

    video0 = dev_dir / "video0"
    video19 = dev_dir / "video19"
    video20 = dev_dir / "video20"
    video21 = dev_dir / "video21"
    for node in (video0, video19, video20, video21):
        node.touch()

    (by_id_dir / "usb-046d_0825_16D5BAA0-video-index0").symlink_to(video0)
    (by_path_dir / "platform-1000800000.codec-video-index0").symlink_to(video19)
    (by_path_dir / "platform-1000880000.pisp_be-video-index0").symlink_to(video20)
    (by_path_dir / "platform-1f00128000.csi-video-index0").symlink_to(video21)

    sys_dir = tmp_path / "sys"
    bus_usb = sys_dir / "bus" / "usb"
    bus_platform = sys_dir / "bus" / "platform"
    bus_usb.mkdir(parents=True)
    bus_platform.mkdir(parents=True)

    nodes_meta = {
        "video0": ("UVC Camera (046d:0825)", bus_usb),
        "video19": ("rpi-hevc-dec", bus_platform),
        "video20": ("pispbe-input", bus_platform),
        "video21": ("rp1-cfe-csi2_ch0", bus_platform),
    }
    for node_name, (sys_name, subsys_target) in nodes_meta.items():
        node_dir = sys_dir / "class" / "video4linux" / node_name
        dev_link = node_dir / "device"
        dev_link.mkdir(parents=True)
        (node_dir / "name").write_text(sys_name, encoding="utf-8")
        (dev_link / "subsystem").symlink_to(subsys_target)

    hw = HardwareManager(
        mode="mock",
        mock_cameras=False,
        v4l_by_id_dir=by_id_dir,
        sys_dir=sys_dir,
    )
    cams = hw.scan_cameras()

    assert len(cams) == 1
    assert cams[0].hardware_id == "usb-046d_0825_16D5BAA0-video-index0"
    assert cams[0].auto_name == "UVC Camera (046d:0825)"

    assert hw.resolve_device_path("usb-046d_0825_16D5BAA0-video-index0") == str(
        video0.resolve()
    )
    assert hw.resolve_device_path("platform-1000800000.codec-video-index0") is None


def test_is_capture_video_node_v4l2_info_all_four_devices():
    """_is_capture_video_node возвращает True только для UVC Video Capture и False для RPi5 системных узлов."""
    hw = HardwareManager(mode="mock", mock_cameras=False)

    info_by_dev = {
        "/dev/video0": _v4l2_info_output(
            driver="uvcvideo",
            card="UVC Camera (046d:0825)",
            bus_info="usb-xhci-hcd.0-1",
            caps=[
                "Video Capture",
                "Metadata Capture",
                "Streaming",
                "Extended Pix Format",
                "Device Capabilities",
            ],
            device_caps=["Video Capture", "Streaming", "Extended Pix Format"],
        ),
        "/dev/video1": _v4l2_info_output(
            driver="uvcvideo",
            card="UVC Camera (046d:0825)",
            bus_info="usb-xhci-hcd.0-1",
            caps=["Video Capture", "Metadata Capture", "Streaming"],
            device_caps=["Metadata Capture", "Streaming"],
        ),
        "/dev/video19": _v4l2_info_output(
            driver="rpi-hevc-dec",
            card="rpi-hevc-dec",
            bus_info="platform:1000800000.codec",
            caps=["Video Memory-to-Memory Multiplanar", "Streaming"],
            device_caps=["Video Memory-to-Memory Multiplanar", "Streaming"],
        ),
        "/dev/video20": _v4l2_info_output(
            driver="pispbe",
            card="pispbe-input",
            bus_info="platform:1000880000.pisp_be",
            caps=["Video Output Multiplanar", "Streaming"],
            device_caps=["Video Output Multiplanar", "Streaming"],
        ),
        "/dev/video21": _v4l2_info_output(
            driver="rp1-cfe",
            card="rp1-cfe-csi2_ch0",
            bus_info="platform:1f00128000.csi",
            caps=["Video Capture Multiplanar", "Streaming"],
            device_caps=["Video Capture Multiplanar", "Streaming"],
        ),
    }

    def fake_run(cmd, **_kwargs):
        dev = cmd[2]
        res = MagicMock()
        res.returncode = 0
        res.stdout = info_by_dev[dev]
        return res

    with patch("edge_agent.hardware.subprocess.run", side_effect=fake_run):
        assert (
            hw._is_capture_video_node("/dev/video0", "UVC Camera (046d:0825)") is True
        )
        assert hw._is_capture_video_node("/dev/video1", "") is False
        assert hw._is_capture_video_node("/dev/video19", "rpi-hevc-dec") is False
        assert hw._is_capture_video_node("/dev/video19", "") is False
        assert hw._is_capture_video_node("/dev/video20", "pispbe-input") is False
        assert hw._is_capture_video_node("/dev/video20", "") is False
        assert hw._is_capture_video_node("/dev/video21", "rp1-cfe-csi2_ch0") is False
        assert hw._is_capture_video_node("/dev/video21", "") is False


def test_scan_cameras_sysfs_fallback_without_by_id_rejects_platform_nodes(
    tmp_path: Path,
):
    """При MOCK_CAMERAS=false и отсутствии /dev/v4l/by-id fallback на sysfs не пропускает platform-ноды."""
    missing_by_id = tmp_path / "dev" / "v4l" / "by-id"
    dev_dir = tmp_path / "dev"
    dev_dir.mkdir(parents=True)

    sys_dir = tmp_path / "sys"
    bus_usb = sys_dir / "bus" / "usb"
    bus_platform = sys_dir / "bus" / "platform"
    bus_usb.mkdir(parents=True)
    bus_platform.mkdir(parents=True)

    # Сначала в системе только 3 системных RPi5 устройства без USB-камеры
    sys_only_nodes = {
        "video19": ("rpi-hevc-dec", bus_platform),
        "video20": ("pispbe-input", bus_platform),
        "video21": ("rp1-cfe-csi2_ch0", bus_platform),
        "video22": ("unknown-platform-node", bus_platform),
    }
    for node_name, (sys_name, subsys_target) in sys_only_nodes.items():
        (dev_dir / node_name).touch()
        node_dir = sys_dir / "class" / "video4linux" / node_name
        dev_link = node_dir / "device"
        dev_link.mkdir(parents=True)
        (node_dir / "index").write_text("0", encoding="utf-8")
        (node_dir / "name").write_text(sys_name, encoding="utf-8")
        (dev_link / "subsystem").symlink_to(subsys_target)

    hw = HardwareManager(
        mode="mock",
        mock_cameras=False,
        v4l_by_id_dir=missing_by_id,
        sys_dir=sys_dir,
    )
    assert hw.scan_cameras() == []

    # Добавляем реальную USB UVC-камеру video0 в sysfs — должна вернуться только она
    (dev_dir / "video0").touch()
    node0 = sys_dir / "class" / "video4linux" / "video0"
    (node0 / "device").mkdir(parents=True)
    (node0 / "index").write_text("0", encoding="utf-8")
    (node0 / "name").write_text("UVC Camera (046d:0825)", encoding="utf-8")
    (node0 / "device" / "subsystem").symlink_to(bus_usb)

    uvc_info = _v4l2_info_output(
        driver="uvcvideo",
        card="UVC Camera (046d:0825)",
        bus_info="usb-xhci-hcd.0-1",
        caps=["Video Capture", "Streaming"],
        device_caps=["Video Capture", "Streaming"],
    )
    with patch(
        "edge_agent.hardware.subprocess.run",
        return_value=MagicMock(returncode=0, stdout=uvc_info),
    ):
        cams = hw.scan_cameras()

    assert len(cams) == 1
    assert cams[0].hardware_id == "video0"
    assert cams[0].auto_name == "UVC Camera (046d:0825)"


def test_scan_cameras_by_id_tolerates_missing_v4l2_ctl_but_rejects_metadata_node(
    tmp_path: Path,
):
    """Валидный usb-* в by-id не бракуется без v4l2-ctl, но отсекается при returncode==0 без Video Capture."""
    by_id_dir = tmp_path / "by-id"
    by_id_dir.mkdir(parents=True)
    (by_id_dir / "usb-046d_0825_16D5BAA0-video-index0").touch()

    hw = HardwareManager(
        mode="mock",
        mock_cameras=False,
        v4l_by_id_dir=by_id_dir,
        sys_dir=tmp_path / "sys",
    )

    with patch(
        "edge_agent.hardware.subprocess.run", side_effect=FileNotFoundError("no v4l2")
    ):
        cams = hw.scan_cameras()
        assert len(cams) == 1
        assert cams[0].hardware_id == "usb-046d_0825_16D5BAA0-video-index0"

    meta_only_info = _v4l2_info_output(
        driver="uvcvideo",
        card="UVC Camera (046d:0825)",
        bus_info="usb-xhci-hcd.0-1",
        caps=["Video Capture", "Metadata Capture"],
        device_caps=["Metadata Capture", "Streaming"],
    )
    with patch(
        "edge_agent.hardware.subprocess.run",
        return_value=MagicMock(returncode=0, stdout=meta_only_info),
    ):
        assert hw.scan_cameras() == []


def test_mock_cameras_true_still_returns_synthetic_cameras():
    """При MOCK_CAMERAS=true детерминированные mock-камеры не сломаны."""
    hw = HardwareManager(mode="mock", mock_cameras=True)
    cams = hw.scan_cameras()
    assert [c.hardware_id for c in cams] == ["mock-usb-cam-1", "mock-csi-cam-2"]
