"""
Why do the RD stores (Drogasil, Droga Raia) answer 403? A diagnostic, not part of the scraper.

Run it from the same place the scraper runs (the "RD Access Check" workflow on GitHub), because a
block often depends on the network the request comes from. For each store it tries several browser
fingerprints on the home page and on the search the scraper uses, then once more with the home page
visited first (so cookies are set). For each answer it prints the status, whether the page carries
the data the scraper reads, and the headers that reveal which protection answered.

    python rd_access_check.py                       # both stores, default fingerprints
    python rd_access_check.py --stores Drogasil --delay 2
"""
import argparse
import re
import sys
import time

from curl_cffi import requests

STORES = {
    "Drogasil": "https://www.drogasil.com.br",
    "Droga Raia": "https://www.drogaraia.com.br",
}
SEARCH = "/search?w=7509546060781&search-type=direct"
# The one the scraper uses today first, then newer and older Chrome, Safari, Firefox, and no fingerprint at all.
PROFILES = ["chrome142", "chrome146", "chrome145", "chrome131", "safari260", "safari184", "firefox147", None]
HEADERS = {"Accept-Language": "pt-BR,pt;q=0.9,en-US;q=0.8,en;q=0.7"}
TIMEOUT = 20

# Response headers that say who answered (a CDN, or a bot-protection product).
WAF_HEADERS = ("server", "via", "cf-ray", "cf-mitigated", "x-akamai-request-id", "akamai-grn", "x-datadome",
               "x-px-blocked", "x-sucuri-id", "x-amzn-waf-action", "x-amz-cf-id", "x-iinfo", "x-cdn", "x-served-by")


def label(profile):
    return profile or "no fingerprint"


def waf_hints(headers):
    """The headers of an answer that reveal the CDN or bot protection, as 'name=value' text."""
    lowered = {str(k).lower(): v for k, v in (headers or {}).items()}
    found = [f"{name}={str(lowered[name])[:40]}" for name in WAF_HEADERS if name in lowered]
    cookies = str(lowered.get("set-cookie", ""))
    names = sorted(set(re.findall(r"(?:^|,\s*)([A-Za-z0-9_.\-]+)=", cookies)))[:6]
    return found + ([f"cookies={'|'.join(names)}"] if names else [])


def describe(response):
    """One answer as a short line: status, size, whether the page has the data the scraper reads, hints."""
    text = getattr(response, "text", "") or ""
    has_data = '<script id="__NEXT_DATA__"' in text
    body = "" if response.status_code == 200 else " | body: " + re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", text)).strip()[:140]
    hints = ", ".join(waf_hints(getattr(response, "headers", None)))
    return f"HTTP {response.status_code}, {len(text)} bytes, data={'yes' if has_data else 'no'}" \
           f"{' | ' + hints if hints else ''}{body}", response.status_code == 200 and has_data


def probe(make_session, stores, profiles, delay, out=print):
    """
    Returns {(store, profile, variant): worked}, where variant is 'home', 'search' or 'home then search'.
    `make_session(profile)` builds the HTTP session; it is a parameter so a test can fake it.
    """
    worked = {}

    def get(session, store, profile, variant, url):
        time.sleep(delay)
        try:
            response = session.get(url, headers=HEADERS, timeout=TIMEOUT)
            line, ok = describe(response)
        except Exception as e:  # noqa: BLE001 - a network failure is itself the answer
            line, ok = f"error: {str(e)[:120]}", False
        out(f"  {label(profile):<15} {variant:<17} {line}")
        worked[(store, profile, variant)] = ok

    for store, domain in stores.items():
        out(f"\n== {store} ({domain})")
        for profile in profiles:
            get(make_session(profile), store, profile, "home", domain + "/")
            get(make_session(profile), store, profile, "search", domain + SEARCH)
            session = make_session(profile)  # one session: cookies from the home page ride along
            try:
                session.get(domain + "/", headers=HEADERS, timeout=TIMEOUT)
            except Exception:  # noqa: BLE001 - the next request reports the problem
                pass
            get(session, store, profile, "home then search", domain + SEARCH)
    return worked


def verdict(worked, stores, profiles):
    """Lines saying which fingerprints reached the search results for each store."""
    lines = ["", "== Verdict"]
    for store in stores:
        good = [label(p) for p in profiles for v in ("search", "home then search") if worked.get((store, p, v))]
        good = list(dict.fromkeys(good))
        if good:
            lines.append(f"{store}: search results reachable with: {', '.join(good)}")
        elif any(worked.get((store, p, "home")) for p in profiles):
            lines.append(f"{store}: the home page opens but the search is refused (a rule on the search path, not on the visitor)")
        else:
            lines.append(f"{store}: refused with every fingerprint, even the home page "
                         "(most likely this network, GitHub's servers, is blocked; a fingerprint change will not help)")
    return lines


def main(argv=None, make_session=None):
    parser = argparse.ArgumentParser(description="Diagnose 403 answers from the RD stores.")
    parser.add_argument("--stores", help="comma-separated names (default: both)")
    parser.add_argument("--delay", type=float, default=1.0, help="seconds between requests (default 1)")
    args = parser.parse_args(argv)
    stores = {n: d for n, d in STORES.items() if not args.stores or n in {s.strip() for s in args.stores.split(",")}}
    if not stores:
        print("No matching store.")
        return 1
    make_session = make_session or (lambda profile: requests.Session(**({"impersonate": profile} if profile else {})))
    try:
        print("Runner address seen from outside:", requests.get("https://api.ipify.org", timeout=10).text.strip())
    except Exception as e:  # noqa: BLE001
        print("Runner address: unknown", f"({str(e)[:60]})")
    worked = probe(make_session, stores, PROFILES, args.delay)
    print("\n".join(verdict(worked, stores, PROFILES)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
