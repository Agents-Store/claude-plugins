# The demo Go Cobra command line. The base is a pinned golang image (the digest is the one recorded in tools.lock.json). The modules are named by go.sum,
# which pins each one by hash: `go mod vendor` reads exactly those once, at build time, and the program is built from the vendored copy, so the image
# keeps a `vendor` folder that the live test copies out into the project under test (the plugin's Go fuzz run needs the module vendored: its container has no network).
# The image keeps the Go toolchain: the plugin's fuzz run stages a copy of the project and runs `go test` in it.
FROM golang@sha256:ce59b41415e2524ae99926fe1f37ce48ba8c194dcbd2a56a65436cdcefa2bd34
WORKDIR /usr/local/lib/acme
COPY go.mod go.sum main.go ./
RUN go mod vendor && CGO_ENABLED=0 go build -mod=vendor -trimpath -o /usr/local/bin/acme . && chmod 0755 /usr/local/bin/acme
ENV GOFLAGS=-mod=vendor
USER 65534:65534
WORKDIR /
CMD ["/usr/local/bin/acme"]
