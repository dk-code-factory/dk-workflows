"""Explicit retirement of an obsolete, uncertain PR metadata edit without resending."""
import fcntl
import re
from pathlib import Path

from shared import publication
from shared.private_state import write


class Recovery:
    def __init__(self, *, metadata, api):
        self.metadata = metadata
        self.api = api

    def snapshot(self, value):
        request = value['request']['approved']
        live = self.metadata(request['pr'])
        if (not isinstance(live, dict) or set(live) != {'url', 'headRefOid', 'title', 'body'}
                or not all(isinstance(v, str) for v in live.values())
                or live['url'].lower() != value['request']['target'].lower()
                or live['url'].lower() != request['pr'].lower()
                or not re.fullmatch('[0-9a-f]{40}', live['headRefOid'])):
            raise ValueError('Edit recovery requires complete current PR metadata')
        actor = self.api(request['pr'], 'user')
        if (not isinstance(actor, dict) or type(actor.get('id')) is not int or actor['id'] <= 0
                or not isinstance(actor.get('login'), str) or not actor['login'].strip()):
            raise ValueError('Edit recovery requires the authenticated actor identity')
        return {'pr': live, 'actor': {'id': actor['id'], 'login': actor['login']},
                'request_hash': value['request_hash']}

    def inspect(self, path):
        path = Path(path).resolve()
        with path.with_name(path.name + '.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            value = publication.load(path, 'edit-pr')
            if value['status'] == 'disposed':
                return publication.disposed(path, value)
            if value['status'] != 'pending':
                raise ValueError('Edit recovery requires an uncertain pending edit')
            snapshot = self.snapshot(value)
            fingerprint = publication.digest(snapshot)
            if value.get('edit_pr_observation') != fingerprint:
                value['edit_pr_observation'] = fingerprint
                write(path, value)
            return {'operation': str(path), 'historical_status': 'pending', 'delivery': 'unknown',
                    'historical_failure': value.get('failure'), 'fingerprint': fingerprint,
                    'current_observation': snapshot}

    def dispose(self, path, decision):
        if (not isinstance(decision, dict)
                or set(decision) != {'decision', 'reason', 'observation', 'authorization'}
                or decision['decision'] != 'no_resend'
                or any(not isinstance(decision[k], str) or not decision[k].strip()
                       for k in ('reason', 'authorization'))
                or not isinstance(decision['observation'], str)
                or not re.fullmatch('[0-9a-f]{64}', decision['observation'])):
            raise ValueError('Use no_resend with a reason, inspected observation and explicit authorization source')
        path = Path(path).resolve()
        # Use the same lock order as publication. Never retire an in-flight send.
        with (path.parent.parent / '.dispatch.lock').open('a') as dispatch, path.with_name(path.name + '.lock').open('a') as lock:
            fcntl.flock(dispatch, fcntl.LOCK_EX)
            fcntl.flock(lock, fcntl.LOCK_EX)
            value = publication.load(path, 'edit-pr')
            record = {**decision, 'request_hash': value['request_hash']}
            if value['status'] == 'disposed':
                if value['edit_pr_disposition'] != record:
                    raise ValueError('Retired edit retains its original disposition')
                return publication.disposed(path, value)
            if value['status'] != 'pending':
                raise ValueError('Edit recovery requires an uncertain pending edit')
            fingerprint = publication.digest(self.snapshot(value))
            if (decision['observation'] != fingerprint
                    or value.get('edit_pr_observation') != fingerprint):
                raise ValueError('Edit recovery evidence changed; inspect and reassess before retirement')
            value.update(status='disposed', edit_pr_disposition=record)
            write(path, value)
            return publication.disposed(path, value)
