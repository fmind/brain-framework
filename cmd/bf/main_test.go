package main

import "testing"

func TestEffectiveVersionFallback(t *testing.T) {
	t.Parallel()
	orig := version
	t.Cleanup(func() { version = orig })
	version = "v44.0.0"
	if got := effectiveVersion(); got != "44.0.0" {
		t.Fatalf("effectiveVersion = %q, want 44.0.0", got)
	}
}
