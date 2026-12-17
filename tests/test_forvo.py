import httpx
import pytest
import respx

from anki_bot import forvo, net
from anki_bot.forvo import ForvoError, Recording, download, find_recording, pick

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


def item(user, country, rate=0, votes=0, mp3=True):
    return {
        "username": user,
        "country": country,
        "rate": rate,
        "num_votes": votes,
        "pathmp3": f"https://audio.test/{user}.mp3" if mp3 else "",
    }


def test_preferred_country_beats_higher_rating_elsewhere():
    items = [item("cl", "Chile", rate=4, votes=4), item("ar1", "Argentina"), item("ar2", "Argentina")]
    assert pick(items, "Argentina").username == "ar1"  # tie keeps Forvo's order


def test_best_within_preferred_country_by_rate_then_votes():
    items = [
        item("ar1", "Argentina", rate=1, votes=1),
        item("ar2", "Argentina", rate=2, votes=2),
        item("ar3", "Argentina", rate=2, votes=5),
    ]
    assert pick(items, "argentina").username == "ar3"


def test_falls_back_to_best_overall():
    items = [item("es", "Spain", rate=1), item("mx", "Mexico", rate=3), item("co", "Colombia", rate=-1)]
    assert pick(items, "Argentina").username == "mx"


def test_nothing_usable():
    assert pick([], "Argentina") is None
    assert pick([item("ar", "Argentina", mp3=False)], "Argentina") is None


def url_for(word):
    return forvo.API_URL.format(key=KEY, word=word)


@respx.mock
async def test_find_recording_encodes_phrase():
    route = respx.get(url_for("echar%20de%20menos")).respond(
        json={"attributes": {"total": 1}, "items": [item("es", "Spain")]}
    )
    async with httpx.AsyncClient() as client:
        rec = await find_recording(client, KEY, "echar de menos", "Argentina")
    assert route.called and rec.username == "es"


@respx.mock
async def test_no_results():
    respx.get(url_for("zzz")).respond(json={"attributes": {"total": 0}, "items": []})
    async with httpx.AsyncClient() as client:
        assert await find_recording(client, KEY, "zzz", "Argentina") is None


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
            await find_recording(client, KEY, "gato", "Argentina")
    assert str(info.value) == message
    assert info.value.__cause__ is None and info.value.__suppress_context__


@respx.mock
async def test_unreachable():
    respx.get(url_for("gato")).mock(side_effect=httpx.ConnectError("down"))
    async with httpx.AsyncClient() as client:
        with pytest.raises(ForvoError, match="could not be reached"):
            await find_recording(client, KEY, "gato", "Argentina")


@respx.mock
async def test_download():
    rec = Recording("https://audio.test/a.mp3", "Argentina", "a", 0, 0)
    respx.get(rec.mp3_url).respond(content=b"ID3data")
    async with httpx.AsyncClient() as client:
        assert await download(client, rec) == b"ID3data"
        respx.get(rec.mp3_url).respond(404)
        with pytest.raises(ForvoError, match="404"):
            await download(client, rec)


@respx.mock
async def test_malformed_item_is_a_readable_error():
    respx.get(url_for("gato")).respond(json={"items": [item("x", "Spain", rate="n/a")]})
    async with httpx.AsyncClient() as client:
        with pytest.raises(ForvoError, match="unexpected reply"):
            await find_recording(client, KEY, "gato", "Argentina")
