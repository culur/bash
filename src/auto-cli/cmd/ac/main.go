package main

import (
	"auto-cli/pkg/engine"
)

func main() {
	engine.Run(engine.Config{
		Mode:    engine.ModeInfinite,
		AppName: "auto-cli",
	})
}
