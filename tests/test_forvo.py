import httpx
import pytest
import respx

from anki_bot import forvo, net
from anki_bot.forvo import ForvoError, LinkExpired, download, find_recordings

pytestmark = pytest.mark.anyio
KEY = "k3y"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def no_retry_sleep(monkeypatch):
    async def instant(_):
        pass

    monkeypatch.setattr(net.asyncio, "sleep", instant)


def item(user, country, rate=0, votes=0, mp3=True, id_=None, sex="m"):
    return {
        "id": id_ if id_ is not None else abs(hash(user)) % 10**6,
        "username": user,
        "country": country,
        "sex": sex,
        "rate": rate,
        "num_votes": votes,
        "pathmp3": f"https://audio.test/{user}.mp3" if mp3 else "",
    }


def test_recordings_keeps_usable_items_in_order():
    items = [item("a", "Chile", rate=2, id_=1), item("b", "Spain", mp3=False, id_=2), item("c", "Peru", id_=3)]
    got = forvo.recordings(items)
    assert [r["username"] for r in got] == ["a", "c"]
    assert got[0] == {
        "id": 1, "username": "a", "country": "Chile", "sex": "m", "rate": 2, "num_votes": 0,
        "pathmp3": "https://audio.test/a.mp3",
    }


def url_for(word):
    return forvo.API_URL.format(key=KEY, word=word, language="es")


@respx.mock
async def test_find_recording_encodes_phrase():
    route = respx.get(url_for("echar%20de%20menos")).respond(
        json={"attributes": {"total": 1}, "items": [item("es", "Spain")]}
    )
    async with httpx.AsyncClient() as client:
        recs = await find_recordings(client, KEY, "echar de menos", "es")
    assert route.called and [r["username"] for r in recs] == ["es"]


@respx.mock
async def test_no_results():
    respx.get(url_for("zzz")).respond(json={"attributes": {"total": 0}, "items": []})
    async with httpx.AsyncClient() as client:
        assert await find_recordings(client, KEY, "zzz", "es") == []


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (["Calling from incorrect domain."], "Forvo rejected the API key"),
        (["Limit/day reached."], "Forvo daily request limit reached"),
        (["Something else."], "Forvo failed (400)"),
    ],
)
@respx.mock
async def test_errors_are_readable_and_hide_the_key(body, message):
    respx.get(url_for("gato")).respond(400, json=body)
    async with httpx.AsyncClient() as client:
        with pytest.raises(ForvoError) as info:
            await find_recordings(client, KEY, "gato", "es")
    assert str(info.value) == message
    assert info.value.__cause__ is None and info.value.__suppress_context__


@respx.mock
async def test_unreachable():
    respx.get(url_for("gato")).mock(side_effect=httpx.ConnectError("down"))
    async with httpx.AsyncClient() as client:
        with pytest.raises(ForvoError, match="could not be reached"):
            await find_recordings(client, KEY, "gato", "es")


@respx.mock
async def test_download():
    url = "https://audio.test/a.mp3"
    respx.get(url).respond(content=b"ID3data")
    async with httpx.AsyncClient() as client:
        assert await download(client, url) == b"ID3data"
        respx.get(url).respond(404)
        with pytest.raises(LinkExpired, match="404"):
            await download(client, url)
        respx.get(url).respond(500)
        with pytest.raises(ForvoError) as info:
            await download(client, url)
        assert not isinstance(info.value, LinkExpired)


@respx.mock
async def test_malformed_item_is_a_readable_error():
    respx.get(url_for("gato")).respond(json={"items": [item("x", "Spain", rate="n/a")]})
    async with httpx.AsyncClient() as client:
        with pytest.raises(ForvoError, match="unexpected reply"):
            await find_recordings(client, KEY, "gato", "es")
