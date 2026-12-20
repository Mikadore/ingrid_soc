"""Start the Spade LSP against this repository's nested Swim project.

The VS Code extension sends the workspace folder as the LSP root URI. The
Spade language server uses that URI to locate ``swim.toml``, so changing only
the server process working directory is not enough when the repository root
is open. This proxy adjusts the initialize request and runs Swim from
``src/spade``.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path


PROJECT_DIR = Path(__file__).resolve().parents[1] / "src" / "spade"


def read_frame(stream):
    headers = []
    while True:
        line = stream.readline()
        if not line:
            if not headers:
                return None
            raise EOFError("incomplete LSP message headers")
        if line in (b"\r\n", b"\n"):
            separator = line
            break
        headers.append(line)

    content_length = None
    for line in headers:
        name, colon, value = line.partition(b":")
        if colon and name.strip().lower() == b"content-length":
            content_length = int(value.strip())
            break
    if content_length is None:
        raise ValueError("LSP message has no Content-Length header")

    body = stream.read(content_length)
    if len(body) != content_length:
        raise EOFError("incomplete LSP message body")
    return headers, separator, body


def encode_frame(headers, separator, body):
    return b"".join(headers) + separator + body


def rewrite_initialize(frame):
    headers, separator, body = frame
    try:
        message = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return frame

    if not isinstance(message, dict) or message.get("method") != "initialize":
        return frame

    params = message.get("params")
    if not isinstance(params, dict):
        return frame

    params["rootUri"] = PROJECT_DIR.as_uri()
    params["rootPath"] = str(PROJECT_DIR)
    body = json.dumps(message, separators=(",", ":")).encode("utf-8")

    updated_headers = []
    content_length_updated = False
    for line in headers:
        name, colon, _ = line.partition(b":")
        if colon and name.strip().lower() == b"content-length":
            newline = b"\r\n" if line.endswith(b"\r\n") else b"\n"
            updated_headers.append(b"Content-Length: " + str(len(body)).encode() + newline)
            content_length_updated = True
        else:
            updated_headers.append(line)
    if not content_length_updated:
        updated_headers.insert(0, b"Content-Length: " + str(len(body)).encode() + b"\r\n")

    return updated_headers, separator, body


def main():
    if not (PROJECT_DIR / "swim.toml").is_file():
        print(f"Spade LSP proxy: missing {PROJECT_DIR / 'swim.toml'}", file=sys.stderr)
        return 1

    try:
        server = subprocess.Popen(
            ["swim", "lsp"],
            cwd=PROJECT_DIR,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
    except OSError as error:
        print(f"Spade LSP proxy: could not start Swim: {error}", file=sys.stderr)
        return 1

    def forward_client_messages():
        try:
            while True:
                frame = read_frame(sys.stdin.buffer)
                if frame is None:
                    break
                server.stdin.write(encode_frame(*rewrite_initialize(frame)))
                server.stdin.flush()
        except (BrokenPipeError, OSError, EOFError, ValueError) as error:
            if not isinstance(error, (BrokenPipeError, EOFError)):
                print(f"Spade LSP proxy: client forwarding stopped: {error}", file=sys.stderr)
        finally:
            try:
                server.stdin.close()
            except OSError:
                pass

    input_thread = threading.Thread(target=forward_client_messages, daemon=True)
    input_thread.start()

    try:
        while True:
            frame = read_frame(server.stdout)
            if frame is None:
                break
            sys.stdout.buffer.write(encode_frame(*frame))
            sys.stdout.buffer.flush()
    except (BrokenPipeError, OSError, EOFError, ValueError) as error:
        if not isinstance(error, (BrokenPipeError, EOFError)):
            print(f"Spade LSP proxy: server forwarding stopped: {error}", file=sys.stderr)
    finally:
        if server.poll() is None:
            server.terminate()
        try:
            server.wait(timeout=2)
        except subprocess.TimeoutExpired:
            server.kill()
            server.wait()

    return server.returncode or 0


if __name__ == "__main__":
    raise SystemExit(main())
