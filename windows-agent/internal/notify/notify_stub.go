//go:build !windows

package notify

import "os/exec"

func configureToastCommand(_ *exec.Cmd) {}
