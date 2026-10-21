package main

import (
	"auto-cli/pkg/engine"
)

func main() {
	engine.Run(engine.Config{
		Mode:    engine.ModeStop,
		AppName: "auto-cli-stop",
	})
}
