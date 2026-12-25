package cli

import "strings"

// InterleaveArgs reorders command-level flags placed after positional arguments
// before the positional arguments (preserving exact relative order), stopping
// strictly at the "--" terminator so passthrough args remain untouched.
func InterleaveArgs(args []string, valueFlags map[string]bool) []string {
	var flags, pos []string
	for i := 0; i < len(args); i++ {
		tok := args[i]
		if tok == "--" {
			pos = append(pos, args[i:]...)
			break
		}
		if tok == "-" || !strings.HasPrefix(tok, "-") {
			pos = append(pos, tok)
			continue
		}
		flags = append(flags, tok)
		if strings.Contains(tok, "=") {
			continue
		}
		if valueFlags[tok] && i+1 < len(args) && args[i+1] != "--" {
			i++
			flags = append(flags, args[i])
		}
	}
	out := make([]string, 0, len(flags)+len(pos))
	out = append(out, flags...)
	out = append(out, pos...)
	return out
}

// SplitPassthrough splits argv at the first "--" into (before, after).
func SplitPassthrough(args []string) (before, after []string) {
	for i, tok := range args {
		if tok == "--" {
			return args[:i], args[i+1:]
		}
	}
	return args, nil
}
