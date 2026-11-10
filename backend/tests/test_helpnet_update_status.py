"""Saved version comparisons are independent of the outcome of a rollout."""
from copy import deepcopy

import pytest

from app.application.it_ops import helpnet_updates as updates
from app.infrastructure.it_ops import maintenance, support, update_rollouts as store
from test_helpnet_updates import (
    LAB, SOURCE, OTHER_SOURCE, body, device, db_snapshot, prepared, rollout, verify_job,
)


def module_result():
    return updates.overview()['devices'][0]['components'][0]


def test_fresh_inventory_source_proves_actual_module_edition_without_delivery(rollout):
    device(rollout)['maintenance']['module_source_sha256'] = SOURCE
    assert module_result()['state'] == 'current'
    device(rollout)['maintenance']['module_source_sha256'] = OTHER_SOURCE
    assert module_result()['state'] == 'update_available'


def test_current_inventory_source_overrides_an_older_delivery_receipt(rollout):
    device(rollout)['component_deliveries'] = {'module': {
        'source_sha256': SOURCE, 'created_at': rollout['clock'][0] - 1,
    }}
    device(rollout)['maintenance']['module_source_sha256'] = OTHER_SOURCE
    assert module_result()['state'] == 'update_available'


@pytest.mark.parametrize('kind', ['stale', 'foreign', 'broken', 'wrong_marker', 'catalog_unavailable'])
def test_inventory_source_does_not_override_health_or_freshness_fences(rollout, kind):
    state = device(rollout)['maintenance']
    state['module_source_sha256'] = SOURCE
    if kind == 'stale':
        state['state'] = 'stale'
    elif kind == 'foreign':
        state['components'][0]['ownership'] = 'foreign'
    elif kind == 'broken':
        state['components'][0]['status'] = 'broken'
    elif kind == 'wrong_marker':
        state['components'][0]['version'] = '1'
    else:
        rollout['source']['source_ready'] = False
    assert module_result()['state'] not in {'current', 'update_available'}


def test_unpublished_catalogue_does_not_imply_failed_maintenance(rollout):
    component = {'component': 'rustdesk', 'title': 'RustDesk', 'operation': None,
                 'available_version': None, 'comparison': 'unavailable'}
    rollout['source']['components'].append(component)
    device(rollout)['maintenance']['components'].append({
        'component': 'rustdesk', 'status': 'ok', 'ownership': 'owned', 'version': '1.5.1+68',
    })
    before = db_snapshot(rollout)
    item = updates.overview()['devices'][0]['components'][-1]
    assert item['comparison'] == 'unavailable' and item['state'] == 'unknown'
    assert 'Компонент исправен' in item['reason'] and 'Каталог' in item['reason']
    assert db_snapshot(rollout) == before
    device(rollout)['maintenance']['components'][-1]['status'] = 'broken'
    assert updates.overview()['devices'][0]['components'][-1]['state'] == 'repair_needed'


def completed(rollout):
    identifier, _ = prepared(rollout, pilot_device=None, group_devices=[], operations=['module.update'])
    verify_job(rollout, identifier)
    return updates.advance(identifier, 0)


def test_completed_rollout_retains_exact_target_and_receipt_read_only(rollout):
    row = completed(rollout)
    assert row['current'] is None and row['job'] is None
    assert row['last_completed_target'] == row['targets'][0]
    assert row['last_completed_job']['state'] == 'verified'
    assert row['last_completed_job']['request_id'] == store.step_request(row['id'], 0)
    before = db_snapshot(rollout)
    assert updates.get(row['id'])['last_completed_job'] == row['last_completed_job']
    assert updates.overview()['rollouts'][0]['last_completed_target']['device'] == LAB
    assert db_snapshot(rollout) == before


def test_newer_direct_job_is_not_mistaken_for_completed_rollout(rollout):
    row = completed(rollout)
    old = deepcopy(row['last_completed_job'])
    later = updates.create(body(request_id='2' * 32, pilot_device=None, group_devices=[], operations=['branding.repair']))
    rollout['insert_job'](later['id'], 0, state='failed')
    assert updates.get(row['id'])['last_completed_job'] == old


@pytest.mark.parametrize('change', ['source', 'operations', 'missing'])
def test_completed_history_never_substitutes_a_mismatched_job(rollout, change):
    row = completed(rollout)
    job = row['last_completed_job']
    with support._connection(write=True) as conn:
        if change == 'missing':
            conn.execute('DELETE FROM maintenance_jobs WHERE id=?', (job['id'],))
        else:
            import json
            plan = json.loads(conn.execute('SELECT plan_json FROM maintenance_jobs WHERE id=?', (job['id'],)).fetchone()[0])
            if change == 'source':
                plan['package']['source_manifest_sha256'] = OTHER_SOURCE
            else:
                plan['operations'] = ['branding.repair']
            conn.execute('UPDATE maintenance_jobs SET plan_json=?,receipts_json=? WHERE id=?',
                         (maintenance.canonical(plan), '[]', job['id']))
    before = db_snapshot(rollout)
    if change == 'missing':
        assert updates.get(row['id'])['last_completed_job'] is None
    else:
        with pytest.raises(support.Rejected):
            updates.get(row['id'])
    assert db_snapshot(rollout) == before
