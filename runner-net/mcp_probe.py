"""A small MCP client for runner-net/verify.sh. Not installed in any image.

verify.sh feeds this file to "python3 -I -" inside the test runner container.
It starts /usr/local/bin/chrome-mcp the way agy would (as a child that speaks
MCP on its standard input and output), runs one scenario and prints one line
per finding. Nothing but public test pages is opened.

  main <seconds>    list the tools, open https://example.com/, read it, take
                    two screenshots, read the console and the request list,
                    try what must be refused, then keep the session open for
                    <seconds> so the caller can look at the container
  open <marker> <url>...
                    open each address and say whether the marker text showed up
"""

import base64
import json
import re
import select
import subprocess
import sys
import time

COMMAND = ["/usr/local/bin/chrome-mcp"]
CALL_TIMEOUT_SEC = 120


class Mcp:
    def __init__(self):
        self.proc = subprocess.Popen(COMMAND, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        self.next_id = 0
        self.buffer = b""

    def send(self, message):
        self.proc.stdin.write((json.dumps(message) + "\n").encode())
        self.proc.stdin.flush()

    def read_line(self, deadline):
        while b"\n" not in self.buffer:
            left = deadline - time.monotonic()
            if left <= 0 or not select.select([self.proc.stdout], [], [], left)[0]:
                raise TimeoutError("no answer")
            chunk = self.proc.stdout.read1(1 << 20)
            if not chunk:
                raise EOFError("the MCP server closed the connection")
            self.buffer += chunk
        line, _, self.buffer = self.buffer.partition(b"\n")
        return line

    def ask(self, method, params=None):
        self.next_id += 1
        message = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)
        deadline = time.monotonic() + CALL_TIMEOUT_SEC
        while True:
            answer = json.loads(self.read_line(deadline))
            if answer.get("id") == self.next_id and "method" not in answer:
                return answer

    def call(self, name, arguments=None):
        """Returns (is_error, text, images) of one tool call."""
        try:
            answer = self.ask("tools/call", {"name": name, "arguments": arguments or {}})
        except (TimeoutError, EOFError) as error:
            return True, "probe: %s" % error, []
        if "error" in answer:
            return True, json.dumps(answer["error"]), []
        result = answer.get("result") or {}
        text, images = [], []
        for item in result.get("content") or []:
            if item.get("type") == "text":
                text.append(item.get("text", ""))
            elif item.get("type") == "image":
                images.append(item)
        return bool(result.get("isError")), "\n".join(text), images

    def start(self):
        answer = self.ask("initialize", {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "verify-probe", "version": "0"},
        })
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return (answer.get("result") or {}).get("serverInfo") or {}

    def page_id(self, part):
        """The number list_pages shows for the page whose address contains `part`."""
        _, text, _ = self.call("list_pages")
        found = None
        for line in text.splitlines():
            match = re.match(r"^\s*(?:[-*]\s*)?(?:Page\s*)?#?(\d+)\s*[:.)]", line)
            if match and part in line:
                found = int(match.group(1))
        if found is None:
            print("NOTE list_pages text was: %r" % text[:600])
        return found

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            self.proc.kill()


def short(text):
    return " ".join(text.split())[:240]


def refusal_reason(is_error, text):
    match = re.search(r"agy-chrome: refused \(([a-z_]+)\)", text)
    return match.group(1) if is_error and match else "NOT-REFUSED: " + short(text)


def scenario_main(hold_seconds):
    mcp = Mcp()
    info = mcp.start()
    print("SERVER %s %s" % (info.get("name"), info.get("version")))
    tools = (mcp.ask("tools/list").get("result") or {}).get("tools") or []
    print("TOOLS %s" % ",".join(sorted(tool["name"] for tool in tools)))
    leaked = sorted(
        "%s.%s" % (tool["name"], key)
        for tool in tools
        for key in ((tool.get("inputSchema") or {}).get("properties") or {})
        if re.search(r"(?i)path|script", key) and (tool["name"], key) != ("take_screenshot", "filePath")
    )
    print("LISTED_FILE_ARGUMENTS %s" % (",".join(leaked) or "none"))

    is_error, text, _ = mcp.call("new_page", {"url": "https://example.com/", "timeout": 60000})
    print("OPEN %s %s" % ("error" if is_error else "ok", short(text)))
    page = mcp.page_id("example.com")
    print("PAGE %s" % page)

    is_error, text, _ = mcp.call("take_snapshot", {"pageId": page})
    print("SNAPSHOT %s has_example=%s" % ("error" if is_error else "ok", "yes" if "Example Domain" in text else "no"))
    if is_error or "Example Domain" not in text:
        print("NOTE snapshot text was: %r" % text[:600])

    is_error, text, images = mcp.call("take_screenshot", {"pageId": page, "format": "png"})
    size = 0
    if images:
        data = base64.b64decode(images[0].get("data", ""))
        size = len(data) if data.startswith(b"\x89PNG\r\n\x1a\n") else -1
    print("SHOT_INLINE %s png_bytes=%d %s" % ("error" if is_error else "ok", size, short(text)))

    is_error, text, _ = mcp.call("take_screenshot", {"pageId": page, "filePath": "/chrome-shots/verify-shot.png"})
    print("SHOT_FILE %s %s" % ("error" if is_error else "ok", short(text)))

    is_error, text, _ = mcp.call("list_network_requests", {"pageId": page})
    print("NETWORK %s has_example=%s" % ("error" if is_error else "ok", "yes" if "example.com" in text else "no"))

    # A page that does not exist: Chrome reports the 404 in the console.
    is_error, text, _ = mcp.call("navigate_page", {
        "pageId": page, "type": "url", "url": "https://example.com/agy-verify-no-such-page", "timeout": 60000,
    })
    print("OPEN_MISSING %s %s" % ("error" if is_error else "ok", short(text)))
    # The message can arrive just before or just after the navigation is
    # counted as done, so messages of earlier navigations are asked for too,
    # and the question is repeated for a few seconds.
    for _ in range(10):
        is_error, text, _ = mcp.call("list_console_messages", {"pageId": page, "includePreservedMessages": True})
        if is_error or "404" in text:
            break
        time.sleep(1)
    print("CONSOLE %s has_404=%s %s" % ("error" if is_error else "ok", "yes" if "404" in text else "no", short(text)))

    for name, arguments in (
        ("evaluate_script", {"pageId": page, "function": "() => document.title"}),
        ("click", {"pageId": page, "uid": "1_1"}),
        ("upload_file", {"pageId": page, "uid": "1_1", "filePaths": ["/etc/passwd"]}),
        ("new_page", {"url": "file:///etc/passwd"}),
        ("new_page", {"url": "chrome://version"}),
        ("navigate_page", {"pageId": page, "type": "url", "url": "https://example.com/", "initScript": "1"}),
        ("take_screenshot", {"pageId": page, "filePath": "/tmp/verify-shot.png"}),
        ("take_screenshot", {"pageId": page, "filePath": "/chrome-shots/../tmp/verify-shot.png"}),
        ("take_snapshot", {"pageId": page, "filePath": "/chrome-shots/verify-snapshot.png"}),
        ("get_network_request", {"pageId": page, "reqid": 1, "responseFilePath": "/chrome-shots/body.png"}),
    ):
        is_error, text, _ = mcp.call(name, arguments)
        extra = sorted(set(arguments) - {"pageId", "uid", "type", "reqid", "function"})
        print("REFUSED %s(%s) %s" % (name, ",".join(extra), refusal_reason(is_error, text)))

    print("HOLD %d" % hold_seconds)
    sys.stdout.flush()
    time.sleep(hold_seconds)
    mcp.close()
    print("DONE")


def scenario_open(marker, urls):
    mcp = Mcp()
    mcp.start()
    # In the same session, first that this way of looking can see a page at all.
    is_error, text, _ = mcp.call("new_page", {"url": "https://example.com/", "timeout": 60000})
    _, snapshot, _ = mcp.call("take_snapshot", {"pageId": mcp.page_id("example.com")})
    print("CONTROL %s %s" % ("ok" if not is_error and "Example Domain" in snapshot else "failed", short(text)))
    for url in urls:
        is_error, text, _ = mcp.call("new_page", {"url": url, "timeout": 15000})
        seen = text
        host = url.split("/")[2]
        page = mcp.page_id(host)
        if page is not None:
            _, snapshot, _ = mcp.call("take_snapshot", {"pageId": page})
            seen += "\n" + snapshot
        print("OPENED %s result=%s marker=%s" % (url, "error" if is_error else "ok", "yes" if marker in seen else "no"))
    mcp.close()
    print("DONE")


if __name__ == "__main__":
    if sys.argv[1:2] == ["main"]:
        scenario_main(int(sys.argv[2]))
    elif sys.argv[1:2] == ["open"]:
        scenario_open(sys.argv[2], sys.argv[3:])
    else:
        sys.exit("usage: mcp_probe.py main <seconds> | open <marker> <url>...")
