// A small demo command line for the live checks of stack-deep-qa: a Go Cobra program with one seeded defect.
//
// `acme greet NAME [--shout]`, `acme echo TEXT`, `acme config get KEY`, `acme config set KEY VALUE`.
// Seeded: `acme greet ""` panics (an index out of range on the empty name), the defect a Go fuzz run and a panic oracle must find.
// Demo data only.
package main

import (
	"fmt"
	"os"
	"strings"

	"github.com/spf13/cobra"
)

var settings = map[string]string{"name": "Acme", "currency": "EUR"}

var shout bool

var rootCmd = &cobra.Command{Use: "acme", Short: "Acme demo command line"}

var greetCmd = &cobra.Command{
	Use:   "greet NAME",
	Short: "greet someone",
	Args:  cobra.ExactArgs(1),
	RunE: func(cmd *cobra.Command, args []string) error {
		initial := strings.ToUpper(args[0][:1]) // seeded: an empty name is an index out of range
		text := fmt.Sprintf("Hello, %s (%s)!", args[0], initial)
		if shout {
			text = strings.ToUpper(text)
		}
		fmt.Fprintln(cmd.OutOrStdout(), text)
		return nil
	},
}

var echoCmd = &cobra.Command{
	Use:   "echo TEXT",
	Short: "print the text",
	Args:  cobra.ExactArgs(1),
	RunE: func(cmd *cobra.Command, args []string) error {
		fmt.Fprintln(cmd.OutOrStdout(), args[0])
		return nil
	},
}

var configCmd = &cobra.Command{Use: "config", Short: "read and change the demo settings"}

var configGetCmd = &cobra.Command{
	Use:   "get KEY",
	Short: "print one setting",
	Args:  cobra.ExactArgs(1),
	RunE: func(cmd *cobra.Command, args []string) error {
		value, ok := settings[args[0]]
		if !ok {
			return fmt.Errorf("no such setting: %s", args[0])
		}
		fmt.Fprintln(cmd.OutOrStdout(), value)
		return nil
	},
}

var configSetCmd = &cobra.Command{
	Use:   "set KEY VALUE",
	Short: "change one setting",
	Args:  cobra.ExactArgs(2),
	RunE: func(cmd *cobra.Command, args []string) error {
		fmt.Fprintln(cmd.OutOrStdout(), "ok (demo: nothing is stored)")
		return nil
	},
}

func init() {
	greetCmd.Flags().BoolVar(&shout, "shout", false, "upper-case the greeting")
	configCmd.AddCommand(configGetCmd, configSetCmd)
	rootCmd.AddCommand(greetCmd, echoCmd, configCmd)
}

func main() {
	if err := rootCmd.Execute(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
