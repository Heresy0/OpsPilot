package main

import (
	"fmt"
	"net/url"
	"os"
	"regexp"
	"strings"
	"unicode"
	"unicode/utf8"
)

var scopeName = regexp.MustCompile(`^[A-Za-z0-9_-]{1,80}$`)
var releaseID = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}$`)

type config struct {
	address, dsn, bridgeURL, bridgeToken      string
	alertToken, deployToken, readToken        string
	alertReadToken, retryToken, tenant, owner string
	labelService, labelEnv, alertName         string
	labelJobs                                 map[string]struct{}
	additionalAlertNames                      map[string]struct{}
	scope                                     Scope
}

func validText(value string, limit int) bool {
	if value == "" || strings.TrimSpace(value) != value || utf8.RuneCountInString(value) > limit {
		return false
	}
	return strings.IndexFunc(value, unicode.IsControl) == -1
}

func loadConfig() (config, error) {
	return parseConfig(os.Getenv)
}
func parseConfig(get func(string) string) (config, error) {
	cfg := config{
		address:        get("OPSPILOT_CONTROL_ADDR"),
		dsn:            get("OPSPILOT_CONTROL_DSN"),
		bridgeURL:      get("OPSPILOT_BRIDGE_URL"),
		bridgeToken:    get("OPSPILOT_BRIDGE_TOKEN"),
		alertToken:     get("OPSPILOT_ALERT_TOKEN"),
		retryToken:     get("OPSPILOT_RETRY_TOKEN"),
		alertReadToken: get("OPSPILOT_ALERT_READ_TOKEN"),
		deployToken:    get("OPSPILOT_DEPLOYMENT_TOKEN"),
		readToken:      get("OPSPILOT_DEPLOYMENT_READ_TOKEN"),
		labelService:   get("OPSPILOT_ALERT_LABEL_SERVICE"),
		labelEnv:       get("OPSPILOT_ALERT_LABEL_ENVIRONMENT"),
		alertName:      get("OPSPILOT_ALERT_NAME"),
		scope: Scope{
			Source:      get("OPSPILOT_SOURCE_ID"),
			Service:     get("OPSPILOT_SERVICE"),
			Environment: get("OPSPILOT_ENVIRONMENT"),
			Version:     get("OPSPILOT_SERVICE_VERSION"),
		},
	}
	if cfg.address == "" {
		cfg.address = "127.0.0.1:8090"
	}
	if cfg.dsn == "" {
		return config{}, fmt.Errorf("OPSPILOT_CONTROL_DSN is required")
	}
	base, err := url.Parse(cfg.bridgeURL)
	if err != nil || base.Hostname() == "" || (base.Scheme != "http" && base.Scheme != "https") ||
		base.User != nil || (base.Path != "" && base.Path != "/") || base.ForceQuery ||
		base.RawQuery != "" || base.Fragment != "" {
		return config{}, fmt.Errorf("OPSPILOT_BRIDGE_URL must be an HTTP(S) origin")
	}
	cfg.bridgeURL = strings.TrimSuffix(cfg.bridgeURL, "/")
	type credential struct{ name, value string }
	tokens := []credential{
		{"OPSPILOT_BRIDGE_TOKEN", cfg.bridgeToken},
		{"OPSPILOT_ALERT_TOKEN", cfg.alertToken},
		{"OPSPILOT_DEPLOYMENT_TOKEN", cfg.deployToken},
		{"OPSPILOT_DEPLOYMENT_READ_TOKEN", cfg.readToken},
	}
	if cfg.alertReadToken != "" {
		tokens = append(tokens, credential{"OPSPILOT_ALERT_READ_TOKEN", cfg.alertReadToken})
	}
	if cfg.retryToken != "" {
		tokens = append(tokens, credential{"OPSPILOT_RETRY_TOKEN", cfg.retryToken})
	}
	seen := make(map[string]bool, len(tokens))
	for _, token := range tokens {
		if len(token.value) < 32 || len(token.value) > 512 ||
			strings.ContainsAny(token.value, " \t\r\n") || seen[token.value] {
			return config{}, fmt.Errorf("%s must be a distinct Bearer token of 32–512 characters", token.name)
		}
		seen[token.value] = true
	}
	if !scopeName.MatchString(cfg.scope.Source) || !scopeName.MatchString(cfg.scope.Service) ||
		(cfg.scope.Environment != "production" && cfg.scope.Environment != "staging") ||
		!validText(cfg.scope.Version, 40) {
		return config{}, fmt.Errorf("invalid OPSPILOT_SOURCE_ID, OPSPILOT_SERVICE, OPSPILOT_ENVIRONMENT or OPSPILOT_SERVICE_VERSION")
	}
	if !validText(cfg.labelService, 80) || !validText(cfg.labelEnv, 80) || !scopeName.MatchString(cfg.alertName) {
		return config{}, fmt.Errorf("invalid OPSPILOT_ALERT_LABEL_SERVICE, OPSPILOT_ALERT_LABEL_ENVIRONMENT or OPSPILOT_ALERT_NAME")
	}
	if names := get("OPSPILOT_ADDITIONAL_ALERT_NAMES"); names != "" {
		cfg.additionalAlertNames = make(map[string]struct{})
		for _, item := range strings.Split(names, ",") {
			name := strings.Trim(item, " \t")
			if !scopeName.MatchString(name) {
				return config{}, fmt.Errorf("invalid OPSPILOT_ADDITIONAL_ALERT_NAMES")
			}
			cfg.additionalAlertNames[name] = struct{}{}
		}
	}
	if allowed := get("OPSPILOT_ALERT_LABEL_JOBS"); allowed != "" {
		cfg.labelJobs = make(map[string]struct{})
		for _, item := range strings.Split(allowed, ",") {
			job := strings.Trim(item, " \t")
			if !validText(job, 80) {
				return config{}, fmt.Errorf("OPSPILOT_ALERT_LABEL_JOBS must contain comma-separated job labels")
			}
			cfg.labelJobs[job] = struct{}{}
		}
	}
	return cfg, nil
}

func (cfg config) matchesAlert(labels map[string]string) bool {
	_, additional := cfg.additionalAlertNames[labels["alertname"]]
	if (labels["alertname"] != cfg.alertName && !additional) || labels["environment"] != cfg.labelEnv {
		return false
	}
	if service, present := labels["service"]; present {
		return service == cfg.labelService
	}
	_, allowed := cfg.labelJobs[labels["job"]]
	return allowed
}
