module github.com/fmind/brain-framework

go 1.27

retract (
	[v1.0.0, v1.1.3] // Premature v1+ releases; use v0.45.0+ instead.
	v18.4.0+incompatible // Legacy pre-module tag; use v0.45.0+ instead.
)
