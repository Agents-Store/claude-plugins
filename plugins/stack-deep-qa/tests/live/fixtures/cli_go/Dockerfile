# The demo Go Cobra command line. The base is a pinned golang image (the digest is the one recorded in tools.lock.json).
#
# THE BUILD USES THE NETWORK, ONCE: `go mod vendor` reads the three modules that go.sum names (Cobra, pflag and mousetrap) from the Go module proxy, and Go checks each of them against the
# hashes of go.sum and against the public checksum database (the default GOSUMDB is kept: no GONOSUMDB, no GOFLAGS=-insecure), so a changed go.sum or a tampered module fails the build.
# The program is then built from the vendored copy, and the image keeps that `vendor` folder: the live test copies it out into the project under test, because the plugin's Go fuzz run needs
# the module vendored (its container has `--network none`). Every RUN of the program and of the plugin's fuzz run is offline; only this build is not.
# The image keeps the Go toolchain: the plugin's fuzz run stages a copy of the project and runs `go test` in it.
FROM golang@sha256:ce59b41415e2524ae99926fe1f37ce48ba8c194dcbd2a56a65436cdcefa2bd34
WORKDIR /usr/local/lib/acme
COPY go.mod go.sum main.go ./
ENV GOFLAGS=-mod=mod
RUN go mod vendor && CGO_ENABLED=0 go build -mod=vendor -trimpath -o /usr/local/bin/acme . && chmod 0755 /usr/local/bin/acme
ENV GOFLAGS=-mod=vendor
USER 65534:65534
WORKDIR /
CMD ["/usr/local/bin/acme"]
