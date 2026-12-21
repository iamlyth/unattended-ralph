"""Operator-only failure metadata. Never read by the campaign or included in clones."""
from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
import json
import os
from pathlib import Path
import re
import stat
import sys

from .parallel import SubagentResult


FILENAME = 'factory-audit-failures.jsonl'


class Routing(Enum):
    SWITCH = 'provider_switch'
    TERMINAL = 'terminal_failure'
    EXHAUSTED = 'recovery_spent'
    UNCONFIGURED = 'no_fallback'
    SAME = 'same_provider'
    PEER = 'terminal_peer'
    DRIFT = 'source_changed'


def _identifier(value: str) -> str:
    # Configuration labels only; no URLs, flags, arbitrary arguments or paths.
    return value if isinstance(value, str) and re.fullmatch(r'[\w.:-]{1,96}', value, re.ASCII) else 'unknown'


def _append(root: Path, record: dict) -> None:
    # A local Git clone does not copy the operator's private Git metadata.
    directory = os.open(root / '.git', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(FILENAME, os.O_APPEND | os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                     0o600, dir_fd=directory)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.geteuid() or info.st_mode & 0o077):
                raise OSError('unsafe diagnostic destination')
            line = (json.dumps(record, separators=(',', ':')) + '\n').encode('ascii')
            if os.write(fd, line) != len(line):
                raise OSError('short diagnostic write')
        finally:
            os.close(fd)
    finally:
        os.close(directory)


def record_failure(root: Path, revision: str, task_id: int, result: SubagentResult,
                   provider: str, model: str, fallback: bool, routing: Routing) -> None:
    """Record one failed specialist batch result, not a finding or a verdict."""
    if not re.fullmatch(r'[a-f0-9]{40}(?:[a-f0-9]{24})?', revision):
        return  # Never persist an arbitrary revision expression.
    trace = result.audit_trace
    try:
        _append(root, {
            'timestamp': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'task': task_id, 'revision': revision, 'auditor': _identifier(result.name),
            'provider': _identifier(provider), 'model': _identifier(model),
            'elapsed_ms': result.elapsed_ms, 'exit_code': result.exit_code,
            'failure': result.audit_failure.name.lower() if result.audit_failure else 'invalid_report',
            'reason': result.failure_label or 'invalid_report',
            'replay_state': trace.replay.name.lower() if trace and trace.replay else None,
            'issue': trace.issue.value if trace and trace.issue else None,
            'field': trace.field if trace else None,
            'correction_attempted': trace.correction_attempted if trace else None,
            'fallback': fallback, 'transport_retried': result.transport_retried,
            'switch_trigger': result.failover_reason, 'routing': routing.value,
        })
    except OSError:
        # A logging failure cannot turn a failure into acceptance or change routing.
        print(f'  audit: unable to append private .git/{FILENAME}', file=sys.stderr)
