"""turntable_server behavior: validation, state, error handling, shutdown, watchdog."""
import ipaddress
import math
import socket
import subprocess
import threading

import pytest


def _client(server, address='127.0.0.1'):
    """A fake Socket.IO client connecting from *address* (the test client sends none by default)."""
    http = server.app.test_client()
    http.environ_base['REMOTE_ADDR'] = address
    return server.socketio.test_client(server.app, flask_test_client=http)


def _send(server, payload):
    """Send a move_command from a fake client and return everything it received."""
    client = _client(server)
    client.get_received()
    try:
        client.emit('move_command', payload)
    except RuntimeError:
        pass  # a handler that raises is part of what some tests check
    received = client.get_received()
    client.disconnect()
    return received


def _names(received):
    return [r['name'] for r in received]


# --- subnet filter ------------------------------------------------------------

def test_client_inside_the_network_connects(server):
    assert _client(server, '127.0.0.5').is_connected()


def test_client_outside_the_network_is_refused(server):
    assert not _client(server, '203.0.113.9').is_connected()


def test_everything_is_refused_until_the_network_is_known(server):
    server.ALLOWED_NETWORK = None
    assert not _client(server).is_connected()


def test_unparseable_client_address_is_refused(server):
    assert not _client(server, 'not-an-ip').is_connected()


# --- validation -------------------------------------------------------------

@pytest.mark.parametrize('payload', [
    None, [], 'text', 5,
    {}, {'degrees': 90}, {'direction': 'CW'},
    {'degrees': True, 'direction': 'CW'},
    {'degrees': 'abc', 'direction': 'CW'},
    {'degrees': 0, 'direction': 'CW'},
    {'degrees': -5, 'direction': 'CW'},
    {'degrees': 360.01, 'direction': 'CW'},
    {'degrees': math.inf, 'direction': 'CW'},
    {'degrees': math.nan, 'direction': 'CW'},
    {'degrees': 90, 'direction': 'cw'},
    {'degrees': 90, 'direction': 'LEFT'},
])
def test_bad_commands_are_rejected_and_nothing_moves(server, payload):
    received = _send(server, payload)
    assert 'move_error' in _names(received)
    assert 'move_started' not in _names(received)
    assert server.tasks == []
    assert not server.bridge.is_busy


@pytest.mark.parametrize('degrees', [360, 0.0001, '45'])
def test_good_command_is_accepted(server, degrees):
    received = _send(server, {'degrees': degrees, 'direction': 'CCW'})
    assert 'move_started' in _names(received)
    assert len(server.tasks) == 1
    assert server.bridge.is_busy


def test_second_command_while_moving_is_refused(server):
    _send(server, {'degrees': 90, 'direction': 'CW'})
    received = _send(server, {'degrees': 90, 'direction': 'CW'})
    assert 'move_error' in _names(received)
    assert len(server.tasks) == 1


def test_simultaneous_commands_only_one_wins(server):
    results = []
    barrier = threading.Barrier(8)

    def go():
        barrier.wait()
        results.append(_names(_send(server, {'degrees': 10, 'direction': 'CW'})))

    threads = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(server.tasks) == 1
    # move_started is broadcast to every connected client, so count the rejections instead:
    # exactly one command won, and everyone else was told no.
    assert sum('move_error' in r for r in results) == 7


@pytest.mark.parametrize('flag', ['_in_estop', '_shutting_down'])
def test_commands_refused_when_not_ready(server, flag):
    setattr(server, flag, True)
    assert 'move_error' in _names(_send(server, {'degrees': 90, 'direction': 'CW'}))
    assert server.tasks == []


def test_busy_flag_is_released_if_the_move_cannot_be_started(server, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError('cannot start thread')
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(server.socketio, 'start_background_task', boom)
    _send(server, {'degrees': 90, 'direction': 'CW'})
    assert not server.bridge.is_busy
    assert server._current_state()['state'] == 'ready'


# --- LED --------------------------------------------------------------------

def test_rejected_command_flashes_led_when_ready(server):
    _send(server, {'degrees': -1, 'direction': 'CW'})
    assert server.led_calls == ['command_rejected']


@pytest.mark.parametrize('flag', ['_in_estop', '_shutting_down'])
def test_rejected_command_never_hides_a_safety_led(server, flag):
    setattr(server, flag, True)
    _send(server, {'degrees': 90, 'direction': 'CW'})
    assert 'command_rejected' not in server.led_calls


def test_rejected_command_never_hides_an_error_led(server):
    server.on_error('boom')
    server.led_calls.clear()
    _send(server, {'degrees': 90, 'direction': 'CW'})
    assert 'command_rejected' not in server.led_calls


# --- errors -----------------------------------------------------------------

def _record_publishes(server, monkeypatch):
    published = []
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(server, '_publish_state', lambda: published.append(server._current_state()))
    return published


def _messages(server):
    return [e.message for e in server._errors]


def test_two_errors_are_kept_under_concurrency(server, monkeypatch):
    published = _record_publishes(server, monkeypatch)
    barrier = threading.Barrier(16)

    def fail(i):
        barrier.wait()
        server.on_error(f'error {i}')

    threads = [threading.Thread(target=fail, args=(i,)) for i in range(16)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(server._errors) == server.MAX_ERRORS == 2
    assert len(published) == 2                  # one per error shown; the other 14 stay quiet


def test_error_state_reports_recoverability(server):
    server.on_error('x', recoverable=False)
    assert server._current_state() == {'state': 'error', 'message': 'x', 'errors': ['x'],
                                       'recoverable': False, 'remedy': 'restart'}


def test_ties_go_to_the_older_error(server, monkeypatch):
    published = _record_publishes(server, monkeypatch)
    for name in ('first', 'second', 'third'):
        server.on_error(name)
    assert _messages(server) == ['first', 'second']
    assert len(published) == 2                  # 'third' is logged but not announced


def test_a_more_important_error_displaces_a_lesser_one(server):
    server.on_error('first')
    server.on_error('second')
    server.on_error('no network', recoverable=False)
    assert _messages(server) == ['no network', 'first']
    assert server._current_state()['remedy'] == 'restart'


def test_an_error_that_needs_a_restart_is_always_kept(server):
    for name in ('a', 'b', 'c'):
        server.on_error(name)
    server.on_error('shutdown failed', kind='shutdown')
    server.on_error('gone for good', recoverable=False)
    assert 'gone for good' in _messages(server)
    assert server._current_state()['recoverable'] is False


def test_a_repeated_error_is_ignored(server, monkeypatch):
    published = _record_publishes(server, monkeypatch)
    server.on_error('boom')
    server.on_error('boom')
    assert _messages(server) == ['boom']
    assert len(published) == 1


def test_a_failed_shutdown_leads_and_sets_the_remedy(server):
    server.on_error('no network', recoverable=False)
    server.on_error('shutdown failed', kind='shutdown')
    state = server._current_state()
    assert state['errors'] == ['shutdown failed', 'no network']
    assert state['remedy'] == 'power_button'
    assert state['recoverable'] is False        # the e-stop still won't clear everything


def test_failed_shutdown_with_an_existing_error_shows_both(server, monkeypatch):
    # Pi test plan 4.3: the page used to stay on "Shutting down" because the first error was kept
    # and nothing was announced for the new one.
    server.on_error('Drives disabled without an e-stop')
    published = _record_publishes(server, monkeypatch)
    monkeypatch.setattr(server.subprocess, 'run', _fake_run(returncode=1, stderr='no sudo'))
    server._shutdown_sequence()
    assert published[0] == {'state': 'shutdown'}
    last = published[-1]
    assert last['state'] == 'error'
    assert last['errors'][1] == 'Drives disabled without an e-stop'
    assert last['errors'][0].startswith('The shutdown command failed')
    assert last['remedy'] == 'power_button'
    assert not server._shutting_down


def test_a_shutdown_retry_replaces_the_earlier_failure(server, monkeypatch):
    monkeypatch.setattr(server.subprocess, 'run', _fake_run(returncode=1, stderr='no sudo'))
    server._shutdown_sequence()
    server._shutdown_sequence()
    assert len([e for e in server._errors if e.kind == 'shutdown']) == 1


def test_a_shutdown_that_works_leaves_no_stale_failure(server, monkeypatch):
    monkeypatch.setattr(server.subprocess, 'run', _fake_run(returncode=1, stderr='no sudo'))
    server._shutdown_sequence()
    monkeypatch.setattr(server.subprocess, 'run', _fake_run())
    server._shutdown_sequence()
    assert not server._errors


# --- shutdown ---------------------------------------------------------------

def _fake_run(returncode=0, stderr='', raises=None):
    def run(cmd, **kwargs):
        # noinspection PyUnresolvedReferences
        run.cmd = cmd
        # noinspection PyUnresolvedReferences
        run.kwargs = kwargs
        if raises:
            raise raises
        return subprocess.CompletedProcess(cmd, returncode, '', stderr)
    return run


def test_successful_shutdown_stays_in_shutdown_state(server, monkeypatch):
    run = _fake_run()
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(server.subprocess, 'run', run)
    server._shutdown_sequence()
    assert server._current_state() == {'state': 'shutdown'}
    # noinspection PyUnresolvedReferences
    assert run.cmd == server.SHUTDOWN_COMMAND
    # A hung sudo must not hold the shutdown thread forever.
    # noinspection PyUnresolvedReferences
    assert run.kwargs['timeout'] == server.SHUTDOWN_COMMAND_TIMEOUT_SEC


@pytest.mark.parametrize('run', [
    _fake_run(returncode=1, stderr='sudo: a password is required'),
    _fake_run(raises=FileNotFoundError('sudo')),
    _fake_run(raises=subprocess.TimeoutExpired('sudo', 30)),
])
def test_failed_shutdown_is_reported_not_left_stuck(server, monkeypatch, run):
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(server.subprocess, 'run', run)
    server._shutdown_sequence()
    state = server._current_state()
    assert state['state'] == 'error'
    assert 'shutdown' in state['message'].lower()
    assert not server._shutting_down


def test_shutdown_command_matches_sudoers_entry():
    from pathlib import Path
    import turntable_server
    sudoers = (Path(__file__).parent.parent / 'sudoers.d' / 'turntable-shutdown').read_text()
    rule = [l for l in sudoers.splitlines() if l.startswith('turntable')][0]
    allowed = rule.split('NOPASSWD:')[1].strip()
    # SHUTDOWN_COMMAND is `sudo -n <allowed command...>`
    assert ' '.join(turntable_server.SHUTDOWN_COMMAND[2:]) == allowed


# --- network ----------------------------------------------------------------

def test_network_change_is_picked_up(server, monkeypatch):
    new = ipaddress.IPv4Network('192.168.7.0/24')
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(server, '_get_interface_network', lambda _iface='eth0': new)
    assert server._refresh_network() is True
    assert server.ALLOWED_NETWORK == new
    assert server._refresh_network() is False  # unchanged


def test_failed_network_read_keeps_the_old_network(server, monkeypatch):
    before = server.ALLOWED_NETWORK
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(server, '_get_interface_network', lambda _iface='eth0': None)
    assert server._refresh_network() is False
    assert server.ALLOWED_NETWORK == before


def test_init_network_waits_for_a_late_cable_without_erroring(server, monkeypatch):
    """Test plan 5.3: no cable for a long time (far past the old 2 min limit), then plugged in."""
    late = ipaddress.IPv4Network('192.168.7.0/24')
    reads = []

    def fake_read(_iface='eth0'):
        reads.append(1)
        return late if len(reads) > 500 else None

    sleeps = []
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(server, '_get_interface_network', fake_read)
    monkeypatch.setattr(server.socketio, 'sleep', lambda s=0: sleeps.append(s))
    server.ALLOWED_NETWORK = None
    server._errors = []

    server._init_network()

    assert len(reads) == 501
    assert server.ALLOWED_NETWORK == late
    assert server._errors == []  # never became an error, so nothing needs a restart
    assert all(s == server.NETWORK_RETRY_DELAY_SEC for s in sleeps)


# --- watchdog ---------------------------------------------------------------

def test_monitor_health(server):
    assert server._monitor_healthy(now=1e9)               # never started: nothing to judge
    server._monitor_heartbeat = 1000.0
    assert server._monitor_healthy(now=1000.0 + server.MONITOR_STALL_SEC - 1)
    assert not server._monitor_healthy(now=1000.0 + server.MONITOR_STALL_SEC + 1)


def test_sd_notify_without_systemd_is_a_noop(monkeypatch, server):
    monkeypatch.delenv('NOTIFY_SOCKET', raising=False)
    assert server._sd_notify('WATCHDOG=1') is False


def test_sd_notify_reaches_a_notify_socket(monkeypatch, server, tmp_path):
    path = str(tmp_path / 'notify')
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    listener.bind(path)
    listener.settimeout(2)
    monkeypatch.setenv('NOTIFY_SOCKET', path)
    assert server._sd_notify('WATCHDOG=1') is True
    assert listener.recv(64) == b'WATCHDOG=1'
    listener.close()


def test_sd_notify_survives_a_dead_socket(monkeypatch, server, tmp_path):
    monkeypatch.setenv('NOTIFY_SOCKET', str(tmp_path / 'nobody-home'))
    assert server._sd_notify('WATCHDOG=1') is False


# --- logging ------------------------------------------------------------------

def test_state_changes_are_logged_once(server, capsys):
    server._last_logged_state = None
    server._publish_state()
    server._publish_state()          # same state again: no second line
    server.bridge.set_busy()
    server._publish_state()
    out = capsys.readouterr().out
    assert out.count('State: ') == 2
    assert 'State: start -> ready' in out
    assert 'State: ready -> moving' in out


def test_error_message_is_in_the_state_log(server, capsys):
    server.on_error('boom')
    assert '-> error (boom)' in capsys.readouterr().out


def test_accepted_and_rejected_moves_are_logged(server, capsys):
    _send(server, {'degrees': 45, 'direction': 'CW'})
    _send(server, {'degrees': 999, 'direction': 'CW'})
    out = capsys.readouterr().out
    assert 'Move accepted from 127.0.0.1: 45 deg CW' in out
    assert 'Move rejected from 127.0.0.1:' in out


# --- monitor liveness ticks ----------------------------------------------------

def test_tick_from_monitor_thread_counts_as_alive(server):
    import threading
    server._monitor_thread_ident = threading.get_ident()
    server._monitor_heartbeat = 1.0
    server._tick_monitor()
    assert server._monitor_heartbeat > 1.0


def test_tick_from_another_thread_is_ignored(server):
    import threading
    server._monitor_thread_ident = threading.get_ident() + 1     # someone else
    server._monitor_heartbeat = 1.0
    t = threading.Thread(target=server._tick_monitor)
    t.start(); t.join()
    assert server._monitor_heartbeat == 1.0     # a busy move thread must not hide a hung monitor


def test_stall_limit_is_tight_but_longer_than_a_poll(server):
    assert 10 <= server.MONITOR_STALL_SEC <= 60
