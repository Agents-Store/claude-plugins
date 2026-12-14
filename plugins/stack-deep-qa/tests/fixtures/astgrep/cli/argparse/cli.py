import argparse


def build():
    parser = argparse.ArgumentParser(prog="shopctl")
    parser.add_argument("--config", help="config file")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command")
    serve = sub.add_parser("serve")
    serve.add_argument("--port", "-p", type=int, default=8080)
    serve.add_argument("--tls-cert")
    serve.add_argument("dir")
    flag = "--from-variable"
    serve.add_argument(flag)
    return parser
