package postgres

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"

	"opspilot/control/internal/dispatch"
	"opspilot/control/internal/intake"
	"opspilot/control/internal/routing"
)

type deliverySample struct {
	IncidentID string `json:"incident_id"`
	Request    json.RawMessage
	Receipt    json.RawMessage
}

func readV12(t *testing.T, name string, dst any) {
	t.Helper()
	raw, err := os.ReadFile("../../../fixtures/v12/" + name + ".json")
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(raw, dst); err != nil {
		t.Fatal(err)
	}
}

func TestDeliverySamples(t *testing.T) {
	var samples struct{ Legacy, Event deliverySample }
	readV12(t, "contracts", &samples)
	var old dispatch.Payload
	if err := json.Unmarshal(samples.Legacy.Request, &old); err != nil {
		t.Fatal(err)
	}
	var event dispatch.Payload
	if err := json.Unmarshal(samples.Event.Request, &event); err != nil {
		t.Fatal(err)
	}
	if event.EventID == "" || event.EventRevision != 2 || event.TicketReason != "threshold" {
		t.Fatalf("bad event reference: %+v", event)
	}
	for _, pair := range []struct {
		sample  deliverySample
		payload any
	}{{samples.Legacy, old}, {samples.Event, event}} {
		var actual, expected map[string]any
		raw, err := json.Marshal(pair.payload)
		if err != nil || json.Unmarshal(raw, &actual) != nil || json.Unmarshal(pair.sample.Request, &expected) != nil || !reflect.DeepEqual(actual, expected) {
			t.Fatalf("unexpected wire fields: %s != %s", raw, pair.sample.Request)
		}
	}
	verifyDelivery(t, dispatch.Job{ID: samples.Event.IncidentID, Scope: routing.Scope{Service: event.Service, Environment: event.Environment, Version: event.ServiceVersion},
		EventReference: event.EventReference, Alert: intake.Alert{Name: event.AlertName, Fingerprint: event.Fingerprint, StartsAt: event.StartsAt, Severity: event.Severity}}, samples.Event)
	verifyDelivery(t, dispatch.Job{ID: samples.Legacy.IncidentID, Scope: routing.Scope{Service: old.Service, Environment: old.Environment, Version: old.ServiceVersion},
		Alert: intake.Alert{Name: old.AlertName, Fingerprint: old.Fingerprint, StartsAt: old.StartsAt, Severity: old.Severity}}, samples.Legacy)
}

func verifyDelivery(t *testing.T, job dispatch.Job, sample deliverySample) {
	t.Helper()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var got, want map[string]any
		if r.Method != "PUT" || r.URL.Path != "/internal/v1/alert-incidents/"+sample.IncidentID ||
			json.NewDecoder(r.Body).Decode(&got) != nil || json.Unmarshal(sample.Request, &want) != nil || !reflect.DeepEqual(got, want) {
			t.Errorf("unexpected delivery: %s %v", r.URL.Path, got)
		}
		w.Write(sample.Receipt)
	}))
	defer server.Close()
	client := dispatch.NewClient(routing.Route{BridgeURL: server.URL})
	if reason, _ := client.Deliver(t.Context(), job); reason != "" {
		t.Fatal(reason)
	}
}

// The production SQL uses a schema-qualified name. Never drop or reset the
// schema of the configured test database to simulate a previous release.
func migrationPool(t *testing.T) *pgxpool.Pool {
	t.Helper()
	dsn := os.Getenv("OPSPILOT_CONTROL_TEST_DSN")
	if dsn == "" {
		t.Skip("requires isolated PostgreSQL")
	}
	cfg, err := pgxpool.ParseConfig(dsn)
	if err != nil || !strings.HasSuffix(cfg.ConnConfig.Database, "_test") {
		t.Fatal("requires *_test database")
	}
	admin, err := pgxpool.NewWithConfig(t.Context(), cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(admin.Close)
	name := "migration_" + strings.ToLower(rand.Text()) + "_test"
	if _, err := admin.Exec(t.Context(), "CREATE DATABASE "+name); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		if _, err := admin.Exec(ctx, "DROP DATABASE "+name); err != nil {
			t.Error(err)
		}
	})
	target := cfg.Copy()
	target.ConnConfig.Database = name
	pool, err := pgxpool.NewWithConfig(t.Context(), target)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(pool.Close)
	return pool
}

func TestControlMigrations(t *testing.T) {
	for version := 0; version <= 2; version++ {
		t.Run(fmt.Sprint(version), func(t *testing.T) {
			ctx, pool := t.Context(), migrationPool(t)
			exec := func(query string, args ...any) {
				t.Helper()
				if _, err := pool.Exec(ctx, query, args...); err != nil {
					t.Fatal(err)
				}
			}
			checkVersion := func(want int) {
				t.Helper()
				var maxVersion, count int
				err := pool.QueryRow(ctx, "SELECT max(version),count(*) FROM opspilot_control.schema_versions").Scan(&maxVersion, &count)
				if err != nil || maxVersion != want || count != want {
					t.Fatalf("versions: %d/%d %v", maxVersion, count, err)
				}
			}
			var samples struct{ Legacy deliverySample }
			readV12(t, "contracts", &samples)
			var inputs struct {
				Legacy []struct{ ID, State, Fingerprint string }
			}
			readV12(t, "inputs", &inputs)
			scope := routing.Scope{Source: "qa-index", Service: "indexing", Environment: "staging", Version: "v1"}
			store := Store{pool: pool}
			if version > 0 {
				exec(postgresSchema)
				if version == 2 {
					exec(upgradeV2)
				}
				for _, row := range inputs.Legacy {
					exec(`WITH a AS (INSERT INTO opspilot_control.alerts
                        (source,service,environment,version,fingerprint,name,severity,status,starts_at,starts_at_ns)
                        VALUES ('qa-index','indexing','staging','v1',$1,'IndexingWorkerUnavailable','medium',
                            'firing','2026-12-20 10:05:00.123456Z',789) RETURNING id,name,severity)
                        INSERT INTO opspilot_control.incident_jobs(id,alert_id,trigger_name,trigger_severity,state,attempt,lease_token,lease_expires_at,available_at)
                        SELECT $2,id,name,severity,$3,CASE WHEN $3='pending' THEN 0 ELSE 1 END,
                            CASE WHEN $3='running' THEN gen_random_uuid() END,
                            CASE WHEN $3='running' THEN now()-interval '1 minute' END, now()-interval '1 minute' FROM a`, row.Fingerprint, row.ID, row.State)
				}
				// Fail near the end of v3, including after v2 on a v1 database.
				exec("CREATE TABLE opspilot_control.event_timeline (conflict int)")
				if err := bootstrapStore(ctx, pool); err == nil {
					t.Fatal("expected migration failure")
				}
				checkVersion(version)
				var rolledBack bool
				if err := pool.QueryRow(ctx, "SELECT to_regclass('opspilot_control.events') IS NULL").Scan(&rolledBack); err != nil || !rolledBack {
					t.Fatal("partial DDL", err)
				}
				exec("DROP TABLE opspilot_control.event_timeline")
			}
			for range 2 {
				if err := bootstrapStore(ctx, pool); err != nil {
					t.Fatal(err)
				}
				checkVersion(3)
			}
			if version > 0 {
				for _, row := range inputs.Legacy {
					var ok bool
					if err := pool.QueryRow(ctx, `SELECT state=$2 AND event_id IS NULL AND event_revision IS NULL AND ticket_reason IS NULL
                        FROM opspilot_control.incident_jobs WHERE id=$1`, row.ID, row.State).Scan(&ok); err != nil || !ok {
						t.Fatal(row, err)
					}
				}
				for range 2 {
					job, err := store.Claim(ctx, scope, time.Minute)
					if err != nil || job == nil {
						t.Fatal("missing historical job", err)
					}
					if job.ID == samples.Legacy.IncidentID && job.Attempt == 2 {
						verifyDelivery(t, *job, samples.Legacy)
					} else if job.ID != inputs.Legacy[1].ID || job.Attempt != 1 {
						t.Fatalf("unexpected retry: %+v", job)
					}
					if err := store.Complete(ctx, job.ID, job.LeaseToken); err != nil {
						t.Fatal(err)
					}
				}
				requireNoPostgresJob(t, ctx, &store, scope)
			}
			exec("INSERT INTO opspilot_control.schema_versions VALUES (4)")
			if err := bootstrapStore(ctx, pool); !errors.Is(err, ErrSchemaVersion) {
				t.Fatal("future schema accepted", err)
			}
			exec("DELETE FROM opspilot_control.schema_versions WHERE version IN (2,4)")
			if err := bootstrapStore(ctx, pool); !errors.Is(err, ErrSchemaVersion) {
				t.Fatal("incomplete migration history accepted", err)
			}
		})
	}
}

func TestEventConstraints(t *testing.T) {
	ctx, pool := t.Context(), migrationPool(t)
	if err := bootstrapStore(ctx, pool); err != nil {
		t.Fatal(err)
	}
	check := func(code, query string) {
		t.Helper()
		_, err := pool.Exec(ctx, query)
		var pg *pgconn.PgError
		if code == "" && err == nil {
			return
		}
		if !errors.As(err, &pg) || pg.Code != code {
			t.Fatalf("expected %q, got %v: %s", code, err, query)
		}
	}
	check("", `INSERT INTO opspilot_control.route_owners VALUES ('qa','index','staging','team','alice');
        INSERT INTO opspilot_control.alerts(source,service,environment,version,fingerprint,name,severity,status,starts_at,starts_at_ns)
        SELECT 'qa','index','staging',CASE WHEN fp='D' THEN 'v2' ELSE 'v1' END,fp,'Backlog','medium','firing',now(),0
        FROM unnest(ARRAY['A','B','C','D']) fp`)
	const createEvent = `INSERT INTO opspilot_control.events(tenant_id,owner_id,source,service,environment,service_version,
        policy,policy_revision,policy_snapshot,primary_alert_id,status,severity,peak_severity,active_count,total_count,accept_until)
        SELECT 'team','alice','qa','index','staging','v1','indexing',1,'{}',id,'firing','medium','medium',1,1,now()+interval '5 minutes'
        FROM opspilot_control.alerts WHERE fingerprint='%s';`
	const member = `INSERT INTO opspilot_control.event_alerts(event_id,alert_id,join_reason,trigger_name,trigger_severity)
        SELECT e.id,a.id,'policy_match',a.name,a.severity FROM opspilot_control.alerts a
        CROSS JOIN opspilot_control.events e WHERE e.sealed_at IS NULL AND a.fingerprint='%s';`
	check("23503", fmt.Sprintf(createEvent, "A")) // primary missing
	check("23514", strings.Replace(fmt.Sprintf(createEvent, "A"), "alice", "bob", 1))
	check("", fmt.Sprintf(createEvent+member+member, "A", "A", "B"))
	check("", "UPDATE opspilot_control.events SET active_count=2,total_count=2,revision=2")
	check("23514", fmt.Sprintf(member, "D"))
	check("23505", fmt.Sprintf(createEvent+member, "C", "C"))
	const job = `INSERT INTO opspilot_control.incident_jobs(alert_id,trigger_name,trigger_severity,event_id,event_revision,ticket_reason)
        SELECT a.id,a.name,a.severity,e.id,2,'threshold' FROM opspilot_control.alerts a
        CROSS JOIN opspilot_control.events e WHERE e.sealed_at IS NULL AND a.fingerprint='%s'`
	check("23503", fmt.Sprintf(job, "C"))
	check("", fmt.Sprintf(job, "B"))
	check("23505", fmt.Sprintf(job, "A"))
	check("23505", `INSERT INTO opspilot_control.incident_jobs(alert_id,trigger_name,trigger_severity)
        SELECT id,name,severity FROM opspilot_control.alerts WHERE fingerprint='B'`)
	const audit = `INSERT INTO opspilot_control.event_timeline(event_id,revision,action,actor,reason,request_key,occurred_at)
        SELECT id,3,'sealed','alice','manual','once',now() FROM opspilot_control.events`
	check("", audit)
	check("23505", audit)
	check("23514", "UPDATE opspilot_control.event_timeline SET reason='changed'")
	check("23514", "DELETE FROM opspilot_control.event_timeline")
	check("", "UPDATE opspilot_control.events SET sealed_at=now(),seal_reason='manual',revision=3")
	check("", fmt.Sprintf(createEvent+member, "C", "C"))
	check("23505", fmt.Sprintf(member, "A"))
	const receipt = `INSERT INTO opspilot_control.event_timeline(event_id,revision,action,job_id,reason,occurred_at)
        SELECT e.id,3,'ticket_delivered',j.id,'receipt_confirmed',now()
        FROM opspilot_control.events e CROSS JOIN opspilot_control.incident_jobs j WHERE e.sealed_at IS %s NULL`
	check("23514", fmt.Sprintf(receipt, ""))
	check("", fmt.Sprintf(receipt, "NOT"))
}
