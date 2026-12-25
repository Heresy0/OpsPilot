"""生成器的标注只留在测试进程。逐个实例核对成员集合、锚点与两库回执。"""
from collections import Counter, defaultdict
from dataclasses import dataclass, asdict

from scripts.rehearse_v1 import save
from benchmarks.alerts.replay import OWNERS, instant, occurrence
from .lab import fingerprint


@dataclass(frozen=True)
class Expected:
    status: str
    group: str | None
    ticket: bool
    reason: str | None = None
    version: str = 'v1'


def truth(data, labels=None):
    """Map only first firing occurrences. A recovery seen first is terminal."""
    labels = labels or {}
    result = {}
    for service, rows in data:
        for item in rows:
            key = occurrence(service, item)
            if key not in result:
                if item['status'] == 'resolved':
                    result[key] = Expected('resolved', None, False)
                    continue
                group, reason = labels.get(key, (None, None))
                result[key] = Expected('firing', group, group is None or bool(reason), reason)
            elif item['status'] == 'resolved':
                old = result[key]
                result[key] = Expected('resolved', old.group, old.ticket, old.reason, old.version)
    return result


def artifacts(out, data, wanted):
    expected = [(key, asdict(item)) for key, item in sorted(wanted.items())]
    save(out/'input.json', data)
    save(out/'expected.json', expected)
    return dict(input_sha256=fingerprint(data), expected_sha256=fingerprint(expected))


def compare_groups(labels, observed):
    """IDs may differ on every run. Compare the two partitions in both directions."""
    per_event, per_label = defaultdict(set), defaultdict(set)
    missing, unexpected = [], []
    for key in labels.keys() | observed.keys():
        label, eid = labels.get(key), observed.get(key)
        if label and eid:
            per_event[eid].add(label)
            per_label[label].add(eid)
        elif label:
            missing.append(key)
        elif eid:
            unexpected.append(key)
    return dict(merged={e: sorted(items) for e, items in per_event.items() if len(items) > 1},
                split={label: sorted(items) for label, items in per_label.items() if len(items) > 1},
                missing=sorted(missing), unexpected=sorted(unexpected))


def reduction(numerator, denominator):
    return round(1-numerator/denominator, 6) if denominator else None


def read_databases(lab, legacy=False):
    with lab.database() as db:
        members = {} if legacy else dict(db.execute(
            'SELECT alert_id::text,event_id::text FROM opspilot_control.event_alerts').fetchall())
        events = [] if legacy else db.execute("""SELECT id::text,tenant_id,owner_id,source,service,environment,
            service_version,primary_alert_id::text,status,active_count,total_count,revision,peak_severity
            FROM opspilot_control.events""").fetchall()
        alerts = db.execute("""SELECT id::text,source,service,environment,fingerprint,
            to_char(starts_at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS'),
            (extract(microseconds from starts_at)::int % 1000000)*1000+starts_at_ns,
            status,version,extract(epoch FROM received_at)::float8 FROM opspilot_control.alerts""").fetchall()
        event_fields = 'NULL,NULL,NULL' if legacy else 'event_id::text,event_revision,ticket_reason'
        jobs = db.execute(f"""SELECT id::text,alert_id::text,state,attempt,extract(epoch FROM created_at)::float8,
            extract(epoch FROM updated_at)::float8,{event_fields} FROM opspilot_control.incident_jobs""").fetchall()
    with lab.database('incident') as db:
        links = {} if legacy else {r[0]: r[1:] for r in db.execute("""SELECT incident_id,event_id::text,
            event_revision,ticket_reason,tenant_id,user_id,source,service,environment,service_version
            FROM event_ticket_links""")}
        tickets = db.execute("""SELECT id,tenant_id,user_id,document->>'service',document->>'environment',
            document->>'service_version',document->>'symptoms',extract(epoch FROM pg_xact_commit_timestamp(xmin))::float8
            FROM incidents""").fetchall()
        queue = db.execute("SELECT incident_id,state,reason,reserved FROM diagnosis_queue WHERE rule IS NOT NULL").fetchall()
        runs = db.execute("SELECT count(*) FROM research_runs").fetchone()[0]
    return alerts, members, events, jobs, links, tickets, queue, runs


def audit(lab, wanted, *, legacy=False, allow_runs=False, label=''):
    alerts, members, events, jobs, links, tickets, queue, runs = read_databases(lab, legacy)
    diffs = defaultdict(list)
    by_id, observed, arrivals = {}, {}, {}
    active, sizes = Counter(), Counter()
    event_keys = defaultdict(list)
    for aid, *fields in alerts:
        key, status, version, received = tuple(fields[:6]), *fields[6:]
        if key in arrivals:
            diffs['duplicate_alert'].append(key)
        arrivals[key], by_id[aid] = received, key
        if key not in wanted or (status, version) != (wanted[key].status, wanted[key].version):
            diffs['unexpected_alert_or_state'].append(key)
        eid = members.get(aid)
        if eid:
            observed[key] = eid
            event_keys[eid].append(key)
            sizes[eid] += 1
            active[eid] += status == 'firing'
    if missing := wanted.keys()-arrivals.keys():
        diffs['missing_alert'].extend(sorted(missing))
    for aid in members.keys()-by_id.keys():
        diffs['orphan_member'].append(aid)
    partitions = compare_groups({k: v.group for k, v in wanted.items() if v.group}, observed)
    for name, errors in partitions.items():
        if errors:
            diffs[name].extend(errors.items() if isinstance(errors, dict) else errors)
    revisions = {}
    for eid, tenant, owner, source, service, env, version, primary, state, count, total, rev, peak in events:
        revisions[eid] = rev
        if (not event_keys[eid] or members.get(primary) != eid or tenant != 'qa' or owner != OWNERS.get(service)
                or (active[eid], sizes[eid]) != (count, total) or (state == 'firing') != bool(count)
                or any(key[:3] != (source, service, env) or key not in wanted or wanted[key].version != version
                       for key in event_keys[eid])):
            diffs['event_scope_or_counts'].append(eid)
    wanted_jobs = {item.group or key for key, item in wanted.items() if item.ticket}
    incident_rows = {row[0]: row[1:] for row in tickets}
    seen, delivered, confirmed, timings = set(), set(), set(), []
    scheduled, anchors = set(), {}
    for jid, aid, state, attempt, decision, updated, eid, revision, reason in jobs:
        key = by_id.get(aid)
        expected = wanted.get(key)
        if not expected:
            diffs['orphan_job'].append(jid)
            continue
        source, service, env, fp, second, ns = key
        group = expected.group or key
        if group not in wanted_jobs or group in scheduled or jid in seen or members.get(aid) != eid or reason != expected.reason:
            diffs['wrong_or_duplicate_job'].append(jid)
        if eid and (not revision or revision > revisions.get(eid, 0)):
            diffs['job_revision'].append(jid)
        scheduled.add(group)
        seen.add(jid)
        if state != 'completed' or jid not in incident_rows:
            diffs['unconfirmed_job'].append((jid, state))
            continue
        scope = ('qa', OWNERS[service], source, service, env, expected.version)
        if links.get(jid) != ((eid, revision, reason, *scope) if eid else None):
            diffs['ticket_link'].append(jid)
        tenant, user, svc, environment, version, symptoms, commit = incident_rows[jid]
        try:
            trigger = instant(symptoms.split(' 于 ')[-1].split(' 触发')[0])
        except (AttributeError, TypeError, ValueError):
            trigger = None
        fingerprint_seen = (symptoms or '').split('告警指纹 ')[-1].rstrip('。')
        anchors[jid] = (tenant, user, svc, environment, version, trigger, fingerprint_seen)
        if ((tenant, user, svc, environment, version) != ('qa', OWNERS[service], service, env, expected.version)
                or trigger != (second, ns) or fingerprint_seen != fp):
            diffs['ticket_scope_or_anchor'].append(jid)
        confirmed.add(jid)
        delivered.add(group)
        keys = event_keys[eid] if eid else [key]
        if not keys:
            diffs['job_without_members'].append(jid)
            continue
        timings.append((jid, service, min(arrivals[k] for k in keys), decision, commit, updated, attempt, reason, keys))
    if missing := wanted_jobs-delivered:
        diffs['missing_ticket'].extend(sorted(missing, key=str))
    if extra := incident_rows.keys()-seen:
        diffs['orphan_ticket'].extend(sorted(extra))
    if extra := links.keys()-confirmed:
        diffs['orphan_link'].extend(sorted(extra))
    if not allow_runs:
        if runs:
            diffs['unexpected_runs'].append(runs)
        if Counter(row[0] for row in queue) != Counter(confirmed):
            diffs['auto_admission'].append(len(queue))
        for iid, state, reason, reserved in queue:
            if (state, reason, reserved) != ('skipped', 'NOT_AUTHORIZED', 0):
                diffs['unexpected_budget'].append(iid)
    save(lab.out/(label+'diff.json'), dict(diffs))
    # Keep a joinable ledger after the temporary databases have been removed.
    # Only save the parsed ticket anchor, never its free-form description.
    save(lab.out/(label+'links.json'), dict(
         members=[(key, members.get(aid), aid) for aid, key in sorted(by_id.items(), key=lambda pair: pair[1])],
         events=events, jobs=jobs, tickets=list(incident_rows), anchors=anchors, links=links))
    result = dict(instances=len(alerts), members=len(members), events=len(events), jobs=len(jobs),
                  tickets=len(tickets), confirmed=len(confirmed), runs=runs,
                  automatic_records=len(queue), reserved=sum(row[-1] for row in queue),
                  dispatch_attempts=sum(job[3] for job in jobs),
                  job_states=dict(Counter(job[2] for job in jobs)),
                  reasons=dict(Counter(job[-1] or 'independent' for job in jobs)),
                  compression=reduction(len(events), len(members)) if not diffs else None,
                  independent_jobs=sum(j[6] is None for j in jobs),
                  events_without_job=len(events)-len({j[6] for j in jobs if j[6]}),
                  missing_tickets=len(wanted_jobs-delivered),
                  wrong_merges=len(partitions['merged']), wrong_splits=len(partitions['split']),
                  differences={key:len(items) for key, items in diffs.items()})
    return result, timings
