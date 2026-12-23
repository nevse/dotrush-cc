#!/usr/bin/env python3
"""
DotRush LSP stdio proxy (man-in-the-middle) for the `dotrush` Claude Code plugin.

    Claude Code  <->  this proxy  <->  DotRush language server

- Forwards the client<->server byte streams verbatim, frame-by-frame.
- Injects custom LSP messages into the client->server direction at frame
  boundaries (from a FIFO), without desyncing JSON-RPC request/response pairing.
- Routes the request channel: a response whose id is the string "dotrush-cc:<uuid>"
  is written to <WS_DIR>/responses/<uuid>.json instead of being forwarded, so plugin
  tooling (scripts/dotrush-cli.sh) can send requests of its own and read the answers
  without them reaching Claude Code. responses/ is created empty at startup and its
  presence marks a proxy that has the channel; edits/ (saved rename plans) is removed,
  because plans describe files as the server that is ending saw them.
- Mirrors published diagnostics into <WS_DIR>/diagnostics.json, and forwards only their errors and
  warnings to Claude Code (see FORWARDED_SEVERITIES).
- Auto-installs the DotRush server on first run if it is missing.

Control channel (newline-delimited JSON, one JSON-RPC message per line):
    echo '{"method":"dotrush/solutionDiagnostics","params":{}}' > "$(scripts/dotrush-cli.sh session --dir)/inject.fifo"
The injector opens the FIFO once and holds a write end of its own, so writers may come and go; write each
line with a single write.

Env (set by the plugin's .lsp.json; all optional with sensible fallbacks):
    DOTRUSH_REAL_BIN        explicit DotRush server to run, DotRush.dll or a native launcher (overrides discovery)
    DOTRUSH_SERVER_DIR      dir the server lives in / is installed to
    DOTRUSH_INSTALL_SCRIPT  installer to run if the server is missing or not at the pinned ref
    DOTRUSH_REF             DotRush ref to require (default: "ref" in dotrush-version.json)
    DOTRUSH_DATA_DIR        plugin data dir; per-workspace session dirs live under it
    DOTRUSH_WORKSPACE       workspace root, used to key the session dir when no session id is known
    DOTRUSH_INJECT_FIFO     control FIFO path (default: <WS_DIR>/inject.fifo)
    DOTRUSH_TARGET_FILE     persisted project choice (default: <WS_DIR>/target.json)
    DOTRUSH_DIAGNOSTICS_FILE  diagnostics mirror (default: <WS_DIR>/diagnostics.json)
    DOTRUSH_PROXY_LOG       log file path (empty string disables logging)
    DOTRUSH_SESSION_ID      explicit per-session key (overrides AGTERM_SESSION_ID + parent pid discovery)
"""
import hashlib
import itertools
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))

SERVER_DIR = os.environ.get("DOTRUSH_SERVER_DIR") or os.path.join(HERE, "..", "server")
# The LanguageServer bundle is framework-dependent and has no native launcher, only DotRush.dll.
REAL_BIN = os.environ.get("DOTRUSH_REAL_BIN") or os.path.join(SERVER_DIR, "DotRush.dll")
INSTALL_SCRIPT = os.environ.get("DOTRUSH_INSTALL_SCRIPT") or os.path.join(HERE, "..", "scripts", "install-dotrush.sh")
PIN_FILE = os.path.join(HERE, "..", "dotrush-version.json")
REF_MARKER = os.path.join(SERVER_DIR, ".dotrush-ref")
# Runtime files are scoped PER CLAUDE SESSION so concurrent sessions never share one
# FIFO / target / log. Parallel sessions launched from the SAME folder (e.g. one per git
# worktree) share CLAUDE_PROJECT_DIR *and* cwd, so keying on the workspace path collides and
# their loaded projects get meshed. AGTERM_SESSION_ID names the agterm tab, and every Claude
# process started from that tab inherits it, background jobs included, so an agterm key also
# carries the launching Claude process (our parent; the CLI sees the same pid as CLAUDE_PID).
# DOTRUSH_SESSION_ID is an explicit key and is used as given. Without either, fall back to the
# workspace-path hash (headless/CI/other terminals with no session id — the old per-workspace
# behavior, incl. project choice persisting across restarts).
# The DotRush server binary (SERVER_DIR) stays shared.
DATA_DIR = os.environ.get("DOTRUSH_DATA_DIR") or os.path.normpath(os.path.join(SERVER_DIR, ".."))
WS_ROOT = os.path.join(DATA_DIR, "ws")
WORKSPACE = os.path.abspath(os.environ.get("DOTRUSH_WORKSPACE") or os.getcwd())
SESSION_ID = os.environ.get("DOTRUSH_SESSION_ID") or os.environ.get("AGTERM_SESSION_ID") or ""
# Set only for an agterm key: the Claude process this proxy belongs to, recorded in claude-pid.
CLAUDE_PID = "" if os.environ.get("DOTRUSH_SESSION_ID") or not SESSION_ID else str(os.getppid())
if SESSION_ID:
    key = f"{SESSION_ID}:{CLAUDE_PID}" if CLAUDE_PID else SESSION_ID
    WS_KEY = "sess-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
else:  # no session id: keep the legacy workspace-hash key so persisted choices survive upgrade
    WS_KEY = hashlib.sha1(WORKSPACE.encode("utf-8")).hexdigest()[:12]
WS_DIR = os.path.join(WS_ROOT, WS_KEY)

FIFO_PATH = os.environ.get("DOTRUSH_INJECT_FIFO") or os.path.join(WS_DIR, "inject.fifo")
LOG_PATH = os.environ.get("DOTRUSH_PROXY_LOG", os.path.join(WS_DIR, "proxy.log"))
# Persisted project/solution choice (the roslyn config section) — written by the
# `dotrush-pick-project` skill, replayed here at startup so the target loads without a
# dotrush.config.json in the user's repo.
TARGET_FILE = os.environ.get("DOTRUSH_TARGET_FILE") or os.path.join(WS_DIR, "target.json")
# The latest diagnostics DotRush published, read by the `dotrush-diagnostics` skill.
DIAGNOSTICS_FILE = os.environ.get("DOTRUSH_DIAGNOSTICS_FILE") or os.path.join(WS_DIR, "diagnostics.json")
# DotRush's own config file, read from its cwd (the workspace) or its install dir.
DOTRUSH_CONFIG_FILE = "dotrush.config.json"
# Present once DotRush sends dotrush/loadCompleted. Until then its first load is still waiting for a
# first project: a dotrush/reloadWorkspace then races that load, and DotRush either never starts code
# analysis or loads the project twice and reports every diagnostic twice.
LOAD_COMPLETED_FILE = os.path.join(WS_DIR, "load-completed")
# How many dotrush/projectLoaded this server has sent, 0 from proxy start. A first load that finds no single solution
# or project sends nothing at all, so the proxy writes load-completed for it at startup (startup_config_inject), and
# load-completed beside a 0 here means nothing is loaded.
PROJECTS_LOADED_FILE = os.path.join(WS_DIR, "projects-loaded")
# How many workspace loads this server has finished, 0 from proxy start. DotRush reports progress only for a load
# and ends it when the load finishes, the first one and every dotrush/reloadWorkspace alike, so this is the only
# per-load signal: loadCompleted comes once, and projectLoaded once per project.
WORKSPACE_LOADS_FILE = os.path.join(WS_DIR, "workspace-loads")
# How many projects the last finished workspace load reported, written when it ends; projects-loaded keeps adding
# up across reloads. Missing until a load with progress has finished.
LAST_LOAD_PROJECTS_FILE = os.path.join(WS_DIR, "last-load-projects")
# The csproj paths of those projects, one per line: `rename preview` tells the projects it cannot reach by them.
LOADED_PROJECTS_FILE = os.path.join(WS_DIR, "loaded-projects")
# Request channel: plugin tooling injects requests whose id is "dotrush-cc:<uuid>", and the responses land
# here as <uuid>.json instead of reaching Claude Code. The dir existing tells tooling the channel is available.
RESPONSES_DIR = os.path.join(WS_DIR, "responses")
RESPONSE_ID_PREFIX = "dotrush-cc:"
# The prefix as it appears in a frame's bytes: the opening quote of a JSON string, then the prefix.
RESPONSE_ID_MARKER = b'"' + RESPONSE_ID_PREFIX.encode()
RESPONSE_ID_SUFFIX = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# Rename plans saved by the CLI; they describe files as this server saw them, so a new server drops them.
EDITS_DIR = os.path.join(WS_DIR, "edits")

# How long a request Claude Code sends while DotRush loads the workspace is held back. DotRush answers it at once from
# what it has loaded so far, which is nothing on a first load ("No symbols found"), and Claude Code waits for no ready
# signal. Kept below the 60 s Claude Code waits for an answer (2.1.288: "response after 60000ms"), leaving DotRush time
# to answer.
HOLD_SECONDS = float(os.environ.get("DOTRUSH_HOLD_SECONDS") or 45)

# What the proxy answers Claude Code's requests with while no project is chosen and none is loading (RequestGate).
NO_PROJECT_FOUND = ("DotRush has no C# project loaded: none was chosen, and the workspace has no single solution or "
                    "project to load on its own. Run the `dotrush:dotrush-pick-project` skill to choose the solution or "
                    "project to load, then ask again.")
# Does not send Claude to pick a project: the search may yet find the single one DotRush loads on its own.
STILL_SEARCHING = ("DotRush is still searching this large workspace for a single solution or project to load. Wait a "
                   "minute and ask again.")

# How much of DotRush's stderr the log keeps: only its end, written when the server exits.
STDERR_TAIL_BYTES = 8192

_log_lock = threading.Lock()
_stdin_lock = threading.Lock()  # serializes writes into DotRush's stdin
_stdout_lock = threading.Lock()  # serializes frames to Claude Code: the server pump's and the gate's own answers


def log(msg):
    if not LOG_PATH:
        return
    line = f"{time.strftime('%H:%M:%S')} [{os.getpid()}] {msg}\n"
    with _log_lock:
        try:
            os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
            with open(LOG_PATH, "a") as f:
                f.write(line)
        except OSError:
            pass


def frame(body_bytes):
    return f"Content-Length: {len(body_bytes)}\r\n\r\n".encode("ascii") + body_bytes


class FrameReader:
    """Reads LSP frames from a raw fd, preserving exact header+body bytes."""

    def __init__(self, fd):
        self.fd = fd
        # A bytearray grows in place; appending to bytes copies the whole buffer on every read.
        self.buf = bytearray()

    def _fill(self):
        chunk = os.read(self.fd, 65536)
        if not chunk:
            return False
        self.buf += chunk
        return True

    def read_frame(self):
        while b"\r\n\r\n" not in self.buf:
            if not self._fill():
                return None
        end = self.buf.index(b"\r\n\r\n")
        head = bytes(self.buf[:end])
        del self.buf[:end + 4]
        length = 0
        for line in head.split(b"\r\n"):
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":", 1)[1].strip())
        while len(self.buf) < length:
            if not self._fill():
                return None
        body = bytes(self.buf[:length])
        del self.buf[:length]
        return head + b"\r\n\r\n", body


def brief(body):
    try:
        m = json.loads(body)
    except Exception:
        return f"<unparseable {len(body)}b>"
    if "method" in m and "id" in m:
        return f"request  id={m['id']} {m['method']}"
    if "method" in m:
        return f"notif    {m['method']}"
    if "id" in m:
        return f"response id={m['id']}"
    return "<unknown>"


class DiagnosticsStore:
    """Mirrors the diagnostics DotRush publishes to Claude Code into one JSON file.

    DotRush answers `dotrush/solutionDiagnostics` only with textDocument/publishDiagnostics
    notifications. Claude Code shows the model only the diagnostics it has not shown before, so the
    proxy keeps the complete current set: the latest list per URI (an empty list clears it) plus a
    publish count and time. The `dotrush-diagnostics` skill injects a request,
    then waits for the count to move and publishing to go quiet. Writes are coalesced so a burst
    across a large solution rewrites the file a few times, not once per document."""

    FLUSH_SECONDS = 0.5

    def __init__(self, path):
        self.path = path
        self.files = {}
        self.publishes = 0
        self.updated = None
        self.dirty = False
        self.cond = threading.Condition()

    def record(self, uri, diagnostics):
        with self.cond:
            if diagnostics:
                self.files[uri] = diagnostics
            else:
                self.files.pop(uri, None)
            self.publishes += 1
            self.updated = time.time()
            self.dirty = True
            self.cond.notify()

    def write(self):
        with self.cond:
            snapshot = {"publishes": self.publishes, "updated": self.updated, "files": dict(self.files)}
            self.dirty = False
        tmp = f"{self.path}.{os.getpid()}.tmp"
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(snapshot, f)
            os.replace(tmp, self.path)
        except OSError as e:
            log(f"cannot write diagnostics to {self.path}: {e}")

    def flusher(self):
        while True:
            with self.cond:
                while not self.dirty:
                    self.cond.wait()
            time.sleep(self.FLUSH_SECONDS)
            self.write()


def write_to_server(child_stdin, data):
    with _stdin_lock:
        child_stdin.write(data)
        child_stdin.flush()


def write_to_client(data):
    with _stdout_lock:
        os.write(1, data)


class RequestGate:
    """Holds Claude Code's requests while DotRush loads the workspace, and sends them once the load ends.

    A load runs from proxy start until dotrush/loadCompleted, and on a reload from DotRush's $/progress begin to its
    end (it reports progress for workspace loads only). initialize and shutdown always pass, and so does a
    notification while nothing is held: DotRush may need one to start loading. Once a request is held, every frame
    after it waits behind it, so DotRush still sees them in Claude Code's order. After HOLD_SECONDS everything held is
    sent and nothing more is held until that load ends, so a long load costs at most one wait.

    While no_project is set, a request that would be sent is answered with that error instead: DotRush has nothing to
    answer it from, and walks the whole workspace before it reads it, past Claude Code's timeout on a large tree. That
    ends with the first load DotRush starts, or once a project is chosen."""

    PASS_METHODS = ("initialize", "shutdown")

    def __init__(self, child_stdin, hold_seconds=None):
        self.child_stdin = child_stdin
        self.hold_seconds = HOLD_SECONDS if hold_seconds is None else hold_seconds
        self.cond = threading.Condition()
        self.held = []
        self.first_load_done = False
        self.reloading = False
        self.gave_up = False
        self.no_project = None  # the error message; see set_no_project
        self.load_seen = False

    def loading(self):
        return not self.first_load_done or self.reloading

    def forward(self, header, body):
        """Sends a client frame to DotRush, or holds it."""
        with self.cond:
            if not self.held and not (self.loading() and not self.gave_up and is_held_request(body, self.PASS_METHODS)):
                self._send([(header, body)])
                return
            if not self.held:
                log(f"holding requests until the workspace load ends (at most {self.hold_seconds:g}s)")
                threading.Thread(target=self._expire, args=(time.monotonic() + self.hold_seconds,), daemon=True).start()
            self.held.append((header, body))

    def first_load_completed(self):
        with self.cond:
            self.first_load_done = True
            self._settle()

    def set_no_project(self, message):
        """Called by the startup search, from its own thread: STILL_SEARCHING, then NO_PROJECT_FOUND or None."""
        with self.cond:
            self.no_project = message

    def load_started(self):
        with self.cond:
            self.reloading = True
            self.load_seen = True

    def load_ended(self):
        with self.cond:
            self.reloading = False
            self._settle()

    def flush(self):
        with self.cond:
            self._send_held("sent held requests")

    def _settle(self):
        if not self.loading():
            self.gave_up = False
            self._send_held("workspace load ended; sent held requests")

    def _send_held(self, why):
        if self.held:
            log(f"{why} ({len(self.held)} frames)")
            self._send(self.held)
            self.held = []
        self.cond.notify_all()

    def _send(self, frames):
        """Sends frames to DotRush, except the requests answered here because no project is chosen."""
        if self.no_project and not self.load_seen and not os.path.exists(TARGET_FILE):
            for _, body in frames:
                if is_held_request(body, self.PASS_METHODS):
                    answer_no_project(body, self.no_project)
            frames = [f for f in frames if not is_held_request(f[1], self.PASS_METHODS)]
        if frames:
            write_to_server(self.child_stdin, b"".join(header + body for header, body in frames))

    def _expire(self, deadline):
        with self.cond:
            while self.held and time.monotonic() < deadline:
                self.cond.wait(deadline - time.monotonic())
            if self.held:
                self.gave_up = True
                self._send_held(f"workspace still loading after {self.hold_seconds:g}s; sent held requests")


def is_held_request(body, pass_methods):
    if b'"method"' not in body or b'"id"' not in body:
        return False
    try:
        msg = json.loads(body)
    except ValueError:
        return False
    return isinstance(msg, dict) and "id" in msg and msg.get("method") not in pass_methods


def answer_no_project(body, message):
    reply = {"jsonrpc": "2.0", "id": json.loads(body)["id"], "error": {"code": -32803, "message": message}}  # RequestFailed
    log(f"no project chosen; answered {brief(body)} with an error")
    try:
        write_to_client(frame(json.dumps(reply).encode("utf-8")))
    except OSError as e:
        log(f"cannot answer (client gone?): {e}")


def is_initialize(body):
    if b'"initialize"' not in body:
        return False
    try:
        msg = json.loads(body)
    except ValueError:
        return False
    return isinstance(msg, dict) and msg.get("method") == "initialize" and "id" in msg


def pump_client_to_server(child_stdin, gate=None):
    reader = FrameReader(0)
    configured = False
    while True:
        f = reader.read_frame()
        if f is None:
            log("client stdin EOF -> closing server stdin")
            if gate:
                gate.flush()
            try:
                child_stdin.close()
            except OSError:
                pass
            return
        header, body = f
        if gate:
            gate.forward(header, body)
        else:
            write_to_server(child_stdin, header + body)
        # The gate never holds initialize, so the configuration reaches DotRush right behind it.
        if not configured and is_initialize(body):
            configured = True
            startup_config_inject(child_stdin, gate)


# What Claude Code is shown of a publish: errors, warnings and diagnostics without a severity, which it
# takes for errors. It attaches every severity to the next turn, capped at 10 per file and 30 in all, so
# Info and Hint (style rules such as IDE0058 on files Claude only read) cost context and can use up the
# cap before another file's errors. The mirror keeps every severity for the `dotrush-diagnostics` skill.
FORWARDED_SEVERITIES = (1, 2, None)


def publish_diagnostics(header, body, diagnostics=None):
    """Records a publishDiagnostics frame in the mirror; returns the frame to forward without Info and Hint.

    Any other frame, and a publish with nothing to drop, comes back as it was."""
    try:
        msg = json.loads(body)
    except ValueError:
        return header, body
    if not isinstance(msg, dict) or msg.get("method") != "textDocument/publishDiagnostics":
        return header, body
    params = msg.get("params")
    if not isinstance(params, dict) or not isinstance(params.get("uri"), str):
        return header, body
    published = params.get("diagnostics")
    published = published if isinstance(published, list) else []
    if diagnostics is not None:
        diagnostics.record(params["uri"], published)
    kept = [d for d in published if not isinstance(d, dict) or d.get("severity") in FORWARDED_SEVERITIES]
    if len(kept) == len(published):
        return header, body
    params["diagnostics"] = kept
    body = json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return frame(body)[:-len(body)], body


def pump_server_to_client(child_stdout, diagnostics=None, gate=None, child_stdin=None):
    """Forwards DotRush's frames to Claude Code; with child_stdin, answers DotRush's progress requests itself."""
    reader = FrameReader(child_stdout.fileno())
    while True:
        f = reader.read_frame()
        if f is None:
            log("server stdout EOF")
            return
        header, body = f
        # The substring test keeps every other frame from being parsed here.
        if RESPONSE_ID_MARKER in body and route_response(body):
            continue
        if (child_stdin is not None and b'"window/workDoneProgress/create"' in body
                and answer_progress_create(body, child_stdin)):
            continue
        # The substring test keeps large responses from being parsed a second time.
        if b'"textDocument/publishDiagnostics"' in body:
            header, body = publish_diagnostics(header, body, diagnostics)
        forward = True
        # Only frames with a method are logged, so a response is never parsed here at all.
        if b'"method"' in body:
            b = brief(body)
            if b == "notif    dotrush/loadCompleted":
                mark_load_completed()
                if gate:
                    gate.first_load_completed()
            elif b == "notif    dotrush/projectLoaded":
                count_project_loaded(body)
            elif b == "notif    $/progress":
                token, kind = progress_of(body)
                # Claude Code never saw the create for a token the proxy answered, so it is not shown its progress.
                forward = token not in _proxy_progress_tokens
                if kind == "begin":
                    start_workspace_load()
                    if gate:
                        gate.load_started()
                elif kind == "end":
                    _proxy_progress_tokens.discard(token)
                    count_workspace_load()
                    if gate:
                        gate.load_ended()
            if not b.startswith("response"):
                log(f"S->C {b}" + ("" if forward else " (not forwarded)"))
        if forward:
            write_to_client(header + body)


def write_atomically(path, data):
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def route_response(body):
    """Write a response to a request-channel id into RESPONSES_DIR; True when the frame must not be forwarded.

    The caller picks the id, so no request table is kept; Claude Code's integer ids never match. An id
    whose suffix is not a uuid is dropped, so an id never becomes a path."""
    try:
        msg = json.loads(body)
    except ValueError:
        return False
    if not isinstance(msg, dict) or "method" in msg:
        return False
    rid = msg.get("id")
    if not isinstance(rid, str) or not rid.startswith(RESPONSE_ID_PREFIX):
        return False
    suffix = rid[len(RESPONSE_ID_PREFIX):]
    if not RESPONSE_ID_SUFFIX.fullmatch(suffix):
        log(f"dropped response with invalid request-channel id {rid[:80]!r}")
        return True
    try:
        write_atomically(os.path.join(RESPONSES_DIR, suffix + ".json"), body)
    except OSError as e:
        log(f"cannot write response {rid} to {RESPONSES_DIR}: {e}")
    return True


def mark_load_completed():
    try:
        with open(LOAD_COMPLETED_FILE, "w") as f:
            f.write(time.strftime("%Y-%m-%dT%H:%M:%S") + "\n")
    except OSError as e:
        log(f"cannot write {LOAD_COMPLETED_FILE}: {e}")


_projects_loaded = 0


def count_project_loaded(body):
    """Counts one dotrush/projectLoaded, notes its path and writes the total; the server->client pump is the only caller."""
    global _projects_loaded, _projects_in_load
    try:
        _paths_in_load.append(str(json.loads(body)["params"]["path"]))
    except (ValueError, KeyError, TypeError):
        log("dotrush/projectLoaded names no path")
    _projects_loaded += 1
    _projects_in_load += 1
    try:
        write_atomically(PROJECTS_LOADED_FILE, f"{_projects_loaded}\n".encode("ascii"))
    except OSError as e:
        log(f"cannot write {PROJECTS_LOADED_FILE}: {e}")


def progress_of(body):
    """(token, kind) of a $/progress notification; None for what it lacks."""
    try:
        params = json.loads(body).get("params", {})
        token, value = params.get("token"), params.get("value")
    except (ValueError, AttributeError):
        return None, None
    token = token if isinstance(token, (str, int)) else None
    return token, value.get("kind") if isinstance(value, dict) else None


# Progress tokens whose window/workDoneProgress/create the proxy answered; their $/progress stays with the proxy.
_proxy_progress_tokens = set()


def answer_progress_create(body, child_stdin):
    """Answers DotRush's window/workDoneProgress/create itself; True when the frame must not be forwarded.

    DotRush reports a workspace load only after its create request succeeds, and the load's $/progress end is the
    proxy's only per-load signal (workspace-loads, last-load-projects, RequestGate). Claude Code 2.1.319 answers
    the request with an error ("Unhandled method window/workDoneProgress/create" in DotRush's Error.log), and DotRush
    then sends no progress at all, so the proxy answers instead and never relies on the client for it."""
    try:
        msg = json.loads(body)
    except ValueError:
        return False
    if not isinstance(msg, dict) or msg.get("method") != "window/workDoneProgress/create" or "id" not in msg:
        return False
    params = msg.get("params")
    token = params.get("token") if isinstance(params, dict) else None
    if isinstance(token, (str, int)):
        _proxy_progress_tokens.add(token)
    reply = json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": None}).encode("utf-8")
    try:
        write_to_server(child_stdin, frame(reply))
    except (OSError, ValueError) as e:
        log(f"cannot answer window/workDoneProgress/create (server gone?): {e}")
    log("S->C request window/workDoneProgress/create (answered by the proxy)")
    return True


_workspace_loads = 0
_projects_in_load = 0
_paths_in_load = []


def start_workspace_load():
    global _projects_in_load
    _projects_in_load = 0
    _paths_in_load.clear()


def count_workspace_load():
    """Counts one finished workspace load and writes the total and its project count; the server->client pump is
    the only caller. DotRush sends a load's projectLoaded notifications before it ends the load's progress."""
    global _workspace_loads
    _workspace_loads += 1
    paths = "\n".join(_paths_in_load)
    for path, value in ((LOADED_PROJECTS_FILE, paths), (LAST_LOAD_PROJECTS_FILE, _projects_in_load),
                        (WORKSPACE_LOADS_FILE, _workspace_loads)):
        try:
            write_atomically(path, f"{value}\n".encode("utf-8"))
        except OSError as e:
            log(f"cannot write {path}: {e}")


def pump_stderr(child_stderr):
    """Passes DotRush's stderr on, and when it closes logs its end: why the server died, when it did."""
    tail = b""
    while True:
        chunk = child_stderr.read(65536)
        if not chunk:
            break
        os.write(2, chunk)
        tail = (tail + chunk)[-STDERR_TAIL_BYTES:]
    for line in tail.decode("utf-8", "replace").splitlines():
        log(f"server stderr: {line}")


def open_fifo_for_reading(path):
    """Open path for reading and keep a write end of our own open for as long as the reader lives.

    Without it the reader sees end of file whenever the last writer closes, and a writer that opens the FIFO
    between that end of file and the reader's close writes into a pipe that is already being dropped: the kernel
    frees whatever it holds once both ends are gone, so those lines vanish with no error to the writer. With a
    writer always present the reader never reaches end of file and one open serves every writer for the life of
    the proxy. The non-blocking open lets the write end be opened before a writer exists; reads then block again.
    Returns (text reader, write fd); the caller closes both.
    """
    read_fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    write_fd = None
    try:
        write_fd = os.open(path, os.O_WRONLY)
        os.set_blocking(read_fd, True)
        return os.fdopen(read_fd, "r", encoding="utf-8", errors="replace"), write_fd
    except BaseException:
        os.close(read_fd)
        if write_fd is not None:
            os.close(write_fd)
        raise


def ensure_fifo(path):
    """Create the FIFO at path; False when something else is there and must stay.

    A writer that redirects into the path before the FIFO exists creates a regular file. Read as a FIFO, that file
    reaches end of file after every pass, so the injector would replay its lines to the server in a tight loop.
    Such a file is removed only inside the session dir, which the plugin owns; a DOTRUSH_INJECT_FIFO pointing at an
    existing file or directory elsewhere is refused rather than deleted.
    """
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        mode = None
    if mode is not None and not stat.S_ISFIFO(mode):
        in_session_dir = os.path.dirname(os.path.abspath(path)) == os.path.abspath(WS_DIR)
        if not stat.S_ISREG(mode) or not in_session_dir:
            log(f"not a FIFO, left in place: {path}; injection is disabled")
            return False
        log(f"replacing regular file at {path}")
        os.unlink(path)
        mode = None
    if mode is None:
        os.mkfifo(path)
    return True


def injector(child_stdin):
    try:
        os.makedirs(os.path.dirname(FIFO_PATH), exist_ok=True)
        if not ensure_fifo(FIFO_PATH):
            return
    except OSError as e:
        log(f"cannot create FIFO {FIFO_PATH}: {e}")
        return
    log(f"injector watching FIFO {FIFO_PATH}")
    while True:
        held_writer = None
        try:
            fifo, held_writer = open_fifo_for_reading(FIFO_PATH)
            with fifo:
                if not inject_lines(fifo, child_stdin):
                    return
        except OSError as e:
            log(f"FIFO reopen after error: {e}")
            time.sleep(0.5)
        finally:
            if held_writer is not None:
                os.close(held_writer)


def inject_lines(fifo, child_stdin):
    """Frame every JSON-RPC line read from fifo into the server's stdin; False once the server is gone."""
    for raw in fifo:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except (ValueError, RecursionError) as e:
            # ValueError covers JSONDecodeError; a deeply nested line raises RecursionError, which would otherwise
            # end the injector thread and silently drop every later injection.
            log(f"INJECT skipped (bad JSON): {e}: {line[:120]}")
            continue
        if not isinstance(msg, dict) or "method" not in msg:
            log(f"INJECT skipped (needs JSON object with 'method'): {line[:120]}")
            continue
        msg.setdefault("jsonrpc", "2.0")
        body = json.dumps(msg).encode("utf-8")
        with _stdin_lock:
            try:
                child_stdin.write(frame(body))
                child_stdin.flush()
            except (OSError, ValueError) as e:
                log(f"INJECT write failed (server gone?): {e}")
                return False
        log(f"INJECT -> {brief(body)}")
    return True


def pinned_ref():
    """The DotRush ref this plugin version requires: DOTRUSH_REF, else the pin file."""
    if os.environ.get("DOTRUSH_REF"):
        return os.environ["DOTRUSH_REF"]
    try:
        with open(PIN_FILE, encoding="utf-8") as f:
            return json.load(f)["ref"]
    except (OSError, ValueError, KeyError) as e:
        log(f"cannot read the pinned DotRush ref from {PIN_FILE}: {e}")
        return None


def installed_ref():
    try:
        with open(REF_MARKER, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return None


def ensure_server():
    """Return a path to the DotRush executable, installing the pinned ref when it is missing or stale."""
    if os.environ.get("DOTRUSH_REAL_BIN"):
        return REAL_BIN if os.path.exists(REAL_BIN) else None
    wanted = pinned_ref()
    present = os.path.exists(REAL_BIN)
    if present and (wanted is None or installed_ref() == wanted):
        return REAL_BIN
    if os.path.exists(INSTALL_SCRIPT):
        if present:
            log(f"DotRush server at {REAL_BIN} is {installed_ref() or 'an unrecorded ref'}, plugin pins {wanted}; running installer")
            sys.stderr.write(f"dotrush: updating the DotRush server to {wanted} (a build from source takes minutes)...\n")
        else:
            log(f"DotRush server missing at {REAL_BIN}; running installer {INSTALL_SCRIPT}")
            sys.stderr.write("dotrush: installing the DotRush server (first run; a build from source takes minutes)...\n")
        try:
            # capture installer output so it never leaks into the LSP stdout stream
            res = subprocess.run(
                ["bash", INSTALL_SCRIPT, "server", SERVER_DIR],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            for ln in (res.stdout or "").splitlines():
                log(f"installer: {ln}")
            if res.returncode != 0:
                log(f"installer exited {res.returncode}")
                sys.stderr.write(f"dotrush: install failed (exit {res.returncode}); see {LOG_PATH}\n")
        except Exception as e:  # noqa: BLE001
            log(f"installer error: {e}")
            sys.stderr.write(f"dotrush: install error: {e}\n")
    else:
        log(f"no installer at {INSTALL_SCRIPT}")
    # A failed update (offline, say) still leaves the previous server runnable.
    return REAL_BIN if os.path.exists(REAL_BIN) else None


# Where the .NET installers put the host, tried after PATH and DOTNET_ROOT: a Claude Code started from the Dock,
# the desktop app or a terminal's GUI launcher has neither. Same list as dotrush_dotnet in dotrush-install.sh.
DOTNET_DIRS = ("~/.dotnet", "/usr/local/share/dotnet", "/opt/homebrew/bin", "/usr/share/dotnet", "/usr/lib/dotnet")


def find_dotnet():
    """The dotnet host: DOTRUSH_DOTNET, then PATH, then DOTNET_ROOT and DOTNET_DIRS; None when there is none."""
    if os.environ.get("DOTRUSH_DOTNET"):
        return os.environ["DOTRUSH_DOTNET"]
    found = shutil.which("dotnet")
    if found:
        return found
    name = "dotnet.exe" if os.name == "nt" else "dotnet"
    dirs = ([os.environ["DOTNET_ROOT"]] if os.environ.get("DOTNET_ROOT") else []) + [os.path.expanduser(d) for d in DOTNET_DIRS]
    for d in dirs:
        candidate = os.path.join(d, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def expose_dotnet():
    """Puts a dotnet found off PATH on PATH and in DOTNET_ROOT, for the installer and the server.

    The installer builds with it, and DotRush starts MSBuild, which finds the SDK through PATH or DOTNET_ROOT."""
    dotnet = find_dotnet()
    if not dotnet or shutil.which("dotnet") == dotnet:
        return
    log(f"dotnet is not on PATH; using {dotnet}")
    os.environ["PATH"] = os.path.dirname(dotnet) + os.pathsep + os.environ.get("PATH", "")
    os.environ.setdefault("DOTNET_ROOT", os.path.dirname(os.path.realpath(dotnet)))


def server_command(path):
    """The command that starts the server at path: a dll through the dotnet host, anything else as it is."""
    if not path.endswith(".dll"):
        return [path]
    dotnet = find_dotnet()
    return [dotnet, path] if dotnet else None


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True  # e.g. EPERM: process exists but owned by someone else
    return True


def prune_stale_sessions():
    """Remove session-scoped runtime dirs (`sess-*`) whose owning proxy is gone.

    Session keys are per Claude session, so these dirs would otherwise accumulate
    forever. We only delete a dir when its recorded `pid` names a dead process, so a
    live session's FIFO/target is never touched (a missing/unreadable pid = keep).
    Legacy workspace-hash dirs (no `sess-` prefix) are bounded and left alone."""
    try:
        entries = os.listdir(WS_ROOT)
    except OSError:
        return
    for name in entries:
        if not name.startswith("sess-"):
            continue
        d = os.path.join(WS_ROOT, name)
        if os.path.abspath(d) == os.path.abspath(WS_DIR):
            continue
        pid_file = os.path.join(d, "pid")
        try:
            with open(pid_file) as f:
                pid = int(f.read().strip())
        except (OSError, ValueError):
            continue  # unknown owner -> keep, don't risk deleting a live session
        if _pid_alive(pid):
            continue
        try:
            shutil.rmtree(d)
            log(f"pruned stale session dir {name} (pid {pid} gone)")
        except OSError as e:
            log(f"could not prune {name}: {e}")


def ensure_workspace_dir():
    """Create this session's runtime dir and record the project path + session id + pid, so
    the `dotrush-pick-project` skill can find the right FIFO/target for this session, and
    stale dirs can be pruned once the owning proxy exits."""
    try:
        os.makedirs(WS_DIR, exist_ok=True)
        with open(os.path.join(WS_DIR, "workspace.txt"), "w") as f:
            f.write(WORKSPACE + "\n")
        with open(os.path.join(WS_DIR, "pid"), "w") as f:
            f.write(str(os.getpid()) + "\n")
        if SESSION_ID:
            with open(os.path.join(WS_DIR, "session.txt"), "w") as f:
                f.write(SESSION_ID + "\n")
        if CLAUDE_PID:
            with open(os.path.join(WS_DIR, "claude-pid"), "w") as f:
                f.write(CLAUDE_PID + "\n")
    except OSError as e:
        log(f"cannot init workspace dir {WS_DIR}: {e}")
    for path in (LOAD_COMPLETED_FILE, LAST_LOAD_PROJECTS_FILE, LOADED_PROJECTS_FILE):  # the server about to start has loaded nothing
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        except OSError as e:
            log(f"cannot remove {path}: {e}")
    # Written now rather than on the first project, so a missing file means a proxy that predates the count.
    for path in (PROJECTS_LOADED_FILE, WORKSPACE_LOADS_FILE):
        try:
            write_atomically(path, b"0\n")
        except OSError as e:
            log(f"cannot write {path}: {e}")
    # Responses and rename plans belong to an earlier server; start the channel empty.
    for d in (RESPONSES_DIR, EDITS_DIR):
        try:
            shutil.rmtree(d)
        except FileNotFoundError:
            pass
        except OSError as e:
            log(f"cannot remove {d}: {e}")
    try:
        os.makedirs(RESPONSES_DIR, exist_ok=True)
    except OSError as e:
        log(f"cannot create {RESPONSES_DIR}: {e}")


def persisted_target():
    """The roslyn section saved by `dotrush-pick-project`, or None when there is none or it is unusable."""
    try:
        if not os.path.exists(TARGET_FILE):
            return None
        with open(TARGET_FILE) as f:
            roslyn = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        log(f"target file unreadable ({TARGET_FILE}): {e}")
        return None
    if not isinstance(roslyn, dict) or not roslyn.get("projectOrSolutionFiles"):
        log(f"target file has no projectOrSolutionFiles: {TARGET_FILE}")
        return None
    return roslyn


def first_files(path, extensions):
    """DotRush's FileSystemExtensions.GetFirstFiles: the matching files in path, else those of every subfolder not
    starting with a dot, recursively. Symlinked folders are skipped, where DotRush follows them, so a loop cannot
    recurse forever. Yields them as it walks, so a caller that has seen enough stops the walk."""
    names = sorted(os.listdir(path))
    files = [os.path.join(path, n) for n in names
             if os.path.splitext(n)[1].lower() in extensions and os.path.isfile(os.path.join(path, n))]
    if files:
        yield from files
        return
    for n in names:
        d = os.path.join(path, n)
        if not n.startswith(".") and os.path.isdir(d) and not os.path.islink(d):
            yield from first_files(d, extensions)


def loads_nothing_unchosen(root):
    """True when DotRush, with no project configured, finds no single solution, then no single project, under root,
    and so returns from its first load before starting it: no progress, no loadCompleted, ever
    (WorkspaceService.GetProjectOrSolutionFiles). False when it would load one, or the search fails."""
    try:
        # Two matches already mean "not a single one": no need to walk the rest of a large tree.
        return all(len(list(itertools.islice(first_files(root, exts), 2))) != 1
                   for exts in ((".sln", ".slnf", ".slnx"), (".csproj",)))
    except (OSError, RecursionError) as e:
        log(f"cannot search {root} for a solution or project: {e}")
        return False


def startup_config_inject(child_stdin, gate=None):
    """Send DotRush its roslyn section as workspace/didChangeConfiguration, right after the client's initialize.

    DotRush drops a notification that comes before initialize, and handles initialize alone before the next message,
    so this one lands just after it. Its load (started by initialized) waits for a configuration that has a
    dotrush.roslyn section before it loads anything, and Claude Code sends the .lsp.json `settings`, which have
    none. So the persisted target goes first, making
    the chosen solution load with no dotrush.config.json in the repo. Without one, an empty section lets DotRush
    look for a single .sln/.slnx/.slnf, then a single .csproj, under the workspace; without it nothing ever
    loads. A dotrush.config.json DotRush reads itself (from its cwd or its own dir) is left to do that.

    When that search finds no single one, DotRush's first load ends before it starts and says nothing, so the proxy
    completes it, from a thread this returns (None when it does not search): load-completed lets
    dotrush-pick-project send its reload, and the gate answers requests with NO_PROJECT_FOUND instead of holding them.
    """
    roslyn = persisted_target()
    if roslyn is not None:
        note = f"applied persisted target {roslyn.get('projectOrSolutionFiles')}"
    elif any(os.path.isfile(os.path.join(d, DOTRUSH_CONFIG_FILE)) for d in (os.getcwd(), os.path.dirname(REAL_BIN))):
        log(f"startup: {DOTRUSH_CONFIG_FILE} configures DotRush; nothing injected")
        return
    else:
        roslyn = {}
        note = "no project chosen; DotRush looks for a single solution or project"
    msg = {"jsonrpc": "2.0", "method": "workspace/didChangeConfiguration",
           "params": {"settings": {"dotrush": {"roslyn": roslyn}}}}
    body = json.dumps(msg).encode("utf-8")
    with _stdin_lock:
        try:
            child_stdin.write(frame(body))
            child_stdin.flush()
            log(f"startup: {note}")
        except (OSError, ValueError) as e:
            log(f"startup config inject failed: {e}")
            return
    if roslyn:
        return None
    # The search walks the tree, a minute or more under a folder of large worktrees: off the client pump, which would
    # hold `initialized` and every request behind it past Claude Code's 60 s timeout.
    if gate:
        gate.set_no_project(STILL_SEARCHING)
    t = threading.Thread(target=complete_load_if_nothing_found, args=(gate,), daemon=True)
    t.start()
    return t


def complete_load_if_nothing_found(gate):
    # shortcut: searches WORKSPACE, not the initialize workspaceFolders DotRush searches; Claude Code sends its cwd.
    nothing = loads_nothing_unchosen(WORKSPACE)
    if gate:
        gate.set_no_project(NO_PROJECT_FOUND if nothing else None)
    if nothing:
        log("startup: no single solution or project in the workspace; DotRush loads nothing, first load completed")
        mark_load_completed()
        if gate:
            gate.first_load_completed()


def main():
    ensure_workspace_dir()
    prune_stale_sessions()
    expose_dotnet()
    real = ensure_server()
    if not real:
        sys.stderr.write(
            "dotrush: DotRush server is not available and could not be installed.\n"
            f"  Expected at: {REAL_BIN}\n"
            f"  Install manually: bash '{INSTALL_SCRIPT}' server '{SERVER_DIR}'\n"
        )
        sys.exit(127)
    command = server_command(real)
    if not command:
        sys.stderr.write(f"dotrush: {real} runs on the dotnet host, and there is no dotnet on PATH, in DOTNET_ROOT or in "
                         f"{', '.join(DOTNET_DIRS)}.\n")
        sys.exit(127)

    log(f"proxy start: exec {' '.join(command)}")
    child = subprocess.Popen(
        command + sys.argv[1:],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
    )
    # A fresh server has published nothing, so replace whatever an earlier server in this session left.
    diagnostics = DiagnosticsStore(DIAGNOSTICS_FILE)
    diagnostics.write()
    gate = RequestGate(child.stdin)
    stderr_pump = threading.Thread(target=pump_stderr, args=(child.stderr,), daemon=True)
    for t in (
        threading.Thread(target=pump_client_to_server, args=(child.stdin, gate), daemon=True),
        stderr_pump,
        threading.Thread(target=injector, args=(child.stdin,), daemon=True),
        threading.Thread(target=diagnostics.flusher, daemon=True),
    ):
        t.start()
    try:
        pump_server_to_client(child.stdout, diagnostics, gate, child.stdin)
    finally:
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
        stderr_pump.join(timeout=2)  # lets it log the server's last stderr before the proxy exits
        log(f"proxy exit (server rc={child.poll()})")


if __name__ == "__main__":
    main()
