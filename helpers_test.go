package bf_test

import (
	"bytes"
	"context"
	"encoding/json/v2"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/fmind/go-claims"
)

var (
	builtBinPath string
	errBuildBin  error
	buildBinOnce sync.Once
	buildTmpDir  string
)

func TestMain(m *testing.M) {
	defer func() {
		if buildTmpDir != "" {
			_ = os.RemoveAll(buildTmpDir)
		}
	}()
	m.Run()
}

func bfBinary(c *claims.C) string {
	c.Helper()
	buildBinOnce.Do(func() {
		dir, err := os.MkdirTemp("", "bf-claims-bin-*")
		if err != nil {
			errBuildBin = err
			return
		}
		buildTmpDir = dir
		bin := filepath.Join(dir, "bf")
		args := []string{"build"}
		if strings.TrimSpace(os.Getenv("BF_TEST_GOCOVERDIR")) != "" {
			args = append(args, "-cover", "-covermode=atomic", "-coverpkg=./cmd/...,./internal/...")
		}
		args = append(args, "-o", bin, "./cmd/bf")
		cmd := exec.CommandContext(context.Background(), "go", args...)
		if out, err := cmd.CombinedOutput(); err != nil {
			errBuildBin = fmt.Errorf("go build ./cmd/bf: %w\n%s", err, out)
			return
		}
		builtBinPath = bin
	})
	if errBuildBin != nil {
		c.Fatalf("build bf binary: %v", errBuildBin)
	}
	return builtBinPath
}

type cliResult struct {
	code   int
	stdout string
	stderr string
}

func runBF(c *claims.C, dir, stdin string, envOverrides map[string]string, args ...string) cliResult {
	c.Helper()
	bin := bfBinary(c)
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()

	cmd := exec.CommandContext(ctx, bin, args...)
	if dir != "" {
		cmd.Dir = dir
	}
	env := []string{
		"TZ=UTC",
		"PATH=" + os.Getenv("PATH"),
		"HOME=" + c.TempDir(),
	}
	if covDir := strings.TrimSpace(os.Getenv("BF_TEST_GOCOVERDIR")); covDir != "" {
		runDir, err := os.MkdirTemp(covDir, "run-*")
		if err != nil {
			c.Fatalf("create GOCOVERDIR subdir: %v", err)
		}
		env = append(env, "GOCOVERDIR="+runDir)
	}
	for k, v := range envOverrides {
		env = append(env, k+"="+v)
	}
	cmd.Env = env
	if stdin != "" {
		cmd.Stdin = strings.NewReader(stdin)
	}

	var stdout, stderr bytes.Buffer
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr
	err := cmd.Run()
	code := 0
	if err != nil {
		if exitErr, ok := errors.AsType[*exec.ExitError](err); ok {
			code = exitErr.ExitCode()
		} else {
			c.Fatalf("exec bf %v: %v", args, err)
		}
	}
	return cliResult{code: code, stdout: stdout.String(), stderr: stderr.String()}
}

func mustJSON(c *claims.C, raw string) map[string]any {
	c.Helper()
	var out map[string]any
	if err := json.Unmarshal([]byte(raw), &out); err != nil {
		c.Fatalf("expected valid JSON, got %q: %v", raw, err)
	}
	return out
}

func newClaimBrain(c *claims.C) string {
	c.Helper()
	dir := filepath.Join(c.TempDir(), "brain")
	res := runBF(c, "", "", nil, "init", dir, "--name", "specbrain", "--description", "Synthetic spec brain.")
	if res.code != 0 {
		c.Fatalf("bf init failed: code=%d out=%q err=%q", res.code, res.stdout, res.stderr)
	}
	return dir
}

func writeBrainFile(c *claims.C, root, rel, content string, mode os.FileMode) {
	c.Helper()
	full := filepath.Join(root, filepath.FromSlash(rel))
	if err := os.MkdirAll(filepath.Dir(full), 0o700); err != nil {
		c.Fatalf("mkdir %s: %v", rel, err)
	}
	if err := os.WriteFile(full, []byte(content), mode); err != nil {
		c.Fatalf("write %s: %v", rel, err)
	}
}
