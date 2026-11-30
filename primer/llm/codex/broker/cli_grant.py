"""Private Linux host grant pipe for the maintained Codex CLI executable."""
from contextlib import ExitStack
from pathlib import Path
import sys

from primer.llm.codex.request import compact
from .host import HostTrust
from .security import MAX_RECORD, require


TRUST = Path('/etc/primer/codex-cli')


def serve(directory, source, sink):
    command = source.readline(9)
    require(command == b'begin\n')
    with ExitStack() as owned:
        host = HostTrust(directory)
        owned.callback(host.close)
        store, policy = host.open_policy_store()
        owned.callback(store.close)
        binding = host.cli_binding()
        while command == b'begin\n':
            require(host.cli_binding() == binding)
            initial = policy.grant(host.account)
            frame = compact({**binding, 'models': sorted(initial[2])}).encode() + b'\n'
            require(len(frame) <= MAX_RECORD)
            sink.write(frame)
            sink.flush()
            decision = source.readline(9)
            if decision == b'check\n':
                require(host.cli_binding() == binding and policy.grant(host.account) == initial)
                sink.write(b'ok\n')
                sink.flush()
                decision = source.readline(9)
            if decision == b'confirm\n':
                require(host.cli_binding() == binding and policy.grant(host.account) == initial)
                sink.write(b'ok\n')
            else:
                require(decision == b'discard\n')
                sink.write(b'dropped\n')
            sink.flush()
            command = source.readline(9)
        require(command == b'close\n')
    # Closing the service lifetime must surface disposal failures.
    sink.write(b'closed\n')
    sink.flush()


def main():
    try:
        require(len(sys.argv) == 1)
        serve(TRUST, sys.stdin.buffer, sys.stdout.buffer)
    except Exception:
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
