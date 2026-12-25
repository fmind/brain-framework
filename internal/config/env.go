package config

import (
	"fmt"
	"os"
	"regexp"
	"strings"
	"unicode/utf8"

	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/model"
)

var allowedEnvExceptions = map[string]bool{
	"PYTHONDONTWRITEBYTECODE": true,
}

var blockedEnvExact = map[string]bool{
	"LC_ALL":                           true,
	"LANG":                             true,
	"LOCPATH":                          true,
	"BASH_ENV":                         true,
	"BASHOPTS":                         true,
	"CDPATH":                           true,
	"ENV":                              true,
	"EXECIGNORE":                       true,
	"FPATH":                            true,
	"GLOBIGNORE":                       true,
	"GOENV":                            true,
	"GOFLAGS":                          true,
	"IFS":                              true,
	"RUSTC_WRAPPER":                    true,
	"SHELL":                            true,
	"SHELLOPTS":                        true,
	"TEMP":                             true,
	"TMP":                              true,
	"PS4":                              true,
	"PROMPT_COMMAND":                   true,
	"ZDOTDIR":                          true,
	"PATH":                             true,
	"HOME":                             true,
	"TMPDIR":                           true,
	"VIRTUAL_ENV":                      true,
	"SSL_CERT_FILE":                    true,
	"SSL_CERT_DIR":                     true,
	"SSLKEYLOGFILE":                    true,
	"REQUESTS_CA_BUNDLE":               true,
	"CURL_CA_BUNDLE":                   true,
	"CURL_HOME":                        true,
	"NODE_EXTRA_CA_CERTS":              true,
	"NODE_TLS_REJECT_UNAUTHORIZED":     true,
	"HTTP_PROXY":                       true,
	"HTTPS_PROXY":                      true,
	"FTP_PROXY":                        true,
	"ALL_PROXY":                        true,
	"NO_PROXY":                         true,
	"HOSTALIASES":                      true,
	"NODE_OPTIONS":                     true,
	"NODE_PATH":                        true,
	"PERL5OPT":                         true,
	"PERL5LIB":                         true,
	"PERLLIB":                          true,
	"RUBYOPT":                          true,
	"RUBYLIB":                          true,
	"JAVA_TOOL_OPTIONS":                true,
	"_JAVA_OPTIONS":                    true,
	"JDK_JAVA_OPTIONS":                 true,
	"CLASSPATH":                        true,
	"SSH_ASKPASS":                      true,
	"SUDO_ASKPASS":                     true,
	"GCONV_PATH":                       true,
	"GLIBC_TUNABLES":                   true,
	"AWS_CA_BUNDLE":                    true,
	"GRPC_DEFAULT_SSL_ROOTS_FILE_PATH": true,
}

var blockedEnvPrefixes = []string{
	"BF_",
	"LD_",
	"DYLD_",
	"LC_",
	"PYTHON",
	"GIT_",
	"XDG_",
	"NPM_CONFIG_",
	"OPENSSL_",
	"UV_",
	"PIP_",
}

var (
	exportPrefixRe = regexp.MustCompile(`^export[ \t]+`)
	singleQuoteRe  = regexp.MustCompile(`^'([^']*)'(?:[ \t]+#.*)?$`)
	doubleQuoteRe  = regexp.MustCompile(`^"((?:[^"\\]|\\.)*)"(?:[ \t]+#.*)?$`)
	doubleEscapeRe = regexp.MustCompile(`\\(["\\])`)
)

// IsBlockedEnvKey reports whether key is reserved or can hijack loaders,
// TLS/proxies, interpreters, or shells inside child loops.
func IsBlockedEnvKey(key string) bool {
	if allowedEnvExceptions[key] {
		return false
	}
	up := strings.ToUpper(key)
	if blockedEnvExact[up] {
		return true
	}
	for _, prefix := range blockedEnvPrefixes {
		if strings.HasPrefix(up, prefix) {
			return true
		}
	}
	return false
}

func checkEnvKey(key, label string, allowlist bool) error {
	if !model.EnvKeyRe.MatchString(key) {
		return model.NewRuntimeError("invalid_env_key", fmt.Sprintf("%s: invalid environment variable name %q", label, key), nil)
	}
	if IsBlockedEnvKey(key) {
		verb := "override"
		noun := "environment variable"
		if allowlist {
			verb = "allowlist"
			noun = "variable"
		}
		return model.NewRuntimeError("blocked_env_key", fmt.Sprintf("%s: cannot %s reserved or protected %s %q", label, verb, noun, key), nil)
	}
	return nil
}

// LoadDotEnv loads an optional 0600 UTF-8 .env file from brain root without
// shell or variable interpolation.
func LoadDotEnv(store *fsx.Store) (map[string]string, error) {
	raw, err := fsx.ReadRegular(store.Root(), ".env", model.MaxEnv, true)
	if err != nil {
		if fsx.IsNotExist(err) {
			return map[string]string{}, nil
		}
		return nil, model.NewRuntimeError("dotenv_error", ".env: "+err.Error(), err)
	}
	if !utf8.Valid(raw) {
		return nil, model.NewRuntimeError("dotenv_error", ".env: file is not valid UTF-8", nil)
	}
	return ParseDotEnv(string(raw))
}

// ParseDotEnv parses raw .env content strictly.
func ParseDotEnv(raw string) (map[string]string, error) {
	norm := strings.ReplaceAll(strings.ReplaceAll(raw, "\r\n", "\n"), "\r", "\n")
	out := make(map[string]string)
	for i, rawLine := range strings.Split(norm, "\n") {
		lineNum := i + 1
		line := exportPrefixRe.ReplaceAllString(strings.TrimSpace(rawLine), "")
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		key, rhs, ok := strings.Cut(line, "=")
		if !ok {
			return nil, model.NewRuntimeError("dotenv_error", fmt.Sprintf(".env:%d: invalid environment assignment", lineNum), nil)
		}
		key = strings.TrimSpace(key)
		rhs = strings.TrimSpace(rhs)
		if err := checkEnvKey(key, fmt.Sprintf(".env:%d (%s)", lineNum, key), false); err != nil {
			return nil, err
		}
		val, err := parseDotEnvValue(rhs, key, lineNum)
		if err != nil {
			return nil, err
		}
		if model.HasUnsafeTextControl(val) {
			return nil, model.NewRuntimeError("dotenv_error", fmt.Sprintf(".env:%d: %s contains unsafe control characters", lineNum, key), nil)
		}
		out[key] = val
	}
	return out, nil
}

func parseDotEnvValue(rhs, key string, lineNum int) (string, error) {
	if strings.HasPrefix(rhs, "'") {
		m := singleQuoteRe.FindStringSubmatch(rhs)
		if m == nil {
			return "", model.NewRuntimeError("dotenv_error", fmt.Sprintf(".env:%d: unclosed quote in %s", lineNum, key), nil)
		}
		return m[1], nil
	}
	if strings.HasPrefix(rhs, `"`) {
		m := doubleQuoteRe.FindStringSubmatch(rhs)
		if m == nil {
			return "", model.NewRuntimeError("dotenv_error", fmt.Sprintf(".env:%d: unclosed quote in %s", lineNum, key), nil)
		}
		return doubleEscapeRe.ReplaceAllString(m[1], "$1"), nil
	}
	if idx := strings.Index(rhs, " #"); idx >= 0 {
		rhs = strings.TrimSpace(rhs[:idx])
	}
	if idx := strings.Index(rhs, "\t#"); idx >= 0 {
		rhs = strings.TrimSpace(rhs[:idx])
	}
	return rhs, nil
}

// ExpandHome expands a leading "~" or "~/". Explicit "~user" prefixes are rejected.
func ExpandHome(path string) (string, error) {
	if path != "~" && !strings.HasPrefix(path, "~/") {
		if strings.HasPrefix(path, "~") {
			return "", model.NewUsageError(fmt.Sprintf("cannot expand user home in %q", path))
		}
		return path, nil
	}
	home, err := os.UserHomeDir()
	if err != nil || home == "" {
		return "", model.NewRuntimeError("home_error", "cannot determine home directory", err)
	}
	if path == "~" {
		return home, nil
	}
	return home + path[1:], nil
}
