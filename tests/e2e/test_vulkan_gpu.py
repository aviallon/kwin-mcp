"""Regression: GPU-accelerated Vulkan Wayland clients work in a kwin-mcp session.

The session's KWin must expose linux-dmabuf (hardware OpenGL compositing) for
Mesa RADV Wayland WSI to create a swapchain. On a host with a DRM render node
this test fails if session startup silently lands on QPainter compositing; on
machines without a GPU or Vulkan ICD it skips cleanly.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from kwin_mcp.session import gpu_render_nodes

if TYPE_CHECKING:
    from collections.abc import Callable

    from kwin_mcp.core import AutomationEngine

_ICD_DIRS = (
    "/run/opengl-driver/share/vulkan/icd.d",
    "/usr/share/vulkan/icd.d",
    "/etc/vulkan/icd.d",
)


def _vulkan_icd_present() -> bool:
    candidates: list[Path] = []
    for name in ("VK_ICD_FILENAMES", "VK_DRIVER_FILES"):
        value = os.environ.get(name, "")
        candidates.extend(Path(entry) for entry in value.split(":") if entry)
    for directory in _ICD_DIRS:
        path = Path(directory)
        if path.is_dir():
            candidates.extend(path.glob("*.json"))
    return any(path.is_file() for path in candidates)


def test_vkcube_renders_with_wayland_wsi_in_virtual_session(
    engine: AutomationEngine,
    start_session: Callable[..., str],
) -> None:
    if not gpu_render_nodes():
        pytest.skip("no accessible DRM render node on this host")
    if shutil.which("vkcube") is None:
        pytest.skip("vkcube (vulkan-tools) is not installed")
    if not _vulkan_icd_present():
        pytest.skip("no Vulkan ICD installed")

    output = start_session()
    assert "Session started" in output, output
    session = engine._session
    assert session is not None
    info = session.info
    assert info is not None
    assert info.compositing_type in ("gl2", "gles"), (
        f"KWin fell back to software compositing on a GPU host:\n{output}"
    )

    globals_output = engine.wayland_info()
    assert "zwp_linux_dmabuf_v1" in globals_output, globals_output[:2000]

    result = engine.session_exec("vkcube --wsi wayland --c 60", timeout_ms=15000)
    assert "Exit code: 0" in result, result
    assert "dumped core" not in result, result
