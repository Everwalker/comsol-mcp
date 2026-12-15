"""Synthetic only. No Windows API calls or product startup."""
import hashlib
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from comsol_mcp import _artifact_store as store, _windows_parameter_publish as wp
from comsol_mcp import _g3_managed_models as models
from test_windows_model_publish import (_setup, _publisher, begin_registered_overwrite,
                                        ExecutionContractError, _close_operation_stores_created_by_the_test)

PAIR = (2**55 + 9, 2**104 + 5)
SHA = hashlib.sha256(b'x').hexdigest()


class API:
    named = PAIR
    denied = False
    renamed = closed = deleted = False

    def exists_child(self, *args):
        return self.renamed and not self.deleted

    def create_owned(self, *args):
        return object()

    def info(self, h):
        return (9, 5), 1

    def full_identity(self, h):
        if self.denied:
            raise PermissionError
        return PAIR

    def relative_full_identity(self, *args):
        return self.named

    def child_identity(self, *args):
        return (9, 5)

    def write(self, h, block):
        assert block == b'x'

    def flush(self, h):
        pass

    def rename(self, *args):
        self.renamed = True

    def readback(self, h):
        return SHA, 1

    def close(self, h):
        self.closed = True

    def delete_owned(self, h):
        self.deleted = True


def publish(monkeypatch, api, full=True):
    monkeypatch.setattr(wp, 'pinned_parent', lambda *a, **kw:
                        nullcontext((api, 1, ['x.mph'], [])))
    return wp.publish_chunks('root', 'x.mph', [b'x'], expected_sha256=SHA,
                             expected_size=1, require_full_identity=full)


def test_first_save_and_equal_bytes_substitution(monkeypatch):
    receipt = publish(monkeypatch, API())
    assert models._receipt_object_identity(receipt) == (9, 5)
    witness = models._receipt_object_identity(receipt, require_full_identity=True)
    assert witness == PAIR
    rows = []
    context = dict(project_id='p', operation_id='o', model_ref={},
                   operation_store=SimpleNamespace(put_metadata_rows=lambda k, r: rows.extend(r)))
    monkeypatch.setattr(models, '_bound_project_root_identity', lambda *a: 'root')
    for pair, expected in [((9, PAIR[1]), False), ((PAIR[0], 5), False), (PAIR, True)]:
        monkeypatch.setattr(store, '_capture_project_artifact_identity',
                            lambda *a: ((*pair, 1, 0, 0, 0, 1), SHA))
        result = models._record_save_target_evidence(context, binding=SimpleNamespace(_api=API()),
            relative='x.mph', destination='x.mph', sha=SHA, size=1, published_identity=witness)
        assert result == ('WRITTEN' if expected else 'REFUSED_TARGET_IDENTITY_MISMATCH')
        assert len(rows) == (3 if expected else 0)
    assert all((r['device'], r['inode']) == PAIR for _, r in rows)


def test_access_denied_cleanup_and_legacy(monkeypatch):
    api = API()
    api.denied = True
    with pytest.raises(wp.PublishError) as exc:
        publish(monkeypatch, api)
    assert not api.renamed and api.closed and api.deleted and exc.value.details['cleanup_verified']
    old = API()
    old.denied = True
    assert models._receipt_object_identity(publish(monkeypatch, old, False),
                                           require_full_identity=True) is None


def test_named_swap_cleanup(monkeypatch):
    api = API()
    api.named = (PAIR[0], 5)
    with pytest.raises(wp.PublishError) as exc:
        publish(monkeypatch, api)
    assert exc.value.code == 'ARTIFACT_PUBLISH_UNKNOWN' and not exc.value.safe_retry
    assert api.renamed and api.closed and api.deleted


def exercise(tmp_path, monkeypatch, swap, check=None):
    root, _, _, dest, source, api, opts = _setup(tmp_path)
    rid = (root.stat().st_dev, root.stat().st_ino)
    from comsol_mcp._project_root import ProjectRootBinding
    opts.update(project_root_binding=ProjectRootBinding(root, rid, api=api, handles=[root]),
                expected_project_identity=rid)
    monkeypatch.setattr(store, '_assert_project_root_name_identity', lambda b, **kw: None)
    def full(pair):
        return dict(device=pair[0] + 2**48, inode=pair[1] + 2**96)
    api.full_identity = lambda h: tuple(full(api.info(h)[0]).values())
    api.relative_full_identity = lambda p, n: tuple(full(api.child_identity(p, n)).values())
    opts['old_identity'].update(full(api.child_identity(dest.parent, dest.name)))
    def pin(r, d, **kw):
        return nullcontext((api, dest.parent, ('exports', dest.name), [(root, rid)]))
    opts['_pin_parent'] = pin
    def publisher(*args, **kw):
        assert kw.pop('require_full_identity') and kw.pop('expected_project_identity') == rid
        receipt = _publisher()(*args, **kw)
        receipt['full_identity'] = full(api.child_identity(dest.parent, dest.name))
        if swap:
            receipt['full_identity']['inode'] += 2**100
        return receipt
    if swap:
        with pytest.raises(ExecutionContractError) as exc:
            begin_registered_overwrite(root, 'exports/model.mph', source, _publisher=publisher, **opts)
        assert exc.value.code == 'OVERWRITE_STATE_UNKNOWN'
        assert dest.read_bytes() == source.read_bytes()
        assert len(list(dest.parent.glob('.model-overwrite-old-*'))) == 1
    else:
        tx = begin_registered_overwrite(root, 'exports/model.mph', source, _publisher=publisher, **opts)
        assert models._receipt_object_identity(tx.receipt, require_full_identity=True) == api.full_identity(tx.new_handle)
        if check:
            return check(tx, opts, dest, source)
        assert tx.rollback()['status'] == 'RESTORED'
        assert dest.read_bytes() == b'old owned model bytes'


def test_full_rollback(tmp_path, monkeypatch):
    exercise(tmp_path, monkeypatch, False)


def test_swap_blocks_rollback(tmp_path, monkeypatch):
    exercise(tmp_path, monkeypatch, True)


def attached(tx, opts, dest):
    """Fake share-read only handles. A second snapshot denies the existing DELETE."""
    from test_windows_model_publish import _Handle
    api = tx.api
    root = opts['project_root_binding']
    before = api.info
    api.info = lambda h, directory=False: (root.identity, 0) if directory else before(h)
    api.open_child_directory = lambda p, n: _Handle(getattr(p, 'path', p) / n)
    api.rewind = lambda h: setattr(h, 'cursor', 0)
    api.full_identity = lambda h, directory=False: (api.info(h)[0][0] + 2**48, api.info(h)[0][1] + 2**96)

    def relative(p, n, directory=False):
        return api.full_identity(_Handle(getattr(p, 'path', p) / n))

    def snapshot(p, n):
        path = p.path / n
        if path == dest and not tx.new_handle.closed:
            raise PermissionError('sharing violation')
        h = _Handle(path)
        api.rewind(h)
        return h

    def read(h, n):
        assert not h.closed and 0 < n <= 1024 * 1024
        data = h.path.read_bytes()[h.cursor:h.cursor + min(n, 5)]
        h.cursor += len(data)
        return data

    api.relative_full_identity = relative
    api.open_source_for_snapshot = snapshot
    api.full_fingerprint = lambda h: (api.full_identity(h), api.info(h)[1], 1, 2, 3, 1)
    api.read_chunk = read
    return root, tx.source_reader(opts['project_id'], opts['operation_store'])


def test_held_registration_and_commit(tmp_path, monkeypatch):
    def check(tx, opts, dest, source):
        binding, loan = attached(tx, opts, dest)
        with pytest.raises(ExecutionContractError) as e:
            store._capture_project_artifact_identity(binding, tx.parts)
        assert isinstance(e.value.__cause__, PermissionError)
        assert not tx.new_handle.closed
        for project, ledger in [('other', tx.store), (opts['project_id'], object())]:
            with pytest.raises(ExecutionContractError):
                tx.source_reader(project, ledger)
        for b, parts in [(object(), tx.parts), (binding, ('other.mph',))]:
            with pytest.raises(ExecutionContractError):
                loan(b, parts)
        def publish_copy(root, relative, stream, **kwargs):
            data = b''.join(stream)
            assert data == source.read_bytes()
            with (root / relative).open('xb') as f:
                f.write(data)
        monkeypatch.setattr(store, '_ensure_pinned_registered_directory',
                            lambda b, parts: b.path.joinpath(*parts).mkdir(parents=True))
        monkeypatch.setattr(store, '_publish_project_chunks_no_clobber', publish_copy)
        ctx = dict(opts, project_root=tx.root, host_identity='test', engine_host_identity='test')
        rel = '/'.join(tx.parts)
        digest, size = opts['new_sha256'], opts['new_size_bytes']
        registered = models._register_saved_model(ctx, rel, sha256=digest, size=size, _borrow_source=loan)
        assert registered['sha256'] == digest
        assert registered['file_identity']['inode'] != tx.api.full_identity(tx.new_handle)[1]
        assert models._record_save_target_evidence(
            ctx, binding=binding, relative=rel, destination=rel, sha=digest, size=size,
            published_identity=models._receipt_object_identity(tx.receipt, require_full_identity=True),
            _borrow_source=loan) == 'WRITTEN'
        assert not tx.new_handle.closed and not tx.old_handle.closed
        assert tx.old_handle.path.read_bytes() == b'old owned model bytes'
        assert tx.commit()['status'] == 'COMMITTED'
        assert tx.old_handle.closed and tx.new_handle.closed
        with pytest.raises(ExecutionContractError):
            loan(binding, tx.parts)
    exercise(tmp_path, monkeypatch, False, check)


def test_failed_read_keeps_pins_and_restores(tmp_path, monkeypatch):
    def check(tx, opts, dest, source):
        binding, loan = attached(tx, opts, dest)
        api = tx.api
        read, relative = api.read_chunk, api.relative_full_identity
        def denied(h, n):
            raise PermissionError('DACL')
        api.read_chunk = denied
        with pytest.raises(ExecutionContractError) as e:
            store._capture_project_artifact_identity(binding, tx.parts, _borrow_source=loan)
        assert e.value.code == 'ACCESS_VIOLATION' and isinstance(e.value.__cause__, PermissionError)
        api.read_chunk = read
        def changed(parent, name, directory=False):
            pair = relative(parent, name, directory)
            if name == dest.name and tx.new_handle.cursor:
                return pair[0], pair[1] + 2**100
            return pair
        api.relative_full_identity = changed
        with pytest.raises(ExecutionContractError) as e:
            list(store._pinned_artifact_blocks(binding, tx.parts, _borrow_source=loan))
        assert e.value.code == 'ARTIFACT_CHANGED'
        api.relative_full_identity = relative
        assert not tx.new_handle.closed and not tx.old_handle.closed
        assert tx.rollback()['status'] == 'RESTORED'
        assert dest.read_bytes() == b'old owned model bytes'
        assert tx.new_handle.path.read_bytes() == source.read_bytes()
        assert tx.old_handle.closed and tx.new_handle.closed
    exercise(tmp_path, monkeypatch, False, check)


def test_conflicting_reader_or_acl_prevents_move(tmp_path, monkeypatch):
    root, _, _, dest, source, api, opts = _setup(tmp_path)
    for reason in ('share-read only reader', 'DELETE denied by DACL'):
        def refuse(parent, name):
            assert parent / name == dest
            raise PermissionError(reason)
        monkeypatch.setattr(api, 'open_existing_for_delete', refuse)
        with pytest.raises(PermissionError) as err:
            begin_registered_overwrite(root, 'exports/model.mph', source, _publisher=_publisher(), **opts)
        assert str(err.value) == reason
        assert dest.read_bytes() == b'old owned model bytes'
        assert not list(dest.parent.glob('.model-overwrite-*'))


# Synthetic worker only. Persist the same outer request and terminal envelope as
# the public dispatcher, without starting a daemon or invoking any transport.
from test_t37_managed_save_closed_loop_20261213 import PROJECT, _invoke, lane, ControlDaemon


def bound_save(env, key, *, prior=False, status='SUCCEEDED', name='operation_call'):
    body = {'destination': 'bound.mph', 'overwrite': prior, 'include_solution': False}
    args = {'operation_id': 'model.save', 'arguments': body} if name == 'operation_call' else body
    if name == 'save_model':
        args = {'path': 'bound.mph'}
    execution = dict(project_id=PROJECT, model_ref=env['ref'], session_id=env['ref']['session_id'])
    db = env['store']
    record, reused = db.begin(request_id=key, idempotency_key=key, request_hash=hashlib.sha256(key.encode()).hexdigest(),
        operation=name, metadata=dict(operation=name, arguments=args, execution=execution))
    assert not reused
    oid = record['operation_id']
    reply = _invoke(env, name, args, request=oid)
    ControlDaemon._attach_confirmed_project_id(SimpleNamespace(backend=env['backend']), reply, execution)
    reply['execution']['operation_id'] = oid
    assert db.finish(oid, status=status if reply['success'] else 'FAILED', result=reply)[0]
    return reply


def test_bound_same_object_then_bridge(lane):
    for index, entry in enumerate(('operation_call', 'save_model', 'model.save')):
        lane['model'].payload = str(index).encode()
        reply = bound_save(lane, 'save-' + str(index), prior=index > 0, name=entry)
        assert reply['success'], reply.get('error', {}).get('code')
        assert reply['data']['save_target_evidence'] == 'WRITTEN'
    assert lane['model'].counts('saveModelPackage') == 3


def test_bound_same_bytes_replaced_before_dispatch(lane):
    assert bound_save(lane, 'first')['success']
    target = lane['root'] / 'bound.mph'
    old = target.rename(target.with_suffix('.old'))
    target.write_bytes(old.read_bytes())
    identity = target.stat().st_ino
    assert old.stat().st_ino != identity
    result = bound_save(lane, 'second', prior=True)
    assert not result['success'] and result['error']['code'] == 'TARGET_OBJECT_CHANGED'
    assert lane['model'].counts('saveModelPackage') == 1
    assert target.stat().st_ino == identity and target.read_bytes() == old.read_bytes()


def test_bound_missing_failed_unknown_and_wrong_wrapper(lane, monkeypatch):
    db = lane['store']
    first = bound_save(lane, 'first')
    assert first['success']
    get = db.get_operation
    oid = first['execution']['operation_id']
    prior = get(oid)
    other = dict(prior['metadata'], arguments={'operation_id': 'model.clone', 'arguments': {}})
    for case in ('FAILED', 'UNKNOWN', 'wrong', 'missing'):
        with monkeypatch.context() as patch:
            if case == 'missing':
                lookup = db.get_metadata
                patch.setattr(db, 'get_metadata', lambda table, key: None if table == 'save_targets' else lookup(table, key))
            else:
                bad = dict(prior, metadata=other) if case == 'wrong' else dict(prior, status=case)
                patch.setattr(db, 'get_operation', lambda key: bad if key == oid else get(key))
            reply = bound_save(lane, case, prior=True)
            assert not reply['success']
            assert reply['error']['code'] == ('SAVE_EVIDENCE_UNAVAILABLE' if case == 'missing' else 'SAVE_RECEIPT_UNPROVEN')
            assert lane['model'].counts('saveModelPackage') == 1


def test_bound_reopened_v1_load_receipt(lane):
    first = bound_save(lane, 'first')
    assert first['success']
    data, db = first['data'], lane['store']
    ref = dict(lane['ref'], model_tag='reopened')
    operation, _ = db.begin(request_id='load', idempotency_key='load', request_hash='a'*64, operation='model.load')
    oid = operation['operation_id']
    facts = {k: data[k] for k in ('artifact_id', 'sha256', 'size_bytes')}
    result = dict(success=True, execution=dict(project_id=PROJECT, operation_id=oid), data=dict(facts, model_ref=ref))
    assert db.finish(oid, status='SUCCEEDED', result=result)[0]
    root = lane['root']
    with lane['backend'].project_root_scope(root):
        ctx = dict(project_id=PROJECT, operation_store=db, operation_id=oid, model_ref=ref,
                   project_root=root, project_root_binding=lane['backend'].project_root_binding,
                   backend=lane['backend'], host_identity=store.local_artifact_host_identity(),
                   engine_host_identity=store.local_engine_host_identity(lane['backend'].endpoint_key))
        row = models._record_saved_baseline(ctx, model_ref=ref, state='SAVED', saved_revision=1,
                source_model_revision=0, operation='model.load', **facts)
        row.pop('load_lineage')
        row['schema'] = models.MODEL_SAVED_BASELINE_SCHEMA
        db.put_metadata('revisions', models._saved_baseline_key(ref), row)
        _, digest, _ = models._registered_overwrite_target(ctx, store.ArtifactStore(root), root/'bound.mph', 'bound.mph')
        assert digest == facts['sha256']
