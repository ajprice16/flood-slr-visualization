"""EGMS API downloader: key handling, signing, search, download, resume, retries."""

import base64
import io
import json
import os
import subprocess
import sys
import zipfile

import pytest
import requests

BACKEND_DIR = os.path.dirname(os.path.dirname(__file__))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

import download_egms as de  # noqa: E402

BOX = [[4, 52], [5, 53]]


def _name(tile, v=1, comp="U"):
    return f"EGMS_L3_{tile}_100km_{comp}_2020_2024_{v}.zip"


def _zip():
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("a.csv", "x")
    return b.getvalue()


class Resp:
    def __init__(self, status=200, doc=None, body=b""):
        self.status_code, self._doc, self._body = status, doc, body

    def json(self):
        if self._doc is None:
            raise ValueError
        return self._doc

    def iter_content(self, chunk_size):
        yield self._body

    def close(self):
        pass


class Session:
    """Plays back queued replies; an Exception instance is raised."""

    def __init__(self, get=(), post=()):
        self.queues = {"get": list(get), "post": list(post)}
        self.calls = []

    def _next(self, kind, url, kw):
        self.calls.append((kind, url, kw))
        r = self.queues[kind].pop(0)
        if isinstance(r, Exception):
            raise r
        return r

    def get(self, url, **kw):
        return self._next("get", url, kw)

    def post(self, url, **kw):
        return self._next("post", url, kw)


@pytest.fixture(scope="module")
def key():
    pem = subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:2048"],
                         capture_output=True, check=True, text=True).stdout
    return {"client_id": "c", "user_id": "u", "token_uri": de.CLMS + "@@oauth2-token", "private_key": pem}


@pytest.fixture
def api(key):
    def make(**queues):
        a = de.Api(key, session=Session(**queues), sleep=lambda s: None)
        a.token, a.renew_at = "tok", float("inf")
        return a
    return make


def test_load_key_checks(tmp_path, key):
    f = tmp_path / "k.json"
    f.write_text(json.dumps(key))
    assert de.load_key(str(f))["client_id"] == "c"
    for bad in ("{", json.dumps({"client_id": "c"}), json.dumps({**key, "token_uri": "https://evil.example/"})):
        f.write_text(bad)
        with pytest.raises(de.EgmsError) as e:
            de.load_key(str(f))
        assert "PRIVATE" not in str(e.value)
    with pytest.raises(de.EgmsError):
        de.load_key(str(tmp_path / "absent.json"))


def test_grant_signature_verifies(tmp_path, key):
    head, claims, sig = de.signed_grant(key, 1000.0).split(".")
    dec = lambda s: base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
    assert json.loads(dec(head)) == {"alg": "RS256", "typ": "JWT"}
    assert json.loads(dec(claims)) == {"iss": "c", "sub": "u", "aud": key["token_uri"], "iat": 1000, "exp": 4600}
    (tmp_path / "k").write_text(key["private_key"])
    subprocess.run(["openssl", "pkey", "-in", tmp_path / "k", "-pubout", "-out", tmp_path / "p"], check=True)
    (tmp_path / "s").write_bytes(dec(sig))
    subprocess.run(["openssl", "dgst", "-sha256", "-verify", tmp_path / "p", "-signature", tmp_path / "s"],
                   input=f"{head}.{claims}".encode(), check=True, capture_output=True)


def test_sign_in_and_refusal(key, monkeypatch):
    replies = [Resp(doc={"access_token": "abc", "expires_in": 3600}), Resp(400, {"error": "invalid_grant"})]
    monkeypatch.setattr(requests, "post", lambda *a, **k: replies.pop(0))
    a = de.Api(key, session=Session(), sleep=lambda s: None)
    assert a.headers()["Authorization"] == "Bearer abc"
    assert a.headers()["Authorization"] == "Bearer abc"  # reused, not renewed
    a.token = None
    with pytest.raises(de.EgmsError, match="invalid_grant"):
        a.headers()


def test_search_boxes_cover_cells_within_limit():
    cells = [(la, lo) for la in range(50, 57) for lo in range(-7, 6)]
    boxes = de.search_boxes(cells)
    for (w, s), (e, n) in boxes:
        assert 0 < e - w <= 5 and 0 < n - s <= 5
    for la, lo in cells:
        assert any(w <= lo and lo + 1 <= e and s <= la and la + 1 <= n for (w, s), (e, n) in boxes)


def test_wanted_hits_keeps_newest_vertical_tiles():
    hits = [{"filename": _name("E39N32", 1), "sub_release": 1}, {"filename": _name("E39N32", 2), "sub_release": 2},
            {"filename": _name("E39N32", 3, "E"), "sub_release": 3}, {"filename": _name("E99N99")}]
    assert de.wanted_hits({"hits": hits}, {"E39N32"}) == {"E39N32": hits[1]}


def test_retries_redirect_loops_and_server_errors(api):
    a = api(post=[requests.TooManyRedirects(), Resp(502), Resp(doc={"status": True, "hits": [], "id": "q"})])
    assert a.search(BOX, "2020-2024")["id"] == "q"
    with pytest.raises(de.EgmsError, match="kept failing"):
        api(post=[Resp(503)] * de.ATTEMPTS).search(BOX, "2020-2024")


def test_api_message_with_http_200_is_an_error(api):
    with pytest.raises(de.EgmsError, match="Please log in"):
        api(post=[Resp(doc={"status": False, "message": "Please log in"})]).search(BOX, "2020-2024")


def test_fetch_renews_expired_search_id_and_resumes(api, tmp_path):
    plan = [{"E39N32": {"filename": _name("E39N32")}, "E40N32": {"filename": _name("E40N32")}}]
    (tmp_path / _name("E40N32")).write_bytes(_zip())  # already here
    a = api(post=[Resp(doc={"id": "old"}), Resp(doc={"id": "new"})],
            get=[Resp(401), Resp(body=b"<html>"), Resp(body=_zip())])
    de.fetch_all(a, [BOX], plan, "2020-2024", str(tmp_path))
    assert de.is_done(str(tmp_path / _name("E39N32")))
    assert not list(tmp_path.glob("*.part"))
    ids = [kw["params"]["id"] for kind, _, kw in a.session.calls if kind == "get"]
    assert ids == ["old", "new", "new"]
