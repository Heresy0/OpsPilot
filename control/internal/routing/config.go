// Package routing 加载服务登记，校验凭据和告警来源。
package routing

import (
	"fmt"
	"net/url"
	"os"
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"
)

// Scope 表示平台登记的告警来源和服务版本，实际收到的监控标签由 Route 单独匹配。
type Scope struct {
	Source, Service, Environment, Version string
}

const (
	MaxRules       = 64
	maxLabelLength = 80
	minTokenLength = 32
	maxTokenLength = 512
)

var namePattern = regexp.MustCompile(`^[A-Za-z0-9_-]{1,80}$`)

func ValidName(s string) bool { return namePattern.MatchString(s) }

// Route 是接收器运行时使用的完整路由。含凭据的字段用 json:"-" 排除在 JSON 序列化之外。
type Route struct {
	Address, BridgeURL                 string
	DSN, BridgeToken                   string `json:"-"`
	AlertToken, DeployToken, ReadToken string `json:"-"`
	AlertReadToken, RetryToken         string `json:"-"`
	Tenant, Owner                      string
	LabelService, LabelEnv, AlertName  string
	LabelJobs                          map[string]struct{}
	AdditionalAlertNames               map[string]struct{}
	Scope                              Scope
}

func ValidText(value string, limit int) bool {
	if value == "" || strings.TrimSpace(value) != value || utf8.RuneCountInString(value) > limit {
		return false
	}
	return strings.IndexFunc(value, unicode.IsControl) == -1
}

func LoadSingle() (Route, error) {
	return Parse(os.Getenv)
}

// Parse 只负责构造和校验一条路由。调用方传入取值函数，让两种配置来源共用同一套校验。
func Parse(get func(string) string) (Route, error) {
	cfg := Route{
		Address:        get("OPSPILOT_CONTROL_ADDR"),
		DSN:            get("OPSPILOT_CONTROL_DSN"),
		BridgeURL:      get("OPSPILOT_BRIDGE_URL"),
		BridgeToken:    get("OPSPILOT_BRIDGE_TOKEN"),
		AlertToken:     get("OPSPILOT_ALERT_TOKEN"),
		RetryToken:     get("OPSPILOT_RETRY_TOKEN"),
		AlertReadToken: get("OPSPILOT_ALERT_READ_TOKEN"),
		DeployToken:    get("OPSPILOT_DEPLOYMENT_TOKEN"),
		ReadToken:      get("OPSPILOT_DEPLOYMENT_READ_TOKEN"),
		LabelService:   get("OPSPILOT_ALERT_LABEL_SERVICE"),
		LabelEnv:       get("OPSPILOT_ALERT_LABEL_ENVIRONMENT"),
		AlertName:      get("OPSPILOT_ALERT_NAME"),
		Scope: Scope{
			Source:      get("OPSPILOT_SOURCE_ID"),
			Service:     get("OPSPILOT_SERVICE"),
			Environment: get("OPSPILOT_ENVIRONMENT"),
			Version:     get("OPSPILOT_SERVICE_VERSION"),
		},
	}
	if cfg.Address == "" {
		cfg.Address = "127.0.0.1:8090"
	}
	if cfg.DSN == "" {
		return Route{}, fmt.Errorf("OPSPILOT_CONTROL_DSN is required")
	}
	base, err := url.Parse(cfg.BridgeURL)
	if err != nil || base.Hostname() == "" || (base.Scheme != "http" && base.Scheme != "https") ||
		base.User != nil || (base.Path != "" && base.Path != "/") || base.ForceQuery ||
		base.RawQuery != "" || base.Fragment != "" {
		return Route{}, fmt.Errorf("OPSPILOT_BRIDGE_URL must be an HTTP(S) origin")
	}
	cfg.BridgeURL = strings.TrimSuffix(cfg.BridgeURL, "/")
	type credential struct{ name, value string }
	tokens := []credential{
		{"OPSPILOT_BRIDGE_TOKEN", cfg.BridgeToken},
		{"OPSPILOT_ALERT_TOKEN", cfg.AlertToken},
		{"OPSPILOT_DEPLOYMENT_TOKEN", cfg.DeployToken},
		{"OPSPILOT_DEPLOYMENT_READ_TOKEN", cfg.ReadToken},
	}
	if cfg.AlertReadToken != "" {
		tokens = append(tokens, credential{"OPSPILOT_ALERT_READ_TOKEN", cfg.AlertReadToken})
	}
	if cfg.RetryToken != "" {
		tokens = append(tokens, credential{"OPSPILOT_RETRY_TOKEN", cfg.RetryToken})
	}
	seen := make(map[string]bool, len(tokens))
	for _, token := range tokens {
		if len(token.value) < minTokenLength || len(token.value) > maxTokenLength ||
			strings.ContainsAny(token.value, " \t\r\n") || seen[token.value] {
			return Route{}, fmt.Errorf("%s must be a distinct Bearer token of %d–%d characters", token.name, minTokenLength, maxTokenLength)
		}
		seen[token.value] = true
	}
	if !ValidName(cfg.Scope.Source) || !ValidName(cfg.Scope.Service) ||
		(cfg.Scope.Environment != "production" && cfg.Scope.Environment != "staging") ||
		!ValidText(cfg.Scope.Version, 40) {
		return Route{}, fmt.Errorf("invalid OPSPILOT_SOURCE_ID, OPSPILOT_SERVICE, OPSPILOT_ENVIRONMENT or OPSPILOT_SERVICE_VERSION")
	}
	if !ValidText(cfg.LabelService, maxLabelLength) || !ValidText(cfg.LabelEnv, maxLabelLength) || !ValidName(cfg.AlertName) {
		return Route{}, fmt.Errorf("invalid OPSPILOT_ALERT_LABEL_SERVICE, OPSPILOT_ALERT_LABEL_ENVIRONMENT or OPSPILOT_ALERT_NAME")
	}
	if names := get("OPSPILOT_ADDITIONAL_ALERT_NAMES"); names != "" {
		cfg.AdditionalAlertNames = make(map[string]struct{})
		for _, item := range strings.Split(names, ",") {
			name := strings.Trim(item, " \t")
			if !ValidName(name) {
				return Route{}, fmt.Errorf("invalid OPSPILOT_ADDITIONAL_ALERT_NAMES")
			}
			cfg.AdditionalAlertNames[name] = struct{}{}
		}
	}
	if allowed := get("OPSPILOT_ALERT_LABEL_JOBS"); allowed != "" {
		cfg.LabelJobs = make(map[string]struct{})
		for _, item := range strings.Split(allowed, ",") {
			job := strings.Trim(item, " \t")
			if !ValidText(job, maxLabelLength) {
				return Route{}, fmt.Errorf("OPSPILOT_ALERT_LABEL_JOBS must contain comma-separated job labels")
			}
			cfg.LabelJobs[job] = struct{}{}
		}
	}
	return cfg, nil
}

// HasRule 对主规则和附加规则使用同一套匹配逻辑。
func (cfg Route) HasRule(name string) bool {
	_, additional := cfg.AdditionalAlertNames[name]
	return name == cfg.AlertName || additional
}

// MatchesAlert 仅在缺少 service 标签时才允许用 job 匹配，避免用 job 绕过明确的服务归属。
func (cfg Route) MatchesAlert(labels map[string]string) bool {
	if !cfg.HasRule(labels["alertname"]) || labels["environment"] != cfg.LabelEnv {
		return false
	}
	if service, present := labels["service"]; present {
		return service == cfg.LabelService
	}
	_, allowed := cfg.LabelJobs[labels["job"]]
	return allowed
}
