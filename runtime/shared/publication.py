"""Durable intent and receipts; publishers own validation and live reconciliation."""
import hashlib
import fcntl
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
import uuid

from shared import workflow_storage
from shared.private_state import atomic_bytes, read, write
from shared.diagnostics import Diagnostic, command, task


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True,
                                    separators=(',', ':')).encode()).hexdigest()


def now():
    return datetime.now(timezone.utc).isoformat()


def provenance():
    # References supplied by the native host, never a copied session/transcript.
    return {key: os.environ[key] for key in ('CODEX_THREAD_ID', 'CLAUDE_SESSION_ID', 'DK_WORKFLOW_RUN_ID')
            if os.environ.get(key)}


def safe_error(value):
    if isinstance(value, bytes):
        value = value.decode('utf-8', errors='replace')
    if not isinstance(value, str):
        return None
    value = re.sub(r'(?im)^.*(?:authorization|cookie|token|api[-_]key)\s*[:=].*$', '[redacted]', value)
    return re.sub(r'\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)\b', '[redacted]', value)[:4096]


def prepare(kind, target, expected, approved, reconcile_argv, *, repository=None, directory=None):
    directory = workflow_storage.allocate(repository=repository) if directory is None else workflow_storage.owned(directory)
    path = directory / (kind + '-' + uuid.uuid4().hex + '.json')
    request = {'kind': kind, 'target': target, 'expected': expected, 'approved': approved}
    value = {'schema_version': 1, 'operation_id': uuid.uuid4().hex,
             'request': request, 'request_hash': digest(request), 'status': 'prepared',
             'reconcile_argv': [str(x) for x in reconcile_argv] + ['--operation', str(path)]}
    if kind == 'request-review':
        value.update(created_at=now(), origin=provenance())
    write(path, value)
    return {'operation': str(path), **value}


def load(path, kind=None):
    path = Path(path).resolve()
    workflow_storage.owned(path)
    value = read(path, None)
    if (not isinstance(value, dict) or type(value.get('schema_version')) is not int or value['schema_version'] != 1
            or not isinstance(value.get('operation_id'), str) or not value['operation_id']
            or not isinstance(value.get('request'), dict) or set(value['request']) != {'kind', 'target', 'expected', 'approved'}
            or not isinstance(value['request']['expected'], dict) or not isinstance(value['request']['approved'], dict)
            or not isinstance(value.get('reconcile_argv'), list) or not value['reconcile_argv']
            or not all(isinstance(v, str) for v in value['reconcile_argv'])
            or value.get('request_hash') != digest(value.get('request'))
            or kind and value['request']['kind'] != kind
            or value.get('status') not in {'prepared', 'pending', 'verified', 'not_applied', 'disposed'}):
        raise ValueError('invalid or changed prepared publication')
    if ('intent' in value and (value['status'] == 'prepared' or value['intent'] != {
            'operation_id': value['operation_id'], 'request_hash': value['request_hash']})):
        raise ValueError('prepared publication intent changed; retain recovery evidence')
    if value['status'] == 'pending' and 'intent' not in value:
        raise ValueError('pending publication intent is missing')
    if value['status'] == 'disposed':
        record = value.get('edit_pr_disposition')
        if (value['request']['kind'] != 'edit-pr' or 'intent' not in value
                or not isinstance(record, dict)
                or set(record) != {'decision', 'reason', 'observation', 'authorization', 'request_hash'}
                or record['decision'] != 'no_resend' or record['request_hash'] != value['request_hash']
                or any(not isinstance(record[k], str) or not record[k].strip()
                       for k in ('reason', 'authorization'))
                or not isinstance(record['observation'], str)
                or not re.fullmatch('[0-9a-f]{64}', record['observation'])
                or record['observation'] != value.get('edit_pr_observation')
                or value.get('receipt') is not None):
            raise ValueError('invalid retired edit disposition; preserve original recovery evidence')
    return value


def disposed(path, value):
    return {'operation': str(path), 'status': 'disposed', 'historical_status': 'pending',
            'delivery': 'unknown', 'edit_obligation': 'no_resend',
            'disposition': value['edit_pr_disposition']}


def require_target(path, kind, pr):
    value = load(path, kind)
    if pr is not None and value['request']['target'].lower() != pr.lower():
        raise ValueError('common PR context conflicts with the retained publication target')
    return value


def refresh_prepared(path, kind, expected, approved):
    """Refresh undispatched evidence, retaining every original preparation."""
    path = Path(path).resolve()
    with path.with_name(path.name + '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        value = load(path, kind)
        if value['status'] == 'prepared':
            request = {**value['request'], 'expected': expected, 'approved': approved}
            if request != value['request']:
                snapshot = path.with_name(path.name + '.prepared-' + uuid.uuid4().hex)
                atomic_bytes(snapshot, path.read_bytes())
                value.setdefault('preparations', []).append(str(snapshot))
                value.update(request=request, request_hash=digest(request))
                write(path, value)
        return {'operation': str(path), **value, 'reused_intent': True}


def execute(path, kind, *, check, send, observe, reconcile=False, reconcile_argv=None,
            confirm_not_applied=None):
    """Never retry a mutation. An intent without a verified receipt only permits reads.

    observe returns verified evidence, or raises. check is called even for receipt
    reuse; it must enforce the publisher's current readiness independently of history.
    """
    path = Path(path).resolve()
    load(path, kind)

    def operate(value):
        if value['request_hash'] != digest(value['request']):
            raise ValueError('prepared publication changed')
        def pending(exc):
            return Diagnostic('publication_uncertain',
                'Publication requires read-only reconciliation: ' + str(exc),
                command(([str(x) for x in reconcile_argv] + ['--operation',str(path)])
                        if reconcile_argv else value['reconcile_argv'], path), dispatched=True)

        def not_ready(exc):
            return Diagnostic('publication_not_ready',
                'Publication receipt is retained; current readiness failed: ' + str(exc),
                task('Refresh current evidence and satisfy the current workflow gate. Do not repeat the publication.', path),
                dispatched=True)

        def terminal():
            if reconcile:
                return {'operation': str(path), 'status': 'not_applied', 'reused': True}
            raise Diagnostic('fresh_preparation_required', 'Publication was not applied. Prepare and review a new publication.',
                             task('Prepare a fresh publication with current evidence and the reviewed exact lease.', path))

        def settle_rejection():
            if value['status'] == 'pending' and confirm_not_applied and confirm_not_applied(value):
                value['status'] = 'not_applied'
                write(path, value)
                return True
            return False

        # A terminal outcome cannot acquire a success receipt from later live state.
        if value['status'] == 'disposed':
            if reconcile:
                return disposed(path, value)
            raise Diagnostic('fresh_preparation_required',
                'This edit was retired without resending; prepare a fresh authorized edit.',
                task('Review current PR metadata and prepare a separately authorized publication.', path))
        if value['status'] == 'not_applied' or settle_rejection():
            return terminal()

        phase = 'reconcile' if value['status'] in {'pending', 'verified'} or reconcile else 'check'

        def retain_failure(exc):
            def output(key):
                value = getattr(exc, key, None)
                # TimeoutExpired carries bytes even when the subprocess used text=True.
                return value.decode('utf-8', errors='replace') if isinstance(value, bytes) else value
            failure = {'message': str(exc), 'stdout': output('stdout'),
                       'stderr': output('stderr'), 'response': output('response'),
                       'phase': phase, 'observed_at': now(), 'exit_status': getattr(exc, 'returncode', None)}
            if kind == 'request-review':
                # Body hashes and sizes identify transport evidence without saving
                # response headers, credentials or arbitrary GitHub response bodies.
                for key in ('stdout', 'response'):
                    raw = failure[key]
                    failure[key] = None if raw is None else {'sha256': digest(raw), 'length': len(str(raw))}
                failure['message'] = safe_error(str(exc))
                failure['stderr'] = safe_error(failure['stderr'])
                match = re.search(r'\bHTTP (\d{3})\b', failure['stderr'] or '')
                failure['http_status'] = int(match[1]) if match else None
            # A later read failure is not the original dispatch failure.
            if phase == 'reconcile':
                value['reconciliation_failure'] = failure
            else:
                value.setdefault('failure', failure)
            if 'response' not in value and failure['response'] is not None:
                value['response'] = failure['response']
            try:
                write(path, value)
            except OSError:
                pass  # Keep the original failure and existing durable intent.

        if value['status'] in {'pending', 'verified'} or reconcile:
            receipt_saved = value['status'] == 'verified'
            try:
                evidence = observe(value)
                value.update(status='verified', receipt=evidence)
                write(path, value)
                receipt_saved = True
                # Receipt reconciliation and present readiness are distinct. A
                # changed governing source cannot erase a confirmed mutation.
                check(value, True)
            except Exception as exc:
                retain_failure(exc)
                raise (not_ready(exc) if receipt_saved else pending(exc)) from exc
            return {'operation': str(path), 'status': 'verified', 'reused': True,
                    'receipt': value['receipt']}
        receipt_saved = False
        try:
            check(value, False)
        except Diagnostic:
            raise
        except (OSError, subprocess.SubprocessError) as exc:
            raise Diagnostic('evidence_unavailable', str(exc),
                task('Restore required evidence, read access and writable private storage before publication.', path),
                outcome='error') from exc
        except Exception as exc:
            raise Diagnostic('publication_not_ready', str(exc),
                task('Refresh current evidence and prepare the publication again.', path)) from exc
        value['status'] = 'pending'
        value['intent'] = {'operation_id': value['operation_id'], 'request_hash': value['request_hash']}
        if kind == 'request-review':
            value['dispatch_started_at'] = now()
        # A failure here prevents dispatch. Never write "prepared" after dispatch.
        try:
            write(path, value)
        except OSError as exc:
            raise Diagnostic('artifact_storage', 'Intent persistence failed before dispatch: ' + str(exc),
                             task('Restore writable private storage and inspect the retained operation.', path),
                             outcome='error') from exc
        try:
            phase = 'send'
            response = send(value)
            value['response'] = response
            write(path, value)
            phase = 'observe'
            evidence = observe(value)
            value.update(status='verified', receipt=evidence)
            write(path, value)
            receipt_saved = True
            phase = 'check'
            check(value, True)
        except Exception as exc:
            retain_failure(exc)
            if settle_rejection():
                return terminal()
            raise (not_ready(exc) if receipt_saved else pending(exc)) from exc
        return {'operation': str(path), 'status': 'verified', 'reused': False,
                'receipt': value['receipt']}

    # The per-operation lock protects the same operation's intent. It is not a
    # PR reservation and makes no claim about other work on this PR.
    with path.with_name(path.name + '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return operate(load(path, kind))
