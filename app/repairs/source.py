"""V2 reports may authorize a human proposal, never a model-authored write."""
from collections import Counter
import hashlib
import json
from types import SimpleNamespace

from pydantic import ValidationError

from evidence.contracts import Evidence
from workflow.v2.contracts import Draft
from workflow.v2.review import ReviewItem, REVIEW_POLICY_VERSION, evidence_pack_version, review_matches


POLICY_VERSION = 'v2_manual_repair_v1'
SOURCE_FIELDS = ('run_id', 'engine_id', 'status', 'review_status', 'purpose', 'execution_mode',
    'incident_snapshot', 'run_spec', 'run_outcome', 'source_basis', 'followup', 'evidence',
    'collection', 'drafts', 'reviews', 'item_reviews', 'output')


def assess_manual_source(result):
    """Fail closed; recompute review keys and the final evidence pack from saved data.

    This only admits human proposal/approval. It does not prove that a particular
    maintenance action fixes the diagnosed cause.
    """
    denied = {'policy_version': POLICY_VERSION, 'eligible': False}
    try:
        return _assess(result)
    except (KeyError, IndexError, TypeError, ValueError, AttributeError, ValidationError):
        return denied


def _assess(result):
    denied = {'policy_version': POLICY_VERSION, 'eligible': False}
    snapshot, outcome = result['incident_snapshot'], result['run_outcome']
    if snapshot.get('event_id') or result.get('event_snapshot'):
        return denied
    if (result['engine_id'] != 'autonomous_v2' or result['status'] != 'completed'
            or result['review_status'] != 'passed' or result['purpose'] != 'diagnosis'
            or result['execution_mode'] != 'live' or snapshot.get('demo_case_id')
            or snapshot.get('purpose', 'diagnosis') != 'diagnosis'
            or outcome['execution']['status'] != 'completed'
            or outcome['investigation']['blockers']
            or not outcome['investigation']['supported_mechanism_ids']
            or not result['run_spec'].get('provider_binding_sha256')):
        return denied
    if (result.get('source_basis', {}).get('user_observations', 0)
            or any(s['observations'] for s in result.get('followup', {}).get('submissions', []))):
        return denied
    rows = result['evidence']
    evidence = {row['evidence_id']: Evidence.model_validate_json(json.dumps(row)) for row in rows}
    if len(evidence) != len(rows) or any(e.payload.get('source_type') == 'user_submission' for e in evidence.values()):
        return denied
    observations = {key for key, e in evidence.items() if e.kind == 'observation'
        and e.service == snapshot['service'] and e.environment == snapshot['environment']
        and e.locator.split('/')[0] in {'get_service_metrics', 'get_service_logs', 'get_recent_changes'}}
    if not observations:
        return denied
    draft = Draft.model_validate_json(json.dumps(result['drafts'][-1]['draft']))
    pack = evidence_pack_version(SimpleNamespace(evidence=evidence, references={}, check_results={}),
                                 collection=result['collection'])
    batch = result['reviews'][-1]['review']
    if batch['policy_version'] != REVIEW_POLICY_VERSION or batch['evidence_pack_version'] != pack:
        return denied
    targets = {item.id: item for item in [*draft.claims, *draft.next_steps]}
    items = [ReviewItem.model_validate_json(json.dumps(row)) for row in result['item_reviews']]
    counts = Counter(item.target_id for item in items)
    if not targets or set(counts) != set(targets) or any(count != 1 for count in counts.values()):
        return denied
    mechanisms = set()
    for item in items:
        target = targets[item.target_id]
        if item.protocol_status != 'valid' or not review_matches(item, target, pack):
            return denied
        if item.target_id.startswith('C'):
            if item.relation not in {'supported', 'contradicted'}:
                return denied
            if target.level == 'mechanism' and item.relation == 'supported':
                mechanisms.update(ref.evidence_id for ref in target.refs if ref.evidence_id in observations)
        elif item.relation != 'supported' or item.submitted_decision != 'appropriate':
            return denied
    if not mechanisms:
        return denied
    source = {key: result.get(key) for key in SOURCE_FIELDS}
    digest = hashlib.sha256(json.dumps(source, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode()).hexdigest()
    return {'policy_version': POLICY_VERSION, 'eligible': True, 'source_sha256': digest,
            'evidence_ids': sorted(observations), 'mechanism_evidence_ids': sorted(mechanisms)}


def authorize_manual_source(run):
    """A historical report without an issued authorization stays ineligible."""
    result, config = run.get('result') or {}, run.get('config') or {}
    authorization = assess_manual_source(result)
    if (not authorization['eligible'] or result.get('manual_repair') != authorization
            or run.get('status') != 'completed'
            or run.get('run_id') != result.get('run_id')
            or config.get('run_spec') != result.get('run_spec')
            or config.get('run_spec', {}).get('engine_id') != 'autonomous_v2'
            or config.get('incident_snapshot') != result.get('incident_snapshot')
            or config.get('followup_context') != result.get('followup')
            or config.get('execution', {}).get('execution_mode') != 'live'):
        return None
    return authorization
