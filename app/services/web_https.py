"""
HTTPS for the web page.

The web page is served over HTTPS only. Plain http:// requests to the same port
never get a page: they are pointed at https://, so old links keep working.

The TLS handshake is done in each connection's own thread. (Werkzeug's built-in
ssl_context option does it in the accept loop, where one stalled client would
freeze the page for everybody.)
"""
import logging
import os
import socket
import ssl

from werkzeug.serving import WSGIRequestHandler

from app.services.tls import CERTS_DIR, prepare_https

logger = logging.getLogger(__name__)

HANDSHAKE_TIMEOUT = 15


def make_context(cert_path, key_path) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    # An empty password makes a passphrase-protected key fail instead of prompting
    ctx.load_cert_chain(cert_path, key_path, password=lambda: '')
    return ctx


class HttpsRequestHandler(WSGIRequestHandler):
    ssl_ctx = None      # set by enable_https
    _mode = 'dead'      # dead | tls | plain

    def setup(self):
        sock = self.request
        try:
            sock.settimeout(HANDSHAKE_TIMEOUT)
            first = sock.recv(1, socket.MSG_PEEK)
            if not first:
                return
            if first == b'\x16':                    # TLS handshake record
                self.request = self.ssl_ctx.wrap_socket(sock, server_side=True)
                self._mode = 'tls'
                self.request.settimeout(None)
            else:                                   # plain HTTP: keep the timeout
                self._mode = 'plain'
        except (OSError, ValueError) as e:          # ssl.SSLError is an OSError
            # Normal with a self-signed certificate: browsers drop the connection
            # when they show their warning page.
            logger.debug('HTTPS handshake with %s failed: %s', self.client_address, e)
            self._mode = 'dead'
            return
        super().setup()

    def handle(self):
        if self._mode == 'dead':
            return
        try:
            super().handle()
        except (ssl.SSLError, TimeoutError) as e:
            self.connection_dropped(e)

    def finish(self):
        if self._mode == 'dead':
            return
        try:
            super().finish()
        except OSError:
            pass
        if self._mode == 'tls':
            try:
                # Send the TLS goodbye without waiting for the client's
                self.request.setblocking(False)
                self.request.unwrap()
            except (OSError, ValueError):
                pass
            for step in (lambda: self.request.shutdown(socket.SHUT_WR), self.request.close):
                try:
                    step()
                except OSError:
                    pass

    def make_environ(self):
        environ = super().make_environ()
        environ['wsgi.url_scheme'] = 'https'
        return environ

    def run_wsgi(self):
        if self._mode == 'tls':
            return super().run_wsgi()
        # Plain http:// request: point it at https://, never serve it
        self.close_connection = True
        host = self.headers.get('Host', '')
        if self.command in ('GET', 'HEAD') and host and self.path.startswith('/'):
            body = b'This page uses https.\n'
            self.send_response(307)
            self.send_header('Location', f'https://{host}{self.path}')
        else:
            body = b'{"error": "Use https:// for this address"}\n'
            self.send_response(403)
            self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Connection', 'close')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)


def reload_certificate():
    """Use the current certificate for new connections, without a restart."""
    HttpsRequestHandler.ssl_ctx = make_context(os.path.join(CERTS_DIR, 'server.crt'),
                                               os.path.join(CERTS_DIR, 'server.key'))


def enable_https(app) -> dict:
    """Arguments that make the web server HTTPS-only. Makes a certificate if there is no usable one."""
    ready = prepare_https()
    if not ready.get('success'):
        # Better no web page than an unencrypted one
        raise RuntimeError(f"The web page needs a certificate for HTTPS, and making one failed: {ready.get('error')}")
    reload_certificate()
    # Own cookie names: a browser won't let cookies from an earlier http version be replaced
    app.config.update(SESSION_COOKIE_SECURE=True, SESSION_COOKIE_NAME='session_https',
                      REMEMBER_COOKIE_SECURE=True, REMEMBER_COOKIE_NAME='remember_https')
    logger.info('Web page is served over HTTPS only')
    return {'request_handler': HttpsRequestHandler}