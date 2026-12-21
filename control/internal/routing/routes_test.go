package routing

import (
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestRejectAmbiguousRoutes(t *testing.T) {
	file := filepath.Join(t.TempDir(), "routes.json")
	t.Setenv("OPSPILOT_ROUTES_FILE", file)
	t.Setenv("OPSPILOT_CONTROL_DSN", "test")
	t.Setenv("OPSPILOT_BRIDGE_URL", "http://127.0.0.1:8888")
	for _, prefix := range []string{"A_", "B_"} {
		for _, suffix := range []string{"ALERT", "ALERT_READ", "BRIDGE", "DEPLOYMENT", "DEPLOYMENT_READ", "RETRY"} {
			t.Setenv(prefix+suffix+"_TOKEN", strings.Repeat(prefix+suffix, 12))
		}
	}
	a := `{"tenant_id":"tenant","owner":"alice","source":"test","service":"worker","environment":"staging","label_service":"worker","label_environment":"test","rules":["Down"],"version":"1","prefix":"A_"}`
	b := strings.ReplaceAll(strings.ReplaceAll(a, "A_", "B_"), "worker", "api")
	write := func(other string) {
		if err := os.WriteFile(file, []byte(`{"routes":[`+a+","+other+"]}"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	write(a)
	if _, err := Load(); err == nil {
		t.Fatal("accepted duplicate scope")
	}
	write(b)
	if _, err := Load(); err != nil {
		t.Fatal(err)
	}
	t.Setenv("B_ALERT_TOKEN", os.Getenv("A_ALERT_TOKEN"))
	if _, err := Load(); err == nil {
		t.Fatal("accepted ambiguous credentials")
	}
}
