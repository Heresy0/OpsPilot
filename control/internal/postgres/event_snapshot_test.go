package postgres

import (
	"fmt"
	"testing"
	"time"

	"opspilot/control/internal/intake"
)

func TestEventSnapshot(t *testing.T) {
	s, c := eventFixture(t)
	ctx := t.Context()
	h := testEventServer(c, s)
	var inputs []intake.Alert
	for i := range 25 {
		a := signalAlert(fmt.Sprint(i))
		a.StartsAt = a.StartsAt.Add(time.Duration(i))
		inputs = append(inputs, a)
	}
	inputs[24].Severity = "high"
	inputs[23].Name = "Errors"
	saveSignals(t, s, c, inputs...)
	job, err := s.Claim(ctx, c.Scope, time.Minute)
	if err != nil || job == nil {
		t.Fatal(job, err)
	}
	url := "events/" + job.EventID + "/snapshot" + eventParams
	eventRequest(t, h, "GET", url, "read", "", 422, nil)
	eventRequest(t, h, "GET", url+"&incident_id="+newID(), "read", "", 404, nil)
	url += "&incident_id=" + job.ID
	eventRequest(t, h, "GET", url, "write", "", 401, nil)
	eventRequest(t, h, "GET", url, "read", "", 409, nil)
	if err = s.Complete(ctx, job.ID, job.LeaseToken); err != nil {
		t.Fatal(err)
	}
	var snapshot diagnosisSnapshot
	eventRequest(t, h, "GET", url, "read", "", 200, &snapshot)
	if snapshot.Revision != 26 || snapshot.Source != c.Scope.Source || snapshot.Owner != c.Owner || snapshot.Tenant != c.Tenant ||
		len(snapshot.Members) != 20 || snapshot.Omitted != 5 || len(snapshot.Rules) != 2 || snapshot.Rules[0].Active != 24 ||
		snapshot.Members[0].ID != snapshot.Primary || snapshot.Members[1].Fingerprint != "24" || snapshot.Members[2].Name != "Errors" ||
		!snapshot.First.Equal(inputs[0].StartsAt) || !snapshot.Last.Equal(inputs[24].StartsAt) {
		t.Fatal(snapshot)
	}
	changed := inputs[22]
	changed.Severity = "critical"
	saveSignals(t, s, c, changed, inputs[22], recovery(inputs[0]))
	eventRequest(t, h, "GET", url, "read", "", 200, &snapshot)
	if snapshot.Revision != 29 || snapshot.Members[0].Status != "resolved" || snapshot.Active != 24 || snapshot.Rules[0].Active != 23 ||
		len(snapshot.Rules[0].Severities) != 3 || !snapshot.Last.Equal(*recovery(inputs[0]).EndsAt) {
		t.Fatal(snapshot)
	}
}
