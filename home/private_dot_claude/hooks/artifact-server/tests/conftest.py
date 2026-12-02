from http.server import ThreadingHTTPServer

import artifact_server as srv


def allow_own_port(server: ThreadingHTTPServer) -> None:
    """Lets the host guard answer requests addressed to the test server's ephemeral port."""
    port = server.server_address[1]
    server.RequestHandlerClass.allowed_origins = tuple(
        srv.parse_allowed_origins(f"http://127.0.0.1:{port}")
    )
