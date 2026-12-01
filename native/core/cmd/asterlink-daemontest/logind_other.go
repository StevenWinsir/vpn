//go:build !linux || android

package main

import "errors"

func runLogind([]string) error { return errors.New("logind runs on Linux only") }
