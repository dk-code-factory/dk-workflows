"""An explicitly retired metadata edit preserves uncertainty and cannot send again."""
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest
from shared import publication
from shared.diagnostics import Diagnostic
from shared.private_state import write

ROOT = Path(__file__).resolve().parents[2]


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


fixture = module('edit_recovery_fixture', ROOT / 'tests/pr/fixtures/github_remote.py')


@pytest.fixture
def setup(monkeypatch):
    publisher = module('edit_recovery_publisher', ROOT / 'scripts/publish.py')
    remote = fixture.Remote()
    for key in ('metadata', 'api', 'run'):
        monkeypatch.setattr(publisher, key, getattr(remote, key))
    return publisher, remote


def pending(publisher, remote):
    request = {'kind': 'edit-pr', 'pr': fixture.PR, 'head': fixture.HEAD,
               'fields': {'body': 'The old reviewed description'}}
    operation = publisher.prepare(request)['operation']
    remote.state['lose_response'] = ['edit-pr']
    with pytest.raises(Diagnostic) as error:
        publisher.publish(operation)
    assert 'inspect-edit-pr' in error.value.action['argv']
    # The original send applied, then a later edit/head change hid its result.
    remote.state['metadata'].update(body='Current independently edited description', headRefOid='b' * 40)
    return request, operation


def decision(publisher, operation):
    inspected = publisher.edit_recovery().inspect(operation)
    return {'decision': 'no_resend', 'reason': 'The old text is obsolete; review a current replacement.',
            'authorization': 'user-message-1: fix the stuck publication',
            'observation': inspected['fingerprint']}


def test_retirement_preserves_history_and_allows_fresh_edit(setup):
    publisher, remote = setup
    request, operation = pending(publisher, remote)
    original = publication.load(operation)
    with pytest.raises(ValueError, match='Uncertain publication'):
        publisher.prepare({**request, 'head': 'b' * 40, 'fields': {'title': 'Reviewed current title'}})
    reassessment = decision(publisher, operation)
    publisher.edit_recovery().dispose(operation, reassessment)
    stable = Path(operation).read_bytes()
    assert publisher.edit_recovery().dispose(operation, reassessment)['delivery'] == 'unknown'
    assert Path(operation).read_bytes() == stable
    saved = publication.load(operation)
    assert saved['status'] == 'disposed' and 'receipt' not in saved
    assert all(saved[k] == original[k] for k in ('request', 'request_hash', 'intent', 'failure'))
    with pytest.raises(Diagnostic, match='retired without resending'):
        publisher.publish(operation)
    fresh = publisher.prepare({**request, 'head': 'b' * 40,
                               'fields': {'body': 'Newly reviewed current description'}})
    assert fresh['operation'] != operation
    assert publisher.publish(fresh['operation'])['status'] == 'verified'
    assert remote.state['metadata']['body'] == 'Newly reviewed current description'
    # Later PR changes do not resurrect the explicitly abandoned old request.
    assert publisher.publish(operation, reconcile=True)['delivery'] == 'unknown'
    assert Path(operation).read_bytes() == stable
    assert remote.state['writes'] == {'edit-pr': 2}


def test_identical_payload_needs_fresh_preparation_and_current_head(setup):
    publisher, remote = setup
    request, operation = pending(publisher, remote)
    publisher.edit_recovery().dispose(operation, decision(publisher, operation))
    with pytest.raises(ValueError, match='head changed'):
        publisher.prepare(request)
    remote.state['metadata']['headRefOid'] = fixture.HEAD
    fresh = publisher.prepare(request)
    assert fresh['operation'] != operation
    # Both preparation and dispatch still refuse another uncertain operation.
    another = publisher.prepare({**request, 'fields': {'title': 'Another title'}})
    remote.state['lose_response'] = ['edit-pr']
    with pytest.raises(Diagnostic):
        publisher.publish(another['operation'])
    with pytest.raises(ValueError, match='pending publication'):
        publisher.publish(fresh['operation'])
    assert remote.state['writes'] == {'edit-pr': 2}


def test_fresh_process_reuses_terminal_retirement_without_remote_access(setup):
    publisher, remote = setup
    _, operation = pending(publisher, remote)
    publisher.edit_recovery().dispose(operation, decision(publisher, operation))
    stable = Path(operation).read_bytes()
    child = subprocess.run([sys.executable, '-c', '''
import importlib.util, json, pathlib, sys
root = pathlib.Path(sys.argv[1])
spec = importlib.util.spec_from_file_location('fresh_publisher', root/'scripts/publish.py')
publisher = importlib.util.module_from_spec(spec)
spec.loader.exec_module(publisher)
def forbidden(*args, **kwargs):
    raise AssertionError('Retired writes must not contact GitHub')
publisher.metadata = publisher.api = publisher.run = forbidden
print(json.dumps(publisher.publish(sys.argv[2], reconcile=True)))
''', str(ROOT), operation], capture_output=True, text=True, timeout=30)
    assert child.returncode == 0, child.stderr
    result = json.loads(child.stdout)
    assert result['status'] == 'disposed' and result['historical_status'] == 'pending'
    assert result['delivery'] == 'unknown' and result['edit_obligation'] == 'no_resend'
    assert Path(operation).read_bytes() == stable


def test_concurrent_retirement_reuses_one_disposition(setup):
    publisher, remote = setup
    _, operation = pending(publisher, remote)
    reassessment = decision(publisher, operation)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: publisher.edit_recovery().dispose(operation, reassessment), range(4)))
    assert all(result == results[0] for result in results)
    assert results[0]['delivery'] == 'unknown'
    assert remote.state['writes'] == {'edit-pr': 1}


@pytest.mark.parametrize('field', ['headRefOid', 'title', 'body', 'actor', 'url'])
def test_changed_evidence_blocks_retirement(setup, field):
    publisher, remote = setup
    _, operation = pending(publisher, remote)
    reassessment = decision(publisher, operation)
    original = Path(operation).read_bytes()
    if field == 'actor':
        remote.state['actor_id'] += 1
    else:
        remote.state['metadata'][field] = 'c' * 40 if field == 'headRefOid' else 'changed'
    with pytest.raises(ValueError):
        publisher.edit_recovery().dispose(operation, reassessment)
    assert Path(operation).read_bytes() == original
    assert remote.state['writes'] == {'edit-pr': 1}


def test_read_failure_and_missing_authorization_cannot_retire(setup, monkeypatch):
    publisher, remote = setup
    _, operation = pending(publisher, remote)
    reassessment = decision(publisher, operation)
    original = Path(operation).read_bytes()
    with pytest.raises(ValueError, match='authorization'):
        publisher.edit_recovery().dispose(operation, {**reassessment, 'authorization': ''})
    def unavailable(*args):
        raise OSError('Read access unavailable')
    monkeypatch.setattr(publisher, 'metadata', unavailable)
    with pytest.raises(OSError):
        publisher.edit_recovery().dispose(operation, reassessment)
    assert Path(operation).read_bytes() == original
    assert remote.state['writes'] == {'edit-pr': 1}


def test_inspection_is_stable_and_verified_edits_cannot_be_retired(setup):
    publisher, remote = setup
    _, operation = pending(publisher, remote)
    reassessment = decision(publisher, operation)
    stable = Path(operation).read_bytes()
    assert publisher.edit_recovery().inspect(operation)['fingerprint'] == reassessment['observation']
    assert Path(operation).read_bytes() == stable
    publisher.edit_recovery().dispose(operation, reassessment)
    fresh = publisher.prepare({'kind': 'edit-pr', 'pr': fixture.PR, 'head': 'b' * 40,
                               'fields': {'body': 'New description'}})['operation']
    assert publisher.publish(fresh)['status'] == 'verified'
    stable = Path(fresh).read_bytes()
    with pytest.raises(ValueError, match='uncertain pending edit'):
        publisher.edit_recovery().dispose(fresh, reassessment)
    assert Path(fresh).read_bytes() == stable


@pytest.mark.parametrize('change', ['intent', 'receipt', 'kind', 'request_hash', 'authorization', 'observation'])
def test_malformed_retirement_fails_closed(setup, change):
    publisher, remote = setup
    _, operation = pending(publisher, remote)
    publisher.edit_recovery().dispose(operation, decision(publisher, operation))
    value = deepcopy(publication.load(operation))
    if change == 'intent':
        value.pop('intent')
    elif change == 'receipt':
        value['receipt'] = {'invented': True}
    elif change == 'kind':
        value['request']['kind'] = 'reply-comment'
        value['request_hash'] = publication.digest(value['request'])
        value['intent']['request_hash'] = value['request_hash']
        value['edit_pr_disposition']['request_hash'] = value['request_hash']
    else:
        value['edit_pr_disposition'][change] = ''
    write(operation, value)
    with pytest.raises(ValueError):
        publisher.publish(operation, reconcile=True)
    assert remote.state['writes'] == {'edit-pr': 1}
