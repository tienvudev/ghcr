#!/opt/msdeploy/venv/bin/python
"""Deploy a folder to IIS with Web Deploy (msdeploy.exe under Mono).

    msdeploy [options] <source-dir> [-- <raw msdeploy.exe args>]

Settings fall back to environment variables: MSDEPLOY_SERVER, MSDEPLOY_SITE,
MSDEPLOY_USER, MSDEPLOY_PASSWORD. The password is never taken on the command
line: it comes from --password-file, MSDEPLOY_PASSWORD, or a prompt.

Authentication is done by a local proxy, not by Mono: Mono's NTLM client is
broken ("Should never happen" in HttpWebRequest.HandleNtlmAuth), and this way
the password is never passed to msdeploy.exe. msdeploy.exe talks to the proxy
on 127.0.0.1 with dummy credentials; the proxy adds the real NTLM or Basic
authentication upstream.
"""
import argparse
import base64
import getpass
import http.client
import os
import re
import ssl
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import spnego

MSDEPLOY_EXE = "/opt/msdeploy/webdeploy/msdeploy.exe"
FETCH_SCRIPT = "/opt/msdeploy/fetch-webdeploy.sh"

# Headers that describe a single hop or carry auth; never forwarded as-is.
HOP_HEADERS = {
    "connection", "keep-alive", "proxy-connection", "transfer-encoding", "te",
    "trailer", "upgrade", "expect", "authorization", "proxy-authorization",
    "host", "content-length",
}

DEBUG = False


def log(msg):
    print(f"msdeploy: {msg}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------- proxy

class Upstream:
    def __init__(self, url, auth, user, password, allow_untrusted):
        parts = urlsplit(url)
        self.scheme = parts.scheme
        self.host = parts.hostname
        self.port = parts.port or (443 if self.scheme == "https" else 80)
        self.netloc = parts.netloc  # Host header, exactly as given
        self.auth = auth
        self.user = user
        self.password = password
        self.ssl_context = None
        if self.scheme == "https":
            self.ssl_context = ssl.create_default_context()
            if allow_untrusted:
                self.ssl_context.check_hostname = False
                self.ssl_context.verify_mode = ssl.CERT_NONE

    def connect(self):
        if self.scheme == "https":
            return http.client.HTTPSConnection(
                self.host, self.port, timeout=600, context=self.ssl_context)
        return http.client.HTTPConnection(self.host, self.port, timeout=600)


def make_handler(up):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def setup(self):
            super().setup()
            self.upstream = None  # one upstream connection per client connection

        def finish(self):
            if self.upstream is not None:
                self.upstream.close()
            super().finish()

        def log_message(self, fmt, *args):
            if DEBUG:
                log("proxy: " + fmt % args)

        def read_body(self):
            if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
                chunks = []
                while True:
                    size = int(self.rfile.readline().split(b";")[0].strip(), 16)
                    if size == 0:
                        while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                            pass  # trailers
                        return b"".join(chunks)
                    chunks.append(self.rfile.read(size))
                    self.rfile.readline()
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))

        def send_upstream(self, headers, body, auth):
            if self.upstream is None:
                self.upstream = up.connect()
            conn = self.upstream
            conn.putrequest(self.command, self.path,
                            skip_host=True, skip_accept_encoding=True)
            for k, v in headers:
                conn.putheader(k, v)
            conn.putheader("Authorization", auth)
            if body or self.command not in ("GET", "HEAD"):
                conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body or None)
            return conn.getresponse()

        def drop_upstream(self):
            if self.upstream is not None:
                self.upstream.close()
                self.upstream = None

        def ntlm_challenge(self, headers):
            """Send the NTLM type-1 message; return the context and challenge.

            A type-1 message always gets a 401 challenge, so the request is
            never processed here and it is safe to retry it on a fresh
            connection if a kept-alive one has gone stale.
            """
            for attempt in (1, 2):
                ctx = spnego.client(up.user, up.password, protocol="ntlm")
                token = base64.b64encode(ctx.step()).decode()
                try:
                    resp = self.send_upstream(headers, b"", "NTLM " + token)
                except (http.client.RemoteDisconnected, ConnectionError):
                    self.drop_upstream()
                    if attempt == 2:
                        raise
                    continue
                resp.read()
                challenge = None
                for value in resp.headers.get_all("WWW-Authenticate") or []:
                    m = re.match(r"\s*NTLM\s+(\S+)", value, re.I)
                    if m:
                        challenge = base64.b64decode(m.group(1))
                if resp.status != 401 or challenge is None:
                    raise RuntimeError(
                        f"expected an NTLM challenge, got HTTP {resp.status}")
                return ctx, challenge

        def handle_any(self):
            body = self.read_body()
            headers = [(k, v) for k, v in self.headers.items()
                       if k.lower() not in HOP_HEADERS]
            headers.append(("Host", up.netloc))
            try:
                if up.auth == "ntlm":
                    ctx, challenge = self.ntlm_challenge(headers)
                    auth = "NTLM " + base64.b64encode(ctx.step(challenge)).decode()
                else:
                    raw = f"{up.user}:{up.password}".encode()
                    auth = "Basic " + base64.b64encode(raw).decode()
                resp = self.send_upstream(headers, body, auth)
            except Exception as e:  # report upstream failures as 502
                log(f"{self.command} {self.path}: {e}")
                self.drop_upstream()
                msg = f"msdeploy proxy: {e}\n".encode()
                self.send_response(502)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(msg)))
                self.end_headers()
                self.wfile.write(msg)
                return
            if resp.status == 401:
                log("authentication failed (HTTP 401): check user and password")
            self.relay(resp)
            if resp.will_close:
                self.drop_upstream()

        def relay(self, resp):
            self.send_response_only(resp.status, resp.reason)
            for k, v in resp.getheaders():
                # Drop auth challenges too: Mono must never try NTLM itself.
                if k.lower() not in HOP_HEADERS and k.lower() != "www-authenticate":
                    self.send_header(k, v)
            no_body = (self.command == "HEAD" or resp.status in (204, 304)
                       or 100 <= resp.status < 200)
            length = resp.getheader("Content-Length")
            if no_body:
                if length is not None:
                    self.send_header("Content-Length", length)
                self.end_headers()
                resp.read()
                return
            if length is not None:
                self.send_header("Content-Length", length)
                self.end_headers()
                while chunk := resp.read(65536):
                    self.wfile.write(chunk)
                return
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            while chunk := resp.read1(65536):
                self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
            self.wfile.write(b"0\r\n\r\n")

        do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = do_OPTIONS = handle_any

    return Handler


def start_proxy(up):
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(up))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


# ----------------------------------------------------------------------- cli

def parse_args(argv):
    extra = []
    if "--" in argv:
        i = argv.index("--")
        argv, extra = argv[:i], argv[i + 1:]

    env = os.environ.get
    p = argparse.ArgumentParser(
        prog="msdeploy",
        description="Deploy a folder to IIS with Web Deploy.",
        epilog="Anything after -- is passed to msdeploy.exe unchanged. "
               "Password: --password-file, then $MSDEPLOY_PASSWORD, then a prompt.")
    p.add_argument("source", help="folder to deploy, e.g. bin/Release/net8.0/publish")
    p.add_argument("-s", "--server", default=env("MSDEPLOY_SERVER"),
                   help="Web Deploy endpoint: host[:port] or URL; "
                        "Remote Agent (http://host/MsDeployAgentService, NTLM) "
                        "or WMSvc (https://host:8172/msdeploy.axd, Basic) "
                        "[$MSDEPLOY_SERVER]")
    p.add_argument("-t", "--site", default=env("MSDEPLOY_SITE"),
                   help='IIS site or app path, e.g. "Default Web Site/app" [$MSDEPLOY_SITE]')
    p.add_argument("-u", "--user", default=env("MSDEPLOY_USER"),
                   help="user, e.g. DOMAIN\\user [$MSDEPLOY_USER]")
    p.add_argument("--password-file", metavar="FILE",
                   help="read the password from the first line of FILE")
    p.add_argument("--auth", choices=("ntlm", "basic"),
                   help="default: basic for .../msdeploy.axd, otherwise ntlm")
    p.add_argument("-n", "--dry-run", action="store_true",
                   help="show what would change, change nothing (-whatif)")
    p.add_argument("--keep-extra", action="store_true",
                   help="do not delete files on the server that are not in the source")
    p.add_argument("--no-app-offline", action="store_true",
                   help="do not take the app offline (app_offline.htm) during the sync")
    p.add_argument("-k", "--allow-untrusted", action="store_true",
                   help="accept an untrusted HTTPS certificate")
    p.add_argument("-v", "--verbose", action="store_true",
                   help="verbose msdeploy output and proxy logging")
    args = p.parse_args(argv)
    args.extra = extra

    for name in ("server", "site", "user"):
        if not getattr(args, name):
            p.error(f"--{name} is required (or set MSDEPLOY_{name.upper()})")
    if not os.path.isdir(args.source):
        p.error(f"source folder not found: {args.source}")
    for value in (args.site, args.source):
        if '"' in value:
            p.error(f'quotes are not allowed in paths: {value}')
    return args


def endpoint(server, auth):
    url = server if "://" in server else f"http://{server}"
    parts = urlsplit(url)
    if auth is None:
        auth = "basic" if parts.path.lower().endswith("msdeploy.axd") else "ntlm"
    if parts.path in ("", "/"):
        path = "/msdeploy.axd" if auth == "basic" else "/MsDeployAgentService"
        url = parts._replace(path=path).geturl()
    return url, auth


def read_password(args):
    if args.password_file:
        with open(args.password_file, encoding="utf-8") as f:
            return f.readline().rstrip("\r\n")
    if "MSDEPLOY_PASSWORD" in os.environ:
        return os.environ["MSDEPLOY_PASSWORD"]
    if sys.stdin.isatty():
        return getpass.getpass(f"Password for {args.user}: ")
    sys.exit("msdeploy: no password: use --password-file or MSDEPLOY_PASSWORD")


def main():
    global DEBUG
    args = parse_args(sys.argv[1:])
    DEBUG = args.verbose
    if not os.path.isfile(MSDEPLOY_EXE):
        # Normally done by postCreateCommand; never baked into the image.
        if subprocess.call([FETCH_SCRIPT]) != 0:
            sys.exit("msdeploy: could not fetch Web Deploy")
    url, auth = endpoint(args.server, args.auth)
    password = read_password(args)

    up = Upstream(url, auth, args.user, password, args.allow_untrusted)
    server = start_proxy(up)
    parts = urlsplit(url)
    local = parts._replace(scheme="http",
                           netloc=f"127.0.0.1:{server.server_address[1]}").geturl()
    if DEBUG:
        log(f"proxy {local} -> {url} ({auth})")

    # msdeploy.exe re-parses the joined command line itself, and Mono quotes
    # any argv item containing spaces, which msdeploy rejects. So build the
    # command line as msdeploy expects it and split it on single spaces;
    # Mono joins the pieces back with single spaces.
    # The dummy Basic credentials keep msdeploy from asking Mono for "default
    # credentials"; the proxy drops them.
    cmd = [
        "-verb:sync",
        f'-source:contentPath="{os.path.abspath(args.source)}"',
        f'-dest:contentPath="{args.site}",ComputerName="{local}",'
        "AuthType=Basic,UserName=proxy,Password=proxy",
    ]
    if not args.no_app_offline:
        cmd.append("-enableRule:AppOffline")
    if args.keep_extra:
        cmd.append("-enableRule:DoNotDeleteRule")
    if args.dry_run:
        cmd.append("-whatif")
    if args.verbose:
        cmd.append("-verbose")
    if args.allow_untrusted:
        cmd.append("-allowUntrusted")
    mono_args = " ".join(cmd).split(" ") + args.extra

    child_env = {k: v for k, v in os.environ.items()
                 if k != "MSDEPLOY_PASSWORD" and k.lower() not in ("http_proxy", "https_proxy")}
    try:
        rc = subprocess.call(["mono", MSDEPLOY_EXE, *mono_args], env=child_env)
    except KeyboardInterrupt:
        rc = 130
    server.shutdown()
    sys.exit(rc)


if __name__ == "__main__":
    main()
