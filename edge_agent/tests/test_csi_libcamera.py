"""Тесты обнаружения и захвата кадров с CSI-камер через libcamera/rpicam."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import edge_agent.hardware as hw

SAMPLE_IMX708_OUTPUT = """Available cameras
-----------------
0 : imx708 [4608x2592 10-bit RGGB] (/base/axi/pcie@1000120000/rp1/i2c@80000/imx708@1a)
    Modes: 'SRGGB10_CSI2P' : 1536x864 [120.13 fps - (768, 432)/3072x1728 crop]
                             2304x1296 [56.03 fps - (0, 0)/4608x2592 crop]
                             4608x2592 [14.35 fps - (0, 0)/4608x2592 crop]
1 : uvcvideo [1280x720] (/base/axi/pcie@1000120000/rp1/usb@300000-2:1.0-046d:0825)
    Modes: 'YUYV' : 1280x720 [30.00 fps]
"""


def test_parse_libcamera_list_output_imx708_skips_usb_and_crop() -> None:
    entries = hw.parse_libcamera_list_output(SAMPLE_IMX708_OUTPUT)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["index"] == 0
    assert entry["sensor"] == "imx708"
    assert entry["hardware_id"] == "libcamera-0-imx708"
    assert entry["auto_name"] == "RPi CSI imx708 (cam 0)"
    assert entry["modes"] == ["1536x864", "2304x1296", "4608x2592"]
    assert hw._pick_libcamera_capture_size(entry) == (2304, 1296)


def test_libcamera_id_helpers_and_v4l2_filter() -> None:
    assert hw.is_libcamera_id("libcamera-0-imx708") is True
    assert hw.parse_libcamera_camera_index("libcamera-0-imx708") == 0
    assert hw.is_libcamera_id("usb-046d_0825_16D5BAA0-video-index0") is False
    assert hw.is_system_v4l2_name("libcamera-0-imx708") is False
    assert hw.is_system_v4l2_name("RPi CSI imx708 (cam 0)") is False


def test_capture_frame_uses_rpicam_still_and_returns_jpeg() -> None:
    manager = hw.HardwareManager(mode="mock", mock_cameras=False)
    assert manager.resolve_device_path("libcamera-0-imx708") is None

    fake_jpeg = b"\xff\xd8\xff\xe0fake-jpeg-data\xff\xd9"
    captured_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs):
        captured_cmds.append(list(cmd))
        out_idx = cmd.index("-o") + 1
        Path(cmd[out_idx]).write_bytes(fake_jpeg)
        return MagicMock(returncode=0, stdout="", stderr="")

    with (
        patch(
            "edge_agent.hardware.find_rpicam_binary",
            return_value="/usr/bin/rpicam-still",
        ),
        patch(
            "edge_agent.hardware.scan_libcamera_cameras",
            return_value=hw.parse_libcamera_list_output(SAMPLE_IMX708_OUTPUT),
        ),
        patch("edge_agent.hardware.subprocess.run", side_effect=fake_run),
    ):
        profile = manager.get_camera_profile("libcamera-0-imx708")
        assert profile.max_width == 2304
        assert profile.max_height == 1296
        assert profile.has_autofocus is True

        data = manager.capture_frame("libcamera-0-imx708")
        assert data == fake_jpeg

    assert len(captured_cmds) == 1
    cmd = captured_cmds[0]
    assert cmd[0] == "/usr/bin/rpicam-still"
    assert "--camera" in cmd and cmd[cmd.index("--camera") + 1] == "0"
    assert "--width" in cmd and cmd[cmd.index("--width") + 1] == "2304"
    assert "--height" in cmd and cmd[cmd.index("--height") + 1] == "1296"


def test_live_stream_uses_rpicam_still_and_skips_ustreamer() -> None:
    import time

    from edge_agent.live_stream import LiveStreamManager

    live = LiveStreamManager(mode="mock", mock_cameras=False)
    assert live._resolve_dev_path("libcamera-0-imx708") is None

    fake_jpeg = b"\xff\xd8\xff\xe0live-csi-jpeg\xff\xd9"
    captured_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs):
        captured_cmds.append(list(cmd))
        out_idx = cmd.index("-o") + 1
        Path(cmd[out_idx]).write_bytes(fake_jpeg)
        return MagicMock(returncode=0, stdout="", stderr="")

    with (
        patch("edge_agent.live_stream.shutil.which", return_value="/usr/bin/ustreamer"),
        patch("edge_agent.live_stream.subprocess.Popen") as mock_popen,
        patch("edge_agent.live_stream.threading.Thread") as mock_thread,
    ):
        assert live.start(
            "libcamera-0-imx708", width=1536, height=864, pixel_format="MJPG"
        )
        mock_popen.assert_not_called()
        mock_thread.assert_called_once()
        assert live.stream_url is None

    live._started_at = time.monotonic()
    live._has_delivered_frame = False
    with patch(
        "edge_agent.live_stream.find_rpicam_binary",
        return_value="/usr/bin/rpicam-still",
    ):
        assert live._should_mark_offline_now() is False
    with patch("edge_agent.live_stream.find_rpicam_binary", return_value=None):
        assert live._should_mark_offline_now() is True

    with (
        patch(
            "edge_agent.live_stream.find_rpicam_binary",
            return_value="/usr/bin/rpicam-still",
        ),
        patch("edge_agent.live_stream.subprocess.run", side_effect=fake_run),
    ):
        frame = live._generate_frame()

    assert frame == fake_jpeg
    assert live._last_raw_frame == fake_jpeg
    assert live.device_online is True
    assert len(captured_cmds) == 1
    assert captured_cmds[0][0] == "/usr/bin/rpicam-still"
    assert "--camera" in captured_cmds[0]
    assert captured_cmds[0][captured_cmds[0].index("--camera") + 1] == "0"
    assert captured_cmds[0][captured_cmds[0].index("--width") + 1] == "1536"
    assert captured_cmds[0][captured_cmds[0].index("--height") + 1] == "864"


def test_scan_cameras_calls_libcamera_with_explicit_default_sys_dir() -> None:
    manager = hw.HardwareManager(mode="mock", mock_cameras=False)
    sample = hw.parse_libcamera_list_output(SAMPLE_IMX708_OUTPUT)
    with patch("edge_agent.hardware.scan_libcamera_cameras", return_value=sample):
        cams = manager.scan_cameras(
            v4l_by_id_dir=Path("/dev/v4l/by-id"),
            sys_dir=Path("/sys"),
        )
    assert any(c.hardware_id == "libcamera-0-imx708" for c in cams)


def test_normalize_standard_720p_downscale_and_upscale() -> None:
    cv2 = __import__("pytest").importorskip("cv2")
    np = __import__("pytest").importorskip("numpy")

    for src_w, src_h, exp_w, exp_h in (
        (2304, 1296, 1280, 720),
        (3840, 2160, 1280, 720),
        (320, 240, 960, 720),
        (1280, 960, 960, 720),
    ):
        img = np.zeros((src_h, src_w, 3), dtype=np.uint8)
        ok, enc = cv2.imencode(".jpg", img)
        assert ok
        out = hw.normalize_jpeg_to_standard_height(enc.tobytes())
        dec = cv2.imdecode(np.frombuffer(out, dtype=np.uint8), cv2.IMREAD_COLOR)
        assert dec is not None
        assert (dec.shape[1], dec.shape[0]) == (exp_w, exp_h)

    # Уже 720p возвращается без перекодирования
    img720 = np.zeros((720, 1280, 3), dtype=np.uint8)
    ok, enc720 = cv2.imencode(".jpg", img720)
    assert ok
    raw720 = enc720.tobytes()
    assert hw.normalize_jpeg_to_standard_height(raw720) == raw720


def test_capture_csi_resizes_real_1296p_jpeg_to_720p() -> None:
    cv2 = __import__("pytest").importorskip("cv2")
    np = __import__("pytest").importorskip("numpy")

    manager = hw.HardwareManager(mode="mock", mock_cameras=False)
    img = np.full((1296, 2304, 3), 120, dtype=np.uint8)
    ok, enc = cv2.imencode(".jpg", img)
    assert ok
    big_jpeg = enc.tobytes()

    def fake_run(cmd: list[str], **kwargs):
        Path(cmd[cmd.index("-o") + 1]).write_bytes(big_jpeg)
        return MagicMock(returncode=0, stdout="", stderr="")

    with (
        patch(
            "edge_agent.hardware.find_rpicam_binary",
            return_value="/usr/bin/rpicam-still",
        ),
        patch(
            "edge_agent.hardware.scan_libcamera_cameras",
            return_value=hw.parse_libcamera_list_output(SAMPLE_IMX708_OUTPUT),
        ),
        patch("edge_agent.hardware.subprocess.run", side_effect=fake_run),
    ):
        data = manager.capture_frame("libcamera-0-imx708")

    dec = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    assert dec is not None
    assert (dec.shape[1], dec.shape[0]) == (1280, 720)
