"""Capture and timestamp the AoE2 client window."""

from uuid import uuid4

from PIL import Image

from aoe2_pilot.adapters.windows.capture import Win32CaptureBackend, WindowCapture, WindowSpec
from aoe2_pilot.adapters.windows.wgc import (
    WgcCaptureService,
    Win32WgcGeometry,
    WindowsCaptureGrabber,
    system_dpi_context,
)
from aoe2_pilot.core.frame import CoordinateMapping, Frame, WindowIdentity


def build_live_frame(captured, *, frame_id: str) -> Frame:
    """A frame captured from a real window. Image pixels are client pixels."""
    window = captured.window
    return Frame.live(
        frame_id,
        captured.captured_at,
        captured.size,
        WindowIdentity(window.handle, window.title, window.process),
        mapping=CoordinateMapping(captured.size),
        source="window",
    )


def capture_window(
    args, clock, handle=None, foreground_timeout_seconds=None, capture_timeout_seconds=None
):
    resolver = WindowCapture(Win32CaptureBackend(), clock)
    if handle is not None:
        spec = WindowSpec(handle=handle)
    elif args.window_handle is not None:
        spec = WindowSpec(handle=args.window_handle)
    else:
        spec = WindowSpec(title=args.window_title)
    foreground_timeout = args.window_wait
    if foreground_timeout_seconds is not None:
        foreground_timeout = min(foreground_timeout, foreground_timeout_seconds)
    capture_timeout = args.wgc_timeout
    if capture_timeout_seconds is not None:
        capture_timeout = min(capture_timeout, capture_timeout_seconds)
    if args.capture_backend == "wgc":
        # All WGC resolve/measure/capture calls must share one physical-pixel
        # DPI context; the CLI thread is restored in the context manager.
        with system_dpi_context():
            service = WgcCaptureService(
                resolver=resolver,
                grabber=WindowsCaptureGrabber(),
                geometry=Win32WgcGeometry(),
                clock=clock,
            )
            captured = service.capture(
                spec,
                foreground_timeout_seconds=foreground_timeout,
                timeout_seconds=capture_timeout,
            )
    else:
        captured = resolver.capture(
            spec, foreground_timeout_seconds=foreground_timeout
        )
    image = Image.frombytes(
        "RGB", captured.size, captured.pixels_bgra, "raw", "BGRX", 0, 1
    )
    frame = build_live_frame(captured, frame_id=f"frame-{uuid4().hex[:12]}")
    source = {
        "kind": "window",
        "handle": captured.window.handle,
        "title": captured.window.title,
        "client_origin": list(captured.window.client_origin),
        "client_size": list(captured.window.client_size),
        "process_id": captured.window.process_id,
        "process": captured.window.process,
        "capture_method": captured.metadata.get("capture_method", "gdi_client_dc"),
        "capture": dict(captured.metadata),
    }
    return frame, image, source, captured.capture_seconds, captured.captured_at, captured
