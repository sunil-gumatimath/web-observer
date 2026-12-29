import ssl
import sys
import threading

_cached_ssl_context: ssl.SSLContext | None = None
_ssl_context_lock = threading.Lock()


def get_ssl_context() -> ssl.SSLContext:
    global _cached_ssl_context
    if _cached_ssl_context is not None:
        return _cached_ssl_context
    with _ssl_context_lock:
        if _cached_ssl_context is not None:
            return _cached_ssl_context

        try:
            import certifi

            ctx = ssl.create_default_context(cafile=certifi.where())
        except Exception:
            ctx = ssl.create_default_context()
        if sys.platform == "win32" and hasattr(ssl, "enum_certificates"):
            try:
                for cert, enc, trust in ssl.enum_certificates("ROOT"):
                    if enc != "x509_asn":
                        continue
                    # Skip certs explicitly untrusted or restricted away from serverAuth.
                    if isinstance(trust, (set, frozenset)) and (
                        not trust or "1.3.6.1.5.5.7.3.1" not in trust
                    ):
                        continue
                    try:
                        ctx.load_verify_locations(cadata=ssl.DER_cert_to_PEM_cert(cert))
                    except Exception:
                        pass
            except Exception:
                pass

        _cached_ssl_context = ctx
        return ctx
