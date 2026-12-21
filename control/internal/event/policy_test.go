package event

import (
	"fmt"
	"strings"
	"testing"
	"time"

	"opspilot/control/internal/routing"
	"opspilot/control/internal/testkit"
)

func TestEventPolicy(t *testing.T) {
	cfg := []routing.Route{testkit.EventRoute()}
	parse := func(file string) (Config, error) { return ReadPolicies(strings.NewReader(file), cfg) }
	set, err := parse(testkit.ValidRules)
	if err != nil {
		t.Fatal(err)
	}
	p := *set[cfg[0].Scope].Policies["Backlog"]
	for _, v := range [][2]string{{"monitor", "other"}, {"Errors", "Backlog"}, {"Disk", "Backlog"}, {"Backlog", "Foreign"}, {"disk", "indexing"}, {"30", "29"}, {"30", "901"}, {":2,", ":1,"}, {":2,", ":101,"}, {"ticket_if_active", "ignored"}, {"threshold", "record_only"}, {`"policy":`, `"owner":"user","policy":`}, {`["Disk"]`, "[]"}, {"revision\":1", "revision\":0"}, {"record_only", "immediate2"}} {
		if _, err := parse(strings.Replace(testkit.ValidRules, v[0], v[1], 1)); err == nil {
			t.Errorf("accepted %v", v)
		}
	}
	for _, test := range []struct {
		level   string
		active  int
		expired bool
		want    string
	}{
		{"critical", 1, false, "critical"}, {"high", 1, false, "high"}, {"unknown", 1, false, "unknown"}, {"low", 1, false, ""}, {"medium", 2, false, "threshold"}, {"medium", 1, true, "expiry"}, {"medium", 0, true, ""},
	} {
		if got := p.Ticket(test.level, test.active, test.expired); got != test.want {
			t.Errorf("%v => %s", test, got)
		}
	}
	first := time.Unix(1, 999)
	if !p.Accepts(first.Add(30*time.Second), first, first) || p.Accepts(first.Add(-30*time.Second-1), first, first) {
		t.Fatal("source window")
	}

	p.Mode = "immediate"
	if p.Ticket("medium", 1, false) != "immediate" {
		t.Fatal("immediate")
	}
	p.Mode = "record_only"
	if p.Ticket("medium", 20, false) != "" || p.Ticket("unknown", 1, false) != "unknown" {
		t.Fatal("record_only")
	}
	t.Setenv("OPSPILOT_EVENT_MODE", "off")
	t.Setenv("OPSPILOT_EVENT_RULES_FILE", "nonexistent")
	if rules, err := Load(cfg); err != nil || len(rules) != 0 {
		t.Fatal("off requires no policy file")
	}
	t.Setenv("OPSPILOT_EVENT_MODE", "active")
	if _, err := Load(cfg); err == nil {
		t.Fatal("missing rules accepted")
	}
}

// The detail and snapshot consumers both accept up to 64 rules per policy,
// including when Redis is disabled and the route has additional independent rules.
func TestEventPolicyRuleLimit(t *testing.T) {
	cfg := testkit.EventRoute()
	rules := make([]string, 0, routing.MaxRules+1)
	for i := 0; i <= routing.MaxRules; i++ {
		name := fmt.Sprintf("signal%d", i)
		cfg.AdditionalAlertNames[name] = struct{}{}
		rules = append(rules, fmt.Sprintf("%q", name))
	}
	for _, n := range []int{routing.MaxRules, routing.MaxRules + 1} {
		file := strings.Replace(testkit.ValidRules, `"Backlog","Errors"`, strings.Join(rules[:n], ","), 1)
		_, err := ReadPolicies(strings.NewReader(file), []routing.Route{cfg})
		if (err == nil) != (n == routing.MaxRules) {
			t.Fatalf("rule count %d: %v", n, err)
		}
	}
}
