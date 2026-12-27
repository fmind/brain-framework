package main

import "testing"

func TestEffectiveVersionFallback(t *testing.T) {
	t.Parallel()
	orig := version
	t.Cleanup(func() { version = orig })
	version = "v43.0.0"
	if got := effectiveVersion(); got != "43.0.0" {
		t.Fatalf("effectiveVersion = %q, want 43.0.0", got)
	}
}
