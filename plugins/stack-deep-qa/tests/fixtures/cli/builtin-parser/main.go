// A demo CLI with a hand-written flag parser: no framework, so no rule reads it.
package main

import (
	"fmt"
	"os"
)

func main() {
	verbose := false
	limit := "10"
	args := os.Args[1:]
	for i := 0; i < len(args); i++ {
		switch args[i] {
		case "--verbose":
			verbose = true
		case "--limit":
			i++
			limit = args[i]
		default:
			fmt.Fprintln(os.Stderr, "unknown argument:", args[i])
			os.Exit(2)
		}
	}
	fmt.Println(verbose, limit)
}
