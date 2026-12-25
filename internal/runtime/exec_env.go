package runtime

import (
	"crypto/rand"
	"encoding/hex"
	"fmt"
	"net/url"
	"os"
	"slices"
	"strings"
	"time"

	"github.com/fmind/brain-framework/v41/internal/config"
	"github.com/fmind/brain-framework/v41/internal/fsx"
	"github.com/fmind/brain-framework/v41/internal/model"
	"github.com/fmind/brain-framework/v41/internal/state"
)

const maxChangedRefsBytes = 64 << 10

var hostEnvAllowExact = map[string]bool{
	"PATH": true, "HOME": true, "TMPDIR": true, "LANG": true, "TZ": true,
	"USER": true, "LOGNAME": true, "TERM": true, "SHELL": true,
	"SSL_CERT_FILE": true, "SSL_CERT_DIR": true,
	"REQUESTS_CA_BUNDLE": true, "CURL_CA_BUNDLE": true, "NODE_EXTRA_CA_CERTS": true,
	"HTTP_PROXY": true, "HTTPS_PROXY": true, "NO_PROXY": true,
	"http_proxy": true, "https_proxy": true, "no_proxy": true,
}

var hostEnvAllowPrefixes = []string{"LC_", "XDG_"}

// BuildLoopEnv constructs the 5-tier isolated subprocess environment:
// BF_* > .env > host env_from > loop.env > group.env > brain.env > allowlist.
// Omits retired BF_EVENT and BF_BRAIN_NAME env vars; events arrive on stdin JSONL.
func BuildLoopEnv(
	store *fsx.Store,
	cfg *config.Config,
	loop config.LoopSpec,
	runID, trigger, startISO, endISO string,
	sched *config.ScheduleTrigger,
	events []state.Event,
) (env, secrets []string, err error) {
	envMap := map[string]string{}
	addAllowlistedHostEnv(envMap, &secrets)
	applyEnvLayer := func(layer map[string]string) {
		for k, v := range layer {
			if config.IsBlockedEnvKey(k) {
				continue
			}
			if v == "" {
				delete(envMap, k)
			} else {
				envMap[k] = v
			}
		}
	}
	applyEnvLayer(cfg.Env)
	if loop.Group != "" {
		if gs, ok := cfg.Groups[loop.Group]; ok {
			applyEnvLayer(gs.Env)
		}
	}
	applyEnvLayer(loop.Env)

	if err := applyEnvFrom(store, cfg, loop, envMap, &secrets); err != nil {
		return nil, nil, err
	}

	loopStateDir := store.Abs(state.LoopDirRel(loop.Name))
	if err := fsx.EnsureDir(store.Root(), state.LoopDirRel(loop.Name), true); err != nil {
		return nil, nil, err
	}
	if loop.Home == "isolated" {
		if err := applyIsolatedHome(store, envMap, state.LoopDirRel(loop.Name)+"/home"); err != nil {
			return nil, nil, err
		}
	}

	applyBFEnv(envMap, store, loop, loopStateDir, runID, trigger, startISO, endISO, sched, events)

	keys := make([]string, 0, len(envMap))
	for k := range envMap {
		keys = append(keys, k)
	}
	slices.Sort(keys)
	env = make([]string, 0, len(keys))
	for _, k := range keys {
		env = append(env, k+"="+envMap[k])
	}
	return env, model.NormalizeSecrets(secrets), nil
}

func applyEnvFrom(store *fsx.Store, cfg *config.Config, loop config.LoopSpec, envMap map[string]string, secrets *[]string) error {
	dotEnv := cfg.DotEnv
	if dotEnv == nil {
		var derr error
		dotEnv, derr = config.LoadDotEnv(store)
		if derr != nil {
			return derr
		}
	}
	for _, key := range loop.EnvFrom {
		if config.IsBlockedEnvKey(key) {
			continue
		}
		if val, ok := os.LookupEnv(key); ok {
			envMap[key] = val
			if len(val) >= 8 {
				*secrets = append(*secrets, val)
			}
		}
		if val, ok := dotEnv[key]; ok {
			envMap[key] = val
			if len(val) >= 8 {
				*secrets = append(*secrets, val)
			}
		}
	}
	return nil
}

func applyIsolatedHome(store *fsx.Store, envMap map[string]string, homeRel string) error {
	for k := range envMap {
		if strings.HasPrefix(k, "XDG_") || k == "TMPDIR" {
			delete(envMap, k)
		}
	}
	if err := fsx.EnsureDir(store.Root(), homeRel, true); err != nil {
		return err
	}
	for _, sub := range []struct{ dir, envKey string }{
		{"config", "XDG_CONFIG_HOME"},
		{"cache", "XDG_CACHE_HOME"},
		{"data", "XDG_DATA_HOME"},
		{"state", "XDG_STATE_HOME"},
		{"tmp", "TMPDIR"},
	} {
		subRel := homeRel + "/" + sub.dir
		if err := fsx.EnsureDir(store.Root(), subRel, true); err != nil {
			return err
		}
		envMap[sub.envKey] = store.Abs(subRel)
	}
	envMap["HOME"] = store.Abs(homeRel)
	return nil
}

func addAllowlistedHostEnv(dst map[string]string, secrets *[]string) {
	for _, kv := range os.Environ() {
		k, v, ok := strings.Cut(kv, "=")
		if !ok {
			continue
		}
		allowed := hostEnvAllowExact[k] || slices.ContainsFunc(hostEnvAllowPrefixes, func(p string) bool { return strings.HasPrefix(k, p) })
		if !allowed {
			continue
		}
		dst[k] = v
		if strings.Contains(strings.ToUpper(k), "PROXY") {
			if u, err := url.Parse(v); err == nil && u.User != nil {
				if pw, hasPW := u.User.Password(); hasPW && len(pw) >= 8 {
					*secrets = append(*secrets, pw)
				}
			}
		}
	}
}

func applyBFEnv(
	dst map[string]string,
	store *fsx.Store,
	loop config.LoopSpec,
	loopStateDir, runID, trigger, startISO, endISO string,
	sched *config.ScheduleTrigger,
	events []state.Event,
) {
	dst["BF_BRAIN"] = store.RootPath()
	dst["BF_LOOP"] = loop.Name
	dst["BF_STATE"] = loopStateDir
	dst["BF_RUN"] = runID
	dst["BF_TRIGGER"] = trigger
	if startISO != "" {
		dst["BF_START"] = startISO
	}
	if endISO != "" {
		dst["BF_END"] = endISO
	}
	if loop.View != "" {
		dst["BF_VIEW"] = loop.View
	} else {
		delete(dst, "BF_VIEW")
	}
	if sched != nil && sched.Name != "" {
		dst["BF_SCHEDULE"] = sched.Name
	} else {
		delete(dst, "BF_SCHEDULE")
	}
	if len(events) > 0 {
		if refs := collectChangedRefs(events); len(refs) > 0 {
			if rawRefs, err := model.EncodeJSON(refs); err == nil {
				dst["BF_CHANGED_REFS"] = string(rawRefs)
			}
		}
	}
}

func collectChangedRefs(events []state.Event) []string {
	seen := map[string]bool{}
	var out []string
	usedBytes := 2 // "[]"
	add := func(ref string) {
		if ref == "" || seen[ref] || len(out) >= MaxChangedRefsEnv {
			return
		}
		enc, err := model.EncodeJSON(ref)
		if err != nil {
			return
		}
		extra := len(enc)
		if len(out) > 0 {
			extra++
		}
		if usedBytes+extra > maxChangedRefsBytes {
			return
		}
		seen[ref] = true
		out = append(out, ref)
		usedBytes += extra
	}
	for _, ev := range events {
		for _, key := range []string{"added_refs", "updated_refs", "refs"} {
			if arr, ok := ev.Data[key].([]any); ok {
				for _, item := range arr {
					if s, ok := item.(string); ok {
						add(s)
					}
				}
			}
		}
	}
	return out
}

func expandArgvPlaceholders(argv []string, brain, loopName, stateDir, startISO, endISO string) []string {
	if len(argv) <= 1 {
		return argv
	}
	repl := strings.NewReplacer(
		"{{brain}}", brain,
		"{{loop}}", loopName,
		"{{state}}", stateDir,
		"{{start}}", startISO,
		"{{end}}", endISO,
	)
	out := slices.Clone(argv)
	for i := 1; i < len(out); i++ {
		out[i] = repl.Replace(out[i])
	}
	return out
}

// ResolveExecutableArgv replaces argv[0] == "bf" with the current binary path
// so child scripts invoke this exact Go binary regardless of PATH.
func ResolveExecutableArgv(argv []string) ([]string, error) {
	out := slices.Clone(argv)
	if len(out) > 0 && out[0] == "bf" {
		exe, err := os.Executable()
		if err != nil {
			return nil, err
		}
		out[0] = exe
	}
	return out, nil
}

func newRunID(loopName string) string {
	var b [4]byte
	_, _ = rand.Read(b[:])
	return fmt.Sprintf("%s-%d-%s", loopName, time.Now().UTC().Unix(), hex.EncodeToString(b[:]))
}
