"""An unofficial Python client for the Filed.dev API. Standard library only."""

import json
import random
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

__all__ = ["BatchError", "Filed", "FiledError", "Page"]

_MAX_WAIT = 60
_BATCH = 25


class FiledError(Exception):
    """status is the HTTP status, or None when there was no answer. code is Filed's own code.

    retry_after is in seconds. After a lost answer the credits may have been used. Filed says that a 5xx costs nothing.
    """

    def __init__(self, message, status=None, code=None, body=None, retry_after=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.body = body
        self.retry_after = retry_after


class BatchError(FiledError):
    """A later group of a batch failed. results holds the answers you already paid for, in order."""

    def __init__(self, error, results):
        super().__init__(f"{error} ({len(results)} queries were answered before that)", error.status, error.code, error.body, error.retry_after)
        self.results = results


class Page(list):
    """The records of one answer, with its meta."""

    def __init__(self, answer):
        super().__init__(answer["data"])
        self.meta = answer.get("meta") or {}

    @property
    def complete(self):
        """False when Filed says that it could not look everywhere. An empty page then does not mean "no such company"."""
        return not self.meta.get("partial") and self.meta.get("coverage", "indexed") == "indexed"


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):  # urllib would send the key along to the new address
        return None


_open = build_opener(_NoRedirect).open


class Filed:
    def __init__(self, api_key, base_url="https://filed.dev/api/v1", timeout=40, max_retries=3):
        if not api_key or not api_key.isascii() or not api_key.isprintable() or " " in api_key:
            raise ValueError("Filed needs an api_key without spaces or line breaks")
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout  # Filed itself gives up on a search after 25 seconds
        self._max_retries = max_retries

    def search(self, name=None, *, agent=None, state=None, **filters):
        """One page of businesses. 1 credit with a state, 5 without one or with an officer."""
        if not (name or agent):
            raise ValueError("Search needs a name or an agent")
        return Page(self._get("/search", {"name": name, "agent": agent, "state": state, **filters}))

    def entity(self, entity_id, include=None):
        """One business. include is a list such as ["federal", "sam"], for 1 more credit each."""
        entity_id = str(entity_id)
        if entity_id in ("", ".", ".."):
            raise ValueError(f"{entity_id!r} is not an entity id")
        return self._get(f"/entity/{quote(entity_id, safe=':')}", {"include": include})["data"]

    def batch(self, queries):
        """Any number of searches, 25 at a time. Needs the Business plan. One result per query, in order."""
        queries, results = list(queries), []
        for i, query in enumerate(queries):  # all of them first, so a mistake costs nothing
            if not (query.get("name") or query.get("agent")):
                raise ValueError(f"Query {i} needs a name or an agent")
        for start in range(0, len(queries), _BATCH):
            group = [{**q, "include": _text(q["include"])} if q.get("include") else q for q in queries[start : start + _BATCH]]
            try:
                results += self._send("POST", "/batch", {"queries": group})["results"]
            except FiledError as error:
                raise BatchError(error, results) from error
        return results

    def sec(self, q=None, *, cik=None, sic=None, **filters):
        """One page of SEC filings. 2 credits."""
        return self._federal("/sec/search", {"q": q, "cik": cik, "sic": sic}, filters)

    def lobbying(self, client_name=None, *, registrant_name=None, issue_code=None, **filters):
        """One page of Senate lobbying filings. 2 credits."""
        return self._federal("/lobbying/search", {"client_name": client_name, "registrant_name": registrant_name, "issue_code": issue_code}, filters)

    def contracts(self, recipient=None, *, agency=None, naics=None, psc=None, **filters):
        """One page of federal contracts. 2 credits."""
        return self._federal("/contracts/search", {"recipient": recipient, "agency": agency, "naics": naics, "psc": psc}, filters)

    def pages(self, method, *args, **filters):
        """Every page, for example pages(filed.sec, "Pfizer"). Each page costs credits, so it is only read when you ask for it."""
        while True:
            page = method(*args, **filters)
            yield page
            meta = page.meta
            # A search has no "more" flag, and its total can count records that it does not return.
            more = meta.get("hasMore", meta.get("hasNext", len(page) >= meta.get("limit", 10)))
            if not more or not page:
                return
            if "page" in meta:
                filters["page"] = meta["page"] + 1
            else:
                filters["offset"] = meta["offset"] + len(page)

    def states(self):
        """What Filed holds for each state. Free, and works without a real key."""
        return self._get("/states", {})["data"]

    def _federal(self, path, wanted, filters):
        if not any(wanted.values()):
            raise ValueError(f"This search needs one of: {', '.join(wanted)}")
        return Page(self._get(path, {**wanted, **filters}))

    def _get(self, path, query):
        query = {name: _text(value) for name, value in query.items() if value is not None}
        return self._send("GET", path + (f"?{urlencode(query)}" if query else ""))

    def _send(self, method, path, body=None):
        attempt = 0
        while True:
            try:
                return self._once(method, path, body)
            except FiledError as error:
                # A 5xx is free, so it is tried again. A lost answer may have used credits, so that is left to you.
                # A 504 would run into the same limit again: Filed's advice is to name a state.
                retryable = error.status in (429, 500, 502, 503)
                backoff = (5 if error.status == 502 else 1) * 2**attempt * random.uniform(0.75, 1)
                wait = max(backoff, error.retry_after or 0)
                if not retryable or attempt >= self._max_retries or wait > _MAX_WAIT + 1:
                    raise
            attempt += 1
            time.sleep(wait)

    def _once(self, method, path, body):
        headers = {"Authorization": f"Bearer {self._api_key}", "Accept": "application/json", "User-Agent": "filed-python"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        request = Request(self._base_url + path, data, headers, method=method)
        try:
            try:
                with _open(request, timeout=self._timeout) as response:
                    status, raw, headers = response.status, response.read(), response.headers
            except HTTPError as response:
                with response:
                    status, raw, headers = response.code, response.read(), response.headers
        except OSError as error:
            raise FiledError(f"No answer from Filed: {error}") from error
        except Exception as error:  # http.client raises its own errors when an answer breaks off
            raise FiledError(f"The answer from Filed broke off: {error!r}") from error
        try:
            answer = json.loads(raw) if raw else None
        except ValueError:
            answer = None
        if status < 300 and isinstance(answer, dict):
            return answer
        error = answer.get("error") if isinstance(answer, dict) else None
        error = error if isinstance(error, dict) else {}
        message = error.get("message") or f"Filed answered {status} with something unexpected"
        raise FiledError(message, status, error.get("code"), answer or raw, _retry_after(status, headers, error))


def _text(value):
    if isinstance(value, bool):
        return str(value).lower()
    return ",".join(map(str, value)) if isinstance(value, (list, tuple, set)) else str(value)


def _retry_after(status, headers, error):
    after = headers.get("Retry-After") or ""
    if after.isdigit():
        return int(after)
    if status != 429:
        return None
    if error.get("reset"):  # the month's credits are used up, so there is nothing to wait for
        return float("inf")
    reset = headers.get("X-RateLimit-Reset") or ""
    if not reset.isdigit():
        return None
    # The docs call this a Unix timestamp. The real server sends milliseconds. Both are read.
    seconds = int(reset) / 1000 if int(reset) > 1e11 else int(reset)
    return max(0, seconds - time.time())
