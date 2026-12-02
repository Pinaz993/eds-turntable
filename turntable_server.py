# turntable_server.py
# Runs in Flask-SocketIO's plain `threading` mode: every connection, background task and
# timer is a real OS thread, so ordinary blocking calls (time.sleep, LinuxCNC polls) only
# block their own thread. State shared between threads is guarded by the locks below.
import fcntl
import ipaddress
import math
import os
import secrets
import signal
import socket
import struct
import subprocess
import threading
import time
import traceback
import linuxcnc
from dataclasses import dataclass
from flask import Flask, render_template, request, abort
from flask_socketio import SocketIO, emit
from lcnc_bridge import LinuxCNCBridge
from led import StatusLED


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# How many times to retry getting the interface network before giving up. Two minutes in
# total: a slow DHCP server shouldn't leave the machine needing a restart.
NETWORK_RETRY_ATTEMPTS = 40
# How long to wait between retries, in seconds.
NETWORK_RETRY_DELAY_SEC = 3
# Once the network is known, how often to check that eth0 still has the same one (a DHCP
# lease can move the machine to a different subnet while it runs).
NETWORK_REFRESH_SEC = 30

SERVER_HOST = '0.0.0.0'
SERVER_PORT = 80

# The largest rotation a single command may request, in degrees.
MAX_MOVE_DEGREES = 360.0

# Control socket. Sending the word "shutdown" here powers off the Pi; nothing else does.
# The directory is created by systemd (RuntimeDirectory=turntable in the service file), owned
# by the user this server runs as. The socket is mode 0600: only that user can use it, which
# is also the user the shutdown button script runs as.
CONTROL_SOCKET = '/run/turntable/control.sock'

# The command that powers off the Pi. Absolute path and `-n` (never prompt for a password):
# it must match the sudoers entry in sudoers.d/turntable-shutdown exactly, and must fail fast
# instead of hanging if that entry is missing.
SHUTDOWN_COMMAND = ['sudo', '-n', '/usr/sbin/shutdown', '-h', 'now']
# How long to give that command before calling it failed, in seconds.
SHUTDOWN_COMMAND_TIMEOUT_SEC = 30

def _get_interface_network(iface: str = 'eth0') -> ipaddress.IPv4Network | None:
    """Return the IPv4Network for *iface* by querying the kernel directly, for
    portability reasons.

    Fetches both the interface address (SIOCGIFADDR) and its netmask
    (SIOCGIFNETMASK) via ioctl, then lets ipaddress compute the correct
    network — works for any prefix length, no assumptions made.

    Returns None if the interface is absent or has no address yet, so the
    caller can decide how to handle the failure.
    """
    op_code_get_address: int     = 0x8915  # SIOCGIFADDR
    op_code_get_subnet_mask: int = 0x891B  # SIOCGIFNETMASK
    try:
        # Make a new socket, so we can use it as our line of communication to the kernel
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            # Format the name of the interface in question in such a way as the kernel can use it
            packed_iface_name = struct.pack('256s', iface[:15].encode())
            # Ask the kernel for the IP address of the interface
            ip   = socket.inet_ntoa(fcntl.ioctl(sock.fileno(), op_code_get_address,     packed_iface_name)[20:24])
            # Ask the kernel for the subnet mask of the interface
            mask = socket.inet_ntoa(fcntl.ioctl(sock.fileno(), op_code_get_subnet_mask, packed_iface_name)[20:24])
        # Use the built-in IP library to evaluate to the network
        return ipaddress.IPv4Network(f'{ip}/{mask}', strict=False)
    except OSError: # If we don't get anything from the kernel,
        return None # Return nothing, so we can know whether to try again.
# End _get_interface_network()

# Initialized to None — the subnet filter fails closed until _init_network()
# succeeds and sets this to a real network.
ALLOWED_NETWORK: ipaddress.IPv4Network | None = None

def _init_network():
    """
    Attempt to get the interface network, retrying on failure.
    Intended to run in the startup background thread alongside bridge.startup().
    Sets ALLOWED_NETWORK on success, calls on_error() and returns on failure.
    """
    global ALLOWED_NETWORK
    # Log the stage we're in:
    print("Initializing network...", flush=True)
    for attempt in range(1, NETWORK_RETRY_ATTEMPTS + 1):
        # Try to get the network address for the Ethernet port.
        network = _get_interface_network('eth0')
        # Do we have a network address to work with?
        if network is not None:
            # Set the LAN identifier
            ALLOWED_NETWORK = network
            # Log our address and prefix length
            print(f"Network Ready: {network.with_prefixlen}", flush=True)
            return
        # If not, then the network stack isn't usable yet.
        # Have we already tried the maximum number of times?
        if attempt < NETWORK_RETRY_ATTEMPTS:
            # Log it.
            print(f"eth0 not yet ready, attempt {attempt}/{NETWORK_RETRY_ATTEMPTS}. retrying in {NETWORK_RETRY_DELAY_SEC}s...", flush=True)
            # Wait, and try again.
            socketio.sleep(NETWORK_RETRY_DELAY_SEC)
    # We've exhausted all retries without getting a real address. Error out.
    on_error(
        f"Could not get network address for eth0 after "
        f"{NETWORK_RETRY_ATTEMPTS} attempts. "
        f"The machine cannot accept commands until this is resolved. "
        f"Please check the network connection and restart.",
        recoverable=False,
    )
# End _init_network()

def _refresh_network() -> bool:
    """
    Re-read eth0's network and adopt it if it has changed. Returns True if it changed.
    A failed read (link flapping, lease being renewed) keeps the network we already have:
    the filter must not drop to "nobody" or lock everyone out for a blip.
    """
    global ALLOWED_NETWORK
    network = _get_interface_network('eth0')
    if network is None:
        return False
    if network == ALLOWED_NETWORK:
        return False
    print(f"Network changed: {ALLOWED_NETWORK} -> {network}", flush=True)
    ALLOWED_NETWORK = network
    return True
# End _refresh_network()

def _watch_network():
    """Keeps ALLOWED_NETWORK current for the life of the server. Runs as a background thread."""
    while True:
        socketio.sleep(NETWORK_REFRESH_SEC)
        _refresh_network()
# End _watch_network()

# Make a new Flask app.
app = Flask(__name__)
# We need a secret key for WebSocket stuff. Will be invalidated on machine restart.
# Might need to switch to a static solution, based on user feedback.
app.config['SECRET_KEY'] = secrets.token_hex(32)
# Make a new Socket.IO controller/interface.
socketio = SocketIO(app, async_mode='threading')
# The Status LED on the machine, for communicating to users that don't have a client open
led    = StatusLED()
# The bridge for communicating with LinuxCNC.
# Initialized in main so the LED is set first
bridge: LinuxCNCBridge

# ---------------------------------------------------------------------------
# Machine state
#
# The server is the single source of truth for what state the machine is in.
# Everything the outside world sees (the LED, `machine_status` broadcasts, and replies
# to `get_state`) is derived from these flags by _current_state(), so they can never
# disagree with each other.
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _Error:
    """
    One reason the machine can't take commands.

    `recoverable` says whether pressing and releasing the e-stop can clear it. True for faults in the
    machine (LinuxCNC refused a command, a move failed). False for faults the e-stop can't touch
    (no network). `kind` is 'shutdown' for a failed shutdown and 'fault' for everything else.
    """
    message: str
    recoverable: bool = True
    kind: str = 'fault'

    @property
    def priority(self) -> int:
        """Higher is more important. A failed shutdown answers what the user just did, so it leads."""
        if self.kind == 'shutdown':
            return 2
        return 0 if self.recoverable else 1

    @property
    def remedy(self) -> str:
        """What the user should do about it. The client turns this into the instruction it shows."""
        if self.kind == 'shutdown':
            return 'power_button'
        return 'estop' if self.recoverable else 'restart'

# The errors currently stopping the machine, most important first. In an ideal world, this is always
# empty. Unfortunately, we don't live in an ideal world. The list is replaced, never changed in place,
# so a reader always sees a complete snapshot.
_errors: list[_Error] = []
# How many errors we show. More than this would overload the person reading the panel. The rest are
# still logged when they happen.
MAX_ERRORS = 2
# True once the machine has completed its startup sequence. Cleared while recovering from an e-stop.
_booted: bool = False
# True while the e-stop is engaged.
_in_estop: bool = False
# True once a shutdown has begun.
_shutting_down: bool = False

# Several threads (web requests, the e-stop monitor, move threads) change and announce state.
# Announcements are serialized so a stale state can never be broadcast after a newer one.
_publish_lock = threading.Lock()
# Makes "is the machine ready?" and "mark it busy" a single step, so two clients sending a
# move at the same instant can't both be accepted.
_move_lock = threading.Lock()
# Makes "has a shutdown already begun?" and "begin one" a single step, so two button presses
# at the same instant can't both start a shutdown.
_shutdown_lock = threading.Lock()
# Makes "which errors do we have?" and "record this one" a single step, so the errors we keep
# are the same however several threads interleave when they fail at once.
_error_lock = threading.Lock()

# Maps each machine state to the LED status that communicates it.
_LED_FOR_STATE = {
    'booting':  'booting',
    'ready':    'ready',
    'moving':   'moving',
    'estop':    'estop_active',
    'error':    'system_error',
    'shutdown': 'shutdown',
}

def _client_addr() -> str:
    """Address of the client whose request is being handled, for the log. Never raises."""
    try:
        return request.remote_addr or '?'
    except RuntimeError:  # no request context
        return '?'
# End _client_addr()

def _current_state() -> dict:
    """
    Work out the machine's state from the flags above. Returns the exact payload
    for a `machine_status` event. Priority order matters: a shutdown outranks an
    error, which outranks an e-stop, and so on down to ready.
    """
    if _shutting_down:
        return {'state': 'shutdown'}
    errors = _errors
    if errors:
        return {
            'state': 'error',
            'message': errors[0].message,                       # the most important one
            'errors': [e.message for e in errors],              # every one we show, most important first
            'recoverable': all(e.recoverable for e in errors),  # false if any shown error needs a restart
            'remedy': errors[0].remedy,                         # a single instruction, for the top error
        }
    if _in_estop:
        return {'state': 'estop'}
    if not _booted:
        return {'state': 'booting'}
    if bridge.is_busy:
        return {'state': 'moving'}
    return {'state': 'ready'}
# End _current_state()

# The last state written to the log, so only changes are logged (every publish would be noise).
_last_logged_state: str | None = None

def _publish_state() -> None:
    """Set the LED to match the current state, and tell every connected client about it."""
    global _last_logged_state
    with _publish_lock:
        state = _current_state()
        if state['state'] != _last_logged_state:
            detail = f" ({state['message']})" if state.get('message') else ''
            print(f"State: {_last_logged_state or 'start'} -> {state['state']}{detail}", flush=True)
            _last_logged_state = state['state']
        led.set_status(_LED_FOR_STATE[state['state']])
        socketio.emit('machine_status', state)
# End _publish_state()

def _recalculate_led_status() -> None:
    """Called by StatusLED after a transient LED status expires."""
    # Under the publishing lock, so a state change can't land between working out the state and
    # showing it (which would leave the LED showing the old one).
    with _publish_lock:
        led.set_status(_LED_FOR_STATE[_current_state()['state']])
# End _recalculate_led_status()

# ---------------------------------------------------------------------------
# Subnet filter — applied to every HTTP request and every WebSocket connection
# ---------------------------------------------------------------------------

def _client_allowed() -> bool:
    """
    True if the current request came from inside the local network.
    Fails closed: if the network hasn't been resolved yet, or the address can't be read,
    the answer is no.
    """
    # If ALLOWED_NETWORK is None, the network hasn't been resolved yet — fail closed.
    if ALLOWED_NETWORK is None:
        return False
    try:
        # Grab the IP address from the request, make it a proper IP address object.
        client_ip_address = ipaddress.ip_address(request.remote_addr or '')
    except (ValueError, TypeError):  # If we can't pull an IP address out of the request
        return False
    return client_ip_address in ALLOWED_NETWORK
# End _client_allowed()

@app.before_request
# Before we even start processing the request, let's see if it's in the local network. If not, return error: forbidden
def restrict_to_subnet():
    if not _client_allowed():
        # Request denied as forbidden.
        abort(403)
# Flask's before_request hook never sees Socket.IO traffic (the Socket.IO layer answers it
# before Flask is involved), so the WebSocket connect handler below repeats this check.

# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route('/')
# If the client doesn't provide a path, route them to the default path: the control interface.
def index():
    return render_template('control.html')

@app.route('/docs')
# If the client provides the `/docs` path, route them to the documentation page.
def docs():
    return render_template('docs.html')

# ---------------------------------------------------------------------------
# LinuxCNCBridge callbacks
# ---------------------------------------------------------------------------

# Called when the machine is ready to execute a command.
def on_ready():
    global _booted, _in_estop
    # The startup sequence exits early, without raising, if the hardware e-stop is engaged.
    # Check, so we don't announce "ready" for a machine that isn't.
    try:
        bridge.status.poll()
        _in_estop = bool(bridge.status.estop)
    except (linuxcnc.error, SystemError):
        # If we can't tell, leave the flag alone. The e-stop monitor will correct it.
        pass
    _booted = True
    # Update the LED and let all clients know.
    _publish_state()
# End on_ready()

# Called when the machine finishes a move command and is ready to execute another.
def on_move_complete():
    # Update the LED and tell all clients the machine's state.
    _publish_state()
    # Inform all clients that the machine has finished moving.
    socketio.emit('move_complete', {})
# End on_move_complete()

# Called when a move is cut short by an e-stop. The bridge has already cleared its busy flag.
# (Drives that drop out with no e-stop engaged are an error, and go to on_error() instead.)
def on_move_aborted():
    print("Move aborted (e-stop engaged).", flush=True)
    # No `move_complete`: the move didn't complete. Clients learn what happened from the e-stop state.
    _publish_state()
# End on_move_aborted()

# Called when the machine encounters an error that stops it accepting commands.
# `recoverable` says whether an e-stop press-and-release can clear it (see _monitor_estop).
# `kind` is 'shutdown' for a failed shutdown, and 'fault' for anything else.
#
# We show the MAX_ERRORS most important errors. Ties go to the older one, which is the more likely root
# cause. An error that doesn't make the cut is only logged, and nothing is announced for it.
def on_error(message: str, recoverable: bool = True, kind: str = 'fault'):
    new = _Error(message, recoverable, kind)
    # Log right away, in case anything else goes wrong
    print(f"[ERROR] {message} ({new.remedy})", flush=True)
    # We have a global variable for this.
    global _errors
    with _error_lock:
        # The same thing reported again (and again) isn't news.
        if any(e.message == message for e in _errors):
            return
        # The sort is stable, so equal priorities stay in the order they arrived.
        ranked = sorted(_errors + [new], key=lambda e: -e.priority)[:MAX_ERRORS]
        if not any(e is new for e in ranked):
            return
        _errors = ranked
    # Let anyone who cares know.
    # Set the LED and inform all clients that the machine cannot accept further commands without a restart.
    _publish_state()
# End on_error()

# Safety net for every thread started through `threading` (including Socket.IO background tasks).
# Without it, an uncaught exception prints a traceback to stderr at best, and the thread just stops.
# If that thread was a move, the UI would sit on "Moving" forever. If it was the e-stop monitor or the
# shutdown-button listener, a safety function would quietly stop working.
# Installed in the entry point below. It doesn't cover the main thread, or exceptions that a framework
# catches and handles itself (e.g. Flask error handlers).
def _thread_excepthook(args: threading.ExceptHookArgs) -> None:
    # A thread that raises SystemExit is just leaving. The default hook ignores it too.
    if args.exc_type is SystemExit:
        return
    thread = args.thread
    name = thread.name if thread is not None else 'unknown'
    print(f"[ERROR] Uncaught exception in thread '{name}':", flush=True)
    traceback.print_exception(args.exc_type, args.exc_value, args.exc_traceback)
    # noinspection PyBroadException
    try:
        # Not recoverable: a thread that died unexpectedly may be the e-stop monitor itself,
        # in which case nothing is left to notice an e-stop press, so "clearable with e-stop" would be a lie.
        on_error(f"Thread '{name}' crashed: {args.exc_value}", recoverable=False)
    except Exception:
        # A hook that raises is no safety net. Log it and carry on.
        traceback.print_exc()
# End _thread_excepthook()

# ---------------------------------------------------------------------------
# E-stop monitor
# ---------------------------------------------------------------------------

_estop_monitor_running = False
# When the e-stop monitor last went round its loop (time.monotonic()), or None before it has
# started. The systemd watchdog heartbeat depends on it (see _watchdog).
_monitor_heartbeat: float | None = None
# The monitor thread's id, so long operations can tell whether they are running inside it.
_monitor_thread_ident: int | None = None

def _tick_monitor() -> None:
    """
    Called from the bridge's polling loops. When that is the monitor thread, it counts as the monitor
    being alive: a startup sequence run by the monitor takes a long time, but is visibly making
    progress. Calls from any other thread (a move, say) are ignored, or they could hide a hung monitor.
    """
    global _monitor_heartbeat
    if threading.get_ident() == _monitor_thread_ident:
        _monitor_heartbeat = time.monotonic()
# End _tick_monitor()

# LinuxCNC runs as its own service and can crash or be restarted while this server stays up
# (turntable-server.service only Wants= it). These track whether we have lost it.
# How long polls must fail in a row before we stop calling the machine ready.
LCNC_LOST_AFTER_SEC = 2.0
# When polls started failing, or None while they succeed.
_lcnc_unreachable_since: float | None = None
# True once polls have failed for LCNC_LOST_AFTER_SEC.
_lcnc_lost: bool = False

def _mark_lcnc_lost() -> None:
    """Stop reporting the machine as ready: LinuxCNC is gone or restarting, and will need re-initializing."""
    global _lcnc_lost, _booted, _in_estop
    if _lcnc_lost:
        return
    _lcnc_lost = True
    print("[WARNING] Lost contact with LinuxCNC. Waiting for it to come back.", flush=True)
    # Whatever was happening is over. Show "booting" until we have re-run startup.
    _booted = False
    _in_estop = False
    bridge.clear_busy()
    _publish_state()
# End _mark_lcnc_lost()

def _note_lcnc_unreachable(exc: BaseException | None = None) -> None:
    """
    A poll of LinuxCNC just failed. Rebuild the connection (a restarted LinuxCNC never answers
    on the old one) and, if this has gone on long enough, stop reporting the machine as ready.
    """
    global _lcnc_unreachable_since
    now = time.monotonic()
    since = _lcnc_unreachable_since
    if since is None:
        since = _lcnc_unreachable_since = now
        # Once per episode, and with the reason: this is the line that explains a "booting" screen.
        detail = f" ({type(exc).__name__}: {exc})" if exc is not None else ''
        print(f"[WARNING] Cannot poll LinuxCNC{detail}. Reconnecting.", flush=True)
    bridge.reconnect(bridge.RECONNECT_INTERVAL)
    if now - since >= LCNC_LOST_AFTER_SEC:
        _mark_lcnc_lost()
# End _note_lcnc_unreachable()

# systemd gives every run of a unit a new InvocationID. Watching it catches a LinuxCNC restart even
# when polling never fails: after a restart the old connection can go on answering from stale
# shared memory, reporting a machine that no longer exists.
LCNC_UNIT = 'linuxcnc.service'
LCNC_UNIT_CHECK_SEC = 1.0
_lcnc_invocation: str | None = None
_lcnc_invocation_checked: float = 0.0

# Python objects that talked to the old LinuxCNC cannot be made to talk to the new one: rebuilding them
# inside this process did not work on the machine, while a fresh process connects fine. So when the
# service restarts, this server restarts too (systemd brings it straight back: Restart=always) and
# connects the way it does at boot. The short delay lets the new LinuxCNC start getting up first, and
# keeps a LinuxCNC that crashes in a loop from making this server restart faster than systemd allows.
LCNC_RESTART_DELAY_SEC = 5.0
# When to restart this server (time.monotonic()), or None if no restart is pending.
_lcnc_restart_due: float | None = None
_restart_requested: bool = False

def _read_lcnc_invocation() -> str | None:
    """The InvocationID of LinuxCNC's current run, or None if systemd can't say (e.g. no systemd)."""
    try:
        result = subprocess.run(['systemctl', 'show', LCNC_UNIT, '-p', 'InvocationID', '--value'],
                                capture_output=True, text=True, timeout=2, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    value = result.stdout.strip()
    return value if result.returncode == 0 and value else None
# End _read_lcnc_invocation()

def _restart_server() -> None:
    """Exit so that systemd starts a fresh server process. Does nothing the second time it is called."""
    global _restart_requested
    if _restart_requested:
        return
    _restart_requested = True
    print("[WARNING] Restarting the server to get a clean connection to the restarted LinuxCNC.", flush=True)
    # SIGTERM takes the normal, clean exit path (see _handle_exit), and does not power off the Pi.
    os.kill(os.getpid(), signal.SIGTERM)
# End _restart_server()

def _check_lcnc_restarted() -> None:
    """If LinuxCNC's service has started a new run since we last looked, drop the machine back to booting."""
    global _lcnc_invocation, _lcnc_invocation_checked, _lcnc_restart_due
    now = time.monotonic()
    if now - _lcnc_invocation_checked < LCNC_UNIT_CHECK_SEC:
        return
    _lcnc_invocation_checked = now
    current = _read_lcnc_invocation()
    if current is None:
        return  # Can't tell. Polling failures still catch a LinuxCNC that has really gone.
    previous, _lcnc_invocation = _lcnc_invocation, current
    if previous is not None and previous != current:
        print(f"[WARNING] LinuxCNC service was restarted. Restarting the server in {LCNC_RESTART_DELAY_SEC:g}s.",
              flush=True)
        _mark_lcnc_lost()
        if _lcnc_restart_due is None:
            _lcnc_restart_due = now + LCNC_RESTART_DELAY_SEC
# End _check_lcnc_restarted()

def _note_lcnc_reachable():
    """A poll of LinuxCNC just succeeded. If we had lost it, bring the machine back up."""
    global _lcnc_unreachable_since, _lcnc_lost
    _lcnc_unreachable_since = None
    if not _lcnc_lost:
        return
    _lcnc_lost = False
    print("LinuxCNC is back. Re-running startup.", flush=True)
    try:
        # A restarted LinuxCNC comes up in e-stop and unhomed, same as at boot.
        bridge.startup_sequence()
        on_ready()
    except Exception as exc:
        on_error(str(exc))
# End _note_lcnc_reachable()

def _monitor_estop():
    """
    Continuously poll LinuxCNC stat for e-stop state changes.
    Designed for use in a background thread.
    """
    global _estop_monitor_running, _in_estop, _booted, _errors, _monitor_thread_ident
    _estop_monitor_running = True
    _monitor_thread_ident = threading.get_ident()
    # Loop for as long as we are supposed to monitor.
    global _monitor_heartbeat
    while _estop_monitor_running:
        _monitor_heartbeat = time.monotonic()
        # noinspection PyBroadException
        try:
            # If `linuxcnc.stat()` isn't available, we need to be prepared
            try:
                # A restarted LinuxCNC may not make polling fail at all. Look at the service too.
                _check_lcnc_restarted()
                if _lcnc_restart_due is not None:
                    # This server is about to restart itself. Polling the old connection means nothing.
                    if time.monotonic() >= _lcnc_restart_due:
                        _restart_server()
                    socketio.sleep(0.25)
                    continue
                try:
                    # Grab the latest information
                    bridge.status.poll()
                except (linuxcnc.error, SystemError) as exc:
                    # Whatever stat.poll() raises (e.g. "emcStatusBuffer invalid"), it means we cannot
                    # talk to LinuxCNC: it is starting, restarting or gone. It is not an engine error
                    # (those arrive through the error channel), and an e-stop could not clear it,
                    # because we couldn't see the e-stop. Reconnect, and drop to "booting" if it persists.
                    _note_lcnc_unreachable(exc)
                    socketio.sleep(0.25)
                    continue
                # Polling worked. If LinuxCNC had gone away and is back, re-initialize first.
                _note_lcnc_reachable()
                # stat.estop is a direct boolean — True when e-stop is active
                currently_estopped = bool(bridge.status.estop)
                if currently_estopped and not _in_estop:
                    # E-stop just became active
                    # Update our records
                    _in_estop = True
                    # Whatever move was running is dead. Don't let a stuck busy flag outlive it.
                    bridge.clear_busy()
                    # An e-stop acts as a fault reset, like on a real machine: it clears recoverable
                    # errors, and releasing it runs the full startup sequence again. If the fault is
                    # still there, startup fails and the error comes straight back.
                    with _error_lock:
                        for error in _errors:
                            if error.recoverable:
                                print(f"E-stop engaged: clearing error ({error.message})", flush=True)
                        _errors = [e for e in _errors if not e.recoverable]
                    # Set the LED to inform the user, and inform all connected clients
                    _publish_state()
                # End if currently_estopped and not _in_estop

                elif not currently_estopped and _in_estop:
                    # E-stop just cleared — full re-init required
                    # Update our records. Until the machine is back up it is "booting", not "ready".
                    _in_estop = False
                    _booted = False
                    _publish_state()
                    # Prepare for LinuxCNC to throw an error.
                    try:
                        # Send commands to bring the machine to a known state ready for commands
                        bridge.startup_sequence()
                        # If it hasn't errored out, then we're ready.
                        on_ready()
                    # If LinuxCNC does throw an error,
                    except Exception as exc:
                        # Error out the machine.
                        on_error(str(exc))

                elif (_booted and not _in_estop and not _shutting_down and not _errors
                      and not bridge.status.enabled):
                    # Booted, no e-stop, nothing already wrong, and yet the drives are off: LinuxCNC dropped
                    # them itself (following error, drive fault). Without this the state would stay "ready"
                    # until the next move silently failed. An e-stop press-and-release re-runs startup,
                    # which re-enables the machine, so the error is recoverable.
                    # `not _errors` also keeps this from re-logging every poll.
                    on_error("Drives disabled without an e-stop (following error or drive fault)")

            except (linuxcnc.error, SystemError) as exc:
                # Not a polling failure (those are handled above), so something the monitor did
                # to LinuxCNC went wrong. This is an error we _don't_ expect. Stop the machine.
                on_error(f"Unexpected LinuxCNC Engine Error: {exc}")
            # End except
        except Exception:
            # Anything else (including an error raised while handling the errors above) must not
            # end this thread: a dead monitor means e-stop presses go unnoticed with no sign of it.
            # Log it and keep polling.
            print("[ERROR] Unexpected exception in e-stop monitor (still polling):", flush=True)
            traceback.print_exc()
        # End except
        # Wait for a quarter of a second.
        # Excuse me, Socket.IO people. Please stop requiring an int when you can easily take a float.
        # noinspection PyTypeChecker
        socketio.sleep(0.25)
# End _monitor_estop()

# ---------------------------------------------------------------------------
# WebSocket events
# ---------------------------------------------------------------------------

@socketio.on('connect')
def handle_connect(_auth=None):
    """
    Runs for every new WebSocket connection. Returning False refuses the connection.
    """
    # The HTTP subnet filter doesn't cover WebSockets, so check here too.
    if not _client_allowed():
        return False
    return True
# End handle_connect()

@socketio.on('get_state')
def handle_get_state() -> None:
    """
    Tells the sender (and only the sender) the machine's current state, as a `machine_status` event.
    Clients ask for this when they connect or reconnect, because they can't know what happened
    while they weren't listening.
    """
    emit('machine_status', _current_state())
# End handle_get_state()

@socketio.on('move_command')
def handle_move_command(data=None) -> None:
    """
    Sanitizes user movement commands, then sends movement commands to LinuxCNC for implementation
    :param data: The data for the move. Contains a number of degrees to rotate, and a direction, 'CW' or 'CCW'.
    """
    def reject_move(rejection_message: str):
        """
        Reject a movement command, informing the sender, and setting the LED to flash accordingly.
        :param rejection_message: The message to send back, indicating why the move was rejected.
        """
        # Set the LED to inform the user that a movement command was rejected. Only when the
        # LED is showing something routine: an e-stop, error or shutdown indication must
        # never be hidden for two seconds by a client sending commands it knows will fail.
        if _current_state()['state'] in ('ready', 'moving'):
            led.set_status('command_rejected', recalculate=_recalculate_led_status)
        # Log it, with what was asked for (clipped: it came from a client, and could be anything).
        print(f"Move rejected from {_client_addr()}: {rejection_message} [{repr(data)[:100]}]", flush=True)
        # Inform the sender of the move that the move was rejected, and why.
        emit('move_error', {'message': rejection_message})
    # End reject_move()

    # Start by sanitizing input
    # Is the data a `dict`, indicating that the payload was JSON?
    if not isinstance(data, dict):
        reject_move('Invalid command format.')
        # We're done with this movement command.
        return

    raw_degrees = data.get('degrees')
    # `True` and `False` would sneak through float() as 1.0 and 0.0. Not a number as far as we're concerned.
    if isinstance(raw_degrees, bool):
        reject_move('Invalid command data.')
        return

    try:  # Both of these must be present and of the proper types:
        # `degrees` must be a float (or castable as such)
        # A missing `degrees` is None, and float(None) raises the TypeError caught below.
        # noinspection PyTypeChecker
        degrees   = float(raw_degrees)
        # `direction` must be a string (or castable as such)
        direction = str(data.get('direction', ''))
    except (TypeError, ValueError):
        reject_move('Invalid command data.')
        return

    # Degrees must be a real number greater than zero, and no more than one full turn.
    # `not (0 < x <= max)` is deliberate: it also catches NaN, which fails every comparison.
    # Infinity is caught by the upper bound.
    if not math.isfinite(degrees) or not (0 < degrees <= MAX_MOVE_DEGREES):
        reject_move(f'Degrees must be greater than 0 and no more than {MAX_MOVE_DEGREES:.0f}.')
        return

    # Direction must be either 'CW' or 'CCW'.
    if direction not in ('CW', 'CCW'):
        reject_move('Direction must be "CW" or "CCW".')
        return

    # Is the machine available for a new movement command?
    # Check and claim under one lock, so only one simultaneous command can win.
    rejection = None
    with _move_lock:
        current_state = _current_state()['state']
        if current_state == 'moving':
            rejection = 'Machine is busy — command rejected.'
        elif current_state != 'ready':
            # E-stop, error, starting up, shutting down. The UI disables itself in these states,
            # but the server is what actually decides.
            rejection = f'Machine is not ready (state: {current_state}) — command rejected.'
        else:
            # We're busy, can't take any more commands until we've finished this one
            bridge.set_busy()
    if rejection:
        reject_move(rejection)
        return

    # If we've reached this point, then implement the move.
    print(f"Move accepted from {_client_addr()}: {degrees:g} deg {direction}", flush=True)
    try:
        # Set the LED to tell the user the machine is moving, and let all clients know.
        _publish_state()
        # Let all clients know that the machine is moving this much, in this direction.
        socketio.emit('move_started', {'degrees': degrees, 'direction': direction})
        # Send the move to LinuxCNC through the bridge.
        socketio.start_background_task(bridge.send_move, degrees, direction)
    except Exception:
        # The machine is marked busy, but nothing will ever mark it idle again: the thread that
        # does that never started. Left alone, the page would show "Moving" until an e-stop.
        bridge.clear_busy()
        # noinspection PyBroadException
        try:
            _publish_state()
        except Exception:
            traceback.print_exc()
        raise
# End handle_move_command()

# ---------------------------------------------------------------------------
# Shutdown
#
# Powering off the Pi is an explicit request: the word "shutdown" sent over the control
# socket (the physical button does this). It is NOT a side effect of any signal.
# SIGTERM and SIGINT only mean "exit the server", so `systemctl stop/restart`, Ctrl-C, and
# the operating system's own shutdown sequence can never start a second shutdown, and the
# server never makes systemd wait for it.
# ---------------------------------------------------------------------------

def _shutdown_sequence():
    """
    Set the LED, broadcast a shutdown notice to all connected clients, wait briefly for
    sockets to flush, then halt the system. Runs as a background thread.
    """
    global _shutting_down, _errors
    # Already on our way down? Don't do it twice (e.g. a second button press).
    with _shutdown_lock:
        if _shutting_down:
            return
        _shutting_down = True
    print("Shutdown requested over control socket.", flush=True)
    # This attempt replaces any earlier failed one, so a retry that fails again doesn't stack up
    # duplicates, and one that works doesn't leave a stale failure behind.
    with _error_lock:
        _errors = [e for e in _errors if e.kind != 'shutdown']
    # Update the LED and let all clients know.
    _publish_state()
    socketio.sleep(3)
    # systemd will send this server SIGTERM as part of the shutdown. _handle_exit() makes
    # that exit immediately, so the Pi isn't held up waiting for us.
    try:
        result = subprocess.run(SHUTDOWN_COMMAND, capture_output=True, text=True,
                                timeout=SHUTDOWN_COMMAND_TIMEOUT_SEC)
        failure = f"exit status {result.returncode}: {result.stderr.strip()}" if result.returncode else ''
    except (OSError, subprocess.SubprocessError) as exc:
        failure = f"{type(exc).__name__}: {exc}"
    if failure:
        # Without this the machine would sit on "Shutting down" (red/blue) forever, still
        # powered on, because the one request that could end it has already been used up.
        print(f"[ERROR] Shutdown command failed ({failure})", flush=True)
        with _shutdown_lock:
            _shutting_down = False
        # It outranks every other error, so it always makes the list, and on_error() always announces it.
        on_error(f"The shutdown command failed ({failure}). The turntable is still running.", kind='shutdown')
# End _shutdown_sequence()

def _control_listener():
    """
    Accepts one-word commands on a Unix socket that only this server's user can open.
    Currently, the only command is "shutdown". Runs as a background thread.
    """
    try:
        # Remove a stale socket file left by a previous run.
        if os.path.exists(CONTROL_SOCKET):
            os.unlink(CONTROL_SOCKET)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        # Create the socket file as mode 0600 (umask 0177 clears everything but rw for the owner).
        old_umask = os.umask(0o177)
        try:
            server.bind(CONTROL_SOCKET)
        finally:
            os.umask(old_umask)
        server.listen(1)
        print(f"Control socket ready: {CONTROL_SOCKET}", flush=True)
    except OSError as exc:
        # The machine still works without this. Only the button's graceful path is lost: it
        # falls back to a direct shutdown. Log it loudly and carry on.
        print(f"[WARNING] Could not create control socket ({CONTROL_SOCKET}): {exc}", flush=True)
        return

    while True:
        try:
            conn, _ = server.accept()
        except OSError as exc:
            print(f"[WARNING] Control socket accept error: {exc}", flush=True)
            socketio.sleep(1)
            continue
        # A misbehaving client must never kill the listener.
        try:
            with conn:
                conn.settimeout(2)
                command = conn.recv(64).strip()
                if command == b'shutdown':
                    conn.sendall(b'ok\n')
                    socketio.start_background_task(_shutdown_sequence)
                else:
                    conn.sendall(b'unknown command\n')
        except OSError as exc:
            print(f"[WARNING] Control socket client error: {exc}", flush=True)
# End _control_listener()

def _handle_exit(_signum, _frame):
    """
    Called on SIGTERM (systemd stop or restart, or the operating system shutting down) and
    SIGINT (Ctrl-C). Exits the server promptly. Does NOT power off the Pi.
    """
    try:
        os.unlink(CONTROL_SOCKET)
    except OSError:
        pass
    # Raised in the main thread, which is sitting in the web server's loop. That unwinds the
    # loop and ends the process. Background threads are daemon threads and go with it.
    raise SystemExit(0)
# End _handle_exit()

signal.signal(signal.SIGTERM, _handle_exit)
signal.signal(signal.SIGINT,  _handle_exit)

# ---------------------------------------------------------------------------
# systemd watchdog
#
# turntable-server.service sets WatchdogSec=, so systemd restarts the server if it stops
# sending a heartbeat. That covers the failures nothing inside the process can report: a
# linuxcnc call that blocks while holding the interpreter lock freezes every thread,
# including the web server and this one.
# ---------------------------------------------------------------------------

# How long the e-stop monitor may go without completing a loop, or ticking from inside a long
# operation (see _tick_monitor), before the heartbeat stops. Re-running the startup sequence in the
# monitor takes minutes in the worst case, but it ticks all the way through, so it isn't mistaken for
# a hang. What is left to catch is a single call that never returns.
MONITOR_STALL_SEC = 30.0

def _sd_notify(message: str) -> bool:
    """Send *message* to systemd's notify socket. Does nothing (False) when not run by systemd."""
    address = os.environ.get('NOTIFY_SOCKET')
    if not address:
        return False
    if address.startswith('@'):  # abstract socket
        address = '\0' + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(address)
            sock.sendall(message.encode())
        return True
    except OSError:
        return False
# End _sd_notify()

def _monitor_healthy(now: float | None = None) -> bool:
    """False if the e-stop monitor started but has since stopped looping."""
    if _monitor_heartbeat is None:  # Not started (yet, or not at all): nothing to judge.
        return True
    if now is None:
        now = time.monotonic()
    return now - _monitor_heartbeat < MONITOR_STALL_SEC
# End _monitor_healthy()

def _watchdog():
    """Sends systemd a heartbeat at a third of the watchdog interval while the server is healthy."""
    try:
        interval = int(os.environ['WATCHDOG_USEC']) / 1_000_000 / 3
    except (KeyError, ValueError):
        return  # Not running under a watchdog.
    print(f"Watchdog heartbeat every {interval:.1f}s", flush=True)
    while True:
        if _monitor_healthy():
            _sd_notify('WATCHDOG=1')
        else:
            print("[ERROR] E-stop monitor has stopped; withholding watchdog heartbeat.", flush=True)
        time.sleep(interval)
# End _watchdog()

# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def _startup():
    """
    Runs the network initialization and LinuxCNC startup sequence in sequence.
    Both must succeed before the machine is considered ready.
    Designed for use in the startup background thread.
    """
    # Resolve the allowed network first — the subnet filter is closed until this succeeds.
    _init_network()
    # If _init_network() hit an unrecoverable error, _errors won't be empty.
    # Don't proceed to LinuxCNC startup in that case.
    if _errors:
        return
    # Keep following eth0 from here on, so a changed lease can't quietly lock everyone out.
    socketio.start_background_task(_watch_network)
    # Now bring LinuxCNC up.
    bridge.startup()
    # The monitor only helps when the e-stop can clear the failure. Otherwise, skip it.
    if any(not e.recoverable for e in _errors):
        return
    # E-stop monitor runs independently for its entire lifetime. It also runs after a recoverable
    # startup failure, because pressing the e-stop is how the user retries.
    socketio.start_background_task(_monitor_estop)
#END _startup()

if __name__ == '__main__':
    # No thread should be able to die silently from here on.
    threading.excepthook = _thread_excepthook
    # Heartbeat for systemd's watchdog, from the very start: it covers the slow startup too.
    socketio.start_background_task(_watchdog)
    # Set the LED to communicate that the machine is setting up
    led.set_status('booting')
    # Set up the bridge
    bridge = LinuxCNCBridge(
        on_ready=on_ready,
        on_move_complete=on_move_complete,
        on_error=on_error,
        on_move_aborted=on_move_aborted,
        on_tick=lambda: _tick_monitor(),
    )
    # Listen for the shutdown button right away, independent of the network or LinuxCNC coming up.
    socketio.start_background_task(_control_listener)
    # Network init and LinuxCNC startup run sequentially in a single background
    # thread so the web server is already accepting connections while the
    # machine initializes. The subnet filter stays closed until network init succeeds.
    socketio.start_background_task(_startup)
    # `allow_unsafe_werkzeug`: threading mode uses Werkzeug's built-in server, which refuses to run
    # under systemd without this. Acceptable here: a handful of clients on a private LAN, behind the
    # subnet filter. (If that ever changes, Gunicorn with one worker and several threads is the upgrade path.)
    socketio.run(app, host=SERVER_HOST, port=SERVER_PORT, allow_unsafe_werkzeug=True)