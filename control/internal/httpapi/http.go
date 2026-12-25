package httpapi

import (
	"crypto/sha256"
	"crypto/subtle"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/url"
	"strings"

	"opspilot/control/internal/routing"
)

// 在各接口完成参数格式校验后，统一核对查询范围与令牌绑定的服务。
func matchesScope(query url.Values, scope routing.Scope) bool {
	return query.Get("source") == scope.Source &&
		query.Get("service") == scope.Service &&
		query.Get("environment") == scope.Environment
}

func bearer(expected string, next http.HandlerFunc) http.HandlerFunc {
	digest := sha256.Sum256([]byte(expected))
	return func(w http.ResponseWriter, r *http.Request) {
		fields := strings.Fields(r.Header.Get("Authorization"))
		if expected != "" && len(fields) == 2 && strings.EqualFold(fields[0], "Bearer") {
			provided := sha256.Sum256([]byte(fields[1]))
			if subtle.ConstantTimeCompare(provided[:], digest[:]) == 1 {
				next(w, r)
				return
			}
		}
		w.Header().Set("WWW-Authenticate", "Bearer")
		fail(w, http.StatusUnauthorized, "SOURCE_UNAUTHORIZED")
	}
}

func decode(w http.ResponseWriter, r *http.Request, target any, limit int64, strict bool) bool {
	r.Body = http.MaxBytesReader(w, r.Body, limit)
	decoder := json.NewDecoder(r.Body)
	if strict {
		decoder.DisallowUnknownFields()
	}
	err := decoder.Decode(target)
	if err == nil {
		err = decoder.Decode(new(json.RawMessage))
		if err == io.EOF {
			return true
		}
	}
	var tooLarge *http.MaxBytesError
	if errors.As(err, &tooLarge) {
		fail(w, http.StatusRequestEntityTooLarge, "BODY_TOO_LARGE")
	} else {
		fail(w, http.StatusBadRequest, "INVALID_JSON")
	}
	return false
}

func fail(w http.ResponseWriter, status int, code string) {
	reply(w, status, map[string]string{"error": code})
}

func reply(w http.ResponseWriter, status int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(body)
}
