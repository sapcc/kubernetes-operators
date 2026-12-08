import argparse
import logging
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests
import yaml
from keystoneauth1 import session
from keystoneauth1 import exceptions as keystoneauthexceptions
from keystoneauth1.loading import cli
from raven.base import Client
from raven.conf import setup_logging
from raven.handlers.logging import SentryHandler
from raven.transport.requests import RequestsHTTPTransport
from urllib3.exceptions import InsecureRequestWarning

from openstack_seeder.seeder import seed_config
from openstack_seeder.utils import redact, _reset_caches

# Module-level sidecar state — shared across requests.
_sidecar_lock = threading.Lock()
_sidecar_sess = None
_sidecar_args = None


def _make_sidecar_args():
    """Build an argparse.Namespace for the sidecar from SEEDER_* env vars.

    Uses keystoneauth1's CLI loader with an empty argv so that OS_* env vars
    are picked up automatically — same mechanism as the CLI path.
    """
    ns = argparse.Namespace()
    ns.interface = os.environ.get('SEEDER_INTERFACE', 'internal')
    ns.dry_run = os.environ.get('SEEDER_DRY_RUN', 'false').lower() in ('1', 'true', 'yes')
    ns.insecure = os.environ.get('SEEDER_INSECURE', 'false').lower() in ('1', 'true', 'yes')
    # Register keystoneauth1 arguments into a temporary parser with empty argv
    # so that OS_* env vars are picked up by the loader.
    fake_parser = argparse.ArgumentParser()
    cli.register_argparse_arguments(fake_parser, [])
    ks_args, _ = fake_parser.parse_known_args([])
    for k, v in vars(ks_args).items():
        if not hasattr(ns, k):
            setattr(ns, k, v)
    return ns


def _get_or_create_session():
    """Return the current keystoneauth1 session, creating it lazily if needed."""
    global _sidecar_sess, _sidecar_args
    if _sidecar_sess is None:
        _sidecar_args = _make_sidecar_args()
        plugin = cli.load_from_argparse_arguments(_sidecar_args)
        _sidecar_sess = session.Session(
            auth=plugin,
            user_agent='openstack-seeder',
            verify=not _sidecar_args.insecure,
        )
    return _sidecar_sess, _sidecar_args


class SeedHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/healthz':
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'ok\n')
        else:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b'not found\n')

    def do_POST(self):
        if self.path != '/seed':
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b'not found\n')
            return

        length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(length)

        try:
            config = yaml.load(body, Loader=yaml.SafeLoader)
        except Exception as e:
            self.send_response(400)
            self.end_headers()
            self.wfile.write(('could not parse YAML: %s\n' % e).encode())
            return

        global _sidecar_sess
        with _sidecar_lock:
            _reset_caches()
            # On auth failure (token expired / rotated credentials) invalidate
            # the session and retry once to pick up fresh credentials.
            for attempt in range(2):
                try:
                    sess, args = _get_or_create_session()
                    if not args.dry_run:
                        logging.debug("seeding openstack with '%s'" % redact(config))
                        seed_config(config, args, sess)
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'ok\n')
                    return
                except (keystoneauthexceptions.AuthorizationFailure,
                        keystoneauthexceptions.Unauthorized) as e:
                    logging.warning("auth failure on attempt %d, re-creating session: %s" % (attempt + 1, e))
                    _sidecar_sess = None
                    if attempt == 1:
                        self.send_response(500)
                        self.end_headers()
                        self.wfile.write(('auth failure after retry: %s\n' % e).encode())
                        return
                except Exception as e:
                    logging.error("seed failed: %s" % e)
                    self.send_response(500)
                    self.end_headers()
                    self.wfile.write(('seed failed: %s\n' % e).encode())
                    return

    def log_message(self, format, *args):
        logging.debug("HTTP " + (format % args))


def serve():
    """Entry point for the long-running HTTP sidecar mode."""
    requests.packages.urllib3.disable_warnings(InsecureRequestWarning)

    log_level = os.environ.get('SEEDER_LOG_LEVEL', 'INFO')
    logging.basicConfig(
        format='%(asctime)s %(levelname)s:%(name)s:%(message)s',
        datefmt='%d.%m.%Y %H:%M:%S',
        level=getattr(logging, log_level.upper(), logging.INFO),
    )

    if 'SENTRY_DSN' in os.environ:
        dsn = os.environ['SENTRY_DSN']
        if 'verify_ssl' not in dsn:
            dsn = "%s?verify_ssl=0" % dsn
        client = Client(dsn=dsn, transport=RequestsHTTPTransport)
        handler = SentryHandler(client)
        handler.setLevel(logging.ERROR)
        setup_logging(handler)

    port = int(os.environ.get('SEEDER_PORT', '8080'))
    server = HTTPServer(('127.0.0.1', port), SeedHandler)
    logging.info("openstack-seeder sidecar listening on 127.0.0.1:%d" % port)
    server.serve_forever()


def seed(args):
    try:
        if args.input:
            # get seed content from file
            with open(args.input, 'r') as f:
                config = yaml.load(f, Loader=yaml.SafeLoader)
        else:
            # get seed content from stdin
            seed_content = sys.stdin.read()
            config = yaml.load(seed_content, Loader=yaml.SafeLoader)
    except Exception as e:
        logging.error("could not parse seed input: %s" % e)
        return 1

    try:
        logging.debug("seeding openstack with '%s'" % redact(config))

        if not args.dry_run:
            plugin = cli.load_from_argparse_arguments(args)
            sess = session.Session(auth=plugin,
                                   user_agent='openstack-seeder',
                                   verify=not args.insecure)
            seed_config(config, args, sess)
        return 0
    except Exception as e:
        logging.error("seed failed: %s" % e)
        return 1


def main():
    requests.packages.urllib3.disable_warnings(InsecureRequestWarning)

    parser = argparse.ArgumentParser()
    parser.add_argument('--input',
                        help='the yaml file with the identity configuration')
    parser.add_argument('--interface',
                        help='the keystone interface-type to use',
                        default='internal',
                        choices=['admin', 'public', 'internal'])
    parser.add_argument('--insecure',
                        help='do not verify SSL certificates',
                        default=False,
                        action='store_true')
    parser.add_argument("-l", "--log", dest="logLevel",
                        choices=['DEBUG', 'INFO', 'WARNING', 'ERROR',
                                 'CRITICAL'],
                        help="Set the logging level",
                        default='INFO')
    parser.add_argument('--dry-run', default=False, action='store_true',
                        help='Only parse the seed, do no actual seeding.')
    cli.register_argparse_arguments(parser, sys.argv[1:])
    args = parser.parse_args()

    logging.basicConfig(
        format='%(asctime)s %(levelname)s:%(name)s:%(message)s',
        datefmt='%d.%m.%Y %H:%M:%S',
        level=getattr(logging, args.logLevel))

    # setup sentry logging
    if 'SENTRY_DSN' in os.environ:
        dsn = os.environ['SENTRY_DSN']
        if 'verify_ssl' not in dsn:
            dsn = "%s?verify_ssl=0" % os.environ['SENTRY_DSN']
        client = Client(dsn=dsn, transport=RequestsHTTPTransport)
        handler = SentryHandler(client)
        handler.setLevel(logging.ERROR)
        setup_logging(handler)

    return seed(args)


if __name__ == "__main__":
    sys.exit(main())
