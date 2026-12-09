"""JSON messages on the same user's Windows named pipes."""

import json
import time


class PipeError(RuntimeError):
    def __init__(self, name, error, *, may_have_sent=False):
        super().__init__(f"{name}: {error}")
        self.may_have_sent = may_have_sent
        self.code = {
            2: "pipe_missing", 5: "access_denied", 109: "pipe_closed", 231: "pipe_busy",
            232: "pipe_closed", 233: "pipe_closed",
        }.get(getattr(error, "winerror", None), "timeout" if isinstance(error, TimeoutError) else "pipe_error")


class BridgeError(ValueError):
    def __init__(self, code, message):
        super().__init__(f"{code}: {message}")
        self.code = code


class MatchEnded(RuntimeError):
    """The game ended the match associated with this session."""


class ObservationUnavailable(TimeoutError):
    def __init__(self, channel, error):
        super().__init__(f"{channel}: {error}")
        self.channel = channel
        self.code = getattr(error, "code", "timeout")


def exchange(name, request, *, timeout=5):
    if timeout <= 0:
        raise PipeError(name, TimeoutError("no time remains to send the request"))
    try:
        import pywintypes
        import win32file
        import win32pipe
    except ImportError as error:
        raise PipeError(name, "AoE2Control requires Windows and pywin32") from error

    address = "\\\\.\\pipe\\" + name
    data = json.dumps(request, separators=(",", ":"), allow_nan=False).encode("utf-8")
    deadline = time.monotonic() + timeout
    handle = None
    started_write = False
    try:
        handle = win32file.CreateFile(address, 0xC0000000, 0, None, 3, 0, None)
        win32pipe.SetNamedPipeHandleState(handle, win32pipe.PIPE_READMODE_MESSAGE, None, None)
        started_write = True
        status, length = win32file.WriteFile(handle, data)
        if status or length != len(data):
            raise OSError("incomplete pipe write")

        while not win32pipe.PeekNamedPipe(handle, 0)[1]:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("waiting for the pipe response timed out")
            time.sleep(min(0.008, remaining))

        response = bytearray()
        while True:
            status, block = win32file.ReadFile(handle, 65536)
            response.extend(block)
            if len(response) > 16 * 1024 * 1024:
                raise OSError("pipe response exceeds the protocol limit")
            if status == 0:
                break
            if status != 234:  # ERROR_MORE_DATA
                raise OSError(f"pipe read returned status {status}")
        result = json.loads(response)
        if not isinstance(result, dict):
            raise ValueError("pipe response must be a JSON object")
        return result
    except (pywintypes.error, OSError, ValueError) as error:
        raise PipeError(name, error, may_have_sent=started_write) from error
    finally:
        if handle is not None:
            handle.Close()


class AgentBridge:
    def __init__(self, io=exchange):
        self._io = io
        self.session = None

    def call(self, operation, payload=None, *, timeout=5):
        body = dict(contract_version=3, operation=operation, payload=payload or {})
        if operation not in ("status", "open"):
            body["session"] = self.session
        result = self._io("AoE2ControlAgentV3.P1", body, timeout=timeout)
        if result.get("ok") is True and isinstance(result.get("data"), dict):
            return result["data"]
        if result.get("ok") is False and isinstance(result.get("error"), dict):
            error = result["error"]
            raise BridgeError(error.get("code", "bridge_error"), error.get("message", ""))
        raise PipeError("AoE2Control Agent Bridge", "invalid response envelope", may_have_sent=True)

    def open(self, *, timeout=5):
        data = self.call("open", {"client_name": "AoE2 Pilot"}, timeout=timeout)
        self.session = data["session"]
        return data

    def close(self):
        if self.session is not None:
            try:
                self.call("close", timeout=1)
            finally:
                self.session = None
