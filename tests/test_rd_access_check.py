import rd_access_check as rd


class Response:
    def __init__(self, status_code=200, text="", headers=None):
        self.status_code, self.text, self.headers = status_code, text, headers or {}


PAGE = '<html><script id="__NEXT_DATA__" type="application/json">{}</script></html>'
BLOCK = "<html><h1>Access Denied</h1> <p>Reference #18.abc</p></html>"


def test_waf_hints_name_the_protection_that_answered():
    hints = rd.waf_hints({"Server": "AkamaiGHost", "Set-Cookie": "bm_sz=abc; Path=/, _abck=xyz; Path=/", "Content-Type": "text/html"})
    assert hints == ["server=AkamaiGHost", "cookies=_abck|bm_sz"]
    assert rd.waf_hints(None) == [] and rd.waf_hints({"cf-ray": "123-GRU"}) == ["cf-ray=123-GRU"]


def test_describe_says_whether_the_page_has_the_scrapers_data():
    line, ok = rd.describe(Response(200, PAGE))
    assert ok and "HTTP 200" in line and "data=yes" in line
    line, ok = rd.describe(Response(403, BLOCK, {"server": "AkamaiGHost"}))
    assert not ok and "HTTP 403" in line and "Access Denied Reference #18.abc" in line and "server=AkamaiGHost" in line
    assert rd.describe(Response(200, "<html>sem dados</html>"))[1] is False


class FakeSession:
    """Answers by fingerprint: 'good' gets through everywhere, the others are refused."""

    def __init__(self, profile):
        self.profile = profile

    def get(self, url, **kwargs):
        if self.profile == "boom":
            raise OSError("connection reset")
        return Response(200, PAGE) if self.profile == "good" else Response(403, BLOCK)


def test_probe_records_which_fingerprints_get_through(capsys):
    stores = {"Loja": "https://loja.test"}
    worked = rd.probe(FakeSession, stores, ["bad", "good", "boom"], delay=0)
    assert worked[("Loja", "good", "search")] and worked[("Loja", "good", "home then search")]
    assert not worked[("Loja", "bad", "search")] and not worked[("Loja", "boom", "home")]
    printed = capsys.readouterr().out
    assert "error: connection reset" in printed and "HTTP 403" in printed
    assert rd.verdict(worked, stores, ["bad", "good", "boom"])[-1] == "Loja: search results reachable with: good"


def test_verdict_tells_a_network_block_from_a_fingerprint_block_from_a_search_rule():
    stores = ["A"]
    nothing = rd.verdict({("A", "p", "home"): False, ("A", "p", "search"): False}, stores, ["p"])[-1]
    assert "even the home page" in nothing and "GitHub" in nothing
    search_only = rd.verdict({("A", "p", "home"): True, ("A", "p", "search"): False}, stores, ["p"])[-1]
    assert "search is refused" in search_only
    assert rd.label(None) == "no fingerprint"


def test_main_runs_end_to_end_with_a_fake_network(capsys, monkeypatch):
    monkeypatch.setattr(rd.requests, "get", lambda *a, **k: Response(200, "203.0.113.7"))
    assert rd.main(["--delay", "0", "--stores", "Drogasil"], make_session=FakeSession) == 0
    printed = capsys.readouterr().out
    assert "203.0.113.7" in printed and "== Drogasil" in printed and "== Droga Raia" not in printed and "== Verdict" in printed
    assert rd.main(["--stores", "Nenhuma"]) == 1
