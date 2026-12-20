"""工单事务复用运行存储的连接池和终态事件提交机制。"""
from copy import deepcopy
from uuid import uuid4
from psycopg.types.json import Jsonb
from incidents.support import IncidentError, same_owner, now


SCOPE = ('service', 'environment', 'service_version')
REFERENCE = ('event_id', 'event_revision', 'ticket_reason')
LINKED = """SELECT i.*, l.event_id::text, l.event_revision, l.ticket_reason
            FROM incidents i LEFT JOIN event_ticket_links l ON l.incident_id=i.id"""


def check_link(link, document):
    if link and any(link[key] != document.get(key) for key in SCOPE):
        raise IncidentError('EVENT_SCOPE_IMMUTABLE')


def check_event_run(link, metadata, revision):
    snapshot = metadata.get('event_snapshot')
    if not link and not snapshot:
        return
    if (not link or not snapshot or revision != metadata.pop('event_ticket_revision', None)
            or any(link[k] != snapshot.get(k) for k in (*SCOPE, *REFERENCE, 'source', 'incident_id'))):
        raise IncidentError('EVENT_LINK_OR_REVISION_CHANGED')


def public_incident(row):
    return {**row["document"], **({k: row[k] for k in REFERENCE} if row.get("event_id") else {}),
            **{k: row[k] for k in ("id", "tenant_id", "user_id", "business_status", "revision", "latest_run_id")},
            **{k: row[k].isoformat() if hasattr(row[k], "isoformat") else row[k] for k in ("created_at", "updated_at")}}


class PostgresIncidents:
    def create_incident(self, document, principal, *, incident_id=None):
        iid = str(uuid4()) if incident_id is None else incident_id
        insert = 'INSERT INTO incidents(id,tenant_id,user_id,document) VALUES (%s,%s,%s,%s)'
        if incident_id is not None:
            insert += ' ON CONFLICT(id) DO NOTHING'
        with self.pool.connection() as conn:
            row = conn.execute(insert + ' RETURNING *',
                               (iid, principal.tenant_id, principal.user_id, Jsonb(document))).fetchone()
            if row is None:
                row = conn.execute('SELECT * FROM incidents WHERE id=%s AND tenant_id=%s AND user_id=%s',
                                   (iid, principal.tenant_id, principal.user_id)).fetchone()
                if row is None:
                    raise IncidentError('INCIDENT_NOT_FOUND', 404)
        return public_incident(row)

    def put_alert_incident(self, iid, document, delivery_digest, principal, *, version_matches, on_created=None, event=None):
        with self.pool.connection() as conn:
            if version_matches:
                inserted = conn.execute('''INSERT INTO incidents(id,tenant_id,user_id,document,alert_delivery_digest)
                    VALUES (%s,%s,%s,%s,%s) ON CONFLICT(id) DO NOTHING RETURNING revision''',
                    (iid, principal.tenant_id, principal.user_id, Jsonb(document), delivery_digest)).fetchone()
                if inserted:
                    if event:
                        linked = conn.execute("""INSERT INTO event_ticket_links
                            (incident_id,tenant_id,user_id,source,service,environment,service_version,
                             event_id,event_revision,ticket_reason) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                            ON CONFLICT DO NOTHING RETURNING incident_id""",
                            (iid, principal.tenant_id, principal.user_id, event['source'],
                             *(document[k] for k in SCOPE), *(event[k] for k in REFERENCE))).fetchone()
                        if not linked:
                            raise IncidentError('ALERT_INCIDENT_DELIVERY_CONFLICT')
                    if on_created:
                        on_created(conn, inserted['revision'])
                    return iid
            row = conn.execute('SELECT alert_delivery_digest FROM incidents WHERE id=%s AND tenant_id=%s AND user_id=%s',
                               (iid, principal.tenant_id, principal.user_id)).fetchone()
            if row is None:
                if not version_matches:
                    raise IncidentError('CONTROL_BRIDGE_SCOPE_FORBIDDEN', 403)
                raise IncidentError('INCIDENT_NOT_FOUND', 404)
            if row['alert_delivery_digest'] != delivery_digest:
                raise IncidentError('ALERT_INCIDENT_DELIVERY_CONFLICT')
        return iid

    def event_statuses(self, ids, principal):
        if not ids:
            return {}
        with self.pool.connection() as conn:
            rows = conn.execute("""SELECT i.id, i.business_status, l.event_id::text, l.source, l.service,
                l.environment,l.service_version FROM incidents i JOIN event_ticket_links l ON i.id=l.incident_id
                WHERE i.id=ANY(%s) AND i.tenant_id=%s AND i.user_id=%s""",
                (ids, principal.tenant_id, principal.user_id)).fetchall()
            return {r['id']: r for r in rows}

    def event_link(self, iid, principal):
        with self.pool.connection() as conn:
            return self._link(conn, iid, principal)

    @staticmethod
    def _link(conn, iid, principal):
        return conn.execute("""SELECT incident_id, source, service, environment, service_version,
                            event_id::text,event_revision,ticket_reason FROM event_ticket_links
                            WHERE incident_id=%s AND tenant_id=%s AND user_id=%s""",
                            (iid, principal.tenant_id, principal.user_id)).fetchone()

    def get_incident(self, iid, principal):
        with self.pool.connection() as conn:
            row = conn.execute(LINKED+" WHERE i.id=%s AND i.tenant_id=%s AND i.user_id=%s",
                               (iid, principal.tenant_id, principal.user_id)).fetchone()
        return public_incident(row) if row else None

    def list_incidents(self, principal, offset=0, limit=20):
        with self.pool.connection() as conn:
            rows = conn.execute(LINKED+" WHERE i.tenant_id=%s AND i.user_id=%s ORDER BY i.created_at DESC,i.id LIMIT %s OFFSET %s",
                                (principal.tenant_id, principal.user_id, limit, offset)).fetchall()
        return [public_incident(r) for r in rows]

    def _incident_lock(self, conn, iid, principal, allow_repair=False):
        row = conn.execute("SELECT * FROM incidents WHERE id=%s AND tenant_id=%s AND user_id=%s FOR UPDATE",
                           (iid, principal.tenant_id, principal.user_id)).fetchone()
        if not row:
            raise IncidentError("INCIDENT_NOT_FOUND", 404)
        if not allow_repair:
            self._guard_repair(conn, iid)
        return row

    def patch_incident(self, iid, document, revision, principal):
        with self.pool.connection() as conn:
            row = self._incident_lock(conn, iid, principal)
            if row["business_status"] in {"investigating", "resolved"}:
                raise IncidentError("INCIDENT_LOCKED")
            if row["revision"] != revision:
                raise IncidentError("REVISION_CONFLICT")
            link = self._link(conn, iid, principal)
            check_link(link, document)
            row = conn.execute("UPDATE incidents SET document=%s,revision=revision+1,business_status='open',updated_at=NOW() WHERE id=%s RETURNING *",
                               (Jsonb(document), iid)).fetchone()
        return public_incident({**row, **(link or {})})

    def find_diagnosis(self, iid, key, principal):
        with self.pool.connection() as conn:
            row = conn.execute("SELECT run_id,config FROM research_runs WHERE tenant_id=%s AND user_id=%s AND config->>'task_type'='incident' AND config->>'incident_id'=%s AND config->>'request_key'=%s",
                               (principal.tenant_id, principal.user_id, iid, key)).fetchone()
        return row

    def begin_diagnosis(self, iid, run_id, execution, principal, metadata):
        with self.pool.connection() as conn:
            row = self._incident_lock(conn, iid, principal)
            old = conn.execute("SELECT run_id,config FROM research_runs WHERE tenant_id=%s AND user_id=%s AND config->>'task_type'='incident' AND config->>'incident_id'=%s AND config->>'request_key'=%s",
                               (principal.tenant_id, principal.user_id, iid, execution["request_key"])).fetchone()
            if old:
                if old["config"]["execution"] != execution:
                    raise IncidentError("REQUEST_KEY_REUSED")
                return old["run_id"], False, old["config"]
            from storage.queue import admit
            claim = metadata.pop('queue_claim', None)
            admit(conn, iid, row, claim,
                  metadata.pop('service_limit', None))
            if row["business_status"] in {"investigating", "resolved"}:
                raise IncidentError("INCIDENT_LOCKED")
            link = self._link(conn, iid, principal)
            check_event_run(link, metadata, row['revision'])
            snapshot = public_incident({**row, **(link or {})})
            followup = execution.get('followup')
            parent = conn.execute('SELECT * FROM research_runs WHERE run_id=%s AND tenant_id=%s AND user_id=%s',
                (followup['parent_run_id'], principal.tenant_id, principal.user_id)).fetchone() if followup else None
            from incidents.followups import prepare_followup
            snapshot, context = prepare_followup(snapshot, parent, execution, principal,
                metadata.get('followup_allowed_services', ()))
            metadata = {key: value for key, value in metadata.items() if key != 'followup_allowed_services'}
            config = {**metadata, "task_type": "incident", "incident_id": iid, "request_key": execution["request_key"],
                      "execution": execution, "incident_snapshot": snapshot, "memory_enabled": False}
            if context is not None:
                config['followup_context'] = context
            conn.execute("INSERT INTO research_runs(run_id,checkpoint_thread_id,query,user_id,thread_id,tenant_id,status,config) VALUES (%s,%s,%s,%s,%s,%s,'running',%s)",
                         (run_id, run_id, snapshot["symptoms"], principal.user_id, iid, principal.tenant_id, Jsonb(config)))
            if claim:
                conn.execute("UPDATE diagnosis_queue SET run_id=%s, reason=NULL WHERE id=%s", (run_id,claim['id']))
            if config.get('run_spec', {}).get('recovery', {}).get('mode') == 'postgres_v1':
                from storage.recovery import create_execution
                create_execution(conn, run_id, config['run_spec'])
            conn.execute("UPDATE incidents SET latest_run_id=%s,revision=%s,business_status='investigating',updated_at=NOW() WHERE id=%s", (run_id, snapshot['revision'], iid))
            self._append(conn, run_id, {"type": "status", "task_type": "incident", "incident_id": iid, "status": "running", "message": "诊断已接收"})
        return run_id, True, config

    def list_diagnoses(self, iid, principal, offset=0, limit=20):
        if self.get_incident(iid, principal) is None:
            raise IncidentError('INCIDENT_NOT_FOUND', 404)
        with self.pool.connection() as conn:
            rows = conn.execute("""SELECT run_id,status,created_at,
                config #> '{incident_snapshot,revision}' AS revision,
                config #>> '{followup_context,parent_run_id}' AS parent_run_id,
                config #> '{followup_context,round}' AS round,
                result->'run_summary' AS summary FROM research_runs
                WHERE tenant_id=%s AND user_id=%s AND config->>'incident_id'=%s
                ORDER BY created_at DESC,run_id DESC""", (principal.tenant_id, principal.user_id, iid)).fetchall()
        from incidents.followups import run_history
        return run_history(rows, offset, limit)

    def confirm_incident(self, iid, payload, principal):
        with self.pool.connection() as conn:
            row = self._incident_lock(conn, iid, principal)
            prior = conn.execute("SELECT * FROM confirmed_incident_cases WHERE incident_id=%s", (iid,)).fetchone()
            if prior:
                if prior["request_key"] == payload["request_key"] and prior["document"]["confirmation"] == payload:
                    return {"case_id": prior["id"], "incident_id": iid, "business_status": "resolved", "replayed": True}
                raise IncidentError("ALREADY_CONFIRMED")
            if row["business_status"] == "investigating":
                raise IncidentError("INCIDENT_LOCKED")
            if row["revision"] != payload["revision"] or row["latest_run_id"] != payload["run_id"]:
                raise IncidentError("REVISION_OR_RUN_CONFLICT")
            run = conn.execute("SELECT status,config FROM research_runs WHERE run_id=%s AND tenant_id=%s AND user_id=%s",
                               (payload["run_id"], principal.tenant_id, principal.user_id)).fetchone()
            if not run or run["status"] not in {"completed", "partial"} or run["config"]["incident_snapshot"]["revision"] != row["revision"]:
                raise IncidentError("RUN_NOT_CONFIRMABLE")
            cid = str(uuid4())
            conn.execute("INSERT INTO confirmed_incident_cases(id,tenant_id,user_id,incident_id,run_id,request_key,document) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                         (cid, principal.tenant_id, principal.user_id, iid, payload["run_id"], payload["request_key"], Jsonb({"incident": public_incident(row), "confirmation": payload})))
            conn.execute("UPDATE incidents SET business_status='resolved',updated_at=NOW() WHERE id=%s", (iid,))
        return {"case_id": cid, "incident_id": iid, "business_status": "resolved", "replayed": False}

    def confirmed_cases(self, principal):
        with self.pool.connection() as conn:
            rows = conn.execute("SELECT * FROM confirmed_incident_cases WHERE tenant_id=%s AND user_id=%s AND validity='active' ORDER BY confirmed_at DESC LIMIT 40",
                                (principal.tenant_id, principal.user_id)).fetchall()
        return [{**r, "confirmed_at": r["confirmed_at"].isoformat()} for r in rows]


class MemoryIncidents:
    def create_incident(self, document, principal, *, incident_id=None):
        with self.lock:
            iid = str(uuid4()) if incident_id is None else incident_id
            if incident_id is not None and iid in self.incidents:
                existing = self.incidents[iid]
                if not same_owner(existing, principal):
                    raise IncidentError('INCIDENT_NOT_FOUND', 404)
                return deepcopy(existing)
            row = {**deepcopy(document), "id": iid, "tenant_id": principal.tenant_id, "user_id": principal.user_id,
                   "business_status": "open", "revision": 1, "latest_run_id": None, "created_at": now(), "updated_at": now()}
            self.incidents[iid] = row
            return deepcopy(row)

    def put_alert_incident(self, iid, document, delivery_digest, principal, *, version_matches, event=None):
        with self.lock:
            existing = self.incidents.get(iid)
            if existing is None and version_matches:
                if event:
                    if any(same_owner(self.incidents[key], principal) and link['event_id'] == event['event_id']
                           and link['source'] == event['source'] and link['service'] == document['service']
                           and link['environment'] == document['environment'] for key, link in self.event_links.items()):
                        raise IncidentError('ALERT_INCIDENT_DELIVERY_CONFLICT')
                    self.event_links[iid] = dict(event, incident_id=iid, **{k: document[k] for k in SCOPE})
                    document = {**document, **{k: event[k] for k in REFERENCE}}
                self.create_incident(document, principal, incident_id=iid)
                self.alert_delivery_digests[iid] = delivery_digest
            elif not same_owner(existing, principal):
                if not version_matches:
                    raise IncidentError('CONTROL_BRIDGE_SCOPE_FORBIDDEN', 403)
                raise IncidentError('INCIDENT_NOT_FOUND', 404)
            elif self.alert_delivery_digests.get(iid) != delivery_digest:
                raise IncidentError('ALERT_INCIDENT_DELIVERY_CONFLICT')
        return iid

    def event_statuses(self, ids, principal):
        with self.lock:
            return {iid: dict(self.event_links[iid], business_status=self.incidents[iid]['business_status'])
                    for iid in ids if iid in self.event_links and same_owner(self.incidents[iid], principal)}

    def event_link(self, iid, principal):
        with self.lock:
            if same_owner(self.incidents.get(iid), principal):
                return deepcopy(self.event_links.get(iid))

    def get_incident(self, iid, principal):
        with self.lock:
            row = self.incidents.get(iid)
            return deepcopy(row) if same_owner(row, principal) else None

    def list_incidents(self, principal, offset=0, limit=20):
        with self.lock:
            rows = sorted([r for r in self.incidents.values() if same_owner(r, principal)], key=lambda r: (r["created_at"], r["id"]), reverse=True)
            return deepcopy(rows[offset:offset+limit])

    def _incident(self, iid, principal, allow_repair=False):
        row = self.incidents.get(iid)
        if not same_owner(row, principal):
            raise IncidentError("INCIDENT_NOT_FOUND", 404)
        if not allow_repair:
            from storage.repairs import guard_active
            guard_active(self.repair_plans.get(iid, []))
        return row

    def patch_incident(self, iid, document, revision, principal):
        with self.lock:
            row = self._incident(iid, principal)
            if row["business_status"] in {"investigating", "resolved"}:
                raise IncidentError("INCIDENT_LOCKED")
            if row["revision"] != revision:
                raise IncidentError("REVISION_CONFLICT")
            check_link(self.event_links.get(iid), document)
            row.update(deepcopy(document), revision=revision+1, business_status="open", updated_at=now())
            return deepcopy(row)

    def find_diagnosis(self, iid, key, principal):
        with self.lock:
            for run in self.runs.values():
                cfg = run["config"]
                if same_owner(run, principal) and cfg.get("task_type") == "incident" and cfg["incident_id"] == iid and cfg["request_key"] == key:
                    return {"run_id": run["run_id"], "config": deepcopy(cfg)}

    def begin_diagnosis(self, iid, run_id, execution, principal, metadata):
        with self.lock:
            row = self._incident(iid, principal)
            old = self.find_diagnosis(iid, execution["request_key"], principal)
            if old:
                if old["config"]["execution"] != execution:
                    raise IncidentError("REQUEST_KEY_REUSED")
                return old["run_id"], False, old["config"]
            if row["business_status"] in {"investigating", "resolved"}:
                raise IncidentError("INCIDENT_LOCKED")
            followup = execution.get('followup')
            check_event_run(self.event_links.get(iid), metadata, row['revision'])
            parent = self.get(followup['parent_run_id'], principal) if followup else None
            from incidents.followups import prepare_followup
            snapshot, context = prepare_followup(row, parent, execution, principal,
                metadata.get('followup_allowed_services', ()))
            metadata = {key: value for key, value in metadata.items() if key != 'followup_allowed_services'}
            cfg = {**metadata, "task_type": "incident", "incident_id": iid, "request_key": execution["request_key"],
                   "execution": deepcopy(execution), "incident_snapshot": snapshot, "memory_enabled": False}
            if context is not None:
                cfg['followup_context'] = context
            self.create(run_id, {"query": row["symptoms"], "thread_id": iid, "tenant_id": principal.tenant_id, "user_id": principal.user_id}, cfg)
            row.update(latest_run_id=run_id, revision=snapshot['revision'], business_status="investigating", updated_at=now())
            self.append(run_id, {"type": "status", "task_type": "incident", "incident_id": iid, "status": "running", "message": "诊断已接收"})
            return run_id, True, cfg

    def list_diagnoses(self, iid, principal, offset=0, limit=20):
        with self.lock:
            if self.get_incident(iid, principal) is None:
                raise IncidentError('INCIDENT_NOT_FOUND', 404)
            rows = [{'run_id': row['run_id'], 'status': row['status'], 'created_at': row['created_at'],
                'revision': row['config']['incident_snapshot']['revision'],
                'parent_run_id': row['config'].get('followup_context', {}).get('parent_run_id'),
                'round': row['config'].get('followup_context', {}).get('round'),
                'summary': (row.get('result') or {}).get('run_summary')}
                for row in self.runs.values() if same_owner(row, principal)
                and row.get('config', {}).get('incident_id') == iid]
            rows.sort(key=lambda row: (row['created_at'], row['run_id']), reverse=True)
            from incidents.followups import run_history
            return run_history(rows, offset, limit)

    def confirm_incident(self, iid, payload, principal):
        with self.lock:
            row = self._incident(iid, principal)
            old = next((r for r in self.cases.values() if r["incident_id"] == iid), None)
            if old:
                if old["request_key"] == payload["request_key"] and old["document"]["confirmation"] == payload:
                    return {"case_id": old["id"], "incident_id": iid, "business_status": "resolved", "replayed": True}
                raise IncidentError("ALREADY_CONFIRMED")
            if row["business_status"] == "investigating":
                raise IncidentError("INCIDENT_LOCKED")
            if row["revision"] != payload["revision"] or row["latest_run_id"] != payload["run_id"]:
                raise IncidentError("REVISION_OR_RUN_CONFLICT")
            run = self.get(payload["run_id"], principal)
            if not run or run["status"] not in {"completed", "partial"} or run["config"]["incident_snapshot"]["revision"] != row["revision"]:
                raise IncidentError("RUN_NOT_CONFIRMABLE")
            cid = str(uuid4())
            self.cases[cid] = {"id": cid, "incident_id": iid, "tenant_id": principal.tenant_id, "user_id": principal.user_id,
                "document": {"incident": deepcopy(row), "confirmation": deepcopy(payload)}, "request_key": payload["request_key"],
                "confirmed_at": now(), "validity": "active", "revision": 1, "confirmation_source": "operator_manual"}
            row.update(business_status="resolved", updated_at=now())
            return {"case_id": cid, "incident_id": iid, "business_status": "resolved", "replayed": False}

    def confirmed_cases(self, principal):
        with self.lock:
            return deepcopy([r for r in self.cases.values() if same_owner(r, principal) and r["validity"] == "active"][-40:][::-1])
