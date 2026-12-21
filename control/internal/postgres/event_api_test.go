package postgres

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"

	"opspilot/control/internal/dispatch"
	"opspilot/control/internal/event"
	"opspilot/control/internal/httpapi"
	"opspilot/control/internal/intake"
	"opspilot/control/internal/routing"
)

const eventParams = "?source=monitor&service=search&environment=staging"

func testEventServer(c routing.Route, s *Store) http.Handler {
	c.AlertReadToken = "read"
	c.RetryToken = "write"
	return httpapi.New([]routing.Route{c}, s, nil)
}

func eventRequest(t *testing.T, h http.Handler, method, path, token, body string, status int, dest any) {
	t.Helper()
	req := httptest.NewRequest(method, "/internal/v1/"+path, strings.NewReader(body))
	req.Header.Set("Authorization", "Bearer "+token)
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, req)
	if w.Code != status {
		t.Fatalf("%s %s: got %d, want %d: %s", method, path, w.Code, status, w.Body.String())
	}
	if dest != nil {
		if err := json.Unmarshal(w.Body.Bytes(), dest); err != nil {
			t.Fatal(err)
		}
	}
}

func TestEventAPIAndDelivery(t *testing.T) {
	s, c := eventFixture(t)
	h := testEventServer(c, s)
	ctx := t.Context()
	a, b := signalAlert("a"), signalAlert("b")
	b.Name = "Errors"
	saveSignals(t, s, c, a, b)
	var page eventPage[eventSummary, string]
	eventRequest(t, h, "GET", "events"+eventParams+"&severity=medium&status=firing", "read", "", 200, &page)
	if len(page.Items) != 1 || page.Items[0].JobID == nil || page.Items[0].IncidentID != nil || page.Items[0].Dispatch != "pending" {
		t.Fatal(page)
	}
	id := page.Items[0].ID
	base := "events/" + id
	var detail eventDetail
	eventRequest(t, h, "GET", base+eventParams, "read", "", 200, &detail)
	if detail.Trigger == nil || detail.Primary == *detail.Trigger || *detail.TicketRevision != 2 || detail.Snapshot.Minimum != 2 {
		t.Fatal(detail)
	}
	var members eventPage[eventMember, string]
	eventRequest(t, h, "GET", base+"/alerts"+eventParams, "read", "", 200, &members)
	if len(members.Items) != 2 || !members.Items[0].Starts.Equal(a.StartsAt) {
		t.Fatal(members)
	}
	for _, url := range []string{"events/bad" + eventParams, "events" + eventParams + "&unknown=true", "events" + eventParams + "&service=other", "events" + eventParams + "&start=bad", base + "/alerts" + eventParams + "&status=firing"} {
		eventRequest(t, h, "GET", url, "read", "", 422, nil)
	}
	eventRequest(t, h, "GET", base+eventParams, "write", "", 401, nil)
	eventRequest(t, h, "GET", base+strings.Replace(eventParams, "search", "another", 1), "read", "", 403, nil)
	eventRequest(t, h, "GET", "events/"+newID()+eventParams, "read", "", 404, nil)
	foreign := c
	foreign.Tenant = "other"
	eventRequest(t, testEventServer(foreign, s), "GET", base+"/alerts"+eventParams, "read", "", 404, nil)
	first, err := s.Claim(ctx, c.Scope, time.Minute)
	if err != nil || first == nil || first.EventRevision != 2 || first.TicketReason != "threshold" || first.EventID != id || first.Alert.Fingerprint != "b" {
		t.Fatal(first, err)
	}
	b.Severity = "critical"
	saveSignals(t, s, c, b, recovery(b))
	if err = s.Fail(ctx, first.ID, first.LeaseToken, "BRIDGE_ID_CONFLICT", nil); err != nil {
		t.Fatal(err)
	}
	items, err := s.ListAlerts(ctx, c.Scope, intake.Filter{Dispatch: "failed"})
	if err != nil || len(items.Items) != 2 || items.Items[0].IncidentID != nil || *items.Items[0].EventID != id {
		t.Fatal(items, err)
	}
	path := "alerts/" + detail.Primary + "/retry"
	reason := `{"actor":"worker","reason":"已核查"}`
	eventRequest(t, h, "POST", path, "write", reason, 202, nil)
	eventRequest(t, h, "POST", path, "write", reason, 409, nil)
	replay, err := s.Claim(ctx, c.Scope, time.Minute)
	if err != nil || replay == nil || replay.ID != first.ID || replay.Alert != first.Alert || replay.EventReference != first.EventReference {
		t.Fatal(replay, err)
	}
	if err = s.Complete(ctx, replay.ID, first.LeaseToken); !errors.Is(err, dispatch.ErrLeaseLost) {
		t.Fatal("stale receipt accepted", err)
	}
	if err = s.Complete(ctx, replay.ID, replay.LeaseToken); err != nil {
		t.Fatal(err)
	}
	var filter intake.Filter
	if err = filter.Incident.Scan(first.ID); err != nil {
		t.Fatal(err)
	}
	items, err = s.ListAlerts(ctx, c.Scope, filter)
	if err != nil || len(items.Items) != 2 {
		t.Fatal(items, err)
	}
	for _, item := range items.Items {
		if item.Dispatch != "completed" || *item.IncidentID != first.ID || *item.TicketReason != "threshold" {
			t.Fatal(item)
		}
		if item.TicketMode == nil || *item.TicketMode != "threshold" || item.Minimum == nil || *item.Minimum != 2 ||
			item.ActiveCount == nil || *item.ActiveCount != 1 {
			t.Fatalf("missing event policy or active count: %+v", item)
		}
	}
	var log eventPage[eventEntry, int64]
	eventRequest(t, h, "GET", base+"/timeline"+eventParams, "read", "", 200, &log)
	if len(log.Items) != 8 || log.Items[5].Action != "ticket_failed" || log.Items[6].Action != "ticket_retried" || log.Items[7].Action != "ticket_delivered" || log.Items[7].Revision != 7 {
		t.Fatal(log)
	}
}

func TestEventOperatorIdempotency(t *testing.T) {
	s, c := eventFixture(t)
	h := testEventServer(c, s)
	a := signalAlert("a")
	a.Name = "Disk"
	saveSignals(t, s, c, a)
	var id string
	if err := s.pool.QueryRow(t.Context(), "SELECT id::text FROM opspilot_control.events").Scan(&id); err != nil {
		t.Fatal(err)
	}
	path := "events/" + id + "/seal" + eventParams
	body := `{"actor":"worker","reason":"不同故障","request_key":"stop","expected_revision":1,"misgrouped":true}`
	eventRequest(t, h, "POST", path, "read", body, 401, nil)
	eventRequest(t, h, "POST", path, "write", strings.Replace(body, "worker", "other", 1), 403, nil)
	eventRequest(t, h, "POST", path, "write", strings.Replace(body, "stop", "", 1), 422, nil)
	eventRequest(t, h, "POST", path, "write", body, 200, nil)
	eventRequest(t, h, "POST", path, "write", strings.Replace(body, "true", "false", 1), 409, nil)
	saveSignals(t, s, c, recovery(a))
	var response event.Result
	eventRequest(t, h, "POST", path, "write", body, 200, &response)
	if !response.Replayed || response.Revision != 2 || response.Job != nil {
		t.Fatal(response)
	}
	ticket := "events/" + id + "/ticket" + eventParams
	req := `{"actor":"worker","reason":"补建复盘工单","request_key":"review","expected_revision":3}`
	eventRequest(t, h, "POST", ticket, "write", req, 202, &response)
	if response.Replayed || !response.Created || response.Job == nil {
		t.Fatal(response)
	}
	job := *response.Job
	eventRequest(t, h, "POST", ticket, "write", req, 200, &response)
	if !response.Replayed || *response.Job != job {
		t.Fatal(response)
	}
	for _, change := range []string{strings.Replace(req, "review", "new", 1), strings.Replace(req, "工单", "工单2", 1), strings.Replace(req, ":3", ":4", 1)} {
		eventRequest(t, h, "POST", ticket, "write", change, 409, nil)
	}
	dbAssert(t, s, "count(*)=1 AND min(ticket_reason)='manual' AND min(event_revision)=4 FROM opspilot_control.incident_jobs")
	dbAssert(t, s, "count(*)=2 FROM opspilot_control.event_timeline WHERE actor='worker'")
	dbAssert(t, s, "status='resolved' AND seal_reason='misgrouped' FROM opspilot_control.events")
}

func TestEventTicketCompetition(t *testing.T) {
	s, c := eventFixture(t)
	ctx := t.Context()
	saveSignals(t, s, c, signalAlert("one"))
	var id string
	if err := s.pool.QueryRow(ctx, "SELECT id::text FROM opspilot_control.events").Scan(&id); err != nil {
		t.Fatal(err)
	}
	var wg sync.WaitGroup
	for i := range 36 {
		wg.Go(func() {
			var err error
			switch i % 3 {
			case 0:
				err = s.SaveAlerts(ctx, c.Scope, []intake.Alert{signalAlert("two")})
			case 1:
				_, err = s.MutateEvent(ctx, c, id, "ticket", event.Change{Actor: c.Owner, Revision: 1, Key: "single", Reason: "operator"})
			case 2:
				_, err = s.sweep(ctx, c.Scope)
			}
			if err != nil && !errors.Is(err, event.ErrConflict) {
				t.Error(err)
			}
		})
	}
	wg.Wait()
	dbAssert(t, s, "count(*)=1 FROM opspilot_control.incident_jobs WHERE event_id=$1", id)
	dbAssert(t, s, "active_count=2 AND total_count=2 FROM opspilot_control.events WHERE id=$1", id)
	_, err := s.MutateEvent(ctx, c, newID(), "ticket", event.Change{Actor: c.Owner, Revision: 1, Key: "single", Reason: "operator"})
	if !errors.Is(err, pgx.ErrNoRows) {
		t.Fatal(err)
	}
}

func TestExpiredEventTicketCompetition(t *testing.T) {
	s, c := eventFixture(t)
	ctx := t.Context()
	a := signalAlert("one")
	saveSignals(t, s, c, a)
	var id string
	if err := s.pool.QueryRow(ctx, "UPDATE opspilot_control.events SET opened_at=now()-interval '32 seconds',accept_until=now()-interval '2 seconds' RETURNING id::text").Scan(&id); err != nil {
		t.Fatal(err)
	}
	a.Severity = "critical"
	var wg sync.WaitGroup
	for i := range 36 {
		wg.Go(func() {
			var err error
			switch i % 3 {
			case 0:
				err = s.SaveAlerts(ctx, c.Scope, []intake.Alert{a})
			case 1:
				_, err = s.MutateEvent(ctx, c, id, "ticket", event.Change{Actor: c.Owner, Revision: 1, Key: "expired", Reason: "check"})
			case 2:
				_, err = s.sweep(ctx, c.Scope)
			}
			if err != nil && !errors.Is(err, event.ErrConflict) {
				t.Error(err)
			}
		})
	}
	wg.Wait()
	dbAssert(t, s, "count(*)=1 FROM opspilot_control.incident_jobs WHERE event_id=$1", id)
	dbAssert(t, s, "active_count=1 AND sealed_at IS NOT NULL AND peak_severity='critical' FROM opspilot_control.events WHERE id=$1", id)
	dbAssert(t, s, "count(*)=1 FROM opspilot_control.event_timeline WHERE action='ticket_requested' AND event_id=$1", id)
}

func TestEventPagination(t *testing.T) {
	s, c := eventFixture(t)
	h := testEventServer(c, s)
	var alerts []intake.Alert
	for i := range 21 {
		a := signalAlert(fmt.Sprint(i))
		alerts = append(alerts, a, recovery(a))
	}
	saveSignals(t, s, c, alerts...)
	var page eventPage[eventSummary, string]
	eventRequest(t, h, "GET", "events"+eventParams, "read", "", 200, &page)
	if page.Next == nil || len(page.Items) != 20 {
		t.Fatal(page)
	}
	ids := map[string]bool{}
	for _, item := range page.Items {
		ids[item.ID] = true
	}
	eventRequest(t, h, "GET", "events"+eventParams+"&after="+*page.Next, "read", "", 200, &page)
	if page.Next != nil || len(page.Items) != 1 || ids[page.Items[0].ID] {
		t.Fatal(page)
	}
	alerts = nil
	for i := range 22 {
		alerts = append(alerts, signalAlert("member_"+fmt.Sprint(i)))
	}
	saveSignals(t, s, c, alerts...)
	var id string
	if err := s.pool.QueryRow(t.Context(), "SELECT id::text FROM opspilot_control.events WHERE status='firing'").Scan(&id); err != nil {
		t.Fatal(err)
	}
	path := "events/" + id
	var members eventPage[eventMember, string]
	eventRequest(t, h, "GET", path+"/alerts"+eventParams, "read", "", 200, &members)
	if members.Next == nil || len(members.Items) != 20 {
		t.Fatal(members)
	}
	eventRequest(t, h, "GET", path+"/alerts"+eventParams+"&after="+*members.Next, "read", "", 200, &members)
	if members.Next != nil || len(members.Items) != 2 {
		t.Fatal(members)
	}
	var entries eventPage[eventEntry, int64]
	eventRequest(t, h, "GET", path+"/timeline"+eventParams, "read", "", 200, &entries)
	if entries.Next == nil || len(entries.Items) != 20 {
		t.Fatal(entries)
	}
	eventRequest(t, h, "GET", path+"/timeline"+eventParams+"&after="+fmt.Sprint(*entries.Next), "read", "", 200, &entries)
	if entries.Next != nil || len(entries.Items) != 3 {
		t.Fatal(entries)
	}
}
