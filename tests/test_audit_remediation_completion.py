from __future__ import annotations

from types import SimpleNamespace

from repo_mgmt.audit_remediation import AuditRemediation, digest


class Storage:
    def __init__(self):
        self.objects = {}

    def put_object_if_absent(self, bucket, key, body, content_type='application/json'):
        if (bucket, key) in self.objects:
            return False
        self.objects[bucket, key] = body
        return True

    def put_object(self, bucket, key, body, content_type='application/json'):
        self.objects[bucket, key] = body

    def get_object_limited(self, bucket, key, limit):
        return self.objects[bucket, key]

    def list_objects(self, bucket, prefix, max_keys=100):
        return sorted(k for b, k in self.objects if b == bucket and k.startswith(prefix))[:max_keys]

    def object_exists(self, bucket, key):
        return (bucket, key) in self.objects

    def delete_object(self, bucket, key):
        self.objects.pop((bucket, key), None)


class Github:
    def __init__(self):
        self.events = []
        self.pr = None
        self.files = []
        self.production = False
        self.head_checks = True

    def __call__(self, method, path, body=None):
        if method == 'POST':
            self.events.append((path, body))
            return None
        if '/commits/' in path:
            return {'sha': 'a' * 40}
        if '/files?' in path:
            return self.files
        if '/pulls?' in path:
            return [] if self.pr is None else [{'number': 7}]
        if '/pulls/7' in path:
            return self.pr
        if '/actions/workflows/' in path:
            sha = path.split('head_sha=')[1].split('&')[0]
            names = ['AIMS CI', 'Production readiness', 'CodeQL', 'Security and repository quality', 'Item 6 hardening']
            if sha == 'c' * 40:
                names = ['Koyeb production deployment watch', 'Website deployed integration'] if self.production else []
            return {'workflow_runs': [{'id': i + 1, 'name': name, 'head_sha': sha,
                'event': 'pull_request' if sha == 'b' * 40 else 'workflow_run',
                'status': 'completed', 'conclusion': 'success' if self.head_checks else 'failure'} for i, name in enumerate(names)]}
        raise AssertionError(path)


def setup():
    cfg = SimpleNamespace(rms_report_prefix='qa-suite/reports', r2_bucket_audits='audits',
        rms_report_max_bytes=4194304, repo_url_for=lambda _: 'https://github.com/Jonathan-Harris1975/AIMS',
        repo_branch_for=lambda _: 'main', rams_website_egress_mode='legacy')
    storage, github = Storage(), Github()
    return AuditRemediation(cfg, storage, github, lambda _repo, _pipeline, sha, _paths: sha if github.production else None), storage, github


def task(index=1):
    return {'taskId': f'c-{index}', 'classification': 'manual_review', 'status': 'routing_required',
        'proposedClassification': 'code_fix', 'affectedPaths': [f'services/{index}.js'],
        'sourceFindingIds': [f'S-{index}'], 'requiredOutcome': 'Correct observed defect',
        'acceptanceCriterion': 'Original defect does not recur', 'verificationMethod': 'Regression test and required CI'}


def audit():
    return {'sourceAuditKey': 'audits/content-master/2026-11/session/content-audit.json', 'schemaVersion': 'content-audit-report/v2'}


def test_dispatch_is_durable_and_duplicate_registration_does_not_redispatch():
    service, storage, github = setup()
    state = service.register('content', 'run-1', audit(), [task()])
    assert state['status'] == 'pending'
    assert len(github.events) == 1
    plan = service.read(state['batches'][0]['planKey'])
    assert plan['auditDigest'] == digest({'schemaVersion': 'content-audit-report/v2'})
    service.register('content', 'run-1', audit(), [task()])
    assert len(github.events) == 1
    assert any('/active/' in key for _, key in storage.objects)


def replacement_setup(*, manual=False, pipeline='content'):
    service, storage, github = setup()
    if pipeline == 'website':
        service.cfg.repo_url_for = lambda _: 'https://github.com/Jonathan-Harris1975/jonathan-harris-website'
    service.write(audit()['sourceAuditKey'], {k: v for k, v in audit().items() if k != 'sourceAuditKey'})
    tasks = ([{**website_generated_header_task(), 'affectedPaths': ['assets/js/site-ui.min.js'],
               'description': 'Hamburger navigation failed during rendered mobile execution on the homepage.'}]
             if pipeline == 'website' else [task()])
    if manual:
        tasks.append({**task(2), 'status': 'manual_review'})
    state = service.register(pipeline, 'replacement-run', audit(), tasks)
    batch = state['batches'][0]
    if pipeline == 'website':
        # Represent an immutable legacy generated-page plan, created before the
        # source-ownership guard. Production reconciliation must never replan it.
        batch['tasks'][0]['affectedPaths'] = ['index.html']
        plan = service.read(batch['planKey'])
        plan['tasks'] = batch['tasks']
        service.write(batch['planKey'], plan)
        service.write(f'qa-suite/reports/remediation/{pipeline}/replacement-run/state.json', state)
    original = {'number': 7, 'state': 'closed', 'merged': False,
                'head': {'ref': batch['branch'], 'sha': 'b' * 40,
                         'repo': {'full_name': state['repository']}}, 'base': {'ref': 'main'}}
    github.pr = original
    state = service.reconcile(pipeline, 'replacement-run')
    reservation_key = batch['planKey'].removesuffix('.json') + '/provider-reservation.json'
    service.write(reservation_key, {'planKey': batch['planKey'], 'repository': state['repository'],
                                    'workflowRun': '10001'}, create=True)
    replacement = {'number': 8, 'merged': True, 'state': 'closed', 'merge_commit_sha': 'c' * 40, 'changed_files': 2,
                   'head': {'sha': 'd' * 40, 'ref': 'fix/canonical-source',
                            'repo': {'full_name': state['repository']}},
                   'base': {'ref': 'main', 'sha': 'a' * 40, 'repo': {'full_name': state['repository']}}}
    github.files = [{'filename': p, 'status': 'modified', 'patch': '@@\n-before\n+after', 'additions': 1, 'deletions': 1}
                    for p in [('assets/js/site-ui.min.js' if pipeline == 'website' else 'services/1.js'),
                              batch['regressionTestPath']]]
    github.production = True
    base_github = github.__call__
    def lookup(method, path, body=None):
        if path.endswith('/pulls/8'):
            return replacement
        return base_github(method, path, body)
    service.github = lookup
    binding = service._replacement_binding(state, state['batches'][0])
    request = {key: binding[key] for key in ('repository', 'batchId', 'planDigest',
                                             'providerReservationDigest', 'sourceFindingIds')}
    request.update({'replacementPr': 8, 'replacementHeadSha': 'd' * 40})
    return service, storage, github, request, replacement


def test_replacement_resolves_one_batch_preserving_original_failure_and_no_new_dispatch():
    service, storage, github, request, _ = replacement_setup()
    original_state = service.read('qa-suite/reports/remediation/content/replacement-run/state.json')
    result = service.replace('content', 'replacement-run', request)
    batch = result['batches'][0]
    assert result['status'] == 'completed'
    assert batch['status'] == 'verified'
    assert batch['resolutionBasis'] == 'verified_replacement'
    assert batch['pullRequest'] == original_state['batches'][0]['pullRequest']
    receipt = batch['replacementReceipt']
    assert receipt['originalPullRequest']['merged'] is False
    assert receipt['originalBatch']['blocker'] == 'implementation PR closed without merge'
    assert receipt['replacementPullRequest']['headSha'] == 'd' * 40
    assert receipt['replacementPullRequest']['mergeSha'] == 'c' * 40
    assert receipt['deployedSha'] == 'c' * 40
    assert receipt['sourceFindingIds'] == ['S-1']
    assert result['findingDispositions'][0]['sourceFindingIds'] == ['S-1']
    assert result['findingDispositions'][0]['evidenceKey'] == batch['replacementReceiptKey']
    assert result['findingDispositions'][0]['resolutionBasis'] == 'verified_replacement'
    assert len(github.events) == 1
    assert service.sweep() == 0
    assert len(github.events) == 1
    assert service.read('qa-suite/reports/remediation/content/replacement-run/completion.json')['batches'][0]['replacementReceipt'] == receipt


def test_replacement_replay_restart_and_concurrent_calls_have_one_receipt():
    from concurrent.futures import ThreadPoolExecutor
    service, storage, github, request, _ = replacement_setup()
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: service.replace('content', 'replacement-run', request), range(2)))
    assert results[0]['batches'][0]['replacementReceipt'] == results[1]['batches'][0]['replacementReceipt']
    restarted = AuditRemediation(service.cfg, storage, service.github, service.live_revision)
    replayed = restarted.replace('content', 'replacement-run', request)
    assert replayed['status'] == 'completed'
    assert len([key for _, key in storage.objects if key.endswith('/replacement.json')]) == 1
    assert len(github.events) == 1


def test_replacement_receipt_recovers_crash_before_projection_without_dispatch():
    import pytest
    service, storage, github, request, _ = replacement_setup()
    original_write = storage.put_object
    def interrupted(bucket, key, body, content_type='application/json'):
        if key.endswith('/state.json'):
            raise RuntimeError('interrupted projection')
        return original_write(bucket, key, body, content_type)
    storage.put_object = interrupted
    with pytest.raises(RuntimeError, match='interrupted projection'):
        service.replace('content', 'replacement-run', request)
    storage.put_object = original_write
    restarted = AuditRemediation(service.cfg, storage, service.github, service.live_revision)
    assert restarted.sweep() == 0
    assert restarted.status('content', 'replacement-run')['status'] == 'completed'
    assert len(github.events) == 1


def test_replacement_does_not_resolve_unmapped_mandatory_findings():
    service, _, _, request, _ = replacement_setup(manual=True)
    result = service.replace('content', 'replacement-run', request)
    assert result['status'] == 'attention_required'
    assert len(result['manualReview']) == 1
    assert result['manualReview'][0]['sourceFindingIds'] == ['S-2']
    assert result['findingDispositions'][1]['status'] == 'manual_review_required'
    assert result['findingDispositions'][1]['sourceFindingIds'] == ['S-2']
    assert result['findingDispositions'][1]['rowDigest'] == digest(result['manualReview'][0])
    assert not service.r2.object_exists('audits', 'qa-suite/reports/remediation/content/replacement-run/completion.json')


def test_replacement_rejects_wrong_identity_findings_and_stale_original_digests():
    import pytest
    for field, value in [('repository', 'someone/else'), ('batchId', 'e' * 64),
                         ('planDigest', 'e' * 64), ('providerReservationDigest', 'e' * 64),
                         ('sourceFindingIds', ['unrelated']), ('replacementHeadSha', 'f' * 40),
                         ('replacementPr', 7)]:
        service, storage, github, request, _ = replacement_setup()
        with pytest.raises(ValueError):
            service.replace('content', 'replacement-run', {**request, field: value})
        assert not any(key.endswith('/replacement.json') for _, key in storage.objects)
        assert len(github.events) == 1


def test_replacement_rejects_changed_retained_source_and_reservation():
    import pytest
    for changed in ('source', 'reservation'):
        service, storage, _, request, _ = replacement_setup()
        state = service.read('qa-suite/reports/remediation/content/replacement-run/state.json')
        key = (state['auditJsonKey'] if changed == 'source' else
               state['batches'][0]['planKey'].removesuffix('.json') + '/provider-reservation.json')
        service.write(key, {'unexpected': 'changed original evidence'})
        with pytest.raises(ValueError):
            service.replace('content', 'replacement-run', request)
        assert not any(key.endswith('/replacement.json') for _, key in storage.objects)


def test_replacement_rejects_unmerged_fork_unrelated_and_missing_regression_evidence():
    import pytest
    for scenario in ('unmerged', 'fork', 'unrelated', 'no_regression', 'truncated_patch', 'partial_patch', 'partial_listing'):
        service, storage, github, request, replacement = replacement_setup()
        if scenario == 'unmerged':
            replacement['merged'] = False
        elif scenario == 'fork':
            replacement['head']['repo']['full_name'] = 'another/repo'
        elif scenario == 'unrelated':
            github.files[0]['filename'] = 'services/unrelated.js'
        elif scenario == 'no_regression':
            github.files.pop()
            replacement['changed_files'] = len(github.files)
        elif scenario == 'partial_patch':
            github.files[0]['patch'] = '@@\n-before'
        elif scenario == 'partial_listing':
            replacement['changed_files'] = len(github.files) + 1
        else:
            github.files[0].pop('patch')
        with pytest.raises(ValueError):
            service.replace('content', 'replacement-run', request)
        assert not any(key.endswith('/replacement.json') for _, key in storage.objects)


def test_replacement_rejects_failed_checks_and_unverified_production():
    import pytest
    for scenario in ('checks', 'deployment_check', 'runtime'):
        service, storage, github, request, _ = replacement_setup()
        if scenario == 'checks':
            github.head_checks = False
        elif scenario == 'deployment_check':
            github.production = False
        else:
            service.live_revision = lambda *_: None
        with pytest.raises(ValueError):
            service.replace('content', 'replacement-run', request)
        assert not any(key.endswith('/replacement.json') for _, key in storage.objects)


def test_replacement_rejects_conflicts_and_cycles_after_verified_mapping():
    import pytest
    service, _, _, request, _ = replacement_setup()
    service.replace('content', 'replacement-run', request)
    with pytest.raises(ValueError, match='conflicting replacement'):
        service.replace('content', 'replacement-run', {**request, 'replacementPr': 9})
    with pytest.raises(ValueError, match='conflicting replacement'):
        service.replace('content', 'replacement-run', {**request, 'replacementPr': 7})


def test_replacement_protected_test_infrastructure_requires_actual_owner_receipt():
    import pytest
    service, _, github, request, replacement = replacement_setup()
    github.files.append({'filename': '.github/workflows/ci.yml', 'status': 'modified', 'patch': '@@\n-old\n+new'})
    github.files[-1].update(additions=1, deletions=1)
    replacement['changed_files'] = len(github.files)
    replacement['merged_at'] = '2026-12-10T12:00:00Z'
    old = service.github
    def no_owner(method, path, body=None):
        if '/reviews?' in path or '/comments?' in path:
            return []
        return old(method, path, body)
    service.github = no_owner
    with pytest.raises(ValueError, match='owner approval'):
        service.replace('content', 'replacement-run', request)
    def owner(method, path, body=None):
        if '/reviews?' in path:
            return [{'user': {'login': 'Jonathan-Harris1975'}, 'state': 'APPROVED',
                     'commit_id': 'd' * 40, 'submitted_at': '2026-12-10T11:00:00Z'}]
        return no_owner(method, path, body)
    service.github = owner
    seen_paths = []
    def deployed(repository, pipeline, sha, paths):
        seen_paths.append(paths)
        return sha
    service.live_revision = deployed
    result = service.replace('content', 'replacement-run', request)
    assert result['status'] == 'completed'
    receipt = result['batches'][0]['replacementReceipt']
    assert '.github/workflows/ci.yml' in receipt['changedPaths']
    assert '.github/workflows/ci.yml' not in seen_paths[0]
    assert seen_paths[0] == {'services/1.js', result['batches'][0]['regressionTestPath']}
    assert receipt['verificationPaths'] == sorted(seen_paths[0])


def test_website_legacy_generated_scope_requires_owner_and_retains_immutable_plan():
    import pytest
    service, storage, github, request, replacement = replacement_setup(pipeline='website')
    replacement['merged_at'] = '2026-12-10T12:00:00Z'
    state = service.status('website', 'replacement-run')
    plan_key = state['batches'][0]['planKey']
    original_plan = storage.objects['audits', plan_key]
    github.files.extend([{'filename': path, 'status': 'added', 'patch': '@@\n+regression support', 'additions': 1, 'deletions': 0} for path in (
        'tests/rams-browser/mobile-menu.cjs', 'tests/rams-browser/package.json',
        'tests/rams-browser/package-lock.json', '.github/workflows/production-readiness.yml')])
    replacement['changed_files'] = len(github.files)
    old = service.github
    comments = []
    def lookup(method, path, body=None):
        if '/reviews?' in path:
            return []
        if '/comments?' in path:
            return comments
        return old(method, path, body)
    service.github = lookup
    with pytest.raises(ValueError, match='owner approval'):
        service.replace('website', 'replacement-run', request)
    comments.append({'user': {'login': 'Jonathan-Harris1975'}, 'body': '/risk-approve ' + 'd' * 40,
                     'created_at': '2026-12-10T11:59:00Z', 'updated_at': '2026-12-10T11:59:00Z'})
    result = service.replace('website', 'replacement-run', request)
    batch = result['batches'][0]
    assert batch['tasks'][0]['affectedPaths'] == ['index.html']
    assert batch['replacementReceipt']['scopeBasis'] == 'governed_canonical_source'
    assert batch['replacementReceipt']['sourceFindingIds'] == ['MUX-001']
    assert batch['pullRequest']['number'] == 7
    assert batch['replacementReceipt']['replacementPullRequest']['number'] == 8
    assert storage.objects['audits', plan_key] == original_plan
    assert len(github.events) == 1


def test_historical_owner_approval_checks_revision_expiry_and_later_rejection():
    service, _, _, _, replacement = replacement_setup()
    replacement['merged_at'] = '2026-12-10T12:00:00Z'
    approval = {'user': {'login': 'Jonathan-Harris1975'}, 'state': 'APPROVED',
                'commit_id': 'd' * 40, 'submitted_at': '2026-12-10T11:00:00Z'}
    reviews = [approval]
    service.github = lambda method, path, body=None: reviews if '/reviews?' in path else []
    assert service._owner_approved_at_merge('Jonathan-Harris1975/AIMS', replacement)
    approval['commit_id'] = 'e' * 40
    assert not service._owner_approved_at_merge('Jonathan-Harris1975/AIMS', replacement)
    approval['commit_id'] = 'd' * 40
    approval['submitted_at'] = '2026-12-01T11:00:00Z'
    assert not service._owner_approved_at_merge('Jonathan-Harris1975/AIMS', replacement)
    approval['submitted_at'] = '2026-12-10T11:00:00Z'
    reviews.append({**approval, 'state': 'CHANGES_REQUESTED', 'submitted_at': '2026-12-10T11:30:00Z'})
    assert not service._owner_approved_at_merge('Jonathan-Harris1975/AIMS', replacement)


def test_report_acceptance_or_a_merged_pr_never_counts_as_completed():
    service, _, github = setup()
    state = service.register('content', 'run-1', audit(), [task()])
    batch = state['batches'][0]
    github.pr = {'number': 7, 'head': {'ref': batch['branch'], 'sha': 'b' * 40,
        'repo': {'full_name': state['repository']}}, 'base': {'ref': 'main'},
        'merged': True, 'merge_commit_sha': 'c' * 40, 'html_url': 'https://github.com/Jonathan-Harris1975/AIMS/pull/7'}
    github.files = [{'filename': 'services/1.js'}, {'filename': batch['regressionTestPath']}]
    pending = service.reconcile('content', 'run-1')
    assert pending['status'] != 'completed'
    assert pending['batches'][0]['status'] == 'awaiting_production_verification'
    github.production = True
    completed = service.reconcile('content', 'run-1')
    assert completed['status'] == 'completed'
    assert completed['batches'][0]['mergeSha'] == 'c' * 40
    receipt = service.read('qa-suite/reports/remediation/content/run-1/completion.json')
    assert receipt['batches'][0]['verification']['regressionTestPath'] == batch['regressionTestPath']


def test_missing_regression_test_cannot_complete():
    service, _, github = setup()
    state = service.register('content', 'run-1', audit(), [task()])
    github.pr = {'number':7,'head':{'ref':state['batches'][0]['branch'],'sha':'b'*40,
        'repo':{'full_name':state['repository']}},'base':{'ref':'main'},'merged':True,'merge_commit_sha':'c'*40}
    github.files = [{'filename':'services/1.js'}]
    github.production = True
    assert service.reconcile('content','run-1')['status'] == 'attention_required'


def test_manual_findings_remain_unresolved_and_protected_paths_are_not_dispatched():
    service, _, github = setup()
    unsafe = {**task(), 'affectedPaths':['.github/workflows/ci.yml']}
    result = service.register('content','run-1',audit(),[unsafe])
    assert result['status'] == 'attention_required'
    assert len(result['manualReview']) == 1
    assert not github.events


def test_every_eligible_finding_is_retained_in_sequential_batches():
    service, _, github = setup()
    result = service.register('content','run-1',audit(),[task(i) for i in range(12)])
    assert [len(b['tasks']) for b in result['batches']] == [5,5,2]
    assert len(github.events) == 1
    assert sum(len(b['tasks']) for b in result['batches']) == 12


def test_latest_current_production_revision_must_match_completed_repair():
    service, _, _ = setup()
    service.github=lambda method,path,body=None: ([
        {'id':2,'sha':'d'*40,'environment':'production-zeroth-kara/aims','creator':{'login':'koyeb[bot]'}},
        {'id':1,'sha':'c'*40,'environment':'production-zeroth-kara/aims','creator':{'login':'koyeb[bot]'}}
    ] if '/deployments?' in path else ({} if '/compare/' in path else [{'state':'success'}]))
    assert not service._live_revision('Jonathan-Harris1975/AIMS','content','c'*40, {'services/1.js'})
    assert service._live_revision('Jonathan-Harris1975/AIMS','content','d'*40, {'services/1.js'}) == 'd'*40


def test_missing_acceptance_is_reported_without_external_dispatch():
    service, _, github=setup()
    incomplete=task()
    incomplete.pop('acceptanceCriterion')
    state=service.register('content','missing-acceptance',audit(),[incomplete])
    assert state['status']=='attention_required'
    assert not github.events


def test_stale_before_handoff_replans_without_replaying_uncertain_provider():
    service, storage, github=setup()
    state=service.register('content','stale-run',audit(),[task()])
    old=state['batches'][0]['planKey']
    service.write(old.removesuffix('.json')+'/dispatch.json',{'status':'stale'})
    state=service.reconcile('content','stale-run')
    assert state['batches'][0]['status']=='pending'
    assert state['batches'][0]['previousPlans'][0]['planKey']==old
    state=service.reconcile('content','stale-run')
    assert len(github.events)==2
    new=state['batches'][0]['planKey']
    service.write(new.removesuffix('.json')+'/dispatch.json',{'status':'stale'})
    service.write(new.removesuffix('.json')+'/provider-reservation.json',{'outcome':'unknown'})
    assert service.reconcile('content','stale-run')['status']=='attention_required'
    assert len(github.events)==2


def test_repeated_registration_recovers_missing_active_index():
    service, storage, github=setup()
    service.register('content','orphaned-run',audit(),[task()])
    index='qa-suite/reports/remediation/active/content-orphaned-run.json'
    storage.delete_object('audits',index)
    service.register('content','orphaned-run',audit(),[task()])
    assert storage.object_exists('audits',index)
    assert len(github.events)==1
    assert service.sweep()==1


def test_index_recovers_a_crash_before_registration_state_write():
    import pytest
    service, storage, github=setup()
    original=storage.put_object_if_absent
    def crash(bucket,key,body,content_type='application/json'):
        if key.endswith('/state.json'):
            raise RuntimeError('simulated interruption')
        return original(bucket,key,body,content_type)
    storage.put_object_if_absent=crash
    with pytest.raises(RuntimeError):
        service.register('content','crash-run',audit(),[task()])
    storage.put_object_if_absent=original
    assert service.sweep()==1
    assert len(github.events)==1


def test_oversized_registration_never_creates_an_active_index():
    import pytest
    service, storage, _=setup()
    service.cfg.rms_report_max_bytes=64
    with pytest.raises(ValueError):
        service.register('content','oversized-run',audit(),[task()])
    assert not storage.objects


def test_infrastructure_and_dependency_paths_cannot_be_audit_scope():
    from repo_mgmt.audit_remediation import protected
    for path in ['Dockerfile','deploy/config.yml','requirements.txt','k8s/deploy.yaml','main.tf','setup.py','Pipfile','helm/chart.yaml']:
        assert protected(path)
    assert not protected('services/newsletter/prompt.js')


def legacy_deferred_state(service):
    finding = {'findingId': 'C-001', 'title': 'Test next month packaging', 'classification': 'future_guidance',
               'sourceFindingIds': ['S-1'], 'exactRemediation': 'Compare monthly evidence', 'affectedPaths': []}
    source = {'schemaVersion': 'content-audit-report/v2', 'sourceRefresh': {'freshnessLocked': True},
              'council': {'synthesisState': 'Complete', 'masterIssueLedger': [finding]}}
    source_key = audit()['sourceAuditKey']
    service.write(source_key, source)
    state = service.register('content', 'legacy', {**source, 'sourceAuditKey': source_key}, [{
        'title': finding['title'], 'classification': 'manual_review', 'sourceFindingIds': ['S-1'],
        'requiredOutcome': finding['exactRemediation'], 'affectedPaths': []}])
    return state, source


def test_saved_deferred_guidance_is_recovered_from_exact_original_evidence_without_dispatch():
    service, _, github = setup()
    legacy_deferred_state(service)
    state = service.status('content', 'legacy')
    assert state['status'] == 'completed'
    assert len(state['futureGuidance']) == 1
    assert not state['manualReview']
    assert state['classificationCorrection']['count'] == 1
    assert not github.events
    receipt = service.read('qa-suite/reports/remediation/content/legacy/completion.json')
    assert receipt['futureGuidance'] == state['futureGuidance']
    assert service.status('content', 'legacy') == state


def test_modified_source_cannot_clear_existing_manual_blocker():
    service, _, _ = setup()
    _, source = legacy_deferred_state(service)
    service.write(audit()['sourceAuditKey'], {**source, 'changed': True})
    assert service.status('content', 'legacy')['status'] == 'attention_required'


def test_unmatched_manual_blockers_survive_deferred_guidance_recovery():
    service, _, _ = setup()
    state, _ = legacy_deferred_state(service)
    state['manualReview'].append({'title': 'Unknown defect', 'classification': 'manual_review'})
    service.write('qa-suite/reports/remediation/content/legacy/state.json', state)
    result = service.status('content', 'legacy')
    assert result['status'] == 'attention_required'
    assert result['manualReview'][0]['title'] == 'Unknown defect'
    assert len(result['futureGuidance']) == 1


def test_legacy_correction_publication_recovers_after_interrupted_completion_write():
    service, storage, github = setup()
    legacy_deferred_state(service)
    write = storage.put_object_if_absent
    fail_once = True

    def interrupted(bucket, key, body, content_type='application/json'):
        nonlocal fail_once
        if key.endswith('/completion.json') and fail_once:
            fail_once = False
            raise RuntimeError('transient completion publication failure')
        return write(bucket, key, body, content_type)

    storage.put_object_if_absent = interrupted
    import pytest
    with pytest.raises(RuntimeError, match='transient completion'):
        service.status('content', 'legacy')
    result = service.status('content', 'legacy')
    assert result['status'] == 'completed'
    assert service.read('qa-suite/reports/remediation/content/legacy/completion.json')['futureGuidance']
    assert not github.events


def test_checks_recover_exact_workflow_evidence_after_unrelated_fanout():
    service, _, _ = setup()
    sha = 'c' * 40
    calls = []
    def get(method, path, body=None):
        calls.append(path)
        assert '/actions/workflows/koyeb-deployment-watch.yml/runs?' in path
        assert f'head_sha={sha}' in path
        run = {'id': 1, 'name': 'Koyeb production deployment watch', 'event': 'workflow_run',
               'head_sha': sha, 'status': 'completed', 'conclusion': 'success'}
        return {'total_count': 2, 'workflow_runs': [run, {**run, 'id': 2, 'conclusion': 'skipped'}]}
    service.github = get
    assert service._checks('Jonathan-Harris1975/AIMS', sha, {'Koyeb production deployment watch'})
    assert len(calls) == 1


def test_checks_require_explicit_integer_count_when_exact_workflow_page_is_full():
    service, _, _ = setup()
    sha = 'c' * 40
    run = {'name': 'Website deployed integration', 'event': 'workflow_run', 'head_sha': sha,
           'status': 'completed', 'conclusion': 'success'}
    runs = [{**run, 'id': i + 1} for i in range(100)]
    for response, expected in (
        ({'total_count': 100, 'workflow_runs': runs}, True),
        ({'workflow_runs': runs}, False),
        ({'total_count': 101, 'workflow_runs': runs}, False),
        ({'total_count': 100.0, 'workflow_runs': runs}, False),
        ({'total_count': '100', 'workflow_runs': runs}, False),
        ({'total_count': None, 'workflow_runs': runs}, False),
        ({'total_count': 101, 'workflow_runs': [*runs, {**run, 'id': 101}]}, False),
        ({'workflow_runs': runs[:-1]}, True),
    ):
        service.github = lambda *_: response
        assert service._checks('Jonathan-Harris1975/jonathan-harris-website', sha, {'Website deployed integration'}) is expected


def test_checks_reject_wrong_sha_truncated_evidence_and_newer_failure():
    service, _, _ = setup()
    sha = 'c' * 40
    run = {'id': 1, 'name': 'Website deployed integration', 'event': 'workflow_run',
           'head_sha': sha, 'status': 'completed', 'conclusion': 'success'}
    for response in (
        {'total_count': 101, 'workflow_runs': [run]},
        {'workflow_runs': [{**run, 'head_sha': 'd' * 40}]},
        {'workflow_runs': [run, {**run, 'id': 2, 'conclusion': 'failure'}]},
        {'workflow_runs': [run, {**run, 'id': 2, 'status': 'in_progress', 'conclusion': None}]},
        {'workflow_runs': [{**run, 'event': 'pull_request'}]},
    ):
        service.github = lambda *_: response
        assert not service._checks('Jonathan-Harris1975/jonathan-harris-website', sha, {'Website deployed integration'})


def test_deployed_descendant_requires_complete_comparison_unchanged_scope_and_own_green_gate(monkeypatch):
    service, _, _ = setup()
    sha, later = 'c' * 40, 'd' * 40
    paths = {'services/1.js', 'test/rams-audit-example.test.js'}
    comparison = {'status': 'ahead', 'merge_base_commit': {'sha': sha}, 'ahead_by': 3,
                  'files': [{'filename': 'docs/notes.md'}]}
    class WebsiteClient:
        def __init__(self, **options): pass
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def get(self, url):
            assert url == 'https://jonathan-harris.online/release.json'
            return SimpleNamespace(content=b'{}', raise_for_status=lambda: None, json=lambda: {'commit_sha': later})
    monkeypatch.setattr('repo_mgmt.audit_remediation.httpx.Client', WebsiteClient)
    def get(method, path, body=None):
        if '/deployments?' in path:
            return [{'id': 2, 'sha': later, 'environment': 'production-zeroth-kara/aims',
                     'creator': {'login': 'koyeb[bot]'}}]
        if '/statuses?' in path:
            return [{'state': 'success'}]
        assert path.endswith(f'/compare/{sha}...{later}')
        return comparison
    service.github = get
    base = dict(comparison)
    for pipeline in ('content', 'website'):
        comparison.update(base)
        deployment = 'Koyeb production deployment watch' if pipeline == 'content' else 'Website deployed integration'
        service._checks = lambda repo, revision, names: revision == later and names == {deployment}
        assert service._live_revision('Jonathan-Harris1975/AIMS', pipeline, sha, paths) == later
        for invalid in (
            {'status': 'diverged'},
            {'merge_base_commit': {'sha': 'b' * 40}},
            {'files': [{'filename': 'services/1.js'}]},
            {'files': [{'filename': 'docs/revert.md', 'previous_filename': 'test/rams-audit-example.test.js'}]},
            {'files': [{'filename': 'docs/notes.md'}] * 300},
            {'files': None},
        ):
            comparison.update(base)
            comparison.update(invalid)
            assert not service._live_revision('Jonathan-Harris1975/AIMS', pipeline, sha, paths)
        comparison.update(base)
        service._checks = lambda *_: False
        assert not service._live_revision('Jonathan-Harris1975/AIMS', pipeline, sha, paths)


def test_operation_evidence_recovers_exact_immutable_claim_without_replay_or_storage_changes():
    service, storage, github = setup()
    for pipeline in ('website', 'content'):
        run_id = f'run-evidence-{pipeline}'
        audit_key = f'audits/{pipeline}/2026-12/session/{pipeline}-audit.json'
        service.register(pipeline, run_id, {'sourceAuditKey': audit_key}, [task()])
        original = dict(storage.objects)
        event_count = len(github.events)
        evidence = service.operation_evidence(pipeline, run_id, audit_key)
        assert evidence['remediationStatusUrl'] == f'/remediation/{pipeline}/{run_id}'
        assert evidence['receiptRecoveredFrom'] == 'durable_remediation_state'
        assert not service.operation_evidence(pipeline, run_id, audit_key + '.different')
        assert not service.operation_evidence(pipeline, run_id + '-different', audit_key)
        assert not service.operation_evidence('unrelated', run_id, audit_key)
        assert not service.operation_evidence(pipeline, run_id, None)
        assert len(github.events) == event_count
        assert storage.objects == original
        key = evidence['remediationStateKey']
        state = service.read(key)
        service.write(key, {**state, 'runId': 'other'})
        assert not service.operation_evidence(pipeline, run_id, audit_key)
        service.write(key, {**state, 'repository': 'another-owner/another-repo'})
        assert not service.operation_evidence(pipeline, run_id, audit_key)


def website_generated_header_task():
    return {**task(), "title": "Hamburger navigation failed at 320px",
            "affectedPaths": ["index.html"], "sourceFindingIds": ["MUX-001"],
            "requiredOutcome": "Fix the mobile navigation click handler",
            "verificationMethod": "Run the exact viewport check after the production build"}


def test_register_refuses_generated_header_without_writing_a_plan_or_dispatching():
    service, storage, github = setup()
    result = service.register("website", "generated-header", audit(), [website_generated_header_task()])
    assert result["status"] == "attention_required"
    assert "generated shared-header" in result["manualReview"][0]["remediationBlocker"]
    assert not result["batches"]
    assert not github.events
    assert not any("/groups/" in key for _, key in storage.objects)


def test_recovery_does_not_dispatch_already_registered_unsafe_batch():
    service, storage, github = setup()
    run = "website-legacy"
    old = {"id": "a" * 64, "status": "pending",
           "branch": "fix/rams-audit-" + "a" * 24, "tasks": [website_generated_header_task()]}
    service.write(f"qa-suite/reports/remediation/website/{run}/state.json", {
        "status": "pending", "pipeline": "website", "runId": run, "manualReview": [],
        "batches": [old], "repository": "Jonathan-Harris1975/jonathan-harris-website",
    })
    result = service.reconcile("website", run)
    assert result["status"] == "attention_required"
    assert result["manualReview"][0]["previousBatchId"] == old["id"]
    assert not github.events
    assert not any("/groups/" in key for _, key in storage.objects)


def test_register_keeps_canonical_header_source_and_normal_page_content_eligible():
    service, _, github = setup()
    canonical = {**website_generated_header_task(), "affectedPaths": ["assets/js/site-ui.min.js"]}
    page = {**task(2), "affectedPaths": ["index.html"], "title": "Canonical URL is wrong"}
    result = service.register("website", "correct-source", audit(), [canonical, page])
    assert not result["manualReview"]
    assert len(result["batches"][0]["tasks"]) == 2
    assert len(github.events) == 1


def test_dispatch_uncertain_persisted_before_external_post_and_not_replayed():
    service, storage, github = setup()
    service.cfg.rams_github_egress_mode = "sage"
    original = service.github
    observed = []

    def github_call(method, path, body=None):
        if method == "POST":
            observed.append(body)
            state = service.read("qa-suite/reports/remediation/content/run-uncertain/state.json")
            assert state["batches"][0]["sageDispatchOutcome"] == "uncertain"
            raise TimeoutError("synthetic response lost")
        return original(method, path, body)

    service.github = github_call
    import pytest
    with pytest.raises(TimeoutError):
        service.register("content", "run-uncertain", audit(), [task()])
    key = "qa-suite/reports/remediation/content/run-uncertain/state.json"
    state = service.read(key)
    assert state["batches"][0]["sageDispatchOutcome"] == "uncertain"
    state["batches"][0]["dispatchRequestedAt"] = 0
    service.write(key, state)
    service.reconcile("content", "run-uncertain")
    assert len(observed) == 1
