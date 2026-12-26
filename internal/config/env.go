package config

import (
	"fmt"
	"os"
	"strings"

	"github.com/fmind/brain-framework/v42/internal/model"
)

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

// IsBlockedEnvKey reports whether key is reserved or can hijack loaders,
// TLS/proxies, interpreters, or shells inside child loops.
func IsBlockedEnvKey(key string) bool {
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
