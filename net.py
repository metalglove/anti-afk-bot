"""HTTPS for the app (update checks and the leaderboard, both on our server).

Python checks a site's certificate only against the root certificates already in Windows'
store. A fresh or rarely used Windows doesn't have them all: browsers make Windows fetch a
missing root when they need it, Python doesn't, so requests failed with
CERTIFICATE_VERIFY_FAILED ("unable to get issuer certificate"). So the app also trusts the
Mozilla root certificates that ship with it (certifi), next to Windows' own.
"""
import functools
import ssl
import urllib.request


@functools.lru_cache(maxsize=1)
def ssl_context():
    """Certificate checks against Windows' root certificates and the bundled ones."""
    context = ssl.create_default_context()  # Windows' store, with hostname and certificate checks on
    try:
        import certifi
        context.load_verify_locations(cafile=certifi.where())
    except (ImportError, OSError, ssl.SSLError) as e:
        print(f"Couldn't load the bundled root certificates ({e}); only Windows' are used.")
    return context


def urlopen(request, timeout):
    """urllib.request.urlopen with the certificate checks above."""
    return urllib.request.urlopen(request, timeout=timeout, context=ssl_context())


def bundled_certificates():
    """How many root certificates ship with the app (for the release build's self-test)."""
    import certifi
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=certifi.where())
    return context.cert_store_stats()['x509_ca']
