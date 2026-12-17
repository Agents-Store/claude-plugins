package cmd

func init() {
	rootCmd.PersistentFlags().StringVar(&cfgFile, "config", "", "config file")
	rootCmd.Flags().BoolP("verbose", "v", false, "verbose output")
	serveCmd.Flags().IntVarP(&port, "port", "p", 8080, "port to listen on")
	serveCmd.Flags().String("tls-cert", "", "path to the certificate")
	serveCmd.Flags().Count("level", "how loud")
	name := "dynamic"
	serveCmd.Flags().String(name, "", "a name held in a variable")
	fs := serveCmd.Flags()
	fs.String("through-variable", "", "a flag set held in a variable")
}
