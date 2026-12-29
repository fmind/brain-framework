//go:build unix && !linux && !darwin

package fsx

func exchangeDir(_ int, _, _, _ string) error {
	return errExchangeUnsupported
}
