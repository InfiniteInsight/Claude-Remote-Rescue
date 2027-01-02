"""Notification adapter (implements crr.core.ports.Notifier).

Makes the one outbound HTTP request crr sends on its own: the ``POST`` that
tells the owner's phone a session is waiting (``crr notify``; see
SECURITY.md). What is sent and where is not decided here:
``crr.core.notify`` validates the address and builds the body and headers.
This module owns the connection, with the standard library only:

- **The address is checked again here.** ``notify.check_url`` runs before a
  socket is opened, so ``https`` (or ``http`` to a loopback host) is a
  property of the adapter and not only of the store it was read from.
- **No redirect is followed.** A 3xx answer is reported as ``redirect`` and
  that is the end of it: following one would send the ``Authorization``
  header, and the message, to a host the owner never named.
- **One request, one time limit.** The request runs on a worker thread and
  is given up on after ``timeout`` seconds in all, not per read, so a server
  that answers one byte at a time cannot hold the hook. Nothing is retried.
- **A loopback address never goes through a proxy.** For any other host the
  environment's proxy settings apply, as they do for every other program.
- **The result is one word.** Never the address, a header, or anything the
  server sent back.

Never raises.
"""

from __future__ import annotations

import ssl
import threading
import urllib.error
import urllib.request
from typing import Mapping

from crr.core import notify
from crr.core.ports import NotifyResult

_REFUSED = NotifyResult(False, "refused")
_FAILED = NotifyResult(False, "failed")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None      # urllib then raises HTTPError for the 3xx itself


def _request(url: str, body: bytes, headers: Mapping[str, str], timeout: float) -> NotifyResult:
    try:
        handlers: list = [_NoRedirect()]
        if notify.is_loopback_host(notify.host_of(url)):
            handlers.append(urllib.request.ProxyHandler({}))
        opener = urllib.request.build_opener(*handlers)
        request = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
        with opener.open(request, timeout=timeout) as response:
            status = response.status
    except urllib.error.HTTPError as exc:
        return NotifyResult(False, "redirect" if 300 <= exc.code < 400 else f"http-{exc.code}")
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, ssl.SSLError):
            return NotifyResult(False, "tls")
        if isinstance(reason, TimeoutError):
            return NotifyResult(False, "timeout")
        return NotifyResult(False, "unreachable" if isinstance(reason, OSError) else "failed")
    except ssl.SSLError:
        return NotifyResult(False, "tls")
    except TimeoutError:
        return NotifyResult(False, "timeout")
    except Exception:
        return _FAILED
    if 200 <= status < 300:
        return NotifyResult(True, "sent")
    return NotifyResult(False, "redirect" if 300 <= status < 400 else f"http-{status}")


class UrllibNotifier:
    def post(self, url: str, body: bytes, headers: Mapping[str, str], *,
             timeout: float) -> NotifyResult:
        try:
            notify.check_url(url)
        except notify.NotifyError:
            return _REFUSED
        except Exception:
            return _FAILED
        box: list[NotifyResult] = []
        worker = threading.Thread(
            target=lambda: box.append(_request(url, body, headers, timeout)),
            name="crr-notify", daemon=True)
        try:
            worker.start()
            worker.join(timeout)
        except Exception:
            return _FAILED
        # Still running at the limit: the socket's own timeout covers each
        # read, this covers the whole request. The thread is a daemon and
        # the hook command exits right after.
        return box[0] if box else NotifyResult(False, "timeout")
