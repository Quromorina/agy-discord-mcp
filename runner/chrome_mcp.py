#!/usr/bin/python3 -I
"""chrome-mcp: what agy starts as its "chrome-devtools" MCP server.

There is no browser and no MCP server in this container. This command only
joins its standard input and output to the Unix socket of the agy-chrome
container, where Chrome and chrome-devtools-mcp run and where every request is
checked (see chrome-mcp/server.py). It takes no argument and reads no setting,
so the one line that registers it with agy has nothing to vary.

Without that container the socket folder is empty and the command ends with
"chrome_off".

Standard library only. The "-I" on the first line keeps Python from loading
code from the working directory, PYTHONPATH or the user's site-packages.
"""

import os
import socket
import sys
import threading

SOCKET_PATH = "/run/agy-chrome/mcp.sock"
CHUNK = 65536


def fail(kind):
    sys.stderr.write("chrome-mcp: error: %s\n" % kind)
    return 1


def pump_in(source_fd, sock):
    """stdin -> socket, until stdin ends."""
    try:
        while True:
            chunk = os.read(source_fd, CHUNK)
            if not chunk:
                break
            sock.sendall(chunk)
    except OSError:
        pass
    # agy closed its side: that ends the session in agy-chrome too.
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def main(argv, socket_path=SOCKET_PATH, stdin_fd=0, stdout_fd=1):
    if len(argv) != 1:
        sys.stderr.write("usage: chrome-mcp   (no arguments; speaks MCP on standard input and output)\n")
        return 2
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(socket_path)
    except OSError:
        sock.close()
        return fail("chrome_off")
    threading.Thread(target=pump_in, args=(stdin_fd, sock), daemon=True).start()
    try:
        while True:
            chunk = sock.recv(CHUNK)
            if not chunk:
                break
            view = memoryview(chunk)
            while view:
                view = view[os.write(stdout_fd, view):]
    except OSError:
        pass
    finally:
        sock.close()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
