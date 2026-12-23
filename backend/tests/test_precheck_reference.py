"""Поиск/просмотр карточек типов СИ в справочнике АРШИН."""

from app.services.precheck import reference


class _Scalars:
    def __init__(self, items):
        self._items = items

    def __iter__(self):
        return iter(self._items)


class _Result:
    def __init__(self, items):
        self._items = items

    def scalars(self):
        return _Scalars(self._items)


class _Session:
    def __init__(self, mods=None):
        self.mods = mods or []
        self.committed = False

    async def execute(self, stmt):
        return _Result(self.mods)

    async def commit(self):
        self.committed = True


class _Client:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeApi:
    async def type_card(self, client, ot):
        if ot == "missing":
            return None
        return {
            "general": {
                "number": ot,
                "title": "Датчики давления",
                "notation": "Метран-150",
                "valid_to": "2030-01-01",
                "mit_uuid": "uuid-1",
            },
            "mpi": [{
                "mpi": 60,
                "parameter": "для всех",
                "valid_from": "2020-01-01",
                "valid_to": None,
            }],
            "meth": [{
                "dec_num": "МП-1",
                "title": "Методика поверки",
                "valid_from": "2020-01-01",
                "valid_to": None,
            }],
            "spec": [{"doc_url": "https://example.test/spec.pdf"}],
        }


async def test_lookup_types_returns_card_and_mods(monkeypatch):
    async def fake_save(session, card, source=None):
        return card["general"]["number"]

    monkeypatch.setattr(reference, "ArshinApi", _FakeApi)
    monkeypatch.setattr(reference, "save_type", fake_save)
    monkeypatch.setattr(reference.httpx, "AsyncClient", lambda *a, **kw: _Client())

    mod = type("Mod", (), {"name": "150TG"})()
    session = _Session([mod])

    result = await reference.lookup_types(session, ["32854-13", "missing"])

    assert result[0]["status"] == "ok"
    assert result[0]["title"] == "Датчики давления"
    assert result[0]["notation"] == "Метран-150"
    assert result[0]["valid_to"] == "2030-01-01"
    assert result[0]["spec_url"] == "https://example.test/spec.pdf"
    assert result[0]["mpi"][0]["months"] == 60
    assert result[0]["mpi"][0]["parameter"] == "для всех"
    assert result[0]["meth"][0]["dec_num"] == "МП-1"
    assert result[0]["mods"] == ["150TG"]
    assert result[1]["status"] == "not_found"
    assert session.committed is True


async def test_discover_family_finds_sibling_type(monkeypatch):
    class _SearchApi:
        async def find_by_title(self, client, title, notation):
            return [
                {
                    "number": "63211-16",
                    "title": "Контроллеры программируемые логические",
                    "notation": "АБАК ПЛК",
                    "valid_to": "2030-08-25",
                },
                {
                    "number": "63211-23",
                    "title": "Контроллеры программируемые логические",
                    "notation": "АБАК ПЛК",
                    "valid_to": "2035-01-01",
                },
            ]

    monkeypatch.setattr(reference, "ArshinApi", _SearchApi)
    monkeypatch.setattr(reference.httpx, "AsyncClient", lambda *a, **kw: _Client())

    cards = {"63211-23": {
        "title": "Контроллеры программируемые логические",
        "notation": "АБАК ПЛК",
    }}
    found = await reference.discover_family(_Session(), cards, {"63211-23"})

    assert list(found) == ["63211-16"]
    assert found["63211-16"]["valid_to"] == "2030-08-25"
