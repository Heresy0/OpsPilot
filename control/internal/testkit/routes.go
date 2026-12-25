// Package testkit 提供各包测试共用的路由、告警策略和 HTTP 请求工具。
package testkit

import (
	"net/http"
	"net/http/httptest"
	"strings"

	"opspilot/control/internal/routing"
)

func Route() routing.Route {
	return routing.Route{
		BridgeURL: "https://bridge.example.invalid", BridgeToken: "bridge-test",
		AlertToken: "alert-test", DeployToken: "deploy-test", ReadToken: "read-test",
		LabelService: "routed-index-worker", LabelEnv: "tokyo", AlertName: "IndexingWorkerUnavailable",
		Scope: routing.Scope{Source: "tokyo-test", Service: "sopilot-tokyo", Environment: "production", Version: "v1"},
	}
}

func Perform(handler http.Handler, method, path, token, body string) *httptest.ResponseRecorder {
	out := httptest.NewRecorder()
	req := httptest.NewRequest(method, path, strings.NewReader(body))
	req.Header.Set("Authorization", "Bearer "+token)
	handler.ServeHTTP(out, req)
	return out
}

const ValidRules = `{"routes":[{"source":"monitor","service":"search","environment":"staging","policies":[
{"policy":"indexing","revision":1,"rules":["Backlog","Errors"],"window_seconds":30,"ticket_mode":"threshold","min_active_instances":2,"on_expiry":"ticket_if_active"},
{"policy":"disk","revision":1,"rules":["Disk"],"window_seconds":30,"ticket_mode":"record_only"}]}]}`

func EventRoute() routing.Route {
	return routing.Route{
		Tenant:               "demo",
		Owner:                "worker",
		Scope:                routing.Scope{Source: "monitor", Service: "search", Environment: "staging", Version: "v1"},
		AlertName:            "Backlog",
		AdditionalAlertNames: map[string]struct{}{"Errors": {}, "Disk": {}, "Single": {}},
	}
}
