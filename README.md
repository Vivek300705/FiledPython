# Filed.dev for Python (unofficial sample)

A Python client for the [Filed.dev](https://filed.dev/docs) API: US business registrations, SEC filings, lobbying and federal contracts. One file, standard library only, Python 3.9 or later. Built from the public docs by Vivek Kumar Sulaniya. Not affiliated with Filed.dev.

```
pip install git+https://github.com/Vivek300705/FiledPython
```

```python
import os
from filed_dev import Filed

filed = Filed(os.environ["FILED_API_KEY"])

page = filed.search("Acme", state="FL", status="active")
for business in page:
    print(business["id"], business["name"], business["status"])
if not page and not page.complete:
    print("Not found, but Filed does not hold the full register for this state")

company = filed.entity("NY:1393779", include=["federal", "sam"])
print(company["federal"]["contracts"]["totalCount"])
```

`filed.sec("Pfizer", forms=["10-K", "10-Q"])`, `filed.lobbying("Pfizer")` and `filed.contracts("Pfizer", min_amount=1000000)` work the same way. The other options have the names from Filed's docs.

Many companies at once, and many pages:

```python
results = filed.batch([{"name": "Pfizer", "state": "NY"}, {"name": "Acme", "state": "FL"}])

for page in filed.pages(filed.sec, "Pfizer", limit=100):
    for filing in page:
        print(filing["formType"], filing["fileDate"], filing["filingUrl"])
```

## What it handles for you

- **"Not found" and "not looked".** An empty answer can mean that no such company exists, or that Filed does not hold that state's register or could not reach it. `page.complete` tells you which. On 25 December 2026 the source of 34 of the 51 entries in Filed's list of states was the IRS list of exempt organizations.
- **Credits.** A 5xx is free, so it is tried again. After a lost answer the credits may have been used, so the request is not repeated behind your back. A search without a name or agent is stopped before it is sent, and pages are only read when you ask for them.
- **Big batches.** Any number of queries, sent 25 at a time. If a later group fails, `BatchError.results` has the answers you already paid for.
- **Rate limits.** The limit per minute is waited out. When the month's credits are used up, you get the error at once. Filed's docs call `X-RateLimit-Reset` a Unix timestamp, but the real server sends milliseconds. Both are read.
- **Errors.** `FiledError` has `status`, `code`, `body` and `retry_after`, and never contains the API key.

## Tests, and what is not tested

`python -m unittest` runs against a local stand-in server, so it needs no key. On the real API only the free list of states and the answer to a wrong key have been checked. No search has been run with a real key yet.
