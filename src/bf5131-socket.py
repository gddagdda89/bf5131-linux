#!/usr/bin/env python3
# SPDX-License-Identifier: LGPL-2.1-or-later
"""Socket bridge for the experimental BF5131 matcher."""

import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import threading

ROOT = Path(__file__).resolve().parents[1]


def serve(connection):
    with connection:
        connection.settimeout(10)
        mode = b""
        while not mode.endswith(b"\n") and len(mode) < 3:
            part = connection.recv(1)
            if not part:
                return
            mode += part
        if mode not in (b"E\n", b"V\n"):
            return
        connection.settimeout(None)
        command = [str(ROOT / ".venv/bin/python"), str(ROOT / "src/bf5131-vendor-test.py"),
                   "--driver-enroll" if mode == b"E\n" else "--driver-verify"]
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as process:
            def forward_input():
                try:
                    while True:
                        data = connection.recv(16384)
                        if not data:
                            break
                        process.stdin.write(data)
                        process.stdin.flush()
                except (OSError, BrokenPipeError, ValueError):
                    pass
                finally:
                    try:
                        process.stdin.close()
                    except OSError:
                        pass

            incoming = threading.Thread(target=forward_input, daemon=True)
            incoming.start()
            try:
                while True:
                    data = os.read(process.stdout.fileno(), 16384)
                    if not data:
                        break
                    connection.sendall(data)
            except OSError:
                pass
            finally:
                if process.poll() is None:
                    process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                incoming.join(timeout=2)


def main():
    if len(sys.argv) != 2:
        raise SystemExit("Usage: bf5131-socket.py SOCKET_PATH")
    path = Path(sys.argv[1])
    if not path.is_absolute():
        raise SystemExit("Socket path must be absolute")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(path))
        os.chmod(path, 0o600)
        listener.listen(1)
        try:
            while True:
                connection, _ = listener.accept()
                _, uid, _ = struct.unpack("3i", connection.getsockopt(
                    socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
                if uid != os.geteuid():
                    connection.close()
                    continue
                try:
                    serve(connection)
                except (OSError, subprocess.SubprocessError) as error:
                    print(f"BF5131 connection failed: {error}", file=sys.stderr)
        finally:
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
