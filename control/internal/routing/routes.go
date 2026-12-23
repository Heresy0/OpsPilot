package routing

import (
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"regexp"
	"strings"
)

type rule struct {
	Source           string   `json:"source"`
	Tenant           string   `json:"tenant_id"`
	Owner            string   `json:"owner"`
	Service          string   `json:"service"`
	Environment      string   `json:"environment"`
	Version          string   `json:"version"`
	PreviousVersions []string `json:"previous_versions"`
	Prefix           string   `json:"prefix"`
	Rules            []string `json:"rules"`
	LabelService     string   `json:"label_service"`
	LabelEnvironment string   `json:"label_environment"`
	Jobs             []string `json:"jobs"`
}

var prefixPattern = regexp.MustCompile("^[A-Z][A-Z0-9_]{0,39}_$")

// Load 优先读取指定的路由文件。只有路径为空时才从环境变量构造单条路由。
func Load() ([]Route, error) {
	path := os.Getenv("OPSPILOT_ROUTES_FILE")
	if path == "" {
		c, e := LoadSingle()
		// 把单条配置包装成长度为 1 的切片，让调用方统一按多路由处理。
		return []Route{c}, e
	}
	f, e := os.Open(path)
	if e != nil {
		return nil, e
	}
	defer f.Close()
	var doc struct {
		Routes []rule `json:"routes"`
	}
	d := json.NewDecoder(f)
	d.DisallowUnknownFields()
	// 第二次解码应当到达文件末尾，防止第一份合法 JSON 后面还拼着其他内容。
	if d.Decode(&doc) != nil || d.Decode(new(any)) != io.EOF || len(doc.Routes) == 0 || len(doc.Routes) > 64 {
		return nil, errors.New("invalid routes document")
	}
	var routes []Route
	seen := map[string]bool{}
	for i, r := range doc.Routes {
		if !prefixPattern.MatchString(r.Prefix) || !ValidName(r.Tenant) || !ValidName(r.Owner) || len(r.Rules) == 0 {
			return nil, fmt.Errorf("invalid route %d", i)
		}
		for _, name := range r.Rules {
			if !ValidName(name) {
				return nil, fmt.Errorf("invalid rule on route %d", i)
			}
		}
		for _, job := range r.Jobs {
			if strings.Contains(job, ",") || !ValidText(job, 80) {
				return nil, errors.New("invalid job label")
			}
		}
		fields := map[string]string{"SOURCE_ID": r.Source, "SERVICE": r.Service, "ENVIRONMENT": r.Environment, "SERVICE_VERSION": r.Version,
			"ALERT_LABEL_SERVICE": r.LabelService, "ALERT_LABEL_ENVIRONMENT": r.LabelEnvironment, "ALERT_NAME": r.Rules[0],
			"ADDITIONAL_ALERT_NAMES": strings.Join(r.Rules[1:], ","), "ALERT_LABEL_JOBS": strings.Join(r.Jobs, ",")}
		// Parse 通过这个回调逐项取值。路由字段来自 JSON，令牌按路由前缀读取，
		// 监听地址、控制库等公共配置仍使用原来的 OPSPILOT_ 环境变量。
		c, err := Parse(func(key string) string {
			name := strings.TrimPrefix(key, "OPSPILOT_")
			if val, ok := fields[name]; ok {
				return val
			}
			if strings.HasSuffix(name, "_TOKEN") {
				return os.Getenv(r.Prefix + name)
			}
			return os.Getenv(key)
		})
		if err != nil {
			return nil, fmt.Errorf("route %d: %w", i, err)
		}
		if c.AlertReadToken == "" {
			return nil, errors.New("route requires alert read token")
		}
		c.Tenant, c.Owner = r.Tenant, r.Owner
		// 同一来源范围、租户绑定或令牌只能指向一条路由，否则无法唯一确定告警归属。
		for _, k := range []string{"scope:" + r.Source + "/" + r.Service + "/" + r.Environment, "binding:" + r.Tenant + "/" + r.Service + "/" + r.Environment,
			"token:" + c.BridgeToken, "token:" + c.AlertToken, "token:" + c.DeployToken, "token:" + c.ReadToken, "token:" + c.AlertReadToken, "token:" + c.RetryToken} {
			if k == "token:" {
				continue
			}
			if seen[k] {
				return nil, fmt.Errorf("ambiguous scope or shared credential at route %d", i)
			}
			seen[k] = true
		}
		routes = append(routes, c)
	}
	return routes, nil
}
