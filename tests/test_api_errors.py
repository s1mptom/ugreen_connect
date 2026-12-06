"""What a failure is called decides what the owner is asked to do about it.

`UgreenAuthError` becomes `ConfigEntryAuthFailed`, which stops the integration
and asks for the password again. That is right for a password that was actually
rejected and wrong for anything else -- and a re-login is exactly where the two
meet, because the call it makes is the one the cloud rate-limits.
"""

import asyncio

import pytest
from conftest import api as api_module

pytestmark = pytest.mark.skipif(
    api_module is None, reason="api.py needs aiohttp and cryptography"
)


def _api(raises: Exception | None):
    """A client whose re-login fails in a given way, and nothing else."""
    client = api_module.UgreenApi(session=None, base_url="https://example.invalid")
    client._credentials = ("someone@example.com", "hunter2")

    async def _login(*_args, **_kwargs):
        if raises is not None:
            raise raises

    client.login = _login
    return client


def test_a_rate_limit_during_re_login_is_not_a_rejected_password():
    """It has to reach the caller as itself.

    Swallowed as an ordinary failure, `_relogin` returns False, the original
    `no permission` stands, and the owner is asked to re-enter a password that
    was never wrong -- over a cooldown that would have cleared by itself.
    """
    client = _api(api_module.UgreenRateLimited("oauth/authorize: too many requests"))
    with pytest.raises(api_module.UgreenRateLimited):
        asyncio.run(client._relogin(force=True))


def test_an_ordinary_re_login_failure_still_just_fails():
    client = _api(api_module.UgreenError("the cloud is having a moment"))
    assert asyncio.run(client._relogin(force=True)) is False


def test_a_re_login_that_works_says_so():
    assert asyncio.run(_api(None)._relogin(force=True)) is True


def test_rate_limited_is_not_an_auth_error():
    """Or the coordinator would turn it into a re-auth flow regardless."""
    assert issubclass(api_module.UgreenRateLimited, api_module.UgreenError)
    assert not issubclass(api_module.UgreenRateLimited, api_module.UgreenAuthError)


# --- what an error says, which somebody will post --------------------------------


@pytest.fixture
def _forgetful():
    from conftest import logsafe

    logsafe._known.clear()
    logsafe._compiled = None
    yield logsafe
    logsafe._known.clear()
    logsafe._compiled = None


def _answering(answer: dict):
    client = api_module.UgreenApi(session=None, base_url="https://example.invalid")

    async def _post(*_args, **_kwargs):
        return answer

    client._post = _post
    return client


def test_a_login_answer_without_a_token_is_described_not_quoted(_forgetful):
    """The answer is the refresh token and the user id."""
    client = _answering(
        {"code": api_module.CODE_OK, "data": {"refresh": "eyJsecret-refresh", "userId": 9}}
    )
    with pytest.raises(api_module.UgreenError) as err:
        asyncio.run(client.login("someone@example.com", "hunter2-password"))
    assert "eyJsecret-refresh" not in str(err.value)
    assert "keys ['refresh', 'userId']" in str(err.value)


def test_a_login_teaches_the_log_its_secrets(_forgetful):
    """The password and the user id, once known, are scrubbed wherever they go.

    Not the tokens: one arrives every twenty minutes, and remembered they would
    make the list grow for as long as Home Assistant runs.
    """
    client = _answering(
        {
            "code": api_module.CODE_OK,
            "data": {"accessToken": "eyJaccess-token-value", "userId": 1234567890123},
        }
    )
    asyncio.run(client.login("someone@example.com", "hunter2-password"))
    assert _forgetful.scrub("hunter2-password 1234567890123") == "<password> <user>"
    assert _forgetful.scrub("eyJaccess-token-value") == "eyJaccess-token-value"


def test_an_error_cleans_its_own_message(_forgetful):
    """Home Assistant writes the traceback, on loggers this integration does not clean."""
    _forgetful.remember_charger("an-iot-id-long", "FF7J0000000000001")
    err = api_module.UgreenError("gateway refused FF7J0000000000001")
    assert "FF7J0000000000001" not in str(err)
    assert "FF7J0000000000001" not in repr(err)


def test_a_network_error_does_not_carry_aiohttp_s_own_along(_forgetful, monkeypatch):
    """aiohttp's message is the URL, and a GET's query can name the charger.

    The text goes into the error, cleaned. The original is not chained, since
    Home Assistant would print it under the error, uncleaned.
    """
    import aiohttp

    unit = "FF7J0000000000001"
    _forgetful.remember_charger("an-iot-id-long", unit)
    monkeypatch.setattr(api_module, "RETRY_DELAY", 0)

    class _Session:
        def request(self, *_args, **_kwargs):
            raise aiohttp.InvalidURL(f"https://example.invalid/list?deviceUniqueCode={unit}")

    client = api_module.UgreenApi(session=_Session(), base_url="https://example.invalid")
    with pytest.raises(api_module.UgreenError) as err:
        asyncio.run(client._call("/list", {"deviceUniqueCode": unit}, "GET", auth=False))
    assert unit not in str(err.value)
    assert err.value.__cause__ is None and err.value.__suppress_context__


def test_an_upload_error_does_not_carry_the_signed_slot_along(_forgetful):
    """The slot is a signed URL to the owner's photo, which logsafe never learns."""
    import aiohttp

    signed = "https://oss.example/u/1/me.jpg?Signature=abc&Expires=1"

    class _Session:
        def put(self, url, **_kwargs):
            raise aiohttp.InvalidURL(url)

    client = api_module.UgreenApi(session=_Session(), base_url="https://example.invalid")

    async def _post(*_args, **_kwargs):
        return {"data": {"uploadUrl": signed, "fileKey": "k"}}

    client._post = _post
    with pytest.raises(api_module.UgreenError) as err:
        asyncio.run(client.upload_wallpaper(b"\xff\xd8", "a.jpg", "FF7J0000000000001", "030002"))
    assert signed not in str(err.value)
    assert err.value.__cause__ is None and err.value.__suppress_context__


# --- a model lookup the cloud refuses (#60) ---------------------------------------

CATALOG = {"productModelDtoList": [
    {"serialNo": "030007", "productNo": "X776"},
    {"serialNo": "030002", "productNo": "X783", "name": "UGREEN Nexode Pro X783"},
]}


asked_with: dict[str, str] = {}  # the headers the last catalog request carried


def _lookup(latest: Exception | dict, catalog: dict | None = CATALOG):
    asked_with.clear()
    client = api_module.UgreenApi(session=None, base_url="https://example.invalid")
    asked: list[str] = []

    async def _request(path, body=None, **_kw):
        asked.append(path.rsplit("/", 1)[-1])
        if path.endswith("latest_issued"):
            if isinstance(latest, Exception):
                raise latest
            return {"data": latest}
        asked_with.update(_kw.get("extra_headers") or {})
        return {"data": catalog}

    client._request = _request
    return client, asked


def test_a_refused_model_lookup_falls_back_to_the_catalog():
    client, asked = _lookup(api_module.UgreenError("request param error (code 100017)"))
    product = asyncio.run(client.get_product_model(serialNo="030002"))
    assert product["productNo"] == "X783"
    assert asked == ["latest_issued", "list_issued_v2"]
    # Without the app's package name the catalog has no charger in it.
    assert asked_with == {"x-ugreen-app-serialNo": "com.ugreen.iot.connect"}


def test_a_serial_the_catalog_lacks_still_fails():
    client, _ = _lookup(api_module.UgreenError("request param error (code 100017)"))
    with pytest.raises(api_module.UgreenError):
        asyncio.run(client.get_product_model(serialNo="999999"))


def test_a_working_lookup_never_reads_the_catalog():
    client, asked = _lookup({"productNo": "X783"})
    assert asyncio.run(client.get_product_model(serialNo="030002")) == {"productNo": "X783"}
    assert asked == ["latest_issued"]


def test_a_rate_limit_is_not_retried_against_the_catalog():
    client, asked = _lookup(api_module.UgreenRateLimited("too many requests"))
    with pytest.raises(api_module.UgreenRateLimited):
        asyncio.run(client.get_product_model(serialNo="030002"))
    assert asked == ["latest_issued"]


# --- the device list the app reads since 1.7 (#61) --------------------------------

CHARGER = {"deviceUniqueCode": "4c34f4", "productSerialNo": "030002", "extra": {"iotId": "x"}}


def _listing(v2, v1, *, app_login=False):
    """v2 and v1 answers: a list, or an exception to raise."""
    client = api_module.UgreenApi(session=None, base_url="https://example.invalid")
    client._credentials = ("e", "p")
    client._app_login = app_login
    asked: list[str] = []

    async def _request(path, body=None, **_kw):
        route = "v2" if "/v2/" in path else "v1"
        asked.append(route)
        answer = v2 if route == "v2" else v1
        if isinstance(answer, Exception):
            raise answer
        return {"data": answer}

    async def _relogin(force=False):
        asked.append("login")
        return True

    client._request = _request
    client._relogin = _relogin
    return client, asked


def test_an_account_v1_lists_chargers_for_never_signs_in_as_the_app():
    """That login signs the phone app out, over and over (seen live)."""
    client, asked = _listing([CHARGER], [CHARGER])
    assert asyncio.run(client.get_devices()) == [CHARGER]
    assert asked == ["v1"]
    assert "x-ugreen-app-name" not in client._headers(False)


def test_a_charger_only_the_v2_list_has_is_found_by_signing_in_as_the_app():
    client, asked = _listing([CHARGER], [])
    assert asyncio.run(client.get_devices()) == [CHARGER]
    assert asked == ["v1", "login", "v2"]
    # Once switched it stays: no second login on the next poll.
    asked.clear()
    assert asyncio.run(client.get_devices()) == [CHARGER]
    assert asked == ["v1", "v2"]


def test_both_lists_are_read_and_a_charger_in_both_counts_once():
    """With the app's token v2 also holds what an older app bound (seen live)."""
    older = {"deviceUniqueCode": "a1b2c3", "productSerialNo": "030007"}
    client, _ = _listing([CHARGER], [older, CHARGER], app_login=True)
    assert asyncio.run(client.get_devices()) == [older, CHARGER]


def test_a_v2_failure_leaves_the_v1_list():
    client, asked = _listing(api_module.UgreenError("HTTP 404"), [CHARGER], app_login=True)
    assert asyncio.run(client.get_devices()) == [CHARGER]
    assert asked == ["v1", "v2"]


def test_a_rate_limit_on_v2_is_not_answered_from_v1():
    client, _ = _listing(api_module.UgreenRateLimited("too many"), [CHARGER], app_login=True)
    with pytest.raises(api_module.UgreenRateLimited):
        asyncio.run(client.get_devices())


def test_the_app_login_carries_the_app_identity_on_every_call():
    """The v2 list is empty for a token issued without it (#61, seen live)."""
    client = api_module.UgreenApi(session=None, base_url="https://example.invalid")
    client._token = "t"
    client._app_login = True
    for auth in (False, True):
        headers = client._headers(auth)
        assert headers["x-ugreen-app-system"] == "android"
        assert headers["x-ugreen-app-name"] == "UGREEN CONNECT"
        assert headers["x-ugreen-app-serialNo"] == "com.ugreen.iot.connect"
